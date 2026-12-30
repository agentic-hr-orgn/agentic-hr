"""
Job Requisition, Rubric Builder, Copy Generation, Bias Gate, Governance Publish &
Public Tracking Attribution Service (Stage 8 Prompt 8.2, ADR 019).

Invariants:
- All database access executes strictly as `agentic_hr_app` under Forced RLS.
- Zero external/channel I/O executes inside an open DB transaction.
- `discrimination_warnings` is ALWAYS the deterministic deduplicated union of current
  JD fields + current posting `generated_copy` fields.
- Editing JD text or surfacing new AI-copy warnings clears prior acknowledgements.
- Every lifecycle mutation emits a PII-free `audit_logs` entry.
"""

from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.model_gateway import ModelGateway
from app.core.security import AuthenticatedUserContext
from app.core.sql_utils import escape_like
from app.db.session import AsyncSessionLocal
from app.models.department import Department
from app.models.employee import Employee
from app.models.recruitment import Application, Job, JobPosting
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.models.tenant_entity import Tenant
from app.schemas.approval import ApprovalCreateRequest
from app.schemas.recruitment import (
    DEFAULT_RUBRIC_CRITERIA,
    JobAcknowledgeWarningsRequest,
    JobCreateRequest,
    JobGenerateCopyResponse,
    JobListResponse,
    JobPostingResponse,
    JobPublishRequest,
    JobPublishResponse,
    JobResponse,
    JobUpdateRequest,
    MarkPostingManuallyPostedRequest,
    PublicTrackedJobResponse,
    RubricCriterion,
    validate_rubric_criteria,
)
from app.services.approval_service import create_approval
from app.services.audit_service import write_audit
from app.services.discrimination_checker import (
    DiscriminationWarning,
    detect_discrimination_wording,
)
from app.services.job_poster_agent import (
    extract_raw_copy_dict_scan_fields,
    generate_job_posting_copy,
)
from app.services.posting_channels import (
    PostingPublishResult,
    build_tracking_url,
    format_posting_copy_text,
    get_default_manual_checklist,
    get_posting_channel,
)

logger = logging.getLogger("agentic_hr.jobs")

_COPY_CHANNELS: tuple[str, ...] = ("linkedin", "rozee", "social")
_ACTIVE_POSTING_STATUSES: tuple[str, ...] = (
    "published",
    "manual_pending",
    "pending_approval",
    "draft",
)


def _warning_signature(warnings: list[dict[str, Any]]) -> frozenset[tuple[str, str, str]]:
    return frozenset(
        (
            str(item.get("field") or ""),
            str(item.get("category") or ""),
            str(item.get("matched_phrase") or "").lower(),
        )
        for item in warnings
        if isinstance(item, dict)
    )


def _compute_job_discrimination_warnings(
    job: Job,
    postings: list[JobPosting],
) -> list[dict[str, Any]]:
    """
    Deterministically computes the exact deduplicated union of discrimination warnings
    across current JD fields (`title`, `description`) and every posting's structured
    `generated_copy` fields (excluding dispatch metadata keys).
    """
    fields: dict[str, str | None] = {
        "title": job.title,
        "description": job.description,
    }
    for posting in postings:
        extracted = extract_raw_copy_dict_scan_fields(posting.channel, posting.generated_copy)
        for key, value in extracted.items():
            fields[key] = value

    return [w.model_dump(mode="json") for w in detect_discrimination_wording(fields)]


def _default_posting_mode_for_channel(channel: str, *, force_manual: bool = False) -> str:
    if channel == "fake":
        return "api"
    if channel == "social":
        return "manual_required"
    ch_adapter = get_posting_channel(channel, force_manual=force_manual)
    if force_manual:
        return "manual_required"
    has_creds = bool(getattr(ch_adapter, "has_api_credentials", False))
    return "api" if has_creds else "manual_required"


def _serialize_posting(job: Job, posting: JobPosting) -> JobPostingResponse:
    raw_copy = dict(posting.generated_copy) if isinstance(posting.generated_copy, dict) else {}
    tracking_url = build_tracking_url(posting.tracking_code)

    saved_copy_text = raw_copy.get("copy_ready_text")
    if isinstance(saved_copy_text, str) and saved_copy_text.strip():
        copy_ready_text = saved_copy_text
    else:
        copy_ready_text = format_posting_copy_text(
            channel=posting.channel,
            job=job,
            generated_copy=raw_copy,
            tracking_url=tracking_url,
        )

    saved_checklist = raw_copy.get("manual_checklist")
    if isinstance(saved_checklist, list) and saved_checklist:
        manual_checklist = [str(step) for step in saved_checklist]
    elif posting.posting_mode == "manual_required":
        manual_checklist = get_default_manual_checklist(posting.channel)
    else:
        manual_checklist = []

    raw_ext_url = raw_copy.get("external_post_url")
    external_post_url = str(raw_ext_url) if raw_ext_url else None
    raw_err = raw_copy.get("error_detail")
    error_detail = str(raw_err) if raw_err else None

    return JobPostingResponse(
        id=posting.id,
        job_id=posting.job_id,
        channel=posting.channel,
        posting_mode=posting.posting_mode,
        status=posting.status,
        tracking_code=posting.tracking_code,
        tracking_url=tracking_url,
        external_post_id=posting.external_post_id,
        external_post_url=external_post_url,
        generated_copy=raw_copy,
        copy_ready_text=copy_ready_text,
        manual_checklist=manual_checklist,
        error_detail=error_detail,
        approval_id=posting.approval_id,
        posted_at=posting.posted_at,
        posted_by=posting.posted_by,
        created_at=posting.created_at,
        updated_at=posting.updated_at,
    )


def _serialize_job(
    job: Job,
    postings: list[JobPosting],
    application_count: int,
) -> JobResponse:
    sorted_postings = sorted(postings, key=lambda p: (p.channel, p.created_at))
    rubric = [RubricCriterion.model_validate(item) for item in (job.rubric_criteria or [])]
    warnings = [
        DiscriminationWarning.model_validate(item) for item in (job.discrimination_warnings or [])
    ]
    skills = [str(skill) for skill in (job.required_skills or [])]

    return JobResponse(
        id=job.id,
        tenant_id=job.tenant_id,
        department_id=job.department_id,
        hiring_manager_id=job.hiring_manager_id,
        title=job.title,
        description=job.description,
        location=job.location,
        employment_type=job.employment_type,
        min_experience_years=float(job.min_experience_years or 0),
        max_experience_years=(
            float(job.max_experience_years) if job.max_experience_years is not None else None
        ),
        required_skills=skills,
        rubric_criteria=rubric,
        requires_code_test=bool(job.requires_code_test),
        code_test_difficulty=job.code_test_difficulty,
        discrimination_warnings=warnings,
        discrimination_acknowledged_by=job.discrimination_acknowledged_by,
        discrimination_acknowledged_at=job.discrimination_acknowledged_at,
        status=job.status,
        closed_at=job.closed_at,
        created_by=job.created_by,
        application_count=int(application_count),
        postings=[_serialize_posting(job, p) for p in sorted_postings],
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


async def _validate_optional_refs(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    department_id: UUID | None,
    hiring_manager_id: UUID | None,
) -> None:
    if department_id is not None:
        dept = (
            await db.execute(
                select(Department.id).where(
                    Department.tenant_id == tenant_id,
                    Department.id == department_id,
                )
            )
        ).scalar_one_or_none()
        if dept is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Department '{department_id}' not found in this organization.",
            )

    if hiring_manager_id is not None:
        emp = (
            await db.execute(
                select(Employee.id).where(
                    Employee.tenant_id == tenant_id,
                    Employee.id == hiring_manager_id,
                )
            )
        ).scalar_one_or_none()
        if emp is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Hiring manager employee '{hiring_manager_id}' not found in this organization.",
            )


async def _generate_unique_tracking_code(db: AsyncSession) -> str:
    for _ in range(5):
        candidate = f"tr_{secrets.token_urlsafe(12)}"
        exists = (
            await db.execute(
                select(JobPosting.id).where(JobPosting.tracking_code == candidate).limit(1)
            )
        ).scalar_one_or_none()
        if exists is None:
            return candidate
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Failed to generate a unique job tracking code.",
    )


async def _load_job_or_404(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    job_id: UUID,
    for_update: bool = False,
) -> Job:
    stmt = select(Job).where(Job.tenant_id == tenant_id, Job.id == job_id)
    if for_update:
        stmt = stmt.with_for_update()
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job '{job_id}' not found.",
        )
    return job


async def _load_postings_for_job(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    job_id: UUID,
    for_update: bool = False,
) -> list[JobPosting]:
    stmt = (
        select(JobPosting)
        .where(JobPosting.tenant_id == tenant_id, JobPosting.job_id == job_id)
        .order_by(JobPosting.channel.asc(), JobPosting.created_at.asc())
    )
    if for_update:
        stmt = stmt.with_for_update()
    return list((await db.execute(stmt)).scalars().all())


async def _count_applications_for_job(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    job_id: UUID,
) -> int:
    count_val = (
        await db.execute(
            select(func.count(Application.id)).where(
                Application.tenant_id == tenant_id,
                Application.job_id == job_id,
            )
        )
    ).scalar_one()
    return int(count_val or 0)


class JobService:
    """Tenant-scoped Stage 8 Job Requisition & Publishing lifecycle service."""

    @classmethod
    async def create_job(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        payload: JobCreateRequest,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))

        await _validate_optional_refs(
            db,
            tenant_id=tenant_id,
            department_id=payload.department_id,
            hiring_manager_id=payload.hiring_manager_id,
        )

        if payload.rubric_criteria is None:
            rubric_dicts = [dict(item) for item in DEFAULT_RUBRIC_CRITERIA]
        else:
            validated = validate_rubric_criteria(payload.rubric_criteria)
            rubric_dicts = [item.model_dump(mode="json") for item in validated]

        title = payload.title.strip()
        description = payload.description.strip()
        location = payload.location.strip() if payload.location else None
        skills = [s.strip() for s in payload.required_skills if s.strip()]

        warnings = [
            w.model_dump(mode="json")
            for w in detect_discrimination_wording({"title": title, "description": description})
        ]

        job = Job(
            tenant_id=tenant_id,
            department_id=payload.department_id,
            hiring_manager_id=payload.hiring_manager_id,
            title=title,
            description=description,
            location=location,
            employment_type=payload.employment_type,
            min_experience_years=Decimal(str(round(payload.min_experience_years, 1))),
            max_experience_years=(
                Decimal(str(round(payload.max_experience_years, 1)))
                if payload.max_experience_years is not None
                else None
            ),
            required_skills=skills,
            rubric_criteria=rubric_dicts,
            requires_code_test=bool(payload.requires_code_test),
            code_test_difficulty=payload.code_test_difficulty,
            discrimination_warnings=warnings,
            status="draft",
            created_by=actor_id,
        )
        db.add(job)
        await db.flush()

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.created",
            target_type="job",
            target_id=str(job.id),
            details={
                "employment_type": job.employment_type,
                "requires_code_test": job.requires_code_test,
                "rubric_count": len(rubric_dicts),
                "warning_count": len(warnings),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        return _serialize_job(job, [], 0)

    @classmethod
    async def update_job(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        payload: JobUpdateRequest,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)

        if job.status in ("closed", "pending_approval"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot edit job while status is '{job.status}'.",
            )

        fields_set = payload.model_fields_set
        await _validate_optional_refs(
            db,
            tenant_id=tenant_id,
            department_id=payload.department_id if "department_id" in fields_set else None,
            hiring_manager_id=(
                payload.hiring_manager_id if "hiring_manager_id" in fields_set else None
            ),
        )

        text_changed = False
        if "title" in fields_set and payload.title is not None:
            new_title = payload.title.strip()
            if new_title != job.title:
                job.title = new_title
                text_changed = True
        if "description" in fields_set and payload.description is not None:
            new_desc = payload.description.strip()
            if new_desc != job.description:
                job.description = new_desc
                text_changed = True
        if "department_id" in fields_set:
            job.department_id = payload.department_id
        if "hiring_manager_id" in fields_set:
            job.hiring_manager_id = payload.hiring_manager_id
        if "location" in fields_set:
            job.location = payload.location.strip() if payload.location else None
        if "employment_type" in fields_set and payload.employment_type is not None:
            job.employment_type = payload.employment_type

        new_min = (
            Decimal(str(round(payload.min_experience_years, 1)))
            if ("min_experience_years" in fields_set and payload.min_experience_years is not None)
            else job.min_experience_years
        )
        new_max = (
            (
                Decimal(str(round(payload.max_experience_years, 1)))
                if payload.max_experience_years is not None
                else None
            )
            if "max_experience_years" in fields_set
            else job.max_experience_years
        )
        if new_max is not None and new_max < new_min:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="max_experience_years must be greater than or equal to min_experience_years.",
            )
        job.min_experience_years = new_min
        job.max_experience_years = new_max

        if "required_skills" in fields_set and payload.required_skills is not None:
            job.required_skills = [s.strip() for s in payload.required_skills if s.strip()]
        if "rubric_criteria" in fields_set and payload.rubric_criteria is not None:
            validated = validate_rubric_criteria(payload.rubric_criteria)
            job.rubric_criteria = [item.model_dump(mode="json") for item in validated]
        if "requires_code_test" in fields_set and payload.requires_code_test is not None:
            job.requires_code_test = bool(payload.requires_code_test)
        if "code_test_difficulty" in fields_set and payload.code_test_difficulty is not None:
            job.code_test_difficulty = payload.code_test_difficulty

        postings = await _load_postings_for_job(db, tenant_id=tenant_id, job_id=job.id)
        recomputed_warnings = _compute_job_discrimination_warnings(job, postings)
        job.discrimination_warnings = list(recomputed_warnings)

        if text_changed and recomputed_warnings:
            job.discrimination_acknowledged_by = None
            job.discrimination_acknowledged_at = None

        job.updated_at = datetime.now(UTC)

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.updated",
            target_type="job",
            target_id=str(job.id),
            details={
                "updated_fields": sorted(fields_set),
                "text_changed": text_changed,
                "warning_count": len(recomputed_warnings),
                "ack_cleared": bool(text_changed and recomputed_warnings),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return _serialize_job(job, postings, app_count)

    @classmethod
    async def list_jobs(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        status_filter: str | None = None,
        department_id: UUID | None = None,
        requires_code_test: bool | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JobListResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        filters = [Job.tenant_id == tenant_id]

        if status_filter is not None and status_filter.strip():
            filters.append(Job.status == status_filter.strip().lower())
        if department_id is not None:
            filters.append(Job.department_id == department_id)
        if requires_code_test is not None:
            filters.append(Job.requires_code_test.is_(requires_code_test))
        if search is not None and search.strip():
            pattern = f"%{escape_like(search.strip())}%"
            filters.append(
                or_(
                    Job.title.ilike(pattern, escape="\\"),
                    Job.description.ilike(pattern, escape="\\"),
                    Job.location.ilike(pattern, escape="\\"),
                )
            )

        total = int(
            (await db.execute(select(func.count(Job.id)).where(*filters))).scalar_one() or 0
        )

        jobs = list(
            (
                await db.execute(
                    select(Job)
                    .where(*filters)
                    .order_by(Job.created_at.desc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        if not jobs:
            return JobListResponse(items=[], total=total, limit=limit, offset=offset)

        job_ids = [j.id for j in jobs]
        app_counts_rows = (
            await db.execute(
                select(Application.job_id, func.count(Application.id))
                .where(Application.tenant_id == tenant_id, Application.job_id.in_(job_ids))
                .group_by(Application.job_id)
            )
        ).all()
        app_counts: dict[UUID, int] = {row[0]: int(row[1]) for row in app_counts_rows}

        postings_rows = list(
            (
                await db.execute(
                    select(JobPosting)
                    .where(JobPosting.tenant_id == tenant_id, JobPosting.job_id.in_(job_ids))
                    .order_by(JobPosting.channel.asc(), JobPosting.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        postings_by_job: dict[UUID, list[JobPosting]] = {}
        for posting in postings_rows:
            postings_by_job.setdefault(posting.job_id, []).append(posting)

        items = [
            _serialize_job(job, postings_by_job.get(job.id, []), app_counts.get(job.id, 0))
            for job in jobs
        ]
        return JobListResponse(items=items, total=total, limit=limit, offset=offset)

    @classmethod
    async def get_job(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id)
        postings = await _load_postings_for_job(db, tenant_id=tenant_id, job_id=job.id)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return _serialize_job(job, postings, app_count)

    @classmethod
    async def generate_post_copy(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        gateway: ModelGateway | None = None,
    ) -> JobGenerateCopyResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))

        # Phase 1: Snapshot job scalars and close read transaction before calling LLM
        job_snap = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id)
        if job_snap.status in ("closed", "pending_approval"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot generate posting copy while job status is '{job_snap.status}'.",
            )
        detached_job = Job(
            id=job_snap.id,
            tenant_id=job_snap.tenant_id,
            title=job_snap.title,
            description=job_snap.description,
            location=job_snap.location,
            employment_type=job_snap.employment_type,
            min_experience_years=job_snap.min_experience_years,
            max_experience_years=job_snap.max_experience_years,
            required_skills=list(job_snap.required_skills or []),
            requires_code_test=bool(job_snap.requires_code_test),
        )
        await db.rollback()

        # Phase 2: Invoke Job Poster Agent with zero open DB transaction
        result = await generate_job_posting_copy(
            detached_job,
            tenant_name=current_user.tenant_name,
            gateway=gateway,
        )

        # Phase 3: Re-bind RLS context, lock job, upsert draft postings, union warnings
        await set_tenant_context(db, str(tenant_id), current_user.clerk_user_id)
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)
        if job.status in ("closed", "pending_approval"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot save posting copy while job status is '{job.status}'.",
            )

        existing_postings = await _load_postings_for_job(
            db, tenant_id=tenant_id, job_id=job.id, for_update=True
        )
        by_channel: dict[str, JobPosting] = {}
        for p in existing_postings:
            by_channel.setdefault(p.channel, p)

        channel_payloads: dict[str, dict[str, Any]] = {
            "linkedin": result.generated_copy.linkedin.model_dump(mode="json"),
            "rozee": result.generated_copy.rozee.model_dump(mode="json"),
            "social": result.generated_copy.social.model_dump(mode="json"),
        }
        now = datetime.now(UTC)

        for channel_name in _COPY_CHANNELS:
            new_copy_fields = channel_payloads[channel_name]
            posting = by_channel.get(channel_name)
            if posting is None:
                tracking_code = await _generate_unique_tracking_code(db)
                posting = JobPosting(
                    tenant_id=tenant_id,
                    job_id=job.id,
                    channel=channel_name,
                    posting_mode=_default_posting_mode_for_channel(channel_name),
                    generated_copy=dict(new_copy_fields),
                    tracking_code=tracking_code,
                    status="draft",
                )
                db.add(posting)
                await db.flush()
                existing_postings.append(posting)
            else:
                merged_copy = dict(
                    posting.generated_copy if isinstance(posting.generated_copy, dict) else {}
                )
                merged_copy.update(new_copy_fields)
                # Refresh pre-formatted preview text cleanly for the new copy
                merged_copy.pop("copy_ready_text", None)
                posting.generated_copy = merged_copy
                posting.updated_at = now

        prior_sig = _warning_signature(list(job.discrimination_warnings or []))
        recomputed_warnings = _compute_job_discrimination_warnings(job, existing_postings)
        new_sig = _warning_signature(recomputed_warnings)
        job.discrimination_warnings = list(recomputed_warnings)

        ack_cleared = False
        if recomputed_warnings and new_sig != prior_sig:
            job.discrimination_acknowledged_by = None
            job.discrimination_acknowledged_at = None
            ack_cleared = True

        job.updated_at = now

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.copy_generated",
            target_type="job",
            target_id=str(job.id),
            details={
                "channels": list(_COPY_CHANNELS),
                "model_id": result.model_id,
                "provider": result.provider,
                "route": result.route,
                "ai_warning_count": len(result.discrimination_warnings),
                "total_warning_count": len(recomputed_warnings),
                "ack_cleared": ack_cleared,
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return JobGenerateCopyResponse(
            job=_serialize_job(job, existing_postings, app_count),
            generated_copy=result.generated_copy,
            discrimination_warnings=result.discrimination_warnings,
            model_id=result.model_id,
            provider=result.provider,
            route=result.route,
        )

    @classmethod
    async def acknowledge_discrimination_warnings(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        payload: JobAcknowledgeWarningsRequest,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)

        if job.status == "closed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot acknowledge warnings on a closed job.",
            )

        now = datetime.now(UTC)
        job.discrimination_acknowledged_by = actor_id
        job.discrimination_acknowledged_at = now
        job.updated_at = now

        note = payload.note.strip() if payload.note else None
        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.discrimination_acknowledged",
            target_type="job",
            target_id=str(job.id),
            details={
                "warning_count": len(job.discrimination_warnings or []),
                "note": note,
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        postings = await _load_postings_for_job(db, tenant_id=tenant_id, job_id=job.id)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return _serialize_job(job, postings, app_count)

    @classmethod
    async def submit_job_for_publish(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        payload: JobPublishRequest,
    ) -> JobPublishResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)

        if job.status != "draft":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only 'draft' jobs can be submitted for publish (current: '{job.status}').",
            )

        existing_postings = await _load_postings_for_job(
            db, tenant_id=tenant_id, job_id=job.id, for_update=True
        )
        recomputed_warnings = _compute_job_discrimination_warnings(job, existing_postings)
        job.discrimination_warnings = list(recomputed_warnings)

        if recomputed_warnings and job.discrimination_acknowledged_at is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "DISCRIMINATION_ACK_REQUIRED: Job description or generated copy contains "
                    f"{len(recomputed_warnings)} discrimination warning(s) that must be "
                    "acknowledged before submitting for publish."
                ),
            )

        unique_channels: list[str] = list(dict.fromkeys(payload.channels))
        by_channel: dict[str, JobPosting] = {}
        for p in existing_postings:
            by_channel.setdefault(p.channel, p)

        now = datetime.now(UTC)
        selected_postings: list[JobPosting] = []
        for ch in unique_channels:
            posting = by_channel.get(ch)
            mode = _default_posting_mode_for_channel(ch, force_manual=payload.force_manual)
            if posting is None:
                tracking_code = await _generate_unique_tracking_code(db)
                posting = JobPosting(
                    tenant_id=tenant_id,
                    job_id=job.id,
                    channel=ch,
                    posting_mode=mode,
                    generated_copy={},
                    tracking_code=tracking_code,
                    status="pending_approval",
                )
                db.add(posting)
                await db.flush()
                existing_postings.append(posting)
            else:
                posting.posting_mode = mode
                posting.status = "pending_approval"
                posting.updated_at = now
            selected_postings.append(posting)

        job.status = "pending_approval"
        job.updated_at = now

        approval = await create_approval(
            db,
            current_user,
            ApprovalCreateRequest(
                approval_type="job.publish",
                approver_role=payload.approver_role,
                payload={
                    "job_id": str(job.id),
                    "job_title": job.title[:200],
                    "channels": unique_channels,
                    "posting_ids": [str(p.id) for p in selected_postings],
                    "discrimination_warning_count": len(recomputed_warnings),
                    "discrimination_acknowledged": job.discrimination_acknowledged_at is not None,
                    "requires_code_test": bool(job.requires_code_test),
                    "force_manual": bool(payload.force_manual),
                },
            ),
            commit=False,
        )

        for posting in selected_postings:
            posting.approval_id = approval.id

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.publish_requested",
            target_type="job",
            target_id=str(job.id),
            details={
                "approval_id": str(approval.id),
                "channels": unique_channels,
                "posting_ids": [str(p.id) for p in selected_postings],
                "warning_count": len(recomputed_warnings),
                "force_manual": bool(payload.force_manual),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return JobPublishResponse(
            job=_serialize_job(job, existing_postings, app_count),
            approval_id=approval.id,
            approval_status=approval.status,
        )

    @classmethod
    async def dispatch_approved_postings(
        cls,
        *,
        tenant_id: UUID,
        job_id: UUID,
        posting_ids: list[UUID],
        actor_id: UUID,
        force_manual: bool = False,
    ) -> None:
        """
        Post-commit 3-phase posting dispatcher (zero DB transaction held during channel I/O):
        - Phase 1: Fresh tenant-scoped read session snapshots job + postings.
        - Phase 2: Invokes `PostingChannel.publish(...)` per posting with fault isolation.
        - Phase 3: Fresh tenant-scoped write session persists outcome & audit logs.
        """
        if not posting_ids:
            return

        # Phase 1: Read snapshot under Forced RLS
        snapshots: list[tuple[Job, JobPosting, str]] = []
        async with AsyncSessionLocal() as read_session:
            await set_tenant_context(read_session, str(tenant_id))
            job = (
                await read_session.execute(
                    select(Job).where(Job.tenant_id == tenant_id, Job.id == job_id)
                )
            ).scalar_one_or_none()
            if job is None or job.status != "open":
                return

            postings = list(
                (
                    await read_session.execute(
                        select(JobPosting).where(
                            JobPosting.tenant_id == tenant_id,
                            JobPosting.job_id == job_id,
                            JobPosting.id.in_(posting_ids),
                            JobPosting.status == "pending_approval",
                        )
                    )
                )
                .scalars()
                .all()
            )
            for p in postings:
                detached_job = Job(
                    id=job.id,
                    tenant_id=job.tenant_id,
                    title=job.title,
                    description=job.description,
                    location=job.location,
                    employment_type=job.employment_type,
                    required_skills=list(job.required_skills or []),
                )
                detached_posting = JobPosting(
                    id=p.id,
                    tenant_id=p.tenant_id,
                    job_id=p.job_id,
                    channel=p.channel,
                    posting_mode=p.posting_mode,
                    generated_copy=dict(
                        p.generated_copy if isinstance(p.generated_copy, dict) else {}
                    ),
                    tracking_code=p.tracking_code,
                    external_post_id=p.external_post_id,
                    status=p.status,
                )
                snapshots.append(
                    (detached_job, detached_posting, build_tracking_url(p.tracking_code))
                )

        if not snapshots:
            return

        # Phase 2: Channel dispatch with ZERO open DB transaction and per-posting fault isolation
        outcomes: list[tuple[UUID, str, PostingPublishResult]] = []
        for detached_job, detached_posting, tracking_url in snapshots:
            try:
                adapter = get_posting_channel(
                    detached_posting.channel,
                    force_manual=force_manual,
                )
                result = await adapter.publish(
                    job=detached_job,
                    posting=detached_posting,
                    tracking_url=tracking_url,
                )
            except Exception as exc:
                logger.warning(
                    "Posting channel '%s' publish failed for posting %s (%s).",
                    detached_posting.channel,
                    detached_posting.id,
                    type(exc).__name__,
                )
                fallback_mode = (
                    "api"
                    if detached_posting.channel == "fake"
                    else _default_posting_mode_for_channel(
                        detached_posting.channel, force_manual=force_manual
                    )
                )
                result = PostingPublishResult(
                    status="failed",
                    posting_mode="api" if fallback_mode == "api" else "manual_required",
                    external_post_id=None,
                    tracking_url=tracking_url,
                    copy_ready_text=format_posting_copy_text(
                        channel=detached_posting.channel,
                        job=detached_job,
                        generated_copy=detached_posting.generated_copy,
                        tracking_url=tracking_url,
                    ),
                    manual_checklist=get_default_manual_checklist(detached_posting.channel),
                    error_detail=f"{type(exc).__name__}: Channel publish failed.",
                )
            outcomes.append((detached_posting.id, detached_posting.channel, result))

        # Phase 3: Fresh tenant-scoped write session persists outcomes & audit logs
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as write_session:
            await set_tenant_context(write_session, str(tenant_id))
            target_ids = [item[0] for item in outcomes]
            locked_rows = {
                row.id: row
                for row in (
                    await write_session.execute(
                        select(JobPosting)
                        .where(
                            JobPosting.tenant_id == tenant_id,
                            JobPosting.job_id == job_id,
                            JobPosting.id.in_(target_ids),
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            }
            for posting_uuid, channel_name, result in outcomes:
                posting_row = locked_rows.get(posting_uuid)
                if posting_row is None:
                    continue
                updated_copy = dict(
                    posting_row.generated_copy
                    if isinstance(posting_row.generated_copy, dict)
                    else {}
                )
                updated_copy["tracking_url"] = result.tracking_url
                updated_copy["copy_ready_text"] = result.copy_ready_text
                updated_copy["manual_checklist"] = list(result.manual_checklist)
                if result.error_detail:
                    updated_copy["error_detail"] = result.error_detail
                else:
                    updated_copy.pop("error_detail", None)

                posting_row.status = result.status
                posting_row.posting_mode = result.posting_mode
                posting_row.external_post_id = result.external_post_id
                posting_row.generated_copy = updated_copy
                posting_row.updated_at = now
                if result.status == "published":
                    posting_row.posted_at = now
                    posting_row.posted_by = actor_id

                await write_audit(
                    session=write_session,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    action="job.posting_dispatched",
                    target_type="job_posting",
                    target_id=str(posting_row.id),
                    details={
                        "job_id": str(job_id),
                        "channel": channel_name,
                        "status": result.status,
                        "posting_mode": result.posting_mode,
                        "has_error": bool(result.error_detail),
                    },
                )
            await write_session.commit()

    @classmethod
    async def mark_posting_manually_posted(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        posting_id: UUID,
        payload: MarkPostingManuallyPostedRequest,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)
        if job.status != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot mark posting as published while job status is '{job.status}'. "
                    "Expected 'open'."
                ),
            )

        posting = (
            await db.execute(
                select(JobPosting)
                .where(
                    JobPosting.tenant_id == tenant_id,
                    JobPosting.job_id == job.id,
                    JobPosting.id == posting_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if posting is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Posting '{posting_id}' not found for job '{job_id}'.",
            )
        if posting.status != "manual_pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Posting must be in 'manual_pending' status to mark posted "
                    f"(current: '{posting.status}')."
                ),
            )

        now = datetime.now(UTC)
        posting.status = "published"
        posting.posted_at = now
        posting.posted_by = actor_id
        if payload.external_post_id:
            posting.external_post_id = payload.external_post_id.strip()

        updated_copy = dict(
            posting.generated_copy if isinstance(posting.generated_copy, dict) else {}
        )
        if payload.external_post_url:
            updated_copy["external_post_url"] = payload.external_post_url.strip()
        if payload.note:
            updated_copy["note"] = payload.note.strip()
        updated_copy.pop("error_detail", None)
        posting.generated_copy = updated_copy
        posting.updated_at = now

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.posting_marked_manual",
            target_type="job_posting",
            target_id=str(posting.id),
            details={
                "job_id": str(job.id),
                "channel": posting.channel,
                "has_external_post_id": bool(posting.external_post_id),
                "has_external_post_url": bool(payload.external_post_url),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)
        postings = await _load_postings_for_job(db, tenant_id=tenant_id, job_id=job.id)
        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return _serialize_job(job, postings, app_count)

    @classmethod
    async def close_job(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
    ) -> JobResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        job = await _load_job_or_404(db, tenant_id=tenant_id, job_id=job_id, for_update=True)
        if job.status == "closed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Job is already closed.",
            )

        postings = await _load_postings_for_job(
            db, tenant_id=tenant_id, job_id=job.id, for_update=True
        )
        now = datetime.now(UTC)
        job.status = "closed"
        job.closed_at = now
        job.updated_at = now

        api_postings_to_close: list[JobPosting] = []
        closed_posting_ids: list[str] = []
        for posting in postings:
            if posting.status in _ACTIVE_POSTING_STATUSES:
                if posting.posting_mode == "api" and posting.status == "published":
                    api_postings_to_close.append(
                        JobPosting(
                            id=posting.id,
                            tenant_id=posting.tenant_id,
                            job_id=posting.job_id,
                            channel=posting.channel,
                            posting_mode=posting.posting_mode,
                            tracking_code=posting.tracking_code,
                            external_post_id=posting.external_post_id,
                        )
                    )
                posting.status = "closed"
                posting.updated_at = now
                closed_posting_ids.append(str(posting.id))

        await write_audit(
            session=db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action="job.closed",
            target_type="job",
            target_id=str(job.id),
            details={"closed_posting_ids": closed_posting_ids},
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(job)

        # Post-commit external channel close (zero open DB transaction)
        for p_snap in api_postings_to_close:
            try:
                adapter = get_posting_channel(p_snap.channel)
                await adapter.close(posting=p_snap)
            except Exception as exc:
                logger.warning(
                    "Post-commit close failed for posting %s on channel '%s' (%s).",
                    p_snap.id,
                    p_snap.channel,
                    type(exc).__name__,
                )

        app_count = await _count_applications_for_job(db, tenant_id=tenant_id, job_id=job.id)
        return _serialize_job(job, postings, app_count)

    @classmethod
    async def resolve_public_tracked_job(
        cls,
        db: AsyncSession,
        *,
        tracking_code: str,
    ) -> PublicTrackedJobResponse:
        clean_code = (tracking_code or "").strip()
        if not clean_code or len(clean_code) > 64:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job posting not found or no longer active.",
            )

        row = (
            await db.execute(
                text(
                    "SELECT posting_id, tenant_id, job_id, channel "
                    "FROM public.resolve_job_posting_tracking(:code)"
                ),
                {"code": clean_code},
            )
        ).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job posting not found or no longer active.",
            )

        posting_id, tenant_id, job_id, channel = row
        await set_tenant_context(db, str(tenant_id))

        job = (
            await db.execute(
                select(Job).where(
                    Job.tenant_id == tenant_id,
                    Job.id == job_id,
                    Job.status == "open",
                )
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job posting not found or no longer active.",
            )

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Employer"

        return PublicTrackedJobResponse(
            job_id=job.id,
            posting_id=posting_id,
            tracking_code=clean_code,
            channel=channel,
            company_name=str(company_name),
            title=job.title,
            description=job.description,
            location=job.location,
            employment_type=job.employment_type,
            min_experience_years=float(job.min_experience_years or 0),
            max_experience_years=(
                float(job.max_experience_years) if job.max_experience_years is not None else None
            ),
            required_skills=[str(s) for s in (job.required_skills or [])],
            requires_code_test=bool(job.requires_code_test),
        )
