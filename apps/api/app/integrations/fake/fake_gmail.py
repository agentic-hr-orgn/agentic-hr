"""
Fake Gmail Service with deterministic per-tenant in-memory storage and fault injection.
Enforces ADR 006: Stage 1/3 USE_FAKE_INTEGRATIONS=true, send-only scope.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.dev_identities import get_owner_email
from app.integrations.base import EmailMessage, EmailService, GmailPermanentDeliveryError
from app.integrations.fake._faults import FakeFaultController
from app.integrations.google.gmail_client import GoogleGmailService
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
)


class FakeGmailService(EmailService):
    """
    Fake Gmail service that records sent messages in memory per tenant.
    Enforces ADR 006: Stage 1 USE_FAKE_INTEGRATIONS=true, no real emails sent.
    """

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self._faults = FakeFaultController("Gmail")
        self.simulate_401_on_next_call: bool = False
        self.simulate_429_on_next_call: bool = False
        self.simulate_503_on_next_call: bool = False
        self.simulate_delivery_error_on_next_call: bool = False
        # Backward compatibility aliases
        self.simulate_401_on_next_send: bool = False
        self.simulate_delivery_error_on_next_send: bool = False

    @property
    def recorded_requests(self) -> list[dict[str, Any]]:
        return self._faults.recorded_requests

    def set_before_response_hook(self, hook: Callable[[str], Awaitable[None]] | None) -> None:
        self._faults.before_response_hook = hook

    def inject_fault(
        self,
        fault_kind: str,
        *,
        retry_after: int = 1,
        reason: str | None = None,
        count: int = 1,
    ) -> None:
        self._faults.inject_fault(fault_kind, retry_after=retry_after, reason=reason, count=count)

    def reset(self) -> None:
        """Resets in-memory storage and fault injection flags."""
        self.sent_messages.clear()
        self._faults.reset()
        self.simulate_401_on_next_call = False
        self.simulate_429_on_next_call = False
        self.simulate_503_on_next_call = False
        self.simulate_delivery_error_on_next_call = False
        self.simulate_401_on_next_send = False
        self.simulate_delivery_error_on_next_send = False

    async def send_email(
        self,
        message: EmailMessage,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        # Validate MIME & recipient syntax identically to GoogleGmailService before transport
        GoogleGmailService.build_mime_message(message)

        self._faults.record_request(
            "send_email",
            to_email=message.to_email,
            subject=message.subject,
        )
        await self._faults.run_before_response_hook("send_email")

        if (
            self.simulate_401_on_next_call
            or self.simulate_401_on_next_send
            or "simulate-401" in message.to_email
        ):
            self.simulate_401_on_next_call = False
            self.simulate_401_on_next_send = False
            raise ConnectorAuthExpiredError(
                "Simulated Google OAuth 401 Unauthorized / invalid_grant failure."
            )

        if self.simulate_429_on_next_call:
            self.simulate_429_on_next_call = False
            raise ConnectorRateLimitError(
                "Simulated Google Gmail 429 Too Many Requests.",
                retry_after=1,
            )

        if self.simulate_503_on_next_call:
            self.simulate_503_on_next_call = False
            raise ConnectorServiceUnavailableError(
                "Simulated Google Gmail 503 Service Unavailable.",
                request_sent=True,
            )

        if (
            self.simulate_delivery_error_on_next_call
            or self.simulate_delivery_error_on_next_send
            or "simulate-fail" in message.to_email
            or "simulate-bounce" in message.to_email
        ):
            self.simulate_delivery_error_on_next_call = False
            self.simulate_delivery_error_on_next_send = False
            raise GmailPermanentDeliveryError("550 5.1.1 Recipient address rejected: User unknown")

        self._faults.raise_if_injected(
            action="send_email",
            permanent_exc=GmailPermanentDeliveryError,
            not_found_exc=GmailPermanentDeliveryError,
        )

        msg_id = f"fake_msg_{uuid.uuid4().hex[:8]}"
        record = {
            "id": msg_id,
            "status": "SENT_FAKE",
            "to": message.to_email,
            "subject": message.subject,
            "body_text": message.body_text,
            "body_html": message.body_html,
            "sender": message.sender_email or get_owner_email(),
            "cc": message.cc,
            "bcc": message.bcc,
            "reply_to": message.reply_to,
            "headers": message.headers,
        }
        self.sent_messages.append(record)
        return {
            "message_id": msg_id,
            "status": "success",
            "fake": True,
            "details": record,
        }
