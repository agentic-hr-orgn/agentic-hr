"""
Paired Regression & Adversarial Tests for Calendar Idempotency, Optional Meet Links,
Tenant Timezone Resolution, and Non-Primary calendar_id (P2-21, P3-16).
"""

import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.integrations.base import CalendarEvent, CalendarEventUpdate
from app.integrations.factory import reset_all_fakes
from app.integrations.google.calendar_client import (
    GoogleCalendarService,
    derive_google_calendar_event_id,
)
from app.mcp import MCPExecutionContext, create_calendar_event_tool, mcp_execution_context
from app.mcp.exceptions import MCPInvalidArgumentError
from app.models.onboarding_state import OnboardingState
from app.models.tenant import set_tenant_context
from app.services.calendar_service import CalendarSchedulingService
from app.services.connector_service import ConnectorService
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
            account_email=f"cal-idemp-{uuid.uuid4().hex[:8]}@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.cal_idemp",
            refresh_token="1//cal_idemp",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()
        return cred.id


@pytest.mark.asyncio
async def test_deterministic_26_char_event_id_and_request_id_and_409_recovery(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    cred_id = await _seed_google_cred(t_id, actor_id)

    key = f"cal-det-{uuid.uuid4().hex[:8]}"
    id1 = derive_google_calendar_event_id(t_id, key)
    id2 = derive_google_calendar_event_id(t_id, key)
    assert id1 == id2
    assert len(id1) == 26
    assert re.fullmatch(r"[a-v0-9]{26}", id1) is not None

    # Verify omitted idempotency_key still uses one stable 26-char event_id across wrapper retries
    captured_requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured_requests.append((request.method, str(request.url), body))
        if request.method == "POST" and len(captured_requests) == 1:
            return httpx.Response(503, json={"error": {"message": "Transient 503"}})
        if request.method == "POST":
            return httpx.Response(409, json={"error": {"message": "Duplicate event id"}})
        if request.method == "GET":
            sent_id = captured_requests[0][2]["id"]
            return httpx.Response(
                200,
                json={
                    "id": sent_id,
                    "status": "confirmed",
                    "hangoutLink": "https://meet.google.com/abc-defg-hij",
                },
            )
        return httpx.Response(404)

    real_cal = GoogleCalendarService(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        "app.services.calendar_service.get_calendar_service", lambda _tid=None: real_cal
    )

    start_dt = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    end_dt = start_dt + timedelta(hours=1)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        record = await CalendarSchedulingService.create_event(
            session=session,
            tenant_id=t_id,
            credential_id=cred_id,
            title="409 Recovery Interview",
            start_time=start_dt,
            end_time=end_dt,
            attendees=["candidate1@globex-corp.example"],
            idempotency_key=None,
            actor_id=actor_id,
        )

    assert len(captured_requests) == 3  # POST(503) -> POST(409) -> GET(200)
    post1_body = captured_requests[0][2]
    post2_body = captured_requests[1][2]
    assert post1_body is not None and post2_body is not None
    assert post1_body["id"] == post2_body["id"]
    assert re.fullmatch(r"[a-v0-9]{26}", post1_body["id"])
    assert (
        post1_body["conferenceData"]["createRequest"]["requestId"]
        == post2_body["conferenceData"]["createRequest"]["requestId"]
        == post1_body["id"]
    )
    assert f"/events/{post1_body['id']}" in captured_requests[2][1]
    assert record.google_event_id == post1_body["id"]
    assert record.hangout_link == "https://meet.google.com/abc-defg-hij"


@pytest.mark.asyncio
async def test_add_meet_link_false_omits_conference_data_and_meet_location() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "evt_no_meet_1", "status": "confirmed"})

    cal = GoogleCalendarService(transport=httpx.MockTransport(handler))
    t0 = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    ev = CalendarEvent(
        title="Leave Out Of Office",
        start_time=t0,
        end_time=t0 + timedelta(hours=8),
        add_meet_link=False,
    )
    res = await cal.create_event(ev, access_token="tok")

    assert len(captured) == 1
    req = captured[0]
    assert "conferenceDataVersion" not in req.url.params
    body = json.loads(req.content.decode("utf-8"))
    assert "conferenceData" not in body
    assert "location" not in body
    assert res["hangout_link"] is None


@pytest.mark.asyncio
async def test_resolve_tenant_timezone_valid_invalid_and_default(
    isolation_context: MultiTenantTestContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_b.tenant_id)
    actor_id = uuid.UUID(ctx.company_b.owner.user_id)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        await session.execute(delete(OnboardingState).where(OnboardingState.tenant_id == t_id))
        await session.commit()

    # 1. Missing onboarding_state -> default Asia/Karachi
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        assert (
            await CalendarSchedulingService.resolve_tenant_timezone(session, t_id) == "Asia/Karachi"
        )

        # 2. Valid stored timezone -> Asia/Dubai
        session.add(
            OnboardingState(
                tenant_id=t_id,
                current_step=2,
                completed_steps=[1],
                structure_config={"timezone": "Asia/Dubai"},
            )
        )
        await session.commit()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        assert (
            await CalendarSchedulingService.resolve_tenant_timezone(session, t_id) == "Asia/Dubai"
        )

        # 3. Invalid stored timezone -> falls back to Asia/Karachi and logs warning with tenant_id only
        row = (
            await session.execute(select(OnboardingState).where(OnboardingState.tenant_id == t_id))
        ).scalar_one()
        row.structure_config = {"timezone": "Mars/Olympus_Mons"}
        await session.commit()

    caplog.set_level(logging.WARNING, logger="agentic_hr.services.calendar")
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        resolved = await CalendarSchedulingService.resolve_tenant_timezone(session, t_id)
        assert resolved == "Asia/Karachi"
    assert any(str(t_id) in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_update_and_cancel_honor_non_primary_calendar_id_and_mcp_rejects_bad_tz(
    isolation_context: MultiTenantTestContext,
) -> None:
    urls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append((request.method, str(request.url)))
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": "evt_team_1", "status": "confirmed"})

    cal = GoogleCalendarService(transport=httpx.MockTransport(handler))
    await cal.update_event(
        "evt_team_1",
        CalendarEventUpdate(title="Updated Team Slot"),
        calendar_id="team+hr@acme-tech.example",
        access_token="tok",
    )
    deleted = await cal.cancel_event(
        "evt_team_1",
        calendar_id="team+hr@acme-tech.example",
        access_token="tok",
    )
    assert deleted is True
    assert "/calendars/team%2Bhr%40acme-tech.example/events/evt_team_1" in urls[0][1]
    assert "/calendars/team%2Bhr%40acme-tech.example/events/evt_team_1" in urls[1][1]

    # Invalid MCP timezone maps cleanly to MCPInvalidArgumentError
    ctx = isolation_context
    mcp_ctx = MCPExecutionContext(
        tenant_id=uuid.UUID(ctx.company_a.tenant_id),
        user_id=uuid.UUID(ctx.company_a.owner.user_id),
        role="owner",
    )
    with mcp_execution_context(mcp_ctx), pytest.raises(MCPInvalidArgumentError, match="timezone"):
        await create_calendar_event_tool(
            title="Invalid TZ Meeting",
            start_time="2026-12-20T10:00:00",
            end_time="2026-12-20T11:00:00",
            timezone="Mars/Base",
        )
