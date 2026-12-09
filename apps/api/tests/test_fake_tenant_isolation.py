"""
Paired Regression Tests for Per-Tenant FakeRegistry Isolation & Fail-Closed Guards (P3-20).
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import settings
from app.integrations.base import CalendarEvent, EmailMessage
from app.integrations.factory import (
    get_calendar_service,
    get_drive_service,
    get_email_service,
    get_sheets_service,
    reset_all_fakes,
)
from app.models.outbox import OutboxEvent
from app.services.connector_service import ConnectorAuthExpiredError
from app.services.outbox_publisher import FakeEventDispatcher


@pytest.fixture(autouse=True)
def _reset() -> None:
    reset_all_fakes()
    yield
    reset_all_fakes()


@pytest.mark.asyncio
async def test_tenants_a_and_b_share_zero_fake_state_across_all_4_services() -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    # 1. Email isolation + fault isolation
    gmail_a = get_email_service(tenant_a)
    gmail_b = get_email_service(tenant_b)
    assert gmail_a is not gmail_b
    gmail_a.inject_fault("401")
    with pytest.raises(ConnectorAuthExpiredError):
        await gmail_a.send_email(
            EmailMessage(
                to_email="candidate1@globex-corp.example",
                subject="Tenant A Only",
                body_text="Secret A",
            )
        )
    res_b = await gmail_b.send_email(
        EmailMessage(
            to_email="candidate2@acme-tech.example",
            subject="Tenant B Clean",
            body_text="Clean B",
        )
    )
    assert res_b["status"] == "success"
    assert len(gmail_a.sent_messages) == 0
    assert len(gmail_b.sent_messages) == 1

    # 2. Calendar isolation
    cal_a = get_calendar_service(tenant_a)
    cal_b = get_calendar_service(tenant_b)
    assert cal_a is not cal_b
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    await cal_a.create_event(
        CalendarEvent(title="Tenant A Event", start_time=t0, end_time=t0 + timedelta(hours=1))
    )
    assert len(cal_a.events) == 1
    assert len(cal_b.events) == 0

    # 3. Drive isolation
    drive_a = get_drive_service(tenant_a)
    drive_b = get_drive_service(tenant_b)
    assert drive_a is not drive_b
    uploaded_a = await drive_a.upload_file(
        name="tenant_a_cv.pdf",
        content=b"%PDF-1.4 A",
        mime_type="application/pdf",
    )
    assert len(await drive_a.list_files()) == 1
    assert len(await drive_b.list_files()) == 0
    with pytest.raises(FileNotFoundError):
        await drive_b.download_file(uploaded_a.file_id)

    # 4. Sheets isolation
    sheets_a = get_sheets_service(tenant_a)
    sheets_b = get_sheets_service(tenant_b)
    assert sheets_a is not sheets_b
    await sheets_a.append_rows(
        "fake_sheet_employee_directory",
        "Employees!A1:F",
        [["EMP-TENANT-A", "Alice A", "alice@acme-tech.example", "Eng", "Dev", "Active"]],
    )
    rows_a = await sheets_a.read_range("fake_sheet_employee_directory", "Employees!A1:F50")
    rows_b = await sheets_b.read_range("fake_sheet_employee_directory", "Employees!A1:F50")
    assert any("EMP-TENANT-A" in r for r in rows_a)
    assert not any("EMP-TENANT-A" in r for r in rows_b)

    # 5. FakeEventDispatcher per-tenant fake email isolation
    dispatcher = FakeEventDispatcher()
    ev_a = OutboxEvent(
        id=uuid.uuid4(),
        tenant_id=tenant_a,
        event_type="approval.created",
        event_payload={"approval_type": "leave", "approver_email": "owner@acme-tech.example"},
    )
    ev_b = OutboxEvent(
        id=uuid.uuid4(),
        tenant_id=tenant_b,
        event_type="approval.created",
        event_payload={"approval_type": "leave", "approver_email": "owner@globex-corp.example"},
    )
    await dispatcher.dispatch(ev_a)
    await dispatcher.dispatch(ev_b)
    assert len(dispatcher.get_email_service(tenant_a).sent_messages) == 1
    assert len(dispatcher.get_email_service(tenant_b).sent_messages) == 1
    assert (
        dispatcher.get_email_service(tenant_a).sent_messages[0]["to"] == "owner@acme-tech.example"
    )
    assert (
        dispatcher.get_email_service(tenant_b).sent_messages[0]["to"] == "owner@globex-corp.example"
    )


@pytest.mark.parametrize("bad_tenant", [None, "", "   "])
def test_factory_fails_closed_without_tenant_id_in_fake_mode(bad_tenant: str | None) -> None:
    assert settings.USE_FAKE_INTEGRATIONS is True
    for getter in (
        get_email_service,
        get_calendar_service,
        get_drive_service,
        get_sheets_service,
    ):
        with pytest.raises(ValueError, match="tenant_id is required"):
            getter(bad_tenant)
