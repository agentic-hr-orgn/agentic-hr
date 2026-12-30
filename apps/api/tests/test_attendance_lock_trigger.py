"""
Paired Regression & Adversarial Tests for P2-14 (DB-Level Attendance Month-Lock Trigger):
- Every DB-level protection assertion connects strictly as `agentic_hr_app` (`APP_DB_URL` via
  `get_contexted_connection` with tenant GUC set), because triggers exempt `agentic_hr_migrator`.
- Verifies UPDATE/DELETE locked row, INSERT into locked month, pure lock transition vs dirty
  transition, valid approved `attendance.post_lock_edit` GUC vs all 6 invalid GUC cases
  (missing, malformed non-UUID raising 55000 not 22P02, pending, cross-tenant, wrong
  approval_type, random UUID), append-only `attendance_month_locks`, migrator cleanup,
  FastAPI DBAPIError -> HTTP 409 `ATTENDANCE_MONTH_LOCKED`, all Phase A writers,
  leave approval skipping locked dates with audit + deduped HR notification, and
  concurrent `lock_month` vs `check_in` race.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.errors import register_error_handlers
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.schemas.attendance import AttendanceCheckInRequest
from app.schemas.leave import LeaveRequestCreateRequest
from app.services.attendance_seed import seed_three_months_attendance
from app.services.attendance_service import AttendanceService
from app.services.leave_service import LeaveService
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    get_contexted_connection,
)


async def _setup_globex_emp_and_lock(
    *,
    globex,
    year_month: str = "2026-08",
) -> dict[str, str]:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tbl in (
            "notifications",
            "outbox_events",
            "sheets_sync_queue",
            "attendance",
            "attendance_month_locks",
            "leave_requests",
            "leave_ledger",
            "leave_balances",
            "leave_types",
            "holidays",
            "work_week",
            "approvals",
            "employees",
            "departments",
        ):
            await conn.execute(
                f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;",
                globex.tenant_id,
            )

        dept_id = str(
            await conn.fetchval(
                "INSERT INTO public.departments (tenant_id, name, code) "
                "VALUES ($1::uuid, 'Trigger Dept', 'TRG') RETURNING id;",
                globex.tenant_id,
            )
        )
        mgr_emp_id = str(
            await conn.fetchval(
                """
                INSERT INTO public.employees (
                    tenant_id, user_id, employee_code, full_name, email,
                    department_id, job_title, employment_type, join_date, status
                )
                VALUES (
                    $1::uuid, $2::uuid, 'GLX-TRG-M', 'Trigger Manager',
                    'trg.mgr@globex-corp.example', $3::uuid,
                    'Manager', 'full_time', '2023-01-01', 'active'
                )
                RETURNING id;
                """,
                globex.tenant_id,
                globex.manager.user_id,
                dept_id,
            )
        )
        emp_id = str(
            await conn.fetchval(
                """
                INSERT INTO public.employees (
                    tenant_id, user_id, employee_code, full_name, email,
                    department_id, manager_id, job_title, employment_type, join_date, status
                )
                VALUES (
                    $1::uuid, $2::uuid, 'GLX-TRG-E', 'Trigger Employee',
                    'trg.emp@globex-corp.example', $3::uuid, $4::uuid,
                    'Engineer', 'full_time', '2023-01-01', 'active'
                )
                RETURNING id;
                """,
                globex.tenant_id,
                globex.employee.user_id,
                dept_id,
                mgr_emp_id,
            )
        )
        await conn.execute(
            """
            INSERT INTO public.work_week (
                tenant_id, weekend_days, probation_months, max_team_absent_pct,
                min_team_present, backup_approver_user_id, check_in_enabled
            )
            VALUES ($1::uuid, '["Saturday", "Sunday"]'::jsonb, 3, 60.00, 1, $2::uuid, true);
            """,
            globex.tenant_id,
            globex.owner.user_id,
        )
        att_id = str(
            await conn.fetchval(
                """
                INSERT INTO public.attendance (
                    tenant_id, employee_id, attendance_date, status, source, locked
                )
                VALUES ($1::uuid, $2::uuid, '2026-08-03', 'PRESENT', 'check_in', true)
                RETURNING id;
                """,
                globex.tenant_id,
                emp_id,
            )
        )
        unlocked_att_id = str(
            await conn.fetchval(
                """
                INSERT INTO public.attendance (
                    tenant_id, employee_id, attendance_date, status, source, locked
                )
                VALUES ($1::uuid, $2::uuid, '2026-08-04', 'PRESENT', 'check_in', false)
                RETURNING id;
                """,
                globex.tenant_id,
                emp_id,
            )
        )
        await conn.execute(
            """
            INSERT INTO public.attendance_month_locks (
                tenant_id, year_month, locked_by, employee_count, record_count
            )
            VALUES ($1::uuid, $2, $3::uuid, 2, 2);
            """,
            globex.tenant_id,
            year_month,
            globex.owner.user_id,
        )
        return {
            "dept_id": dept_id,
            "mgr_emp_id": mgr_emp_id,
            "emp_id": emp_id,
            "att_id": att_id,
            "unlocked_att_id": unlocked_att_id,
        }
    finally:
        await conn.close()


async def _teardown_globex(tenant_id: str) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tbl in (
            "notifications",
            "outbox_events",
            "sheets_sync_queue",
            "attendance",
            "attendance_month_locks",
            "leave_requests",
            "leave_ledger",
            "leave_balances",
            "leave_types",
            "holidays",
            "work_week",
            "approvals",
            "employees",
            "departments",
        ):
            await conn.execute(f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", tenant_id)
    finally:
        await conn.close()


def _assert_attendance_locked_exc(exc_info: pytest.ExceptionInfo[BaseException]) -> None:
    err = exc_info.value
    sqlstate = getattr(err, "sqlstate", None)
    assert sqlstate == "55000", f"Expected SQLSTATE 55000, got {sqlstate!r}: {err}"
    assert "ATTENDANCE_LOCKED" in str(err)


@pytest.mark.asyncio
async def test_01_trigger_blocks_direct_app_mutations_and_month_lock_dml(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Connected as `agentic_hr_app`, locked rows, locked months, and month_locks DML must fail."""
    globex = isolation_context.company_b
    ids = await _setup_globex_emp_and_lock(globex=globex)
    try:
        # 1. UPDATE locked row -> 55000 ATTENDANCE_LOCKED
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.PostgresError) as exc_upd:
                await app_conn.execute(
                    "UPDATE public.attendance SET status = 'ABSENT' WHERE id = $1::uuid;",
                    ids["att_id"],
                )
            _assert_attendance_locked_exc(exc_upd)
        finally:
            await app_conn.close()

        # 2. DELETE locked row -> 55000 ATTENDANCE_LOCKED
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.PostgresError) as exc_del:
                await app_conn.execute(
                    "DELETE FROM public.attendance WHERE id = $1::uuid;",
                    ids["att_id"],
                )
            _assert_attendance_locked_exc(exc_del)
        finally:
            await app_conn.close()

        # 3. INSERT into locked month -> 55000 ATTENDANCE_LOCKED
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.PostgresError) as exc_ins:
                await app_conn.execute(
                    """
                    INSERT INTO public.attendance (
                        tenant_id, employee_id, attendance_date, status, source, locked
                    )
                    VALUES ($1::uuid, $2::uuid, '2026-08-05', 'PRESENT', 'check_in', false);
                    """,
                    globex.tenant_id,
                    ids["emp_id"],
                )
            _assert_attendance_locked_exc(exc_ins)
        finally:
            await app_conn.close()

        # 4. Dirty lock transition (false -> true while mutating status) -> 55000 ATTENDANCE_LOCKED
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.PostgresError) as exc_dirty:
                await app_conn.execute(
                    "UPDATE public.attendance SET locked = true, status = 'ABSENT' WHERE id = $1::uuid;",
                    ids["unlocked_att_id"],
                )
            _assert_attendance_locked_exc(exc_dirty)
        finally:
            await app_conn.close()

        # 5. Pure lock transition (false -> true changing only locked and updated_at) -> SUCCEEDS
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            await app_conn.execute(
                "UPDATE public.attendance SET locked = true, updated_at = NOW() WHERE id = $1::uuid;",
                ids["unlocked_att_id"],
            )
            await app_conn.execute("COMMIT;")
        finally:
            await app_conn.close()

        # 6. attendance_month_locks UPDATE & DELETE denied to agentic_hr_app
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn.execute(
                    "UPDATE public.attendance_month_locks SET record_count = 99 WHERE tenant_id = $1::uuid;",
                    globex.tenant_id,
                )
        finally:
            await app_conn.close()

        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn.execute(
                    "DELETE FROM public.attendance_month_locks WHERE tenant_id = $1::uuid;",
                    globex.tenant_id,
                )
        finally:
            await app_conn.close()
    finally:
        await _teardown_globex(globex.tenant_id)


@pytest.mark.asyncio
async def test_02_post_lock_guc_validation_matrix_and_approval_flow(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Tests valid approved `attendance.post_lock_edit` GUC and all 6 invalid GUC cases:
    (i) no GUC, (ii) malformed non-UUID GUC (must raise 55000 not 22P02),
    (iii) pending approval, (iv) other tenant's approval, (v) wrong approval_type,
    (vi) random UUID.
    """
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    ids = await _setup_globex_emp_and_lock(globex=globex)
    acme_approval_id = str(uuid.uuid4())
    try:
        admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            pending_id = str(
                await admin_conn.fetchval(
                    """
                    INSERT INTO public.approvals (
                        tenant_id, approval_type, current_revision, payload,
                        requester_id, approver_role, status
                    )
                    VALUES ($1::uuid, 'attendance.post_lock_edit', 1, '{}'::jsonb,
                            $2::uuid, 'hr_head', 'pending')
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.manager.user_id,
                )
            )
            wrong_type_id = str(
                await admin_conn.fetchval(
                    """
                    INSERT INTO public.approvals (
                        tenant_id, approval_type, current_revision, payload,
                        requester_id, approver_role, status
                    )
                    VALUES ($1::uuid, 'leave_request', 1, '{}'::jsonb,
                            $2::uuid, 'hr_head', 'approved')
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.manager.user_id,
                )
            )
            valid_id = str(
                await admin_conn.fetchval(
                    """
                    INSERT INTO public.approvals (
                        tenant_id, approval_type, current_revision, payload,
                        requester_id, approver_role, status
                    )
                    VALUES ($1::uuid, 'attendance.post_lock_edit', 1, $2::jsonb,
                            $3::uuid, 'hr_head', 'approved')
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    json.dumps({"employee_id": ids["emp_id"], "attendance_date": "2026-08-03"}),
                    globex.manager.user_id,
                )
            )
            valid_insert_id = str(
                await admin_conn.fetchval(
                    """
                    INSERT INTO public.approvals (
                        tenant_id, approval_type, current_revision, payload,
                        requester_id, approver_role, status
                    )
                    VALUES ($1::uuid, 'attendance.post_lock_edit', 1, $2::jsonb,
                            $3::uuid, 'hr_head', 'approved')
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    json.dumps({"employee_id": ids["emp_id"], "attendance_date": "2026-08-06"}),
                    globex.manager.user_id,
                )
            )
            other_emp_locked_att_id = str(
                await admin_conn.fetchval(
                    """
                    INSERT INTO public.attendance (
                        tenant_id, employee_id, attendance_date, status, source, locked
                    )
                    VALUES ($1::uuid, $2::uuid, '2026-08-03', 'PRESENT', 'check_in', true)
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    ids["mgr_emp_id"],
                )
            )
            await admin_conn.execute(
                """
                INSERT INTO public.approvals (
                    id, tenant_id, approval_type, current_revision, payload,
                    requester_id, approver_role, status
                )
                VALUES ($1::uuid, $2::uuid, 'attendance.post_lock_edit', 1, '{}'::jsonb,
                        $3::uuid, 'hr_head', 'approved');
                """,
                acme_approval_id,
                acme.tenant_id,
                acme.owner.user_id,
            )
        finally:
            await admin_conn.close()

        invalid_gucs = (
            None,
            "not-a-valid-uuid!!",
            pending_id,
            acme_approval_id,
            wrong_type_id,
            str(uuid.uuid4()),
        )
        for bad_guc in invalid_gucs:
            app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
            try:
                if bad_guc is not None:
                    await app_conn.execute(
                        "SELECT set_config('app.post_lock_approval_id', $1, true);",
                        bad_guc,
                    )
                with pytest.raises(asyncpg.exceptions.PostgresError) as exc_info:
                    await app_conn.execute(
                        "UPDATE public.attendance SET status = 'ABSENT' WHERE id = $1::uuid;",
                        ids["att_id"],
                    )
                _assert_attendance_locked_exc(exc_info)
            finally:
                await app_conn.close()

        # Row-bound approval enforcement (Migration 0031): approval for (emp_id, 2026-08-03)
        # MUST NOT unlock (mgr_emp_id, 2026-08-03), (emp_id, 2026-08-06), or a row-identity rewrite.
        for label, stmt, params in (
            (
                "different_employee_same_date",
                "UPDATE public.attendance SET status = 'ABSENT' WHERE id = $1::uuid;",
                (other_emp_locked_att_id,),
            ),
            (
                "same_employee_different_date_insert",
                """
                INSERT INTO public.attendance (
                    tenant_id, employee_id, attendance_date, status, source, locked
                )
                VALUES ($1::uuid, $2::uuid, '2026-08-06', 'WFH', 'post_lock_edit', true);
                """,
                (globex.tenant_id, ids["emp_id"]),
            ),
            (
                "mutate_employee_id_to_match_approval",
                "UPDATE public.attendance SET employee_id = $1::uuid, status = 'ABSENT' WHERE id = $2::uuid;",
                (ids["emp_id"], other_emp_locked_att_id),
            ),
            (
                "mutate_attendance_date_to_match_approval",
                "UPDATE public.attendance SET attendance_date = '2026-08-03', status = 'ABSENT' WHERE id = $1::uuid;",
                (ids["unlocked_att_id"],),
            ),
        ):
            app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
            try:
                await app_conn.execute(
                    "SELECT set_config('app.post_lock_approval_id', $1, true);",
                    valid_id,
                )
                with pytest.raises(asyncpg.exceptions.PostgresError) as row_exc:
                    await app_conn.execute(stmt, *params)
                _assert_attendance_locked_exc(row_exc)
            finally:
                await app_conn.close()

        # Valid row-bound approved GUCs allow matching UPDATE and INSERT in locked month
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            await app_conn.execute(
                "SELECT set_config('app.post_lock_approval_id', $1, true);",
                valid_id,
            )
            await app_conn.execute(
                "UPDATE public.attendance SET status = 'ABSENT', source = 'post_lock_edit' WHERE id = $1::uuid;",
                ids["att_id"],
            )
            await app_conn.execute(
                "SELECT set_config('app.post_lock_approval_id', $1, true);",
                valid_insert_id,
            )
            await app_conn.execute(
                """
                INSERT INTO public.attendance (
                    tenant_id, employee_id, attendance_date, status, source, locked
                )
                VALUES ($1::uuid, $2::uuid, '2026-08-06', 'WFH', 'post_lock_edit', true);
                """,
                globex.tenant_id,
                ids["emp_id"],
            )
            await app_conn.execute("COMMIT;")
        finally:
            await app_conn.close()

        # Full end-to-end API post-lock edit flow (flush ordering + GUC set/reset)
        mgr_h = {"Authorization": f"Bearer {globex.manager.token}"}
        owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
        req_edit = await async_client.post(
            "/api/v1/attendance/post-lock-edit",
            headers=mgr_h,
            json={
                "employee_id": ids["emp_id"],
                "attendance_date": "2026-08-03",
                "new_status": "HALF_DAY",
                "notes": "Verified post-lock correction",
                "reason": "Payroll adjustment confirmed",
                "approver_role": "hr_head",
            },
        )
        assert req_edit.status_code == 201, req_edit.text
        approval_id = req_edit.json()["approval_id"]

        app_resp = await async_client.post(
            f"/api/v1/approvals/{approval_id}/approve",
            headers=owner_h,
            json={"reason": "Approved by owner"},
        )
        assert app_resp.status_code == 200, app_resp.text
        assert app_resp.json()["status"] == "approved"
    finally:
        await _teardown_globex(globex.tenant_id)
        admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await admin_conn.execute(
                "DELETE FROM public.approvals WHERE id = $1::uuid;",
                acme_approval_id,
            )
        finally:
            await admin_conn.close()


@pytest.mark.asyncio
async def test_03_leave_approval_in_locked_month_skips_locked_dates_and_notifies_hr(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Approving a leave request spanning a locked month MUST succeed, skip attendance upserts
    on locked dates, record `skipped_locked_dates` (ISO dates only) in `audit_logs`, and
    emit a deduped `system` notification to active Owner / HR Head recipients.
    """
    globex = isolation_context.company_b
    await _setup_globex_emp_and_lock(globex=globex, year_month="2026-08")
    try:
        emp_ctx = AuthenticatedUserContext(
            tenant_id=globex.tenant_id,
            clerk_org_id=globex.clerk_org_id,
            tenant_name=globex.name,
            user_id=globex.employee.user_id,
            clerk_user_id=globex.employee.clerk_user_id,
            email=globex.employee.email,
            role="employee",
            is_hr_head=False,
            is_payroll_admin=False,
        )
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
            leave_req = await LeaveService.submit_leave_request(
                db,
                emp_ctx,
                LeaveRequestCreateRequest(
                    leave_type_code="annual",
                    start_date=date(2026, 8, 5),
                    end_date=date(2026, 8, 6),
                    reason="Emergency leave in locked month",
                    as_of_date=date(2026, 8, 1),
                    start_workflow=False,
                ),
            )

        # Approve directly (must skip locked dates 2026-08-05 and 2026-08-06 instead of crashing)
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.owner.clerk_user_id)
            res = await LeaveService.approve_leave_request(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                request_id=leave_req.id,
                decided_by=globex.owner.user_id,
                clerk_user_id=globex.owner.clerk_user_id,
            )
        assert res["status"] == "approved"

        admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            att_cnt = await admin_conn.fetchval(
                """
                SELECT count(*) FROM public.attendance
                WHERE tenant_id = $1::uuid AND leave_request_id = $2::uuid;
                """,
                globex.tenant_id,
                str(leave_req.id),
            )
            assert att_cnt == 0

            audit_details_raw = await admin_conn.fetchval(
                """
                SELECT details FROM public.audit_logs
                WHERE tenant_id = $1::uuid AND action = 'leave.approved'
                  AND target_id = $2;
                """,
                globex.tenant_id,
                str(leave_req.id),
            )
            assert audit_details_raw is not None
            details = (
                json.loads(audit_details_raw)
                if isinstance(audit_details_raw, str)
                else audit_details_raw
            )
            assert details.get("skipped_locked_dates") == ["2026-08-05", "2026-08-06"]

            notif_rows = await admin_conn.fetch(
                """
                SELECT category, title, message, dedupe_key
                FROM public.notifications
                WHERE tenant_id = $1::uuid
                  AND dedupe_key LIKE $2;
                """,
                globex.tenant_id,
                f"leave:approved_locked_month:{leave_req.id}:%",
            )
            assert len(notif_rows) >= 1
            for nrow in notif_rows:
                assert nrow["category"] == "system"
                assert "2026-08-05" in nrow["message"]
                assert "2026-08-06" in nrow["message"]
                assert "Trigger Employee" not in nrow["message"]
                assert "trg.emp@globex-corp.example" not in nrow["message"]
        finally:
            await admin_conn.close()
    finally:
        await _teardown_globex(globex.tenant_id)


@pytest.mark.asyncio
async def test_04_dbapi_error_handler_maps_attendance_locked_to_409(
    isolation_context: MultiTenantTestContext,
) -> None:
    """FastAPI's registered DBAPIError handler maps 55000 ATTENDANCE_LOCKED -> HTTP 409."""
    globex = isolation_context.company_b
    ids = await _setup_globex_emp_and_lock(globex=globex)
    try:
        mini_app = FastAPI()
        register_error_handlers(mini_app)

        @mini_app.post("/probe-lock-error")
        async def _probe() -> None:
            async with AsyncSessionLocal() as db:
                await set_tenant_context(db, globex.tenant_id, globex.owner.clerk_user_id)
                await db.execute(
                    text("UPDATE public.attendance SET status = 'ABSENT' WHERE id = :id"),
                    {"id": ids["att_id"]},
                )
                await db.flush()

        transport = httpx.ASGITransport(app=mini_app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/probe-lock-error")
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "ATTENDANCE_MONTH_LOCKED"
    finally:
        await _teardown_globex(globex.tenant_id)


@pytest.mark.asyncio
async def test_05_concurrent_lock_month_vs_check_in_race(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Concurrent `lock_month('2026-07')` and `check_in('2026-07-15')` serialize cleanly via
    advisory locks + trigger: either check_in completes before lock (and becomes locked=True)
    or check_in fails with HTTP 409 `ATTENDANCE_MONTH_LOCKED`. Zero unlocked rows may remain.
    """
    globex = isolation_context.company_b
    await _setup_globex_emp_and_lock(globex=globex, year_month="2026-08")
    try:
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.owner.user_id)
            await seed_three_months_attendance(
                db,
                tenant_id=globex.tenant_id,
                year_months=["2026-07"],
                actor_id=globex.owner.user_id,
            )
            await db.commit()

        owner_ctx = AuthenticatedUserContext(
            tenant_id=globex.tenant_id,
            clerk_org_id=globex.clerk_org_id,
            tenant_name=globex.name,
            user_id=globex.owner.user_id,
            clerk_user_id=globex.owner.clerk_user_id,
            email=globex.owner.email,
            role="owner",
            is_hr_head=True,
            is_payroll_admin=False,
        )
        emp_ctx = AuthenticatedUserContext(
            tenant_id=globex.tenant_id,
            clerk_org_id=globex.clerk_org_id,
            tenant_name=globex.name,
            user_id=globex.employee.user_id,
            clerk_user_id=globex.employee.clerk_user_id,
            email=globex.employee.email,
            role="employee",
            is_hr_head=False,
            is_payroll_admin=False,
        )

        async def _do_lock() -> str:
            async with AsyncSessionLocal() as db:
                await set_tenant_context(db, globex.tenant_id, globex.owner.clerk_user_id)
                await AttendanceService.lock_month(db, actor=owner_ctx, year_month="2026-07")
                return "locked"

        async def _do_check_in() -> str:
            async with AsyncSessionLocal() as db:
                await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
                try:
                    await AttendanceService.check_in(
                        db,
                        actor=emp_ctx,
                        payload=AttendanceCheckInRequest(target_date=date(2026, 7, 15)),
                    )
                    return "checked_in"
                except DBAPIError as exc:
                    if "ATTENDANCE_LOCKED" in str(exc):
                        return "blocked_409"
                    raise
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 409:
                        return "blocked_409"
                    raise

        lock_res, ci_res = await asyncio.gather(_do_lock(), _do_check_in())
        assert lock_res == "locked"
        assert ci_res in ("checked_in", "blocked_409")

        admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            unlocked_cnt = await admin_conn.fetchval(
                """
                SELECT count(*) FROM public.attendance
                WHERE tenant_id = $1::uuid
                  AND attendance_date >= '2026-07-01'
                  AND attendance_date <= '2026-07-31'
                  AND locked IS FALSE;
                """,
                globex.tenant_id,
            )
            assert unlocked_cnt == 0
        finally:
            await admin_conn.close()
    finally:
        await _teardown_globex(globex.tenant_id)
