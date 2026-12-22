# ADR 017: Database-Level Attendance Month-Lock Trigger & Append-Only Month Locks

- **Status**: Decided (Builds on ADR 002 and ADR 009)
- **Date**: 2026-12-22
- **Findings**: `P2-14`, `P2-41`, `P3-30`, `P3-02`

## Context

Stage 6 (ADR 009) enforced attendance month locking exclusively in FastAPI application code (`_assert_month_unlocked` and `WHERE locked IS FALSE`), leaving four defense-in-depth gaps:

1. **No Database-Level Enforcement (`P2-14`):** Any direct `agentic_hr_app` SQL statement, future background worker, or leave approval path could insert, update, or delete rows inside a locked month or overwrite `attendance.locked = true` rows.
2. **Mutable Month-Lock Records (`P2-14`):** `agentic_hr_app` held `UPDATE` and `DELETE` grants on `public.attendance_month_locks`, allowing runtime deletion of a lock record.
3. **Post-Lock Flush & Race Ordering (`P2-14`):** Under SQLAlchemy `autoflush=False`, `approval_service.decide_approval` updated `approval.status = 'approved'` in memory without flushing before executing `_apply_attendance_post_lock_edit_decision`, and concurrent `lock_month` vs. `check_in` calls lacked per-`(tenant_id, year_month)` advisory lock serialization.
4. **Companion Hardening (`P2-41`, `P3-30`, `P3-02`):** `leave_service.py` fell back to matching actors by email without a partial unique index on `(tenant_id, user_id)`; `leave_policy_engine._resolve_balance` fell back across calendar years; and `EmployeeService.list_employees` issued unescaped `ILIKE` queries without GIN trigram indexes.

## Decision

### 1. Trigger `public.enforce_attendance_month_lock()` (Migration `0030`)

Attach `trg_enforce_attendance_month_lock` (`BEFORE INSERT OR UPDATE OR DELETE ON public.attendance FOR EACH ROW`, `SECURITY INVOKER`, `SET search_path = pg_catalog, public`) enforcing:

1. **Maintainer Exemption:** Skips enforcement when `current_user <> 'agentic_hr_app'` (matching Migration `0017`'s `prevent_leave_ledger_modification` pattern for migrations and teardown).
2. **Safe GUC Verification (`app.post_lock_approval_id`):** Reads `NULLIF(btrim(current_setting('app.post_lock_approval_id', true)), '')`, validates a strict UUID regex **before** casting to `uuid` (so malformed values always raise `55000 ATTENDANCE_LOCKED`, never `22P02`), rejects cross-tenant `UPDATE`s, and checks `EXISTS (SELECT 1 FROM public.approvals a WHERE a.id = v_guc::uuid AND a.tenant_id = v_tenant_id AND a.approval_type = 'attendance.post_lock_edit' AND a.status = 'approved')`.
3. **Pure Lock Transition:** Permits `UPDATE` transitioning `OLD.locked IS FALSE` to `NEW.locked IS TRUE` only when `(to_jsonb(NEW) - 'locked' - 'updated_at') = (to_jsonb(OLD) - 'locked' - 'updated_at')`. Any other column mutation during lock transition raises `55000 ATTENDANCE_LOCKED`.
4. **Locked Row & Month Protection:** Rejects `UPDATE`/`DELETE` when `OLD.locked IS TRUE`, and rejects `INSERT`/`UPDATE`/`DELETE` when either `OLD.attendance_date` or `NEW.attendance_date` belongs to a month present in `public.attendance_month_locks` (unless authorized by step 2 or step 3).

### 2. Append-Only `public.attendance_month_locks` Grants

Migration `0030` executes `REVOKE UPDATE, DELETE ON TABLE public.attendance_month_locks FROM agentic_hr_app;`, restricting runtime access strictly to `{"INSERT", "SELECT"}` (enforced by `test_database_grants.py`). `downgrade()` restores `UPDATE, DELETE` and drops the trigger/function cleanly.

### 3. Governed Post-Lock Path, Advisory Locks & HTTP 409 Mapping

- **`approval_service.py`:** `decide_approval` and `_apply_attendance_post_lock_edit_decision` explicitly flush `approval.status = 'approved'` first, execute `SELECT set_config('app.post_lock_approval_id', :approval_id, true)`, perform the `Attendance` write and `await db.flush()` inside `try:`, and reset the GUC to `''` inside `finally:` (ignoring `PendingRollbackError` and `DBAPIError` SQLSTATE `25P02` only so `55000` is never masked).
- **`attendance_service.py`:** `_assert_month_unlocked` acquires `pg_advisory_xact_lock_shared` and `lock_month` acquires exclusive `pg_advisory_xact_lock` using a deterministic signed 64-bit SHA-256 key scoped to `attendance-lock:{tenant_id}:{year_month}`. `lock_month` inserts `AttendanceMonthLock` first and updates only `locked = true, updated_at = now_utc` where `locked IS FALSE`.
- **`core/errors.py`:** Maps `sqlalchemy.exc.DBAPIError` matching SQLSTATE `55000` (on `exc.orig` or `exc.orig.__cause__`) and `"ATTENDANCE_LOCKED"` to HTTP `409 Conflict` (`code="ATTENDANCE_MONTH_LOCKED"`).
- **`leave_service.py`:** `approve_leave_request_phase1_in_tx` partitions `working_dates` against `attendance_month_locks` and locked `Attendance` rows, skips locked dates on upsert, records `skipped_locked_dates` (ISO dates only) in `leave.approved` audit details, and sends deduped IDs-only `system` notifications to Owner / HR Head recipients.

### 4. Concurrent Uniqueness & Trigram Search Indexes (Migration `0030`)

Migration `0030` verifies zero duplicate non-null `(tenant_id, user_id)` pairs (reporting counts only) and builds `uq_employees_tenant_user`, `ix_employees_full_name_trgm`, `ix_employees_email_trgm`, `ix_employees_employee_code_trgm`, `ix_employees_job_title_trgm`, and `ix_departments_name_trgm` via `create_index_concurrently` (`pg_trgm` is retained on downgrade because Migration `0016` depends on it).

## Consequences

- Payroll-locked attendance rows and months are protected directly inside PostgreSQL against runtime bugs and bypasses, with zero env-flag backdoors.
- Post-lock corrections remain strictly gated behind Stage 2 `attendance.post_lock_edit` approvals using transaction-local GUC authorization.
- Leave approvals spanning locked months complete cleanly without failing while surfacing exact skipped ISO dates to HR via audit logs and deduped notifications.
