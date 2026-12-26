"""
Paired regression & adversarial tests for P2-52:
/api/v1/auth/test/* routes are strictly non-production, omitted from staging/production
routers and OpenAPI schemas, and guarded by require_non_production returning HTTP 404.
"""

import httpx
import pytest

from app.core.config import settings
from app.main import create_app
from tests.isolation_harness import MultiTenantTestContext

_TEST_AUTH_PATHS = (
    "/api/v1/auth/test/owner",
    "/api/v1/auth/test/manager",
    "/api/v1/auth/test/hr-head",
    "/api/v1/auth/test/payroll-admin",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["staging", "production"])
async def test_auth_test_routes_omitted_from_app_and_openapi_in_restricted_envs(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
    restricted_app = create_app()

    schema_paths = set(restricted_app.openapi().get("paths", {}).keys())

    # Production auth endpoints remain present in OpenAPI and mounted in routing
    assert "/api/v1/auth/me" in schema_paths
    assert "/api/v1/auth/memberships/{membership_id}" in schema_paths

    # All 4 test routes are completely absent from OpenAPI
    for path in _TEST_AUTH_PATHS:
        assert path not in schema_paths, f"{path} unexpectedly exposed in OpenAPI in {env_name}"

    transport = httpx.ASGITransport(app=restricted_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # /api/v1/auth/me is mounted (returns 401 unauthenticated, not 404)
        me_resp = await client.get("/api/v1/auth/me")
        assert me_resp.status_code == 401

        for path in _TEST_AUTH_PATHS:
            resp = await client.get(path)
            assert resp.status_code == 404, f"{path} returned {resp.status_code} in {env_name}"


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["staging", "production"])
async def test_require_non_production_defense_in_depth_returns_404_even_with_owner_token(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    """
    Even against an already-constructed app instance where routes were mounted in test mode,
    the require_non_production dependency returns HTTP 404 before auth/RBAC runs.
    """
    owner_headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)

    for path in _TEST_AUTH_PATHS:
        unauth_resp = await async_client.get(path)
        assert unauth_resp.status_code == 404, f"Unauth {path} returned {unauth_resp.status_code}"

        owner_resp = await async_client.get(path, headers=owner_headers)
        assert owner_resp.status_code == 404, f"Owner {path} returned {owner_resp.status_code}"


@pytest.mark.asyncio
async def test_auth_test_routes_registered_and_enforce_rbac_in_non_production(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    owner_headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    emp_headers = {"Authorization": f"Bearer {isolation_context.company_a.employee.token}"}

    dev_app = create_app()
    schema_paths = set(dev_app.openapi().get("paths", {}).keys())
    for path in _TEST_AUTH_PATHS:
        assert path in schema_paths
        assert (await async_client.get(path, headers=owner_headers)).status_code == 200
        assert (await async_client.get(path, headers=emp_headers)).status_code == 403
