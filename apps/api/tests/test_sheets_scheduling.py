"""
Paired Regression & Adversarial Tests for Temporal Sheets Fan-Out, Discovery & Alerts (P2-27).
Covers:
- 1,200-tenant keyset pagination on `sheets_sync_due_tenant_ids` and `sheets_reconcile_due_tenant_ids`
  (zero 500-cap, skips suspended/paused/unprovisioned, skips read-only for sync, keeps read-only for reconcile)
- Temporal Schedule definitions (`sheets-sync-fanout` every 2 min, `sheets-reconcile-nightly` 02:00 PKT)
- Workflow sandboxing & `continue_as_new` / bounded concurrency logic
- Activity error mapping (`ConnectorRateLimitError` retry delay, `ConnectorAuthExpiredError` non-retryable)
- Reconcile alerting (`sheets.reconcile_alert` audit row + Owner & HR Head `NotificationService` alerts)
"""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from sqlalchemy import select
from temporalio.client import ScheduleAlreadyRunningError, ScheduleOverlapPolicy
from temporalio.exceptions import ApplicationError

from app.core.encryption import EncryptionContext, encrypt_field
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_sheets_service, reset_all_fakes
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.tenant import set_tenant_context
from app.services.connector_service import ConnectorRateLimitError
from app.worker import (
    SHEETS_RECONCILE_CRON,
    SHEETS_RECONCILE_NIGHTLY_SCHEDULE_ID,
    SHEETS_SCHEDULE_TZ,
    SHEETS_SYNC_FANOUT_SCHEDULE_ID,
    build_sheets_reconcile_schedule,
    build_sheets_sync_schedule,
    ensure_sheets_schedules,
)
from app.workflows.activities import (
    SheetsTenantPageRequest,
    TenantSheetsReconcileRequest,
    TenantSheetsSyncRequest,
    discover_sheets_reconcile_due_tenants_activity,
    discover_sheets_sync_due_tenants_activity,
    process_tenant_sheets_queue_activity,
    reconcile_tenant_sheets_activity,
)
from app.workflows.sheets_sync_workflow import (
    SheetsReconcileFanoutInput,
    SheetsReconcileFanoutWorkflow,
    SheetsSyncFanoutInput,
    SheetsSyncFanoutWorkflow,
)
from tests.isolation_harness import MIGRATION_DB_URL


@pytest.fixture(autouse=True)
def _reset_fakes() -> None:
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


@pytest.mark.asyncio
async def test_01_1200_tenant_keyset_discovery_no_500_cap_and_filters() -> None:
    """
    Creates 1,200 eligible tenants + 4 control tenants (suspended, paused, unprovisioned,
    and read-only) and proves keyset pagination returns all 1,200 eligible tenants across pages
    with zero 500-tenant cap while enforcing credential, suspension, and registry filters.
    """
    eligible_ids: list[uuid.UUID] = [uuid.uuid4() for _ in range(1200)]
    suspended_id = uuid.uuid4()
    paused_id = uuid.uuid4()
    unprovisioned_id = uuid.uuid4()
    readonly_id = uuid.uuid4()
    all_ephemeral_ids = eligible_ids + [suspended_id, paused_id, unprovisioned_id, readonly_id]

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        enc_tok = "dummy_encrypted_token_for_discovery_only"
        scopes_json = json.dumps(["gmail.send", "drive.file", "calendar.events"])
        payload_json = json.dumps({"employee_id": "EMP-KS", "name": "Keyset"})
        now = datetime.now(UTC)

        tenant_rows = [
            (tid, f"Keyset Corp {idx}", f"org_ks_{tid.hex[:12]}", "active", False)
            for idx, tid in enumerate(eligible_ids)
        ] + [
            (suspended_id, "Suspended KS", f"org_ks_{suspended_id.hex[:12]}", "suspended", True),
            (paused_id, "Paused KS", f"org_ks_{paused_id.hex[:12]}", "active", False),
            (unprovisioned_id, "Unprov KS", f"org_ks_{unprovisioned_id.hex[:12]}", "active", False),
            (readonly_id, "ReadOnly KS", f"org_ks_{readonly_id.hex[:12]}", "active", False),
        ]
        await conn.executemany(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, $2, $3, $4, $5);
            """,
            tenant_rows,
        )

        cred_rows = []
        for tid in eligible_ids + [suspended_id, unprovisioned_id]:
            cred_rows.append(
                (
                    uuid.uuid4(),
                    tid,
                    "google",
                    f"owner.{tid.hex[:8]}@acme-tech.example",
                    scopes_json,
                    enc_tok,
                    "connected",
                    False,
                    False,
                    now + timedelta(hours=2),
                )
            )
        cred_rows.append(
            (
                uuid.uuid4(),
                paused_id,
                "google",
                f"owner.{paused_id.hex[:8]}@acme-tech.example",
                scopes_json,
                enc_tok,
                "needs_reconnect",
                False,
                True,
                now + timedelta(hours=2),
            )
        )
        cred_rows.append(
            (
                uuid.uuid4(),
                readonly_id,
                "google",
                f"owner.{readonly_id.hex[:8]}@acme-tech.example",
                scopes_json,
                enc_tok,
                "connected",
                True,
                False,
                now + timedelta(hours=2),
            )
        )
        await conn.executemany(
            """
            INSERT INTO public.connector_credentials (
                id, tenant_id, provider, account_email, scopes,
                encrypted_access_token, status, is_read_only, jobs_paused, token_expiry
            ) VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, $10);
            """,
            cred_rows,
        )

        sheet_rows = [
            (
                uuid.uuid4(),
                tid,
                "employee_directory",
                f"1Sheet_ks_{tid.hex[:12]}",
                "Employees",
                "Keyset Directory",
                "active",
            )
            for tid in eligible_ids + [suspended_id, paused_id, readonly_id]
        ]
        await conn.executemany(
            """
            INSERT INTO public.tenant_spreadsheets (
                id, tenant_id, purpose, spreadsheet_id, sheet_name, title, status
            ) VALUES ($1, $2, $3, $4, $5, $6, $7);
            """,
            sheet_rows,
        )

        queue_rows = [
            (
                uuid.uuid4(),
                tid,
                f"1Sheet_ks_{tid.hex[:12]}" if tid != unprovisioned_id else None,
                "Employees",
                "employee_directory",
                f"employee:{tid}",
                "postgres_to_sheets",
                "employee",
                str(tid),
                "create",
                payload_json,
                "pending",
                now - timedelta(seconds=5),
            )
            for tid in all_ephemeral_ids
        ]
        await conn.executemany(
            """
            INSERT INTO public.sheets_sync_queue (
                id, tenant_id, spreadsheet_id, sheet_name, purpose, row_key,
                direction, entity_type, entity_id, action, payload, status, scheduled_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12, $13);
            """,
            queue_rows,
        )
    finally:
        await conn.close()

    try:
        # Page sync discovery (limit=100) until empty
        sync_discovered: list[str] = []
        cursor: str | None = None
        while True:
            page = await discover_sheets_sync_due_tenants_activity(
                SheetsTenantPageRequest(limit=100, after_tenant_id=cursor)
            )
            if not page:
                break
            sync_discovered.extend(page)
            cursor = page[-1]
            if len(page) < 100:
                break

        sync_set = set(sync_discovered)
        eligible_str_set = {str(t) for t in eligible_ids}
        assert eligible_str_set.issubset(sync_set), (
            f"Missing eligible sync tenants: {len(eligible_str_set - sync_set)}"
        )
        assert str(suspended_id) not in sync_set
        assert str(paused_id) not in sync_set
        assert str(unprovisioned_id) not in sync_set
        assert str(readonly_id) not in sync_set  # read-only skipped for sync

        # Page reconcile discovery (limit=100) until empty
        rec_discovered: list[str] = []
        cursor = None
        while True:
            page = await discover_sheets_reconcile_due_tenants_activity(
                SheetsTenantPageRequest(limit=100, after_tenant_id=cursor)
            )
            if not page:
                break
            rec_discovered.extend(page)
            cursor = page[-1]
            if len(page) < 100:
                break

        rec_set = set(rec_discovered)
        assert eligible_str_set.issubset(rec_set), (
            f"Missing eligible reconcile tenants: {len(eligible_str_set - rec_set)}"
        )
        assert str(suspended_id) not in rec_set
        assert str(paused_id) not in rec_set
        assert str(unprovisioned_id) not in rec_set
        assert str(readonly_id) in rec_set  # read-only INCLUDED for detect-only reconcile!
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "DELETE FROM public.tenants WHERE id = ANY($1::uuid[]);",
                all_ephemeral_ids,
            )
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_02_schedule_definitions_ensure_and_workflow_continue_as_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_sched = build_sheets_sync_schedule()
    assert sync_sched.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert sync_sched.spec.intervals[0].every == timedelta(minutes=2)

    rec_sched = build_sheets_reconcile_schedule()
    assert rec_sched.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert rec_sched.spec.cron_expressions == [SHEETS_RECONCILE_CRON]
    assert rec_sched.spec.time_zone_name == SHEETS_SCHEDULE_TZ

    # Verify idempotent create + update on ScheduleAlreadyRunningError
    mock_client = MagicMock()
    mock_client.create_schedule = AsyncMock(side_effect=[None, ScheduleAlreadyRunningError()])
    mock_handle = MagicMock()
    mock_handle.update = AsyncMock()
    mock_client.get_schedule_handle = MagicMock(return_value=mock_handle)

    outcomes = await ensure_sheets_schedules(mock_client)
    assert outcomes[SHEETS_SYNC_FANOUT_SCHEDULE_ID] == "created"
    assert outcomes[SHEETS_RECONCILE_NIGHTLY_SCHEDULE_ID] == "updated"
    mock_handle.update.assert_awaited_once()

    # Verify workflow keyset + continue_as_new trigger after max_pages_before_continue
    import app.workflows.sheets_sync_workflow as wf_mod

    continued_inputs: list[object] = []

    async def _fake_exec_activity(fn, arg, **_kwargs):
        if fn is discover_sheets_sync_due_tenants_activity:
            return ["t-1", "t-2"]
        if fn is discover_sheets_reconcile_due_tenants_activity:
            return ["t-10", "t-11"]
        return {"completed_count": 3, "drifts_detected": 1}

    class _SentinelContinueAsNew(BaseException):
        pass

    def _raise_continue(inp):
        continued_inputs.append(inp)
        raise _SentinelContinueAsNew()

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", _fake_exec_activity)
    monkeypatch.setattr(wf_mod.workflow, "continue_as_new", _raise_continue)
    monkeypatch.setattr(wf_mod.workflow, "logger", SimpleNamespace(error=lambda *_a: None))

    with pytest.raises(_SentinelContinueAsNew):
        await SheetsSyncFanoutWorkflow().run(
            SheetsSyncFanoutInput(page_size=2, max_pages_before_continue=1)
        )
    assert len(continued_inputs) == 1
    assert isinstance(continued_inputs[0], SheetsSyncFanoutInput)
    assert continued_inputs[0].after_tenant_id == "t-2"
    assert continued_inputs[0].tenants_processed_so_far == 2
    assert continued_inputs[0].rows_completed_so_far == 6

    continued_inputs.clear()
    with pytest.raises(_SentinelContinueAsNew):
        await SheetsReconcileFanoutWorkflow().run(
            SheetsReconcileFanoutInput(page_size=2, max_pages_before_continue=1)
        )
    assert len(continued_inputs) == 1
    assert isinstance(continued_inputs[0], SheetsReconcileFanoutInput)
    assert continued_inputs[0].after_tenant_id == "t-11"


@pytest.mark.asyncio
async def test_03_activity_error_mapping_and_reconcile_alerting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    hr_head_id = uuid.uuid4()
    org_id = f"org_al_{t_id.hex[:10]}"
    now = datetime.now(UTC)

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        cred_id = uuid.uuid4()
        enc_tok = encrypt_field(
            "ya29.alert_tok",
            EncryptionContext(
                tenant_id=str(t_id),
                entity_type="connector_credential",
                record_id=str(cred_id),
                field_name="access_token",
            ),
        )
        scopes_json = json.dumps(["gmail.send", "drive.file", "calendar.events"])
        await conn.execute(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, 'Alert Corp', $2, 'active', false);
            """,
            t_id,
            org_id,
        )
        await conn.execute(
            """
            INSERT INTO public.users (id, clerk_user_id, email, name) VALUES
            ($1, $2, $3, 'Alert Owner'),
            ($4, $5, $6, 'Alert HR Head');
            """,
            owner_id,
            f"user_own_{owner_id.hex[:8]}",
            f"owner.{t_id.hex[:6]}@acme-tech.example",
            hr_head_id,
            f"user_hr_{hr_head_id.hex[:8]}",
            f"hrhead.{t_id.hex[:6]}@acme-tech.example",
        )
        owner_role_id = await conn.fetchval(
            "SELECT id FROM public.roles WHERE role_key = 'owner' LIMIT 1;"
        )
        emp_role_id = await conn.fetchval(
            "SELECT id FROM public.roles WHERE role_key = 'employee' LIMIT 1;"
        )
        await conn.execute(
            """
            INSERT INTO public.memberships (id, tenant_id, user_id, role_id, is_hr_head, status) VALUES
            ($1, $2, $3, $4, false, 'active'),
            ($5, $2, $6, $7, true, 'active');
            """,
            uuid.uuid4(),
            t_id,
            owner_id,
            owner_role_id,
            uuid.uuid4(),
            hr_head_id,
            emp_role_id,
        )
        await conn.execute(
            """
            INSERT INTO public.connector_credentials (
                id, tenant_id, provider, account_email, scopes,
                encrypted_access_token, status, is_read_only, jobs_paused, token_expiry
            ) VALUES ($1, $2, 'google', $3, $4::jsonb, $5, 'connected', false, false, $6);
            """,
            cred_id,
            t_id,
            f"owner.{t_id.hex[:6]}@acme-tech.example",
            scopes_json,
            enc_tok,
            now + timedelta(hours=2),
        )
        sheet_id = f"1Sheet_al_{t_id.hex[:10]}"
        reg_id = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO public.tenant_spreadsheets (
                id, tenant_id, purpose, spreadsheet_id, sheet_name, title, status
            ) VALUES ($1, $2, 'employee_directory', $3, 'Employees', 'Alert Directory', 'active');
            """,
            reg_id,
            t_id,
            sheet_id,
        )
    finally:
        await conn.close()

    try:
        # 1. Rate-limit error mapping in process_tenant_sheets_queue_activity
        import app.workflows.activities as act_mod

        async def _raise_429(*_a, **_kw):
            raise ConnectorRateLimitError("Quota hit", retry_after=45)

        monkeypatch.setattr(act_mod.SheetsSyncService, "process_sync_queue", _raise_429)
        with pytest.raises(ApplicationError) as rl_exc:
            await process_tenant_sheets_queue_activity(
                TenantSheetsSyncRequest(tenant_id=str(t_id), batch_size=10)
            )
        assert rl_exc.value.non_retryable is False
        assert rl_exc.value.next_retry_delay == timedelta(seconds=45)

        # 2. Reconcile alerting when flagged_for_human_review > 0 (keyless row in Sheet)
        fake = get_sheets_service(t_id)
        assert isinstance(fake, FakeSheetsService)
        await fake.ensure_headers(
            sheet_id,
            {
                "Employees": [
                    "Employee ID",
                    "Name",
                    "Email",
                    "Department",
                    "Role",
                    "Status",
                    "Sync Key",
                ]
            },
        )
        await fake.append_rows(
            sheet_id,
            "Employees!A:G",
            [["EMP-BAD", "Keyless Alert Row", "bad@acme-tech.example", "Ops", "Clerk", "Active"]],
        )

        rec_out = await reconcile_tenant_sheets_activity(
            TenantSheetsReconcileRequest(tenant_id=str(t_id), sheet_name="Employees")
        )
        assert rec_out["flagged_for_review_count"] == 1

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(owner_id))
            notifs = (
                (
                    await session.execute(
                        select(Notification).where(
                            Notification.tenant_id == t_id,
                            Notification.category == "system",
                            Notification.entity_type == "tenant_spreadsheet",
                            Notification.entity_id == reg_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert {n.recipient_user_id for n in notifs} == {owner_id, hr_head_id}

            alert_audit = (
                (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.tenant_id == t_id,
                            AuditLog.action == "sheets.reconcile_alert",
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert alert_audit is not None
            assert alert_audit.details["flagged_for_review_count"] == 1
            assert "@" not in json.dumps(alert_audit.details)

        # 3. 401 auth expired maps to non_retryable=True ApplicationError
        fake.simulate_401_on_next_call = True
        with pytest.raises(ApplicationError) as auth_exc:
            await reconcile_tenant_sheets_activity(
                TenantSheetsReconcileRequest(tenant_id=str(t_id), sheet_name="Employees")
            )
        assert auth_exc.value.non_retryable is True
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute("DELETE FROM public.notifications WHERE tenant_id = $1;", t_id)
            await conn.execute("DELETE FROM public.sheets_sync_queue WHERE tenant_id = $1;", t_id)
            await conn.execute("DELETE FROM public.sheets_drift_logs WHERE tenant_id = $1;", t_id)
            await conn.execute("DELETE FROM public.tenant_spreadsheets WHERE tenant_id = $1;", t_id)
            await conn.execute(
                "DELETE FROM public.connector_credentials WHERE tenant_id = $1;", t_id
            )
            await conn.execute("DELETE FROM public.memberships WHERE tenant_id = $1;", t_id)
            await conn.execute(
                "UPDATE public.tenants SET status = 'suspended', is_suspended = true WHERE id = $1;",
                t_id,
            )
        finally:
            await conn.close()
