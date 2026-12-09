"""
Email Delivery Orchestration Service for Agentic HR Core.
Complies with ADR 002 (Multi-Tenancy) and ADR 006 (Google Workspace Integration).

Features:
- Enforces client-side Read-Only switch (ReadOnlyConnectorError / HTTP 403).
- Enforces Redis sliding-window per-tenant rate limit.
- Enforces Stage 2 IdempotencyGate for at-most-once delivery.
- Automatically handles 401 / invalid_grant by triggering needs_reconnect & job pause.
- Transactional persistence in public.sent_messages with fail-closed RLS.
- Synchronous bounce handling & marking without reading inboxes.
- Immutable audit logging.
"""

import logging
import uuid
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency import IdempotencyGate, compute_payload_hash
from app.integrations.base import (
    EmailMessage,
    GmailPermanentDeliveryError,
)
from app.integrations.factory import get_email_service
from app.models.connector import SentMessage
from app.models.idempotency import IdempotencyRecord
from app.models.tenant import commit_and_reset_tenant
from app.services.audit_service import write_audit
from app.services.connector_call_wrapper import execute_connector_call
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorOutcomeUnknownError,
    ConnectorService,
    ReadOnlyConnectorError,
)
from app.services.template_service import render_email

logger = logging.getLogger("agentic_hr.email_delivery")


class RecipientBlockedError(Exception):
    """Raised when an outbound email is blocked because the recipient has a prior bounce or permanent failure."""


class EmailDeliveryService:
    """Orchestrates outbound emails with 3-phase durable intent, idempotency, rate limiting, and audit logging."""

    @staticmethod
    async def is_recipient_failed(
        session: AsyncSession,
        tenant_id: UUID | str,
        recipient_email: str,
    ) -> bool:
        """
        Returns True ONLY if the recipient has previously experienced a hard/soft bounce
        or permanent delivery failure ('failed', 'bounced', 'hard_bounced').
        Transient 'deferred', 'sending', or 'unknown' rows never block future sends.
        """
        t_id = UUID(str(tenant_id))
        stmt = (
            select(SentMessage.id)
            .where(
                SentMessage.tenant_id == t_id,
                func.lower(SentMessage.recipient_email) == recipient_email.strip().lower(),
                SentMessage.status.in_(["bounced", "hard_bounced", "failed"]),
            )
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalars().first() is not None

    @staticmethod
    async def send_email(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        to_email: str,
        subject: str | None = None,
        body_text: str | None = None,
        template_name: str | None = None,
        template_variables: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
        force_retry: bool = False,
    ) -> dict[str, Any]:
        t_id = UUID(str(tenant_id))
        clean_email = to_email.strip().lower()

        # 1. Hard-Bounce / Permanent Failure Circuit-Breaker Check
        if not force_retry and await EmailDeliveryService.is_recipient_failed(
            session, t_id, clean_email
        ):
            raise RecipientBlockedError(
                f"Recipient '{clean_email}' has previously bounced or failed delivery. Set force_retry=True to attempt delivery."
            )

        # 2. Retrieve Credential & Enforce Local Pre-Flight Guards (before creating Phase-1 rows)
        if credential_id:
            cred = await ConnectorService.get_credential_by_id(session, t_id, credential_id)
        else:
            cred = await ConnectorService.get_active_credential(session, t_id, provider="google")

        cred_id = cred.id
        cred_account_email = cred.account_email
        if cred.is_read_only:
            raise ReadOnlyConnectorError(
                f"Connector '{cred_id}' is configured in read-only mode. "
                "Write operation 'email.send' is prohibited."
            )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred_id}' requires reconnect. Automated connector jobs are paused."
            )

        # 3. Render Email Template or Use Provided Text
        if template_name:
            rendered_subj, rendered_html, rendered_text = render_email(
                template_name, template_variables or {}
            )
            subj = rendered_subj
            html_body = rendered_html
            text_body = rendered_text
        else:
            subj = subject or "Notification"
            text_body = body_text or ""
            html_body = None

        payload_to_hash = {
            "to": clean_email,
            "subject": subj,
            "text": text_body,
            "html": html_body,
            "credential_id": str(cred_id),
        }
        payload_hash = compute_payload_hash(payload_to_hash)

        # 4. Enforce Database Idempotency + 3-Phase Durable Intent
        effective_key = idempotency_key or f"auto_{uuid.uuid4()}"
        async with IdempotencyGate(
            session=session,
            tenant_id=t_id,
            operation="email.send",
            idempotency_key=effective_key,
            payload_hash=payload_hash,
        ) as gate:
            if gate.is_replay:
                cached_status = gate.response_body.get("status")
                if not force_retry or cached_status == "success":
                    return gate.response_body
                gate.reopen_for_force_retry()

            return await EmailDeliveryService._dispatch_and_record(
                session=session,
                tenant_id=t_id,
                cred_id=cred_id,
                cred_account_email=cred_account_email,
                gate=gate,
                to_email=clean_email,
                subject=subj,
                html_body=html_body,
                text_body=text_body,
                template_name=template_name,
                idempotency_key=effective_key,
                actor_id=actor_id,
                force_retry=force_retry,
            )

    @staticmethod
    async def _best_effort_audit(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        action: str,
        target_id: UUID,
        details: dict[str, Any],
        actor_id: UUID | str | None,
    ) -> None:
        try:
            async with session.begin_nested():
                await write_audit(
                    session,
                    action=action,
                    target_type="sent_message",
                    target_id=target_id,
                    details=details,
                    actor_id=actor_id,
                    tenant_id=tenant_id,
                )
                await session.flush()
        except Exception as audit_err:
            logger.error(
                "[EmailAuditFailed] tenant_id=%s target_id=%s action=%s error_type=%s",
                tenant_id,
                target_id,
                action,
                type(audit_err).__name__,
            )

    @staticmethod
    async def _dispatch_and_record(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        cred_id: UUID,
        cred_account_email: str,
        gate: IdempotencyGate,
        to_email: str,
        subject: str,
        html_body: str | None,
        text_body: str,
        template_name: str | None,
        idempotency_key: str,
        actor_id: UUID | str | None,
        force_retry: bool,
    ) -> dict[str, Any]:
        # Phase 1: Short transaction persisting durable 'sending' intent BEFORE any external I/O.
        existing_stmt = (
            select(SentMessage)
            .where(
                SentMessage.tenant_id == tenant_id,
                SentMessage.idempotency_key == idempotency_key,
            )
            .order_by(desc(SentMessage.created_at))
            .limit(1)
            .with_for_update()
        )
        existing_sent = (await session.execute(existing_stmt)).scalars().first()
        idem_record_id = gate.record.id if gate.record else None

        if existing_sent is not None:
            existing_sent_id = existing_sent.id
            existing_status = existing_sent.status
            existing_err = existing_sent.error_message
            if existing_status in ("sending", "unknown") and not force_retry:
                if existing_status == "sending":
                    existing_sent.status = "unknown"
                    existing_sent.error_message = (
                        existing_err or "Prior send attempt did not complete before recovery"
                    )
                unknown_res = {
                    "status": "unknown_outcome",
                    "message_id": None,
                    "sent_message_id": str(existing_sent_id),
                    "recipient": to_email,
                    "detail": existing_err or "Prior send outcome unknown",
                }
                gate.set_result(200, unknown_res)
                gate.mark_settled()
                await commit_and_reset_tenant(session, tenant_id)
                return unknown_res

            existing_sent.credential_id = cred_id
            existing_sent.status = "sending"
            existing_sent.provider_message_id = None
            existing_sent.error_message = None
            sent_msg_id = existing_sent_id
        else:
            sent_msg_id = uuid.uuid4()
            sent_record = SentMessage(
                id=sent_msg_id,
                tenant_id=tenant_id,
                credential_id=cred_id,
                idempotency_key=idempotency_key,
                recipient_email=to_email,
                subject=subject,
                template_name=template_name,
                html_body=html_body,
                text_body=text_body,
                provider_message_id=None,
                status="sending",
                error_message=None,
            )
            session.add(sent_record)

        await session.flush()
        await commit_and_reset_tenant(session, tenant_id)

        # Phase 2: Execute external Gmail send with ZERO uncommitted domain writes.
        fresh_cred = await ConnectorService.get_credential_by_id(session, tenant_id, cred_id)
        email_svc = get_email_service(tenant_id)
        msg = EmailMessage(
            to_email=to_email,
            subject=subject,
            body_text=text_body,
            body_html=html_body,
            sender_email=cred_account_email,
        )

        async def _load_phase3_records() -> tuple[SentMessage | None, IdempotencyRecord | None]:
            s_row = await session.get(SentMessage, sent_msg_id)
            i_row = await session.get(IdempotencyRecord, idem_record_id) if idem_record_id else None
            return s_row, i_row

        try:
            send_result = await execute_connector_call(
                session=session,
                tenant_id=tenant_id,
                credential=fresh_cred,
                operation="email.send",
                is_write=True,
                idempotent=False,
                call_factory=lambda token: email_svc.send_email(msg, access_token=token),
                actor_id=actor_id,
                rate_limit_scope="gmail.send",
                max_requests_per_minute=60,
                audit_target_type="sent_message",
                audit_target_id=sent_msg_id,
                audit_details={
                    "recipient": to_email,
                    "subject": subject,
                    "template_name": template_name,
                },
            )
        except ConnectorOutcomeUnknownError as exc:
            err_msg = str(exc)
            unknown_res = {
                "status": "unknown_outcome",
                "message_id": None,
                "sent_message_id": str(sent_msg_id),
                "recipient": to_email,
                "detail": err_msg,
            }
            s_row, i_row = await _load_phase3_records()
            if s_row is not None:
                s_row.status = "unknown"
                s_row.error_message = err_msg
            if i_row is not None:
                i_row.status = "completed"
                i_row.response_code = 200
                i_row.response_body = unknown_res
            await EmailDeliveryService._best_effort_audit(
                session,
                tenant_id=tenant_id,
                action="email.outcome_unknown",
                target_id=sent_msg_id,
                details={
                    "sent_message_id": str(sent_msg_id),
                    "credential_id": str(cred_id),
                    "status": "unknown",
                },
                actor_id=actor_id,
            )
            gate.mark_settled()
            await commit_and_reset_tenant(session, tenant_id)
            return unknown_res
        except GmailPermanentDeliveryError as exc:
            err_msg = str(exc)
            s_row, i_row = await _load_phase3_records()
            if s_row is not None:
                s_row.status = "failed"
                s_row.error_message = err_msg
            if i_row is not None:
                i_row.status = "failed"
            await EmailDeliveryService._best_effort_audit(
                session,
                tenant_id=tenant_id,
                action="email.failed",
                target_id=sent_msg_id,
                details={
                    "sent_message_id": str(sent_msg_id),
                    "credential_id": str(cred_id),
                    "error": err_msg,
                    "status": "failed",
                },
                actor_id=actor_id,
            )
            gate.mark_settled()
            await commit_and_reset_tenant(session, tenant_id)
            raise
        except Exception as exc:
            err_msg = str(exc)
            s_row, i_row = await _load_phase3_records()
            if s_row is not None:
                s_row.status = "deferred"
                s_row.error_message = err_msg
            if i_row is not None:
                i_row.status = "failed"
            gate.mark_settled()
            await commit_and_reset_tenant(session, tenant_id)
            raise

        # Phase 3 (2xx Success)
        provider_msg_id = send_result.get("message_id")
        res = {
            "status": "success",
            "message_id": provider_msg_id,
            "sent_message_id": str(sent_msg_id),
            "recipient": to_email,
            "fake": send_result.get("fake", False),
        }
        s_row, i_row = await _load_phase3_records()
        if s_row is not None:
            s_row.status = "sent"
            s_row.provider_message_id = provider_msg_id
            s_row.error_message = None
        if i_row is not None:
            i_row.status = "completed"
            i_row.response_code = 200
            i_row.response_body = res
        gate.mark_settled()
        await commit_and_reset_tenant(session, tenant_id)
        return res

    @staticmethod
    async def record_bounce(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        provider_message_id: str,
        error_message: str,
        actor_id: UUID | str | None = None,
    ) -> SentMessage:
        """
        Synchronously marks a message delivery as bounced/failed without inbox reading.
        Updates sent_messages status to 'bounced' and records an immutable audit log.
        """
        t_id = UUID(str(tenant_id))
        clean_id = provider_message_id.strip()

        msg_uuid = None
        try:
            msg_uuid = UUID(clean_id)
        except (ValueError, AttributeError):
            pass

        if msg_uuid:
            condition = (SentMessage.provider_message_id == clean_id) | (SentMessage.id == msg_uuid)
        else:
            condition = SentMessage.provider_message_id == clean_id

        stmt = (
            select(SentMessage)
            .where(
                SentMessage.tenant_id == t_id,
                condition,
            )
            .order_by(desc(SentMessage.created_at))
        )
        result = await session.execute(stmt)
        record = result.scalars().first()

        if not record:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sent message with provider ID '{provider_message_id}' not found.",
            )

        record.status = "bounced"
        record.error_message = error_message
        await session.flush()

        await write_audit(
            session,
            action="email.bounced",
            target_type="sent_message",
            target_id=record.id,
            details={
                "provider_message_id": provider_message_id,
                "recipient_email": record.recipient_email,
                "reason": error_message,
            },
            actor_id=actor_id,
            tenant_id=t_id,
        )
        return record
