"""
Sandboxed Daily Temporal Workflow for Employee Document Expiry Scanning (Stage 4 Prompt 5, P2-17).

Keyset-paginates active, non-suspended tenants via `list_active_tenant_ids_page_activity`
(`public.active_tenant_ids_page`), executes per-tenant expiry scans with bounded concurrency
(10), isolates per-tenant failures, and calls `workflow.continue_as_new` after 50 pages.
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        TenantExpiryScanRequest,
        TenantPageRequest,
        TenantPageResponse,
        list_active_tenant_ids_page_activity,
        scan_tenant_expiring_documents_activity,
    )

SCAN_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)


@dataclass
class DocumentExpiryScanInput:
    """Optional workflow input allowing deterministic reference date, paging, or tenant targeting."""

    reference_date_iso: str | None = None
    tenant_ids: list[str] | None = None
    send_emails: bool = True
    page_size: int = 200
    after_tenant_id: str | None = None
    max_concurrency: int = 10
    max_pages_before_continue: int = 50
    pages_processed_so_far: int = 0
    tenants_scanned_so_far: int = 0
    alerts_created_so_far: int = 0
    alerts_deduplicated_so_far: int = 0
    emails_sent_so_far: int = 0
    emails_skipped_so_far: int = 0
    failed_tenants_count_so_far: int = 0


@workflow.defn
class DocumentExpiryScanWorkflow:
    """
    Sandboxed (deterministic) daily workflow scanning active tenants for expiring
    employee documents at 30, 7, and 1-day thresholds in Asia/Karachi (UTC+05:00).
    """

    @workflow.run
    async def run(self, inp: DocumentExpiryScanInput | None = None) -> dict[str, Any]:
        effective = inp or DocumentExpiryScanInput()

        # Deterministic Asia/Karachi (UTC+05:00, no DST) date derived from workflow.now()
        if effective.reference_date_iso:
            ref_date_iso = effective.reference_date_iso
        else:
            ref_date_iso = (workflow.now() + timedelta(hours=5)).date().isoformat()

        cursor = effective.after_tenant_id
        pages_this_run = 0
        pages_processed = effective.pages_processed_so_far
        tenants_scanned = effective.tenants_scanned_so_far
        alerts_created = effective.alerts_created_so_far
        alerts_deduplicated = effective.alerts_deduplicated_so_far
        emails_sent = effective.emails_sent_so_far
        emails_skipped = effective.emails_skipped_so_far
        failed_tenants_count = effective.failed_tenants_count_so_far
        failed_tenants: list[dict[str, str]] = []

        sem = asyncio.Semaphore(max(1, effective.max_concurrency))

        async def _scan_one(
            t_id: str, semaphore: asyncio.Semaphore = sem
        ) -> tuple[str, dict[str, Any] | Exception]:
            async with semaphore:
                try:
                    summary = await workflow.execute_activity(
                        scan_tenant_expiring_documents_activity,
                        TenantExpiryScanRequest(
                            tenant_id=t_id,
                            reference_date_iso=ref_date_iso,
                            send_emails=effective.send_emails,
                        ),
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=SCAN_RETRY_POLICY,
                    )
                    return t_id, summary
                except Exception as exc:
                    return t_id, exc

        if effective.tenant_ids is not None:
            results = await asyncio.gather(*(_scan_one(tid) for tid in effective.tenant_ids))
            for tid, outcome in results:
                if isinstance(outcome, BaseException):
                    workflow.logger.error(
                        "Document expiry scan failed for tenant_id=%s (%s)",
                        tid,
                        type(outcome).__name__,
                    )
                    failed_tenants_count += 1
                    failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                else:
                    tenants_scanned += 1
                    alerts_created += int(outcome.get("alerts_created", 0))
                    alerts_deduplicated += int(outcome.get("alerts_deduplicated", 0))
                    emails_sent += int(outcome.get("emails_sent", 0))
                    emails_skipped += int(outcome.get("emails_skipped", 0))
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
                    retry_policy=SCAN_RETRY_POLICY,
                )
                if not page.tenant_ids:
                    break

                results = await asyncio.gather(*(_scan_one(tid) for tid in page.tenant_ids))
                for tid, outcome in results:
                    if isinstance(outcome, BaseException):
                        workflow.logger.error(
                            "Document expiry scan failed for tenant_id=%s (%s)",
                            tid,
                            type(outcome).__name__,
                        )
                        failed_tenants_count += 1
                        failed_tenants.append({"tenant_id": tid, "error": str(outcome)})
                    else:
                        tenants_scanned += 1
                        alerts_created += int(outcome.get("alerts_created", 0))
                        alerts_deduplicated += int(outcome.get("alerts_deduplicated", 0))
                        emails_sent += int(outcome.get("emails_sent", 0))
                        emails_skipped += int(outcome.get("emails_skipped", 0))

                pages_this_run += 1
                pages_processed += 1
                if page.next_after is None:
                    break
                cursor = page.next_after

                if pages_this_run >= effective.max_pages_before_continue:
                    workflow.continue_as_new(
                        DocumentExpiryScanInput(
                            reference_date_iso=ref_date_iso,
                            send_emails=effective.send_emails,
                            page_size=effective.page_size,
                            after_tenant_id=cursor,
                            max_concurrency=effective.max_concurrency,
                            max_pages_before_continue=effective.max_pages_before_continue,
                            pages_processed_so_far=pages_processed,
                            tenants_scanned_so_far=tenants_scanned,
                            alerts_created_so_far=alerts_created,
                            alerts_deduplicated_so_far=alerts_deduplicated,
                            emails_sent_so_far=emails_sent,
                            emails_skipped_so_far=emails_skipped,
                            failed_tenants_count_so_far=failed_tenants_count,
                        )
                    )

        return {
            "reference_date": ref_date_iso,
            "pages_processed": pages_processed,
            "tenants_scanned": tenants_scanned,
            "alerts_created": alerts_created,
            "alerts_deduplicated": alerts_deduplicated,
            "emails_sent": emails_sent,
            "emails_skipped": emails_skipped,
            "failed_tenants_count": failed_tenants_count,
            "failed_tenants": failed_tenants,
        }
