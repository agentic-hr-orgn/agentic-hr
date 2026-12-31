"""
Sandboxed Temporal Workflow for Stage 8 Bulk CV Intake & DocuVerify (ADR 019).

Design invariants:
- Strictly sandboxed (`sandboxed=True`) using `with workflow.unsafe.imports_passed_through():`.
- Bounded concurrency `1..10` (default `10`) across per-CV `process_single_cv_activity` calls.
- Settles all concurrent activities via `asyncio.gather(..., return_exceptions=True)` so one
  failing CV NEVER cancels remaining batch items or skips `enqueue_cv_batch_sheets_sync_activity`.
- Zero forbidden demo tokens in workflow or activity identifiers.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        CVBatchSheetsSyncRequest,
        CVSingleProcessRequest,
        enqueue_cv_batch_sheets_sync_activity,
        process_single_cv_activity,
    )

CV_BATCH_ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)

CV_SHEETS_SYNC_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
)


@dataclass
class CVBatchItemInput:
    """Single queued CV artifact reference passed into `CVBatchIngestionWorkflow`."""

    filename: str
    storage_provider: str
    storage_key: str
    sha256_hex: str
    mime_type: str
    size_bytes: int


@dataclass
class CVBatchWorkflowInput:
    """Input payload for `CVBatchIngestionWorkflow`."""

    tenant_id: str
    job_id: str
    batch_id: str
    actor_user_id: str | None = None
    source_posting_id: str | None = None
    source_channel: str | None = None
    items: list[CVBatchItemInput] = field(default_factory=list)
    concurrency: int = 10


@workflow.defn
class CVBatchIngestionWorkflow:
    """
    Executes bounded-concurrency (<= 10) DocuVerify processing per CV, isolates
    individual item failures via `return_exceptions=True`, and enqueues created
    applications to the Recruitment Pipeline Google Sheet tab in chunks of 50.
    """

    @workflow.run
    async def run(self, payload: CVBatchWorkflowInput) -> dict[str, Any]:
        limit = max(1, min(10, int(payload.concurrency)))
        semaphore = asyncio.Semaphore(limit)

        async def _execute_one(item: CVBatchItemInput) -> dict[str, Any]:
            async with semaphore:
                req = CVSingleProcessRequest(
                    tenant_id=payload.tenant_id,
                    job_id=payload.job_id,
                    batch_id=payload.batch_id,
                    filename=item.filename,
                    storage_provider=item.storage_provider,
                    storage_key=item.storage_key,
                    sha256_hex=item.sha256_hex,
                    mime_type=item.mime_type,
                    size_bytes=item.size_bytes,
                    actor_user_id=payload.actor_user_id,
                    source_posting_id=payload.source_posting_id,
                    source_channel=payload.source_channel,
                )
                return await workflow.execute_activity(
                    process_single_cv_activity,
                    req,
                    start_to_close_timeout=timedelta(seconds=90),
                    retry_policy=CV_BATCH_ACTIVITY_RETRY_POLICY,
                )

        tasks = [_execute_one(item) for item in payload.items]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        sheets_rows: list[dict[str, Any]] = []
        candidate_ids: list[str] = []
        processed = 0
        failed = 0
        for result in results:
            if isinstance(result, BaseException):
                failed += 1
                workflow.logger.warning(
                    "CVBatchIngestionWorkflow isolated item failure for batch=%s: %s",
                    payload.batch_id,
                    type(result).__name__,
                )
                continue
            if isinstance(result, dict) and result.get("ok"):
                processed += 1
                raw_sheet_row = result.get("sheets_row")
                if isinstance(raw_sheet_row, dict):
                    sheets_rows.append(raw_sheet_row)
                raw_cand_id = result.get("candidate_id")
                if raw_cand_id:
                    candidate_ids.append(str(raw_cand_id))
            else:
                failed += 1

        sheets_sync_res = await workflow.execute_activity(
            enqueue_cv_batch_sheets_sync_activity,
            CVBatchSheetsSyncRequest(
                tenant_id=payload.tenant_id,
                batch_id=payload.batch_id,
                rows=sheets_rows,
                chunk_size=50,
                candidate_ids=candidate_ids,
            ),
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=CV_SHEETS_SYNC_RETRY_POLICY,
        )

        return {
            "batch_id": payload.batch_id,
            "job_id": payload.job_id,
            "queued": len(payload.items),
            "processed": processed,
            "failed": failed,
            "sheets_enqueued": int(sheets_sync_res.get("enqueued", 0))
            if isinstance(sheets_sync_res, dict)
            else 0,
            "status": "completed_with_errors" if failed > 0 else "completed",
        }
