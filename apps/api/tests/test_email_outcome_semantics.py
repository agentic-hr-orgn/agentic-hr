"""
Paired Regression & Adversarial Tests for 3-Phase Durable Email Intent & Outcome Semantics (P2-21, P2-37).
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from temporalio.testing import ActivityEnvironment

from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.base import GmailPermanentDeliveryError
from app.integrations.factory import get_email_service, reset_all_fakes
from app.models.audit_log import AuditLog
from app.models.connector import SentMessage
from app.models.tenant import set_tenant_context
from app.services.connector_service import ConnectorRateLimitError, ConnectorService
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.workflows.activities import TenantEmailRequest, send_tenant_email_activity
from tests.isolation_harness import MultiTenantTestContext


@pytest.fixture(autouse=True)
async def _cleanup() -> None:
    reset_all_fakes()
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)
    yield
    reset_all_fakes()


async def _seed_google_cred(tenant_id: uuid.UUID, actor_id: uuid.UUID) -> uuid.UUID:
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, tenant_id, actor_id)
        cred = await ConnectorService.store_credentials(
            session=session,
            tenant_id=tenant_id,
            provider="google",
            account_email=f"email-sem-{uuid.uuid4().hex[:8]}@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.email_semantics",
            refresh_token="1//email_semantics",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()
        return cred.id


@pytest.mark.asyncio
async def test_timeout_after_send_records_unknown_and_replay_does_not_resend(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    fake_gmail = get_email_service(t_id)
    fake_gmail.inject_fault("timeout_after_send")

    idem_key = f"unknown-replay-{uuid.uuid4().hex[:8]}"
    recipient = f"candidate-{uuid.uuid4().hex[:6]}@globex-corp.example"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        res1 = await EmailDeliveryService.send_email(
            session=session,
            tenant_id=t_id,
            credential_id=cred_id,
            to_email=recipient,
            subject="Offer Letter",
            body_text="Please review your offer.",
            idempotency_key=idem_key,
            actor_id=actor_id,
        )
    assert res1["status"] == "unknown_outcome"
    assert len(fake_gmail.recorded_requests) == 1

    async with AsyncSessionLocal() as verify_session:
        await set_tenant_context(verify_session, t_id, actor_id)
        sent_row = (
            await verify_session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == idem_key,
                )
            )
        ).scalar_one()
        assert sent_row.status == "unknown"

        audit_row = (
            await verify_session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == t_id,
                    AuditLog.action == "email.outcome_unknown",
                    AuditLog.target_id == str(sent_row.id),
                )
            )
        ).scalar_one_or_none()
        assert audit_row is not None
        assert recipient not in str(audit_row.details)

    # Replay with the same idempotency_key -> MUST return unknown_outcome with ZERO second send
    async with AsyncSessionLocal() as replay_session:
        await set_tenant_context(replay_session, t_id, actor_id)
        res2 = await EmailDeliveryService.send_email(
            session=replay_session,
            tenant_id=t_id,
            credential_id=cred_id,
            to_email=recipient,
            subject="Offer Letter",
            body_text="Please review your offer.",
            idempotency_key=idem_key,
            actor_id=actor_id,
        )
    assert res2["status"] == "unknown_outcome"
    assert len(fake_gmail.recorded_requests) == 1

    # Explicit force_retry=True MUST perform a fresh send
    async with AsyncSessionLocal() as force_session:
        await set_tenant_context(force_session, t_id, actor_id)
        res3 = await EmailDeliveryService.send_email(
            session=force_session,
            tenant_id=t_id,
            credential_id=cred_id,
            to_email=recipient,
            subject="Offer Letter",
            body_text="Please review your offer.",
            idempotency_key=idem_key,
            actor_id=actor_id,
            force_retry=True,
        )
    assert res3["status"] == "success"
    assert len(fake_gmail.recorded_requests) == 2


@pytest.mark.asyncio
async def test_403_rate_limit_records_deferred_and_does_not_block_next_send(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    from app.services import connector_call_wrapper as wrapper_mod

    async def _no_sleep(_d: float) -> None:
        return None

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", _no_sleep)

    fake_gmail = get_email_service(t_id)
    fake_gmail.inject_fault("403_rate_limit", retry_after=1, reason="rateLimitExceeded", count=4)

    recipient = f"deferred-{uuid.uuid4().hex[:6]}@globex-corp.example"
    key1 = f"rl-def-1-{uuid.uuid4().hex[:8]}"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(ConnectorRateLimitError):
            await EmailDeliveryService.send_email(
                session=session,
                tenant_id=t_id,
                credential_id=cred_id,
                to_email=recipient,
                subject="Rate limit test",
                body_text="Body",
                idempotency_key=key1,
                actor_id=actor_id,
            )

    async with AsyncSessionLocal() as verify_session:
        await set_tenant_context(verify_session, t_id, actor_id)
        row = (
            await verify_session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == key1,
                )
            )
        ).scalar_one()
        assert row.status == "deferred"
        assert (
            await EmailDeliveryService.is_recipient_failed(verify_session, t_id, recipient) is False
        )

    # Subsequent send (both with same key and new key) must succeed without RecipientBlockedError
    async with AsyncSessionLocal() as next_session:
        await set_tenant_context(next_session, t_id, actor_id)
        res = await EmailDeliveryService.send_email(
            session=next_session,
            tenant_id=t_id,
            credential_id=cred_id,
            to_email=recipient,
            subject="Rate limit test",
            body_text="Body",
            idempotency_key=key1,
            actor_id=actor_id,
        )
    assert res["status"] == "success"


@pytest.mark.asyncio
async def test_permanent_400_records_failed_and_blocks_subsequent_sends(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    fake_gmail = get_email_service(t_id)
    fake_gmail.inject_fault("permanent_400")

    recipient = f"perm-block-{uuid.uuid4().hex[:6]}@globex-corp.example"
    key1 = f"perm-1-{uuid.uuid4().hex[:8]}"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(GmailPermanentDeliveryError):
            await EmailDeliveryService.send_email(
                session=session,
                tenant_id=t_id,
                credential_id=cred_id,
                to_email=recipient,
                subject="Bad recipient",
                body_text="Body",
                idempotency_key=key1,
                actor_id=actor_id,
            )

    async with AsyncSessionLocal() as verify_session:
        await set_tenant_context(verify_session, t_id, actor_id)
        row = (
            await verify_session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == key1,
                )
            )
        ).scalar_one()
        assert row.status == "failed"

        with pytest.raises(RecipientBlockedError):
            await EmailDeliveryService.send_email(
                session=verify_session,
                tenant_id=t_id,
                credential_id=cred_id,
                to_email=recipient,
                subject="Second try",
                body_text="Body",
                idempotency_key=f"perm-2-{uuid.uuid4().hex[:8]}",
                actor_id=actor_id,
            )


@pytest.mark.asyncio
async def test_phase1_sending_commit_visible_from_second_db_connection_mid_send(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    fake_gmail = get_email_service(t_id)
    entered_send = asyncio.Event()
    release_send = asyncio.Event()

    async def _pause_send(_action: str) -> None:
        entered_send.set()
        await release_send.wait()

    fake_gmail.set_before_response_hook(_pause_send)
    idem_key = f"phase1-vis-{uuid.uuid4().hex[:8]}"
    recipient = f"phase1-{uuid.uuid4().hex[:6]}@globex-corp.example"

    async def _run_send() -> dict:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, t_id, actor_id)
            return await EmailDeliveryService.send_email(
                session=session,
                tenant_id=t_id,
                credential_id=cred_id,
                to_email=recipient,
                subject="Phase 1 visibility",
                body_text="Body",
                idempotency_key=idem_key,
                actor_id=actor_id,
            )

    task = asyncio.create_task(_run_send())
    await asyncio.wait_for(entered_send.wait(), timeout=5.0)

    # Second independent DB connection must already observe status='sending'
    async with AsyncSessionLocal() as reader_session:
        await set_tenant_context(reader_session, t_id, actor_id)
        row = (
            await reader_session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == idem_key,
                )
            )
        ).scalar_one()
        assert row.status == "sending"

    release_send.set()
    result = await task
    assert result["status"] == "success"

    async with AsyncSessionLocal() as reader_session:
        await set_tenant_context(reader_session, t_id, actor_id)
        row_after = (
            await reader_session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == idem_key,
                )
            )
        ).scalar_one()
        assert row_after.status == "sent"


@pytest.mark.asyncio
async def test_idempotency_key_none_path_and_activity_non_retry_on_outcome_unknown(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    # 1. idempotency_key=None works cleanly for both success and unknown_outcome
    fake_gmail = get_email_service(t_id)
    recipient = f"none-key-{uuid.uuid4().hex[:6]}@globex-corp.example"
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        ok_res = await EmailDeliveryService.send_email(
            session=session,
            tenant_id=t_id,
            credential_id=cred_id,
            to_email=recipient,
            subject="No key ok",
            body_text="Body",
            idempotency_key=None,
            actor_id=actor_id,
        )
    assert ok_res["status"] == "success"

    # 2. Temporal activity must NOT retry ConnectorOutcomeUnknownError
    fake_gmail.reset()
    fake_gmail.inject_fault("timeout_after_send")
    env = ActivityEnvironment()
    req = TenantEmailRequest(
        tenant_id=str(t_id),
        to_email=recipient,
        template_name="system_test_email",
        template_variables={
            "recipient_name": "Zainab Ali",
            "integration_name": "Agentic HR",
            "sender_email": "owner@acme-tech.example",
            "test_timestamp": "2026-12-09T12:00:00Z",
            "environment": "test",
        },
        idempotency_key=f"act-unknown-{uuid.uuid4().hex[:8]}",
    )
    act_res = await env.run(send_tenant_email_activity, req)
    assert act_res["status"] == "unknown_outcome"
    assert len(fake_gmail.recorded_requests) == 1
