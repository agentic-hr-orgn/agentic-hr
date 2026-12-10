# ADR 012: Tenant Spreadsheet Registry, 3-Phase Sync Engine, Scheduled Fan-Out & Authoritative Drift Reconcile

Status: Decided (Builds on ADR 002, ADR 005, ADR 006, and ADR 011)
Date: 2026-12-09

## Context

Sprint 1 security hardening and ADR 011 identified four systemic gaps in Google Sheets synchronization and drift reconciliation (`P1-10`, `P2-27`, `P2-28`, `P2-35`, `P2-36`):

1. **Missing Tenant Spreadsheet Registry & Placeholder IDs (`P2-35`):** `SheetsSyncService.enqueue_sync`, `enqueue_attendance_sync`, and `enqueue_leave_tracker_sync` stored hard-coded placeholder IDs (`default_employee_directory`, `default_leave_tracker`, `default_attendance_tracker`, `fake_sheet_employee_directory`) in `sheets_sync_queue` and had no database registry mapping tenant purposes to real Google Spreadsheet IDs.
2. **Heuristic Ownership Checks (`P2-36`):** `verify_tenant_spreadsheet_ownership` and `resolve_tenant_default_spreadsheet` searched across 4 tables (`drive_files`, `sheets_sync_queue`, `sheets_drift_logs`, `onboarding_state`), allowing stale queue placeholders to authorize arbitrary IDs, while REST `/sheets/sync` accepted unvalidated caller-supplied `spreadsheet_id` values.
3. **Unsafe Unbatched Sync Loop (`P2-28`):** `process_sync_queue` called `append_rows` once per queue row inside an open transaction holding `FOR UPDATE SKIP LOCKED` locks, turning every `update` and `delete` into a duplicate appended row and risking duplicate rows on post-send timeouts.
4. **No Background Fan-Out & Synthetic Reconcile (`P2-27`, `P1-10`):** Queue drain and drift reconcile had no Temporal schedules, and `reconcile_drift` compared Sheets against hard-coded `synthetic_profiles` (`EMP-001`..`EMP-006`) instead of `public.employees` / `public.pub_employees`.

---

## Decision

### 1. Authoritative `public.tenant_spreadsheets` Registry (`Migration 0023`)

- Every tenant's Google Sheets integration maps three canonical purposes (`employee_directory`, `leave_tracker`, `attendance`) to one provisioned Google Spreadsheet with three tabs (`Employees`, `Leave Tracker`, `Attendance`) and 7-column headers (`A1:G1`, with Column `G` = `Sync Key`).
- Enforced by Forced PostgreSQL RLS, partial unique index `uq_tenant_spreadsheets_active_purpose` on `(tenant_id, purpose) WHERE status = 'active'`, and least-privilege grants (`SELECT, INSERT, UPDATE` only for `agentic_hr_app` -- zero `DELETE` or `TRUNCATE`).
- Idempotent provisioning via `SheetsSyncService.ensure_tenant_spreadsheets` (`POST /api/v1/connectors/sheets/provision` for Owner / HR Head, `GET /api/v1/connectors/sheets/spreadsheets` for Owner / HR Head / Manager) commits prior DB state via `commit_and_reset_tenant` before calling `create_or_find_spreadsheet` and `ensure_headers`.
- Enqueueing when unprovisioned stores `spreadsheet_id = NULL` with `last_error = 'NO_SPREADSHEET_REGISTERED'`; manual `/sheets/sync` and `/sheets/reconcile` fail closed with HTTP `409 NO_SPREADSHEET_REGISTERED` when unprovisioned and HTTP `400 SPREADSHEET_NOT_REGISTERED` for unregistered caller-supplied IDs.
- All MCP ownership checks (`verify_tenant_spreadsheet_ownership`, `resolve_tenant_default_spreadsheet`) and service-layer `sync_rows` / `read_range` resolve strictly against active `public.tenant_spreadsheets` rows.

### 2. Deterministic `row_key` & 3-Phase Batched Sync Engine (`P2-28`)

- Queue rows carry deterministic `purpose` and `row_key` (`employee:<uuid>`, `leave_request:<uuid>`, `attendance:<emp_uuid>:<date>`, `attendance_month_lock:<YYYY-MM>`).
- `process_sync_queue` executes strictly in three phases:
  - **Phase 1 (Short Claim Transaction):** Reclaims expired leases (`status = 'processing' AND lease_expires_at < now()`, incrementing `attempts`), claims up to `batch_size` due rows via `FOR UPDATE SKIP LOCKED`, sets a 5-minute lease, snapshots rows to plain dataclasses, and calls `commit_and_reset_tenant` before any network I/O.
  - **Phase 2 (Zero Uncommitted Domain Writes):** Groups claimed items by `purpose`, coalesces multiple updates per `row_key` (last queued action wins), reads narrow Column `G` (`G2:G5001`, 5,000 rows/page) to map existing `row_key -> sheet_row_number`, executes one `batch_update_values(..., idempotent=True)` for matched keys (`A{r}:G{r}` upserts; `F{r} = "Removed"` only for deletes -- never deleting rows), and one multi-row `append_rows(..., idempotent=False)` for unmatched keys.
  - **Phase 3 (Short Per-Operation Outcome Transaction):** Tracks `completed_ids`, `requeue_ids`, `rate_limited_until`, and `failed_errors` per sub-operation so succeeded updates commit `'completed'` even if a later append hits `ConnectorOutcomeUnknownError`, `429`, or `401`. Uncertain appends remain `'pending'` so the next run reads Column `G` first and converts already-written rows into idempotent updates (zero duplicates).

### 3. Keyset-Paginated Temporal Fan-Out Schedules (`Migration 0024` & `P2-27`)

- Two narrow `SECURITY DEFINER` keyset discovery functions (`sheets_sync_due_tenant_ids`, `sheets_reconcile_due_tenant_ids`, owned by `agentic_hr_tenant_resolver` with `SET search_path = pg_catalog, pg_temp` and column-level `SELECT` on `public.tenants`) return active, non-suspended tenant UUIDs with zero 500-tenant cap.
- `SheetsSyncFanoutWorkflow` (`sheets-sync-fanout`, every 2 minutes, overlap `SKIP`) and `SheetsReconcileFanoutWorkflow` (`sheets-reconcile-nightly`, daily `02:00 Asia/Karachi`, overlap `SKIP`) process each page with concurrency `10` and `continue_as_new` after 50 pages.
- Activities map `ConnectorRateLimitError` to retryable `ApplicationError(next_retry_delay=retry_after)` and `ConnectorAuthExpiredError` to `ApplicationError(non_retryable=True)`.

### 4. Authoritative `pub_employees` Drift Reconcile (`P1-10`)

- `SHEETS_RECONCILE_ENABLED`, `SheetsReconcileDisabledError`, `MCPFeatureDisabledError`, and all `synthetic_profiles` are retired.
- `reconcile_drift` queries `public.pub_employees LEFT JOIN public.departments`, scans `Employees!A2:G` in 1,000-row pages (up to 20 pages / 20,000 rows, setting `scan_truncated=True` if more remain), patches only drifted `A..F` cells via `batch_update_values` (leaving Column `G` untouched), enqueues missing Postgres employees via `enqueue_sync`, and flags unknown Sync Keys or keyless rows as `flagged_for_human_review` without deleting or overwriting them.
- When `cred.is_read_only` is `True`, reconcile executes in detect-only mode with zero Sheet write calls.
- High drift (`> 20`), `scan_truncated`, `flagged_for_human_review > 0`, or reconcile failures emit `sheets.reconcile_alert` audit records (IDs + counts only) and deduped `system` notifications to tenant Owners and HR Heads.

---

## Consequences

- Zero placeholder spreadsheet IDs (`default_*`, `fake_sheet_*`) and zero synthetic fallback profiles remain in runtime code.
- External Sheets calls never run inside uncommitted domain transactions and never double-append on post-send timeouts.
- Multi-tenant fan-out scales beyond 500 tenants via deterministic keyset pagination while preserving Forced RLS and least-privilege grants.
