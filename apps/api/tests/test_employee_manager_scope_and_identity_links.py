"""
Paired Adversarial & Regression Tests for Sprint 1 Prompt 1.2:
- P1-03: Manager direct-report document scoping & CNIC exclusion/restriction
- P1-11: Lock employees.user_id relinking (anti-privilege-escalation), tenant membership & uniqueness checks, ID-only audit
- P2-08: HR-only employee creation & union-based scoped updates (HR_ADMIN / payroll_admin / manager direct reports)
- P2-02: Policy Brain removal of email-fallback identity linking
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.services.policy_brain_tools import PolicyBrainToolkit, build_request_context
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    UserTestProfile,
    create_isolation_token,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\nFAKE_CNIC_SCAN_BYTES_0123456789"
PDF_BYTES = b"%PDF-1.4\n%FAKE_CONTRACT_BYTES_0123456789\n%%EOF"


@pytest_asyncio.fixture(autouse=True)
async def _preserve_globex_flags(
    isolation_context: MultiTenantTestContext,
) -> AsyncIterator[None]:
    membership_id = isolation_context.company_b.manager.membership_id
    emp_membership_id = isolation_context.company_b.employee.membership_id
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    orig_mgr = await conn.fetchrow(
        "SELECT is_hr_head, is_payroll_admin FROM public.memberships WHERE id = $1::uuid;",
        membership_id,
    )
    orig_emp = await conn.fetchrow(
        "SELECT is_hr_head, is_payroll_admin FROM public.memberships WHERE id = $1::uuid;",
        emp_membership_id,
    )
    await conn.close()
    try:
        yield
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            if orig_mgr is not None:
                await conn.execute(
                    "UPDATE public.memberships SET is_hr_head = $1, is_payroll_admin = $2 "
                    "WHERE id = $3::uuid;",
                    orig_mgr["is_hr_head"],
                    orig_mgr["is_payroll_admin"],
                    membership_id,
                )
            if orig_emp is not None:
                await conn.execute(
                    "UPDATE public.memberships SET is_hr_head = $1, is_payroll_admin = $2 "
                    "WHERE id = $3::uuid;",
                    orig_emp["is_hr_head"],
                    orig_emp["is_payroll_admin"],
                    emp_membership_id,
                )
        finally:
            await conn.close()


async def _cleanup_globex_state(
    tenant_id: str,
    *,
    temp_user_ids: list[str] | None = None,
) -> None:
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
    email_prefix: str = "temp",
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
        """
        INSERT INTO public.users (id, clerk_user_id, email, name)
        VALUES ($1::uuid, $2, $3, $4);
        """,
        user_id,
        clerk_user_id,
        email,
        f"Temp {role_key.title()} {suffix}",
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
async def test_p1_03_document_vault_manager_direct_report_and_cnic_restrictions(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies P1-03:
    - Manager A sees/downloads/uploads non-CNIC docs ONLY for direct report B.
    - Manager A gets 403 CNIC_DOCUMENT_RESTRICTED on B's CNIC list/download/upload.
    - Manager A gets 403 NOT_A_DIRECT_REPORT on non-report C.
    - Unlinked Manager D gets 403 NOT_A_DIRECT_REPORT on B and C.
    - Owner, HR Head, and non-HR Payroll Admin read/upload CNIC (200/201).
    - Self reads own CNIC (200) and cannot upload (403); plain peer employee gets 403.
    - Cross-tenant and mismatched document IDs stay 404.
    """
    globex = isolation_context.company_b
    acme = isolation_context.company_a
    owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    mgr_a_h = {"Authorization": f"Bearer {globex.manager.token}"}
    emp_b_h = {"Authorization": f"Bearer {globex.employee.token}"}
    acme_h = {"Authorization": f"Bearer {acme.owner.token}"}

    temp_users: list[str] = []
    await _cleanup_globex_state(globex.tenant_id)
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
                    "VALUES ($1::uuid, 'Engineering', 'ENG') RETURNING id;",
                    globex.tenant_id,
                )
            )
            unlinked_mgr_d = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="manager",
                email_prefix="unlinked_mgr",
            )
            hr_head_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_hr_head=True,
                email_prefix="hr_head",
            )
            payroll_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_payroll_admin=True,
                email_prefix="payroll_adm",
            )
            peer_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                email_prefix="peer_emp",
            )
            temp_users.extend(
                [unlinked_mgr_d.user_id, hr_head_u.user_id, payroll_u.user_id, peer_u.user_id]
            )

            mgr_a_emp_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        department_id, job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, $2::uuid, 'GLX-MGR-A', 'Manager Alpha',
                        $3, $4::uuid, 'Engineering Manager', 'full_time', $5, 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.manager.user_id,
                    globex.manager.email,
                    dept_id,
                    date(2023, 1, 1),
                )
            )
            report_b_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        department_id, manager_id, job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, $2::uuid, 'GLX-REP-B', 'Direct Report Beta',
                        $3, $4::uuid, $5::uuid, 'Backend Engineer', 'full_time', $6, 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.employee.user_id,
                    globex.employee.email,
                    dept_id,
                    mgr_a_emp_id,
                    date(2024, 1, 1),
                )
            )
            non_report_c_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        department_id, manager_id, job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, NULL, 'GLX-NON-C', 'Non Report Gamma',
                        'gamma.nonreport@globex.internal', $2::uuid, NULL,
                        'Finance Analyst', 'full_time', $3, 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    dept_id,
                    date(2024, 2, 1),
                )
            )
        finally:
            await conn.close()

        # Owner uploads CNIC + contract for B, and contract for C
        b_cnic_res = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("b_cnic.png", PNG_BYTES, "image/png")},
            data={"document_type": "cnic", "title": "Beta CNIC"},
            headers=owner_h,
        )
        assert b_cnic_res.status_code == 201, b_cnic_res.text
        b_cnic_id = b_cnic_res.json()["id"]

        b_contract_res = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("b_contract.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "contract", "title": "Beta Contract"},
            headers=owner_h,
        )
        assert b_contract_res.status_code == 201, b_contract_res.text
        b_contract_id = b_contract_res.json()["id"]

        c_contract_res = await async_client.post(
            f"/api/v1/employees/{non_report_c_id}/documents",
            files={"file": ("c_contract.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "contract", "title": "Gamma Contract"},
            headers=owner_h,
        )
        assert c_contract_res.status_code == 201, c_contract_res.text
        c_contract_id = c_contract_res.json()["id"]

        # Manager A on non-report C -> 403 NOT_A_DIRECT_REPORT
        r_a_list_c = await async_client.get(
            f"/api/v1/employees/{non_report_c_id}/documents", headers=mgr_a_h
        )
        assert r_a_list_c.status_code == 403, r_a_list_c.text
        assert "NOT_A_DIRECT_REPORT" in r_a_list_c.text

        r_a_dl_c = await async_client.get(
            f"/api/v1/employees/{non_report_c_id}/documents/{c_contract_id}/download",
            headers=mgr_a_h,
        )
        assert r_a_dl_c.status_code == 403, r_a_dl_c.text
        assert "NOT_A_DIRECT_REPORT" in r_a_dl_c.text

        r_a_up_c = await async_client.post(
            f"/api/v1/employees/{non_report_c_id}/documents",
            files={"file": ("c2.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "contract", "title": "Unauthorized"},
            headers=mgr_a_h,
        )
        assert r_a_up_c.status_code == 403, r_a_up_c.text
        assert "NOT_A_DIRECT_REPORT" in r_a_up_c.text

        # Manager A on direct report B -> list excludes CNIC, download contract 200, download CNIC 403
        r_a_list_b = await async_client.get(
            f"/api/v1/employees/{report_b_id}/documents", headers=mgr_a_h
        )
        assert r_a_list_b.status_code == 200, r_a_list_b.text
        listed_types = {d["document_type"] for d in r_a_list_b.json()}
        assert listed_types == {"contract"}

        r_a_dl_b_contract = await async_client.get(
            f"/api/v1/employees/{report_b_id}/documents/{b_contract_id}/download",
            headers=mgr_a_h,
        )
        assert r_a_dl_b_contract.status_code == 200, r_a_dl_b_contract.text

        r_a_dl_b_cnic = await async_client.get(
            f"/api/v1/employees/{report_b_id}/documents/{b_cnic_id}/download",
            headers=mgr_a_h,
        )
        assert r_a_dl_b_cnic.status_code == 403, r_a_dl_b_cnic.text
        assert "CNIC_DOCUMENT_RESTRICTED" in r_a_dl_b_cnic.text

        r_a_up_b_cnic = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("b_cnic2.png", PNG_BYTES, "image/png")},
            data={"document_type": "cnic", "title": "Mgr CNIC Upload"},
            headers=mgr_a_h,
        )
        assert r_a_up_b_cnic.status_code == 403, r_a_up_b_cnic.text
        assert "CNIC_DOCUMENT_RESTRICTED" in r_a_up_b_cnic.text

        r_a_up_b_cert = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("b_cert.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "certificate", "title": "Direct Report Cert"},
            headers=mgr_a_h,
        )
        assert r_a_up_b_cert.status_code == 201, r_a_up_b_cert.text

        # Unlinked Manager D -> 403 NOT_A_DIRECT_REPORT on B
        d_h = {"Authorization": f"Bearer {unlinked_mgr_d.token}"}
        for method, url in (
            ("GET", f"/api/v1/employees/{report_b_id}/documents"),
            ("GET", f"/api/v1/employees/{report_b_id}/documents/{b_contract_id}/download"),
        ):
            r_d = await async_client.request(method, url, headers=d_h)
            assert r_d.status_code == 403, r_d.text
            assert "NOT_A_DIRECT_REPORT" in r_d.text

        r_d_up = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("d.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "contract", "title": "Unlinked Mgr"},
            headers=d_h,
        )
        assert r_d_up.status_code == 403, r_d_up.text
        assert "NOT_A_DIRECT_REPORT" in r_d_up.text

        # Privileged roles (Owner, HR Head, Payroll Admin) -> read & upload CNIC succeed
        for priv_h in (
            owner_h,
            {"Authorization": f"Bearer {hr_head_u.token}"},
            {"Authorization": f"Bearer {payroll_u.token}"},
        ):
            r_list_p = await async_client.get(
                f"/api/v1/employees/{report_b_id}/documents", headers=priv_h
            )
            assert r_list_p.status_code == 200, r_list_p.text
            assert "cnic" in {d["document_type"] for d in r_list_p.json()}

            r_dl_p = await async_client.get(
                f"/api/v1/employees/{report_b_id}/documents/{b_cnic_id}/download",
                headers=priv_h,
            )
            assert r_dl_p.status_code == 200, r_dl_p.text

            r_up_p = await async_client.post(
                f"/api/v1/employees/{non_report_c_id}/documents",
                files={"file": ("priv_cnic.png", PNG_BYTES, "image/png")},
                data={"document_type": "cnic", "title": "Privileged CNIC"},
                headers=priv_h,
            )
            assert r_up_p.status_code == 201, r_up_p.text

        # Self (B's linked user) reads/lists own CNIC (200), cannot upload (403)
        r_self_list = await async_client.get(
            f"/api/v1/employees/{report_b_id}/documents", headers=emp_b_h
        )
        assert r_self_list.status_code == 200
        assert "cnic" in {d["document_type"] for d in r_self_list.json()}

        r_self_dl = await async_client.get(
            f"/api/v1/employees/{report_b_id}/documents/{b_cnic_id}/download",
            headers=emp_b_h,
        )
        assert r_self_dl.status_code == 200

        r_self_up = await async_client.post(
            f"/api/v1/employees/{report_b_id}/documents",
            files={"file": ("self.pdf", PDF_BYTES, "application/pdf")},
            data={"document_type": "other", "title": "Self Upload"},
            headers=emp_b_h,
        )
        assert r_self_up.status_code == 403

        # Plain peer employee gets 403 on C
        peer_h = {"Authorization": f"Bearer {peer_u.token}"}
        assert (
            await async_client.get(f"/api/v1/employees/{non_report_c_id}/documents", headers=peer_h)
        ).status_code == 403
        assert (
            await async_client.get(
                f"/api/v1/employees/{non_report_c_id}/documents/{c_contract_id}/download",
                headers=peer_h,
            )
        ).status_code == 403

        # Mismatched doc_id for employee and cross-tenant requests return 404
        assert (
            await async_client.get(
                f"/api/v1/employees/{report_b_id}/documents/{c_contract_id}/download",
                headers=owner_h,
            )
        ).status_code == 404
        assert (
            await async_client.get(f"/api/v1/employees/{report_b_id}/documents", headers=acme_h)
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/employees/{report_b_id}/documents/{b_cnic_id}/download",
                headers=acme_h,
            )
        ).status_code == 404
    finally:
        await _cleanup_globex_state(globex.tenant_id, temp_user_ids=temp_users)


@pytest.mark.asyncio
async def test_p1_11_and_p2_08_employee_create_update_scope_and_user_link_lock(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies P1-11 & P2-08:
    - Manager POST /employees -> 403; HR/Owner POST /employees -> 201.
    - Manager PATCH on non-report C -> 403 NOT_A_DIRECT_REPORT (even for empty {}).
    - Manager PATCH on direct report B with phone + job_title -> 200; forbidden fields -> 403 FIELD_EDIT_FORBIDDEN.
    - Manager self-PATCH -> 403 NOT_A_DIRECT_REPORT.
    - Exploit regression (P1-11): Manager PATCHes victim C's user_id to self -> 403 USER_LINK_FORBIDDEN; victim PII stays null.
    - Payroll Admin PATCH restricted to cnic/bank_account; dual-role Manager+Payroll Admin gets union on direct report.
    - HR user_id link checks: cross-tenant user -> 400 USER_NOT_IN_TENANT; duplicate link -> 409 USER_ALREADY_LINKED;
      unlink/relink -> 200 with ID-only employee.user_link_changed audit log.
    """
    globex = isolation_context.company_b
    acme = isolation_context.company_a
    owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    mgr_a_h = {"Authorization": f"Bearer {globex.manager.token}"}
    acme_h = {"Authorization": f"Bearer {acme.owner.token}"}

    temp_users: list[str] = []
    await _cleanup_globex_state(globex.tenant_id)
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
                    "VALUES ($1::uuid, 'Operations', 'OPS') RETURNING id;",
                    globex.tenant_id,
                )
            )
            hr_head_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_hr_head=True,
                email_prefix="hr_create",
            )
            payroll_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                is_payroll_admin=True,
                email_prefix="payroll_only",
            )
            linkable_u = await _create_temp_member(
                conn,
                tenant_id=globex.tenant_id,
                clerk_org_id=globex.clerk_org_id,
                role_key="employee",
                email_prefix="linkable_u",
            )
            temp_users.extend([hr_head_u.user_id, payroll_u.user_id, linkable_u.user_id])
        finally:
            await conn.close()

        hr_h = {"Authorization": f"Bearer {hr_head_u.token}"}
        payroll_h = {"Authorization": f"Bearer {payroll_u.token}"}

        # Manager cannot create employees (403); HR Head succeeds (201)
        create_payload = {
            "full_name": "Manager Alpha",
            "email": globex.manager.email,
            "user_id": globex.manager.user_id,
            "department_id": dept_id,
            "job_title": "Ops Manager",
            "employment_type": "full_time",
            "join_date": "2024-01-01",
        }
        assert (
            await async_client.post("/api/v1/employees", json=create_payload, headers=mgr_a_h)
        ).status_code == 403

        r_mgr_emp = await async_client.post("/api/v1/employees", json=create_payload, headers=hr_h)
        assert r_mgr_emp.status_code == 201, r_mgr_emp.text
        mgr_a_emp_id = r_mgr_emp.json()["id"]

        # Create direct report B (linked to globex.employee.user_id) and unlinked victim C (with PII)
        r_b = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Direct Report B",
                "email": globex.employee.email,
                "user_id": globex.employee.user_id,
                "department_id": dept_id,
                "manager_id": mgr_a_emp_id,
                "job_title": "Analyst",
                "employment_type": "full_time",
                "join_date": "2024-02-01",
            },
            headers=owner_h,
        )
        assert r_b.status_code == 201, r_b.text
        b_id = r_b.json()["id"]

        r_c = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Victim Non Report C",
                "email": "victim.c@globex.internal",
                "department_id": dept_id,
                "job_title": "Payroll Specialist",
                "employment_type": "full_time",
                "join_date": "2024-03-01",
                "cnic": "42101-8888888-8",
                "bank_account": "PK36GLOB888877776666",
            },
            headers=owner_h,
        )
        assert r_c.status_code == 201, r_c.text
        c_id = r_c.json()["id"]

        # Exploit regression P1-11: Manager A tries to relink Victim C's user_id to A's user_id
        r_exploit = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"user_id": globex.manager.user_id},
            headers=mgr_a_h,
        )
        assert r_exploit.status_code == 403, r_exploit.text
        assert "USER_LINK_FORBIDDEN" in r_exploit.text

        r_victim_after = await async_client.get(f"/api/v1/employees/{c_id}", headers=mgr_a_h)
        assert r_victim_after.status_code == 200
        assert r_victim_after.json()["can_view_sensitive"] is False
        assert r_victim_after.json()["cnic"] is None
        assert r_victim_after.json()["bank_account"] is None

        # Manager A PATCH on non-report C (various fields + empty {}) -> 403 NOT_A_DIRECT_REPORT
        for bad_body in (
            {"email": "hacked@globex.internal"},
            {"manager_id": mgr_a_emp_id},
            {"status": "terminated"},
            {"employment_type": "intern"},
            {"department_id": dept_id},
            {},
        ):
            r_non = await async_client.patch(
                f"/api/v1/employees/{c_id}", json=bad_body, headers=mgr_a_h
            )
            assert r_non.status_code == 403, f"body={bad_body}: {r_non.text}"
            assert "NOT_A_DIRECT_REPORT" in r_non.text

        # Manager A self-PATCH -> 403 NOT_A_DIRECT_REPORT
        r_self_patch = await async_client.patch(
            f"/api/v1/employees/{mgr_a_emp_id}",
            json={"job_title": "CEO"},
            headers=mgr_a_h,
        )
        assert r_self_patch.status_code == 403, r_self_patch.text
        assert "NOT_A_DIRECT_REPORT" in r_self_patch.text

        # Manager A PATCH on direct report B: phone + job_title succeed; other fields forbidden
        r_ok_b = await async_client.patch(
            f"/api/v1/employees/{b_id}",
            json={"phone": "+92-300-5551234", "job_title": "Senior Analyst"},
            headers=mgr_a_h,
        )
        assert r_ok_b.status_code == 200, r_ok_b.text
        assert r_ok_b.json()["phone"] == "+92-300-5551234"
        assert r_ok_b.json()["job_title"] == "Senior Analyst"

        for forbidden_body in (
            {"email": "changed@globex.internal"},
            {"status": "on_leave"},
            {"manager_id": None},
            {"user_id": globex.employee.user_id},
        ):
            r_forb_b = await async_client.patch(
                f"/api/v1/employees/{b_id}", json=forbidden_body, headers=mgr_a_h
            )
            assert r_forb_b.status_code == 403, f"body={forbidden_body}: {r_forb_b.text}"

        # Payroll Admin (non-HR) can edit cnic/bank_account on any employee, forbidden on other fields
        r_pay_ok = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"cnic": "42101-7777777-7"},
            headers=payroll_h,
        )
        assert r_pay_ok.status_code == 200, r_pay_ok.text
        assert r_pay_ok.json()["cnic"] == "42101-7777777-7"

        r_pay_forb = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"job_title": "CFO"},
            headers=payroll_h,
        )
        assert r_pay_forb.status_code == 403, r_pay_forb.text
        assert "FIELD_EDIT_FORBIDDEN" in r_pay_forb.text

        # Dual-role Manager + is_payroll_admin: union on direct report B, only PII on non-report C
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.memberships SET is_payroll_admin = true WHERE id = $1::uuid;",
                globex.manager.membership_id,
            )
        finally:
            await conn.close()

        r_dual_b = await async_client.patch(
            f"/api/v1/employees/{b_id}",
            json={"job_title": "Lead Analyst", "cnic": "42101-6666666-6"},
            headers=mgr_a_h,
        )
        assert r_dual_b.status_code == 200, r_dual_b.text
        assert r_dual_b.json()["job_title"] == "Lead Analyst"

        r_dual_c_forb = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"job_title": "Nope"},
            headers=mgr_a_h,
        )
        assert r_dual_c_forb.status_code == 403, r_dual_c_forb.text
        assert "FIELD_EDIT_FORBIDDEN" in r_dual_c_forb.text

        # HR user_id integrity checks (400 USER_NOT_IN_TENANT, 409 USER_ALREADY_LINKED, unlink/relink + audit)
        # Note: acme.owner is strictly Acme-only (acme.employee may be cross-company candidate2)
        r_cross_link = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"user_id": acme.owner.user_id},
            headers=hr_h,
        )
        assert r_cross_link.status_code == 400, r_cross_link.text
        assert "USER_NOT_IN_TENANT" in r_cross_link.text

        r_dup_patch = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"user_id": globex.employee.user_id},
            headers=hr_h,
        )
        assert r_dup_patch.status_code == 409, r_dup_patch.text
        assert "USER_ALREADY_LINKED" in r_dup_patch.text

        r_dup_post = await async_client.post(
            "/api/v1/employees",
            json={
                "full_name": "Duplicate Linker",
                "email": "dup.linker@globex.internal",
                "user_id": globex.employee.user_id,
                "department_id": dept_id,
                "job_title": "Engineer",
                "employment_type": "full_time",
                "join_date": "2025-01-01",
            },
            headers=hr_h,
        )
        assert r_dup_post.status_code == 409, r_dup_post.text
        assert "USER_ALREADY_LINKED" in r_dup_post.text

        r_link = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"user_id": linkable_u.user_id},
            headers=hr_h,
        )
        assert r_link.status_code == 200, r_link.text
        assert r_link.json()["user_id"] == linkable_u.user_id

        r_unlink = await async_client.patch(
            f"/api/v1/employees/{c_id}",
            json={"user_id": None},
            headers=hr_h,
        )
        assert r_unlink.status_code == 200, r_unlink.text
        assert r_unlink.json()["user_id"] is None

        # Verify employee.user_link_changed audit rows contain strictly IDs (zero emails)
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            audit_rows = await conn.fetch(
                """
                SELECT details::text AS details_text
                FROM public.audit_logs
                WHERE tenant_id = $1::uuid
                  AND action = 'employee.user_link_changed'
                  AND target_id = $2;
                """,
                globex.tenant_id,
                c_id,
            )
            assert len(audit_rows) == 2
            for row in audit_rows:
                assert "@" not in row["details_text"]
                assert "42101-" not in row["details_text"]
        finally:
            await conn.close()

        # Cross-tenant PATCH -> 404
        assert (
            await async_client.patch(
                f"/api/v1/employees/{c_id}",
                json={"job_title": "Cross"},
                headers=acme_h,
            )
        ).status_code == 404
    finally:
        await _cleanup_globex_state(globex.tenant_id, temp_user_ids=temp_users)


@pytest.mark.asyncio
async def test_p2_02_policy_brain_rejects_email_fallback_for_unlinked_user(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies P2-02:
    An authenticated user whose email matches a seeded Employee row (with leave balance
    and a reporting manager) but whose Employee.user_id is NULL receives employee_id=None
    from build_request_context and zero personal data from all Policy Brain tools.
    """
    globex = isolation_context.company_b
    await _cleanup_globex_state(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            dept_id = str(
                await conn.fetchval(
                    "INSERT INTO public.departments (tenant_id, name, code) "
                    "VALUES ($1::uuid, 'Engineering', 'ENG') RETURNING id;",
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
                        $1::uuid, $2::uuid, 'GLX-MGR-PB', 'Globex Manager',
                        $3, $4::uuid, 'Engineering Lead', 'full_time', $5, 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.manager.user_id,
                    globex.manager.email,
                    dept_id,
                    date(2023, 1, 1),
                )
            )
            unlinked_emp_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        department_id, manager_id, job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, NULL, 'GLX-UNL-PB', 'Unlinked Same Email',
                        $2, $3::uuid, $4::uuid, 'Software Engineer', 'full_time', $5, 'active'
                    )
                    RETURNING id;
                    """,
                    globex.tenant_id,
                    globex.employee.email,
                    dept_id,
                    mgr_emp_id,
                    date(2024, 1, 1),
                )
            )
            lt_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.leave_types (
                        tenant_id, code, name, annual_allowance_days, accrual_mode,
                        carry_forward_cap_days, is_active
                    )
                    VALUES ($1::uuid, 'annual', 'Annual Leave', 20.00, 'upfront', 5.00, true)
                    RETURNING id;
                    """,
                    globex.tenant_id,
                )
            )
            await conn.execute(
                """
                INSERT INTO public.leave_balances (
                    tenant_id, employee_id, leave_type_id, year,
                    allocated_days, carried_forward_days, used_days, reserved_days
                )
                VALUES ($1::uuid, $2::uuid, $3::uuid, 2026, 20.0, 0.0, 2.0, 0.0);
                """,
                globex.tenant_id,
                unlinked_emp_id,
                lt_id,
            )
        finally:
            await conn.close()

        actor = AuthenticatedUserContext(
            user_id=globex.employee.user_id,
            clerk_user_id=globex.employee.clerk_user_id,
            email=globex.employee.email,
            name="Unlinked Caller",
            tenant_id=globex.tenant_id,
            clerk_org_id=globex.clerk_org_id,
            tenant_name=globex.name,
            role="employee",
            is_hr_head=False,
            is_payroll_admin=False,
            permissions=["employee"],
        )

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
            ctx = await build_request_context(db, actor)
            assert ctx.employee_id is None

            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)
            bal_res = await toolkit.get_my_leave_balance(year=2026)
            assert bal_res["linked_employee"] is False
            assert bal_res["balances"] == []
            assert "not linked" in bal_res["detail"].lower()

            req_res = await toolkit.get_my_leave_requests()
            assert req_res["linked_employee"] is False
            assert req_res["requests"] == []
            assert "not linked" in req_res["detail"].lower()

            mgr_res = await toolkit.get_my_manager()
            assert mgr_res["linked_employee"] is False
            assert mgr_res["has_manager"] is False
            assert mgr_res["manager"] is None

            leave_res = await toolkit.start_leave_request(
                "I want annual leave from 2026-11-02 to 2026-11-03"
            )
            assert leave_res["status"] == "no_employee_profile"
            assert leave_res["confirm_card"] is None
    finally:
        await _cleanup_globex_state(globex.tenant_id)
