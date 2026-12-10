"""
Paired Regression & Adversarial Tests for Authoritative `pub_employees` Drift Reconcile (P1-10).
Covers:
- Reads authoritative rows from `pub_employees` LEFT JOIN `departments` (zero synthetic profiles)
- Drifted cells logged (`entity_id = employee uuid`) and patched cell-only without touching Col G
- Missing Postgres employee enqueued via `enqueue_sync` (never direct-appended inside reconcile)
- Unknown Sync Key & keyless rows flagged `flagged_for_human_review` and left untouched
- Multi-page pagination (1,050 rows across 2 pages; drift on row 1,020 detected & fixed)
- Read-only credential (`is_read_only=True`) runs detect-only with zero Sheet write calls
- Adding a `users` row never shifts or invents employee IDs
- Urdu names (`زینب علی`) and apostrophes (`O'Brien`) round-trip with zero false drift
- `reconcile_sheets_drift_tool` MCP parity with REST
"""

import logging
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest
from sqlalchemy import select

from app.core.clerk import register_test_signing_key
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_sheets_service, reset_all_fakes
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.mcp import ALL_MCP_TOOLS, MCPExecutionContext, mcp_execution_context
from app.mcp.sheets_mcp import reconcile_sheets_drift_tool
from app.models.department import Department
from app.models.employee import Employee
from app.models.sheets import SheetsDriftLog, SheetsSyncQueue
from app.models.tenant import set_tenant_context
from app.services.sheets_sync_service import SheetsSyncService
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    _public_key,
    create_isolation_token,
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


async def _create_provisioned_tenant(
    async_client: httpx.AsyncClient,
) -> tuple[uuid.UUID, uuid.UUID, str, str, str]:
    t_id = uuid.uuid4()
    u_id = uuid.uuid4()
    org_id = f"org_rec_{t_id.hex[:10]}"
    clerk_sub = f"user_rec_{u_id.hex[:10]}"
    email = f"owner.{t_id.hex[:8]}@acme-tech.example"

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, $2, $3, 'active', false);
            """,
            t_id,
            f"Reconcile Corp {t_id.hex[:6]}",
            org_id,
        )
        await conn.execute(
            """
            INSERT INTO public.users (id, clerk_user_id, email, name)
            VALUES ($1, $2, $3, 'Reconcile Owner');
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
    headers = {"Authorization": f"Bearer {token}"}
    now = datetime.now(UTC)
    conn_resp = await async_client.post(
        "/api/v1/connectors/google/connect",
        headers=headers,
        json={
            "provider": "google",
            "account_email": email,
            "scopes": ["gmail.send", "drive.file", "calendar.events"],
            "access_token": f"ya29.rec_{uuid.uuid4().hex[:8]}",
            "refresh_token": f"ref_rec_{uuid.uuid4().hex[:8]}",
            "token_expiry": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert conn_resp.status_code == 200, conn_resp.text
    cred_id = conn_resp.json()["id"]

    prov_resp = await async_client.post(
        "/api/v1/connectors/sheets/provision",
        headers=headers,
        json={},
    )
    assert prov_resp.status_code == 200, prov_resp.text
    return t_id, u_id, token, cred_id, prov_resp.json()["spreadsheet_id"]


async def _cleanup_tenant(t_id: uuid.UUID, user_ids: list[uuid.UUID]) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute("DELETE FROM public.sheets_sync_queue WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.sheets_drift_logs WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.tenant_spreadsheets WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.employees WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.departments WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.connector_credentials WHERE tenant_id = $1;", t_id)
        await conn.execute("DELETE FROM public.memberships WHERE tenant_id = $1;", t_id)
        await conn.execute(
            "UPDATE public.tenants SET status = 'suspended', is_suspended = true WHERE id = $1;",
            t_id,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_01_reconcile_uses_real_employees_fixes_cells_enqueues_missing_flags_unknown(
    async_client: httpx.AsyncClient,
) -> None:
    t_id, u_id, token, _, sheet_id = await _create_provisioned_tenant(async_client)
    extra_user_id = uuid.uuid4()
    try:
        headers = {"Authorization": f"Bearer {token}"}
        dept_id = uuid.uuid4()
        emp1_id = uuid.uuid4()
        emp2_id = uuid.uuid4()

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            dept = Department(id=dept_id, tenant_id=t_id, name="Engineering", code="ENG")
            emp1 = Employee(
                id=emp1_id,
                tenant_id=t_id,
                employee_code="EMP-R01",
                full_name="زینب علی O'Brien",
                email="zainab.obrien@acme-tech.example",
                department_id=dept_id,
                job_title="Staff Engineer",
                employment_type="full_time",
                join_date=date(2024, 5, 1),
                status="active",
            )
            emp2 = Employee(
                id=emp2_id,
                tenant_id=t_id,
                employee_code="EMP-R02",
                full_name="Missing From Sheet",
                email="missing@acme-tech.example",
                department_id=dept_id,
                job_title="Product Manager",
                employment_type="full_time",
                join_date=date(2024, 6, 1),
                status="on_leave",
            )
            session.add_all([dept, emp1, emp2])
            await session.flush()

            # Sync ONLY emp1 to the Sheet initially (emp2 intentionally missing from Sheet)
            await SheetsSyncService.enqueue_sync(
                session=session,
                tenant_id=t_id,
                entity_type="employee",
                entity_id=str(emp1_id),
                action="create",
                purpose="employee_directory",
                payload={
                    "employee_id": "EMP-R01",
                    "name": "زینب علی O'Brien",
                    "email": "zainab.obrien@acme-tech.example",
                    "department": "Engineering",
                    "role": "Staff Engineer",
                    "status": "active",
                },
            )
            await session.commit()

        await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )

        # Clean reconcile when Sheet matches Postgres (Urdu + apostrophe round-trip -> 0 false drift)
        fake = get_sheets_service(t_id)
        assert isinstance(fake, FakeSheetsService)

        # Inject:
        # - Row 2 (emp1): drift in role (col 4 -> "Intern")
        # - Row 3: unknown Sync Key row
        # - Row 4: keyless non-empty row
        fake.inject_drift(sheet_id, "Employees", row_idx=1, col_idx=4, value="Intern")
        unknown_key = f"employee:{uuid.uuid4()}"
        await fake.append_rows(
            sheet_id,
            "Employees!A:G",
            [
                [
                    "EMP-UNK",
                    "Manual Ghost",
                    "ghost@acme-tech.example",
                    "Ops",
                    "Spy",
                    "Active",
                    unknown_key,
                ],
                [
                    "EMP-KEYLESS",
                    "Keyless Row",
                    "keyless@acme-tech.example",
                    "Ops",
                    "Clerk",
                    "Active",
                ],
            ],
        )

        # Adding a users row must never shift employee IDs or invent synthetic profiles
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                INSERT INTO public.users (id, clerk_user_id, email, name)
                VALUES ($1, $2, $3, 'Non-Employee Portal User');
                """,
                extra_user_id,
                f"user_extra_{extra_user_id.hex[:8]}",
                f"extra.{extra_user_id.hex[:8]}@acme-tech.example",
            )
        finally:
            await conn.close()

        rec_resp = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        assert rec_resp.status_code == 200, rec_resp.text
        rec = rec_resp.json()
        assert rec["reconciled_count"] == 1
        assert rec["enqueued_missing_count"] == 1
        assert rec["flagged_for_review_count"] == 2
        assert rec["drifts_detected"] == 3  # 1 role drift + 1 unknown key + 1 keyless row

        # Verify drifted cell patched without touching Col G; Urdu + apostrophe intact;
        # unknown & keyless rows untouched (never deleted/overwritten)
        rows = await fake.read_range(sheet_id, "Employees!A1:G10")
        assert len(rows) == 4  # header + emp1 + unknown + keyless (emp2 NOT direct-appended!)
        assert rows[1][1] == "زینب علی O'Brien"
        assert rows[1][4] == "Staff Engineer"
        assert rows[1][6] == f"employee:{emp1_id}"
        assert rows[2][0] == "EMP-UNK"
        assert rows[3][0] == "EMP-KEYLESS"

        # Verify missing emp2 was enqueued (and now drains cleanly)
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            pending_emp2 = (
                (
                    await session.execute(
                        select(SheetsSyncQueue).where(
                            SheetsSyncQueue.tenant_id == t_id,
                            SheetsSyncQueue.entity_id == str(emp2_id),
                            SheetsSyncQueue.status == "pending",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(pending_emp2) == 1

            drift_logs = (
                (
                    await session.execute(
                        select(SheetsDriftLog).where(SheetsDriftLog.tenant_id == t_id)
                    )
                )
                .scalars()
                .all()
            )
            assert any(
                d.entity_id == str(emp1_id) and d.resolution == "postgres_overwrote_sheets"
                for d in drift_logs
            )
            assert sum(1 for d in drift_logs if d.resolution == "flagged_for_human_review") == 2
    finally:
        await _cleanup_tenant(t_id, [u_id, extra_user_id])


@pytest.mark.asyncio
async def test_02_reconcile_pagination_over_1000_rows_and_readonly_detect_only_and_mcp_parity(
    async_client: httpx.AsyncClient,
) -> None:
    t_id, u_id, token, cred_id, sheet_id = await _create_provisioned_tenant(async_client)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        fake = get_sheets_service(t_id)
        assert isinstance(fake, FakeSheetsService)

        # Insert 1,050 real employees in Postgres + Sheet so scan spans 2 pages (A2:G1001 & A1002:G2001)
        emp_ids: list[uuid.UUID] = []
        sheet_rows: list[list[str]] = []
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            records = []
            for i in range(1050):
                eid = uuid.uuid4()
                emp_ids.append(eid)
                code = f"EMP-{i:04d}"
                name = f"Paged Worker {i}"
                email = f"paged.{i}@acme-tech.example"
                title = "Engineer"
                records.append(
                    (
                        eid,
                        t_id,
                        code,
                        name,
                        email,
                        title,
                        "full_time",
                        date(2025, 1, 1),
                        "active",
                    )
                )
                sheet_rows.append(
                    [code, name, email, "Unassigned", title, "Active", f"employee:{eid}"]
                )
            await conn.executemany(
                """
                INSERT INTO public.employees (
                    id, tenant_id, employee_code, full_name, email,
                    job_title, employment_type, join_date, status
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9);
                """,
                records,
            )
        finally:
            await conn.close()

        await fake.append_rows(sheet_id, "Employees!A:G", sheet_rows)
        # Inject drift on row index 1020 (page 2, row 700+ well past old 500-row limit)
        target_emp_id = emp_ids[1019]
        fake.inject_drift(sheet_id, "Employees", row_idx=1020, col_idx=4, value="Tampered Role")

        # 1. Read-only mode -> detect-only with ZERO Sheet writes
        await async_client.patch(
            f"/api/v1/connectors/{cred_id}/read-only",
            headers=headers,
            json={"is_read_only": True},
        )
        fake.recorded_requests.clear()
        ro_resp = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        assert ro_resp.status_code == 200, ro_resp.text
        ro_data = ro_resp.json()
        assert ro_data["read_only_detect_only"] is True
        assert ro_data["scanned_rows"] == 1050
        assert ro_data["drifts_detected"] == 1
        assert ro_data["reconciled_count"] == 0
        assert ro_data["flagged_for_review_count"] == 1
        assert ro_data["drifts"][0]["entity_id"] == str(target_emp_id)
        assert ro_data["drifts"][0]["resolution"] == "flagged_for_human_review"
        assert not any(
            r["action"] in ("append_rows", "update_rows", "batch_update_values")
            for r in fake.recorded_requests
        )

        # 2. Disable read-only -> MCP reconcile_sheets_drift_tool matches REST & repairs page-2 drift
        await async_client.patch(
            f"/api/v1/connectors/{cred_id}/read-only",
            headers=headers,
            json={"is_read_only": False},
        )
        assert len(ALL_MCP_TOOLS) == 13
        mcp_ctx = MCPExecutionContext(tenant_id=t_id, user_id=u_id, role="owner")
        with mcp_execution_context(mcp_ctx):
            mcp_res = await reconcile_sheets_drift_tool(
                spreadsheet_id=sheet_id, sheet_name="Employees"
            )
        assert mcp_res["status"] == "completed"
        assert mcp_res["scanned_rows"] == 1050
        assert mcp_res["reconciled_count"] == 1
        assert mcp_res["drifts"][0]["entity_id"] == str(target_emp_id)
        assert mcp_res["drifts"][0]["resolution"] == "postgres_overwrote_sheets"

        page2_check = await fake.read_range(sheet_id, "Employees!A1021:G1021")
        assert page2_check[0][4] == "Engineer"
    finally:
        await _cleanup_tenant(t_id, [u_id])
