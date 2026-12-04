"""
Paired Regression & Adversarial Tests for Per-Tenant Maker-Checker Control (P3-11).
Verifies fail-closed default enforcement, owner/non-owner RBAC on /api/v1/settings/security,
immutable ID-only audit logging, request-changes symmetry, and cross-tenant RLS isolation.
"""

import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.core.clerk import register_test_signing_key
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
    assert_table_tenant_isolation,
    create_isolation_token,
)


@pytest_asyncio.fixture(autouse=True)
async def setup_and_restore_security_settings(
    isolation_context: MultiTenantTestContext,
):
    """Ensures Globex retains default fail-closed enforcement and Acme stays False after test."""
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    yield
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            "DELETE FROM public.tenant_security_settings WHERE tenant_id = $1::uuid;",
            isolation_context.company_b.tenant_id,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.tenant_security_settings (tenant_id, maker_checker_enforced)
            VALUES ($1::uuid, false)
            ON CONFLICT (tenant_id) DO UPDATE
            SET maker_checker_enforced = false, updated_at = now();
            """,
            isolation_context.company_a.tenant_id,
        )
    finally:
        await admin_conn.close()


def _leave_approval_payload(approver_role: str = "owner") -> dict[str, object]:
    return {
        "approval_type": "leave_request",
        "payload": {
            "leave_type": "casual",
            "start_date": "2026-12-20",
            "end_date": "2026-12-21",
            "days_count": 2.0,
            "reason": "Maker-checker regression test.",
        },
        "approver_role": approver_role,
    }


@pytest.mark.asyncio
async def test_01_maker_checker_blocks_owner_and_manager_self_decision_by_default(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    On Globex (no override row -> fail-closed True), both Owner and Manager are blocked
    with 403 MAKER_CHECKER_VIOLATION when attempting to approve or request-changes on
    their own approval requests, while a distinct approver succeeds.
    """
    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    mgr_headers = {"Authorization": f"Bearer {globex.manager.token}"}

    # Ensure Globex starts at fail-closed default
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            "DELETE FROM public.tenant_security_settings WHERE tenant_id = $1::uuid;",
            globex.tenant_id,
        )
    finally:
        await admin_conn.close()

    get_resp = await async_client.get("/api/v1/settings/security", headers=owner_headers)
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["maker_checker_enforced"] is True

    # 1. Owner creates approval requiring owner -> self-approve & self-request-changes blocked
    owner_appr = await async_client.post(
        "/api/v1/approvals",
        headers=owner_headers,
        json=_leave_approval_payload("owner"),
    )
    assert owner_appr.status_code == 201, owner_appr.text
    owner_appr_id = owner_appr.json()["id"]

    self_approve = await async_client.post(
        f"/api/v1/approvals/{owner_appr_id}/approve",
        headers=owner_headers,
        json={"reason": "Owner self-approval attempt"},
    )
    assert self_approve.status_code == 403, self_approve.text
    assert "MAKER_CHECKER_VIOLATION" in self_approve.text
    assert "/api/v1/settings/security" in self_approve.text

    self_rc = await async_client.post(
        f"/api/v1/approvals/{owner_appr_id}/request-changes",
        headers=owner_headers,
        json={"reason": "Owner self-request-changes attempt"},
    )
    assert self_rc.status_code == 403, self_rc.text
    assert "MAKER_CHECKER_VIOLATION" in self_rc.text

    # 2. Manager creates approval requiring manager -> self-approve blocked, Owner succeeds
    mgr_appr = await async_client.post(
        "/api/v1/approvals",
        headers=mgr_headers,
        json=_leave_approval_payload("manager"),
    )
    assert mgr_appr.status_code == 201, mgr_appr.text
    mgr_appr_id = mgr_appr.json()["id"]

    mgr_self = await async_client.post(
        f"/api/v1/approvals/{mgr_appr_id}/approve",
        headers=mgr_headers,
        json={"reason": "Manager self-approval attempt"},
    )
    assert mgr_self.status_code == 403
    assert "MAKER_CHECKER_VIOLATION" in mgr_self.text

    distinct_approve = await async_client.post(
        f"/api/v1/approvals/{mgr_appr_id}/approve",
        headers=owner_headers,
        json={"reason": "Approved by distinct owner"},
    )
    assert distinct_approve.status_code == 200, distinct_approve.text
    assert distinct_approve.json()["status"] == "approved"


@pytest.mark.asyncio
async def test_02_owner_can_disable_maker_checker_with_audit_and_non_owner_still_blocked(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Owner PUT /api/v1/settings/security {"maker_checker_enforced": false} returns 200,
    writes an ID-only tenant_security_settings.updated audit log, allows Owner self-decision,
    and still blocks non-owner self-decision with 403.
    """
    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    mgr_headers = {"Authorization": f"Bearer {globex.manager.token}"}

    put_resp = await async_client.put(
        "/api/v1/settings/security",
        headers=owner_headers,
        json={"maker_checker_enforced": False},
    )
    assert put_resp.status_code == 200, put_resp.text
    body = put_resp.json()
    assert body["tenant_id"] == globex.tenant_id
    assert body["maker_checker_enforced"] is False
    assert body["updated_by"] == globex.owner.user_id

    # Verify audit log has old/new values and IDs only (no email PII)
    audit_resp = await async_client.get(
        "/api/v1/audit/logs",
        headers=owner_headers,
        params={"action": "tenant_security_settings.updated"},
    )
    assert audit_resp.status_code == 200
    logs = audit_resp.json()
    assert len(logs) >= 1
    latest = logs[0]
    assert latest["details"]["old_maker_checker_enforced"] is True
    assert latest["details"]["new_maker_checker_enforced"] is False
    assert latest["details"]["actor_user_id"] == globex.owner.user_id
    assert globex.owner.email not in str(latest["details"])

    # Owner self-approval now succeeds
    owner_appr = await async_client.post(
        "/api/v1/approvals",
        headers=owner_headers,
        json=_leave_approval_payload("owner"),
    )
    assert owner_appr.status_code == 201
    owner_appr_id = owner_appr.json()["id"]

    owner_self = await async_client.post(
        f"/api/v1/approvals/{owner_appr_id}/approve",
        headers=owner_headers,
        json={"reason": "Single-owner mode self-approval"},
    )
    assert owner_self.status_code == 200, owner_self.text
    assert owner_self.json()["status"] == "approved"

    # Manager self-approval MUST remain blocked even when maker_checker_enforced=False
    mgr_appr = await async_client.post(
        "/api/v1/approvals",
        headers=mgr_headers,
        json=_leave_approval_payload("manager"),
    )
    assert mgr_appr.status_code == 201
    mgr_self = await async_client.post(
        f"/api/v1/approvals/{mgr_appr.json()['id']}/approve",
        headers=mgr_headers,
        json={"reason": "Non-owner self-approval still blocked"},
    )
    assert mgr_self.status_code == 403
    assert "MAKER_CHECKER_VIOLATION" in mgr_self.text


@pytest.mark.asyncio
async def test_03_settings_security_rbac_and_cross_tenant_rls_isolation(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies GET/PUT RBAC on /api/v1/settings/security and strict RLS isolation on
    public.tenant_security_settings across Acme and Globex.
    """
    acme = isolation_context.company_a
    globex = isolation_context.company_b

    acme_owner_h = {"Authorization": f"Bearer {acme.owner.token}"}
    acme_hr_h = {
        "Authorization": (
            f"Bearer {create_isolation_token('user_test_recruiter_02', acme.clerk_org_id, 'member')}"
        )
    }  # is_hr_head=True on Acme
    acme_plain_mgr_h = {"Authorization": f"Bearer {acme.manager.token}"}  # is_hr_head=False
    acme_emp_h = {"Authorization": f"Bearer {acme.employee.token}"}

    globex_owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    globex_hr_h = {"Authorization": f"Bearer {globex.manager.token}"}  # is_hr_head=True on Globex
    globex_emp_h = {"Authorization": f"Bearer {globex.employee.token}"}

    # PUT restricted strictly to owner (hr_head, plain manager, employee get 403)
    for denied_headers in (
        acme_hr_h,
        acme_plain_mgr_h,
        acme_emp_h,
        globex_hr_h,
        globex_emp_h,
    ):
        r_put = await async_client.put(
            "/api/v1/settings/security",
            headers=denied_headers,
            json={"maker_checker_enforced": False},
        )
        assert r_put.status_code == 403

    # GET allowed for owner and hr_head, denied for plain manager and employee
    for allowed_headers in (acme_owner_h, acme_hr_h, globex_owner_h, globex_hr_h):
        assert (
            await async_client.get("/api/v1/settings/security", headers=allowed_headers)
        ).status_code == 200
    for denied_get_headers in (acme_plain_mgr_h, acme_emp_h, globex_emp_h):
        assert (
            await async_client.get("/api/v1/settings/security", headers=denied_get_headers)
        ).status_code == 403

    # Toggling Acme does not affect Globex
    r_acme_on = await async_client.put(
        "/api/v1/settings/security",
        headers=acme_owner_h,
        json={"maker_checker_enforced": True},
    )
    assert r_acme_on.status_code == 200
    r_acme_off = await async_client.put(
        "/api/v1/settings/security",
        headers=acme_owner_h,
        json={"maker_checker_enforced": False},
    )
    assert r_acme_off.status_code == 200
    r_globex_get = await async_client.get("/api/v1/settings/security", headers=globex_owner_h)
    assert r_globex_get.status_code == 200
    assert r_globex_get.json()["maker_checker_enforced"] is True

    # Ensure both tenants have rows to run 6-point Forced RLS table isolation verification
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        row_a = await admin_conn.fetchval(
            """
            INSERT INTO public.tenant_security_settings (tenant_id, maker_checker_enforced)
            VALUES ($1::uuid, false)
            ON CONFLICT (tenant_id) DO UPDATE SET updated_at = now()
            RETURNING id;
            """,
            acme.tenant_id,
        )
        row_b = await admin_conn.fetchval(
            """
            INSERT INTO public.tenant_security_settings (tenant_id, maker_checker_enforced)
            VALUES ($1::uuid, true)
            ON CONFLICT (tenant_id) DO UPDATE SET updated_at = now()
            RETURNING id;
            """,
            globex.tenant_id,
        )
        await assert_table_tenant_isolation(
            table_name="tenant_security_settings",
            company_a_tenant_id=acme.tenant_id,
            company_b_tenant_id=globex.tenant_id,
            company_a_row_id=str(row_a),
            company_b_row_id=str(row_b),
            insert_sql_factory=lambda target_t: (
                "INSERT INTO public.tenant_security_settings (id, tenant_id, maker_checker_enforced) VALUES ($1::uuid, $2::uuid, true);",
                [str(uuid.uuid4()), target_t],
            ),
        )
    finally:
        await admin_conn.execute(
            "DELETE FROM public.tenant_security_settings WHERE tenant_id = $1::uuid;",
            globex.tenant_id,
        )
        await admin_conn.close()
