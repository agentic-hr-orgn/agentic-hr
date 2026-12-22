"""
Paired Regression Tests for Schedule-Derived Accrual Month, Tenant Timezone & Catch-Up (P3-27).

Verifies:
1. Static assertion that zero hard-coded `timedelta(hours=5)` offsets remain in
   `leave_accrual_workflow.py` and `leave_accrual_service.py`.
2. UTC / `Asia/Karachi` / `America/New_York` boundary matrix at `2026-12-31T19:10:00Z`
   for both monthly accrual (`2027-01` vs `2026-12`) and year-end carry-forward
   (`2026->2027` vs `2025->2026`).
3. Delayed execution 6 hours past local midnight with `TemporalScheduledStartTime`
   (registered via `operator_service.add_search_attributes`) accrues the scheduled month.
4. Same-year catch-up crediting (`LEAVE_ACCRUAL_CATCHUP_MONTHS=3`) recovers missed months
   without crossing calendar year boundaries.
5. `join_date`, `leaving_date` / termination month boundaries, flat `1/12` proration,
   leap-day (`2028-02-29`), and idempotent re-run preservation.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.common import SearchAttributePair, TypedSearchAttributes
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.services.leave_accrual_service import (
    resolve_carry_forward_years_for_tenant,
    run_scheduled_monthly_accrual,
)
from app.workflows import (
    TEMPORAL_SCHEDULED_START_TIME_KEY,
    LeaveAccrualWorkflow,
    LeaveAccrualWorkflowInput,
    LeaveCarryForwardWorkflow,
    LeaveCarryForwardWorkflowInput,
    list_active_tenant_ids_page_activity,
    run_tenant_carry_forward_activity,
    run_tenant_monthly_accrual_activity,
)
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


def test_zero_hardcoded_plus_5h_offset_in_accrual_modules() -> None:
    """Static guard ensuring no hard-coded UTC+05:00 offset remains in accrual modules."""
    api_dir = Path(__file__).resolve().parent.parent / "app"
    for rel in (
        Path("workflows") / "leave_accrual_workflow.py",
        Path("services") / "leave_accrual_service.py",
    ):
        src = (api_dir / rel).read_text(encoding="utf-8")
        assert "timedelta(hours=5)" not in src, f"Hard-coded timedelta(hours=5) found in {rel}"


async def _reset_globex_accrual(conn: asyncpg.Connection, tenant_id: str) -> None:
    for tbl in (
        "leave_requests",
        "leave_ledger",
        "leave_balances",
        "leave_types",
        "work_week",
        "employees",
    ):
        await conn.execute(f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", tenant_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tz_name", "expected_ym", "expected_from", "expected_to"),
    [
        ("Asia/Karachi", "2027-01", 2026, 2027),
        ("UTC", "2026-12", 2025, 2026),
        ("America/New_York", "2026-12", 2025, 2026),
    ],
)
async def test_boundary_matrix_dec_31_1910z_across_timezones(
    isolation_context: MultiTenantTestContext,
    tz_name: str,
    expected_ym: str,
    expected_from: int,
    expected_to: int,
) -> None:
    """`2026-12-31T19:10:00Z` -> Jan 2027 in Karachi, Dec 2026 in UTC / New York."""
    globex = isolation_context.company_b
    instant = "2026-12-31T19:10:00Z"
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.execute(
            "INSERT INTO public.work_week (tenant_id, timezone) VALUES ($1::uuid, $2);",
            globex.tenant_id,
            tz_name,
        )
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id)
            acc_res = await run_scheduled_monthly_accrual(
                db,
                tenant_id=globex.tenant_id,
                scheduled_at_utc=instant,
            )
            assert acc_res["target_year_month"] == expected_ym
            assert acc_res["timezone"] == tz_name

            cf_from, cf_to, cf_tz = await resolve_carry_forward_years_for_tenant(
                db,
                tenant_id=globex.tenant_id,
                scheduled_at_utc=instant,
            )
            assert (cf_from, cf_to, cf_tz) == (expected_from, expected_to, tz_name)
    finally:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.close()


@pytest.mark.asyncio
async def test_delayed_execution_uses_temporal_scheduled_start_time_and_catchup(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Delayed run executing with `TemporalScheduledStartTime = 2027-03-31T19:05:00Z`
    (2027-04-01 00:05 PKT) accrues `2027-04` and catches up `2027-01..2027-03`
    while strictly honoring join/leave month boundaries and flat 1/12 proration.
    """
    globex = isolation_context.company_b
    monkeypatch.setattr(settings, "LEAVE_ACCRUAL_CATCHUP_MONTHS", 3)
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    emp_full = uuid.uuid4()
    emp_feb_join = uuid.uuid4()
    emp_feb_exit = uuid.uuid4()
    emp_term_no_date = uuid.uuid4()
    lt_id = uuid.uuid4()
    try:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.execute(
            "INSERT INTO public.work_week (tenant_id, timezone) VALUES ($1::uuid, 'Asia/Karachi');",
            globex.tenant_id,
        )
        await conn.execute(
            """
            INSERT INTO public.leave_types (
                id, tenant_id, code, name, annual_allowance_days, accrual_mode,
                carry_forward_cap_days, is_active
            )
            VALUES ($1::uuid, $2::uuid, 'monthly_al', 'Monthly AL', 12.00, 'monthly', 5.00, true);
            """,
            str(lt_id),
            globex.tenant_id,
        )
        # Active full year -> 4 months (Jan..Apr) = 4.00
        # Joined 2027-02-20 -> 3 months (Feb..Apr) = 3.00
        # Resigned with leaving_date 2027-02-10 -> 2 months (Jan..Feb) = 2.00
        # Terminated with leaving_date NULL -> 0 months (excluded, backward-compatible)
        for eid, code, join_d, leave_d, status in (
            (emp_full, "M-FULL", date(2026, 1, 1), None, "active"),
            (emp_feb_join, "M-JOIN", date(2027, 2, 20), None, "active"),
            (emp_feb_exit, "M-EXIT", date(2026, 1, 1), date(2027, 2, 10), "resigned"),
            (emp_term_no_date, "M-TERM", date(2026, 1, 1), None, "terminated"),
        ):
            await conn.execute(
                """
                INSERT INTO public.employees (
                    id, tenant_id, employee_code, full_name, email,
                    job_title, employment_type, join_date, leaving_date, status
                )
                VALUES (
                    $1::uuid, $2::uuid, $3, $4, $5,
                    'Analyst', 'full_time', $6, $7, $8
                );
                """,
                str(eid),
                globex.tenant_id,
                code,
                f"Emp {code}",
                f"{code.lower()}@globex-corp.example",
                join_d,
                leave_d,
                status,
            )

        # Scheduled for 2027-04-01 00:05 PKT (even though workflow.now() is different!)
        scheduled_dt = datetime(2027, 3, 31, 19, 5, tzinfo=UTC)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            await env.client.operator_service.add_search_attributes(
                AddSearchAttributesRequest(
                    namespace=env.client.namespace,
                    search_attributes={
                        "TemporalScheduledStartTime": IndexedValueType.INDEXED_VALUE_TYPE_DATETIME
                    },
                )
            )
            async with Worker(
                env.client,
                task_queue="test-accrual-sched-q",
                workflows=[LeaveAccrualWorkflow, LeaveCarryForwardWorkflow],
                activities=[
                    list_active_tenant_ids_page_activity,
                    run_tenant_monthly_accrual_activity,
                    run_tenant_carry_forward_activity,
                ],
            ):
                res1 = await env.client.execute_workflow(
                    LeaveAccrualWorkflow.run,
                    LeaveAccrualWorkflowInput(tenant_ids=[globex.tenant_id]),
                    id=f"test-acc-sched-1-{uuid.uuid4().hex[:8]}",
                    task_queue="test-accrual-sched-q",
                    search_attributes=TypedSearchAttributes(
                        [SearchAttributePair(TEMPORAL_SCHEDULED_START_TIME_KEY, scheduled_dt)]
                    ),
                )
                assert res1["year_month"] == "2027-04"
                assert res1["credited_count"] == 9  # 4 + 3 + 2 + 0

                # Idempotent re-run credits 0
                res2 = await env.client.execute_workflow(
                    LeaveAccrualWorkflow.run,
                    LeaveAccrualWorkflowInput(tenant_ids=[globex.tenant_id]),
                    id=f"test-acc-sched-2-{uuid.uuid4().hex[:8]}",
                    task_queue="test-accrual-sched-q",
                    search_attributes=TypedSearchAttributes(
                        [SearchAttributePair(TEMPORAL_SCHEDULED_START_TIME_KEY, scheduled_dt)]
                    ),
                )
                assert res2["credited_count"] == 0

                # Explicit from_year/to_year carry-forward override preserved
                cf_res = await env.client.execute_workflow(
                    LeaveCarryForwardWorkflow.run,
                    LeaveCarryForwardWorkflowInput(
                        from_year=2027,
                        to_year=2028,
                        tenant_ids=[globex.tenant_id],
                    ),
                    id=f"test-cf-override-{uuid.uuid4().hex[:8]}",
                    task_queue="test-accrual-sched-q",
                )
                assert cf_res["from_year"] == 2027
                assert cf_res["to_year"] == 2028

        rows = await conn.fetch(
            """
            SELECT employee_id::text AS eid, allocated_days
            FROM public.leave_balances
            WHERE tenant_id = $1::uuid AND leave_type_id = $2::uuid AND year = 2027;
            """,
            globex.tenant_id,
            str(lt_id),
        )
        by_emp = {r["eid"]: Decimal(str(r["allocated_days"])) for r in rows}
        assert by_emp[str(emp_full)] == Decimal("4.00")
        assert by_emp[str(emp_feb_join)] == Decimal("3.00")
        assert by_emp[str(emp_feb_exit)] == Decimal("2.00")
        assert str(emp_term_no_date) not in by_emp
    finally:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.close()


@pytest.mark.asyncio
async def test_leap_day_join_and_same_year_catchup_never_crosses_year(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leap day 2028-02-29 accrues in Feb 2028; catch-up from Feb never crosses into 2027."""
    globex = isolation_context.company_b
    monkeypatch.setattr(settings, "LEAVE_ACCRUAL_CATCHUP_MONTHS", 3)
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    emp_id = uuid.uuid4()
    lt_id = uuid.uuid4()
    try:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.execute(
            "INSERT INTO public.work_week (tenant_id, timezone) VALUES ($1::uuid, 'UTC');",
            globex.tenant_id,
        )
        await conn.execute(
            """
            INSERT INTO public.leave_types (
                id, tenant_id, code, name, annual_allowance_days, accrual_mode, is_active
            )
            VALUES ($1::uuid, $2::uuid, 'leap_al', 'Leap AL', 12.00, 'monthly', true);
            """,
            str(lt_id),
            globex.tenant_id,
        )
        await conn.execute(
            """
            INSERT INTO public.employees (
                id, tenant_id, employee_code, full_name, email,
                job_title, employment_type, join_date, status
            )
            VALUES (
                $1::uuid, $2::uuid, 'LEAP-1', 'Leap Joiner',
                'leap@globex-corp.example', 'Engineer', 'full_time', '2028-02-29', 'active'
            );
            """,
            str(emp_id),
            globex.tenant_id,
        )
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id)
            res = await run_scheduled_monthly_accrual(
                db,
                tenant_id=globex.tenant_id,
                scheduled_at_utc="2028-02-29T12:00:00Z",
            )
            await db.commit()
        assert res["months_evaluated"] == ["2028-01", "2028-02"]
        assert res["credited_count"] == 1  # only 2028-02 (joined 2028-02-29)
        assert Decimal(res["total_days_credited"]) == Decimal("1.00")
    finally:
        await _reset_globex_accrual(conn, globex.tenant_id)
        await conn.close()
