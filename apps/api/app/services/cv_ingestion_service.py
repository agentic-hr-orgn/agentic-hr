"""
Stage 8 Prompt 8.3 Bulk CV Intake, DocuVerify Processing, 4-Signal Dedup,
Failure Queue & Merge Suggestion Service (ADR 019).

Security & Concurrency Invariants:
- ZERO open DB transactions during upload streaming, magic-byte validation,
  malware scanning, object storage I/O, subprocess parsing/OCR, or LLM calls.
- All post-commit request session reads call `commit_and_reset_tenant`.
- Every `Application` status transition routes exclusively through
  `transition_application_status(...)`.
- Duplicate matches create non-destructive `candidate_merge_suggestions` rows
  and NEVER merge candidates automatically.
- CNIC numbers and candidate photos are strictly excluded from persistence.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Literal, cast
from uuid import UUID

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.model_gateway import ModelGateway
from app.core.security import AuthenticatedUserContext
from app.core.temporal import connect_temporal_client
from app.db.session import AsyncSessionLocal
from app.models.recruitment import (
    Application,
    Candidate,
    CandidateMergeSuggestion,
    IngestionFailure,
    Job,
    JobPosting,
)
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.schemas.recruitment import (
    ApplicationIntakeListResponse,
    ApplicationIntakeResponse,
    CandidateMergeSuggestionListResponse,
    CandidateMergeSuggestionResponse,
    CandidateSummaryResponse,
    CVBatchFileEvent,
    CVBatchProgressResponse,
    CVBatchStatusLiteral,
    CVBatchUploadResponse,
    CVFailureStageLiteral,
    CVFailureStatusLiteral,
    CVUploadFileStatus,
    IngestionFailureListResponse,
    IngestionFailureResponse,
    IngestionFailureRetryResponse,
    ManualCandidateEntryRequest,
    ManualCandidateEntryResponse,
    MergeSuggestionDecisionRequest,
    MergeSuggestionStatusLiteral,
)
from app.services.audit_service import write_audit
from app.services.cv_batch_progress import (
    finalize_batch_progress,
    get_batch_progress,
    init_batch_progress,
    record_batch_item_outcome,
)
from app.services.cv_extractor import CVExtractionFailedError, extract_cv_fields
from app.services.cv_parse_runner import parse_cv_bytes_isolated
from app.services.cv_parser import CVParseError
from app.services.cv_security import (
    MAX_CV_BATCH_FILES,
    MAX_CV_FILE_SIZE_BYTES,
    CVUploadValidationError,
    get_malware_scanner,
    validate_cv_upload_bytes,
)
from app.services.cv_validator import (
    compute_quick_match_score,
    needs_human_review_check,
    normalize_candidate_email,
    normalize_pk_phone,
    strip_cnic_and_pii_hygiene,
    validate_and_compute_experience_years,
)
from app.services.recruitment_state_machine import (
    ApplicationStatus,
    RecruitmentActor,
    resolve_recruitment_actor,
    transition_application_status,
)
from app.services.sheets_sync_service import SheetsSyncService
from app.services.storage_helper import (
    StorageHelper,
    StorageIntegrityError,
    read_upload_bytes_limited,
)

logger = logging.getLogger("agentic_hr.services.cv_ingestion")

_CV_STORAGE_CATEGORY = "recruitment_cvs"
_BATCH_CONCURRENCY = 10
_SHEETS_CHUNK_SIZE = 50
_EDU_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_EDU_STOP_TOKENS: frozenset[str] = frozenset(
    {"of", "in", "and", "the", "for", "at", "bs", "ba", "ms", "ma", "phd", "bsc", "msc"}
)
_EARLY_MERGE_DUPLICATE_STATUSES: frozenset[str] = frozenset({"NEW", "PARSED", "NEEDS_REVIEW"})


def _as_failure_stage(value: str) -> CVFailureStageLiteral:
    allowed = ("validation", "malware", "parse", "ocr", "extract", "dedup")
    return cast(CVFailureStageLiteral, value if value in allowed else "parse")


def _as_failure_status(value: str) -> CVFailureStatusLiteral:
    allowed = ("open", "retried", "resolved_manual", "discarded")
    return cast(CVFailureStatusLiteral, value if value in allowed else "open")


def _as_batch_status(value: str) -> CVBatchStatusLiteral:
    allowed = ("running", "completed", "completed_with_errors")
    return cast(CVBatchStatusLiteral, value if value in allowed else "running")


def _as_merge_status(value: str) -> MergeSuggestionStatusLiteral:
    allowed = ("pending", "merged", "dismissed")
    return cast(MergeSuggestionStatusLiteral, value if value in allowed else "pending")


def _serialize_candidate_summary(cand: Candidate) -> CandidateSummaryResponse:
    return CandidateSummaryResponse(
        id=cand.id,
        full_name=cand.full_name,
        email=cand.email,
        phone_e164=cand.phone_e164,
        location=cand.location,
        skills=[str(s) for s in (cand.skills or [])],
        education=[dict(e) for e in (cand.education or []) if isinstance(e, dict)],
        experience=[dict(e) for e in (cand.experience or []) if isinstance(e, dict)],
        languages=[str(lang) for lang in (cand.languages or [])],
        total_experience_years=(
            float(cand.total_experience_years) if cand.total_experience_years is not None else None
        ),
        extraction_confidence=dict(cand.extraction_confidence or {}),
        is_merged=bool(cand.is_merged),
        merged_into_candidate_id=cand.merged_into_candidate_id,
    )


def _serialize_application_intake(app: Application, cand: Candidate) -> ApplicationIntakeResponse:
    return ApplicationIntakeResponse(
        id=app.id,
        job_id=app.job_id,
        candidate_id=app.candidate_id,
        source_posting_id=app.source_posting_id,
        source_channel=app.source_channel,
        status=app.status,
        cv_filename=app.cv_filename,
        cv_mime_type=app.cv_mime_type,
        cv_size_bytes=int(app.cv_size_bytes) if app.cv_size_bytes is not None else None,
        cv_file_sha256=app.cv_file_sha256,
        cv_language=app.cv_language,
        quick_match_score=(
            float(app.quick_match_score) if app.quick_match_score is not None else None
        ),
        status_updated_at=app.status_updated_at,
        created_at=app.created_at,
        candidate=_serialize_candidate_summary(cand),
    )


def _serialize_failure(row: IngestionFailure) -> IngestionFailureResponse:
    return IngestionFailureResponse(
        id=row.id,
        batch_id=row.batch_id,
        job_id=row.job_id,
        filename=row.filename,
        cv_storage_key=row.cv_storage_key,
        cv_file_sha256=row.cv_file_sha256,
        mime_type=row.mime_type,
        size_bytes=int(row.size_bytes) if row.size_bytes is not None else None,
        failure_stage=_as_failure_stage(row.failure_stage),
        error_code=row.error_code,
        error_message=row.error_message,
        status=_as_failure_status(row.status),
        resolved_by=row.resolved_by,
        resolved_at=row.resolved_at,
        created_application_id=row.created_application_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _serialize_batch_progress(state: dict[str, Any]) -> CVBatchProgressResponse:
    raw_events = state.get("events") or []
    events = [
        CVBatchFileEvent(
            filename=str(ev.get("filename") or ""),
            status=str(ev.get("status") or ""),
            application_id=str(ev["application_id"]) if ev.get("application_id") else None,
            error_code=str(ev["error_code"]) if ev.get("error_code") else None,
            timestamp=str(ev.get("timestamp") or ""),
        )
        for ev in raw_events
        if isinstance(ev, dict)
    ]
    return CVBatchProgressResponse(
        batch_id=UUID(str(state["batch_id"])),
        job_id=UUID(str(state["job_id"])),
        uploaded=int(state["uploaded"]),
        skipped_exact_duplicates=int(state["skipped_exact_duplicates"]),
        queued=int(state["queued"]),
        processed=int(state["processed"]),
        parsed=int(state["parsed"]),
        needs_review=int(state["needs_review"]),
        failed=int(state["failed"]),
        status=_as_batch_status(str(state.get("status") or "running")),
        total_tokens=int(state.get("total_tokens", 0)),
        estimated_cost_usd=float(state.get("estimated_cost_usd", 0.0)),
        started_at=str(state.get("started_at") or ""),
        completed_at=str(state["completed_at"]) if state.get("completed_at") else None,
        events=events,
    )


def _education_tokens(education: list[Any] | None) -> set[str]:
    tokens: set[str] = set()
    for entry in education or []:
        if not isinstance(entry, dict):
            continue
        combined = f"{entry.get('institution', '')} {entry.get('degree', '')}".lower()
        for tok in _EDU_TOKEN_RE.findall(combined):
            if tok not in _EDU_STOP_TOKENS:
                tokens.add(tok)
    return tokens


async def _upsert_merge_suggestion(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    source_candidate_id: UUID,
    target_candidate_id: UUID,
    reasons: list[str],
    similarity_score: Decimal,
) -> CandidateMergeSuggestion | None:
    if source_candidate_id == target_candidate_id:
        return None

    existing = (
        await session.execute(
            select(CandidateMergeSuggestion).where(
                CandidateMergeSuggestion.tenant_id == tenant_id,
                or_(
                    (CandidateMergeSuggestion.source_candidate_id == source_candidate_id)
                    & (CandidateMergeSuggestion.target_candidate_id == target_candidate_id),
                    (CandidateMergeSuggestion.source_candidate_id == target_candidate_id)
                    & (CandidateMergeSuggestion.target_candidate_id == source_candidate_id),
                ),
            )
        )
    ).scalar_one_or_none()

    merged_reasons = sorted(set(reasons))
    clamped_score = max(Decimal("0.000"), min(Decimal("1.000"), similarity_score))

    if existing is not None:
        if existing.status == "pending":
            existing.match_reasons = sorted(set(existing.match_reasons or []) | set(merged_reasons))
            existing.similarity_score = max(existing.similarity_score, clamped_score)
            existing.updated_at = datetime.now(UTC)
        return existing

    suggestion = CandidateMergeSuggestion(
        tenant_id=tenant_id,
        source_candidate_id=source_candidate_id,
        target_candidate_id=target_candidate_id,
        match_reasons=merged_reasons,
        similarity_score=clamped_score,
        status="pending",
    )
    session.add(suggestion)
    await session.flush()
    return suggestion


async def detect_candidate_duplicates(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    candidate: Candidate,
    cv_file_sha256: str | None,
) -> list[CandidateMergeSuggestion]:
    """
    Non-destructive 4-signal duplicate detector scoped strictly to `tenant_id`.
    Signals:
    1. Exact `email_normalized` (`1.000`, `"email"`)
    2. Exact `phone_e164` (`0.980`, `"phone"`)
    3. Exact `cv_file_sha256` on another application (`1.000`, `"file_hash"`)
    4. Fuzzy `full_name` (`pg_trgm >= 0.65` or `SequenceMatcher >= 0.78`) AND
       overlapping education token (`"fuzzy_name_education"`)
    Never merges candidates automatically.
    """
    matches: dict[UUID, tuple[set[str], Decimal]] = {}

    def _add_match(target_id: UUID, reason: str, score: Decimal) -> None:
        if target_id == candidate.id:
            return
        cur_reasons, cur_score = matches.get(target_id, (set(), Decimal("0.000")))
        cur_reasons.add(reason)
        matches[target_id] = (cur_reasons, max(cur_score, score))

    # Signals 1 & 2: Exact normalized email / phone_e164 in a single query
    contact_clauses = []
    if candidate.email_normalized:
        contact_clauses.append(Candidate.email_normalized == candidate.email_normalized)
    if candidate.phone_e164:
        contact_clauses.append(Candidate.phone_e164 == candidate.phone_e164)

    if contact_clauses:
        contact_rows = (
            await session.execute(
                select(Candidate.id, Candidate.email_normalized, Candidate.phone_e164).where(
                    Candidate.tenant_id == tenant_id,
                    Candidate.id != candidate.id,
                    Candidate.is_merged.is_(False),
                    or_(*contact_clauses),
                )
            )
        ).all()
        for row_id, row_email, row_phone in contact_rows:
            if candidate.email_normalized and row_email == candidate.email_normalized:
                _add_match(row_id, "email", Decimal("1.000"))
            if candidate.phone_e164 and row_phone == candidate.phone_e164:
                _add_match(row_id, "phone", Decimal("0.980"))

    # Signal 3: Exact CV SHA-256 across another application in tenant
    if cv_file_sha256:
        hash_rows = (
            await session.execute(
                select(Application.candidate_id)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .where(
                    Application.tenant_id == tenant_id,
                    Application.cv_file_sha256 == cv_file_sha256,
                    Application.candidate_id != candidate.id,
                    Candidate.is_merged.is_(False),
                )
                .distinct()
            )
        ).scalars()
        for target_id in hash_rows:
            _add_match(target_id, "file_hash", Decimal("1.000"))

    # Signal 4: Fuzzy full_name (pg_trgm >= 0.65 OR SequenceMatcher >= 0.78) + education overlap
    cand_edu_tokens = _education_tokens(candidate.education)
    cand_name_low = (candidate.full_name or "").strip().lower()
    if cand_edu_tokens and len(cand_name_low) >= 3:
        sim_expr = func.similarity(func.lower(Candidate.full_name), cand_name_low)
        fuzzy_rows = (
            await session.execute(
                select(
                    Candidate.id,
                    Candidate.full_name,
                    Candidate.education,
                    sim_expr.label("sim"),
                )
                .where(
                    Candidate.tenant_id == tenant_id,
                    Candidate.id != candidate.id,
                    Candidate.is_merged.is_(False),
                    or_(
                        sim_expr >= 0.45,
                        func.lower(Candidate.full_name).startswith(cand_name_low[:3]),
                    ),
                )
                .limit(25)
            )
        ).all()
        for row_id, row_name, row_edu, pg_sim in fuzzy_rows:
            row_name_low = (row_name or "").strip().lower()
            seq_ratio = SequenceMatcher(None, cand_name_low, row_name_low).ratio()
            pg_sim_val = float(pg_sim or 0.0)
            if pg_sim_val < 0.65 and seq_ratio < 0.78:
                continue
            row_edu_tokens = _education_tokens(row_edu)
            if cand_edu_tokens & row_edu_tokens:
                best_sim = round(max(pg_sim_val, seq_ratio), 3)
                _add_match(
                    row_id,
                    "fuzzy_name_education",
                    Decimal(str(min(0.97, best_sim))).quantize(Decimal("0.001")),
                )

    created_suggestions: list[CandidateMergeSuggestion] = []
    for target_id, (reason_set, score) in matches.items():
        sugg = await _upsert_merge_suggestion(
            session,
            tenant_id=tenant_id,
            source_candidate_id=candidate.id,
            target_candidate_id=target_id,
            reasons=sorted(reason_set),
            similarity_score=score,
        )
        if sugg is not None:
            created_suggestions.append(sugg)

    return created_suggestions


class CVIngestionService:
    """Orchestrates Stage 8 bulk CV intake, DocuVerify extraction, failure queue & dedup."""

    @classmethod
    async def upload_cv_batch(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        files: list[UploadFile],
        source_channel: str | None = None,
        tracking_code: str | None = None,
    ) -> CVBatchUploadResponse:
        if not files or len(files) > MAX_CV_BATCH_FILES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"INVALID_BATCH_SIZE: Upload between 1 and {MAX_CV_BATCH_FILES} CV files.",
            )

        tenant_id = UUID(str(current_user.tenant_id))
        actor_uuid = UUID(str(current_user.user_id)) if current_user.user_id else None
        batch_id = uuid.uuid4()

        # Phase 1: Short RLS DB transaction to validate job, optional tracking code & existing hashes
        job = (
            await db.execute(
                select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job requisition not found.",
            )
        if job.status == "closed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="JOB_CLOSED: Cannot upload CVs to a closed job requisition.",
            )

        resolved_posting_id: UUID | None = None
        resolved_source_channel: str | None = (source_channel or "").strip().lower()[:32] or None
        if tracking_code and tracking_code.strip():
            cleaned_code = tracking_code.strip()
            posting = (
                await db.execute(
                    select(JobPosting)
                    .where(
                        JobPosting.tenant_id == tenant_id,
                        JobPosting.job_id == job_id,
                        JobPosting.tracking_code == cleaned_code,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if posting is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="TRACKING_CODE_NOT_FOUND: Tracking code does not match this job.",
                )
            resolved_posting_id = posting.id
            resolved_source_channel = posting.channel

        existing_hashes = set(
            (
                await db.execute(
                    select(Application.cv_file_sha256).where(
                        Application.tenant_id == tenant_id,
                        Application.job_id == job_id,
                        Application.cv_file_sha256.is_not(None),
                        Application.status != "DUPLICATE",
                    )
                )
            )
            .scalars()
            .all()
        )
        # Release DB transaction before ANY upload streaming, scanning, or storage I/O
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        # Phase 2: Stream, validate magic bytes, scan malware, dedupe & store (ZERO open DB tx)
        scanner = get_malware_scanner()
        seen_batch_hashes: set[str] = set()
        queued_items: list[dict[str, Any]] = []
        immediate_failure_rows: list[dict[str, Any]] = []
        file_statuses: list[CVUploadFileStatus] = []
        skipped_dups = 0
        initial_events: list[dict[str, Any]] = []

        for upload in files:
            raw_name = (upload.filename or "cv_upload").replace("\x00", "").strip() or "cv_upload"
            display_name = raw_name[:255]
            try:
                raw_bytes = await read_upload_bytes_limited(
                    upload,
                    max_bytes=MAX_CV_FILE_SIZE_BYTES,
                    error_code="FILE_TOO_LARGE",
                )
            except HTTPException as exc:
                fid = uuid.uuid4()
                immediate_failure_rows.append(
                    {
                        "id": fid,
                        "filename": display_name,
                        "cv_storage_key": None,
                        "cv_file_sha256": None,
                        "mime_type": upload.content_type,
                        "size_bytes": None,
                        "failure_stage": "validation",
                        "error_code": "FILE_TOO_LARGE",
                        "error_message": str(exc.detail)[:500],
                    }
                )
                file_statuses.append(
                    CVUploadFileStatus(
                        filename=display_name,
                        status="failed",
                        failure_stage="validation",
                        error_code="FILE_TOO_LARGE",
                        error_message=str(exc.detail)[:300],
                        failure_id=fid,
                    )
                )
                initial_events.append(
                    {
                        "filename": display_name,
                        "status": "failed",
                        "application_id": None,
                        "error_code": "FILE_TOO_LARGE",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                continue

            try:
                validated = validate_cv_upload_bytes(
                    raw_bytes,
                    display_name,
                    upload.content_type,
                    max_size_bytes=MAX_CV_FILE_SIZE_BYTES,
                )
            except CVUploadValidationError as exc:
                fid = uuid.uuid4()
                immediate_failure_rows.append(
                    {
                        "id": fid,
                        "filename": display_name,
                        "cv_storage_key": None,
                        "cv_file_sha256": exc.sha256_hex,
                        "mime_type": exc.mime_type or upload.content_type,
                        "size_bytes": exc.size_bytes,
                        "failure_stage": "validation",
                        "error_code": exc.error_code,
                        "error_message": exc.message[:500],
                    }
                )
                file_statuses.append(
                    CVUploadFileStatus(
                        filename=display_name,
                        status="failed",
                        sha256_hex=exc.sha256_hex,
                        size_bytes=exc.size_bytes,
                        mime_type=exc.mime_type,
                        failure_stage="validation",
                        error_code=exc.error_code,
                        error_message=exc.message[:300],
                        failure_id=fid,
                    )
                )
                initial_events.append(
                    {
                        "filename": display_name,
                        "status": "failed",
                        "application_id": None,
                        "error_code": exc.error_code,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                continue

            scan_res = await scanner.scan(raw_bytes, filename=validated.filename)
            if not scan_res.clean:
                fid = uuid.uuid4()
                err_code = "MALWARE_DETECTED"
                err_msg = (
                    f"Blocked by {scan_res.scanner} malware scanner: "
                    f"{scan_res.threat_name or 'threat_detected'}."
                )
                immediate_failure_rows.append(
                    {
                        "id": fid,
                        "filename": validated.filename,
                        "cv_storage_key": None,
                        "cv_file_sha256": validated.sha256_hex,
                        "mime_type": validated.mime_type,
                        "size_bytes": validated.size_bytes,
                        "failure_stage": "malware",
                        "error_code": err_code,
                        "error_message": err_msg,
                    }
                )
                file_statuses.append(
                    CVUploadFileStatus(
                        filename=validated.filename,
                        status="failed",
                        sha256_hex=validated.sha256_hex,
                        size_bytes=validated.size_bytes,
                        mime_type=validated.mime_type,
                        failure_stage="malware",
                        error_code=err_code,
                        error_message=err_msg,
                        failure_id=fid,
                    )
                )
                initial_events.append(
                    {
                        "filename": validated.filename,
                        "status": "failed",
                        "application_id": None,
                        "error_code": err_code,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                continue

            if validated.sha256_hex in existing_hashes or validated.sha256_hex in seen_batch_hashes:
                skipped_dups += 1
                file_statuses.append(
                    CVUploadFileStatus(
                        filename=validated.filename,
                        status="skipped_exact_duplicate",
                        sha256_hex=validated.sha256_hex,
                        size_bytes=validated.size_bytes,
                        mime_type=validated.mime_type,
                    )
                )
                initial_events.append(
                    {
                        "filename": validated.filename,
                        "status": "skipped_exact_duplicate",
                        "application_id": None,
                        "error_code": None,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                continue

            seen_batch_hashes.add(validated.sha256_hex)
            stored = await StorageHelper.store_file(
                tenant_id=tenant_id,
                category=_CV_STORAGE_CATEGORY,
                file_name=validated.safe_filename,
                content=raw_bytes,
                mime_type=validated.mime_type,
                storage_provider=settings.STORAGE_BACKEND,
                encrypt=False,
            )
            queued_items.append(
                {
                    "filename": validated.filename,
                    "storage_provider": stored.storage_provider,
                    "storage_key": stored.storage_key,
                    "sha256_hex": validated.sha256_hex,
                    "mime_type": validated.mime_type,
                    "size_bytes": validated.size_bytes,
                }
            )
            file_statuses.append(
                CVUploadFileStatus(
                    filename=validated.filename,
                    status="queued",
                    sha256_hex=validated.sha256_hex,
                    size_bytes=validated.size_bytes,
                    mime_type=validated.mime_type,
                )
            )

        # Phase 3: Short RLS DB transaction to persist immediate failures & batch audit log
        for row in immediate_failure_rows:
            db.add(
                IngestionFailure(
                    id=row["id"],
                    tenant_id=tenant_id,
                    batch_id=batch_id,
                    job_id=job_id,
                    filename=row["filename"],
                    cv_storage_key=row["cv_storage_key"],
                    cv_file_sha256=row["cv_file_sha256"],
                    mime_type=row["mime_type"],
                    size_bytes=row["size_bytes"],
                    failure_stage=row["failure_stage"],
                    error_code=row["error_code"],
                    error_message=row["error_message"],
                    status="open",
                )
            )

        await write_audit(
            db,
            action="cv_batch.uploaded",
            target_type="job",
            target_id=job_id,
            actor_id=actor_uuid,
            tenant_id=tenant_id,
            details={
                "batch_id": str(batch_id),
                "uploaded": len(files),
                "queued": len(queued_items),
                "skipped_exact_duplicates": skipped_dups,
                "immediate_failures": len(immediate_failure_rows),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        await init_batch_progress(
            tenant_id=tenant_id,
            job_id=job_id,
            batch_id=batch_id,
            uploaded=len(files),
            skipped_exact_duplicates=skipped_dups,
            queued=len(queued_items),
            immediate_failed=len(immediate_failure_rows),
            initial_events=initial_events,
        )

        # Phase 4: Dispatch inline (test/INGEST_INLINE) or durable Temporal workflow
        dispatch_mode: Literal["inline", "temporal", "none"] = "none"
        workflow_id: str | None = None

        if queued_items:
            if settings.should_ingest_inline:
                dispatch_mode = "inline"
                await cls.run_batch_inline(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    batch_id=batch_id,
                    actor_user_id=actor_uuid,
                    source_posting_id=resolved_posting_id,
                    source_channel=resolved_source_channel,
                    items=queued_items,
                    concurrency=_BATCH_CONCURRENCY,
                )
            else:
                workflow_id = f"cv-batch-{tenant_id}-{batch_id}"
                try:
                    from app.workflows.cv_batch_workflow import (
                        CVBatchIngestionWorkflow,
                        CVBatchItemInput,
                        CVBatchWorkflowInput,
                    )

                    client = await connect_temporal_client()
                    wf_input = CVBatchWorkflowInput(
                        tenant_id=str(tenant_id),
                        job_id=str(job_id),
                        batch_id=str(batch_id),
                        actor_user_id=str(actor_uuid) if actor_uuid else None,
                        source_posting_id=(
                            str(resolved_posting_id) if resolved_posting_id else None
                        ),
                        source_channel=resolved_source_channel,
                        items=[
                            CVBatchItemInput(
                                filename=item["filename"],
                                storage_provider=item["storage_provider"],
                                storage_key=item["storage_key"],
                                sha256_hex=item["sha256_hex"],
                                mime_type=item["mime_type"],
                                size_bytes=item["size_bytes"],
                            )
                            for item in queued_items
                        ],
                        concurrency=_BATCH_CONCURRENCY,
                    )
                    await client.start_workflow(
                        CVBatchIngestionWorkflow.run,
                        wf_input,
                        id=workflow_id,
                        task_queue=settings.TEMPORAL_TASK_QUEUE,
                    )
                    dispatch_mode = "temporal"
                except Exception as exc:
                    if settings.ENVIRONMENT != "development":
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=f"TEMPORAL_UNAVAILABLE: Could not start CV batch workflow ({type(exc).__name__}).",
                        ) from exc
                    logger.warning(
                        "Temporal unavailable in development; running CV batch inline (%s)",
                        type(exc).__name__,
                    )
                    workflow_id = None
                    dispatch_mode = "inline"
                    await cls.run_batch_inline(
                        tenant_id=tenant_id,
                        job_id=job_id,
                        batch_id=batch_id,
                        actor_user_id=actor_uuid,
                        source_posting_id=resolved_posting_id,
                        source_channel=resolved_source_channel,
                        items=queued_items,
                        concurrency=_BATCH_CONCURRENCY,
                    )

        return CVBatchUploadResponse(
            batch_id=batch_id,
            job_id=job_id,
            uploaded=len(files),
            queued=len(queued_items),
            skipped_exact_duplicates=skipped_dups,
            immediate_failures=len(immediate_failure_rows),
            dispatch_mode=dispatch_mode,
            workflow_id=workflow_id,
            items=file_statuses,
        )

    @classmethod
    async def run_batch_inline(
        cls,
        *,
        tenant_id: UUID,
        job_id: UUID,
        batch_id: UUID,
        actor_user_id: UUID | None,
        source_posting_id: UUID | None,
        source_channel: str | None,
        items: list[dict[str, Any]],
        concurrency: int = _BATCH_CONCURRENCY,
    ) -> dict[str, Any]:
        """Executes bounded concurrency-10 CV processing and batched Sheets enqueue inline."""
        sem = asyncio.Semaphore(max(1, min(_BATCH_CONCURRENCY, int(concurrency))))

        async def _run_one(item: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                return await cls.process_single_cv_item(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    batch_id=batch_id,
                    filename=str(item["filename"]),
                    storage_provider=str(item["storage_provider"]),
                    storage_key=str(item["storage_key"]),
                    sha256_hex=str(item["sha256_hex"]),
                    mime_type=str(item["mime_type"]),
                    size_bytes=int(item["size_bytes"]),
                    actor_user_id=actor_user_id,
                    source_posting_id=source_posting_id,
                    source_channel=source_channel,
                    run_duplicate_check=False,
                )

        outcomes = await asyncio.gather(*[_run_one(it) for it in items], return_exceptions=True)
        sheets_rows: list[dict[str, Any]] = []
        candidate_ids: list[UUID] = []
        for out in outcomes:
            if isinstance(out, dict):
                if out.get("sheets_row"):
                    sheets_rows.append(dict(out["sheets_row"]))
                raw_cid = out.get("candidate_id")
                if raw_cid:
                    candidate_ids.append(UUID(str(raw_cid)))

        await cls.run_post_batch_duplicate_sweep(
            tenant_id=tenant_id,
            candidate_ids=candidate_ids,
        )
        await cls.enqueue_batch_sheets_sync(
            tenant_id=tenant_id,
            batch_id=batch_id,
            rows=sheets_rows,
            chunk_size=_SHEETS_CHUNK_SIZE,
        )
        final_state = await finalize_batch_progress(tenant_id=tenant_id, batch_id=batch_id)
        return final_state or {}

    @classmethod
    async def run_post_batch_duplicate_sweep(
        cls,
        *,
        tenant_id: UUID,
        candidate_ids: list[UUID],
    ) -> int:
        """
        Deterministically re-runs `detect_candidate_duplicates(...)` for all candidates
        created in a concurrent batch once every item transaction has committed, preventing
        `READ COMMITTED` visibility races between sibling uploads (e.g. `01_clean.pdf` +
        `07_duplicate.pdf` in the same batch).
        """
        unique_ids = list(dict.fromkeys(candidate_ids))
        if not unique_ids:
            return 0

        suggestions_touched = 0
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            try:
                candidates = (
                    (
                        await session.execute(
                            select(Candidate).where(
                                Candidate.tenant_id == tenant_id,
                                Candidate.id.in_(unique_ids),
                                Candidate.is_merged.is_(False),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if not candidates:
                    await session.commit()
                    return 0

                app_rows = (
                    await session.execute(
                        select(Application.candidate_id, Application.cv_file_sha256)
                        .where(
                            Application.tenant_id == tenant_id,
                            Application.candidate_id.in_(unique_ids),
                        )
                        .order_by(Application.created_at.desc())
                    )
                ).all()
                sha_by_cand: dict[UUID, str | None] = {}
                for cand_id, sha_val in app_rows:
                    sha_by_cand.setdefault(cand_id, sha_val)

                for cand in candidates:
                    found = await detect_candidate_duplicates(
                        session,
                        tenant_id=tenant_id,
                        candidate=cand,
                        cv_file_sha256=sha_by_cand.get(cand.id),
                    )
                    suggestions_touched += len(found)

                await session.commit()
                return suggestions_touched
            except Exception as exc:
                await session.rollback()
                logger.warning(
                    "Post-batch duplicate sweep failed for tenant=%s (%s)",
                    tenant_id,
                    type(exc).__name__,
                )
                return 0

    @classmethod
    async def process_single_cv_item(
        cls,
        *,
        tenant_id: UUID,
        job_id: UUID,
        batch_id: UUID,
        filename: str,
        storage_provider: str,
        storage_key: str,
        sha256_hex: str,
        mime_type: str,
        size_bytes: int,
        actor_user_id: UUID | None = None,
        source_posting_id: UUID | None = None,
        source_channel: str | None = None,
        retry_failure_id: UUID | None = None,
        record_progress: bool = True,
        run_duplicate_check: bool = True,
        gateway: ModelGateway | None = None,
    ) -> dict[str, Any]:
        """
        Processes a single stored CV with ZERO open DB transactions during storage read,
        isolated subprocess parse/OCR, or tool-less DocuVerify LLM extraction.
        """
        # Step 1: Read bytes from storage (NO DB tx open)
        try:
            content = await StorageHelper.read_file(
                tenant_id=tenant_id,
                storage_provider=storage_provider,
                storage_key=storage_key,
                expected_sha256=sha256_hex,
                encrypted=False,
            )
        except (
            StorageIntegrityError,
            FileNotFoundError,
            PermissionError,
            OSError,
            ValueError,
        ) as exc:
            err_msg = f"Failed reading stored CV artifact ({type(exc).__name__})."
            return await cls._record_processing_failure(
                tenant_id=tenant_id,
                job_id=job_id,
                batch_id=batch_id,
                filename=filename,
                storage_key=storage_key,
                sha256_hex=sha256_hex,
                mime_type=mime_type,
                size_bytes=size_bytes,
                failure_stage="parse",
                error_code="STORAGE_READ_FAILED",
                error_message=err_msg,
                retry_failure_id=retry_failure_id,
                record_progress=record_progress,
            )

        # Step 2: Isolated parse / OCR (NO DB tx open)
        try:
            parsed = await parse_cv_bytes_isolated(
                content,
                file_name=filename,
                mime_type=mime_type,
            )
        except CVParseError as exc:
            return await cls._record_processing_failure(
                tenant_id=tenant_id,
                job_id=job_id,
                batch_id=batch_id,
                filename=filename,
                storage_key=storage_key,
                sha256_hex=sha256_hex,
                mime_type=mime_type,
                size_bytes=size_bytes,
                failure_stage=exc.failure_stage,
                error_code=exc.error_code,
                error_message=exc.message,
                retry_failure_id=retry_failure_id,
                record_progress=record_progress,
            )

        # Step 3: Tool-less ModelRoute.CHEAP extraction (NO DB tx open)
        try:
            extraction = await extract_cv_fields(parsed, gateway=gateway)
        except CVExtractionFailedError as exc:
            return await cls._record_processing_failure(
                tenant_id=tenant_id,
                job_id=job_id,
                batch_id=batch_id,
                filename=filename,
                storage_key=storage_key,
                sha256_hex=sha256_hex,
                mime_type=mime_type,
                size_bytes=size_bytes,
                failure_stage="extract",
                error_code=exc.error_code,
                error_message=exc.message,
                retry_failure_id=retry_failure_id,
                record_progress=record_progress,
            )

        # Step 4: Deterministic code validation ("LLM proposes, code decides")
        draft = extraction.draft
        clean_name = str(strip_cnic_and_pii_hygiene(draft.full_name or "")).strip()[:200]
        email_val, email_norm, email_flags = normalize_candidate_email(draft.email)
        phone_e164, phone_flags = normalize_pk_phone(draft.phone)
        location_val = str(strip_cnic_and_pii_hygiene(draft.location or "")).strip()[:200] or None
        clean_links = [str(strip_cnic_and_pii_hygiene(lnk))[:500] for lnk in draft.links[:20]]
        clean_skills = list(
            dict.fromkeys(
                s for s in (str(strip_cnic_and_pii_hygiene(sk)).strip() for sk in draft.skills) if s
            )
        )[:50]
        clean_edu = [strip_cnic_and_pii_hygiene(item.model_dump()) for item in draft.education[:20]]
        norm_exp, total_exp_years, exp_flags = validate_and_compute_experience_years(
            [item.model_dump() for item in draft.experience[:30]]
        )
        clean_langs = list(
            dict.fromkeys(
                lg
                for lg in (str(strip_cnic_and_pii_hygiene(x)).strip() for x in draft.languages)
                if lg
            )
        )[:15]
        needs_review, review_reasons = needs_human_review_check(
            full_name=clean_name or None,
            email_normalized=email_norm,
            phone_e164=phone_e164,
            field_confidence=draft.field_confidence,
            extraction_degraded=extraction.extraction_degraded,
        )
        persisted_name = clean_name or "Unknown Candidate"
        target_status = ApplicationStatus.NEEDS_REVIEW if needs_review else ApplicationStatus.PARSED

        # Step 5: Short RLS DB transaction
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            try:
                job = (
                    await session.execute(
                        select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
                    )
                ).scalar_one_or_none()
                if job is None:
                    raise LookupError(f"Job '{job_id}' not found in tenant '{tenant_id}'.")

                existing_app = (
                    await session.execute(
                        select(Application, Candidate)
                        .join(Candidate, Candidate.id == Application.candidate_id)
                        .where(
                            Application.tenant_id == tenant_id,
                            Application.job_id == job_id,
                            Application.cv_file_sha256 == sha256_hex,
                            Application.status != "DUPLICATE",
                        )
                        .limit(1)
                    )
                ).first()
                if existing_app is not None:
                    ex_app, ex_cand = existing_app
                    await session.commit()
                    outcome_key = "needs_review" if ex_app.status == "NEEDS_REVIEW" else "parsed"
                    return {
                        "ok": True,
                        "status": outcome_key,
                        "application_id": str(ex_app.id),
                        "candidate_id": str(ex_cand.id),
                        "duplicate_skipped": True,
                        "sheets_row": None,
                    }

                quick_match = compute_quick_match_score(
                    candidate_skills=clean_skills,
                    total_experience_years=total_exp_years,
                    required_skills=[str(s) for s in (job.required_skills or [])],
                    min_experience_years=job.min_experience_years,
                    max_experience_years=job.max_experience_years,
                )

                confidence_payload: dict[str, Any] = dict(draft.field_confidence)
                confidence_payload["ocr_used"] = parsed.ocr_used
                confidence_payload["page_count"] = parsed.page_count
                confidence_payload["cnic_redacted"] = parsed.cnic_redacted
                if parsed.injection_signals:
                    confidence_payload["injection_signals"] = parsed.injection_signals
                all_flags = [*email_flags, *phone_flags, *exp_flags, *review_reasons]
                if all_flags:
                    confidence_payload["validation_flags"] = sorted(set(all_flags))

                candidate = Candidate(
                    tenant_id=tenant_id,
                    full_name=persisted_name,
                    email=email_val,
                    email_normalized=email_norm,
                    phone_e164=phone_e164,
                    location=location_val,
                    links=clean_links,
                    skills=clean_skills,
                    education=clean_edu,
                    experience=norm_exp,
                    languages=clean_langs,
                    total_experience_years=total_exp_years,
                    extraction_confidence=confidence_payload,
                )
                session.add(candidate)
                await session.flush()

                application = Application(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    candidate_id=candidate.id,
                    source_posting_id=source_posting_id,
                    source_channel=source_channel,
                    status=ApplicationStatus.NEW.value,
                    cv_storage_key=storage_key,
                    cv_file_sha256=sha256_hex,
                    cv_filename=filename[:255],
                    cv_mime_type=mime_type[:128],
                    cv_size_bytes=size_bytes,
                    cv_language=parsed.cv_language,
                    quick_match_score=quick_match,
                )
                session.add(application)
                await session.flush()

                await transition_application_status(
                    session,
                    tenant_id=tenant_id,
                    application_id=application.id,
                    to_status=target_status,
                    actor=RecruitmentActor.SYSTEM,
                    actor_user_id=actor_user_id,
                    reason=(
                        "Missing/low-confidence CV fields require HR review"
                        if target_status == ApplicationStatus.NEEDS_REVIEW
                        else "DocuVerify parsed and validated CV"
                    ),
                )

                if run_duplicate_check:
                    await detect_candidate_duplicates(
                        session,
                        tenant_id=tenant_id,
                        candidate=candidate,
                        cv_file_sha256=sha256_hex,
                    )

                if retry_failure_id is not None:
                    failure_row = (
                        await session.execute(
                            select(IngestionFailure).where(
                                IngestionFailure.id == retry_failure_id,
                                IngestionFailure.tenant_id == tenant_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if failure_row is not None:
                        failure_row.status = "retried"
                        failure_row.resolved_by = actor_user_id
                        failure_row.resolved_at = datetime.now(UTC)
                        failure_row.created_application_id = application.id
                        failure_row.updated_at = datetime.now(UTC)

                sheets_row = {
                    "application_id": str(application.id),
                    "job_title": job.title,
                    "candidate_name": candidate.full_name,
                    "email": candidate.email or "",
                    "status": target_status.value,
                    "quick_match_score": float(quick_match),
                }
                await session.commit()

                outcome_status = (
                    "needs_review" if target_status == ApplicationStatus.NEEDS_REVIEW else "parsed"
                )
                if record_progress:
                    await record_batch_item_outcome(
                        tenant_id=tenant_id,
                        batch_id=batch_id,
                        filename=filename,
                        outcome_status=outcome_status,
                        application_id=str(application.id),
                        total_tokens=extraction.total_tokens,
                        estimated_cost_usd=extraction.estimated_cost_usd,
                    )

                return {
                    "ok": True,
                    "status": outcome_status,
                    "application_id": str(application.id),
                    "candidate_id": str(candidate.id),
                    "quick_match_score": float(quick_match),
                    "cv_language": parsed.cv_language,
                    "ocr_used": parsed.ocr_used,
                    "sheets_row": sheets_row,
                    "total_tokens": extraction.total_tokens,
                    "estimated_cost_usd": extraction.estimated_cost_usd,
                }
            except Exception as exc:
                await session.rollback()
                logger.warning(
                    "CV persistence failed for job=%s file=%s (%s)",
                    job_id,
                    filename,
                    type(exc).__name__,
                )
                return await cls._record_processing_failure(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    batch_id=batch_id,
                    filename=filename,
                    storage_key=storage_key,
                    sha256_hex=sha256_hex,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    failure_stage="parse",
                    error_code="PERSISTENCE_FAILED",
                    error_message=f"Could not persist parsed CV ({type(exc).__name__}).",
                    retry_failure_id=retry_failure_id,
                    record_progress=record_progress,
                )

    @staticmethod
    async def _record_processing_failure(
        *,
        tenant_id: UUID,
        job_id: UUID,
        batch_id: UUID,
        filename: str,
        storage_key: str | None,
        sha256_hex: str | None,
        mime_type: str | None,
        size_bytes: int | None,
        failure_stage: str,
        error_code: str,
        error_message: str,
        retry_failure_id: UUID | None,
        record_progress: bool,
    ) -> dict[str, Any]:
        safe_stage = _as_failure_stage(failure_stage)
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            try:
                if retry_failure_id is not None:
                    existing = (
                        await session.execute(
                            select(IngestionFailure).where(
                                IngestionFailure.id == retry_failure_id,
                                IngestionFailure.tenant_id == tenant_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        existing.failure_stage = safe_stage
                        existing.error_code = error_code[:64]
                        existing.error_message = error_message[:500]
                        existing.updated_at = datetime.now(UTC)
                        failure_id = existing.id
                    else:
                        failure_id = retry_failure_id
                else:
                    row = IngestionFailure(
                        tenant_id=tenant_id,
                        batch_id=batch_id,
                        job_id=job_id,
                        filename=filename[:255],
                        cv_storage_key=storage_key,
                        cv_file_sha256=sha256_hex,
                        mime_type=mime_type[:128] if mime_type else None,
                        size_bytes=size_bytes,
                        failure_stage=safe_stage,
                        error_code=error_code[:64],
                        error_message=error_message[:500],
                        status="open",
                    )
                    session.add(row)
                    await session.flush()
                    failure_id = row.id
                await session.commit()
            except Exception:
                await session.rollback()
                failure_id = retry_failure_id or uuid.uuid4()

        if record_progress:
            await record_batch_item_outcome(
                tenant_id=tenant_id,
                batch_id=batch_id,
                filename=filename,
                outcome_status="failed",
                error_code=error_code,
            )

        return {
            "ok": False,
            "status": "failed",
            "failure_id": str(failure_id),
            "failure_stage": safe_stage,
            "error_code": error_code,
            "error_message": error_message[:300],
            "sheets_row": None,
        }

    @staticmethod
    async def enqueue_batch_sheets_sync(
        *,
        tenant_id: UUID,
        batch_id: UUID,
        rows: list[dict[str, Any]],
        chunk_size: int = _SHEETS_CHUNK_SIZE,
    ) -> int:
        if not rows:
            return 0
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            try:
                created = await SheetsSyncService.enqueue_recruitment_sync_batch(
                    session,
                    tenant_id=tenant_id,
                    rows=rows,
                    chunk_size=chunk_size,
                )
                await session.commit()
                return len(created)
            except Exception as exc:
                await session.rollback()
                logger.warning(
                    "Failed enqueueing Sheets sync batch for tenant=%s batch=%s (%s)",
                    tenant_id,
                    batch_id,
                    type(exc).__name__,
                )
                return 0

    @staticmethod
    async def get_job_batch_progress(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        batch_id: UUID,
    ) -> CVBatchProgressResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        job_exists = (
            await db.execute(
                select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Job requisition not found."
            )

        state = await get_batch_progress(tenant_id=tenant_id, batch_id=batch_id)
        if state is None or str(state.get("job_id")) != str(job_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="CV batch not found for this job.",
            )
        return _serialize_batch_progress(state)

    @classmethod
    async def stream_batch_events(
        cls,
        *,
        tenant_id: UUID,
        job_id: UUID,
        batch_id: UUID,
        poll_interval_seconds: float = 0.2,
        max_wait_seconds: float = 120.0,
    ) -> AsyncIterator[str]:
        """Yields `event: progress` frames and a terminal `event: complete` SSE frame."""
        elapsed = 0.0
        last_signature: tuple[int, int, int, str] | None = None
        while elapsed <= max_wait_seconds:
            state = await get_batch_progress(tenant_id=tenant_id, batch_id=batch_id)
            if state is None or str(state.get("job_id")) != str(job_id):
                break
            resp = _serialize_batch_progress(state)
            sig = (resp.processed, resp.failed, resp.skipped_exact_duplicates, resp.status)
            if sig != last_signature:
                payload = json.dumps(resp.model_dump(mode="json"))
                event_name = "complete" if resp.status != "running" else "progress"
                yield f"event: {event_name}\ndata: {payload}\n\n"
                last_signature = sig
            if resp.status != "running":
                return
            await asyncio.sleep(poll_interval_seconds)
            elapsed += poll_interval_seconds

        final_state = await get_batch_progress(tenant_id=tenant_id, batch_id=batch_id)
        if final_state is not None and str(final_state.get("job_id")) == str(job_id):
            payload = json.dumps(_serialize_batch_progress(final_state).model_dump(mode="json"))
            yield f"event: complete\ndata: {payload}\n\n"

    @staticmethod
    async def list_job_applications(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        status_filter: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ApplicationIntakeListResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        job_exists = (
            await db.execute(
                select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Job requisition not found."
            )

        filters = [Application.tenant_id == tenant_id, Application.job_id == job_id]
        if status_filter:
            filters.append(Application.status == status_filter)

        total = int(
            (await db.execute(select(func.count(Application.id)).where(*filters))).scalar_one()
        )
        rows = (
            await db.execute(
                select(Application, Candidate)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .where(*filters)
                .order_by(Application.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        items = [_serialize_application_intake(app, cand) for app, cand in rows]
        return ApplicationIntakeListResponse(items=items, total=total, limit=limit, offset=offset)

    @staticmethod
    async def list_ingestion_failures(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        status_filter: str | None = None,
        batch_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> IngestionFailureListResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        job_exists = (
            await db.execute(
                select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Job requisition not found."
            )

        base_filters = [IngestionFailure.tenant_id == tenant_id, IngestionFailure.job_id == job_id]
        if batch_id is not None:
            base_filters.append(IngestionFailure.batch_id == batch_id)

        counts_rows = (
            await db.execute(
                select(IngestionFailure.status, func.count(IngestionFailure.id))
                .where(*base_filters)
                .group_by(IngestionFailure.status)
            )
        ).all()
        counts_map = {str(st): int(cnt) for st, cnt in counts_rows}

        list_filters = list(base_filters)
        if status_filter:
            list_filters.append(IngestionFailure.status == status_filter)

        total = int(
            (
                await db.execute(select(func.count(IngestionFailure.id)).where(*list_filters))
            ).scalar_one()
        )
        rows = (
            (
                await db.execute(
                    select(IngestionFailure)
                    .where(*list_filters)
                    .order_by(IngestionFailure.created_at.desc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return IngestionFailureListResponse(
            items=[_serialize_failure(r) for r in rows],
            total=total,
            open_count=counts_map.get("open", 0),
            retried_count=counts_map.get("retried", 0),
            resolved_manual_count=counts_map.get("resolved_manual", 0),
            discarded_count=counts_map.get("discarded", 0),
            limit=limit,
            offset=offset,
        )

    @classmethod
    async def retry_ingestion_failure(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        failure_id: UUID,
    ) -> IngestionFailureRetryResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_uuid = UUID(str(current_user.user_id)) if current_user.user_id else None

        failure = (
            await db.execute(
                select(IngestionFailure).where(
                    IngestionFailure.id == failure_id,
                    IngestionFailure.job_id == job_id,
                    IngestionFailure.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if failure is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ingestion failure record not found.",
            )
        if failure.status != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"FAILURE_ALREADY_RESOLVED: Cannot retry failure in status '{failure.status}'.",
            )
        if not failure.cv_storage_key or not failure.cv_file_sha256 or not failure.mime_type:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="NO_STORED_ARTIFACT: This failure has no stored CV file to retry; use manual entry or discard.",
            )

        snap_batch_id = failure.batch_id
        snap_filename = failure.filename
        snap_key = failure.cv_storage_key
        snap_sha = failure.cv_file_sha256
        snap_mime = failure.mime_type
        snap_size = int(failure.size_bytes or 0)
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        res = await cls.process_single_cv_item(
            tenant_id=tenant_id,
            job_id=job_id,
            batch_id=snap_batch_id,
            filename=snap_filename,
            storage_provider=settings.STORAGE_BACKEND,
            storage_key=snap_key,
            sha256_hex=snap_sha,
            mime_type=snap_mime,
            size_bytes=snap_size,
            actor_user_id=actor_uuid,
            retry_failure_id=failure_id,
            record_progress=False,
        )
        if res.get("sheets_row"):
            await cls.enqueue_batch_sheets_sync(
                tenant_id=tenant_id,
                batch_id=snap_batch_id,
                rows=[dict(res["sheets_row"])],
                chunk_size=_SHEETS_CHUNK_SIZE,
            )

        refreshed = (
            await db.execute(
                select(IngestionFailure).where(
                    IngestionFailure.id == failure_id,
                    IngestionFailure.tenant_id == tenant_id,
                )
            )
        ).scalar_one()
        return IngestionFailureRetryResponse(
            failure=_serialize_failure(refreshed),
            succeeded=bool(res.get("ok")),
            application_id=UUID(res["application_id"]) if res.get("application_id") else None,
            application_status=(
                ("NEEDS_REVIEW" if res.get("status") == "needs_review" else "PARSED")
                if res.get("ok")
                else None
            ),
            error_code=str(res["error_code"]) if res.get("error_code") else None,
            error_message=str(res["error_message"]) if res.get("error_message") else None,
        )

    @staticmethod
    async def resolve_failure_manual_entry(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        failure_id: UUID,
        payload: ManualCandidateEntryRequest,
    ) -> ManualCandidateEntryResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_uuid = UUID(str(current_user.user_id)) if current_user.user_id else None

        failure = (
            await db.execute(
                select(IngestionFailure)
                .where(
                    IngestionFailure.id == failure_id,
                    IngestionFailure.job_id == job_id,
                    IngestionFailure.tenant_id == tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if failure is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ingestion failure record not found.",
            )
        if failure.status != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"FAILURE_ALREADY_RESOLVED: Failure is already '{failure.status}'.",
            )

        job = (
            await db.execute(
                select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job requisition not found.",
            )

        clean_name = str(strip_cnic_and_pii_hygiene(payload.full_name)).strip()[:200]
        email_val, email_norm, _ = normalize_candidate_email(payload.email)
        phone_e164, _ = normalize_pk_phone(payload.phone)
        location_val = str(strip_cnic_and_pii_hygiene(payload.location or "")).strip()[:200] or None
        clean_skills = [
            str(strip_cnic_and_pii_hygiene(s)).strip() for s in payload.skills if str(s).strip()
        ]
        clean_edu = [strip_cnic_and_pii_hygiene(e) for e in payload.education]
        exp_dec = (
            Decimal(str(payload.total_experience_years)).quantize(Decimal("0.1"))
            if payload.total_experience_years is not None
            else None
        )

        quick_match = compute_quick_match_score(
            candidate_skills=clean_skills,
            total_experience_years=exp_dec,
            required_skills=[str(s) for s in (job.required_skills or [])],
            min_experience_years=job.min_experience_years,
            max_experience_years=job.max_experience_years,
        )

        candidate = Candidate(
            tenant_id=tenant_id,
            full_name=clean_name,
            email=email_val,
            email_normalized=email_norm,
            phone_e164=phone_e164,
            location=location_val,
            skills=clean_skills,
            education=clean_edu,
            experience=[],
            languages=[],
            total_experience_years=exp_dec,
            extraction_confidence={"manual_entry": True},
        )
        db.add(candidate)
        await db.flush()

        application = Application(
            tenant_id=tenant_id,
            job_id=job_id,
            candidate_id=candidate.id,
            status=ApplicationStatus.NEW.value,
            cv_storage_key=failure.cv_storage_key,
            cv_file_sha256=failure.cv_file_sha256,
            cv_filename=failure.filename,
            cv_mime_type=failure.mime_type,
            cv_size_bytes=failure.size_bytes,
            cv_language="en",
            quick_match_score=quick_match,
        )
        db.add(application)
        await db.flush()

        await transition_application_status(
            db,
            tenant_id=tenant_id,
            application_id=application.id,
            to_status=ApplicationStatus.PARSED,
            actor=RecruitmentActor.SYSTEM,
            actor_user_id=actor_uuid,
            reason="Manual HR entry resolved ingestion failure",
        )
        await detect_candidate_duplicates(
            db,
            tenant_id=tenant_id,
            candidate=candidate,
            cv_file_sha256=failure.cv_file_sha256,
        )

        now_utc = datetime.now(UTC)
        failure.status = "resolved_manual"
        failure.resolved_by = actor_uuid
        failure.resolved_at = now_utc
        failure.created_application_id = application.id
        failure.updated_at = now_utc

        await SheetsSyncService.enqueue_recruitment_sync_batch(
            db,
            tenant_id=tenant_id,
            rows=[
                {
                    "application_id": str(application.id),
                    "job_title": job.title,
                    "candidate_name": candidate.full_name,
                    "email": candidate.email or "",
                    "status": application.status,
                    "quick_match_score": float(quick_match),
                }
            ],
            chunk_size=_SHEETS_CHUNK_SIZE,
        )
        await write_audit(
            db,
            action="ingestion_failure.resolved_manual",
            target_type="ingestion_failure",
            target_id=failure.id,
            actor_id=actor_uuid,
            tenant_id=tenant_id,
            details={"application_id": str(application.id), "job_id": str(job_id)},
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        refreshed_failure = (
            await db.execute(
                select(IngestionFailure).where(
                    IngestionFailure.id == failure_id, IngestionFailure.tenant_id == tenant_id
                )
            )
        ).scalar_one()
        refreshed_app = (
            await db.execute(
                select(Application).where(
                    Application.id == application.id, Application.tenant_id == tenant_id
                )
            )
        ).scalar_one()
        refreshed_cand = (
            await db.execute(
                select(Candidate).where(
                    Candidate.id == candidate.id, Candidate.tenant_id == tenant_id
                )
            )
        ).scalar_one()
        return ManualCandidateEntryResponse(
            failure=_serialize_failure(refreshed_failure),
            application=_serialize_application_intake(refreshed_app, refreshed_cand),
        )

    @staticmethod
    async def discard_ingestion_failure(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        failure_id: UUID,
    ) -> IngestionFailureResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_uuid = UUID(str(current_user.user_id)) if current_user.user_id else None

        failure = (
            await db.execute(
                select(IngestionFailure)
                .where(
                    IngestionFailure.id == failure_id,
                    IngestionFailure.job_id == job_id,
                    IngestionFailure.tenant_id == tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if failure is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ingestion failure record not found.",
            )
        if failure.status != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"FAILURE_ALREADY_RESOLVED: Failure is already '{failure.status}'.",
            )

        now_utc = datetime.now(UTC)
        failure.status = "discarded"
        failure.resolved_by = actor_uuid
        failure.resolved_at = now_utc
        failure.updated_at = now_utc
        await write_audit(
            db,
            action="ingestion_failure.discarded",
            target_type="ingestion_failure",
            target_id=failure.id,
            actor_id=actor_uuid,
            tenant_id=tenant_id,
            details={"job_id": str(job_id), "error_code": failure.error_code},
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        refreshed = (
            await db.execute(
                select(IngestionFailure).where(
                    IngestionFailure.id == failure_id, IngestionFailure.tenant_id == tenant_id
                )
            )
        ).scalar_one()
        return _serialize_failure(refreshed)

    @staticmethod
    async def list_job_merge_suggestions(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        job_id: UUID,
        status_filter: str | None = None,
    ) -> CandidateMergeSuggestionListResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        job_exists = (
            await db.execute(
                select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if job_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Job requisition not found."
            )

        job_candidate_ids = select(Application.candidate_id).where(
            Application.tenant_id == tenant_id,
            Application.job_id == job_id,
        )
        filters = [
            CandidateMergeSuggestion.tenant_id == tenant_id,
            or_(
                CandidateMergeSuggestion.source_candidate_id.in_(job_candidate_ids),
                CandidateMergeSuggestion.target_candidate_id.in_(job_candidate_ids),
            ),
        ]
        if status_filter:
            filters.append(CandidateMergeSuggestion.status == status_filter)

        suggestions = (
            (
                await db.execute(
                    select(CandidateMergeSuggestion)
                    .where(*filters)
                    .order_by(CandidateMergeSuggestion.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        if not suggestions:
            return CandidateMergeSuggestionListResponse(items=[], total=0)

        cand_ids = {s.source_candidate_id for s in suggestions} | {
            s.target_candidate_id for s in suggestions
        }
        cand_rows = (
            (
                await db.execute(
                    select(Candidate).where(
                        Candidate.tenant_id == tenant_id,
                        Candidate.id.in_(cand_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        cand_map = {c.id: c for c in cand_rows}

        items: list[CandidateMergeSuggestionResponse] = []
        for s in suggestions:
            src = cand_map.get(s.source_candidate_id)
            tgt = cand_map.get(s.target_candidate_id)
            if src is None or tgt is None:
                continue
            items.append(
                CandidateMergeSuggestionResponse(
                    id=s.id,
                    source_candidate_id=s.source_candidate_id,
                    target_candidate_id=s.target_candidate_id,
                    source_candidate_name=src.full_name,
                    target_candidate_name=tgt.full_name,
                    source_candidate_email=src.email,
                    target_candidate_email=tgt.email,
                    match_reasons=[str(r) for r in (s.match_reasons or [])],
                    similarity_score=float(s.similarity_score),
                    status=_as_merge_status(s.status),
                    decided_by=s.decided_by,
                    decided_at=s.decided_at,
                    created_at=s.created_at,
                    updated_at=s.updated_at,
                )
            )
        return CandidateMergeSuggestionListResponse(items=items, total=len(items))

    @staticmethod
    async def decide_merge_suggestion(
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        suggestion_id: UUID,
        payload: MergeSuggestionDecisionRequest,
    ) -> CandidateMergeSuggestionResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_uuid = UUID(str(current_user.user_id)) if current_user.user_id else None
        actor_enum = resolve_recruitment_actor(current_user)

        suggestion = (
            await db.execute(
                select(CandidateMergeSuggestion)
                .where(
                    CandidateMergeSuggestion.id == suggestion_id,
                    CandidateMergeSuggestion.tenant_id == tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if suggestion is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Candidate merge suggestion not found.",
            )
        if suggestion.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"MERGE_SUGGESTION_DECIDED: Suggestion is already '{suggestion.status}'.",
            )

        src = (
            await db.execute(
                select(Candidate)
                .where(
                    Candidate.id == suggestion.source_candidate_id,
                    Candidate.tenant_id == tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one()
        tgt = (
            await db.execute(
                select(Candidate)
                .where(
                    Candidate.id == suggestion.target_candidate_id,
                    Candidate.tenant_id == tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one()

        now_utc = datetime.now(UTC)
        if payload.decision == "dismissed":
            suggestion.status = "dismissed"
            suggestion.decided_by = actor_uuid
            suggestion.decided_at = now_utc
            suggestion.updated_at = now_utc
            await write_audit(
                db,
                action="candidate.merge_dismissed",
                target_type="candidate_merge_suggestion",
                target_id=suggestion.id,
                actor_id=actor_uuid,
                tenant_id=tenant_id,
                details={
                    "source_candidate_id": str(src.id),
                    "target_candidate_id": str(tgt.id),
                },
            )
        else:
            # Conservative merge: mark source merged, fill missing target fields, never delete
            src.is_merged = True
            src.merged_into_candidate_id = tgt.id
            src.updated_at = now_utc

            if not tgt.email and src.email:
                tgt.email = src.email
                tgt.email_normalized = src.email_normalized
            if not tgt.phone_e164 and src.phone_e164:
                tgt.phone_e164 = src.phone_e164
            if not tgt.location and src.location:
                tgt.location = src.location
            tgt.skills = list(dict.fromkeys([*(tgt.skills or []), *(src.skills or [])]))[:80]
            tgt.links = list(dict.fromkeys([*(tgt.links or []), *(src.links or [])]))[:40]
            tgt.languages = list(dict.fromkeys([*(tgt.languages or []), *(src.languages or [])]))[
                :20
            ]
            tgt.updated_at = now_utc

            # Transition redundant same-job early-stage applications on source -> DUPLICATE
            tgt_job_ids = set(
                (
                    await db.execute(
                        select(Application.job_id).where(
                            Application.tenant_id == tenant_id,
                            Application.candidate_id == tgt.id,
                            Application.status != "DUPLICATE",
                        )
                    )
                )
                .scalars()
                .all()
            )
            if tgt_job_ids:
                src_apps = (
                    (
                        await db.execute(
                            select(Application).where(
                                Application.tenant_id == tenant_id,
                                Application.candidate_id == src.id,
                                Application.job_id.in_(tgt_job_ids),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for src_app in src_apps:
                    if src_app.status in _EARLY_MERGE_DUPLICATE_STATUSES:
                        await transition_application_status(
                            db,
                            tenant_id=tenant_id,
                            application_id=src_app.id,
                            to_status=ApplicationStatus.DUPLICATE,
                            actor=actor_enum,
                            actor_user_id=actor_uuid,
                            reason="HR merged duplicate candidate profile",
                        )

            suggestion.status = "merged"
            suggestion.decided_by = actor_uuid
            suggestion.decided_at = now_utc
            suggestion.updated_at = now_utc
            await write_audit(
                db,
                action="candidate.merged",
                target_type="candidate_merge_suggestion",
                target_id=suggestion.id,
                actor_id=actor_uuid,
                tenant_id=tenant_id,
                details={
                    "source_candidate_id": str(src.id),
                    "target_candidate_id": str(tgt.id),
                },
            )

        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        refreshed = (
            await db.execute(
                select(CandidateMergeSuggestion).where(
                    CandidateMergeSuggestion.id == suggestion_id,
                    CandidateMergeSuggestion.tenant_id == tenant_id,
                )
            )
        ).scalar_one()
        refreshed_src = (
            await db.execute(
                select(Candidate).where(
                    Candidate.id == refreshed.source_candidate_id,
                    Candidate.tenant_id == tenant_id,
                )
            )
        ).scalar_one()
        refreshed_tgt = (
            await db.execute(
                select(Candidate).where(
                    Candidate.id == refreshed.target_candidate_id,
                    Candidate.tenant_id == tenant_id,
                )
            )
        ).scalar_one()
        return CandidateMergeSuggestionResponse(
            id=refreshed.id,
            source_candidate_id=refreshed.source_candidate_id,
            target_candidate_id=refreshed.target_candidate_id,
            source_candidate_name=refreshed_src.full_name,
            target_candidate_name=refreshed_tgt.full_name,
            source_candidate_email=refreshed_src.email,
            target_candidate_email=refreshed_tgt.email,
            match_reasons=[str(r) for r in (refreshed.match_reasons or [])],
            similarity_score=float(refreshed.similarity_score),
            status=_as_merge_status(refreshed.status),
            decided_by=refreshed.decided_by,
            decided_at=refreshed.decided_at,
            created_at=refreshed.created_at,
            updated_at=refreshed.updated_at,
        )
