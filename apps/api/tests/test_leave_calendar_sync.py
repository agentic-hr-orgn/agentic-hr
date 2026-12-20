"""
Paired Regression & Adversarial Tests for Outbox-Driven Leave Calendar Sync,
All-Day Spans, Cancellation Cleanup, Retry Endpoint, and Adapter Parity
(P2-10, P3-10, P2-42).
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.clerk import register_test_signing_key
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.integrations.base import CalendarEvent
from app.integrations.factory import get_calendar_service, reset_all_fakes
from app.integrations.fake.fake_calendar import FakeCalendarService
from app.integrations.google.calendar_client import GoogleCalendarService
from app.models.audit_log import AuditLog
from app.models.leave import LeaveRequest
from app.models.outbox import OutboxEvent
from app.models.tenant import set_tenant_context
from app.schemas.leave import LeaveRequestCreateRequest
from app.services.leave_calendar_spans import Span, group_working_dates_into_spans
from app.services.leave_policy_engine import compute_working_dates
from app.services.leave_service import LeaveService
from app.services.outbox_dispatcher import build_production_outbox_router
from app.services.outbox_publisher import OutboxPublisherWorker
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
)
from tests.test_stage6_leave_workflow_and_concurrency import (
    _reset_globex_leave_state,
    _teardown_globex_leave,
)


@pytest_asyncio.fixture(autouse=True)
async def _preserve_globex_calendar_sync_state(isolation_context: MultiTenantTestContext):
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    reset_all_fakes()
    yield
    reset_all_fakes()
    await _teardown_globex_leave(isolation_context.company_b.tenant_id)


def _employee_ctx(globex) -> AuthenticatedUserContext:
    return AuthenticatedUserContext(
        tenant_id=globex.tenant_id,
        clerk_org_id=globex.clerk_org_id,
        tenant_name=globex.name,
        user_id=globex.employee.user_id,
        clerk_user_id=globex.employee.clerk_user_id,
        email=globex.employee.email,
        role="employee",
        is_hr_head=False,
        is_payroll_admin=False,
    )


async def _submit_and_approve(
    globex,
    *,
    start_d: date,
    end_d: date,
    as_of_d: date,
    is_half_day: bool = False,
    half_day_period: str | None = None,
    with_connector: bool = True,
) -> uuid.UUID:
    await _reset_globex_leave_state(
        tenant_id=globex.tenant_id,
        employee_user_id=globex.employee.user_id,
        manager_user_id=globex.manager.user_id,
        owner_user_id=globex.owner.user_id,
        with_connector=with_connector,
    )
    emp_ctx = _employee_ctx(globex)
    period_lit = (
        "morning"
        if half_day_period == "morning"
        else ("afternoon" if half_day_period == "afternoon" else None)
    )
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
        req = await LeaveService.submit_leave_request(
            db,
            emp_ctx,
            LeaveRequestCreateRequest(
                leave_type_code="annual",
                start_date=start_d,
                end_date=end_d,
                is_half_day=is_half_day,
                half_day_period=period_lit,
                reason="Calendar sync regression test",
                as_of_date=as_of_d,
                start_workflow=False,
            ),
        )
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.manager.clerk_user_id)
        await LeaveService.approve_leave_request(
            db,
            tenant_id=uuid.UUID(globex.tenant_id),
            request_id=req.id,
            decided_by=globex.manager.user_id,
            clerk_user_id=globex.manager.clerk_user_id,
        )
    return req.id


@pytest.mark.asyncio
async def test_01_approval_enqueues_atomic_zero_pii_outbox_and_syncs_all_day_spans(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. Approving Mon-Fri + next Mon enqueues ONE `calendar.event.requested` row with ZERO PII
       (rollback removes both approval and outbox row).
    2. Draining via OutboxEventRouter creates TWO all-day events (`add_meet_link=False`,
       exclusive end dates, tenant timezone) and never duplicates on replay.
    """
    globex = isolation_context.company_b
    # Mon 2026-07-13 to Mon 2026-07-20 across Sat/Sun weekend -> 6 working days, 2 spans
    req_id = await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 13),
        end_d=date(2026, 7, 20),
        as_of_d=date(2026, 7, 1),
        with_connector=True,
    )

    # Verify zero PII in outbox payload and `pending` calendar_sync before drain
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        ev = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == uuid.UUID(globex.tenant_id),
                    OutboxEvent.event_type == "calendar.event.requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(req_id),
                )
            )
        ).scalar_one()
        assert set(ev.event_payload.keys()) == {"leave_request_id", "spans"}
        assert "Globex Employee" not in str(ev.event_payload)
        assert "emp.s6" not in str(ev.event_payload)
        assert ev.event_payload["spans"] == [
            {"start_date": "2026-07-13", "end_date": "2026-07-17", "half_day": False},
            {"start_date": "2026-07-20", "end_date": "2026-07-20", "half_day": False},
        ]

    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    before_drain = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert before_drain[0]["calendar_sync"] == "pending"
    assert before_drain[0]["calendar_event_ids"] == []

    # Drain via production router
    router = build_production_outbox_router()
    worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=uuid.UUID(globex.tenant_id),
        batch_size=10,
        dispatcher=router.dispatch,
    )
    processed = await worker.run_once()
    assert processed >= 2  # leave.approved + calendar.event.requested

    cal_svc = get_calendar_service(globex.tenant_id)
    assert len(cal_svc.events) == 2
    assert cal_svc.events[0]["all_day"] is True
    assert cal_svc.events[0]["add_meet_link"] is False
    assert cal_svc.events[0]["start_payload"] == {"date": "2026-07-13"}
    assert cal_svc.events[0]["end_payload"] == {"date": "2026-07-18"}
    assert cal_svc.events[1]["start_payload"] == {"date": "2026-07-20"}
    assert cal_svc.events[1]["end_payload"] == {"date": "2026-07-21"}

    after_drain = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert after_drain[0]["calendar_sync"] == "synced"
    assert len(after_drain[0]["calendar_event_ids"]) == 2
    assert after_drain[0]["calendar_event_id"] == after_drain[0]["calendar_event_ids"][0]

    # Replay dispatch -> zero duplicate calendar events
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        ev_re = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == uuid.UUID(globex.tenant_id),
                    OutboxEvent.event_type == "calendar.event.requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(req_id),
                )
            )
        ).scalar_one()
    await router.dispatch(ev_re)
    assert len(cal_svc.events) == 2

    # Rollback atomicity: rolling back approval leaves zero calendar.event.requested rows
    await _reset_globex_leave_state(
        tenant_id=globex.tenant_id,
        employee_user_id=globex.employee.user_id,
        manager_user_id=globex.manager.user_id,
        owner_user_id=globex.owner.user_id,
        with_connector=True,
    )
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
        req_rb = await LeaveService.submit_leave_request(
            db,
            _employee_ctx(globex),
            LeaveRequestCreateRequest(
                leave_type_code="annual",
                start_date=date(2026, 7, 22),
                end_date=date(2026, 7, 22),
                reason="Rollback test",
                as_of_date=date(2026, 7, 1),
                start_workflow=False,
            ),
        )
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.manager.clerk_user_id)
        lr = (
            await db.execute(select(LeaveRequest).where(LeaveRequest.id == req_rb.id))
        ).scalar_one()
        await LeaveService.approve_leave_request_phase1_in_tx(
            db,
            tenant_id=uuid.UUID(globex.tenant_id),
            leave_req=lr,
            decided_by=globex.manager.user_id,
        )
        await db.rollback()
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        cnt = await conn.fetchval(
            "SELECT count(*) FROM public.outbox_events WHERE tenant_id = $1::uuid AND event_type = 'calendar.event.requested' AND event_payload->>'leave_request_id' = $2;",
            globex.tenant_id,
            str(req_rb.id),
        )
        assert cnt == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_02_transient_retry_permanent_failure_hr_retry_and_no_connector(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. Transient 503 retries with backoff and succeeds; approval remains 'approved'.
    2. Permanent failure sets `calendar_sync == 'failed'`; HR retry endpoint returns 200
       for Owner/HR Head (403 for employee) and succeeds on next drain.
    3. Tenant without Calendar connector sets `calendar_sync == 'not_applicable'`.
    """
    globex = isolation_context.company_b
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}

    req_id = await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 6),
        end_d=date(2026, 7, 7),
        as_of_d=date(2026, 6, 1),
        with_connector=True,
    )

    router = build_production_outbox_router()
    cal_svc = get_calendar_service(globex.tenant_id)
    # 5 faults: execute_connector_call absorbs 4 attempts (initial + 3 retries), 5th triggers
    # OutboxPublisherWorker transient retry!
    cal_svc.inject_fault("503", count=5)

    worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=uuid.UUID(globex.tenant_id),
        batch_size=10,
        dispatcher=router.dispatch,
        max_attempts=3,
        base_backoff_seconds=1.0,
    )
    await worker.run_once()

    # After attempt 1 transient failure, status stays pending with next_attempt_at > now
    mid = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert mid[0]["id"] == str(req_id)
    assert mid[0]["status"] == "approved"
    assert mid[0]["calendar_sync"] == "pending"

    # Fast-forward next_attempt_at -> attempt 2 succeeds
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.outbox_events SET next_attempt_at = NOW() - INTERVAL '5 seconds' "
            "WHERE tenant_id = $1::uuid AND event_type = 'calendar.event.requested';",
            globex.tenant_id,
        )
    finally:
        await conn.close()

    await worker.run_once()
    done = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert done[0]["calendar_sync"] == "synced"
    assert len(done[0]["calendar_event_ids"]) == 1

    # Permanent failure + HR retry endpoint
    req_perm = await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 13),
        end_d=date(2026, 7, 14),
        as_of_d=date(2026, 7, 1),
        with_connector=True,
    )
    cal_svc_perm = get_calendar_service(globex.tenant_id)
    cal_svc_perm.inject_fault("400", count=1)

    worker2 = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=uuid.UUID(globex.tenant_id),
        batch_size=10,
        dispatcher=router.dispatch,
    )
    await worker2.run_once()

    failed_list = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert failed_list[0]["status"] == "approved"
    assert failed_list[0]["calendar_sync"] == "failed"

    forb = await async_client.post(
        f"/api/v1/leave/requests/{req_perm}/calendar/retry",
        headers=emp_headers,
    )
    assert forb.status_code == 403

    retried = await async_client.post(
        f"/api/v1/leave/requests/{req_perm}/calendar/retry",
        headers=owner_headers,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["calendar_sync"] == "pending"

    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        retry_audit = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == uuid.UUID(globex.tenant_id),
                    AuditLog.action == "leave.calendar_retry_requested",
                    AuditLog.target_id == str(req_perm),
                )
            )
        ).scalar_one_or_none()
        assert retry_audit is not None

    await worker2.run_once()
    healed = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert healed[0]["calendar_sync"] == "synced"
    assert len(healed[0]["calendar_event_ids"]) == 1

    # No Google Calendar connector -> `not_applicable`
    await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 20),
        end_d=date(2026, 7, 21),
        as_of_d=date(2026, 7, 1),
        with_connector=False,
    )
    await worker2.run_once()
    no_conn = (await async_client.get("/api/v1/leave/requests/me", headers=emp_headers)).json()
    assert no_conn[0]["status"] == "approved"
    assert no_conn[0]["calendar_sync"] == "not_applicable"
    assert no_conn[0]["calendar_event_ids"] == []


@pytest.mark.asyncio
async def test_03_cancel_approved_leave_removes_events_idempotently_and_cancels_before_sync(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. Cancelling an approved multi-span leave enqueues `calendar.event.cancel_requested`,
       removes all Calendar events (treating 404 & 410 as idempotent success), and clears IDs.
    2. Cancelling before sync marks `calendar.event.requested` as `cancelled_before_sync` and
       creates zero Calendar events.
    """
    globex = isolation_context.company_b
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}

    # Case A: Synced first (2 spans), then cancelled (with 410 on 1st span, 404 on 2nd span)
    req_a = await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 13),
        end_d=date(2026, 7, 20),
        as_of_d=date(2026, 7, 1),
        with_connector=True,
    )
    router = build_production_outbox_router()
    worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=uuid.UUID(globex.tenant_id),
        batch_size=10,
        dispatcher=router.dispatch,
    )
    await worker.run_once()
    cal_svc = get_calendar_service(globex.tenant_id)
    assert len(cal_svc.events) == 2

    cancel_resp = await async_client.post(
        f"/api/v1/leave/requests/{req_a}/cancel",
        headers=emp_headers,
        json={"reason": "Trip postponed"},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # Inject 410 then 404 on cancel_event to prove both treat deletion as idempotent success
    cal_svc.inject_fault("410", count=1)
    cal_svc.inject_fault("404", count=1)
    await worker.run_once()

    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        lr = (await db.execute(select(LeaveRequest).where(LeaveRequest.id == req_a))).scalar_one()
        assert lr.calendar_event_ids == []
        assert lr.calendar_event_id is None
        cancel_ev = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == uuid.UUID(globex.tenant_id),
                    OutboxEvent.event_type == "calendar.event.cancel_requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(req_a),
                )
            )
        ).scalar_one()
        assert cancel_ev.status == "published"

    # Case B: Cancel before sync -> marks pending create as `cancelled_before_sync`
    reset_all_fakes()
    req_b = await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 22),
        end_d=date(2026, 7, 23),
        as_of_d=date(2026, 7, 1),
        with_connector=True,
    )
    cancel_b = await async_client.post(
        f"/api/v1/leave/requests/{req_b}/cancel",
        headers=emp_headers,
        json={"reason": "Cancelled before outbox worker ran"},
    )
    assert cancel_b.status_code == 200

    # Force `calendar.event.cancel_requested` to run BEFORE `calendar.event.requested`
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        cancel_ev_b = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == uuid.UUID(globex.tenant_id),
                    OutboxEvent.event_type == "calendar.event.cancel_requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(req_b),
                )
            )
        ).scalar_one()
    await router.dispatch(cancel_ev_b)
    await worker.run_once()

    cal_svc_b = get_calendar_service(globex.tenant_id)
    assert len(cal_svc_b.events) == 0

    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id)
        create_ev_b = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == uuid.UUID(globex.tenant_id),
                    OutboxEvent.event_type == "calendar.event.requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(req_b),
                )
            )
        ).scalar_one()
        assert create_ev_b.status == "published"
        assert create_ev_b.last_error == "cancelled_before_sync"


@pytest.mark.asyncio
async def test_04_span_grouping_matrix_half_day_dst_and_real_vs_fake_parity(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    1. Pure span matrix: single day, Fri-Mon, holiday split, month/year boundary, 60-day range.
    2. Half-day timed event (09:00-13:00 / 13:00-17:00, all_day=False, add_meet_link=False).
    3. Asia/Karachi & DST timezone (`America/New_York` spring-forward).
    4. Fake vs Real `GoogleCalendarService` (`MockTransport`) emit identical all-day payloads.
    """
    # 1. Pure span matrix
    assert group_working_dates_into_spans([]) == []
    assert group_working_dates_into_spans([date(2026, 7, 13)]) == [
        Span(date(2026, 7, 13), date(2026, 7, 13))
    ]
    # Fri Jul 17 + Mon Jul 20
    fri_mon = compute_working_dates(date(2026, 7, 17), date(2026, 7, 20))
    assert group_working_dates_into_spans(fri_mon) == [
        Span(date(2026, 7, 17), date(2026, 7, 17)),
        Span(date(2026, 7, 20), date(2026, 7, 20)),
    ]
    # Holiday split: Aug 13..17 with Aug 14 holiday
    hol_dates = compute_working_dates(
        date(2026, 8, 13), date(2026, 8, 17), holidays=[date(2026, 8, 14)]
    )
    assert group_working_dates_into_spans(hol_dates) == [
        Span(date(2026, 8, 13), date(2026, 8, 13)),
        Span(date(2026, 8, 17), date(2026, 8, 17)),
    ]
    # Month / year boundary: Wed Dec 30 2026 .. Mon Jan 4 2027 (Jan 1 holiday -> splits Dec 30-31, Jan 4)
    ny_dates = compute_working_dates(
        date(2026, 12, 30), date(2027, 1, 4), holidays=[date(2027, 1, 1)]
    )
    assert group_working_dates_into_spans(ny_dates) == [
        Span(date(2026, 12, 30), date(2026, 12, 31)),
        Span(date(2027, 1, 4), date(2027, 1, 4)),
    ]
    # 60-day range -> ~9 weekly spans
    sixty_days = compute_working_dates(date(2026, 7, 1), date(2026, 8, 29))
    sixty_spans = group_working_dates_into_spans(sixty_days)
    assert len(sixty_spans) >= 8
    assert sum((s.end_date - s.start_date).days + 1 for s in sixty_spans) == len(sixty_days)

    # 2. Half-day timed event via outbox handler
    globex = isolation_context.company_b
    await _submit_and_approve(
        globex,
        start_d=date(2026, 7, 15),
        end_d=date(2026, 7, 15),
        as_of_d=date(2026, 7, 1),
        is_half_day=True,
        half_day_period="afternoon",
        with_connector=True,
    )
    router = build_production_outbox_router()
    worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        tenant_id=uuid.UUID(globex.tenant_id),
        batch_size=10,
        dispatcher=router.dispatch,
    )
    await worker.run_once()
    cal_svc = get_calendar_service(globex.tenant_id)
    assert len(cal_svc.events) == 1
    hd_ev = cal_svc.events[0]
    assert hd_ev["all_day"] is False
    assert hd_ev["add_meet_link"] is False
    assert hd_ev["start"].startswith("2026-07-15T13:00:00+05:00")
    assert hd_ev["end"].startswith("2026-07-15T17:00:00+05:00")

    # 3. DST timezone (`America/New_York` across March 2026 spring-forward)
    reset_all_fakes()
    await _reset_globex_leave_state(
        tenant_id=globex.tenant_id,
        employee_user_id=globex.employee.user_id,
        manager_user_id=globex.manager.user_id,
        owner_user_id=globex.owner.user_id,
        with_connector=True,
    )
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.work_week SET timezone = 'America/New_York' WHERE tenant_id = $1::uuid;",
            globex.tenant_id,
        )
    finally:
        await conn.close()
    emp_ctx = _employee_ctx(globex)
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
        req_dst = await LeaveService.submit_leave_request(
            db,
            emp_ctx,
            LeaveRequestCreateRequest(
                leave_type_code="annual",
                start_date=date(2026, 3, 6),
                end_date=date(2026, 3, 9),  # Fri Mar 6 -> Mon Mar 9 across DST Sunday Mar 8
                reason="DST boundary",
                as_of_date=date(2026, 2, 1),
                start_workflow=False,
            ),
        )
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, globex.tenant_id, globex.manager.clerk_user_id)
        await LeaveService.approve_leave_request(
            db,
            tenant_id=uuid.UUID(globex.tenant_id),
            request_id=req_dst.id,
            decided_by=globex.manager.user_id,
            clerk_user_id=globex.manager.clerk_user_id,
        )
    await worker.run_once()
    cal_dst = get_calendar_service(globex.tenant_id)
    assert len(cal_dst.events) == 2
    assert cal_dst.events[0]["timezone"] == "America/New_York"
    assert cal_dst.events[0]["start_payload"] == {"date": "2026-03-06"}
    assert cal_dst.events[0]["end_payload"] == {"date": "2026-03-07"}
    assert cal_dst.events[1]["start_payload"] == {"date": "2026-03-09"}
    assert cal_dst.events[1]["end_payload"] == {"date": "2026-03-10"}

    # 4. Real vs Fake `GoogleCalendarService` all-day payload parity
    captured_bodies: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(200, json={"id": body["id"], "status": "confirmed"})

    real_cal = GoogleCalendarService(transport=httpx.MockTransport(_handler))
    fake_cal = FakeCalendarService()
    tz_pkt = ZoneInfo("Asia/Karachi")
    evt = CalendarEvent(
        title="Leave: Parity Check",
        start_time=datetime.combine(date(2026, 7, 13), time(0, 0), tzinfo=tz_pkt),
        end_time=datetime.combine(date(2026, 7, 17), time(17, 0), tzinfo=tz_pkt),
        event_id="abcd1234efgh5678ijkl9012mn",
        timezone="Asia/Karachi",
        add_meet_link=False,
        all_day=True,
    )
    await real_cal.create_event(evt, access_token="tok")
    fake_res = await fake_cal.create_event(evt)

    assert len(captured_bodies) == 1
    real_body = captured_bodies[0]
    assert real_body["start"] == {"date": "2026-07-13"}
    assert real_body["end"] == {"date": "2026-07-18"}
    assert "conferenceData" not in real_body
    assert fake_res["details"]["start_payload"] == real_body["start"]
    assert fake_res["details"]["end_payload"] == real_body["end"]
    assert fake_res["details"]["all_day"] is True
    assert fake_res["details"]["add_meet_link"] is False
