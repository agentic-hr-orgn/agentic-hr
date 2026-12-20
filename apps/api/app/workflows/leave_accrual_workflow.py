"""
Sandboxed Temporal Workflows for Monthly Leave Accrual & Year-End Carry-Forward
(Stage 6 Prompt 2, Sprint 4 Prompt 4.3: P2-17 & P3-27).

Keyset-paginates active, non-suspended tenants via `list_active_tenant_ids_page_activity`
(`concurrency=10`, `continue_as_new` after 50 pages) and derives `scheduled_at_iso`
deterministically from:
1. Explicit optional `scheduled_at_iso` workflow input (backfills).
2. `TemporalScheduledStartTime` search attribute (`typed_search_attributes` / `search_attributes`).
3. `workflow.info().start_time` (fallback `workflow.now()`).

Per-tenant IANA timezone conversion and same-year catch-up crediting execute inside the
tenant activity (`leave_accrual_service.py`) -- zero hard-coded UTC+05:00 offsets here.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        TenantCarryForwardRequest,
        TenantMonthlyAccrualRequest,
        TenantPageRequest,
        TenantPageResponse,
        list_active_tenant_ids_page_activity,
        run_tenant_carry_forward_activity,
        run_tenant_monthly_accrual_activity,
    )

ACCRUAL_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)

TEMPORAL_SCHEDULED_START_TIME_KEY = SearchAttributeKey.for_datetime("TemporalScheduledStartTime")


def _normalize_dt_to_utc_iso(value: datetime | str) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = f"{cleaned[:-1]}+00:00"
        dt = datetime.fromisoformat(cleaned)
    else:
        dt = value
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _resolve_scheduled_at_utc_iso(explicit_scheduled_at_iso: str | None) -> str:
    """Deterministically derives the workflow's scheduled UTC instant without wall-clock drift."""
    if explicit_scheduled_at_iso is not None and explicit_scheduled_at_iso.strip():
        return _normalize_dt_to_utc_iso(explicit_scheduled_at_iso)

    info = workflow.info()
    typed_val = info.typed_search_attributes.get(TEMPORAL_SCHEDULED_START_TIME_KEY)
    if isinstance(typed_val, datetime):
        return _normalize_dt_to_utc_iso(typed_val)

    raw_vals = info.search_attributes.get("TemporalScheduledStartTime")
    if raw_vals:
        first_val = raw_vals[0]
        if isinstance(first_val, (datetime, str)):
            return _normalize_dt_to_utc_iso(first_val)

    start_time = info.start_time
    if isinstance(start_time, datetime):
        return _normalize_dt_to_utc_iso(start_time)

    return _normalize_dt_to_utc_iso(workflow.now())


@dataclass
class LeaveAccrualWorkflowInput:
    """Optional workflow input for deterministic period, backfill, paging, or tenant targeting."""

    year_month: str | None = None
    tenant_ids: list[str] | None = None
    actor_id: str | None = None
    scheduled_at_iso: str | None = None
    catchup_months: int | None = None
    page_size: int = 200
    after_tenant_id: str | None = None
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    pages_processed_so_far: int = 0
    tenants_processed_so_far: int = 0
    credited_count_so_far: int = 0
    skipped_count_so_far: int = 0
    failed_tenants_count_so_far: int = 0


@dataclass
class LeaveCarryForwardWorkflowInput:
    """Optional workflow input for deterministic year rollover, paging, or tenant targeting."""

    from_year: int | None = None
    to_year: int | None = None
    tenant_ids: list[str] | None = None
    actor_id: str | None = None
    scheduled_at_iso: str | None = None
    page_size: int = 200
    after_tenant_id: str | None = None
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    pages_processed_so_far: int = 0
    tenants_processed_so_far: int = 0
    initialized_count_so_far: int = 0
    carried_count_so_far: int = 0
    skipped_count_so_far: int = 0
    failed_tenants_count_so_far: int = 0


@workflow.defn
class LeaveAccrualWorkflow:
    """
    Sandboxed monthly workflow crediting `annual_allowance_days / 12` for `monthly`
    leave types across all active tenants via keyset pagination and tenant timezones.
    """

    @workflow.run
    async def run(self, inp: LeaveAccrualWorkflowInput | None = None) -> dict[str, Any]:
        effective = inp or LeaveAccrualWorkflowInput()
        scheduled_at_iso = _resolve_scheduled_at_utc_iso(effective.scheduled_at_iso)

        cursor = effective.after_tenant_id
        pages_this_run = 0
        pages_processed = effective.pages_processed_so_far
        tenants_processed = effective.tenants_processed_so_far
        credited_count = effective.credited_count_so_far
        skipped_count = effective.skipped_count_so_far
        failed_tenants_count = effective.failed_tenants_count_so_far
        failed_tenants: list[dict[str, str]] = []
        last_target_ym: str | None = effective.year_month

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        async def _accrue_one(
            t_id: str, semaphore: asyncio.Semaphore = sem
        ) -> tuple[str, dict[str, Any] | Exception]:
            async with semaphore:
                try:
                    summary = await workflow.execute_activity(
                        run_tenant_monthly_accrual_activity,
                        TenantMonthlyAccrualRequest(
                            tenant_id=t_id,
                            year_month=effective.year_month,
                            scheduled_at_iso=scheduled_at_iso,
                            catchup_months=effective.catchup_months,
                            actor_id=effective.actor_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=ACCRUAL_RETRY_POLICY,
                    )
                    return t_id, summary
                except Exception as exc:
                    return t_id, exc

        if effective.tenant_ids is not None:
            results = await asyncio.gather(*(_accrue_one(tid) for tid in effective.tenant_ids))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(
                        "Monthly leave accrual failed for tenant_id=%s (%s)",
                        tid,
                        type(outcome).__name__,
                    )
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_processed += 1
                    credited_count += int(outcome.get("credited_count", 0))
                    skipped_count += int(outcome.get("skipped_count", 0))
                    if outcome.get("target_year_month"):
                        last_target_ym = str(outcome["target_year_month"])
            pages_processed += 1 if effective.tenant_ids else 0
        else:
            while True:
                page: TenantPageResponse = await workflow.execute_activity(
                    list_active_tenant_ids_page_activity,
                    TenantPageRequest(
                        limit=effective.page_size,
                        after_tenant_id=cursor,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=ACCRUAL_RETRY_POLICY,
                )
                if not page.tenant_ids:
                    break

                results = await asyncio.gather(*(_accrue_one(tid) for tid in page.tenant_ids))
                for tid, outcome in results:
                    if isinstance(outcome, BaseException):
                        workflow.logger.error(
                            "Monthly leave accrual failed for tenant_id=%s (%s)",
                            tid,
                            type(outcome).__name__,
                        )
                        failed_tenants_count += 1
                        failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                    else:
                        tenants_processed += 1
                        credited_count += int(outcome.get("credited_count", 0))
                        skipped_count += int(outcome.get("skipped_count", 0))
                        if outcome.get("target_year_month"):
                            last_target_ym = str(outcome["target_year_month"])

                pages_this_run += 1
                pages_processed += 1
                if page.next_after is None:
                    break
                cursor = page.next_after

                if pages_this_run >= effective.max_pages_before_continue:
                    workflow.continue_as_new(
                        LeaveAccrualWorkflowInput(
                            year_month=effective.year_month,
                            actor_id=effective.actor_id,
                            scheduled_at_iso=scheduled_at_iso,
                            catchup_months=effective.catchup_months,
                            page_size=effective.page_size,
                            after_tenant_id=cursor,
                            max_concurrency=effective.max_concurrency,
                            max_pages_before_continue=effective.max_pages_before_continue,
                            pages_processed_so_far=pages_processed,
                            tenants_processed_so_far=tenants_processed,
                            credited_count_so_far=credited_count,
                            skipped_count_so_far=skipped_count,
                            failed_tenants_count_so_far=failed_tenants_count,
                        )
                    )

        return {
            "year_month": last_target_ym or scheduled_at_iso[:7],
            "scheduled_at_iso": scheduled_at_iso,
            "pages_processed": pages_processed,
            "tenants_processed": tenants_processed,
            "credited_count": credited_count,
            "skipped_count": skipped_count,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }


@workflow.defn
class LeaveCarryForwardWorkflow:
    """
    Sandboxed annual workflow rolling capped remaining balances from `from_year` into
    `to_year` and initializing `to_year` balances across all active tenants via keyset paging.
    """

    @workflow.run
    async def run(self, inp: LeaveCarryForwardWorkflowInput | None = None) -> dict[str, Any]:
        effective = inp or LeaveCarryForwardWorkflowInput()
        scheduled_at_iso = _resolve_scheduled_at_utc_iso(effective.scheduled_at_iso)

        cursor = effective.after_tenant_id
        pages_this_run = 0
        pages_processed = effective.pages_processed_so_far
        tenants_processed = effective.tenants_processed_so_far
        initialized_count = effective.initialized_count_so_far
        carried_count = effective.carried_count_so_far
        skipped_count = effective.skipped_count_so_far
        failed_tenants_count = effective.failed_tenants_count_so_far
        failed_tenants: list[dict[str, str]] = []
        last_from_year = effective.from_year
        last_to_year = effective.to_year

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        async def _roll_one(
            t_id: str, semaphore: asyncio.Semaphore = sem
        ) -> tuple[str, dict[str, Any] | Exception]:
            async with semaphore:
                try:
                    summary = await workflow.execute_activity(
                        run_tenant_carry_forward_activity,
                        TenantCarryForwardRequest(
                            tenant_id=t_id,
                            from_year=effective.from_year,
                            to_year=effective.to_year,
                            scheduled_at_iso=scheduled_at_iso,
                            actor_id=effective.actor_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=ACCRUAL_RETRY_POLICY,
                    )
                    return t_id, summary
                except Exception as exc:
                    return t_id, exc

        if effective.tenant_ids is not None:
            results = await asyncio.gather(*(_roll_one(tid) for tid in effective.tenant_ids))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(
                        "Year-end leave carry-forward failed for tenant_id=%s (%s)",
                        tid,
                        type(outcome).__name__,
                    )
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_processed += 1
                    initialized_count += int(outcome.get("initialized_count", 0))
                    carried_count += int(outcome.get("carried_count", 0))
                    skipped_count += int(outcome.get("skipped_count", 0))
                    if outcome.get("from_year") is not None:
                        last_from_year = int(outcome["from_year"])
                    if outcome.get("to_year") is not None:
                        last_to_year = int(outcome["to_year"])
            pages_processed += 1 if effective.tenant_ids else 0
        else:
            while True:
                page: TenantPageResponse = await workflow.execute_activity(
                    list_active_tenant_ids_page_activity,
                    TenantPageRequest(
                        limit=effective.page_size,
                        after_tenant_id=cursor,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=ACCRUAL_RETRY_POLICY,
                )
                if not page.tenant_ids:
                    break

                results = await asyncio.gather(*(_roll_one(tid) for tid in page.tenant_ids))
                for tid, outcome in results:
                    if isinstance(outcome, BaseException):
                        workflow.logger.error(
                            "Year-end leave carry-forward failed for tenant_id=%s (%s)",
                            tid,
                            type(outcome).__name__,
                        )
                        failed_tenants_count += 1
                        failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                    else:
                        tenants_processed += 1
                        initialized_count += int(outcome.get("initialized_count", 0))
                        carried_count += int(outcome.get("carried_count", 0))
                        skipped_count += int(outcome.get("skipped_count", 0))
                        if outcome.get("from_year") is not None:
                            last_from_year = int(outcome["from_year"])
                        if outcome.get("to_year") is not None:
                            last_to_year = int(outcome["to_year"])

                pages_this_run += 1
                pages_processed += 1
                if page.next_after is None:
                    break
                cursor = page.next_after

                if pages_this_run >= effective.max_pages_before_continue:
                    workflow.continue_as_new(
                        LeaveCarryForwardWorkflowInput(
                            from_year=effective.from_year,
                            to_year=effective.to_year,
                            actor_id=effective.actor_id,
                            scheduled_at_iso=scheduled_at_iso,
                            page_size=effective.page_size,
                            after_tenant_id=cursor,
                            max_concurrency=effective.max_concurrency,
                            max_pages_before_continue=effective.max_pages_before_continue,
                            pages_processed_so_far=pages_processed,
                            tenants_processed_so_far=tenants_processed,
                            initialized_count_so_far=initialized_count,
                            carried_count_so_far=carried_count,
                            skipped_count_so_far=skipped_count,
                            failed_tenants_count_so_far=failed_tenants_count,
                        )
                    )

        fallback_to = int(scheduled_at_iso[:4])
        resolved_to = last_to_year if last_to_year is not None else fallback_to
        resolved_from = last_from_year if last_from_year is not None else resolved_to - 1
        return {
            "from_year": resolved_from,
            "to_year": resolved_to,
            "scheduled_at_iso": scheduled_at_iso,
            "pages_processed": pages_processed,
            "tenants_processed": tenants_processed,
            "initialized_count": initialized_count,
            "carried_count": carried_count,
            "skipped_count": skipped_count,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }
