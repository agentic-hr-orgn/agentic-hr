# ADR 015: Production Outbox Event Router, Bounded Fake Memory & Outbox-Driven Leave Calendar Sync

- **Status**: Decided (Builds on ADR 002, ADR 004, ADR 006, ADR 009, and ADR 011)
- **Date**: 2026-12-18
- **Findings**: `P1-12`, `P2-10`, `P3-10`, `P2-42`, `P3-09`

## Context

Stages 2–6 introduced `OutboxPublisherWorker` (`apps/api/app/services/outbox_publisher.py`) and Stage 6 leave approval/cancellation (`apps/api/app/services/leave_service.py`), leaving five production gaps:

1. **Fake-Only Outbox Dispatcher & Unbounded Memory (`P1-12`):** `publish_single_event` defaulted unconditionally to `default_fake_dispatcher.dispatch`, causing `approval.*` events to dead-letter when `USE_FAKE_INTEGRATIONS=false` and domain events to be marked `published` in memory without executing real handlers, while `FakeEventDispatcher` grew `dispatched_events` and `delivered_event_ids` without bound.
2. **Swallowed Post-Commit Calendar Failures (`P2-10`):** `LeaveService.approve_leave_request` executed `CalendarSchedulingService.create_event` inline inside a `try/except Exception` block after Phase 1 commit, silently dropping transient Google Calendar outages with no retry path or user-visible status.
3. **Timed Multi-Week Calendar Blocking (`P3-10`):** Leave approval created a single timed `09:00`–`17:00` event spanning `start_date..end_date`, blocking weekends and public holidays across multi-day spans and emitting Google Meet links by default.
4. **Missing Calendar Cleanup on Cancellation (`P2-42`):** Cancelling an approved leave reversed `leave_balances` and `attendance` rows but left Google Calendar events intact.
5. **Non-Atomic Leave Outbox Deduplication (`P3-09`):** `_enqueue_leave_outbox_once` performed a `SELECT ... LIMIT 1` before `INSERT`, allowing concurrent calls to insert duplicate outbox rows.

---

## Decision

### 1. Production `OutboxEventRouter`, Transaction Isolation & Dead-Letter Alerts (`P1-12`)

- **Default Dispatcher Selection (`get_default_dispatcher`):** Returns `default_fake_dispatcher.dispatch` **only** when `USE_FAKE_INTEGRATIONS` is `True`; otherwise returns `OutboxEventRouter.dispatch`.
- **Bounded `FakeEventDispatcher`:** Caps `dispatched_events` (`collections.deque(maxlen=1000)`) and `delivered_event_ids` (bounded `OrderedDict` LRU of `1,000` entries).
- **Exact-Match Precedence & Isolated Tenant Sessions:** `OutboxEventRouter` resolves exact handlers before longest-prefix handlers (`"approval."`) and invokes every handler inside a **fresh** `AsyncSessionLocal` session (`set_tenant_context(handler_session, str(event.tenant_id))`) strictly separate from `OutboxPublisherWorker`'s claim/status transaction so zero `SKIP LOCKED` locks or uncommitted domain writes are held during external I/O.
- **AST Adapter Boundary (`test_t5`):** `outbox_dispatcher.py` calls high-level `CalendarSchedulingService` and `EmailDeliveryService` only—never `app.integrations.factory` or raw Google/Fake clients.
- **Fail-Closed Unknown Types & Error Taxonomy:** Unmatched events are acknowledged only when matching `INFORMATIONAL_EVENT_PREFIXES` (`ticket.`, `policy.`, `leave.requested`, `leave.escalated`, `leave.approved`, `leave.rejected`, `leave.expired`, `leave.cancelled`, `leave.duplicate_suppressed`, `sheets.`, `attendance.month_locked`, `onboarding.tenant.launched`); unknown event types fail closed with `PermanentDeliveryError("no_handler")`. Connector errors map deterministically (`429`/`5xx`/timeout/Calendar `outcome_unknown` -> `TransientDeliveryError`; `401`/invalid arg/read-only/missing credential -> `PermanentDeliveryError`; `approval.*` treats `unknown_outcome` as published-with-audit and never auto-resends).
- **Worker Startup Assertion & Dead-Letter Alerts:** `worker.py` validates `assert_required_handlers_registered()` at startup. Terminal `failed` transitions emit IDs-only `outbox.dead_letter` audit rows and deduped `system` notifications to tenant Owners and HR Heads with zero payload PII.

### 2. Outbox-Driven Leave Calendar Sync, Pure Working-Date Spans & Cancellation (`P2-10`, `P3-10`, `P2-42`)

- **Atomic Enqueue Without PII:** `approve_leave_request_phase1_in_tx` groups the exact `compute_working_dates(...)` list via `group_working_dates_into_spans` (`apps/api/app/services/leave_calendar_spans.py`) and atomically enqueues `calendar.event.requested` with `{"leave_request_id": ..., "spans": [...]}` (zero employee names, emails, or free text).
- **All-Day Date-Only Exclusive-End Events:** Full-day spans create one Google Calendar event per contiguous span with `all_day=True`, `add_meet_link=False`, tenant IANA timezone, `start={"date": "YYYY-MM-DD"}`, and exclusive `end={"date": (end_date + 1 day).isoformat()}` (no `dateTime` or `timeZone` inside `start`/`end`) via shared `_resolve_all_day_dates`. Half-day requests remain timed (`09:00`–`13:00` / `13:00`–`17:00`, `add_meet_link=False`).
- **Visible Sync Status & HR Retry:** `leave_requests.calendar_event_ids` (`JSONB`, Migration `0028`) persists all span IDs (retaining `calendar_event_id = ids[0]` for compatibility). `LeaveRequestResponse` exposes `calendar_event_ids` and `calendar_sync` (`pending | synced | failed | not_applicable`). `POST /api/v1/leave/requests/{id}/calendar/retry` (`require_hr_head`) resets a `failed` `calendar.event.requested` row to `pending` and audits `leave.calendar_retry_requested`.
- **Cancellation Cleanup (`P2-42`):** `cancel_approved_leave` atomically enqueues `calendar.event.cancel_requested`. Its handler marks any `pending`/`failed` `calendar.event.requested` row as `published` (`last_error="cancelled_before_sync"`), cancels all recorded Calendar event IDs (treating HTTP `404` and `410` as idempotent success), and clears `calendar_event_ids = []` and `calendar_event_id = None`.

### 3. Atomic Database Uniqueness (`P3-09`, Migration `0028`)

- Migration `0028` adds `leave_requests.calendar_event_ids`, deduplicates any historical leave/calendar outbox rows (`leave.duplicate_suppressed`), and builds partial unique index `uq_outbox_leave_event_once` concurrently on `(tenant_id, event_type, (event_payload->>'leave_request_id')) WHERE event_payload ? 'leave_request_id' AND (event_type LIKE 'leave.%' OR event_type LIKE 'calendar.event.%') AND event_type <> 'leave.duplicate_suppressed'`.
- `_enqueue_leave_outbox_once` executes a single `INSERT ... ON CONFLICT DO NOTHING RETURNING id` with zero prior `SELECT`.

---

## Consequences

- Leave approval and cancellation remain fast, atomic PostgreSQL transactions decoupled from Google Calendar availability, with full transient retry, permanent-failure visibility, and HR manual retry.
- Live workers enforce strict handler registration at startup, bound in-memory fake state, and alert Owners/HR Heads on dead letters without leaking PII.
