"""
Parametrized Fault-Injection Parity Matrix (P3-20):
Executes the identical fault matrix against every Fake adapter and every real Google
adapter backed by httpx.MockTransport, asserting identical exception types and
request_sent / quota_exhausted / benign-content semantics.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.integrations.base import CalendarEvent, EmailMessage, GmailPermanentDeliveryError
from app.integrations.fake.fake_calendar import FakeCalendarService
from app.integrations.fake.fake_drive import FakeDriveService
from app.integrations.fake.fake_gmail import FakeGmailService
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.integrations.google.calendar_client import GoogleCalendarService
from app.integrations.google.drive_client import GoogleDriveService
from app.integrations.google.gmail_client import GoogleGmailService
from app.integrations.google.sheets_client import GoogleSheetsService
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
)


def _mock_transport_for_fault(service: str, fault_kind: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if fault_kind == "401":
            return httpx.Response(401, json={"error": "invalid_grant"})
        if fault_kind == "429":
            return httpx.Response(429, headers={"Retry-After": "7"}, text="Rate limited")
        if fault_kind == "503":
            return httpx.Response(503, json={"error": {"message": "Backend unavailable"}})
        if fault_kind == "timeout_before_send":
            raise httpx.ConnectTimeout("TCP connect timed out", request=request)
        if fault_kind == "timeout_after_send":
            raise httpx.ReadTimeout("Socket read timed out", request=request)
        if fault_kind == "403_rate_limit":
            return httpx.Response(
                403,
                headers={"Retry-After": "4"},
                json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}},
            )
        if fault_kind == "403_quota":
            return httpx.Response(
                403,
                headers={"Retry-After": "60"},
                json={"error": {"errors": [{"reason": "quotaExceeded"}]}},
            )
        if fault_kind == "400":
            return httpx.Response(400, json={"error": {"message": "Malformed request"}})
        if fault_kind == "404":
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        if fault_kind == "content_contains_invalid_grant":
            if service == "drive":
                return httpx.Response(
                    200,
                    content=b"%PDF-1.4\nNote: invalid_grant must not trip tenant circuit breaker\n",
                )
            if service == "sheets":
                return httpx.Response(
                    200,
                    content=json.dumps(
                        {"values": [["EMP-IG", "invalid_grant benign cell value"]]}
                    ).encode("utf-8"),
                )
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler)


async def _invoke_service(service: str, client: Any) -> Any:
    if service == "gmail":
        return await client.send_email(
            EmailMessage(
                to_email="candidate1@globex-corp.example",
                subject="Parity Check",
                body_text="Parity body",
            ),
            access_token="tok",
        )
    if service == "calendar":
        t0 = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
        return await client.create_event(
            CalendarEvent(
                title="Parity Meeting",
                start_time=t0,
                end_time=t0 + timedelta(hours=1),
                event_id="abcd1234efgh5678ijkl9012mn",
            ),
            access_token="tok",
        )
    if service == "drive":
        return await client.download_file("file_parity_123", access_token="tok")
    if service == "sheets":
        return await client.read_range("sheet_parity_123", "Employees!A1:B2", access_token="tok")
    raise AssertionError(f"Unknown service: {service}")


def _make_fake(service: str) -> Any:
    if service == "gmail":
        return FakeGmailService()
    if service == "calendar":
        return FakeCalendarService()
    if service == "drive":
        return FakeDriveService()
    if service == "sheets":
        return FakeSheetsService()
    raise AssertionError(f"Unknown service: {service}")


def _make_real(service: str, fault_kind: str) -> Any:
    transport = _mock_transport_for_fault(service, fault_kind)
    if service == "gmail":
        return GoogleGmailService(transport=transport)
    if service == "calendar":
        return GoogleCalendarService(transport=transport)
    if service == "drive":
        return GoogleDriveService(transport=transport)
    if service == "sheets":
        return GoogleSheetsService(transport=transport)
    raise AssertionError(f"Unknown service: {service}")


FAULT_CASES = [
    ("401", ConnectorAuthExpiredError, None, None),
    ("429", ConnectorRateLimitError, 7, False),
    ("503", ConnectorServiceUnavailableError, None, None),
    ("timeout_before_send", ConnectorServiceUnavailableError, None, None),
    ("timeout_after_send", ConnectorTimeoutError, None, None),
    ("403_rate_limit", ConnectorRateLimitError, 4, False),
    ("403_quota", ConnectorRateLimitError, 60, True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["gmail", "calendar", "drive", "sheets"])
@pytest.mark.parametrize("fault_kind,expected_exc,expected_retry,expected_quota", FAULT_CASES)
async def test_fault_injection_parity_matrix(
    service: str,
    fault_kind: str,
    expected_exc: type[Exception],
    expected_retry: int | None,
    expected_quota: bool | None,
) -> None:
    fake = _make_fake(service)
    real = _make_real(service, fault_kind)

    retry_kw = expected_retry if expected_retry is not None else 1
    reason_kw = (
        "rateLimitExceeded"
        if fault_kind == "403_rate_limit"
        else ("quotaExceeded" if fault_kind == "403_quota" else None)
    )
    fake.inject_fault(fault_kind, retry_after=retry_kw, reason=reason_kw)

    with pytest.raises(expected_exc) as fake_exc_info:
        await _invoke_service(service, fake)
    with pytest.raises(expected_exc) as real_exc_info:
        await _invoke_service(service, real)

    fake_exc = fake_exc_info.value
    real_exc = real_exc_info.value
    assert type(fake_exc) is type(real_exc)

    if fault_kind == "timeout_before_send":
        assert getattr(fake_exc, "request_sent", None) is False
        assert getattr(real_exc, "request_sent", None) is False
    elif fault_kind in ("503", "timeout_after_send"):
        assert getattr(fake_exc, "request_sent", None) is True
        assert getattr(real_exc, "request_sent", None) is True

    if expected_retry is not None:
        assert getattr(fake_exc, "retry_after", None) == expected_retry
        assert getattr(real_exc, "retry_after", None) == expected_retry
    if expected_quota is not None:
        assert getattr(fake_exc, "quota_exhausted", None) is expected_quota
        assert getattr(real_exc, "quota_exhausted", None) is expected_quota


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "service,fault_kind,expected_exc",
    [
        ("gmail", "400", GmailPermanentDeliveryError),
        ("gmail", "404", GmailPermanentDeliveryError),
        ("calendar", "400", ConnectorError),
        ("calendar", "404", ValueError),
        ("drive", "400", ConnectorError),
        ("drive", "404", FileNotFoundError),
        ("sheets", "400", ConnectorError),
        ("sheets", "404", ConnectorError),
    ],
)
async def test_400_and_404_parity_matrix(
    service: str,
    fault_kind: str,
    expected_exc: type[Exception],
) -> None:
    fake = _make_fake(service)
    real = _make_real(service, fault_kind)
    fake.inject_fault(fault_kind)

    with pytest.raises(expected_exc) as fake_exc:
        await _invoke_service(service, fake)
    with pytest.raises(expected_exc) as real_exc:
        await _invoke_service(service, real)
    assert type(fake_exc.value) is type(real_exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["drive", "sheets"])
async def test_content_contains_invalid_grant_parity(service: str) -> None:
    fake = _make_fake(service)
    real = _make_real(service, "content_contains_invalid_grant")
    fake.inject_fault("content_contains_invalid_grant")

    fake_out = await _invoke_service(service, fake)
    real_out = await _invoke_service(service, real)
    assert fake_out == real_out
    assert "invalid_grant" in repr(fake_out)
