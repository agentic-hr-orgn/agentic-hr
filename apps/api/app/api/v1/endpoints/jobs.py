"""
Stage 8 Jobs CRUD, Rubric Builder, Job Poster Copy, Bias Gate, Governance Publish,
Manual Posting Completion & Public Tracking Attribution API Endpoints (ADR 019).
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import RateLimiter
from app.core.security import (
    AuthenticatedUserContext,
    require_hr_head,
    require_owner_manager_or_hr_head,
)
from app.db.session import get_db
from app.schemas.recruitment import (
    JobAcknowledgeWarningsRequest,
    JobCreateRequest,
    JobGenerateCopyResponse,
    JobListResponse,
    JobPublishRequest,
    JobPublishResponse,
    JobResponse,
    JobStatusLiteral,
    JobUpdateRequest,
    MarkPostingManuallyPostedRequest,
    PublicTrackedJobResponse,
)
from app.services.job_service import JobService

router = APIRouter()
portal_router = APIRouter()


@router.get("", response_model=JobListResponse)
async def list_jobs(
    status_filter: JobStatusLiteral | None = Query(default=None, alias="status"),
    department_id: UUID | None = Query(default=None),
    requires_code_test: bool | None = Query(default=None),
    search: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobListResponse:
    """Lists tenant job requisitions with filters and aggregated counts."""
    return await JobService.list_jobs(
        db,
        current_user=current_user,
        status_filter=status_filter,
        department_id=department_id,
        requires_code_test=requires_code_test,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_job(
    payload: JobCreateRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Creates a draft job requisition with validated rubric and discrimination scan."""
    return await JobService.create_job(db, current_user=current_user, payload=payload)


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(
    job_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Returns a single job requisition with rubric, warnings, and posting summaries."""
    return await JobService.get_job(db, current_user=current_user, job_id=job_id)


@router.patch("/{job_id}", response_model=JobResponse)
async def update_job(
    job_id: UUID,
    payload: JobUpdateRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Updates an editable (`draft` / `open`) job requisition and re-scans for bias."""
    return await JobService.update_job(
        db, current_user=current_user, job_id=job_id, payload=payload
    )


@router.post(
    "/{job_id}/generate-copy",
    response_model=JobGenerateCopyResponse,
    dependencies=[Depends(RateLimiter(requests=20, window_seconds=60, scope="jobs.generate_copy"))],
)
async def generate_job_copy(
    job_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobGenerateCopyResponse:
    """Generates LinkedIn, Rozee.pk, and <= 280-char Social copy with two-stage bias scan."""
    return await JobService.generate_post_copy(db, current_user=current_user, job_id=job_id)


@router.post("/{job_id}/acknowledge-warnings", response_model=JobResponse)
async def acknowledge_job_warnings(
    job_id: UUID,
    payload: JobAcknowledgeWarningsRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Records HR acknowledgement of detected discrimination-wording warnings."""
    req = payload if payload is not None else JobAcknowledgeWarningsRequest()
    return await JobService.acknowledge_discrimination_warnings(
        db, current_user=current_user, job_id=job_id, payload=req
    )


@router.post("/{job_id}/publish", response_model=JobPublishResponse)
async def publish_job(
    job_id: UUID,
    payload: JobPublishRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobPublishResponse:
    """Submits a `draft` job requisition for Stage 2 `job.publish` approval."""
    return await JobService.submit_job_for_publish(
        db, current_user=current_user, job_id=job_id, payload=payload
    )


@router.post(
    "/{job_id}/postings/{posting_id}/mark-posted",
    response_model=JobResponse,
)
async def mark_posting_manually_posted(
    job_id: UUID,
    posting_id: UUID,
    payload: MarkPostingManuallyPostedRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Marks a `manual_pending` channel posting as `published` after HR posts it."""
    req = payload if payload is not None else MarkPostingManuallyPostedRequest()
    return await JobService.mark_posting_manually_posted(
        db,
        current_user=current_user,
        job_id=job_id,
        posting_id=posting_id,
        payload=req,
    )


@router.post("/{job_id}/close", response_model=JobResponse)
async def close_job(
    job_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Closes a job requisition and all active postings; closes API channels post-commit."""
    return await JobService.close_job(db, current_user=current_user, job_id=job_id)


@portal_router.get(
    "/track/{tracking_code}",
    response_model=PublicTrackedJobResponse,
    dependencies=[Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.job_track"))],
)
async def get_public_tracked_job(
    tracking_code: str,
    db: AsyncSession = Depends(get_db),
) -> PublicTrackedJobResponse:
    """Public unauthenticated job tracking attribution lookup (`SECURITY DEFINER` bridge)."""
    return await JobService.resolve_public_tracked_job(db, tracking_code=tracking_code)
