"""
Backend API endpoint verification tests using HTTPX.
Tests authenticated synthetic business endpoints, CORS header lock, and legacy tenant-header removal (P3-04).
"""

import httpx
import pytest

import app.core.security as security_mod
from tests.isolation_harness import MultiTenantTestContext


@pytest.mark.asyncio
async def test_get_company_profile_httpx(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that GET /api/synthetic/company requires auth and resolves org from JWT."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    response = await async_client.get("/api/synthetic/company", headers=headers)

    assert response.status_code == 200
    assert "X-Request-ID" in response.headers

    data = response.json()
    assert data["name"] == "Acme Tech Solutions"
    assert data["domain"] == "acmetech.internal"
    assert data["total_employees"] == 40
    assert len(data["test_accounts"]) == 6
    assert len(data["policy_documents"]) == 6


@pytest.mark.asyncio
async def test_get_employees_httpx(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that GET /api/synthetic/employees returns synthetic employee records."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    response = await async_client.get("/api/synthetic/employees", headers=headers)

    assert response.status_code == 200
    assert "X-Request-ID" in response.headers

    employees = response.json()
    assert isinstance(employees, list)
    assert len(employees) >= 6

    first_employee = employees[0]
    assert "employee_id" in first_employee
    assert "name" in first_employee
    assert "email" in first_employee
    assert "department" in first_employee
    assert "role" in first_employee
    assert "status" in first_employee


@pytest.mark.asyncio
async def test_send_test_email_httpx(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that POST /api/synthetic/test-email dispatches a simulated email for verified tenant."""
    ctx = isolation_context
    headers = {
        "Authorization": f"Bearer {ctx.company_a.owner.token}",
        "X-Tenant-ID": ctx.company_b.tenant_id,
    }
    params = {
        "to_email": "candidate1@globex-corp.example",
        "subject": "Automated Pytest HTTPX Verification",
        "body": "Synthetic email sent via async HTTPX test suite.",
    }
    response = await async_client.post("/api/synthetic/test-email", headers=headers, params=params)

    assert response.status_code == 200
    assert "X-Request-ID" in response.headers

    data = response.json()
    assert data["status"] == "success"
    assert data["tenant_id"] == ctx.company_a.tenant_id
    assert "result" in data


@pytest.mark.asyncio
async def test_sheets_view_httpx(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that GET /api/synthetic/sheets-view returns synchronized directory view."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    response = await async_client.get("/api/synthetic/sheets-view", headers=headers)

    assert response.status_code == 200
    rows = response.json()
    assert isinstance(rows, list)
    assert len(rows) > 0


@pytest.mark.asyncio
async def test_synthetic_routes_auth_rbac_and_p3_04_surface_removed(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies P3-04:
    1. Legacy get_current_tenant and TenantContext are completely deleted from app.core.security.
    2. CORS preflight allow-headers excludes X-Tenant-ID and X-E2E-Test.
    3. /api/synthetic/* rejects unauthenticated (401) and employee (403) callers, and ignores X-Tenant-ID.
    """
    assert hasattr(security_mod, "get_current_tenant") is False
    assert hasattr(security_mod, "TenantContext") is False

    cors_resp = await async_client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization,Content-Type",
        },
    )
    assert cors_resp.status_code == 200
    allow_headers = cors_resp.headers.get("access-control-allow-headers", "").lower()
    assert "x-tenant-id" not in allow_headers
    assert "x-e2e-test" not in allow_headers

    ctx = isolation_context
    for path in (
        "/api/synthetic/company",
        "/api/synthetic/employees",
        "/api/synthetic/sheets-view",
    ):
        r_unauth = await async_client.get(path)
        assert r_unauth.status_code == 401

        r_emp = await async_client.get(
            path,
            headers={"Authorization": f"Bearer {ctx.company_a.employee.token}"},
        )
        assert r_emp.status_code == 403

    r_post_unauth = await async_client.post("/api/synthetic/test-email")
    assert r_post_unauth.status_code == 401
    r_post_emp = await async_client.post(
        "/api/synthetic/test-email",
        headers={"Authorization": f"Bearer {ctx.company_a.employee.token}"},
    )
    assert r_post_emp.status_code == 403

    # Company B owner gets Globex dataset even if X-Tenant-ID tries to spoof Acme
    r_globex = await async_client.get(
        "/api/synthetic/company",
        headers={
            "Authorization": f"Bearer {ctx.company_b.owner.token}",
            "X-Tenant-ID": ctx.company_a.tenant_id,
        },
    )
    assert r_globex.status_code == 200
    assert r_globex.json()["name"] == "Globex Corporation"
