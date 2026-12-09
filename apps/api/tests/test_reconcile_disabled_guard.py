"""
Paired Regression Tests for Synthetic Sheets Drift Reconcile Disable Guard (P1-10).
Verifies REST 503, Service exception, MCP exception, 13-tool registration preservation,
and staging/production config rejection.
"""

import uuid

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.core.clerk import register_test_signing_key
from app.core.config import Settings, settings
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_sheets_service
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.mcp import (
    ALL_MCP_TOOLS,
    MCPExecutionContext,
    MCPFeatureDisabledError,
    mcp_execution_context,
)
from app.mcp.sheets_mcp import reconcile_sheets_drift_tool
from app.models.sheets import SheetsDriftLog
from app.models.tenant import set_tenant_context
from app.services.sheets_sync_service import SheetsReconcileDisabledError, SheetsSyncService
from tests.isolation_harness import TEST_ISOLATION_KID, MultiTenantTestContext, _public_key


@pytest.fixture(autouse=True)
def setup_keys() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


@pytest.mark.asyncio
async def test_reconcile_endpoint_service_and_mcp_fail_closed_by_default(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    With default SHEETS_RECONCILE_ENABLED=False:
    - POST /api/v1/connectors/sheets/reconcile returns 503 SHEETS_RECONCILE_DISABLED
      with zero sheets_drift_logs rows and zero FakeSheetsService mutations.
    - SheetsSyncService.reconcile_drift raises SheetsReconcileDisabledError.
    - reconcile_sheets_drift_tool raises MCPFeatureDisabledError while 13 MCP tools stay registered.
    """
    assert settings.SHEETS_RECONCILE_ENABLED is False
    ctx = isolation_context
    owner = ctx.company_a.owner
    headers = {"Authorization": f"Bearer {owner.token}"}

    sheets_service = get_sheets_service(ctx.company_a.tenant_id)
    if isinstance(sheets_service, FakeSheetsService):
        sheets_service.reset()
        sheets_service.inject_drift(
            "fake_sheet_employee_directory",
            "Employees",
            row_idx=4,
            col_idx=4,
            value="UntouchedDrift",
        )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, owner.clerk_user_id)
        before_count = int(
            (
                await session.execute(
                    select(func.count(SheetsDriftLog.id)).where(
                        SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                    )
                )
            ).scalar()
            or 0
        )

    # 1. REST endpoint returns 503 SHEETS_RECONCILE_DISABLED
    resp = await async_client.post(
        "/api/v1/connectors/sheets/reconcile",
        headers=headers,
        json={"spreadsheet_id": "fake_sheet_employee_directory"},
    )
    assert resp.status_code == 503, resp.text
    assert "SHEETS_RECONCILE_DISABLED" in resp.text

    # Zero drift rows added & fake sheet untouched
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, owner.clerk_user_id)
        after_count = int(
            (
                await session.execute(
                    select(func.count(SheetsDriftLog.id)).where(
                        SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                    )
                )
            ).scalar()
            or 0
        )
        assert after_count == before_count

        # 2. Service layer raises SheetsReconcileDisabledError
        with pytest.raises(SheetsReconcileDisabledError, match="SHEETS_RECONCILE_DISABLED"):
            await SheetsSyncService.reconcile_drift(
                session=session,
                tenant_id=ctx.company_a.tenant_id,
                spreadsheet_id="fake_sheet_employee_directory",
                actor_id=owner.user_id,
            )

    if isinstance(sheets_service, FakeSheetsService):
        rows = await sheets_service.read_range("fake_sheet_employee_directory", "Employees!A1:F10")
        emp4 = next(r for r in rows if len(r) > 0 and r[0] == "EMP-004")
        assert emp4[4] == "UntouchedDrift"

    # 3. MCP tool raises MCPFeatureDisabledError while remaining registered in all 13 tools
    assert len(ALL_MCP_TOOLS) == 13
    assert any(t.__name__ == "reconcile_sheets_drift_tool" for t in ALL_MCP_TOOLS)
    mcp_ctx = MCPExecutionContext(
        tenant_id=uuid.UUID(ctx.company_a.tenant_id),
        user_id=uuid.UUID(owner.user_id),
        role="owner",
    )
    with (
        mcp_execution_context(mcp_ctx),
        pytest.raises(MCPFeatureDisabledError, match="SHEETS_RECONCILE_DISABLED"),
    ):
        await reconcile_sheets_drift_tool(
            spreadsheet_id="fake_sheet_employee_directory",
            sheet_name="Employees",
        )


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_settings_rejects_reconcile_enabled_in_restricted_envs(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    monkeypatch.delenv("SHEETS_RECONCILE_ENABLED", raising=False)
    strong_pw = "StrongAppPass_9876543210_Secure"
    with pytest.raises(ValidationError, match="SHEETS_RECONCILE_ENABLED"):
        Settings(
            _env_file=None,
            ENVIRONMENT=env_name,
            USE_FAKE_INTEGRATIONS=False,
            DEBUG=False,
            DEV_CLERK_ORG_FALLBACK=False,
            AUTH_EMAIL_LINKING_ENABLED=False,
            SHEETS_RECONCILE_ENABLED=True,
            DATABASE_URL=f"postgresql+asyncpg://agentic_hr_app:{strong_pw}@db.prod.local:5432/agentic_hr",
            MIGRATION_DATABASE_URL=f"postgresql+asyncpg://agentic_hr_migrator:{strong_pw}@db.prod.local:5432/agentic_hr",
            CLERK_ISSUER="https://clerk.example.com",
            CLERK_JWKS_URL="https://clerk.example.com/.well-known/jwks.json",
            CLERK_AUTHORIZED_PARTY="https://app.example.com",
            SECRET_KEY="prod-secret-key-at-least-32-bytes-long-verified",
            FIELD_ENCRYPTION_KEY="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
            RATE_LIMIT_FAIL_OPEN=False,
        )
