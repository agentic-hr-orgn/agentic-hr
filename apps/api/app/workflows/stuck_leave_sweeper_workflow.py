"""
Sandboxed 15-Minute Stuck Leave Request Sweeper Workflow (Sprint 4 Prompt 4.3: P2-17, P2-19).

Keyset-paginates active, non-suspended tenants via `list_active_tenant_ids_page_activity`
(`concurrency=10`, `continue_as_new` after 50 pages) and invokes
`sweep_tenant_stuck_leaves_activity` per tenant with isolated failure collection.
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        TenantLeaveSweepRequest,
        TenantPageRequest,
        TenantPageResponse,
        list_active_tenant_ids_page_activity,
        sweep_tenant_stuck_leaves_activity,
    )

SWEEPER_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)


@dataclass
class StuckLeaveSweeperInput:
    """Parameters for keyset-paginated stuck-leave sweeping."""

    default_expiry_hours: float = 72.0
    tenant_ids: list[str] | None = None
    page_size: int = 200
    after_tenant_id: str | None = None
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    pages_processed_so_far: int = 0
    tenants_swept_so_far: int = 0
    expired_count_so_far: int = 0
    restarted_count_so_far: int = 0
    drifts_detected_so_far: int = 0
    failed_tenants_count_so_far: int = 0


@workflow.defn
class StuckLeaveRequestSweeperWorkflow:
    """
    Scheduled every 15 minutes (`ScheduleOverlapPolicy.SKIP`) to expire overdue pending
    leave requests, restart missing/closed in-window workflows, and report balance
    reservation drift across all active tenants without mutating `reserved_days`.
    """

    @workflow.run
    async def run(self, inp: StuckLeaveSweeperInput | None = None) -> dict[str, Any]:
        effective = inp or StuckLeaveSweeperInput()

        cursor = effective.after_tenant_id
        pages_this_run = 0
        pages_processed = effective.pages_processed_so_far
        tenants_swept = effective.tenants_swept_so_far
        expired_count = effective.expired_count_so_far
        restarted_count = effective.restarted_count_so_far
        drifts_detected = effective.drifts_detected_so_far
        failed_tenants_count = effective.failed_tenants_count_so_far
        failed_tenants: list[dict[str, str]] = []

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        async def _sweep_one(
            t_id: str, semaphore: asyncio.Semaphore = sem
        ) -> tuple[str, dict[str, Any] | Exception]:
            async with semaphore:
                try:
                    summary = await workflow.execute_activity(
                        sweep_tenant_stuck_leaves_activity,
                        TenantLeaveSweepRequest(
                            tenant_id=t_id,
                            default_expiry_hours=effective.default_expiry_hours,
                        ),
                        start_to_close_timeout=timedelta(minutes=3),
                        retry_policy=SWEEPER_RETRY_POLICY,
                    )
                    return t_id, summary
                except Exception as exc:
                    return t_id, exc

        if effective.tenant_ids is not None:
            results = await asyncio.gather(*(_sweep_one(tid) for tid in effective.tenant_ids))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(
                        "Stuck-leave sweep failed for tenant_id=%s (%s)",
                        tid,
                        type(outcome).__name__,
                    )
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_swept += 1
                    expired_count += int(outcome.get("expired_count", 0))
                    restarted_count += int(outcome.get("restarted_count", 0))
                    drifts_detected += int(outcome.get("drifts_detected", 0))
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
                    retry_policy=SWEEPER_RETRY_POLICY,
                )
                if not page.tenant_ids:
                    break

                results = await asyncio.gather(*(_sweep_one(tid) for tid in page.tenant_ids))
                for tid, outcome in results:
                    if isinstance(outcome, BaseException):
                        workflow.logger.error(
                            "Stuck-leave sweep failed for tenant_id=%s (%s)",
                            tid,
                            type(outcome).__name__,
                        )
                        failed_tenants_count += 1
                        failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                    else:
                        tenants_swept += 1
                        expired_count += int(outcome.get("expired_count", 0))
                        restarted_count += int(outcome.get("restarted_count", 0))
                        drifts_detected += int(outcome.get("drifts_detected", 0))

                pages_this_run += 1
                pages_processed += 1
                if page.next_after is None:
                    break
                cursor = page.next_after

                if pages_this_run >= effective.max_pages_before_continue:
                    workflow.continue_as_new(
                        StuckLeaveSweeperInput(
                            default_expiry_hours=effective.default_expiry_hours,
                            page_size=effective.page_size,
                            after_tenant_id=cursor,
                            max_concurrency=effective.max_concurrency,
                            max_pages_before_continue=effective.max_pages_before_continue,
                            pages_processed_so_far=pages_processed,
                            tenants_swept_so_far=tenants_swept,
                            expired_count_so_far=expired_count,
                            restarted_count_so_far=restarted_count,
                            drifts_detected_so_far=drifts_detected,
                            failed_tenants_count_so_far=failed_tenants_count,
                        )
                    )

        return {
            "pages_processed": pages_processed,
            "tenants_swept": tenants_swept,
            "expired_count": expired_count,
            "restarted_count": restarted_count,
            "drifts_detected": drifts_detected,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }
