# ADR 016: Temporal Workflow Reliability, Keyset Tenant Paging & Schedule-Derived Accrual

- **Status**: Decided (Builds on ADR 001, ADR 002, ADR 009, ADR 011, and ADR 012)
- **Date**: 2026-12-21
- **Findings**: `P2-17`, `P2-19`, `P3-18`, `P3-27`

## Context

Production reliability audits across multi-tenant Temporal fan-out schedules and durable leave/helpdesk workflows identified four systemic failure modes:

1. **Hard 500-Tenant Fan-Out Cap (`P2-17`):** `DocumentExpiryScanWorkflow`, `LeaveAccrualWorkflow`, and `LeaveCarryForwardWorkflow` invoked `public.document_scan_tenant_ids(500)` in a single shot, silently dropping tenants beyond row 500 and running sequentially with unbounded workflow history growth.
2. **Short Terminal Retries, Silent Reservation Leaks & No Sweeper (`P2-19`):** `LeaveRequestWorkflow` and `TicketSLAWorkflow` configured `maximum_attempts=3` (~6s window), causing brief database or worker restarts to fail workflows with unhandled `ActivityError`, leave `leave_balances.reserved_days` stuck indefinitely, emit no alerts, and lack a reconciliation sweeper for overdue or missing workflows.
3. **Code-Order Signal Precedence & Reminder Retry Key Drift (`P3-18`):** `LeaveRequestWorkflow` checked `_cancelled` before `_manager_decision`, so an `employee_cancel` arriving after `manager_decision("approved")` overrode the earlier approval, while `LeaveService.send_leave_reminder` used a legacy key format, duplicated `leave.reminder_sent` audits on retries, and swallowed transient pre-send errors.
4. **Wall-Clock `+5h` Accrual Month Derivation (`P3-27`):** `LeaveAccrualWorkflow` and `LeaveCarryForwardWorkflow` derived `year_month` / `year` from `workflow.now() + timedelta(hours=5)`, ignoring `TemporalScheduledStartTime`, tenant IANA timezones, and missed prior months within the same calendar year.

---

## Decision

### 1. Unbounded Keyset Tenant Paging (`P2-17`, Migration `0029`)

- Migration `0029` creates `public.active_tenant_ids_page(p_limit integer DEFAULT 200, p_after uuid DEFAULT NULL) RETURNS TABLE (tenant_id uuid)` (`LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp`, owned by `agentic_hr_tenant_resolver`, `REVOKE ALL FROM PUBLIC`, `GRANT EXECUTE TO agentic_hr_app`).
- `0029.downgrade()` drops only `public.active_tenant_ids_page(integer, uuid)` and intentionally preserves `GRANT SELECT (id, status, is_suspended) ON public.tenants TO agentic_hr_tenant_resolver` required by Migration `0024`'s Sheets fan-out functions.
- `DocumentExpiryScanWorkflow`, `LeaveAccrualWorkflow`, `LeaveCarryForwardWorkflow`, and `StuckLeaveRequestSweeperWorkflow` keyset-page via `list_active_tenant_ids_page_activity` until exhausted, execute each page with bounded concurrency (`asyncio.Semaphore(10)` + `asyncio.gather`), isolate per-tenant errors without aborting the loop, and call `workflow.continue_as_new(...)` after `50` pages carrying cursor and running totals.
- Legacy `public.document_scan_tenant_ids` stays in PostgreSQL for compatibility, while `DocumentExpiryService.list_active_tenant_ids` is deprecated and wraps `list_active_tenant_ids_page`. `list_active_tenant_ids_activity` is removed from `worker.py` `PRODUCTION_ACTIVITIES`.

### 2. Retry Profiles, Negative-Only Compensation, Alerting & 15-Min Sweeper (`P2-19`)

- Shared retry profiles in `app/workflows/leave_request_workflow.py`:
  - `TERMINAL_ACTIVITY_RETRY`: `initial_interval=2s`, `backoff_coefficient=2.0`, `maximum_interval=5m`, `maximum_attempts=0`, `schedule_to_close_timeout=24h`, explicit `start_to_close_timeout=60s`, `non_retryable_error_types=["NotFound", "InvalidTransition", "INVALID_TENANT"]`.
  - `NOTIFY_ACTIVITY_RETRY`: `initial_interval=2s`, `backoff_coefficient=2.0`, `maximum_interval=5m`, `maximum_attempts=6`, `schedule_to_close_timeout=1h`, explicit `start_to_close_timeout=30s`, same non-retryable list — applied to notification/reminder/escalation activities in both `LeaveRequestWorkflow` and `TicketSLAWorkflow`.
  - `COMPENSATION_ALERT_RETRY`: `maximum_attempts=3`, `start_to_close_timeout=30s`.
- Every `workflow.execute_activity(<fn_name>, ...)` call keeps the direct activity symbol name for `test_workflow_registry_hygiene.py`.
- `ActivityError` handling in `LeaveRequestWorkflow`:
  - Decided negative outcomes (`rejected`, `cancelled`, `expired`): invoke pure-DB `release_leave_reservation_compensation_activity` and IDs-only `alert_leave_workflow_failure_activity`.
  - Positive outcome (`approved`): **never** auto-release the employee's reservation; invoke `alert_leave_workflow_failure_activity` (catching alert failures cleanly) and return `{"status": "failed_needs_attention", "compensated": False, ...}`.
- `LeaveService.sweep_stuck_requests` (scheduled every 15 minutes via `stuck-leave-sweeper`, `ScheduleOverlapPolicy.SKIP`, guarded by `LEAVE_SWEEPER_ENABLED`) enforces a mid-run tenant suspension check (`status == 'active' and not is_suspended`), expires overdue pending requests (`expiry_hours + LEAVE_SWEEPER_GRACE_HOURS`), restarts missing/closed in-window workflows after committing/resetting DB state (gracefully skipping if Temporal is unreachable), and **reports only** (`leave.reservation_drift_detected` audit + Owner/HR Head notification, IDs and numeric counts only) when `leave_balances.reserved_days` differs from `SUM(working_days)` of `('pending', 'pending_hr_exception')` requests.

### 3. First-Terminal-Signal-Wins (`workflow.patched`) & Idempotent Leave Reminders (`P3-18`)

- `LeaveRequestWorkflow` gates arrival-ordered terminal signal locking behind `workflow.patched("leave-first-terminal-signal-wins")`, buffering any pre-`run()` signals in arrival order and waking `workflow.wait_condition` on `self._terminal_signal is not None`.
- Two-step manager + HR exception approvals (`requires_hr_exception=True`) stay intact; a negative signal arriving while awaiting HR locks immediately. Conflicting late signals are logged (IDs/kind only) and returned in `ignored_signals`; identical duplicate signals are idempotent no-ops.
- `LeaveService.send_leave_reminder` deduplicates `leave.reminder_sent` audits, dispatches via `EmailDeliveryService.send_email` with `idempotency_key = f"leave-reminder:{leave_request_id}:{reminder_kind}"`, retries known-not-sent transient errors (`ConnectorRateLimitError`, non-outcome-unknown `ConnectorServiceUnavailableError`), and never auto-resends `unknown_outcome` (ADR 011).

### 4. Schedule-Derived Accrual Instant, Tenant Timezones & Same-Year Catch-Up (`P3-27`)

- All hard-coded `timedelta(hours=5)` offsets are removed from `leave_accrual_workflow.py` and `leave_accrual_service.py`.
- `LeaveAccrualWorkflow` and `LeaveCarryForwardWorkflow` derive `scheduled_at_iso` (UTC) deterministically from (1) explicit `scheduled_at_iso` input, (2) `TemporalScheduledStartTime` search attribute (`typed_search_attributes`, fallback `search_attributes`), or (3) `workflow.info().start_time` (fallback `workflow.now()`).
- Tenant activities resolve each tenant's validated IANA timezone (`WorkWeek.timezone` / `OnboardingState.structure_config["timezone"]`, fallback `Asia/Karachi`), convert `scheduled_at_iso` to derive the target `year_month` or carry-forward `(from_year, to_year)` (preserving explicit `from_year` / `to_year` overrides), and idempotently credit up to `LEAVE_ACCRUAL_CATCHUP_MONTHS` (`3`) prior months of the **same calendar year** while preserving join-date, leaving/termination month boundaries, and flat `1/12` proration.

---

## Consequences

- Multi-tenant schedules scale past 500 active tenants with bounded memory and workflow history.
- Leave decisions survive prolonged transient outages, never silently discard human approvals, and surface overdue/missing workflows and reservation drift with zero PII in alerts or audits.
- Replay safety across pre-patch and patched `LeaveRequestWorkflow` histories is guaranteed by `workflow.patched` and verified via `temporalio.worker.Replayer`.
- Delayed or multi-timezone accrual/carry-forward runs always credit the intended tenant-local period and recover missed same-year months idempotently.
