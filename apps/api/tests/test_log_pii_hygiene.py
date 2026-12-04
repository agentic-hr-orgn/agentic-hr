"""
Paired Regression Tests for Log PII Hygiene (P3-12).
Triggers authentication, RBAC, kill-switch, and approval denial paths at DEBUG level
and asserts zero caller email strings are written to application logs.
"""

import logging

import asyncpg
import httpx
import pytest

from app.core.clerk import register_test_signing_key
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
    create_isolation_token,
)


@pytest.fixture(autouse=True)
def setup_isolation_keys() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


@pytest.mark.asyncio
async def test_security_and_approval_denial_logs_contain_zero_emails(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = isolation_context
    acme = ctx.company_a
    globex = ctx.company_b

    caplog.set_level(logging.DEBUG)
    caplog.clear()

    # 1. security.py: unknown/no-membership token
    no_mem_token = create_isolation_token(
        sub=globex.employee.clerk_user_id,
        org_id=acme.clerk_org_id,
        org_role="member",
    )
    r_no_mem = await async_client.get(
        "/api/v1/approvals",
        headers={"Authorization": f"Bearer {no_mem_token}"},
    )
    assert r_no_mem.status_code == 403

    # 2. security.py: role, hr_head, and payroll_admin denials
    emp_headers = {"Authorization": f"Bearer {acme.employee.token}"}
    mgr_headers = {"Authorization": f"Bearer {globex.manager.token}"}
    owner_headers = {"Authorization": f"Bearer {acme.owner.token}"}

    assert (
        await async_client.get("/api/v1/auth/test/owner", headers=emp_headers)
    ).status_code == 403
    assert (
        await async_client.get("/api/v1/auth/test/hr-head", headers=emp_headers)
    ).status_code == 403
    assert (
        await async_client.get("/api/v1/auth/test/payroll-admin", headers=emp_headers)
    ).status_code == 403
    assert (
        await async_client.put(
            "/api/v1/settings/security",
            headers=mgr_headers,
            json={"maker_checker_enforced": False},
        )
    ).status_code == 403

    # 3. security.py: suspended tenant denial
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            "UPDATE public.tenants SET is_suspended = true, status = 'suspended' WHERE id = $1::uuid;",
            globex.tenant_id,
        )
        r_susp = await async_client.get("/api/v1/approvals", headers=mgr_headers)
        assert r_susp.status_code == 403
    finally:
        await admin_conn.execute(
            "UPDATE public.tenants SET is_suspended = false, status = 'active' WHERE id = $1::uuid;",
            globex.tenant_id,
        )
        await admin_conn.close()

    # 4. approval_service.py: self-decide denial, approver auth denial, terminal conflict, resubmit denial
    mgr_acme_headers = {"Authorization": f"Bearer {acme.manager.token}"}
    c_mgr = await async_client.post(
        "/api/v1/approvals",
        headers=mgr_acme_headers,
        json={
            "approval_type": "leave_request",
            "payload": {
                "leave_type": "casual",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
                "days_count": 2.0,
                "reason": "Log hygiene test.",
            },
            "approver_role": "owner",
        },
    )
    assert c_mgr.status_code == 201
    appr_id = c_mgr.json()["id"]

    # Self-decide / approver auth denial by manager
    assert (
        await async_client.post(f"/api/v1/approvals/{appr_id}/approve", headers=mgr_acme_headers)
    ).status_code == 403

    # Approver auth denial by employee
    assert (
        await async_client.post(f"/api/v1/approvals/{appr_id}/approve", headers=emp_headers)
    ).status_code == 403

    # Request changes then unauthorized resubmit by employee
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_id}/request-changes",
            headers=owner_headers,
            json={"reason": "Add details"},
        )
    ).status_code == 200
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_id}/resubmit",
            headers=emp_headers,
            json={
                "payload": {
                    "leave_type": "casual",
                    "start_date": "2026-12-20",
                    "end_date": "2026-12-21",
                    "days_count": 2.0,
                    "reason": "Unauthorized resubmit attempt.",
                }
            },
        )
    ).status_code == 403

    # Manager resubmits, owner approves, then manager hits terminal-state conflict
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_id}/resubmit",
            headers=mgr_acme_headers,
            json={
                "payload": {
                    "leave_type": "casual",
                    "start_date": "2026-12-20",
                    "end_date": "2026-12-21",
                    "days_count": 2.0,
                    "reason": "Corrected details.",
                }
            },
        )
    ).status_code == 200
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_id}/approve",
            headers=owner_headers,
            json={"reason": "Approved"},
        )
    ).status_code == 200
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_id}/approve",
            headers=owner_headers,
            json={"reason": "Duplicate"},
        )
    ).status_code == 409

    # Globex owner self-decide denial
    globex_owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    c_glx = await async_client.post(
        "/api/v1/approvals",
        headers=globex_owner_h,
        json={
            "approval_type": "leave_request",
            "payload": {
                "leave_type": "casual",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
                "days_count": 2.0,
                "reason": "Globex owner self-decide log check.",
            },
            "approver_role": "owner",
        },
    )
    assert c_glx.status_code == 201
    assert (
        await async_client.post(
            f"/api/v1/approvals/{c_glx.json()['id']}/approve",
            headers=globex_owner_h,
        )
    ).status_code == 403

    # Assert zero caller email addresses leaked into logs
    sensitive_emails = {
        acme.owner.email,
        acme.manager.email,
        acme.employee.email,
        globex.owner.email,
        globex.manager.email,
        globex.employee.email,
    }
    logged = caplog.text.lower()
    for email in sensitive_emails:
        assert email.lower() not in logged, f"Email PII leaked into logs: {email}"
