"""
Comprehensive Test Suite for Google Sheets Registry, One-Way Sync & Drift Reconciliation Engine.
Complies with ADR 002 (Multi-Tenancy), ADR 005 (Postgres is Truth, Sheets is Synced View),
ADR 006 (drive.file scope least privilege), and ADR 012 (Tenant Spreadsheet Registry).
"""

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.clerk import register_test_signing_key
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_sheets_service, reset_all_fakes
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.integrations.google.sheets_client import GoogleSheetsService
from app.models.audit_log import AuditLog
from app.models.connector import ConnectorCredential
from app.models.employee import Employee
from app.models.sheets import SheetsDriftLog, SheetsSyncQueue
from app.models.tenant import set_tenant_context
from app.services.sheets_sync_service import SheetsSyncService
from tests.isolation_harness import (
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
)


@pytest.fixture(autouse=True)
def setup_test_auth_keys() -> None:
    """Registers synthetic Clerk signing keys for offline JWT validation."""
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


@pytest.fixture(autouse=True)
def reset_fake_sheets() -> None:
    """Resets the fake sheets in-memory storage before each test."""
    reset_all_fakes()


@pytest.fixture(autouse=True)
async def cleanup_redis_rate_limits():
    """Flushes Redis rate limit keys before and after each test."""
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Pre-test Redis cleanup skipped: %s", exc)
    yield
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Post-test Redis cleanup skipped: %s", exc)


async def _connect_and_provision(
    async_client: httpx.AsyncClient,
    headers: dict[str, str],
    token_suffix: str,
) -> tuple[str, str]:
    now = datetime.now(UTC)
    conn_resp = await async_client.post(
        "/api/v1/connectors/google/connect",
        headers=headers,
        json={
            "provider": "google",
            "account_email": "owner@acme-tech.example",
            "scopes": ["gmail.send", "drive.file", "calendar.events"],
            "access_token": f"ya29.{token_suffix}",
            "refresh_token": f"ref_{token_suffix}",
            "token_expiry": (now + timedelta(hours=2)).isoformat(),
        },
    )
    assert conn_resp.status_code == 200, conn_resp.text
    cred_id = conn_resp.json()["id"]

    await async_client.patch(
        f"/api/v1/connectors/{cred_id}/read-only",
        headers=headers,
        json={"is_read_only": False},
    )

    prov_resp = await async_client.post(
        "/api/v1/connectors/sheets/provision",
        headers=headers,
        json={},
    )
    assert prov_resp.status_code == 200, prov_resp.text
    return cred_id, prov_resp.json()["spreadsheet_id"]


@pytest.mark.asyncio
async def test_01_sheets_sync_queue_batch_processing(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that enqueued sync items are batched and synced to Google Sheets via SKIP LOCKED."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    # 1. Connect active Google credential & provision tenant spreadsheet
    _, sheet_id = await _connect_and_provision(async_client, headers, "valid_sheets_token")

    # 2. Enqueue 3 sync tasks into sheets_sync_queue
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        await session.execute(
            delete(SheetsSyncQueue).where(
                SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
                SheetsSyncQueue.status == "pending",
            )
        )
        await session.execute(
            delete(SheetsSyncQueue).where(
                SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
                SheetsSyncQueue.entity_id.in_(["EMP-SYNC-001", "EMP-SYNC-002", "EMP-SYNC-003"]),
            )
        )

        for i in range(1, 4):
            await SheetsSyncService.enqueue_sync(
                session=session,
                tenant_id=ctx.company_a.tenant_id,
                entity_type="employee",
                entity_id=f"EMP-SYNC-00{i}",
                action="upsert",
                purpose="employee_directory",
                payload={
                    "employee_id": f"EMP-SYNC-00{i}",
                    "name": f"Sync Candidate {i}",
                    "email": f"sync.candidate{i}@acmetech.internal",
                    "department": "Engineering",
                    "role": "Software Engineer",
                    "status": "Active",
                },
            )
        await session.commit()

    # 3. Call POST /api/v1/connectors/sheets/sync
    sync_resp = await async_client.post(
        "/api/v1/connectors/sheets/sync",
        headers=headers,
        json={"spreadsheet_id": sheet_id, "batch_size": 10},
    )
    assert sync_resp.status_code == 200, sync_resp.text
    sync_data = sync_resp.json()
    assert sync_data["status"] == "completed"
    assert sync_data["completed_count"] >= 3

    # 4. Verify queue rows in PostgreSQL transitioned to 'completed'
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        stmt = select(SheetsSyncQueue).where(
            SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
            SheetsSyncQueue.entity_id.in_(["EMP-SYNC-001", "EMP-SYNC-002", "EMP-SYNC-003"]),
        )
        items = (await session.execute(stmt)).scalars().all()
        assert len(items) == 3
        assert all(it.status == "completed" for it in items)

    # 5. Verify rows were appended into FakeSheetsService
    sheets_service = get_sheets_service(ctx.company_a.tenant_id)
    if isinstance(sheets_service, FakeSheetsService):
        rows = await sheets_service.read_range(sheet_id, "Employees!A1:G50")
        assert any("EMP-SYNC-001" in str(r) for r in rows)


@pytest.mark.asyncio
async def test_02_sheets_drift_detection_and_postgres_authority(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies ADR 005: Postgres is source of truth.
    When a human modifies Google Sheets, reconcile_drift() logs drift in sheets_drift_logs
    against authoritative `pub_employees` and overwrites the drifted cell with Postgres data.
    """
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    _, sheet_id = await _connect_and_provision(async_client, headers, "valid_drift_token")

    emp_id = uuid.uuid4()
    emp_code = f"EMP-DRF-{emp_id.hex[:4].upper()}"
    emp_email = f"drift.{emp_id.hex[:6]}@acme-tech.example"

    try:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            await session.execute(
                delete(SheetsDriftLog).where(
                    SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            await session.execute(
                delete(SheetsSyncQueue).where(
                    SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            emp = Employee(
                id=emp_id,
                tenant_id=uuid.UUID(ctx.company_a.tenant_id),
                employee_code=emp_code,
                full_name="Zainab Ali",
                email=emp_email,
                job_title="Senior Full-Stack Engineer",
                employment_type="full_time",
                join_date=date(2025, 1, 15),
                status="active",
            )
            session.add(emp)
            await session.flush()
            await SheetsSyncService.enqueue_sync(
                session=session,
                tenant_id=ctx.company_a.tenant_id,
                entity_type="employee",
                entity_id=str(emp_id),
                action="create",
                purpose="employee_directory",
                payload={
                    "employee_id": emp_code,
                    "name": "Zainab Ali",
                    "email": emp_email,
                    "department": "Unassigned",
                    "role": "Senior Full-Stack Engineer",
                    "status": "active",
                },
            )
            await session.commit()

        # Sync authoritative employee row to Sheet
        sync_resp = await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        assert sync_resp.status_code == 200, sync_resp.text

        # Inject drift into Google Sheet: change Role (col 4) in row index 1 to "Intern"
        sheets_service = get_sheets_service(ctx.company_a.tenant_id)
        assert isinstance(sheets_service, FakeSheetsService)
        before_rows = await sheets_service.read_range(sheet_id, "Employees!A1:G20")
        target_idx = next(i for i, r in enumerate(before_rows) if r and r[0] == emp_code)
        sheets_service.inject_drift(
            sheet_id, "Employees", row_idx=target_idx, col_idx=4, value="Intern"
        )

        # Reconcile drift
        rec_resp = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        assert rec_resp.status_code == 200, rec_resp.text
        rec_data = rec_resp.json()
        assert rec_data["status"] == "completed"
        assert rec_data["drifts_detected"] >= 1
        assert rec_data["reconciled_count"] >= 1

        # Verify sheets_drift_logs record was written with entity_id == str(emp_id)
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            stmt = select(SheetsDriftLog).where(
                SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
                SheetsDriftLog.entity_id == str(emp_id),
                SheetsDriftLog.field_name == "role",
            )
            drift_entry = (await session.execute(stmt)).scalars().first()
            assert drift_entry is not None
            assert drift_entry.sheets_value == "Intern"
            assert drift_entry.postgres_value == "Senior Full-Stack Engineer"
            assert drift_entry.resolution == "postgres_overwrote_sheets"

        # Verify Google Sheet cell was restored with Postgres truth
        after_rows = await sheets_service.read_range(sheet_id, "Employees!A1:G20")
        emp_after = next(r for r in after_rows if r and r[0] == emp_code)
        assert emp_after[4] == "Senior Full-Stack Engineer"
    finally:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            await session.execute(
                delete(SheetsSyncQueue).where(
                    SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            await session.execute(
                delete(SheetsDriftLog).where(
                    SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            await session.execute(delete(Employee).where(Employee.id == emp_id))
            await session.commit()


@pytest.mark.asyncio
async def test_03_read_only_switch_blocks_sheets_writes(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies that is_read_only=True blocks POST /sheets/sync with HTTP 403,
    runs POST /sheets/reconcile in detect-only mode (200 OK, zero writes), and allows GET /drift.
    """
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    cred_id, sheet_id = await _connect_and_provision(
        async_client, headers, "read_only_sheets_token"
    )

    # Toggle Read-Only to True
    ro_resp = await async_client.patch(
        f"/api/v1/connectors/{cred_id}/read-only",
        headers=headers,
        json={"is_read_only": True},
    )
    assert ro_resp.status_code == 200
    assert ro_resp.json()["is_read_only"] is True

    # 1. Sync must return HTTP 403 Forbidden
    sync_resp = await async_client.post(
        "/api/v1/connectors/sheets/sync",
        headers=headers,
        json={"spreadsheet_id": sheet_id},
    )
    assert sync_resp.status_code == 403
    assert "CONNECTOR_READ_ONLY" in sync_resp.json()["error"]["message"]

    # 2. Reconcile runs in detect-only mode (200 OK, zero Sheet write calls)
    sheets_service = get_sheets_service(ctx.company_a.tenant_id)
    assert isinstance(sheets_service, FakeSheetsService)
    before_writes = [
        r
        for r in sheets_service.recorded_requests
        if r["action"] in ("append_rows", "update_rows", "batch_update_values")
    ]
    rec_resp = await async_client.post(
        "/api/v1/connectors/sheets/reconcile",
        headers=headers,
        json={"spreadsheet_id": sheet_id},
    )
    assert rec_resp.status_code == 200, rec_resp.text
    assert rec_resp.json()["read_only_detect_only"] is True
    assert rec_resp.json()["reconciled_count"] == 0
    after_writes = [
        r
        for r in sheets_service.recorded_requests
        if r["action"] in ("append_rows", "update_rows", "batch_update_values")
    ]
    assert len(after_writes) == len(before_writes)

    # 3. GET /drift (read-only query) must succeed
    drift_resp = await async_client.get("/api/v1/connectors/sheets/drift", headers=headers)
    assert drift_resp.status_code == 200

    # 4. Toggle Read-Only back to False -> Sync succeeds
    ro_off_resp = await async_client.patch(
        f"/api/v1/connectors/{cred_id}/read-only",
        headers=headers,
        json={"is_read_only": False},
    )
    assert ro_off_resp.status_code == 200
    assert ro_off_resp.json()["is_read_only"] is False

    sync_ok_resp = await async_client.post(
        "/api/v1/connectors/sheets/sync",
        headers=headers,
        json={"spreadsheet_id": sheet_id},
    )
    assert sync_ok_resp.status_code == 200


@pytest.mark.asyncio
async def test_04_sheets_401_triggers_needs_reconnect_and_job_pause(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that encountering 401 on Sheets automatically pauses jobs and sets status to needs_reconnect."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    cred_id, sheet_id = await _connect_and_provision(
        async_client, headers, "auth_expired_sheets_token"
    )

    # Enqueue a sync row so sync attempts execution
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        await SheetsSyncService.enqueue_sync(
            session=session,
            tenant_id=ctx.company_a.tenant_id,
            entity_type="employee",
            entity_id="EMP-401-TEST",
            action="upsert",
            purpose="employee_directory",
            payload={"name": "Test 401"},
        )
        await session.commit()

    # Trigger 401 simulation
    sheets_service = get_sheets_service(ctx.company_a.tenant_id)
    assert isinstance(sheets_service, FakeSheetsService)
    sheets_service.simulate_401_on_next_call = True

    # Call sync endpoint -> must fail with 401
    sync_resp = await async_client.post(
        "/api/v1/connectors/sheets/sync",
        headers=headers,
        json={"spreadsheet_id": sheet_id},
    )
    assert sync_resp.status_code == 401
    assert "CONNECTOR_AUTH_EXPIRED" in sync_resp.json()["error"]["message"]

    # Verify credential row in PostgreSQL
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        stmt = select(ConnectorCredential).where(ConnectorCredential.id == uuid.UUID(cred_id))
        cred = (await session.execute(stmt)).scalar_one()
        assert cred.status == "needs_reconnect"
        assert cred.jobs_paused is True
        assert "Simulated Google Sheets 401" in (cred.error_message or "")


@pytest.mark.asyncio
async def test_05_sheets_rate_limiting(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that exceeding the per-tenant rate limit returns HTTP 429 Too Many Requests."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    _, sheet_id = await _connect_and_provision(async_client, headers, "rate_limit_sheets_token")

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        await session.execute(
            delete(SheetsSyncQueue).where(
                SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
                SheetsSyncQueue.status == "pending",
            )
        )
        await session.commit()

    rate_limited = False
    for _ in range(35):
        resp = await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        if resp.status_code == 429:
            rate_limited = True
            assert "Retry-After" in resp.headers
            break

    assert rate_limited, "Rate limiting was not triggered after 35 rapid Sheets requests!"


@pytest.mark.asyncio
async def test_06_sheets_audit_logging(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that sheets.sync_executed emits immutable audit logs."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    _, sheet_id = await _connect_and_provision(async_client, headers, "audit_sheets_token")

    # 1. Enqueue item & sync
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        await SheetsSyncService.enqueue_sync(
            session=session,
            tenant_id=ctx.company_a.tenant_id,
            entity_type="employee",
            entity_id="EMP-AUDIT-001",
            action="upsert",
            purpose="employee_directory",
            payload={"name": "Audit Employee"},
        )
        await session.commit()

    sync_resp = await async_client.post(
        "/api/v1/connectors/sheets/sync",
        headers=headers,
        json={"spreadsheet_id": sheet_id},
    )
    assert sync_resp.status_code == 200

    # 2. Check audit log for sheets.sync_executed
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        stmt_audit = select(AuditLog).where(
            AuditLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
            AuditLog.action == "sheets.sync_executed",
        )
        audit_entry = (await session.execute(stmt_audit)).scalars().first()
        assert audit_entry is not None
        assert audit_entry.details.get("completed_count") >= 1


@pytest.mark.asyncio
async def test_07_one_way_sync_preserves_postgres(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Proves that external modifications in Google Sheets never mutate PostgreSQL rows.
    Sync is strictly one-way (Postgres -> Sheets).
    """
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    _, sheet_id = await _connect_and_provision(async_client, headers, "one_way_token")

    emp_id = uuid.uuid4()
    emp_code = f"EMP-OW-{emp_id.hex[:4].upper()}"
    emp_email = f"oneway.{emp_id.hex[:6]}@acme-tech.example"

    try:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            await session.execute(
                delete(SheetsSyncQueue).where(
                    SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            emp = Employee(
                id=emp_id,
                tenant_id=uuid.UUID(ctx.company_a.tenant_id),
                employee_code=emp_code,
                full_name="Postgres Truth Name",
                email=emp_email,
                job_title="Lead Engineer",
                employment_type="full_time",
                join_date=date(2025, 2, 1),
                status="active",
            )
            session.add(emp)
            await session.flush()
            await SheetsSyncService.enqueue_sync(
                session=session,
                tenant_id=ctx.company_a.tenant_id,
                entity_type="employee",
                entity_id=str(emp_id),
                action="create",
                purpose="employee_directory",
                payload={
                    "employee_id": emp_code,
                    "name": "Postgres Truth Name",
                    "email": emp_email,
                    "department": "Unassigned",
                    "role": "Lead Engineer",
                    "status": "active",
                },
            )
            await session.commit()

        await async_client.post(
            "/api/v1/connectors/sheets/sync",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )

        # Mutate fake sheet Name cell
        sheets_service = get_sheets_service(ctx.company_a.tenant_id)
        assert isinstance(sheets_service, FakeSheetsService)
        before_rows = await sheets_service.read_range(sheet_id, "Employees!A1:G20")
        target_idx = next(i for i, r in enumerate(before_rows) if r and r[0] == emp_code)
        sheets_service.inject_drift(
            sheet_id, "Employees", row_idx=target_idx, col_idx=1, value="Hacked Name"
        )

        # Reconcile drift
        rec_resp = await async_client.post(
            "/api/v1/connectors/sheets/reconcile",
            headers=headers,
            json={"spreadsheet_id": sheet_id},
        )
        assert rec_resp.status_code == 200, rec_resp.text

        # Verify Postgres employee name was NEVER mutated to "Hacked Name"
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            pg_emp = (
                await session.execute(select(Employee).where(Employee.id == emp_id))
            ).scalar_one()
            assert pg_emp.full_name == "Postgres Truth Name"
    finally:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
            await session.execute(
                delete(SheetsSyncQueue).where(
                    SheetsSyncQueue.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            await session.execute(
                delete(SheetsDriftLog).where(
                    SheetsDriftLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id)
                )
            )
            await session.execute(delete(Employee).where(Employee.id == emp_id))
            await session.commit()


@pytest.mark.asyncio
async def test_08_create_or_find_spreadsheet(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies that SheetsSyncService.get_or_create_spreadsheet provisions and registers a spreadsheet."""
    ctx = isolation_context
    headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    # 1. Connect credential
    await _connect_and_provision(async_client, headers, "valid_create_find_token")

    # 2. Call get_or_create_spreadsheet (idempotent against existing provisioned registry)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        sheet_id = await SheetsSyncService.get_or_create_spreadsheet(
            session=session,
            tenant_id=ctx.company_a.tenant_id,
            title="Acme Employee Directory",
            actor_id=ctx.company_a.owner.user_id,
        )
        assert sheet_id is not None
        assert len(sheet_id) > 0
        await session.commit()

    # 3. Verify audit log was emitted for provisioning / creation
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, ctx.company_a.tenant_id, ctx.company_a.owner.user_id)
        stmt_audit = select(AuditLog).where(
            AuditLog.tenant_id == uuid.UUID(ctx.company_a.tenant_id),
            AuditLog.action.in_(
                [
                    "connector.sheets.create_or_find_spreadsheet",
                    "sheets.spreadsheets_provisioned",
                ]
            ),
        )
        audit_entry = (await session.execute(stmt_audit)).scalars().first()
        assert audit_entry is not None


@pytest.mark.asyncio
async def test_09_google_sheets_client_httpx_unit() -> None:
    """Unit test for GoogleSheetsService verifying request building, headers, and parsing."""
    svc = GoogleSheetsService()

    def custom_transport(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        assert "Bearer test_access_token" in request.headers["Authorization"]

        if "values/Employees!A2:F:append" in url_str:
            return httpx.Response(200, json={"updates": {"updatedRows": 1}})
        elif "values/Employees!A2:F" in url_str:
            return httpx.Response(
                200,
                json={
                    "values": [["EMP-001", "Alice", "alice@example.com", "Eng", "Dev", "Active"]]
                },
            )
        elif "drive/v3/files" in url_str:
            return httpx.Response(200, json={"files": [{"id": "sheet_12345", "name": "Directory"}]})
        return httpx.Response(404, json={"error": "Not Found"})

    real_async_client = httpx.AsyncClient

    with patch(
        "httpx.AsyncClient",
        side_effect=lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(custom_transport)
        ),
    ):
        # 1. Test create_or_find_spreadsheet finding existing
        found_id = await svc.create_or_find_spreadsheet(
            "Directory", access_token="test_access_token"
        )
        assert found_id == "sheet_12345"

        # 2. Test read_range
        rows = await svc.read_range(
            "sheet_12345", "Employees!A2:F", access_token="test_access_token"
        )
        assert len(rows) == 1
        assert rows[0][0] == "EMP-001"

        # 3. Test append_rows
        append_res = await svc.append_rows(
            "sheet_12345", "Employees!A2:F", [["EMP-002", "Bob"]], access_token="test_access_token"
        )
        assert append_res["updates"]["updatedRows"] == 1
