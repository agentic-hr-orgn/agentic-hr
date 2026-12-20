"""
Paired Regression Tests for Stuck-Leave Sweeper & Reservation Drift Detection (P2-19).

Verifies:
1. Overdue pending request (`> expiry_hours + LEAVE_SWEEPER_GRACE_HOURS`) expires once
   and re-run is idempotent.
2. In-window pending request with missing (`NOT_FOUND`) or closed workflow is restarted
   with remaining timers; graceful skip when Temporal is unreachable.
3. Reservation drift (`leave_balances.reserved_days` vs `SUM(working_days)` of
   `('pending', 'pending_hr_exception')` requests) is REPORT ONLY: emits
   `leave.reservation_drift_detected` audit + Owner/HR Head notification (IDs & counts only)
   and NEVER mutates `reserved_days`.
4. Suspended tenant mid-run is skipped cleanly.
5. Forced RLS cross-tenant isolation.
6. `ensure_stuck_leave_sweeper_schedule` registers 15-min `SKIP` schedule idempotently and
   honors `LEAVE_SWEEPER_ENABLED=False`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from temporalio.client import (
    Schedule,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    ScheduleUpdateInput,
    WorkflowExecutionStatus,
)
from temporalio.service import RPCError, RPCStatusCode

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.services.leave_service import LeaveService
from app.worker import (
    STUCK_LEAVE_SWEEPER_INTERVAL,
    STUCK_LEAVE_SWEEPER_SCHEDULE_ID,
    ensure_stuck_leave_sweeper_schedule,
)
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


async def _cleanup_tenant_leave(conn: asyncpg.Connection, tenant_id: str) -> None:
    for tbl in (
        "notifications",
        "sent_messages",
        "idempotency_keys",
        "outbox_events",
        "leave_requests",
        "leave_ledger",
        "leave_balances",
        "leave_types",
        "employees",
    ):
        await conn.execute(f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", tenant_id)


async def _seed_employee_and_type(
    conn: asyncpg.Connection,
    tenant_id: str,
    user_id: str,
    *,
    allocated: Decimal = Decimal("20.00"),
    reserved: Decimal = Decimal("0.00"),
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    emp_id = uuid.uuid4()
    lt_id = uuid.uuid4()
    bal_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO public.employees (
            id, tenant_id, user_id, employee_code, full_name, email,
            job_title, employment_type, join_date, status
        )
        VALUES (
            $1::uuid, $2::uuid, $3::uuid, $4, 'Sweeper Probe Staff',
            $5, 'Engineer', 'full_time', '2025-01-01', 'active'
        );
        """,
        str(emp_id),
        tenant_id,
        user_id,
        f"SWP-{emp_id.hex[:6]}",
        f"swp-{emp_id.hex[:6]}@globex-corp.example",
    )
    await conn.execute(
        """
        INSERT INTO public.leave_types (
            id, tenant_id, code, name, annual_allowance_days, accrual_mode, is_active
        )
        VALUES ($1::uuid, $2::uuid, 'annual', 'Annual Leave', 20.00, 'upfront', true);
        """,
        str(lt_id),
        tenant_id,
    )
    await conn.execute(
        """
        INSERT INTO public.leave_balances (
            id, tenant_id, employee_id, leave_type_id, year,
            allocated_days, carried_forward_days, reserved_days, used_days
        )
        VALUES ($1::uuid, $2::uuid, $3::uuid, $4::uuid, 2026, $5, 0.00, $6, 0.00);
        """,
        str(bal_id),
        tenant_id,
        str(emp_id),
        str(lt_id),
        allocated,
        reserved,
    )
    return emp_id, lt_id, bal_id


class _FakeDescribe:
    def __init__(self, status: WorkflowExecutionStatus) -> None:
        self.status = status


class _FakeHandle:
    def __init__(self, outcome: WorkflowExecutionStatus | Exception) -> None:
        self._outcome = outcome

    async def describe(self) -> _FakeDescribe:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return _FakeDescribe(self._outcome)


class _FakeTemporalClient:
    def __init__(self, statuses: dict[str, WorkflowExecutionStatus | Exception]) -> None:
        self._statuses = statuses
        self.started: list[dict[str, Any]] = []

    def get_workflow_handle(self, workflow_id: str) -> _FakeHandle:
        return _FakeHandle(
            self._statuses.get(
                workflow_id,
                RPCError("not found", RPCStatusCode.NOT_FOUND, b""),
            )
        )

    async def start_workflow(self, _run: Any, inp: Any, **kwargs: Any) -> None:
        self.started.append({"inp": inp, **kwargs})


@pytest.mark.asyncio
async def test_sweeper_expires_overdue_restarts_missing_and_reports_drift_only(
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    acme = isolation_context.company_a
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    try:
        await _cleanup_tenant_leave(conn, globex.tenant_id)
        await _cleanup_tenant_leave(conn, acme.tenant_id)

        # Globex: 3 requests:
        # 1) overdue (80h old > 72 + 2 grace) -> expired & released (2.00)
        # 2) in-window (10h old) with missing workflow -> restarted (1.00)
        # 3) in-window (10h old) pending_hr_exception with RUNNING workflow -> untouched (1.00)
        # Balance has +1.50 extra drift => recorded 5.50 vs expected 4.00 -> after expiring (1),
        # recorded 3.50 vs expected 2.00 => drift = 1.50 (REPORT ONLY, reserved_days stays 3.50!)
        emp_id, lt_id, bal_id = await _seed_employee_and_type(
            conn,
            globex.tenant_id,
            globex.employee.user_id,
            reserved=Decimal("5.50"),
        )
        # Acme control request (must remain untouched by Globex sweep under Forced RLS)
        acme_emp, acme_lt, _acme_bal = await _seed_employee_and_type(
            conn,
            acme.tenant_id,
            acme.employee.user_id,
            reserved=Decimal("3.00"),
        )

        req_overdue = uuid.uuid4()
        req_missing = uuid.uuid4()
        req_running = uuid.uuid4()
        req_acme = uuid.uuid4()

        for rid, status, days, created_at in (
            (req_overdue, "pending", Decimal("2.00"), now - timedelta(hours=80)),
            (req_missing, "pending", Decimal("1.00"), now - timedelta(hours=10)),
            (req_running, "pending_hr_exception", Decimal("1.00"), now - timedelta(hours=10)),
        ):
            await conn.execute(
                """
                INSERT INTO public.leave_requests (
                    id, tenant_id, employee_id, leave_type_id, start_date, end_date,
                    working_days, reason, status, workflow_id, created_at
                )
                VALUES (
                    $1::uuid, $2::uuid, $3::uuid, $4::uuid, $5, $5,
                    $6, 'Sweeper test', $7, $8, $9
                );
                """,
                str(rid),
                globex.tenant_id,
                str(emp_id),
                str(lt_id),
                date(2026, 12, 22),
                days,
                status,
                str(rid),
                created_at,
            )

        await conn.execute(
            """
            INSERT INTO public.leave_requests (
                id, tenant_id, employee_id, leave_type_id, start_date, end_date,
                working_days, reason, status, workflow_id, created_at
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, $4::uuid, $5, $5,
                3.00, 'Acme overdue', 'pending', $6, $7
            );
            """,
            str(req_acme),
            acme.tenant_id,
            str(acme_emp),
            str(acme_lt),
            date(2026, 12, 22),
            str(req_acme),
            now - timedelta(hours=100),
        )

        fake_client = _FakeTemporalClient(
            {
                str(req_missing): RPCError("missing", RPCStatusCode.NOT_FOUND, b""),
                str(req_running): WorkflowExecutionStatus.RUNNING,
            }
        )

        async with AsyncSessionLocal() as db:
            summary1 = await LeaveService.sweep_stuck_requests(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                temporal_client=fake_client,
                now=now,
            )

        assert summary1["skipped"] is False
        assert summary1["expired_count"] == 1
        assert summary1["restarted_count"] == 1
        assert summary1["drifts_detected"] == 1
        assert summary1["temporal_unavailable"] is False
        assert [s["id"] for s in fake_client.started] == [str(req_missing)]

        # Re-run is idempotent for expiry
        fake_client_2 = _FakeTemporalClient(
            {
                str(req_missing): WorkflowExecutionStatus.RUNNING,
                str(req_running): WorkflowExecutionStatus.RUNNING,
            }
        )
        async with AsyncSessionLocal() as db:
            summary2 = await LeaveService.sweep_stuck_requests(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                temporal_client=fake_client_2,
                now=now,
            )
        assert summary2["expired_count"] == 0
        assert summary2["restarted_count"] == 0
        assert summary2["drifts_detected"] == 1

        # Verify reserved_days was decremented ONLY by expired req (5.50 - 2.00 = 3.50),
        # NEVER auto-corrected for the 1.50 drift!
        reserved_after = await conn.fetchval(
            "SELECT reserved_days FROM public.leave_balances WHERE id = $1::uuid;",
            str(bal_id),
        )
        assert Decimal(str(reserved_after)) == Decimal("3.50")

        # Verify drift audit + IDs-only Owner/HR Head notification
        drift_audit = await conn.fetchrow(
            """
            SELECT details::text AS details_text
            FROM public.audit_logs
            WHERE tenant_id = $1::uuid AND action = 'leave.reservation_drift_detected'
            LIMIT 1;
            """,
            globex.tenant_id,
        )
        assert drift_audit is not None
        assert "3.50" in drift_audit["details_text"]
        assert "2.00" in drift_audit["details_text"]
        assert "Sweeper Probe Staff" not in drift_audit["details_text"]

        drift_notif = await conn.fetchrow(
            """
            SELECT message FROM public.notifications
            WHERE tenant_id = $1::uuid AND entity_id = $2::uuid
            LIMIT 1;
            """,
            globex.tenant_id,
            str(bal_id),
        )
        assert drift_notif is not None
        assert "Sweeper Probe Staff" not in drift_notif["message"]
        assert str(emp_id) in drift_notif["message"]

        # Verify Acme request stayed untouched (Forced RLS isolation)
        acme_status = await conn.fetchval(
            "SELECT status FROM public.leave_requests WHERE id = $1::uuid;",
            str(req_acme),
        )
        assert acme_status == "pending"
    finally:
        await _cleanup_tenant_leave(conn, globex.tenant_id)
        await _cleanup_tenant_leave(conn, acme.tenant_id)
        await conn.close()


@pytest.mark.asyncio
async def test_sweeper_skips_suspended_tenant_and_handles_unreachable_temporal(
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await _cleanup_tenant_leave(conn, globex.tenant_id)
        await conn.execute(
            "UPDATE public.tenants SET is_suspended = true WHERE id = $1::uuid;",
            globex.tenant_id,
        )
        async with AsyncSessionLocal() as db:
            susp_res = await LeaveService.sweep_stuck_requests(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
            )
        assert susp_res["skipped"] is True
        assert susp_res["reason"] == "tenant_inactive_or_suspended"

        # Restore active, seed in-window request & inject unreachable describe error
        await conn.execute(
            "UPDATE public.tenants SET is_suspended = false WHERE id = $1::uuid;",
            globex.tenant_id,
        )
        emp_id, lt_id, _ = await _seed_employee_and_type(
            conn,
            globex.tenant_id,
            globex.employee.user_id,
            reserved=Decimal("1.00"),
        )
        req_id = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO public.leave_requests (
                id, tenant_id, employee_id, leave_type_id, start_date, end_date,
                working_days, reason, status, workflow_id
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, $4::uuid, '2026-12-23', '2026-12-23',
                1.00, 'Offline Temporal test', 'pending', $5
            );
            """,
            str(req_id),
            globex.tenant_id,
            str(emp_id),
            str(lt_id),
            str(req_id),
        )
        offline_client = _FakeTemporalClient(
            {str(req_id): RuntimeError("Temporal connection refused")}
        )
        async with AsyncSessionLocal() as db:
            off_res = await LeaveService.sweep_stuck_requests(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                temporal_client=offline_client,
            )
        assert off_res["skipped"] is False
        assert off_res["temporal_unavailable"] is True
        assert off_res["drifts_detected"] == 0  # zero false positive on valid pending reservation
    finally:
        await conn.execute(
            "UPDATE public.tenants SET is_suspended = false, status = 'active' WHERE id = $1::uuid;",
            globex.tenant_id,
        )
        await _cleanup_tenant_leave(conn, globex.tenant_id)
        await conn.close()


@pytest.mark.asyncio
async def test_ensure_stuck_leave_sweeper_schedule_and_feature_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeScheduleHandle:
        def __init__(self, store: dict[str, Schedule], schedule_id: str) -> None:
            self._store = store
            self._schedule_id = schedule_id
            self.update_calls = 0

        async def update(self, updater: Any) -> None:
            self.update_calls += 1
            upd = await updater(ScheduleUpdateInput.__new__(ScheduleUpdateInput))
            self._store[self._schedule_id] = upd.schedule

    class _FakeClient:
        def __init__(self) -> None:
            self.schedules: dict[str, Schedule] = {}
            self.handles: dict[str, _FakeScheduleHandle] = {}

        async def create_schedule(self, schedule_id: str, schedule: Schedule) -> None:
            if schedule_id in self.schedules:
                raise ScheduleAlreadyRunningError()
            self.schedules[schedule_id] = schedule

        def get_schedule_handle(self, schedule_id: str) -> _FakeScheduleHandle:
            return self.handles.setdefault(
                schedule_id, _FakeScheduleHandle(self.schedules, schedule_id)
            )

    fake_client = _FakeClient()
    monkeypatch.setattr(settings, "LEAVE_SWEEPER_ENABLED", False)
    assert await ensure_stuck_leave_sweeper_schedule(fake_client) == "disabled"
    assert STUCK_LEAVE_SWEEPER_SCHEDULE_ID not in fake_client.schedules

    monkeypatch.setattr(settings, "LEAVE_SWEEPER_ENABLED", True)
    assert await ensure_stuck_leave_sweeper_schedule(fake_client) == "created"
    assert await ensure_stuck_leave_sweeper_schedule(fake_client) == "updated"

    sched = fake_client.schedules[STUCK_LEAVE_SWEEPER_SCHEDULE_ID]
    assert sched.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert list(sched.spec.intervals) == [ScheduleIntervalSpec(every=STUCK_LEAVE_SWEEPER_INTERVAL)]
