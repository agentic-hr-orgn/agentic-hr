"""
Paired Regression & Adversarial Tests for P2-41 (Strict Actor-to-Employee Resolution):
- Unlinked actor (`Employee.user_id = None`) whose email matches an Employee.email MUST NOT
  be treated as that employee across create, view, list, cancel, intake, and balance flows.
- Linked actor (`Employee.user_id == actor.user_id`) succeeds even when emails differ.
- Owner / HR Head / Manager role privileges remain preserved.
- Partial unique index `uq_employees_tenant_user` rejects duplicate `(tenant_id, user_id)`
  where `user_id IS NOT NULL`, while allowing multiple `user_id IS NULL` rows.
- Static AST/regex test verifying zero email-based identity comparisons remain in `leave_service.py`.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from pathlib import Path

import asyncpg
import httpx
import pytest

from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    UserTestProfile,
    create_isolation_token,
)

_LEAVE_SERVICE_PATH = (
    Path(__file__).resolve().parent.parent / "app" / "services" / "leave_service.py"
)


async def _cleanup_globex_identity_data(
    tenant_id: str,
    temp_user_ids: list[str] | None = None,
) -> None:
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
        if temp_user_ids:
            await conn.execute(
                "DELETE FROM public.memberships WHERE user_id = ANY($1::uuid[]);",
                temp_user_ids,
            )
    finally:
        await conn.close()


async def _create_temp_user_member(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    clerk_org_id: str,
    role_key: str,
    email: str,
    name: str,
) -> UserTestProfile:
    user_id = str(uuid.uuid4())
    clerk_user_id = f"user_p241_{uuid.uuid4().hex[:10]}"
    membership_id = str(uuid.uuid4())
    role_id = await conn.fetchval("SELECT id FROM public.roles WHERE role_key = $1;", role_key)
    assert role_id is not None

    await conn.execute(
        "INSERT INTO public.users (id, clerk_user_id, email, name) VALUES ($1::uuid, $2, $3, $4);",
        user_id,
        clerk_user_id,
        email,
        name,
    )
    await conn.execute(
        """
        INSERT INTO public.memberships (
            id, tenant_id, user_id, role_id, is_hr_head, is_payroll_admin, status
        )
        VALUES ($1::uuid, $2::uuid, $3::uuid, $4::uuid, false, false, 'active');
        """,
        membership_id,
        tenant_id,
        user_id,
        str(role_id),
    )
    token = create_isolation_token(
        sub=clerk_user_id,
        org_id=clerk_org_id,
        org_role="admin" if role_key == "owner" else "member",
    )
    return UserTestProfile(
        user_id=user_id,
        clerk_user_id=clerk_user_id,
        email=email,
        membership_id=membership_id,
        role_key=role_key,
        is_hr_head=False,
        is_payroll_admin=False,
        token=token,
    )


@pytest.mark.asyncio
async def test_01_unlinked_actor_with_matching_email_blocked_across_all_leave_flows(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Site 1 (`is_self` with explicit employee_id), Site 2 (self resolver), and Site 3
    (`is_owner_of_req` in cancel) MUST reject an unlinked actor (`Employee.user_id = NULL`)
    even when `Employee.email` equals `actor.email`.
    """
    globex = isolation_context.company_b
    owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    shared_email = f"unlinked.{uuid.uuid4().hex[:8]}@globex-corp.example"
    temp_users: list[str] = []

    await _cleanup_globex_identity_data(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            unlinked_actor = await _create_temp_user_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                email=shared_email,
                name="Unlinked Email Actor",
            )
            temp_users.append(unlinked_actor.user_id)

            # Employee row has matching email but user_id IS NULL
            emp_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, NULL, 'GLX-UNL-1', 'Unlinked Employee',
                        $2, 'Engineer', 'full_time', '2024-01-01', 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    shared_email,
                )
            )
        finally:
            await conn.close()

        unlinked_h = {"Authorization": f"Bearer {unlinked_actor.token}"}

        # Owner creates a pending leave request ON BEHALF of the unlinked employee (preserves HR/Owner role)
        owner_sub = await async_client.post(
            "/api/v1/leave/requests",
            headers=owner_h,
            json={
                "employee_id": emp_id,
                "leave_type_code": "annual",
                "start_date": "2026-10-05",
                "end_date": "2026-10-06",
                "reason": "Seeded by owner for unlinked employee",
                "as_of_date": "2026-09-20",
                "start_workflow": False,
            },
        )
        assert owner_sub.status_code == 201, owner_sub.text
        existing_req_id = owner_sub.json()["id"]

        # Site 1: explicit employee_id submission MUST be 403 Forbidden
        explicit_sub = await async_client.post(
            "/api/v1/leave/requests",
            headers=unlinked_h,
            json={
                "employee_id": emp_id,
                "leave_type_code": "annual",
                "start_date": "2026-10-12",
                "end_date": "2026-10-13",
                "reason": "Should fail closed (unlinked explicit)",
                "as_of_date": "2026-09-20",
                "start_workflow": False,
            },
        )
        assert explicit_sub.status_code == 403, explicit_sub.text

        # Site 2: self submit, self balances, self list MUST be 404 Not Found
        self_sub = await async_client.post(
            "/api/v1/leave/requests",
            headers=unlinked_h,
            json={
                "leave_type_code": "annual",
                "start_date": "2026-10-19",
                "end_date": "2026-10-20",
                "reason": "Should fail closed (unlinked self)",
                "as_of_date": "2026-09-20",
                "start_workflow": False,
            },
        )
        assert self_sub.status_code == 404, self_sub.text

        bal_resp = await async_client.get(
            "/api/v1/leave/balances/me",
            headers=unlinked_h,
            params={"year": 2026},
        )
        assert bal_resp.status_code == 404, bal_resp.text

        list_resp = await async_client.get("/api/v1/leave/requests/me", headers=unlinked_h)
        assert list_resp.status_code == 404, list_resp.text

        # Site 3: cancel request belonging to unlinked employee MUST be 403 Forbidden
        cancel_resp = await async_client.post(
            f"/api/v1/leave/requests/{existing_req_id}/cancel",
            headers=unlinked_h,
            json={"reason": "Attempted cancel by unlinked matching email"},
        )
        assert cancel_resp.status_code == 403, cancel_resp.text
    finally:
        await _cleanup_globex_identity_data(globex.tenant_id, temp_user_ids=temp_users)


@pytest.mark.asyncio
async def test_02_linked_actor_succeeds_even_with_different_email(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Actor linked strictly via `Employee.user_id` succeeds even when `Employee.email != actor.email`."""
    globex = isolation_context.company_b
    temp_users: list[str] = []

    await _cleanup_globex_identity_data(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            actor_email = f"actor.login.{uuid.uuid4().hex[:6]}@globex-corp.example"
            emp_email = f"emp.work.{uuid.uuid4().hex[:6]}@globex-corp.example"
            linked_user = await _create_temp_user_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                email=actor_email,
                name="Linked Different Email",
            )
            temp_users.append(linked_user.user_id)

            emp_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, $2::uuid, 'GLX-LNK-1', 'Linked Employee',
                        $3, 'Engineer', 'full_time', '2024-01-01', 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    linked_user.user_id,
                    emp_email,
                )
            )
        finally:
            await conn.close()

        linked_h = {"Authorization": f"Bearer {linked_user.token}"}

        bal_resp = await async_client.get(
            "/api/v1/leave/balances/me",
            headers=linked_h,
            params={"year": 2026},
        )
        assert bal_resp.status_code == 200, bal_resp.text

        sub_resp = await async_client.post(
            "/api/v1/leave/requests",
            headers=linked_h,
            json={
                "employee_id": emp_id,
                "leave_type_code": "annual",
                "start_date": "2026-11-02",
                "end_date": "2026-11-03",
                "reason": "Linked by user_id",
                "as_of_date": "2026-10-15",
                "start_workflow": False,
            },
        )
        assert sub_resp.status_code == 201, sub_resp.text
        req_id = sub_resp.json()["id"]

        my_reqs = await async_client.get("/api/v1/leave/requests/me", headers=linked_h)
        assert my_reqs.status_code == 200, my_reqs.text
        assert any(r["id"] == req_id for r in my_reqs.json())

        cancel_resp = await async_client.post(
            f"/api/v1/leave/requests/{req_id}/cancel",
            headers=linked_h,
            json={"reason": "Linked owner cancels"},
        )
        assert cancel_resp.status_code == 200, cancel_resp.text
        assert cancel_resp.json()["status"] == "cancelled"
    finally:
        await _cleanup_globex_identity_data(globex.tenant_id, temp_user_ids=temp_users)


@pytest.mark.asyncio
async def test_03_uq_employees_tenant_user_enforces_uniqueness(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    `uq_employees_tenant_user` rejects duplicate `(tenant_id, user_id)` where `user_id IS NOT NULL`,
    while allowing multiple `user_id IS NULL` rows in the same tenant.
    """
    globex = isolation_context.company_b
    await _cleanup_globex_identity_data(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            # Multiple NULL user_id rows must succeed
            for i in range(2):
                await conn.execute(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, full_name, email, job_title, join_date, status
                    )
                    VALUES ($1::uuid, NULL, $2, $3, 'Engineer', $4, 'active');
                    """,
                    globex.tenant_id,
                    f"Null User {i}",
                    f"null-{i}-{uuid.uuid4().hex[:6]}@globex-corp.example",
                    date(2025, 1, 1),
                )

            # First linked employee succeeds
            await conn.execute(
                """
                INSERT INTO public.employees (
                    tenant_id, user_id, full_name, email, job_title, join_date, status
                )
                VALUES ($1::uuid, $2::uuid, 'Linked One', $3, 'Engineer', $4, 'active');
                """,
                globex.tenant_id,
                globex.employee.user_id,
                f"linked1-{uuid.uuid4().hex[:6]}@globex-corp.example",
                date(2025, 1, 1),
            )

            # Second row with same (tenant_id, user_id) MUST raise UniqueViolationError
            with pytest.raises(asyncpg.exceptions.UniqueViolationError):
                await conn.execute(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, full_name, email, job_title, join_date, status
                    )
                    VALUES ($1::uuid, $2::uuid, 'Linked Dup', $3, 'Engineer', $4, 'active');
                    """,
                    globex.tenant_id,
                    globex.employee.user_id,
                    f"linked2-{uuid.uuid4().hex[:6]}@globex-corp.example",
                    date(2025, 1, 1),
                )
        finally:
            await conn.close()
    finally:
        await _cleanup_globex_identity_data(globex.tenant_id)


def test_04_leave_service_has_zero_email_identity_comparisons() -> None:
    """Static guard verifying zero `actor.email` or `Employee.email` identity comparisons remain."""
    source = _LEAVE_SERVICE_PATH.read_text(encoding="utf-8")
    forbidden_patterns = (
        r"\bactor\.email\b",
        r"Employee\.email\s*==",
        r"func\.lower\(\s*Employee\.email\s*\)",
        r"\bemp\.email\.lower\(\)",
    )
    matches = [pat for pat in forbidden_patterns if re.search(pat, source)]
    assert matches == [], (
        f"Found forbidden email-identity comparison(s) in leave_service.py: {matches}"
    )
