"""
Paired Regression Tests for Sprint 1 Prompt 1.2 (P2-09):
- Per-role field visibility across list_employees, get_org_chart, and get_employee_profile
- Plain employee contact-lookup search oracle prevention (ILIKE restricted to name/title/dept)
- LEFT JOIN preservation for employees with department_id IS NULL
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import asyncpg
import httpx
import pytest
import pytest_asyncio

from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    UserTestProfile,
    create_isolation_token,
)


@pytest_asyncio.fixture(autouse=True)
async def _preserve_globex_flags(
    isolation_context: MultiTenantTestContext,
) -> AsyncIterator[None]:
    membership_id = isolation_context.company_b.manager.membership_id
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    orig = await conn.fetchrow(
        "SELECT is_hr_head, is_payroll_admin FROM public.memberships WHERE id = $1::uuid;",
        membership_id,
    )
    await conn.close()
    try:
        yield
    finally:
        if orig is not None:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "UPDATE public.memberships SET is_hr_head = $1, is_payroll_admin = $2 "
                    "WHERE id = $3::uuid;",
                    orig["is_hr_head"],
                    orig["is_payroll_admin"],
                    membership_id,
                )
            finally:
                await conn.close()


async def _cleanup_globex(tenant_id: str, temp_user_ids: list[str] | None = None) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tbl in (
            "sheets_sync_queue",
            "employee_documents",
            "drive_files",
            "connector_credentials",
            "attendance",
            "attendance_month_locks",
            "leave_requests",
            "leave_ledger",
            "leave_balances",
            "leave_types",
            "holidays",
            "work_week",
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


async def _create_temp_member(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    clerk_org_id: str,
    role_key: str,
    is_hr_head: bool = False,
    is_payroll_admin: bool = False,
    email_prefix: str,
) -> UserTestProfile:
    suffix = uuid.uuid4().hex[:8]
    user_id = str(uuid.uuid4())
    clerk_user_id = f"user_{email_prefix}_{suffix}"
    email = f"{email_prefix}.{suffix}@globex.internal"
    membership_id = str(uuid.uuid4())
    role_id = await conn.fetchval(
        "SELECT id FROM public.roles WHERE role_key = $1;",
        role_key,
    )
    assert role_id is not None

    await conn.execute(
        "INSERT INTO public.users (id, clerk_user_id, email, name) VALUES ($1::uuid, $2, $3, $4);",
        user_id,
        clerk_user_id,
        email,
        f"Temp {email_prefix}",
    )
    await conn.execute(
        """
        INSERT INTO public.memberships (
            id, tenant_id, user_id, role_id, is_hr_head, is_payroll_admin, status
        )
        VALUES ($1::uuid, $2::uuid, $3::uuid, $4::uuid, $5, $6, 'active');
        """,
        membership_id,
        tenant_id,
        user_id,
        str(role_id),
        is_hr_head,
        is_payroll_admin,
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
        is_hr_head=is_hr_head,
        is_payroll_admin=is_payroll_admin,
        token=token,
    )


@pytest.mark.asyncio
async def test_p2_09_directory_visibility_by_role_and_search_oracle_prevention(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    mgr_h = {"Authorization": f"Bearer {globex.manager.token}"}
    emp_h = {"Authorization": f"Bearer {globex.employee.token}"}

    temp_users: list[str] = []
    await _cleanup_globex(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.memberships SET is_hr_head = false, is_payroll_admin = false "
                "WHERE id = $1::uuid;",
                globex.manager.membership_id,
            )
            dept_id = str(
                await conn.fetchval(
                    "INSERT INTO public.departments (tenant_id, name, code) "
                    "VALUES ($1::uuid, 'Platform Security', 'SEC') RETURNING id;",
                    globex.tenant_id,
                )
            )
            hr_head_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_hr_head=True,
                email_prefix="vis_hr",
            )
            payroll_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_payroll_admin=True,
                email_prefix="vis_pay",
            )
            temp_users.extend([hr_head_u.user_id, payroll_u.user_id])
        finally:
            await conn.close()

        hr_h = {"Authorization": f"Bearer {hr_head_u.token}"}
        payroll_h = {"Authorization": f"Bearer {payroll_u.token}"}

        # Root manager employee
        r_mgr = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Tariq Lead",
                "email": globex.manager.email,
                "phone": "+92-300-1111111",
                "employee_code": "GLX-MGR-01",
                "user_id": globex.manager.user_id,
                "department_id": dept_id,
                "job_title": "Security Director",
                "employment_type": "full_time",
                "join_date": "2023-01-15",
            },
            headers=owner_h,
        )
        assert r_mgr.status_code == 201, r_mgr.text
        mgr_emp_id = r_mgr.json()["id"]

        # Self employee (linked to globex.employee.user_id)
        r_self = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Zainab Self",
                "email": globex.employee.email,
                "phone": "+92-300-2222222",
                "employee_code": "GLX-EMP-02",
                "user_id": globex.employee.user_id,
                "department_id": dept_id,
                "manager_id": mgr_emp_id,
                "job_title": "AppSec Engineer",
                "employment_type": "full_time",
                "join_date": "2024-03-10",
                "cnic": "42101-1234567-1",
                "bank_account": "PK36GLOB111122223333",
            },
            headers=owner_h,
        )
        assert r_self.status_code == 201, r_self.text
        self_emp_id = r_self.json()["id"]

        # Peer employee WITH department_id=None to verify LEFT JOIN preservation + oracle tests
        r_peer = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Farhan Peer",
                "email": "farhan.secret.oracle@globex.internal",
                "phone": "+92-321-9876543",
                "employee_code": "GLX-PEER-999",
                "department_id": None,
                "manager_id": mgr_emp_id,
                "job_title": "Cryptography Specialist",
                "employment_type": "contract",
                "join_date": "2024-07-01",
                "leaving_date": "2027-07-01",
                "cnic": "42101-9999999-9",
                "bank_account": "PK36GLOB999988887777",
            },
            headers=owner_h,
        )
        assert r_peer.status_code == 201, r_peer.text
        peer_emp_id = r_peer.json()["id"]

        # 1. Privileged directory roles (owner, manager, hr_head, payroll_admin) see full fields
        for role_hdr in (owner_h, mgr_h, hr_h, payroll_h):
            r_list = await async_client.get("/api/v1/employees", headers=role_hdr)
            assert r_list.status_code == 200, r_list.text
            body = r_list.json()
            assert body["total"] == 3
            peer_row = next(i for i in body["items"] if i["id"] == peer_emp_id)
            assert peer_row["email"] == "farhan.secret.oracle@globex.internal"
            assert peer_row["phone"] == "+92-321-9876543"
            assert peer_row["employee_code"] == "GLX-PEER-999"
            assert peer_row["join_date"] == "2024-07-01"
            assert peer_row["leaving_date"] == "2027-07-01"
            self_row = next(i for i in body["items"] if i["id"] == self_emp_id)
            assert self_row["user_id"] == globex.employee.user_id

            r_chart = await async_client.get("/api/v1/employees/org-chart", headers=role_hdr)
            assert r_chart.status_code == 200, r_chart.text
            chart_root = r_chart.json()["roots"][0]
            assert chart_root["email"] == globex.manager.email
            assert chart_root["employee_code"] == "GLX-MGR-01"

            r_prof = await async_client.get(f"/api/v1/employees/{peer_emp_id}", headers=role_hdr)
            assert r_prof.status_code == 200, r_prof.text
            assert r_prof.json()["email"] == "farhan.secret.oracle@globex.internal"
            assert r_prof.json()["manager_email"] == globex.manager.email

        # 2. Plain employee: list_employees & get_org_chart null contact/employment dates/ids
        r_emp_list = await async_client.get("/api/v1/employees", headers=emp_h)
        assert r_emp_list.status_code == 200, r_emp_list.text
        emp_body = r_emp_list.json()
        assert emp_body["total"] == 3  # Includes peer with department_id IS NULL (LEFT JOIN)
        for item in emp_body["items"]:
            for redacted in (
                "email",
                "phone",
                "employee_code",
                "user_id",
                "join_date",
                "leaving_date",
            ):
                assert item[redacted] is None, (
                    f"Expected {redacted} to be None, got {item[redacted]}"
                )
            assert item["full_name"]
            assert item["job_title"]
            assert item["status"]

        r_emp_chart = await async_client.get("/api/v1/employees/org-chart", headers=emp_h)
        assert r_emp_chart.status_code == 200, r_emp_chart.text
        chart = r_emp_chart.json()
        assert chart["total_employees"] == 3
        root = chart["roots"][0]
        assert root["email"] is None
        assert root["employee_code"] is None
        assert root["full_name"] == "Tariq Lead"
        for child in root["children"]:
            assert child["email"] is None
            assert child["employee_code"] is None

        # 3. Plain employee profile: self keeps full fields; peer nulls contact fields & PII
        r_self_prof = await async_client.get(f"/api/v1/employees/{self_emp_id}", headers=emp_h)
        assert r_self_prof.status_code == 200, r_self_prof.text
        s_json = r_self_prof.json()
        assert s_json["email"] == globex.employee.email
        assert s_json["phone"] == "+92-300-2222222"
        assert s_json["employee_code"] == "GLX-EMP-02"
        assert s_json["user_id"] == globex.employee.user_id
        assert s_json["join_date"] == "2024-03-10"
        assert s_json["can_view_sensitive"] is True
        assert s_json["cnic"] == "42101-1234567-1"

        r_peer_prof = await async_client.get(f"/api/v1/employees/{peer_emp_id}", headers=emp_h)
        assert r_peer_prof.status_code == 200, r_peer_prof.text
        p_json = r_peer_prof.json()
        for redacted in (
            "email",
            "phone",
            "employee_code",
            "user_id",
            "join_date",
            "leaving_date",
            "manager_email",
            "cnic",
            "bank_account",
        ):
            assert p_json[redacted] is None, f"Expected peer {redacted} to be None"
        assert p_json["full_name"] == "Farhan Peer"
        assert p_json["job_title"] == "Cryptography Specialist"
        assert p_json["manager_name"] == "Tariq Lead"
        assert p_json["can_view_sensitive"] is False

        # 4. Search oracle prevention for plain employee
        for secret_query in (
            "farhan.secret.oracle@globex.internal",
            "9876543",
            "GLX-PEER-999",
        ):
            r_oracle = await async_client.get(
                f"/api/v1/employees?search={secret_query}",
                headers=emp_h,
            )
            assert r_oracle.status_code == 200
            assert r_oracle.json()["total"] == 0, (
                f"Search oracle leaked match for query '{secret_query}'"
            )
            assert r_oracle.json()["items"] == []

        # Allowed search fields (name, job_title, department_name) still work for plain employee
        for allowed_query, expected_id in (
            ("Farhan", peer_emp_id),
            ("Cryptography", peer_emp_id),
            ("Platform Security", self_emp_id),
        ):
            r_ok = await async_client.get(
                f"/api/v1/employees?search={allowed_query}",
                headers=emp_h,
            )
            assert r_ok.status_code == 200
            ids = {item["id"] for item in r_ok.json()["items"]}
            assert expected_id in ids
    finally:
        await _cleanup_globex(globex.tenant_id, temp_user_ids=temp_users)
