"""
Paired Regression & Adversarial Tests for Tenant Spreadsheet Registry & Ownership (P2-35, P2-36).
Covers:
- Idempotent provisioning (`POST /sheets/provision` twice returns identical registry rows & 1 ID)
- Provision & listing RBAC (`owner` / `is_hr_head` vs `manager` vs `employee`)
- Forced RLS cross-tenant isolation on `public.tenant_spreadsheets`
- Archived registry rows ignored by REST and MCP ownership resolution
- Direct SQL adversarial check: `agentic_hr_app` cannot DELETE or TRUNCATE `tenant_spreadsheets`
- REST `/sheets/sync` & `/sheets/reconcile` 400 SPREADSHEET_NOT_REGISTERED and 409 NO_SPREADSHEET_REGISTERED
- MCP `verify_tenant_spreadsheet_ownership` & `resolve_tenant_default_spreadsheet` reject
  placeholder queue rows, Drive files, archived rows, and cross-tenant IDs
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import pytest
from sqlalchemy import select, update

from app.core.clerk import register_test_signing_key
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.factory import reset_all_fakes
from app.mcp import MCPExecutionContext, MCPPermissionDeniedError, mcp_execution_context
from app.mcp.sheets_mcp import read_sheets_range_tool, sync_sheets_tool
from app.mcp.validation import (
    resolve_tenant_default_spreadsheet,
    verify_tenant_spreadsheet_ownership,
)
from app.models.drive import DriveFileRecord
from app.models.sheets import SheetsSyncQueue, TenantSpreadsheet
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
    create_isolation_token,
    get_contexted_connection,
)


@pytest.fixture(autouse=True)
def _setup_keys_and_fakes() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    reset_all_fakes()


@pytest.fixture(autouse=True)
async def _flush_rl():
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)
    yield
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)


async def _connect_google(
    async_client: httpx.AsyncClient,
    token: str,
    email: str,
) -> None:
    now = datetime.now(UTC)
    resp = await async_client.post(
        "/api/v1/connectors/google/connect",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "provider": "google",
            "account_email": email,
            "scopes": ["gmail.send", "drive.file", "calendar.events"],
            "access_token": f"ya29.reg_{uuid.uuid4().hex[:8]}",
            "refresh_token": f"ref_reg_{uuid.uuid4().hex[:8]}",
            "token_expiry": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    cred_id = resp.json()["id"]
    await async_client.patch(
        f"/api/v1/connectors/{cred_id}/read-only",
        headers={"Authorization": f"Bearer {token}"},
        json={"is_read_only": False},
    )


async def _create_ephemeral_tenant_with_owner(
    *, with_google_cred: bool = True
) -> tuple[uuid.UUID, uuid.UUID, str, str]:
    """Creates a clean ephemeral tenant + owner user + active membership + optional Google cred."""
    t_id = uuid.uuid4()
    u_id = uuid.uuid4()
    org_id = f"org_reg_{t_id.hex[:10]}"
    clerk_sub = f"user_reg_{u_id.hex[:10]}"
    email = f"owner.{t_id.hex[:8]}@acme-tech.example"

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, $2, $3, 'active', false);
            """,
            t_id,
            f"Registry Test Corp {t_id.hex[:6]}",
            org_id,
        )
        await conn.execute(
            """
            INSERT INTO public.users (id, clerk_user_id, email, name)
            VALUES ($1, $2, $3, 'Registry Owner');
            """,
            u_id,
            clerk_sub,
            email,
        )
        owner_role_id = await conn.fetchval(
            "SELECT id FROM public.roles WHERE role_key = 'owner' LIMIT 1;"
        )
        await conn.execute(
            """
            INSERT INTO public.memberships (id, tenant_id, user_id, role_id, is_hr_head, status)
            VALUES ($1, $2, $3, $4, true, 'active');
            """,
            uuid.uuid4(),
            t_id,
            u_id,
            owner_role_id,
        )
    finally:
        await conn.close()

    token = create_isolation_token(sub=clerk_sub, org_id=org_id, org_role="org:admin")
    return t_id, u_id, clerk_sub, token


async def _delete_ephemeral_tenant(t_id: uuid.UUID, u_id: uuid.UUID) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute("DELETE FROM public.sheets_sync_queue WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.sheets_drift_logs WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.tenant_spreadsheets WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.drive_files WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.connector_credentials WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.memberships WHERE tenant_id = $1;", t_id)
        await conn.execute(
            "UPDATE public.tenants SET status = 'suspended', is_suspended = true WHERE id = $1;",
            t_id,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_01_idempotent_provisioning_listing_and_rbac(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id, u_id, _, token = await _create_ephemeral_tenant_with_owner()
    try:
        await _connect_google(async_client, token, f"owner.{t_id.hex[:6]}@acme-tech.example")
        headers = {"Authorization": f"Bearer {token}"}

        # 1. First provision creates 1 spreadsheet & 4 active TenantSpreadsheet rows
        p1 = await async_client.post(
            "/api/v1/connectors/sheets/provision",
            headers=headers,
            json={"title": "Ephemeral HR Sheet"},
        )
        assert p1.status_code == 200, p1.text
        d1 = p1.json()
        assert len(d1["spreadsheets"]) == 4
        assert {s["purpose"] for s in d1["spreadsheets"]} == {
            "employee_directory",
            "leave_tracker",
            "attendance",
            "recruitment_pipeline",
        }
        assert all(s["spreadsheet_id"] == d1["spreadsheet_id"] for s in d1["spreadsheets"])

        # 2. Second provision is strictly idempotent (same IDs & registry row UUIDs)
        p2 = await async_client.post(
            "/api/v1/connectors/sheets/provision",
            headers=headers,
            json={"title": "Different Title Ignored"},
        )
        assert p2.status_code == 200, p2.text
        d2 = p2.json()
        assert d2["spreadsheet_id"] == d1["spreadsheet_id"]
        assert {s["id"] for s in d2["spreadsheets"]} == {s["id"] for s in d1["spreadsheets"]}

        # 3. GET /spreadsheets returns active rows
        lst = await async_client.get("/api/v1/connectors/sheets/spreadsheets", headers=headers)
        assert lst.status_code == 200, lst.text
        assert len(lst.json()) == 4

        # 4. RBAC: plain employee denied on provision and list; manager allowed on list, denied on provision
        emp_headers = {"Authorization": f"Bearer {ctx.company_a.employee.token}"}
        mgr_headers = {"Authorization": f"Bearer {ctx.company_a.manager.token}"}

        assert (
            await async_client.post(
                "/api/v1/connectors/sheets/provision", headers=emp_headers, json={}
            )
        ).status_code == 403
        assert (
            await async_client.get("/api/v1/connectors/sheets/spreadsheets", headers=emp_headers)
        ).status_code == 403
        assert (
            await async_client.post(
                "/api/v1/connectors/sheets/provision", headers=mgr_headers, json={}
            )
        ).status_code == 403
        assert (
            await async_client.get("/api/v1/connectors/sheets/spreadsheets", headers=mgr_headers)
        ).status_code == 200
    finally:
        await _delete_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_02_forced_rls_and_app_role_cannot_delete_or_truncate(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id, u_id, clerk_sub, token = await _create_ephemeral_tenant_with_owner()
    try:
        await _connect_google(async_client, token, f"owner.{t_id.hex[:6]}@acme-tech.example")
        prov = await async_client.post(
            "/api/v1/connectors/sheets/provision",
            headers={"Authorization": f"Bearer {token}"},
            json={},
        )
        assert prov.status_code == 200
        sheet_id = prov.json()["spreadsheet_id"]

        # 1. Cross-tenant Forced RLS isolation: Company B cannot read Company's tenant_spreadsheets
        conn_b = await get_contexted_connection(
            ctx.company_b.tenant_id, ctx.company_b.owner.clerk_user_id
        )
        try:
            cross_rows = await conn_b.fetch(
                "SELECT id FROM public.tenant_spreadsheets WHERE spreadsheet_id = $1;",
                sheet_id,
            )
            assert cross_rows == []
        finally:
            await conn_b.close()

        # 2. agentic_hr_app CANNOT DELETE or TRUNCATE public.tenant_spreadsheets
        conn_del = await get_contexted_connection(str(t_id), clerk_sub)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn_del.execute(
                    "DELETE FROM public.tenant_spreadsheets WHERE tenant_id = $1::uuid;",
                    str(t_id),
                )
        finally:
            await conn_del.close()

        conn_trunc = await get_contexted_connection(str(t_id), clerk_sub)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn_trunc.execute("TRUNCATE TABLE public.tenant_spreadsheets;")
        finally:
            await conn_trunc.close()
    finally:
        await _delete_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_03_rest_and_mcp_reject_unprovisioned_unregistered_archived_and_placeholder(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id, u_id, _, token = await _create_ephemeral_tenant_with_owner()
    try:
        await _connect_google(async_client, token, f"owner.{t_id.hex[:6]}@acme-tech.example")
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Unprovisioned tenant -> 409 NO_SPREADSHEET_REGISTERED on sync and reconcile
        sync_unprov = await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={},
        )
        assert sync_unprov.status_code == 409, sync_unprov.text
        assert "NO_SPREADSHEET_REGISTERED" in sync_unprov.text

        rec_unprov = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={},
        )
        assert rec_unprov.status_code == 409, rec_unprov.text
        assert "NO_SPREADSHEET_REGISTERED" in rec_unprov.text

        # 2. Provision -> now register real active ID, then test unregistered/cross-tenant/archived IDs
        prov = await async_client.post(
            "/api/v1/connectors/sheets/provision",
            headers=headers,
            json={},
        )
        assert prov.status_code == 200
        active_id = prov.json()["spreadsheet_id"]

        # Unregistered arbitrary ID -> 400 SPREADSHEET_NOT_REGISTERED
        bad_sync = await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": "arbitrary_caller_id_999"},
        )
        assert bad_sync.status_code == 400, bad_sync.text
        assert "SPREADSHEET_NOT_REGISTERED" in bad_sync.text

        bad_rec = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={"spreadsheet_id": "arbitrary_caller_id_999"},
        )
        assert bad_rec.status_code == 400, bad_rec.text
        assert "SPREADSHEET_NOT_REGISTERED" in bad_rec.text

        # 3. Placeholder queue row & DriveFileRecord CANNOT trick MCP ownership
        placeholder_id = f"placeholder_queue_{uuid.uuid4().hex[:6]}"
        drive_only_id = f"drive_only_{uuid.uuid4().hex[:6]}"
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            session.add(
                SheetsSyncQueue(
                    tenant_id=t_id,
                    spreadsheet_id=placeholder_id,
                    sheet_name="Employees",
                    purpose="employee_directory",
                    row_key=f"employee:{uuid.uuid4()}",
                    entity_type="employee",
                    entity_id=str(uuid.uuid4()),
                    action="create",
                    payload={"name": "Trick"},
                    status="pending",
                )
            )
            session.add(
                DriveFileRecord(
                    tenant_id=t_id,
                    drive_file_id=drive_only_id,
                    name="Not In Registry",
                    mime_type="application/vnd.google-apps.spreadsheet",
                    size_bytes=0,
                )
            )
            await commit_and_reset_tenant(session, t_id, str(u_id))

            assert await verify_tenant_spreadsheet_ownership(session, t_id, active_id) == active_id
            assert await resolve_tenant_default_spreadsheet(session, t_id) == active_id

            for bogus in (placeholder_id, drive_only_id, "unregistered_999"):
                with pytest.raises(MCPPermissionDeniedError):
                    await verify_tenant_spreadsheet_ownership(session, t_id, bogus)

            # Archive the tenant's active registry rows -> both ownership and default resolution deny
            await session.execute(
                update(TenantSpreadsheet)
                .where(TenantSpreadsheet.tenant_id == t_id)
                .values(status="archived")
            )
            await commit_and_reset_tenant(session, t_id, str(u_id))

            with pytest.raises(MCPPermissionDeniedError):
                await verify_tenant_spreadsheet_ownership(session, t_id, active_id)
            with pytest.raises(MCPPermissionDeniedError):
                await resolve_tenant_default_spreadsheet(session, t_id)

        # Archived ID also rejected by REST (409 when tenant has no active spreadsheets)
        arch_sync = await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": active_id},
        )
        assert arch_sync.status_code == 409

        # Cross-tenant MCP check (Company A cannot access ephemeral tenant's ID)
        await _connect_google(async_client, ctx.company_a.owner.token, "owner@acme-tech.example")
        ctx_a = MCPExecutionContext(
            tenant_id=uuid.UUID(ctx.company_a.tenant_id),
            user_id=uuid.UUID(ctx.company_a.owner.user_id),
            role="owner",
        )
        with mcp_execution_context(ctx_a):
            with pytest.raises(MCPPermissionDeniedError):
                await sync_sheets_tool(spreadsheet_id=active_id, rows=[["EMP-1", "X"]])
            with pytest.raises(MCPPermissionDeniedError):
                await read_sheets_range_tool(spreadsheet_id=active_id, range_name="Employees!A1:G5")

        # Verify placeholder never stays in newly queued rows
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            rem = (
                (
                    await session.execute(
                        select(SheetsSyncQueue).where(SheetsSyncQueue.tenant_id == t_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(rem) == 1
    finally:
        await _delete_ephemeral_tenant(t_id, u_id)
