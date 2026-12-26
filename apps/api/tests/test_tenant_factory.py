"""
Ephemeral Tenant Factory & Isolated Outsider Tests (P2-04).

Verifies:
1. Two factory tenants are strictly isolated under Forced RLS as ``agentic_hr_app``.
2. ``with_employee_rows=True`` and ``with_employee_rows=False`` create expected rows.
3. ``isolated_outsider`` has zero memberships and receives HTTP 403 on a factory tenant.
4. Teardown removes tenant, employees, users, AND rows guarded by all three protective
   database triggers (``trg_audit_logs_immutable``, ``trg_leave_ledger_immutable``,
   ``trg_enforce_attendance_month_lock``) even after a simulated test exception, while
   leaving every trigger enabled afterwards.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import asyncpg
import httpx
import pytest

from tests.isolation_harness import (
    MIGRATION_DB_URL,
    assert_table_tenant_isolation,
    get_app_connection,
)
from tests.support.tenant_factory import (
    EphemeralTenant,
    IsolatedUser,
    create_ephemeral_tenant,
)


@pytest.mark.asyncio
async def test_01_factory_tenants_isolated_under_forced_rls() -> None:
    """Two factory tenants cannot see, modify, or insert into each other as agentic_hr_app."""
    t_a = await create_ephemeral_tenant(name_suffix="iso_a", with_employee_rows=True)
    t_b = await create_ephemeral_tenant(name_suffix="iso_b", with_employee_rows=True)
    try:
        conn = await get_app_connection()
        try:
            role_info = await conn.fetchrow(
                """
                SELECT rolsuper, rolbypassrls
                FROM pg_catalog.pg_roles
                WHERE rolname = current_user;
                """
            )
            assert role_info is not None
            assert role_info["rolsuper"] is False
            assert role_info["rolbypassrls"] is False
        finally:
            await conn.close()

        def _insert_employee_factory(target_tenant_id: str) -> tuple[str, list[object]]:
            tag = uuid.uuid4().hex[:8]
            sql = """
                INSERT INTO public.employees (
                    tenant_id, employee_code, full_name, email,
                    job_title, employment_type, join_date, status
                )
                VALUES (
                    $1::uuid, $2, 'Cross Tenant Probe', $3,
                    'Engineer', 'full_time', '2025-01-01', 'active'
                );
            """
            return sql, [target_tenant_id, f"X-{tag}", f"probe-{tag}@cross.example"]

        await assert_table_tenant_isolation(
            table_name="employees",
            company_a_tenant_id=t_a.tenant_id,
            company_b_tenant_id=t_b.tenant_id,
            company_a_row_id=t_a.employee_ids["owner"],
            company_b_row_id=t_b.employee_ids["owner"],
            insert_sql_factory=_insert_employee_factory,
        )
    finally:
        await t_a.cleanup()
        await t_b.cleanup()


@pytest.mark.asyncio
async def test_02_with_employee_rows_false_and_outsider_403(
    async_client: httpx.AsyncClient,
    ephemeral_tenant: EphemeralTenant,
    isolated_outsider: IsolatedUser,
) -> None:
    """Verifies fixture ergonomics, with_employee_rows=False, and outsider HTTP 403."""
    bare = await create_ephemeral_tenant(
        name_suffix="bare",
        roles=("owner",),
        with_employee_rows=False,
    )
    try:
        assert bare.employee_ids == {}
        assert bare.department_id is None
        assert set(bare.users.keys()) == {"owner"}

        # Factory tenant owner authenticates cleanly via /auth/me
        me_owner = await async_client.get(
            "/api/v1/auth/me",
            headers=ephemeral_tenant.headers_for("owner"),
        )
        assert me_owner.status_code == 200, me_owner.text
        assert me_owner.json()["tenant_id"] == ephemeral_tenant.tenant_id

        # Isolated outsider holds zero memberships -> real 403
        assert isolated_outsider.membership_ids == []
        me_outsider = await async_client.get(
            "/api/v1/auth/me",
            headers=isolated_outsider.headers_for_org(ephemeral_tenant.clerk_org_id),
        )
        assert me_outsider.status_code == 403
        assert "is not a member" in me_outsider.json()["error"]["message"]
    finally:
        await bare.cleanup()


@pytest.mark.asyncio
async def test_03_cleanup_removes_protected_rows_on_failure_and_keeps_triggers_enabled() -> None:
    """
    Creates rows protected by all 3 immutability/month-lock triggers, raises an error
    inside the test body, verifies ``cleanup()`` succeeds cleanly, zero rows remain,
    and all 3 triggers remain enabled (``tgenabled = 'O'``).
    """
    tenant = await create_ephemeral_tenant(name_suffix="teardown", with_employee_rows=True)
    tid = uuid.UUID(tenant.tenant_id)
    emp_id = uuid.UUID(tenant.employee_ids["employee"])
    owner_uid = uuid.UUID(tenant.owner.user_id)
    user_ids = [uuid.UUID(p.user_id) for p in tenant.users.values()]

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        # 1. audit_logs row (trg_audit_logs_immutable)
        await conn.execute(
            """
            INSERT INTO public.audit_logs (tenant_id, actor_id, action, target_type, details)
            VALUES ($1::uuid, $2::uuid, 'test.teardown_probe', 'tenant', '{}'::jsonb);
            """,
            tid,
            owner_uid,
        )

        # 2. leave_types + leave_balances + leave_ledger row (trg_leave_ledger_immutable)
        lt_id = await conn.fetchval(
            """
            INSERT INTO public.leave_types (
                tenant_id, code, name, annual_allowance_days, accrual_mode, is_active
            )
            VALUES ($1::uuid, 'annual', 'Annual Leave', 20.00, 'upfront', true)
            RETURNING id;
            """,
            tid,
        )
        bal_id = await conn.fetchval(
            """
            INSERT INTO public.leave_balances (
                tenant_id, employee_id, leave_type_id, year, allocated_days
            )
            VALUES ($1::uuid, $2::uuid, $3::uuid, 2026, 20.00)
            RETURNING id;
            """,
            tid,
            emp_id,
            lt_id,
        )
        await conn.execute(
            """
            INSERT INTO public.leave_ledger (
                tenant_id, balance_id, employee_id, leave_type_id, year,
                entry_type, delta_allocated, delta_reserved, delta_used, reference_type
            )
            VALUES ($1::uuid, $2::uuid, $3::uuid, $4::uuid, 2026, 'accrual', $5, 0, 0, 'seed');
            """,
            tid,
            bal_id,
            emp_id,
            lt_id,
            Decimal("20.00"),
        )

        # 3. locked attendance row + attendance_month_locks (trg_enforce_attendance_month_lock)
        await conn.execute(
            """
            INSERT INTO public.attendance (
                tenant_id, employee_id, attendance_date, status, source, locked
            )
            VALUES ($1::uuid, $2::uuid, $3, 'PRESENT', 'check_in', true);
            """,
            tid,
            emp_id,
            date(2026, 1, 15),
        )
        await conn.execute(
            """
            INSERT INTO public.attendance_month_locks (tenant_id, year_month)
            VALUES ($1::uuid, '2026-01');
            """,
            tid,
        )
    finally:
        await conn.close()

    with pytest.raises(RuntimeError, match="Simulated failure"):
        try:
            raise RuntimeError("Simulated failure inside test body")
        finally:
            await tenant.cleanup()

    verify_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.tenants WHERE id = $1::uuid;",
                tid,
            )
            == 0
        )
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.audit_logs WHERE tenant_id = $1::uuid;",
                tid,
            )
            == 0
        )
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.leave_ledger WHERE tenant_id = $1::uuid;",
                tid,
            )
            == 0
        )
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.attendance WHERE tenant_id = $1::uuid;",
                tid,
            )
            == 0
        )
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.attendance_month_locks WHERE tenant_id = $1::uuid;",
                tid,
            )
            == 0
        )
        assert (
            await verify_conn.fetchval(
                "SELECT COUNT(*) FROM public.users WHERE id = ANY($1::uuid[]);",
                user_ids,
            )
            == 0
        )

        # Confirm all 3 protective triggers remain enabled ('O' = origin/enabled)
        trigger_rows = await verify_conn.fetch(
            """
            SELECT tgname, tgenabled
            FROM pg_catalog.pg_trigger
            WHERE tgname IN (
                'trg_audit_logs_immutable',
                'trg_leave_ledger_immutable',
                'trg_enforce_attendance_month_lock'
            )
            ORDER BY tgname;
            """
        )
        assert len(trigger_rows) == 3
        assert all(r["tgenabled"] in (b"O", "O") for r in trigger_rows), trigger_rows
    finally:
        await verify_conn.close()
