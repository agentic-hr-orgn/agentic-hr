"""
Sandboxed Temporal Fan-Out Workflows for Google Sheets Sync Queue & Nightly Drift Reconcile.

Uses keyset pagination (`p_after` UUID cursor) over Migration 0024's narrow SECURITY DEFINER
functions (`sheets_sync_due_tenant_ids` and `sheets_reconcile_due_tenant_ids`) with zero
500-tenant cap, bounded per-page concurrency (10), and `continue_as_new` after 50 pages.
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        SheetsTenantPageRequest,
        TenantSheetsReconcileRequest,
        TenantSheetsSyncRequest,
        discover_sheets_reconcile_due_tenants_activity,
        discover_sheets_sync_due_tenants_activity,
        process_tenant_sheets_queue_activity,
        reconcile_tenant_sheets_activity,
    )

SHEETS_DISCOVERY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)

SHEETS_SYNC_ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=4,
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
)

SHEETS_RECONCILE_ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=10),
)


@dataclass
class SheetsSyncFanoutInput:
    """Parameters for keyset-paginated Sheets sync fan-out."""

    page_size: int = 100
    after_tenant_id: str | None = None
    batch_size: int = 100
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    tenants_processed_so_far: int = 0
    rows_completed_so_far: int = 0
    failed_tenants_so_far: int = 0


@dataclass
class SheetsReconcileFanoutInput:
    """Parameters for keyset-paginated nightly Sheets drift reconcile fan-out."""

    page_size: int = 100
    after_tenant_id: str | None = None
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    tenants_processed_so_far: int = 0
    drifts_detected_so_far: int = 0
    failed_tenants_so_far: int = 0


@workflow.defn
class SheetsSyncFanoutWorkflow:
    """
    Scheduled every 2 minutes to drain `sheets_sync_queue` across all eligible tenants
    using keyset pagination and bounded concurrency.
    """

    @workflow.run
    async def run(self, inp: SheetsSyncFanoutInput | None = None) -> dict[str, Any]:
        effective = inp or SheetsSyncFanoutInput()
        cursor = effective.after_tenant_id
        pages_processed = 0
        tenants_processed = effective.tenants_processed_so_far
        rows_completed = effective.rows_completed_so_far
        failed_tenants_count = effective.failed_tenants_so_far
        failed_tenants: list[dict[str, str]] = []

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        while True:
            page: list[str] = await workflow.execute_activity(
                discover_sheets_sync_due_tenants_activity,
                SheetsTenantPageRequest(
                    limit=effective.page_size,
                    after_tenant_id=cursor,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=SHEETS_DISCOVERY_RETRY_POLICY,
            )
            if not page:
                break

            async def _run_tenant(
                t_id: str, semaphore: asyncio.Semaphore = sem
            ) -> tuple[str, dict[str, Any] | Exception]:
                async with semaphore:
                    try:
                        res = await workflow.execute_activity(
                            process_tenant_sheets_queue_activity,
                            TenantSheetsSyncRequest(
                                tenant_id=t_id,
                                batch_size=effective.batch_size,
                            ),
                            start_to_close_timeout=timedelta(minutes=5),
                            retry_policy=SHEETS_SYNC_ACTIVITY_RETRY_POLICY,
                        )
                        return t_id, res
                    except Exception as exc:
                        return t_id, exc

            results = await asyncio.gather(*(_run_tenant(tid) for tid in page))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(f"Sheets sync failed for tenant {tid}: {outcome}")
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_processed += 1
                    rows_completed += int(outcome.get("completed_count", 0))

            cursor = page[-1]
            pages_processed += 1
            if len(page) < effective.page_size:
                break

            if pages_processed >= effective.max_pages_before_continue:
                workflow.continue_as_new(
                    SheetsSyncFanoutInput(
                        page_size=effective.page_size,
                        after_tenant_id=cursor,
                        batch_size=effective.batch_size,
                        max_concurrency=effective.max_concurrency,
                        max_pages_before_continue=effective.max_pages_before_continue,
                        tenants_processed_so_far=tenants_processed,
                        rows_completed_so_far=rows_completed,
                        failed_tenants_so_far=failed_tenants_count,
                    )
                )

        return {
            "pages_processed": pages_processed,
            "tenants_processed": tenants_processed,
            "rows_completed": rows_completed,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }


@workflow.defn
class SheetsReconcileFanoutWorkflow:
    """
    Scheduled nightly at 02:00 Asia/Karachi to reconcile Google Sheets against
    authoritative `pub_employees` across all eligible tenants via keyset pagination.
    """

    @workflow.run
    async def run(self, inp: SheetsReconcileFanoutInput | None = None) -> dict[str, Any]:
        effective = inp or SheetsReconcileFanoutInput()
        cursor = effective.after_tenant_id
        pages_processed = 0
        tenants_processed = effective.tenants_processed_so_far
        drifts_detected = effective.drifts_detected_so_far
        failed_tenants_count = effective.failed_tenants_so_far
        failed_tenants: list[dict[str, str]] = []

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        while True:
            page: list[str] = await workflow.execute_activity(
                discover_sheets_reconcile_due_tenants_activity,
                SheetsTenantPageRequest(
                    limit=effective.page_size,
                    after_tenant_id=cursor,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=SHEETS_DISCOVERY_RETRY_POLICY,
            )
            if not page:
                break

            async def _run_tenant(
                t_id: str, semaphore: asyncio.Semaphore = sem
            ) -> tuple[str, dict[str, Any] | Exception]:
                async with semaphore:
                    try:
                        res = await workflow.execute_activity(
                            reconcile_tenant_sheets_activity,
                            TenantSheetsReconcileRequest(tenant_id=t_id),
                            start_to_close_timeout=timedelta(minutes=10),
                            retry_policy=SHEETS_RECONCILE_ACTIVITY_RETRY_POLICY,
                        )
                        return t_id, res
                    except Exception as exc:
                        return t_id, exc

            results = await asyncio.gather(*(_run_tenant(tid) for tid in page))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(f"Sheets reconcile failed for tenant {tid}: {outcome}")
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_processed += 1
                    drifts_detected += int(outcome.get("drifts_detected", 0))

            cursor = page[-1]
            pages_processed += 1
            if len(page) < effective.page_size:
                break

            if pages_processed >= effective.max_pages_before_continue:
                workflow.continue_as_new(
                    SheetsReconcileFanoutInput(
                        page_size=effective.page_size,
                        after_tenant_id=cursor,
                        max_concurrency=effective.max_concurrency,
                        max_pages_before_continue=effective.max_pages_before_continue,
                        tenants_processed_so_far=tenants_processed,
                        drifts_detected_so_far=drifts_detected,
                        failed_tenants_so_far=failed_tenants_count,
                    )
                )

        return {
            "pages_processed": pages_processed,
            "tenants_processed": tenants_processed,
            "drifts_detected": drifts_detected,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }
