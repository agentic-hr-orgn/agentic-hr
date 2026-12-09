"""
Sprint 2 Prompt 2.1 (P2-22, P3-19):
- Offline Temporal ActivityEnvironment tests for `send_tenant_email_activity`
  transient retry (`ApplicationError` + `next_retry_delay`), permanent skips,
  and auth-expired circuit-breaker persistence.
- Gmail MIME header & email address validation tests including bilingual UTF-8 (Urdu) subjects.
"""

import base64
import email
import uuid
from datetime import UTC, datetime, timedelta
from email.header import decode_header

import pytest
from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from app.core.email_validation import normalize_single_email
from app.db.session import AsyncSessionLocal
from app.integrations.base import EmailMessage, GmailPermanentDeliveryError
from app.integrations.google.gmail_client import GoogleGmailService
from app.models.connector import ConnectorCredential, SentMessage
from app.models.tenant import set_tenant_context
from app.services.connector_service import (
    ConnectorRateLimitError,
    ConnectorService,
    ConnectorServiceUnavailableError,
)
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.workflows.activities import TenantEmailRequest, send_tenant_email_activity
from tests.isolation_harness import MultiTenantTestContext


def _make_email_req(
    tenant_id: str, to_email: str = "employee@acme-tech.example"
) -> TenantEmailRequest:
    return TenantEmailRequest(
        tenant_id=tenant_id,
        to_email=to_email,
        template_name="system_test_email",
        template_variables={
            "recipient_name": "Zainab Ali",
            "integration_name": "Agentic HR",
            "sender_email": "owner@acme-tech.example",
            "test_timestamp": "2026-12-05T12:00:00Z",
            "environment": "test",
        },
        idempotency_key=f"email-retry-{uuid.uuid4().hex[:10]}",
    )


@pytest.mark.asyncio
async def test_p2_22_activity_raises_retryable_application_error_on_rate_limit_and_503(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    env = ActivityEnvironment()

    async def raise_rate_limit(*_args, **_kwargs):
        raise ConnectorRateLimitError("Quota throttled", retry_after=42, quota_exhausted=False)

    monkeypatch.setattr(EmailDeliveryService, "send_email", raise_rate_limit)
    with pytest.raises(ApplicationError) as exc_rl:
        await env.run(send_tenant_email_activity, _make_email_req(ctx.company_a.tenant_id))
    assert exc_rl.value.non_retryable is False
    assert exc_rl.value.next_retry_delay == timedelta(seconds=42)

    async def raise_503(*_args, **_kwargs):
        raise ConnectorServiceUnavailableError("Upstream 503")

    monkeypatch.setattr(EmailDeliveryService, "send_email", raise_503)
    with pytest.raises(ApplicationError) as exc_503:
        await env.run(send_tenant_email_activity, _make_email_req(ctx.company_a.tenant_id))
    assert exc_503.value.non_retryable is False
    assert exc_503.value.next_retry_delay is None


@pytest.mark.asyncio
async def test_p2_22_activity_permanent_error_and_recipient_blocked_return_distinct_skips(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    env = ActivityEnvironment()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        await ConnectorService.store_credentials(
            session=session,
            tenant_id=t_id,
            provider="google",
            account_email="owner@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.perm_test",
            refresh_token="1//perm_test",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()

    # Permanent Gmail failure commits failed SentMessage and returns skipped:permanent_delivery_error
    from app.integrations.factory import get_email_service

    class _PermFailEmailSvc:
        async def send_email(self, message, access_token=None):
            raise GmailPermanentDeliveryError("400 Invalid To header")

    monkeypatch.setattr(
        "app.services.email_delivery_service.get_email_service",
        lambda _tid=None: _PermFailEmailSvc(),
    )
    req = _make_email_req(
        ctx.company_a.tenant_id,
        to_email=f"perm-fail-{uuid.uuid4().hex[:8]}@acme-tech.example",
    )
    res_perm = await env.run(send_tenant_email_activity, req)
    assert res_perm["status"] == "skipped"
    assert res_perm["reason"] == "permanent_delivery_error"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        sent_row = (
            await session.execute(
                select(SentMessage).where(
                    SentMessage.tenant_id == t_id,
                    SentMessage.idempotency_key == req.idempotency_key,
                )
            )
        ).scalar_one_or_none()
        assert sent_row is not None
        assert sent_row.status == "failed"

    # RecipientBlockedError returns skipped:recipient_blocked
    monkeypatch.setattr("app.services.email_delivery_service.get_email_service", get_email_service)

    async def raise_blocked(*_args, **_kwargs):
        raise RecipientBlockedError("Prior bounce")

    monkeypatch.setattr(EmailDeliveryService, "send_email", raise_blocked)
    res_blk = await env.run(send_tenant_email_activity, _make_email_req(ctx.company_a.tenant_id))
    assert res_blk["status"] == "skipped"
    assert res_blk["reason"] == "recipient_blocked"


@pytest.mark.asyncio
async def test_p2_22_activity_auth_expired_commits_breaker_trip(
    isolation_context: MultiTenantTestContext,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    env = ActivityEnvironment()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        cred = await ConnectorService.store_credentials(
            session=session,
            tenant_id=t_id,
            provider="google",
            account_email="owner@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.auth_trip",
            refresh_token="1//auth_trip",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()
        cred_id = cred.id

    # FakeGmailService triggers ConnectorAuthExpiredError when to_email contains 'simulate-401'
    res = await env.run(
        send_tenant_email_activity,
        _make_email_req(ctx.company_a.tenant_id, to_email="simulate-401@acme-tech.example"),
    )
    assert res["status"] == "skipped"
    assert res["reason"] == "auth_expired"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        fresh = (
            await session.execute(
                select(ConnectorCredential).where(ConnectorCredential.id == cred_id)
            )
        ).scalar_one()
        assert fresh.status == "needs_reconnect"
        assert fresh.jobs_paused is True


# ==============================================================================
# P3-19: Strict Email Validation, Header Injection Defense & Urdu UTF-8 Subjects
# ==============================================================================


def test_p3_19_mime_header_injection_and_malformed_addresses_map_to_permanent_error() -> None:
    # Valid synthetic & production domains succeed
    assert (
        normalize_single_email("  Candidate.One@Globex-Corp.EXAMPLE ")
        == "Candidate.One@globex-corp.example"
    )
    assert normalize_single_email("hr@acme-tech.test") == "hr@acme-tech.test"
    assert normalize_single_email("ops@agentichr.xyz") == "ops@agentichr.xyz"
    assert normalize_single_email("staff@acme.com") == "staff@acme.com"

    bad_messages = [
        EmailMessage(
            to_email="candidate1@globex-corp.example\r\nBcc: evil@attacker.example",
            subject="Hi",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="a@acme-tech.example, b@acme-tech.example",
            subject="Hi",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="Admin <admin@acme-tech.example>",
            subject="Hi",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="invalid-email-format",
            subject="Hi",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="زینب@acme-tech.example",
            subject="Hi",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="candidate1@globex-corp.example",
            subject="Interview\r\nBcc: spy@attacker.example",
            body_text="Hello",
        ),
        EmailMessage(
            to_email="candidate1@globex-corp.example",
            subject="Interview",
            body_text="Hello",
            cc=["ok@acme-tech.example", "bad@\ncc.example"],
        ),
        EmailMessage(
            to_email="candidate1@globex-corp.example",
            subject="Interview",
            body_text="Hello",
            headers={"X-Custom": "val\x00injected"},
        ),
        EmailMessage(
            to_email="candidate1@globex-corp.example",
            subject="Interview",
            body_text="Hello",
            headers={"X-Bad: Name": "value"},
        ),
    ]

    for bad_msg in bad_messages:
        with pytest.raises(GmailPermanentDeliveryError):
            GoogleGmailService.build_mime_message(bad_msg)


def test_p3_19_preserves_bilingual_utf8_urdu_subject_in_mime() -> None:
    urdu_subject = "چھٹی کی درخواست منظور ہو گئی - Acme Tech"
    msg = EmailMessage(
        to_email="employee@acme-tech.example",
        sender_email="owner@acme-tech.example",
        subject=urdu_subject,
        body_text="آپ کی چھٹی کی درخواست منظور کر لی گئی ہے۔",
        body_html="<p>آپ کی چھٹی کی درخواست منظور کر لی گئی ہے۔</p>",
    )
    mime = GoogleGmailService.build_mime_message(msg)
    encoded_raw = GoogleGmailService.encode_message_raw(mime)
    raw_bytes = base64.urlsafe_b64decode(encoded_raw)
    parsed = email.message_from_bytes(raw_bytes)
    decoded_parts = decode_header(parsed["Subject"])
    reconstructed = "".join(
        part.decode(charset or "utf-8") if isinstance(part, bytes) else part
        for part, charset in decoded_parts
    )
    assert reconstructed == urdu_subject
