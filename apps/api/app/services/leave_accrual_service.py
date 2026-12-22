"""
Leave Monthly Accrual & Year-End Carry-Forward Engine (Stage 6 Prompt 2).

Complies with ADR 009:
- Row-level pessimistic locking (`SELECT ... FOR UPDATE`) on `leave_balances`.
- Immutable append-only `leave_ledger` double-entry accounting with deterministic
  `idempotency_key` deduplication (`ON CONFLICT DO NOTHING RETURNING id`) so re-runs
  and Temporal retries never double-credit.
- Mutually idempotent `init-balance:{employee_id}:{leave_type_id}:{to_year}` key shared
  with Prompt 1's `initialize_employee_leave_balances()`.
- Carry-forward credits record `delta_allocated = carry_days` on `entry_type='carry_forward'`
  so `SUM(delta_allocated) == allocated_days + carried_forward_days`.
"""

from __future__ import annotations

import calendar
import logging
import re
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timezones import DEFAULT_TIMEZONE, validate_iana_timezone
from app.models.employee import Employee
from app.models.leave import LeaveBalance, LeaveLedger, LeaveType, WorkWeek
from app.models.onboarding_state import OnboardingState
from app.services.audit_service import write_audit

logger = logging.getLogger("agentic_hr.services.leave_accrual")

YEAR_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
ELIGIBLE_EMPLOYEE_STATUSES: tuple[str, ...] = ("active", "on_leave")
ACCRUAL_QUERY_STATUSES: tuple[str, ...] = ("active", "on_leave", "terminated", "resigned")


def _parse_year_month(year_month: str) -> tuple[int, int, date]:
    match = YEAR_MONTH_RE.match((year_month or "").strip())
    if not match:
        raise ValueError(f"Invalid year_month '{year_month}'. Expected YYYY-MM.")
    year = int(match.group(1))
    month = int(match.group(2))
    last_day = calendar.monthrange(year, month)[1]
    return year, month, date(year, month, last_day)


def _parse_utc_instant(raw: datetime | str | None) -> datetime:
    """Parses an optional datetime or ISO-8601 string into a UTC-aware datetime."""
    if raw is None:
        return datetime.now(UTC)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.endswith("Z"):
            cleaned = f"{cleaned[:-1]}+00:00"
        dt = datetime.fromisoformat(cleaned)
    else:
        dt = raw
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def resolve_accrual_tenant_timezone(
    db: AsyncSession,
    tenant_id: UUID | str,
) -> str:
    """
    Resolves the tenant's validated IANA timezone for accrual and carry-forward period
    derivation from `WorkWeek.timezone` and `OnboardingState.structure_config["timezone"]`,
    falling back to `Asia/Karachi` (`DEFAULT_TIMEZONE`).

    Precedence:
    1. Valid `WorkWeek.timezone` if explicitly set to a non-default timezone, OR if
       `OnboardingState` has no valid timezone.
    2. Valid `OnboardingState.structure_config["timezone"]`.
    3. Valid `WorkWeek.timezone`.
    4. `Asia/Karachi`.
    """
    t_id = UUID(str(tenant_id))

    ww_tz: str | None = None
    raw_ww_tz = (
        await db.execute(select(WorkWeek.timezone).where(WorkWeek.tenant_id == t_id).limit(1))
    ).scalar_one_or_none()
    if isinstance(raw_ww_tz, str) and raw_ww_tz.strip():
        try:
            ww_tz = validate_iana_timezone(raw_ww_tz)
        except ValueError:
            logger.warning(
                "Invalid WorkWeek.timezone for tenant_id=%s; ignoring value",
                t_id,
            )

    onb_tz: str | None = None
    raw_cfg = (
        await db.execute(
            select(OnboardingState.structure_config)
            .where(OnboardingState.tenant_id == t_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(raw_cfg, dict):
        raw_onb_tz = raw_cfg.get("timezone")
        if isinstance(raw_onb_tz, str) and raw_onb_tz.strip():
            try:
                onb_tz = validate_iana_timezone(raw_onb_tz)
            except ValueError:
                logger.warning(
                    "Invalid onboarding_state timezone for tenant_id=%s; ignoring value",
                    t_id,
                )

    if ww_tz is not None and (ww_tz != DEFAULT_TIMEZONE or onb_tz is None):
        return ww_tz
    if onb_tz is not None:
        return onb_tz
    if ww_tz is not None:
        return ww_tz
    return DEFAULT_TIMEZONE


def _is_employee_eligible_for_accrual_month(
    emp: Employee,
    *,
    month_start: date,
    month_end: date,
) -> bool:
    """
    Preserves existing join-date and exit/termination eligibility rules:
    - Join date: must be unset or on/before `month_end` (full flat `1/12` credit in join month).
    - Leaving / termination date:
      - `active` / `on_leave`: eligible unless `leaving_date` is strictly before `month_start`.
      - `terminated` / `resigned`: excluded if `leaving_date` is unset (backward-compatible
        with Stage 6 tests); when `leaving_date` is set, eligible for catch-up months up
        through the exit month only (`leaving_date >= month_start` and
        `(join_date is None or join_date <= leaving_date)`).
      - All other statuses (`invited`, etc.): ineligible.
    """
    if emp.join_date is not None and emp.join_date > month_end:
        return False

    if emp.status in ELIGIBLE_EMPLOYEE_STATUSES:
        return emp.leaving_date is None or emp.leaving_date >= month_start

    if emp.status in ("terminated", "resigned"):
        if emp.leaving_date is None:
            return False
        if emp.join_date is not None and emp.join_date > emp.leaving_date:
            return False
        return emp.leaving_date >= month_start

    return False


async def run_monthly_accrual(
    db: AsyncSession,
    tenant_id: UUID | str,
    year_month: str,
    actor_id: UUID | str | None = None,
) -> dict[str, Any]:
    """
    Credits `annual_allowance_days / 12` (2-decimal `ROUND_HALF_UP`) for all active
    `accrual_mode == 'monthly'` leave types across active/on_leave tenant employees
    whose `join_date` is either unset or on/before the end of `year_month`.

    Strictly idempotent via `idempotency_key = f"accrual:{employee_id}:{leave_type_id}:{year_month}"`.
    Does not commit; caller (Temporal activity or service) controls transaction commit.
    """
    t_id = UUID(str(tenant_id))
    actor_uuid = UUID(str(actor_id)) if actor_id else None
    year, month, month_end = _parse_year_month(year_month)
    month_start = date(year, month, 1)

    monthly_types = list(
        (
            await db.execute(
                select(LeaveType)
                .where(
                    LeaveType.tenant_id == t_id,
                    LeaveType.is_active.is_(True),
                    LeaveType.accrual_mode == "monthly",
                    LeaveType.annual_allowance_days > Decimal("0.00"),
                )
                .order_by(LeaveType.id.asc())
            )
        )
        .scalars()
        .all()
    )

    employees = list(
        (
            await db.execute(
                select(Employee)
                .where(
                    Employee.tenant_id == t_id,
                    Employee.status.in_(ACCRUAL_QUERY_STATUSES),
                )
                .order_by(Employee.id.asc())
            )
        )
        .scalars()
        .all()
    )

    eligible_employees = [
        emp
        for emp in employees
        if _is_employee_eligible_for_accrual_month(
            emp,
            month_start=month_start,
            month_end=month_end,
        )
    ]

    credited_count = 0
    skipped_count = 0
    total_days_credited = Decimal("0.00")

    for emp in eligible_employees:
        for lt in monthly_types:
            monthly_credit = (Decimal(str(lt.annual_allowance_days)) / Decimal(12)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if monthly_credit <= Decimal("0.00"):
                continue

            # Ensure balance row exists before acquiring FOR UPDATE lock
            await db.execute(
                pg_insert(LeaveBalance)
                .values(
                    tenant_id=t_id,
                    employee_id=emp.id,
                    leave_type_id=lt.id,
                    year=year,
                    allocated_days=Decimal("0.00"),
                    carried_forward_days=Decimal("0.00"),
                    reserved_days=Decimal("0.00"),
                    used_days=Decimal("0.00"),
                )
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "employee_id", "leave_type_id", "year"]
                )
            )

            bal = (
                await db.execute(
                    select(LeaveBalance)
                    .where(
                        LeaveBalance.tenant_id == t_id,
                        LeaveBalance.employee_id == emp.id,
                        LeaveBalance.leave_type_id == lt.id,
                        LeaveBalance.year == year,
                    )
                    .with_for_update()
                )
            ).scalar_one()

            idem_key = f"accrual:{emp.id}:{lt.id}:{year_month}"
            inserted_ledger_id = (
                await db.execute(
                    pg_insert(LeaveLedger)
                    .values(
                        tenant_id=t_id,
                        employee_id=emp.id,
                        leave_type_id=lt.id,
                        balance_id=bal.id,
                        year=year,
                        entry_type="accrual",
                        delta_allocated=monthly_credit,
                        delta_reserved=Decimal("0.00"),
                        delta_used=Decimal("0.00"),
                        reference_type="monthly_accrual",
                        reference_id=None,
                        note=f"Monthly accrual for {year_month} ({lt.code})",
                        actor_id=actor_uuid,
                        idempotency_key=idem_key,
                    )
                    .on_conflict_do_nothing()
                    .returning(LeaveLedger.id)
                )
            ).scalar_one_or_none()

            if inserted_ledger_id is None:
                skipped_count += 1
                continue

            bal.allocated_days = (Decimal(str(bal.allocated_days)) + monthly_credit).quantize(
                Decimal("0.01")
            )
            credited_count += 1
            total_days_credited += monthly_credit

    await db.flush()

    summary: dict[str, Any] = {
        "tenant_id": str(t_id),
        "year_month": year_month,
        "employees_processed": len(eligible_employees),
        "leave_types_processed": len(monthly_types),
        "credited_count": credited_count,
        "skipped_count": skipped_count,
        "total_days_credited": str(total_days_credited.quantize(Decimal("0.01"))),
    }

    await write_audit(
        db,
        tenant_id=t_id,
        actor_id=actor_uuid,
        action="leave.monthly_accrual_completed",
        target_type="leave_accrual",
        target_id=year_month,
        details=summary,
    )
    return summary


async def run_scheduled_monthly_accrual(
    db: AsyncSession,
    tenant_id: UUID | str,
    *,
    year_month: str | None = None,
    scheduled_at_utc: datetime | str | None = None,
    catchup_months: int | None = None,
    actor_id: UUID | str | None = None,
) -> dict[str, Any]:
    """
    Resolves the tenant's IANA timezone, derives the target `YYYY-MM` from
    `scheduled_at_utc` when `year_month` is omitted, and idempotently credits the
    target month plus up to `LEAVE_ACCRUAL_CATCHUP_MONTHS` prior months of the SAME
    calendar year using existing per-`(employee, leave_type, year_month)` ledger keys.

    When `year_month` is explicitly supplied and `catchup_months` is None, defaults
    to single-month execution (`catchup=0`) for deterministic backfills.
    """
    t_id = UUID(str(tenant_id))
    tenant_tz = await resolve_accrual_tenant_timezone(db, t_id)

    if year_month is not None and year_month.strip():
        target_year, target_month, _ = _parse_year_month(year_month)
        effective_catchup = int(catchup_months) if catchup_months is not None else 0
    else:
        utc_dt = _parse_utc_instant(scheduled_at_utc)
        local_dt = utc_dt.astimezone(ZoneInfo(tenant_tz))
        target_year, target_month = local_dt.year, local_dt.month
        effective_catchup = (
            int(catchup_months)
            if catchup_months is not None
            else int(settings.LEAVE_ACCRUAL_CATCHUP_MONTHS)
        )

    effective_catchup = max(0, min(12, effective_catchup))
    start_month = max(1, target_month - effective_catchup)

    months_evaluated: list[str] = []
    credited_count = 0
    skipped_count = 0
    total_days_credited = Decimal("0.00")
    last_summary: dict[str, Any] = {}

    for m in range(start_month, target_month + 1):
        ym = f"{target_year:04d}-{m:02d}"
        month_summary = await run_monthly_accrual(
            db,
            tenant_id=t_id,
            year_month=ym,
            actor_id=actor_id,
        )
        months_evaluated.append(ym)
        credited_count += int(month_summary.get("credited_count", 0))
        skipped_count += int(month_summary.get("skipped_count", 0))
        total_days_credited += Decimal(str(month_summary.get("total_days_credited", "0.00")))
        last_summary = month_summary

    target_ym = f"{target_year:04d}-{target_month:02d}"
    return {
        "tenant_id": str(t_id),
        "timezone": tenant_tz,
        "year_month": target_ym,
        "target_year_month": target_ym,
        "months_evaluated": months_evaluated,
        "employees_processed": int(last_summary.get("employees_processed", 0)),
        "leave_types_processed": int(last_summary.get("leave_types_processed", 0)),
        "credited_count": credited_count,
        "skipped_count": skipped_count,
        "total_days_credited": str(total_days_credited.quantize(Decimal("0.01"))),
    }


async def resolve_carry_forward_years_for_tenant(
    db: AsyncSession,
    tenant_id: UUID | str,
    *,
    from_year: int | None = None,
    to_year: int | None = None,
    scheduled_at_utc: datetime | str | None = None,
) -> tuple[int, int, str]:
    """
    Derives `(from_year, to_year, tenant_tz)` from `scheduled_at_utc` in the tenant's
    IANA timezone when explicit years are omitted, preserving explicit overrides.
    """
    t_id = UUID(str(tenant_id))
    tenant_tz = await resolve_accrual_tenant_timezone(db, t_id)
    if from_year is not None and to_year is not None:
        return from_year, to_year, tenant_tz

    utc_dt = _parse_utc_instant(scheduled_at_utc)
    local_dt = utc_dt.astimezone(ZoneInfo(tenant_tz))
    resolved_to = to_year if to_year is not None else local_dt.year
    resolved_from = from_year if from_year is not None else resolved_to - 1
    return resolved_from, resolved_to, tenant_tz


async def run_year_end_carry_forward(
    db: AsyncSession,
    tenant_id: UUID | str,
    from_year: int,
    to_year: int,
    actor_id: UUID | str | None = None,
) -> dict[str, Any]:
    """
    Rolls balances from `from_year` to `to_year`:
    1. Idempotently initializes `to_year` balances using the shared
       `init-balance:{employee_id}:{leave_type_id}:{to_year}` key (`upfront` credits
       `annual_allowance_days`; `monthly` initializes `0.00`).
    2. Computes remaining `from_year` balance capped at `leave_type.carry_forward_cap_days`,
       writes an idempotent `entry_type='carry_forward'` ledger row with
       `delta_allocated = carry_days`, and updates `to_year.carried_forward_days`.

    Does not commit; caller controls transaction commit.
    """
    if to_year != from_year + 1:
        raise ValueError(
            f"Invalid carry-forward years ({from_year} -> {to_year}): to_year must equal from_year + 1."
        )
    if from_year < 2000 or to_year > 2100:
        raise ValueError(f"Years ({from_year} -> {to_year}) out of supported range 2000..2100.")

    t_id = UUID(str(tenant_id))
    actor_uuid = UUID(str(actor_id)) if actor_id else None

    active_types = list(
        (
            await db.execute(
                select(LeaveType)
                .where(LeaveType.tenant_id == t_id, LeaveType.is_active.is_(True))
                .order_by(LeaveType.id.asc())
            )
        )
        .scalars()
        .all()
    )

    employees = list(
        (
            await db.execute(
                select(Employee)
                .where(
                    Employee.tenant_id == t_id,
                    Employee.status.in_(ELIGIBLE_EMPLOYEE_STATUSES),
                )
                .order_by(Employee.id.asc())
            )
        )
        .scalars()
        .all()
    )

    initialized_count = 0
    carried_count = 0
    skipped_count = 0
    total_days_carried = Decimal("0.00")

    for emp in employees:
        for lt in active_types:
            # Step 1: Ensure to_year balance exists and lock it FOR UPDATE
            await db.execute(
                pg_insert(LeaveBalance)
                .values(
                    tenant_id=t_id,
                    employee_id=emp.id,
                    leave_type_id=lt.id,
                    year=to_year,
                    allocated_days=Decimal("0.00"),
                    carried_forward_days=Decimal("0.00"),
                    reserved_days=Decimal("0.00"),
                    used_days=Decimal("0.00"),
                )
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "employee_id", "leave_type_id", "year"]
                )
            )
            bal_to = (
                await db.execute(
                    select(LeaveBalance)
                    .where(
                        LeaveBalance.tenant_id == t_id,
                        LeaveBalance.employee_id == emp.id,
                        LeaveBalance.leave_type_id == lt.id,
                        LeaveBalance.year == to_year,
                    )
                    .with_for_update()
                )
            ).scalar_one()

            # Shared idempotency key with initialize_employee_leave_balances()
            initial_alloc = (
                Decimal(str(lt.annual_allowance_days)).quantize(Decimal("0.01"))
                if lt.accrual_mode == "upfront"
                else Decimal("0.00")
            )
            init_key = f"init-balance:{emp.id}:{lt.id}:{to_year}"
            init_ledger_id = (
                await db.execute(
                    pg_insert(LeaveLedger)
                    .values(
                        tenant_id=t_id,
                        employee_id=emp.id,
                        leave_type_id=lt.id,
                        balance_id=bal_to.id,
                        year=to_year,
                        entry_type="accrual",
                        delta_allocated=initial_alloc,
                        delta_reserved=Decimal("0.00"),
                        delta_used=Decimal("0.00"),
                        reference_type="year_end_carry_forward",
                        reference_id=None,
                        note=f"Initial {to_year} {lt.code} balance ({lt.accrual_mode} accrual)",
                        actor_id=actor_uuid,
                        idempotency_key=init_key,
                    )
                    .on_conflict_do_nothing()
                    .returning(LeaveLedger.id)
                )
            ).scalar_one_or_none()

            if init_ledger_id is not None:
                bal_to.allocated_days = (
                    Decimal(str(bal_to.allocated_days)) + initial_alloc
                ).quantize(Decimal("0.01"))
                initialized_count += 1

            # Step 2: Carry forward capped remaining balance from `from_year`
            cap = Decimal(str(lt.carry_forward_cap_days)).quantize(Decimal("0.01"))
            if cap <= Decimal("0.00"):
                continue

            bal_from = (
                await db.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.tenant_id == t_id,
                        LeaveBalance.employee_id == emp.id,
                        LeaveBalance.leave_type_id == lt.id,
                        LeaveBalance.year == from_year,
                    )
                )
            ).scalar_one_or_none()
            if bal_from is None:
                continue

            remaining = (
                Decimal(str(bal_from.allocated_days))
                + Decimal(str(bal_from.carried_forward_days))
                - Decimal(str(bal_from.reserved_days))
                - Decimal(str(bal_from.used_days))
            )
            if remaining <= Decimal("0.00"):
                continue

            carry_days = min(remaining, cap).quantize(Decimal("0.01"))
            cf_key = f"carry-forward:{emp.id}:{lt.id}:{from_year}:{to_year}"
            cf_ledger_id = (
                await db.execute(
                    pg_insert(LeaveLedger)
                    .values(
                        tenant_id=t_id,
                        employee_id=emp.id,
                        leave_type_id=lt.id,
                        balance_id=bal_to.id,
                        year=to_year,
                        entry_type="carry_forward",
                        delta_allocated=carry_days,
                        delta_reserved=Decimal("0.00"),
                        delta_used=Decimal("0.00"),
                        reference_type="year_end_carry_forward",
                        reference_id=bal_from.id,
                        note=f"Carry forward from {from_year} to {to_year} (cap {cap})",
                        actor_id=actor_uuid,
                        idempotency_key=cf_key,
                    )
                    .on_conflict_do_nothing()
                    .returning(LeaveLedger.id)
                )
            ).scalar_one_or_none()

            if cf_ledger_id is None:
                skipped_count += 1
                continue

            bal_to.carried_forward_days = (
                Decimal(str(bal_to.carried_forward_days)) + carry_days
            ).quantize(Decimal("0.01"))
            carried_count += 1
            total_days_carried += carry_days

    await db.flush()

    summary: dict[str, Any] = {
        "tenant_id": str(t_id),
        "from_year": from_year,
        "to_year": to_year,
        "employees_processed": len(employees),
        "initialized_count": initialized_count,
        "carried_count": carried_count,
        "skipped_count": skipped_count,
        "total_days_carried": str(total_days_carried.quantize(Decimal("0.01"))),
    }

    await write_audit(
        db,
        tenant_id=t_id,
        actor_id=actor_uuid,
        action="leave.year_end_carry_forward_completed",
        target_type="leave_carry_forward",
        target_id=f"{from_year}->{to_year}",
        details=summary,
    )
    return summary
