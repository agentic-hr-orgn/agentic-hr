"""
Paired Regression & Adversarial Tests for Production OutboxEventRouter & Dead-Letter Alerts (P1-12).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clerk import register_test_signing_key
from app.core.config import settings
from app.core.dev_identities import get_owner_email
from app.core.encryption import EncryptionContext, encrypt_field
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_calendar_service, get_email_service, reset_all_fakes
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.connector import ConnectorCredential
from app.models.notification import Notification
from app.models.outbox import OutboxEvent
from app.models.tenant import set_tenant_context
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorInvalidArgumentError,
    ConnectorOutcomeUnknownError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
    CredentialNotFoundError,
    ReadOnlyConnectorError,
)
from app.services.email_delivery_service import EmailDeliveryService
from app.services.outbox_dispatcher import (
    INFORMATIONAL_EVENT_PREFIXES,
    OutboxEventRouter,
    build_production_outbox_router,
)
from app.services.outbox_publisher import (
    FakeEventDispatcher,
    OutboxPublisherWorker,
    PermanentDeliveryError,
    TransientDeliveryError,
    default_fake_dispatcher,
    get_default_dispatcher,
    publish_batch,
)
from app.services.outbox_service import enqueue_outbox_event, get_outbox_event
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
)


@pytest_asyncio.fixture(autouse=True)
async def _clean_outbox_router_state(isolation_context: MultiTenantTestContext):
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    default_fake_dispatcher.clear()
    reset_all_fakes()
    yield
    default_fake_dispatcher.clear()
    reset_all_fakes()
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tid in (isolation_context.company_a.tenant_id, isolation_context.company_b.tenant_id):
            await conn.execute("DELETE FROM public.notifications WHERE tenant_id = $1::uuid;", tid)
            await conn.execute("DELETE FROM public.sent_messages WHERE tenant_id = $1::uuid;", tid)
            await conn.execute("DELETE FROM public.outbox_events WHERE tenant_id = $1::uuid;", tid)
            await conn.execute(
                "DELETE FROM public.idempotency_keys WHERE tenant_id = $1::uuid;", tid
            )
            await conn.execute("DELETE FROM public.approvals WHERE tenant_id = $1::uuid;", tid)
            await conn.execute(
                "DELETE FROM public.connector_credentials WHERE tenant_id = $1::uuid;", tid
            )
    finally:
        await conn.close()


async def _seed_google_credential(tenant_id: str) -> uuid.UUID:
    cred_id = uuid.uuid4()
    enc_acc = encrypt_field(
        "fake-acc-router",
        EncryptionContext(tenant_id, "connector_credential", cred_id, "access_token"),
    )
    enc_ref = encrypt_field(
        "fake-ref-router",
        EncryptionContext(tenant_id, "connector_credential", cred_id, "refresh_token"),
    )
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "DELETE FROM public.connector_credentials WHERE tenant_id = $1::uuid AND provider = 'google';",
            tenant_id,
        )
        await conn.execute(
            """
            INSERT INTO public.connector_credentials (
                id, tenant_id, provider, account_email, scopes,
                encrypted_access_token, encrypted_refresh_token,
                token_expiry, status, is_read_only
            )
            VALUES (
                $1::uuid, $2::uuid, 'google', $3,
                '["https://www.googleapis.com/auth/gmail.send","https://www.googleapis.com/auth/calendar.events"]'::jsonb,
                $4, $5, NOW() + INTERVAL '2 hours', 'connected', false
            );
            """,
            str(cred_id),
            tenant_id,
            get_owner_email(),
            enc_acc,
            enc_ref,
        )
    finally:
        await conn.close()
    return cred_id


@pytest.mark.asyncio
async def test_01_live_mode_selects_production_router_and_routes_events(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When USE_FAKE_INTEGRATIONS=false, get_default_dispatcher() returns the production
    OutboxEventRouter (never FakeEventDispatcher), routing approval.* through
    EmailDeliveryService and acknowledging all informational prefixes.
    """
    ctx = isolation_context
    acme = ctx.company_a
    tid = uuid.UUID(acme.tenant_id)
    await _seed_google_credential(acme.tenant_id)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        approval = Approval(
            tenant_id=tid,
            approval_type="leave_request",
            payload={"leave_type": "annual"},
            requester_id=uuid.UUID(acme.employee.user_id),
            approver_role="hr_head",
            status="pending",
        )
        session.add(approval)
        await session.flush()
        ev_appr = await enqueue_outbox_event(
            session,
            tid,
            "approval.created",
            {"approval_id": str(approval.id), "approval_type": "leave_request"},
        )
        ev_info_ids: list[uuid.UUID] = []
        for prefix in INFORMATIONAL_EVENT_PREFIXES:
            ev_type = f"{prefix}sample" if prefix.endswith(".") else prefix
            ev_info = await enqueue_outbox_event(
                session,
                tid,
                ev_type,
                {"ref": str(uuid.uuid4())},
            )
            ev_info_ids.append(ev_info.id)
        appr_ev_id = ev_appr.id
        await session.commit()

    # Keep EmailDeliveryService executing against FakeGmailService while USE_FAKE_INTEGRATIONS=false
    # for the outbox dispatcher selection check by patching get_email_service on email_delivery_service.
    import app.services.email_delivery_service as email_mod

    fake_gmail = get_email_service(acme.tenant_id)
    monkeypatch.setattr(email_mod, "get_email_service", lambda _t: fake_gmail)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", False)

    selected = get_default_dispatcher()
    assert selected is not default_fake_dispatcher.dispatch

    worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=tid,
        batch_size=25,
    )
    processed = await worker.run_once()
    assert processed == 1 + len(INFORMATIONAL_EVENT_PREFIXES)
    assert len(default_fake_dispatcher.dispatched_events) == 0

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id)
        appr_row = await get_outbox_event(session, appr_ev_id)
        assert appr_row is not None
        assert appr_row.status == "published"
        for info_id in ev_info_ids:
            info_row = await get_outbox_event(session, info_id)
            assert info_row is not None
            assert info_row.status == "published"

    assert len(fake_gmail.sent_messages) == 1


@pytest.mark.asyncio
async def test_02_unknown_event_dead_letters_and_startup_assert_fails_missing_required(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. OutboxEventRouter.assert_required_handlers_registered() fails if any required handler is absent.
    2. Unknown event types fail closed with PermanentDeliveryError('no_handler'), emitting
       IDs-only `outbox.dead_letter` audit and Owner/HR Head `system` notifications.
    """
    router = build_production_outbox_router()
    router.assert_required_handlers_registered()
    router.unregister("calendar.event.requested")
    with pytest.raises(RuntimeError, match="calendar.event.requested"):
        router.assert_required_handlers_registered()

    ctx = isolation_context
    acme = ctx.company_a
    tid = uuid.UUID(acme.tenant_id)
    secret_pii = "Sensitive Secret Employee Name"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        ev = await enqueue_outbox_event(
            session,
            tid,
            "unknown.mystery.event",
            {"employee_name": secret_pii, "email": "sensitive@acme-tech.example"},
        )
        ev_id = ev.id
        await session.commit()

    prod_router = build_production_outbox_router()
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        processed = await publish_batch(
            session=session,
            tenant_id=tid,
            batch_size=5,
            dispatcher=prod_router.dispatch,
        )
        assert processed == 1

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id)
        row = await get_outbox_event(session, ev_id)
        assert row is not None
        assert row.status == "failed"
        assert "no_handler" in (row.last_error or "")

        audit = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == tid,
                    AuditLog.action == "outbox.dead_letter",
                    AuditLog.target_id == str(ev_id),
                )
            )
        ).scalar_one()
        assert audit.details["outbox_event_id"] == str(ev_id)
        assert audit.details["event_type"] == "unknown.mystery.event"
        assert audit.details["error_code"] == "no_handler"
        assert secret_pii not in str(audit.details)
        assert "sensitive@acme-tech.example" not in str(audit.details)

        notifs = (
            (
                await session.execute(
                    select(Notification).where(
                        Notification.tenant_id == tid,
                        Notification.category == "system",
                        Notification.entity_type == "outbox_event",
                        Notification.entity_id == ev_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(notifs) >= 1
        for notif in notifs:
            assert secret_pii not in notif.message
            assert "sensitive@acme-tech.example" not in notif.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory,expected_cls,expected_retry_after,expected_code",
    [
        (
            lambda: ConnectorRateLimitError("rate limited", retry_after=19),
            TransientDeliveryError,
            19.0,
            None,
        ),
        (
            lambda: ConnectorServiceUnavailableError("503 down"),
            TransientDeliveryError,
            None,
            None,
        ),
        (
            lambda: ConnectorTimeoutError("read timeout"),
            TransientDeliveryError,
            None,
            None,
        ),
        (
            lambda: ConnectorOutcomeUnknownError("timeout post send"),
            TransientDeliveryError,
            None,
            None,
        ),
        (
            lambda: ConnectorAuthExpiredError("401 invalid_grant"),
            PermanentDeliveryError,
            None,
            "connector_auth_expired",
        ),
        (
            lambda: ConnectorInvalidArgumentError("bad arg"),
            PermanentDeliveryError,
            None,
            "connector_invalid_argument",
        ),
        (
            lambda: CredentialNotFoundError("missing cred"),
            PermanentDeliveryError,
            None,
            "credential_not_found",
        ),
        (
            lambda: ReadOnlyConnectorError("read only"),
            PermanentDeliveryError,
            None,
            "connector_read_only",
        ),
    ],
)
async def test_03_connector_error_mapping_matrix(
    isolation_context: MultiTenantTestContext,
    exc_factory,
    expected_cls: type[Exception],
    expected_retry_after: float | None,
    expected_code: str | None,
) -> None:
    """Verifies exact transient vs permanent mapping for every connector error type."""
    ctx = isolation_context
    tid = uuid.UUID(ctx.company_a.tenant_id)
    router = OutboxEventRouter(required_handlers=())

    async def _raising_handler(_session: AsyncSession, _event: OutboxEvent) -> None:
        raise exc_factory()

    router.register("custom.op", _raising_handler)
    ev = OutboxEvent(
        id=uuid.uuid4(),
        tenant_id=tid,
        event_type="custom.op",
        event_payload={},
    )
    with pytest.raises(expected_cls) as exc_info:
        await router.dispatch(ev)
    if expected_retry_after is not None:
        assert isinstance(exc_info.value, TransientDeliveryError)
        assert exc_info.value.retry_after == expected_retry_after
    if expected_code is not None:
        assert isinstance(exc_info.value, PermanentDeliveryError)
        assert exc_info.value.error_code == expected_code


@pytest.mark.asyncio
async def test_04_approval_outcome_unknown_marks_published_without_resend(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When EmailDeliveryService returns `unknown_outcome` on `approval.*`, the router writes
    an `outbox.approval_email_outcome_unknown` audit row and returns normally (published, never retried).
    """
    ctx = isolation_context
    acme = ctx.company_a
    tid = uuid.UUID(acme.tenant_id)

    async def _fake_unknown_send(*_args, **_kwargs):
        return {"status": "unknown_outcome", "message_id": None, "recipient": get_owner_email()}

    monkeypatch.setattr(EmailDeliveryService, "send_email", _fake_unknown_send)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        ev = await enqueue_outbox_event(
            session,
            tid,
            "approval.approved",
            {"approval_id": str(uuid.uuid4()), "approver_email": get_owner_email()},
        )
        ev_id = ev.id
        await session.commit()

    router = build_production_outbox_router()
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        processed = await publish_batch(
            session=session,
            tenant_id=tid,
            batch_size=5,
            dispatcher=router.dispatch,
        )
        assert processed == 1

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id)
        row = await get_outbox_event(session, ev_id)
        assert row is not None
        assert row.status == "published"
        assert row.attempts == 1

        audit = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == tid,
                    AuditLog.action == "outbox.approval_email_outcome_unknown",
                    AuditLog.target_id == str(ev_id),
                )
            )
        ).scalar_one_or_none()
        assert audit is not None


@pytest.mark.asyncio
async def test_05_fake_dispatcher_bounded_lru_and_non_blocking_batch(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. FakeEventDispatcher stays bounded <= 1,000 entries across 5,000 events.
    2. A failing handler in a batch never blocks subsequent events from publishing.
    3. Exact-match handler takes precedence over prefix match.
    """
    dispatcher = FakeEventDispatcher()
    tid = uuid.uuid4()
    last_id: uuid.UUID | None = None
    first_id: uuid.UUID | None = None
    for i in range(5000):
        eid = uuid.uuid4()
        if i == 0:
            first_id = eid
        last_id = eid
        await dispatcher.dispatch(
            OutboxEvent(
                id=eid,
                tenant_id=tid,
                event_type="leave.approved",
                event_payload={"index": i},
            )
        )
    assert len(dispatcher.dispatched_events) == 1000
    assert len(dispatcher.delivered_event_ids) == 1000
    assert last_id in dispatcher.delivered_event_ids
    assert first_id not in dispatcher.delivered_event_ids

    # Exact-match precedence + non-blocking failure in batch
    ctx = isolation_context
    acme = ctx.company_a
    t_uuid = uuid.UUID(acme.tenant_id)
    calls: list[str] = []
    router = OutboxEventRouter(required_handlers=())

    async def _prefix_h(_s: AsyncSession, e: OutboxEvent) -> None:
        calls.append(f"prefix:{e.event_type}")

    async def _exact_fail(_s: AsyncSession, e: OutboxEvent) -> None:
        calls.append(f"exact:{e.event_type}")
        raise ConnectorInvalidArgumentError("bad payload")

    router.register("batch.", _prefix_h)
    router.register("batch.bad", _exact_fail)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        bad_ev = await enqueue_outbox_event(session, t_uuid, "batch.bad", {"n": 1})
        good_ev = await enqueue_outbox_event(session, t_uuid, "batch.good", {"n": 2})
        bad_id, good_id = bad_ev.id, good_ev.id
        await session.commit()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        processed = await publish_batch(
            session=session,
            tenant_id=t_uuid,
            batch_size=10,
            dispatcher=router.dispatch,
        )
        assert processed == 2

    assert calls == ["exact:batch.bad", "prefix:batch.good"]
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id)
        bad_row = await get_outbox_event(session, bad_id)
        good_row = await get_outbox_event(session, good_id)
        assert bad_row is not None and bad_row.status == "failed"
        assert good_row is not None and good_row.status == "published"


@pytest.mark.asyncio
async def test_06_401_circuit_breaker_commits_and_dead_letters(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    A 401 from Calendar inside an outbox handler commits credential `needs_reconnect`
    + `jobs_paused=True` and dead-letters the event permanently.
    """
    ctx = isolation_context
    acme = ctx.company_a
    tid = uuid.UUID(acme.tenant_id)
    cred_id = await _seed_google_credential(acme.tenant_id)

    cal_svc = get_calendar_service(acme.tenant_id)
    cal_svc.inject_fault("401", count=1)

    router = OutboxEventRouter(required_handlers=())

    async def _cal_probe(session: AsyncSession, _ev: OutboxEvent) -> None:
        from app.services.calendar_service import CalendarSchedulingService

        t0 = datetime.now(UTC)
        await CalendarSchedulingService.create_event(
            session=session,
            tenant_id=tid,
            title="Probe 401",
            start_time=t0,
            end_time=t0 + timedelta(hours=1),
            credential_id=cred_id,
        )

    router.register("probe.401", _cal_probe)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        ev = await enqueue_outbox_event(session, tid, "probe.401", {})
        ev_id = ev.id
        await session.commit()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
        await publish_batch(
            session=session, tenant_id=tid, batch_size=5, dispatcher=router.dispatch
        )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, acme.tenant_id)
        row = await get_outbox_event(session, ev_id)
        assert row is not None
        assert row.status == "failed"
        assert "connector_auth_expired" in (row.last_error or "")
        cred = (
            await session.execute(
                select(ConnectorCredential).where(ConnectorCredential.id == cred_id)
            )
        ).scalar_one()
        assert cred.status == "needs_reconnect"
        assert cred.jobs_paused is True
