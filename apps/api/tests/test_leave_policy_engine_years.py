"""
Paired Regression Tests for P3-30 (Year-Safe Pure Leave Policy Check Engine):
- Missing target-year balance on paid leave returns `BALANCE_NOT_INITIALIZED` (never prior year).
- Tested across Sequence, dict, and single BalanceSnapshot inputs, plus `evaluate_leave_policy_from_db`.
- Unlimited/unpaid leave types remain unaffected when snapshot is missing.
- Cross-year requests return `CROSS_YEAR_REQUEST_NOT_SUPPORTED` (`BLOCKED`).
- AST purity test confirms zero DB, network, I/O, or system clock imports.
- 9-rule ordering regression preserved.
"""

from __future__ import annotations

import ast
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest

from app.db.session import AsyncSessionLocal
from app.models.employee import Employee
from app.models.leave import LeaveType
from app.models.tenant import set_tenant_context
from app.services.leave_policy_engine import (
    BalanceSnapshot,
    EmployeeCheckState,
    ExistingLeaveSpan,
    LeaveCheckInput,
    TeamCoverageState,
    check_leave,
)
from app.services.leave_service import evaluate_leave_policy_from_db
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext

_ENGINE_PATH = (
    Path(__file__).resolve().parent.parent / "app" / "services" / "leave_policy_engine.py"
)


def _emp() -> EmployeeCheckState:
    return EmployeeCheckState(employee_id="emp-yr-1", hire_date=date(2024, 1, 1), status="active")


def _prior_year_snap(code: str = "annual", year: int = 2025) -> BalanceSnapshot:
    return BalanceSnapshot(
        leave_type_code=code,
        year=year,
        allocated_days=Decimal("20.00"),
    )


def test_01_missing_target_year_balance_never_falls_back_to_prior_year() -> None:
    """Only a 2025 balance exists for a 2026 paid request -> BLOCKED BALANCE_NOT_INITIALIZED."""
    req = LeaveCheckInput(
        leave_type_code="annual",
        start_date=date(2026, 5, 11),
        end_date=date(2026, 5, 12),
        as_of_date=date(2026, 5, 1),
        is_paid=True,
    )

    for balances_variant in (
        [_prior_year_snap("annual", 2025)],
        {"annual": _prior_year_snap("annual", 2025)},
        _prior_year_snap("annual", 2025),
        [],
        None,
    ):
        res = check_leave(req, _emp(), balances_variant, [], [])
        assert res.status == "BLOCKED", f"Expected BLOCKED for {type(balances_variant)}, got {res}"
        codes = [r.code for r in res.reasons]
        assert "BALANCE_NOT_INITIALIZED" in codes, f"Expected BALANCE_NOT_INITIALIZED in {codes}"
        assert "INSUFFICIENT_BALANCE" not in codes


def test_02_unpaid_leave_without_snapshot_remains_unaffected() -> None:
    """Unlimited/unpaid leave type (`is_paid=False`) with no snapshot evaluates to OK."""
    req = LeaveCheckInput(
        leave_type_code="unpaid",
        start_date=date(2026, 5, 11),
        end_date=date(2026, 5, 12),
        as_of_date=date(2026, 5, 1),
        is_paid=False,
    )
    res = check_leave(req, _emp(), [_prior_year_snap("unpaid", 2025)], [], [])
    assert res.status == "OK"
    assert res.working_days == Decimal("2.00")
    assert res.reasons == []


def test_03_cross_year_request_blocked_with_explicit_code() -> None:
    """Requests spanning two calendar years return `CROSS_YEAR_REQUEST_NOT_SUPPORTED`."""
    req = LeaveCheckInput(
        leave_type_code="annual",
        start_date=date(2026, 12, 30),
        end_date=date(2027, 1, 2),
        as_of_date=date(2026, 12, 1),
        is_paid=True,
    )
    bal_2026 = BalanceSnapshot(
        leave_type_code="annual",
        year=2026,
        allocated_days=Decimal("20.00"),
    )
    res = check_leave(req, _emp(), [bal_2026], [], [])
    assert res.status == "BLOCKED"
    assert any(r.code == "CROSS_YEAR_REQUEST_NOT_SUPPORTED" for r in res.reasons)


def test_04_engine_purity_no_db_io_or_clock_imports() -> None:
    """AST purity check: zero DB, network, filesystem, or system-clock calls."""
    source = _ENGINE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_roots = {
        "sqlalchemy",
        "asyncpg",
        "httpx",
        "requests",
        "urllib",
        "socket",
        "os",
        "pathlib",
        "app",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_roots, f"Impure import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in forbidden_roots, f"Impure import: {node.module}"
        elif isinstance(node, ast.Attribute) and node.attr in ("now", "today", "utcnow"):
            raise AssertionError(f"Clock call '.{node.attr}' forbidden in leave_policy_engine.py")


def test_05_all_nine_rules_ordering_preserved() -> None:
    """Verifies rule evaluation order remains strictly consistent across all rules."""
    req = LeaveCheckInput(
        leave_type_code="sick",
        start_date=date(2026, 5, 11),
        end_date=date(2026, 5, 13),  # 3 working days
        as_of_date=date(2026, 5, 10),  # 1 day notice
        probation_months=3,
        allow_during_probation=False,
        max_consecutive_days=2,
        min_notice_days=3,
        requires_document_after_days=2,
        document_id=None,
        is_paid=True,
    )
    emp = EmployeeCheckState(
        employee_id="emp-ord-1",
        hire_date=date(2026, 4, 1),
        status="active",
    )
    bal = BalanceSnapshot(
        leave_type_code="sick",
        year=2026,
        allocated_days=Decimal("1.00"),
    )
    existing = [
        ExistingLeaveSpan(
            start_date=date(2026, 5, 12),
            end_date=date(2026, 5, 12),
            status="approved",
        )
    ]
    team = TeamCoverageState(
        team_size=2,
        absent_by_date={date(2026, 5, 11): 1},
        max_team_absent_pct=Decimal("30.00"),
        min_team_present=1,
    )
    res = check_leave(req, emp, [bal], [], existing, team)
    assert res.status == "BLOCKED"
    assert [r.code for r in res.reasons] == [
        "OVERLAPPING_LEAVE",
        "INSUFFICIENT_BALANCE",
        "DURING_PROBATION",
        "EXCEEDS_MAX_CONSECUTIVE_DAYS",
        "SHORT_NOTICE",
        "DOCUMENT_REQUIRED",
        "TEAM_COVERAGE_EXCEEDED",
    ]


@pytest.mark.asyncio
async def test_06_evaluate_leave_policy_from_db_emits_balance_not_initialized(
    isolation_context: MultiTenantTestContext,
) -> None:
    """When `bal` row is absent (e.g., inactive custom leave type), DB wrapper emits BALANCE_NOT_INITIALIZED."""
    globex = isolation_context.company_b
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    emp_id = str(uuid.uuid4())
    lt_id = str(uuid.uuid4())
    try:
        await conn.execute(
            """
            INSERT INTO public.employees (id, tenant_id, full_name, email, job_title, join_date, status)
            VALUES ($1::uuid, $2::uuid, 'Year Safe Emp', $3, 'Engineer', '2024-01-01', 'active');
            """,
            emp_id,
            globex.tenant_id,
            f"yrsafe-{uuid.uuid4().hex[:6]}@globex-corp.example",
        )
        await conn.execute(
            """
            INSERT INTO public.leave_types (
                id, tenant_id, code, name, annual_allowance_days, accrual_mode,
                is_paid, is_active
            )
            VALUES ($1::uuid, $2::uuid, $3, 'Custom Inactive Paid', 10.00, 'upfront', true, false);
            """,
            lt_id,
            globex.tenant_id,
            f"cip-{uuid.uuid4().hex[:6]}",
        )

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.owner.clerk_user_id)
            emp_obj = await db.get(Employee, uuid.UUID(emp_id))
            lt_obj = await db.get(LeaveType, uuid.UUID(lt_id))
            assert emp_obj is not None and lt_obj is not None
            res, avail = await evaluate_leave_policy_from_db(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                employee=emp_obj,
                leave_type=lt_obj,
                start_date=date(2026, 6, 8),
                end_date=date(2026, 6, 9),
                as_of_date=date(2026, 6, 1),
                actor_id=globex.owner.user_id,
            )
            assert avail == Decimal("0.00")
            assert res.status == "BLOCKED"
            assert any(r.code == "BALANCE_NOT_INITIALIZED" for r in res.reasons)
    finally:
        await conn.execute("DELETE FROM public.leave_types WHERE id = $1::uuid;", lt_id)
        await conn.execute("DELETE FROM public.employees WHERE id = $1::uuid;", emp_id)
        await conn.close()
