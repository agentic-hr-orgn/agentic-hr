"""
Stage 8 Prompt 8.3 REST API Endpoints:
Bulk CV Intake, Batch Progress & SSE Streaming, Failure Queue & Non-Destructive Merge Review.

Mounted under:
- `/api/v1/jobs` (`jobs_router`)
- `/api/v1/merge-suggestions` (`merge_router`)
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    AuthenticatedUserContext,
    require_hr_head,
    require_owner_manager_or_hr_head,
)
from app.db.session import get_db
from app.schemas.recruitment import (
    ApplicationIntakeListResponse,
    CandidateMergeSuggestionListResponse,
    CandidateMergeSuggestionResponse,
    CVBatchProgressResponse,
    CVBatchUploadResponse,
    CVFailureStatusLiteral,
    IngestionFailureListResponse,
    IngestionFailureResponse,
    IngestionFailureRetryResponse,
    ManualCandidateEntryRequest,
    ManualCandidateEntryResponse,
    MergeSuggestionDecisionRequest,
    MergeSuggestionStatusLiteral,
)
from app.services.cv_ingestion_service import CVIngestionService

jobs_router = APIRouter()
merge_router = APIRouter()


@jobs_router.post(
    "/{job_id}/cvs/upload",
    response_model=CVBatchUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_job_cvs(
    job_id: UUID,
    files: list[UploadFile] = File(...),
    source_channel: str | None = Form(default=None),
    tracking_code: str | None = Form(default=None),
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CVBatchUploadResponse:
    """Uploads 1..500 CVs (<= 10 MB each), validates, scans, deduplicates & starts DocuVerify."""
    return await CVIngestionService.upload_cv_batch(
        db,
        current_user=current_user,
        job_id=job_id,
        files=files,
        source_channel=source_channel,
        tracking_code=tracking_code,
    )


@jobs_router.get(
    "/{job_id}/cv-batches/{batch_id}",
    response_model=CVBatchProgressResponse,
)
async def get_cv_batch_progress(
    job_id: UUID,
    batch_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CVBatchProgressResponse:
    """Returns current batch ingestion progress and accounting counters."""
    return await CVIngestionService.get_job_batch_progress(
        db,
        current_user=current_user,
        job_id=job_id,
        batch_id=batch_id,
    )


@jobs_router.get("/{job_id}/cv-batches/{batch_id}/events")
async def stream_cv_batch_events(
    job_id: UUID,
    batch_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Streams `event: progress` and terminal `event: complete` SSE updates for a CV batch."""
    await CVIngestionService.get_job_batch_progress(
        db,
        current_user=current_user,
        job_id=job_id,
        batch_id=batch_id,
    )
    tenant_uuid = UUID(str(current_user.tenant_id))
    return StreamingResponse(
        CVIngestionService.stream_batch_events(
            tenant_id=tenant_uuid,
            job_id=job_id,
            batch_id=batch_id,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@jobs_router.get(
    "/{job_id}/applications",
    response_model=ApplicationIntakeListResponse,
)
async def list_job_applications(
    job_id: UUID,
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ApplicationIntakeListResponse:
    """Lists parsed/review applications for a job requisition with minimized candidate fields."""
    return await CVIngestionService.list_job_applications(
        db,
        current_user=current_user,
        job_id=job_id,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )


@jobs_router.get(
    "/{job_id}/ingestion-failures",
    response_model=IngestionFailureListResponse,
)
async def list_job_ingestion_failures(
    job_id: UUID,
    status_filter: CVFailureStatusLiteral | None = Query(default=None, alias="status"),
    batch_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> IngestionFailureListResponse:
    """Lists per-file CV ingestion failures with aggregate open/resolved counts."""
    return await CVIngestionService.list_ingestion_failures(
        db,
        current_user=current_user,
        job_id=job_id,
        status_filter=status_filter,
        batch_id=batch_id,
        limit=limit,
        offset=offset,
    )


@jobs_router.post(
    "/{job_id}/ingestion-failures/{failure_id}/retry",
    response_model=IngestionFailureRetryResponse,
)
async def retry_job_ingestion_failure(
    job_id: UUID,
    failure_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> IngestionFailureRetryResponse:
    """Retries parsing & extraction for an open ingestion failure with a stored CV artifact."""
    return await CVIngestionService.retry_ingestion_failure(
        db,
        current_user=current_user,
        job_id=job_id,
        failure_id=failure_id,
    )


@jobs_router.post(
    "/{job_id}/ingestion-failures/{failure_id}/manual-entry",
    response_model=ManualCandidateEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def manual_entry_job_ingestion_failure(
    job_id: UUID,
    failure_id: UUID,
    payload: ManualCandidateEntryRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ManualCandidateEntryResponse:
    """Resolves an open ingestion failure with validated manual candidate entry."""
    return await CVIngestionService.resolve_failure_manual_entry(
        db,
        current_user=current_user,
        job_id=job_id,
        failure_id=failure_id,
        payload=payload,
    )


@jobs_router.post(
    "/{job_id}/ingestion-failures/{failure_id}/discard",
    response_model=IngestionFailureResponse,
)
async def discard_job_ingestion_failure(
    job_id: UUID,
    failure_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> IngestionFailureResponse:
    """Marks an open ingestion failure as discarded with an immutable audit log."""
    return await CVIngestionService.discard_ingestion_failure(
        db,
        current_user=current_user,
        job_id=job_id,
        failure_id=failure_id,
    )


@jobs_router.get(
    "/{job_id}/merge-suggestions",
    response_model=CandidateMergeSuggestionListResponse,
)
async def list_job_merge_suggestions(
    job_id: UUID,
    status_filter: MergeSuggestionStatusLiteral | None = Query(default=None, alias="status"),
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CandidateMergeSuggestionListResponse:
    """Lists non-destructive duplicate candidate merge suggestions for HR review."""
    return await CVIngestionService.list_job_merge_suggestions(
        db,
        current_user=current_user,
        job_id=job_id,
        status_filter=status_filter,
    )


@merge_router.post(
    "/{suggestion_id}/decide",
    response_model=CandidateMergeSuggestionResponse,
)
async def decide_candidate_merge_suggestion(
    suggestion_id: UUID,
    payload: MergeSuggestionDecisionRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CandidateMergeSuggestionResponse:
    """Executes HR's explicit `merged` or `dismissed` decision on a merge suggestion."""
    return await CVIngestionService.decide_merge_suggestion(
        db,
        current_user=current_user,
        suggestion_id=suggestion_id,
        payload=payload,
    )
