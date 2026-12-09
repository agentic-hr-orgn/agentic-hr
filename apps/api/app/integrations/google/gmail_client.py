import base64
from email.errors import HeaderParseError
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

import httpx

from app.core.email_validation import (
    normalize_single_email,
    validate_mime_header_name,
    validate_mime_header_text,
)
from app.integrations.base import (
    EmailMessage,
    EmailService,
    GmailPermanentDeliveryError,
)
from app.integrations.google._http import classify_google_response, execute_google_http
from app.services.connector_service import ConnectorAuthExpiredError


class GoogleGmailService(EmailService):
    """
    Real Google Gmail service client.
    Enforces ADR 006 & docs/oauth-scopes.md:
    Scope: https://www.googleapis.com/auth/gmail.send ONLY.
    Never requests or allows gmail.readonly or gmail.modify.
    """

    ALLOWED_SCOPE = "https://www.googleapis.com/auth/gmail.send"

    def __init__(
        self,
        credentials: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.credentials = credentials
        self.transport = transport

    @staticmethod
    def build_mime_message(message: EmailMessage) -> MIMEMultipart:
        """
        Constructs an RFC 2822 multipart/alternative MIME message
        containing both text/plain and text/html representations.
        Validates all recipients, sender, reply-to, and headers strictly before serializing.
        """
        try:
            to_email = normalize_single_email(message.to_email, field_name="to_email")
            sender_email = (
                normalize_single_email(message.sender_email, field_name="sender_email")
                if message.sender_email
                else None
            )
            cc_list = [normalize_single_email(addr, field_name="cc") for addr in message.cc]
            bcc_list = [normalize_single_email(addr, field_name="bcc") for addr in message.bcc]
            reply_to = (
                normalize_single_email(message.reply_to, field_name="reply_to")
                if message.reply_to
                else None
            )
            subject = validate_mime_header_text(message.subject, field_name="subject")

            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            if sender_email:
                msg["From"] = sender_email
            msg["To"] = to_email
            if cc_list:
                msg["Cc"] = ", ".join(cc_list)
            if bcc_list:
                msg["Bcc"] = ", ".join(bcc_list)
            if reply_to:
                msg["Reply-To"] = reply_to
            for header_name, header_value in message.headers.items():
                clean_name = validate_mime_header_name(header_name)
                clean_val = validate_mime_header_text(
                    header_value, field_name=f"header[{clean_name}]"
                )
                msg[clean_name] = clean_val

            # Always attach plain text part first
            part_text = MIMEText(message.body_text, "plain", "utf-8")
            msg.attach(part_text)

            # Attach HTML part as alternative if provided
            if message.body_html:
                part_html = MIMEText(message.body_html, "html", "utf-8")
                msg.attach(part_html)

            # Eagerly validate header folding/serialization so HeaderParseError never escapes lazily
            msg.as_bytes()
            return msg
        except (HeaderParseError, TypeError, ValueError, UnicodeError) as exc:
            detail = str(exc).replace("\r", " ").replace("\n", " ")[:240]
            raise GmailPermanentDeliveryError(
                f"Invalid MIME message headers or addresses -- {detail}"
            ) from exc

    @staticmethod
    def encode_message_raw(mime_msg: MIMEMultipart) -> str:
        """Base64URL-encodes RFC 2822 MIME message for Google Gmail API."""
        try:
            raw_bytes = mime_msg.as_bytes()
        except (HeaderParseError, TypeError, ValueError, UnicodeError) as exc:
            detail = str(exc).replace("\r", " ").replace("\n", " ")[:240]
            raise GmailPermanentDeliveryError(
                f"Failed to serialize MIME message -- {detail}"
            ) from exc
        return base64.urlsafe_b64encode(raw_bytes).decode("ascii")

    async def send_email(
        self,
        message: EmailMessage,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        token = access_token or (
            self.credentials.token if hasattr(self.credentials, "token") else None
        )
        if not token:
            raise ConnectorAuthExpiredError(
                "Missing or expired Google OAuth access token. Reauthorization required."
            )

        mime_msg = self.build_mime_message(message)
        raw_encoded = self.encode_message_raw(mime_msg)

        url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        body = {"raw": raw_encoded}

        async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "POST",
                url,
                service="Gmail",
                action="send_email",
                headers=headers,
                json=body,
            )
            classify_google_response(
                resp,
                service="Gmail",
                action="send_email",
                not_found_exc=GmailPermanentDeliveryError,
                permanent_exc=GmailPermanentDeliveryError,
            )
            data = resp.json()
            return {
                "message_id": data.get("id"),
                "thread_id": data.get("threadId"),
                "status": "success",
                "fake": False,
                "details": data,
            }
