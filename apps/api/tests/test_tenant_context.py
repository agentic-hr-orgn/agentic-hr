"""
Tests for PostgreSQL Tenant Context, Row-Level Security primitives, and P3-04 legacy header removal.
Verifies set_config(..., true) parameterization, transaction scoping, and CORS/security cleanup.
"""

import httpx
import pytest

import app.core.security as security_mod
from app.db.session import AsyncSessionLocal
from app.models.tenant import get_tenant_context, set_tenant_context


@pytest.mark.asyncio
async def test_set_and_get_tenant_context() -> None:
    """Verifies that set_tenant_context sets app.current_tenant_id within a transaction."""
    test_tenant = "tenant-acme-test-999"

    async with AsyncSessionLocal() as session, session.begin():
        # Initially, tenant context should be empty/null
        initial_context = await get_tenant_context(session)
        assert initial_context in ("", None)

        # Set the tenant context using set_config(..., true)
        await set_tenant_context(session, test_tenant)

        # Verify it matches the test tenant within this transaction
        active_context = await get_tenant_context(session)
        assert active_context == test_tenant


@pytest.mark.asyncio
async def test_set_tenant_context_validation() -> None:
    """Verifies that empty tenant_id values are rejected."""
    async with AsyncSessionLocal() as session:
        with pytest.raises(ValueError, match="tenant_id must be a valid non-empty string"):
            await set_tenant_context(session, "")

        with pytest.raises(ValueError, match="tenant_id must be a valid non-empty string"):
            await set_tenant_context(session, "   ")


@pytest.mark.asyncio
async def test_legacy_tenant_context_removed_and_cors_headers_clean(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifies P3-04: TenantContext/get_current_tenant removed and CORS blocks legacy headers."""
    assert hasattr(security_mod, "get_current_tenant") is False
    assert hasattr(security_mod, "TenantContext") is False

    resp = await async_client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert resp.status_code == 200
    allow_headers = resp.headers.get("access-control-allow-headers", "").lower()
    assert "x-tenant-id" not in allow_headers
    assert "x-e2e-test" not in allow_headers
