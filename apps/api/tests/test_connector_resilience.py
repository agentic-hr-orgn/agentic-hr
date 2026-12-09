"""
Paired Regression & Adversarial Tests for Connector Resilience & Single Retry Layer (P2-21).
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.base import EmailMessage
from app.integrations.google.gmail_client import GoogleGmailService
from app.integrations.google.sheets_client import GoogleSheetsService
from app.models.connector import ConnectorCredential
from app.models.tenant import get_tenant_context, set_tenant_context
from app.services import connector_call_wrapper as wrapper_mod
from app.services.connector_call_wrapper import execute_connector_call
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorOutcomeUnknownError,
    ConnectorRateLimitError,
    ConnectorService,
    ConnectorServiceUnavailableError,
)
from tests.isolation_harness import MultiTenantTestContext


@pytest.fixture(autouse=True)
async def _flush_rl() -> None:
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)
    yield


async def _create_cred(
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> ConnectorCredential:
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, tenant_id, actor_id)
        cred = await ConnectorService.store_credentials(
            session=session,
            tenant_id=tenant_id,
            provider="google",
            account_email=f"resilience-{uuid.uuid4().hex[:8]}@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.resilience_test_token",
            refresh_token="1//resilience_refresh",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()
        return cred


@pytest.mark.asyncio
async def test_persistent_503_on_idempotent_sheets_write_makes_exactly_4_hits(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    sleep_calls: list[float] = []

    async def _fast_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", _fast_sleep)

    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(503, json={"error": {"message": "Upstream unavailable"}})

    sheets = GoogleSheetsService(transport=httpx.MockTransport(handler))

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(ConnectorServiceUnavailableError):
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="sheets.append_rows",
                is_write=True,
                idempotent=True,
                call_factory=lambda tok: sheets.append_rows(
                    "sheet_123", "Employees!A1:B2", [["1", "Alice"]], access_token=tok
                ),
                max_retries=3,
                actor_id=actor_id,
            )

    assert hits == 4
    assert len(sleep_calls) == 3


@pytest.mark.asyncio
async def test_persistent_503_on_gmail_send_makes_1_hit_and_raises_outcome_unknown(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(503, json={"error": {"message": "Temporary 503"}})

    gmail = GoogleGmailService(transport=httpx.MockTransport(handler))
    msg = EmailMessage(
        to_email="candidate1@globex-corp.example",
        subject="Resilience 503",
        body_text="Body",
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(ConnectorOutcomeUnknownError) as exc_info:
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="email.send",
                is_write=True,
                idempotent=False,
                call_factory=lambda tok: gmail.send_email(msg, access_token=tok),
                max_retries=3,
                actor_id=actor_id,
            )
    assert exc_info.value.request_sent is True
    assert hits == 1


@pytest.mark.asyncio
async def test_connect_timeout_on_gmail_send_retries_safely_and_succeeds(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    async def _no_sleep(_d: float) -> None:
        return None

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", _no_sleep)

    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        if hits == 1:
            raise httpx.ConnectTimeout("TCP connect timed out", request=request)
        return httpx.Response(200, json={"id": "msg_ok_1", "threadId": "thr_1"})

    gmail = GoogleGmailService(transport=httpx.MockTransport(handler))
    msg = EmailMessage(
        to_email="candidate1@globex-corp.example",
        subject="ConnectTimeout retry",
        body_text="Body",
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        res = await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation="email.send",
            is_write=True,
            idempotent=False,
            call_factory=lambda tok: gmail.send_email(msg, access_token=tok),
            max_retries=3,
            actor_id=actor_id,
        )

    assert hits == 2
    assert res["message_id"] == "msg_ok_1"


@pytest.mark.asyncio
async def test_read_timeout_on_gmail_send_is_not_retried(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        raise httpx.ReadTimeout("Timed out reading server reply", request=request)

    gmail = GoogleGmailService(transport=httpx.MockTransport(handler))
    msg = EmailMessage(
        to_email="candidate1@globex-corp.example",
        subject="ReadTimeout no retry",
        body_text="Body",
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(ConnectorOutcomeUnknownError) as exc_info:
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="email.send",
                is_write=True,
                idempotent=False,
                call_factory=lambda tok: gmail.send_email(msg, access_token=tok),
                max_retries=3,
                actor_id=actor_id,
            )

    assert hits == 1
    assert exc_info.value.request_sent is True


@pytest.mark.asyncio
async def test_429_short_retry_after_sleeps_and_succeeds_while_long_raises_immediately(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    sleep_calls: list[float] = []

    async def _capture_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", _capture_sleep)

    # Case 1: Retry-After: 2 <= max_inline_wait_seconds (30) -> retries and succeeds
    hits_short = 0

    def handler_short(request: httpx.Request) -> httpx.Response:
        nonlocal hits_short
        hits_short += 1
        if hits_short == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, text="Rate limited")
        return httpx.Response(200, json={"id": "msg_after_429", "threadId": "thr_2"})

    gmail_short = GoogleGmailService(transport=httpx.MockTransport(handler_short))
    msg = EmailMessage(
        to_email="candidate1@globex-corp.example",
        subject="429 retry",
        body_text="Body",
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        res = await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation="email.send",
            is_write=True,
            idempotent=False,
            call_factory=lambda tok: gmail_short.send_email(msg, access_token=tok),
            max_retries=3,
            max_inline_wait_seconds=30.0,
            actor_id=actor_id,
        )
    assert res["message_id"] == "msg_after_429"
    assert hits_short == 2
    assert len(sleep_calls) == 1
    assert sleep_calls[0] >= 2.0

    # Case 2: Retry-After: 3600 > max_inline_wait_seconds (30) -> raises immediately with 0 sleeps
    sleep_calls.clear()
    hits_long = 0

    def handler_long(request: httpx.Request) -> httpx.Response:
        nonlocal hits_long
        hits_long += 1
        return httpx.Response(429, headers={"Retry-After": "3600"}, text="Daily limit")

    gmail_long = GoogleGmailService(transport=httpx.MockTransport(handler_long))
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(ConnectorRateLimitError) as exc_rl:
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="email.send",
                is_write=True,
                idempotent=False,
                call_factory=lambda tok: gmail_long.send_email(msg, access_token=tok),
                max_retries=3,
                max_inline_wait_seconds=30.0,
                actor_id=actor_id,
            )

    assert exc_rl.value.retry_after == 3600
    assert hits_long == 1
    assert sleep_calls == []


@pytest.mark.asyncio
async def test_401_trips_and_commits_breaker_in_1_hit_and_preserves_rls_context(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)
    cred_id = cred.id

    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(401, json={"error": "invalid_grant"})

    gmail = GoogleGmailService(transport=httpx.MockTransport(handler))
    msg = EmailMessage(
        to_email="candidate1@globex-corp.example",
        subject="401 trip",
        body_text="Body",
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, ctx.company_a.owner.clerk_user_id)
        with pytest.raises(ConnectorAuthExpiredError):
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="email.send",
                is_write=True,
                idempotent=False,
                call_factory=lambda tok: gmail.send_email(msg, access_token=tok),
                max_retries=3,
                actor_id=actor_id,
            )
        # RLS context must remain active on session after 401 breaker commit
        active_tenant = await get_tenant_context(session)
        assert active_tenant == str(t_id)

    assert hits == 1

    # Verify breaker persisted from a brand-new DB session
    async with AsyncSessionLocal() as verify_session:
        await set_tenant_context(verify_session, t_id, actor_id)
        fresh = (
            await verify_session.execute(
                select(ConnectorCredential).where(ConnectorCredential.id == cred_id)
            )
        ).scalar_one()
        assert fresh.status == "needs_reconnect"
        assert fresh.jobs_paused is True


@pytest.mark.asyncio
async def test_post_write_audit_failure_logs_ids_only_without_failing_write(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred = await _create_cred(t_id, actor_id)

    async def _broken_audit(*_args, **_kwargs) -> None:
        raise RuntimeError("Simulated audit sink failure")

    monkeypatch.setattr(wrapper_mod, "write_audit", _broken_audit)

    gmail = GoogleGmailService(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"id": "msg_audit_ok", "threadId": "thr_a"})
        )
    )
    msg = EmailMessage(
        to_email="sensitive.candidate@globex-corp.example",
        subject="Confidential Offer Details",
        body_text="Body",
    )

    caplog.set_level(logging.ERROR, logger="agentic_hr.connector_wrapper")
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        res = await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation="email.send",
            is_write=True,
            idempotent=False,
            call_factory=lambda tok: gmail.send_email(msg, access_token=tok),
            actor_id=actor_id,
            audit_details={"recipient": msg.to_email, "subject": msg.subject},
        )

    assert res["message_id"] == "msg_audit_ok"
    err_logs = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert any("[PostWriteAuditFailed]" in m and str(t_id) in m for m in err_logs)
    # Must log IDs only (zero recipient email / subject PII)
    for m in err_logs:
        assert "sensitive.candidate@globex-corp.example" not in m
        assert "Confidential Offer Details" not in m
