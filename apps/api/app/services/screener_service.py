"""
Stage 8 Prompt 8.4 Orchestration Service: HR Screener Agent, Zero-Trust Candidate
Portal Lifecycle, LangGraph Checkpointing & Bias-Mitigated Scorecard Persistence.

Strict Enterprise Invariants:
- ZERO open DB transactions during `ModelGateway` calls (`await db.commit()` before LLM I/O,
  then `await set_tenant_context(...)` before starting the next DB phase).
- ZERO uncommitted domain writes during Gmail sends (`await commit_and_reset_tenant(...)`
  before calling `EmailDeliveryService.send_email`).
- Single-authority status mutations via `transition_application_status`.
- Optimistic concurrency guard (`expected_transcript_len`) on `submit_screening_answer`.
- `SELECT ... FOR UPDATE` token lock & revoke (`consumed_at`/`revoked_at`, zero `DELETE`)
  on `request_human_interview` and `withdraw_from_screening`.
- Zero internal score, recommendation, or rubric leakage on public candidate DTOs.
- Notification category strictly `'system'` per `ck_notifications_category`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.model_gateway import ModelGateway, ModelGatewayError
from app.core.security import AuthenticatedUserContext
from app.models.recruitment import Application, Candidate, Interview, Job, Scorecard
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.models.tenant_entity import Tenant
from app.schemas.recruitment import (
    DEFAULT_RUBRIC_CRITERIA,
    ApplicationScreeningDetailResponse,
    InterviewDetailResponse,
    PublicPortalActionResponse,
    PublicRequestHumanRequest,
    PublicScreeningAnswerRequest,
    PublicScreeningAnswerResponse,
    PublicScreeningLandingResponse,
    PublicScreeningMessageItem,
    PublicScreeningQuestionView,
    PublicScreeningSessionResponse,
    PublicScreeningStartRequest,
    PublicWithdrawRequest,
    ScorecardCriterionResponse,
    ScorecardResponse,
    ScreeningInviteRequest,
    ScreeningInviteResponse,
    ScreeningPlanResponse,
    ScreeningPlanUpdateRequest,
    ScreeningQuestionDTO,
)
from app.services.audit_service import write_audit
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorServiceUnavailableError,
    CredentialNotFoundError,
    ReadOnlyConnectorError,
)
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.services.notification_service import NotificationService
from app.services.portal_token_service import PortalTokenService
from app.services.recruitment_state_machine import (
    ApplicationStatus,
    RecruitmentActor,
    resolve_recruitment_actor,
    transition_application_status,
)
from app.services.screener_graph import (
    load_latest_interview_checkpoint,
    run_screener_turn,
    save_interview_checkpoint,
)
from app.services.screener_question_planner import (
    detect_extra_protected_inquiries,
    generate_question_plan,
    scan_question_plan_for_bias,
)
from app.services.screener_scorer import ADVISORY_DISCLAIMER, score_completed_interview
from app.services.sheets_sync_service import SheetsSyncService

logger = logging.getLogger("agentic_hr.screener")

_TERMINAL_INVITE_INTERVIEW_STATUSES: frozenset[str] = frozenset(
    {"human_requested", "completed", "cancelled", "expired"}
)
_COMPLETION_MESSAGE = (
    "Thank you for completing your initial AI-assisted screening interview. "
    "Our human HR team will review your application and follow up on next steps."
)
_HUMAN_FALLBACK_MESSAGE = (
    "Your request for a human interview has been recorded. "
    "Our HR team has been notified and will reach out to coordinate next steps."
)
_WITHDRAWN_MESSAGE = "Your application has been withdrawn from screening. Thank you for your time."
_CONSENT_TEXT_TEMPLATE = (
    "This initial screening is conducted by an AI interviewer on behalf of {company_name} "
    "for the {role_title} role. Your responses will be evaluated against job-related criteria "
    "and reviewed by human HR staff before any hiring decision is made. Your screening data "
    "will be retained for up to {retention_days} days in accordance with company policy. "
    "You may decline and select Request Human Interview at any time."
)


def _build_portal_url(raw_invite_token: str) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/portal/screening/{raw_invite_token}"


def _build_candidate_summary(candidate: Candidate) -> str:
    skills = ", ".join(str(s) for s in (candidate.skills or [])[:15])
    exp_years = (
        f"{float(candidate.total_experience_years):g}"
        if candidate.total_experience_years is not None
        else "unspecified"
    )
    titles = [
        str(e.get("title") or "").strip()
        for e in (candidate.experience or [])[:5]
        if isinstance(e, dict) and str(e.get("title") or "").strip()
    ]
    lines = [
        f"Skills: {skills or 'General'}",
        f"Total experience years: {exp_years}",
    ]
    if titles:
        lines.append("Recent role titles: " + "; ".join(titles))
    return "\n".join(lines)


def _compute_remaining_seconds(started_at: datetime | None) -> int:
    limit_sec = int(settings.SCREENER_MAX_DURATION_MINUTES * 60)
    if started_at is None:
        return limit_sec
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    elapsed = (datetime.now(UTC) - started_at).total_seconds()
    return max(0, int(limit_sec - elapsed))


def _serialize_question_view(
    plan: list[dict[str, Any]],
    index: int,
    *,
    completed: bool = False,
) -> PublicScreeningQuestionView | None:
    if completed or not plan:
        return None
    safe_idx = max(0, min(index, len(plan) - 1))
    item = plan[safe_idx]
    return PublicScreeningQuestionView(
        question_id=str(item.get("question_id") or f"q{safe_idx + 1}"),
        index=safe_idx + 1,
        total=len(plan),
        question_text=str(item.get("question_text") or ""),
    )


def _serialize_public_messages(
    transcript: list[dict[str, Any]],
) -> list[PublicScreeningMessageItem]:
    items: list[PublicScreeningMessageItem] = []
    for msg in transcript or []:
        if not isinstance(msg, dict):
            continue
        raw_role = str(msg.get("role") or "")
        if raw_role not in ("assistant", "candidate"):
            continue
        items.append(
            PublicScreeningMessageItem(
                role="assistant" if raw_role == "assistant" else "candidate",
                content=str(msg.get("content") or ""),
                message_type=(
                    str(msg.get("message_type")) if msg.get("message_type") is not None else None
                ),
                timestamp=str(msg.get("timestamp")) if msg.get("timestamp") is not None else None,
            )
        )
    return items


def _serialize_interview_detail(interview: Interview) -> InterviewDetailResponse:
    return InterviewDetailResponse(
        id=interview.id,
        application_id=interview.application_id,
        interview_type="ai_screener"
        if interview.interview_type == "ai_screener"
        else "human_panel",
        status=interview.status,
        question_plan=list(interview.question_plan or []),
        question_plan_approved_by=interview.question_plan_approved_by,
        transcript=list(interview.transcript or []),
        current_question_index=int(interview.current_question_index or 0),
        followups_used_current=int(interview.followups_used_current or 0),
        started_at=interview.started_at,
        completed_at=interview.completed_at,
        expires_at=interview.expires_at,
        human_fallback_requested=bool(interview.human_fallback_requested),
        guardrail_events=list(interview.guardrail_events or []),
        created_at=interview.created_at,
        updated_at=interview.updated_at,
    )


def _serialize_scorecard(card: Scorecard) -> ScorecardResponse:
    criteria_items: list[ScorecardCriterionResponse] = []
    for raw in card.criteria_scores or []:
        if not isinstance(raw, dict):
            continue
        criteria_items.append(
            ScorecardCriterionResponse(
                criterion_key=str(raw.get("criterion_key") or ""),
                label=str(raw.get("label") or raw.get("criterion_key") or ""),
                weight=int(raw.get("weight") or 0),
                score=float(raw.get("score") or 0.0),
                weighted_points=float(raw.get("weighted_points") or 0.0),
                reason=str(raw.get("reason") or ""),
                evidence_quotes=[str(q) for q in (raw.get("evidence_quotes") or [])],
            )
        )
    return ScorecardResponse(
        id=card.id,
        application_id=card.application_id,
        interview_id=card.interview_id,
        evaluator_type="ai_screener" if card.evaluator_type == "ai_screener" else "human",
        evaluator_user_id=card.evaluator_user_id,
        criteria_scores=criteria_items,
        overall_score=float(card.overall_score),
        advisory_recommendation=card.advisory_recommendation,
        advisory_banner=ADVISORY_DISCLAIMER,
        evidence_verified=bool(card.evidence_verified),
        verification_attempts=int(card.verification_attempts or 0),
        needs_human_review=bool(card.needs_human_review),
        guardrail_flags=[str(f) for f in (card.guardrail_flags or [])],
        redacted_profile_hash=card.redacted_profile_hash,
        created_at=card.created_at,
        updated_at=card.updated_at,
    )


async def _load_app_bundle_or_404(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    application_id: UUID,
) -> tuple[Application, Job, Candidate]:
    row = (
        await db.execute(
            select(Application, Job, Candidate)
            .join(Job, Job.id == Application.job_id)
            .join(Candidate, Candidate.id == Application.candidate_id)
            .where(
                Application.tenant_id == tenant_id,
                Application.id == application_id,
                Job.tenant_id == tenant_id,
                Candidate.tenant_id == tenant_id,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found.",
        )
    return row[0], row[1], row[2]


async def _load_latest_ai_interview(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    application_id: UUID,
    for_update: bool = False,
) -> Interview | None:
    stmt = (
        select(Interview)
        .where(
            Interview.tenant_id == tenant_id,
            Interview.application_id == application_id,
            Interview.interview_type == "ai_screener",
        )
        .order_by(desc(Interview.created_at), desc(Interview.id))
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _enqueue_app_sheets_update(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    application: Application,
    job: Job,
    candidate: Candidate,
) -> None:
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
                "quick_match_score": (
                    float(application.quick_match_score)
                    if application.quick_match_score is not None
                    else None
                ),
            }
        ],
    )


class ScreenerService:
    """Orchestrates HR screening management and zero-trust candidate portal workflows."""

    # ------------------------------------------------------------------
    # HR-Authenticated Endpoints
    # ------------------------------------------------------------------
    @classmethod
    async def generate_or_get_question_plan(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
        regenerate: bool = False,
        gateway: ModelGateway | None = None,
    ) -> ScreeningPlanResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        existing = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id
        )
        if existing is not None and existing.question_plan and not regenerate:
            return ScreeningPlanResponse(
                interview_id=existing.id,
                application_id=application.id,
                status=existing.status,
                question_plan=[
                    ScreeningQuestionDTO.model_validate(q) for q in existing.question_plan
                ],
                question_plan_approved_by=existing.question_plan_approved_by,
                updated_at=existing.updated_at,
            )

        # Snapshot inputs and release DB transaction before ModelGateway call (Refinement #5)
        job_title = job.title
        job_description = job.description
        required_skills = [str(s) for s in (job.required_skills or [])]
        rubric_criteria = list(job.rubric_criteria or [])
        candidate_summary = _build_candidate_summary(candidate)
        await db.commit()
        db.expire_all()

        plan_items = await generate_question_plan(
            job_title=job_title,
            job_description=job_description,
            required_skills=required_skills,
            rubric_criteria=rubric_criteria,
            candidate_summary=candidate_summary,
            gateway=gateway,
        )

        # Re-establish RLS context only after LLM completes
        await set_tenant_context(db, str(tenant_id), current_user.clerk_user_id)
        now_utc = datetime.now(UTC)
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application_id, for_update=True
        )
        if interview is None:
            interview = Interview(
                tenant_id=tenant_id,
                application_id=application_id,
                interview_type="ai_screener",
                status="planned",
                question_plan=plan_items,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(interview)
            await db.flush()
        else:
            if interview.status not in ("planned", "invited"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot regenerate question plan after screening has moved to "
                        f"'{interview.status}'."
                    ),
                )
            interview.question_plan = plan_items
            interview.question_plan_approved_by = None
            interview.updated_at = now_utc

        await write_audit(
            db,
            action="screening.plan_generated",
            target_type="interview",
            target_id=interview.id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            details={
                "application_id": str(application_id),
                "question_count": len(plan_items),
                "regenerated": bool(regenerate),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(interview)

        return ScreeningPlanResponse(
            interview_id=interview.id,
            application_id=interview.application_id,
            status=interview.status,
            question_plan=[ScreeningQuestionDTO.model_validate(q) for q in interview.question_plan],
            question_plan_approved_by=interview.question_plan_approved_by,
            updated_at=interview.updated_at,
        )

    @classmethod
    async def approve_or_update_question_plan(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
        payload: ScreeningPlanUpdateRequest,
    ) -> ScreeningPlanResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        _, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )

        valid_criterion_keys = {
            str(c.get("key") or "").strip().lower()
            for c in (job.rubric_criteria or DEFAULT_RUBRIC_CRITERIA)
            if isinstance(c, dict) and str(c.get("key") or "").strip()
        }
        raw_questions = [q.model_dump() for q in payload.questions]
        seen_ids: set[str] = set()
        for q in raw_questions:
            qid = str(q["question_id"])
            if qid in seen_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Duplicate question_id '{qid}' in screening plan.",
                )
            seen_ids.add(qid)
            crit_key = str(q.get("criterion_key") or "").strip().lower()
            if crit_key not in valid_criterion_keys:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"INVALID_CRITERION_KEY: Unknown rubric criterion key "
                        f"'{q.get('criterion_key')}'."
                    ),
                )
            q["criterion_key"] = crit_key

        # Strict bias + protected-attribute rejection on HR-edited questions
        bias_warnings = scan_question_plan_for_bias(raw_questions)
        extra_hits = detect_extra_protected_inquiries(raw_questions)
        if bias_warnings or extra_hits:
            details_msg = ", ".join([f"{w.field}:{w.category}" for w in bias_warnings] + extra_hits)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"BIASED_QUESTION_REJECTED: Screening questions cannot inquire about "
                    f"protected attributes ({details_msg})."
                ),
            )

        now_utc = datetime.now(UTC)
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application_id, for_update=True
        )
        if interview is None:
            interview = Interview(
                tenant_id=tenant_id,
                application_id=application_id,
                interview_type="ai_screener",
                status="planned",
                question_plan=raw_questions,
                question_plan_approved_by=actor_id if payload.approve else None,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(interview)
            await db.flush()
        else:
            if interview.status not in ("planned", "invited"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot modify question plan while interview is '{interview.status}'."
                    ),
                )
            interview.question_plan = raw_questions
            if payload.approve:
                interview.question_plan_approved_by = actor_id
            interview.updated_at = now_utc

        await write_audit(
            db,
            action="screening.plan_updated",
            target_type="interview",
            target_id=interview.id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            details={
                "application_id": str(application_id),
                "question_count": len(raw_questions),
                "approved": bool(payload.approve),
            },
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(interview)

        return ScreeningPlanResponse(
            interview_id=interview.id,
            application_id=interview.application_id,
            status=interview.status,
            question_plan=[ScreeningQuestionDTO.model_validate(q) for q in interview.question_plan],
            question_plan_approved_by=interview.question_plan_approved_by,
            updated_at=interview.updated_at,
        )

    @classmethod
    async def invite_candidate_to_screening(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
        payload: ScreeningInviteRequest,
        gateway: ModelGateway | None = None,
    ) -> ScreeningInviteResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        actor_enum = resolve_recruitment_actor(current_user)

        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        if application.status == ApplicationStatus.PARSED.value:
            is_resend = False
        elif application.status == ApplicationStatus.SCREENING_INVITED.value and payload.resend:
            is_resend = True
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot invite application in status '{application.status}' "
                    "(requires 'PARSED', or 'SCREENING_INVITED' with resend=true)."
                ),
            )

        existing = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id
        )
        generated_plan: list[dict[str, Any]] | None = None
        if existing is None or not existing.question_plan:
            job_title = job.title
            job_description = job.description
            required_skills = [str(s) for s in (job.required_skills or [])]
            rubric_criteria = list(job.rubric_criteria or [])
            candidate_summary = _build_candidate_summary(candidate)
            await db.commit()
            db.expire_all()

            generated_plan = await generate_question_plan(
                job_title=job_title,
                job_description=job_description,
                required_skills=required_skills,
                rubric_criteria=rubric_criteria,
                candidate_summary=candidate_summary,
                gateway=gateway,
            )
            await set_tenant_context(db, str(tenant_id), current_user.clerk_user_id)
            application, job, candidate = await _load_app_bundle_or_404(
                db, tenant_id=tenant_id, application_id=application_id
            )
            if is_resend and application.status != ApplicationStatus.SCREENING_INVITED.value:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot resend screening invite; application status changed to "
                        f"'{application.status}'."
                    ),
                )

        now_utc = datetime.now(UTC)
        ttl_hours = (
            int(payload.ttl_hours)
            if payload.ttl_hours is not None
            else int(settings.SCREENER_INVITE_TTL_HOURS)
        )
        expires_at = now_utc + timedelta(hours=ttl_hours)

        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application_id, for_update=True
        )
        if interview is None:
            interview = Interview(
                tenant_id=tenant_id,
                application_id=application_id,
                interview_type="ai_screener",
                status="invited",
                question_plan=generated_plan or [],
                expires_at=expires_at,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(interview)
            await db.flush()
        else:
            if interview.status not in ("planned", "invited"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot send invite while interview is '{interview.status}'.",
                )
            if generated_plan is not None and not interview.question_plan:
                interview.question_plan = generated_plan
            interview.status = "invited"
            interview.expires_at = expires_at
            interview.updated_at = now_utc

        token_row, raw_invite_token = await PortalTokenService.mint_invite_token(
            db,
            tenant_id=tenant_id,
            application_id=application_id,
            scope="screening",
            ttl_hours=ttl_hours,
        )

        if not is_resend:
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application_id,
                to_status=ApplicationStatus.SCREENING_INVITED,
                actor=actor_enum,
                actor_user_id=actor_id,
                reason="Invited candidate to AI-assisted initial screening",
            )

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Our Company"

        await _enqueue_app_sheets_update(
            db,
            tenant_id=tenant_id,
            application=application,
            job=job,
            candidate=candidate,
        )
        await write_audit(
            db,
            action="screening.invited",
            target_type="interview",
            target_id=interview.id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            details={
                "application_id": str(application_id),
                "portal_token_id": str(token_row.id),
                "ttl_hours": ttl_hours,
                "resend": is_resend,
            },
        )

        portal_url = _build_portal_url(raw_invite_token)
        candidate_email = (candidate.email or "").strip()
        candidate_name = candidate.full_name or "Candidate"
        role_title = job.title
        app_status = application.status
        interview_id = interview.id
        interview_status = interview.status
        question_count = len(interview.question_plan or [])
        token_id_str = str(token_row.id)

        # Commit all domain writes and reset tenant context BEFORE external Gmail send
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)

        email_dispatched = False
        email_skip_reason: str | None = None
        if not payload.send_email:
            email_skip_reason = "EMAIL_DISABLED_BY_CALLER"
        elif not candidate_email:
            email_skip_reason = "MISSING_CANDIDATE_EMAIL"
        else:
            try:
                await EmailDeliveryService.send_email(
                    db,
                    tenant_id=tenant_id,
                    to_email=candidate_email,
                    template_name="candidate_screening_invite",
                    template_variables={
                        "candidate_name": candidate_name,
                        "role_title": role_title,
                        "company_name": str(company_name),
                        "portal_url": portal_url,
                        "expires_hours": ttl_hours,
                        "estimated_minutes": int(settings.SCREENER_MAX_DURATION_MINUTES),
                    },
                    idempotency_key=f"screening-invite:{interview_id}:{token_id_str}",
                    actor_id=actor_id,
                )
                email_dispatched = True
            except (CredentialNotFoundError, ConnectorAuthExpiredError, ReadOnlyConnectorError):
                email_skip_reason = "NO_GOOGLE_CONNECTOR"
            except (RecipientBlockedError, ConnectorServiceUnavailableError):
                email_skip_reason = "EMAIL_DELIVERY_SKIPPED"
                logger.warning(
                    "Screening invite email skipped for tenant=%s interview=%s",
                    tenant_id,
                    interview_id,
                )

        return ScreeningInviteResponse(
            interview_id=interview_id,
            application_id=application_id,
            application_status=app_status,
            interview_status=interview_status,
            portal_url=portal_url,
            expires_at=expires_at,
            expires_hours=ttl_hours,
            email_dispatched=email_dispatched,
            email_skip_reason=email_skip_reason,
            question_count=question_count,
        )

    @classmethod
    async def get_application_screening_detail(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
    ) -> ApplicationScreeningDetailResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        application, _, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id
        )
        scorecards = (
            (
                await db.execute(
                    select(Scorecard)
                    .where(
                        Scorecard.tenant_id == tenant_id,
                        Scorecard.application_id == application.id,
                    )
                    .order_by(desc(Scorecard.created_at), desc(Scorecard.id))
                )
            )
            .scalars()
            .all()
        )
        return ApplicationScreeningDetailResponse(
            application_id=application.id,
            application_status=application.status,
            screener_score=(
                float(application.screener_score)
                if application.screener_score is not None
                else None
            ),
            interview=_serialize_interview_detail(interview) if interview is not None else None,
            scorecards=[_serialize_scorecard(card) for card in scorecards],
        )

    # ------------------------------------------------------------------
    # Public Zero-Trust Candidate Portal Endpoints (Zero Clerk Auth)
    # ------------------------------------------------------------------
    @classmethod
    async def get_public_invite_landing(
        cls,
        db: AsyncSession,
        *,
        invite_token: str,
    ) -> PublicScreeningLandingResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=invite_token,
            expected_scope="screening",
            expected_kind="invite",
        )
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=resolved.tenant_id, application_id=resolved.application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=resolved.tenant_id, application_id=application.id
        )
        # Refinement #4: terminal interview guard returns 410 Gone
        if interview is None or interview.status in _TERMINAL_INVITE_INTERVIEW_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="INVITE_NO_LONGER_ACTIVE: This screening invitation is no longer active.",
            )

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == resolved.tenant_id))
        ).scalar_one_or_none() or "Our Company"
        retention_days = int(settings.CANDIDATE_DATA_RETENTION_DAYS)

        return PublicScreeningLandingResponse(
            company_name=str(company_name),
            role_title=job.title,
            ai_disclosure=(
                "This initial screening interview is conducted by an AI interviewer. "
                "Human HR reviewers evaluate all final hiring decisions."
            ),
            consent_version=settings.SCREENER_CONSENT_VERSION,
            consent_text=_CONSENT_TEXT_TEMPLATE.format(
                company_name=str(company_name),
                role_title=job.title,
                retention_days=retention_days,
            ),
            retention_days=retention_days,
            estimated_minutes=int(settings.SCREENER_MAX_DURATION_MINUTES),
            question_count=len(interview.question_plan or []),
            expires_at=resolved.expires_at,
            human_interview_option_available=True,
        )

    @classmethod
    async def start_screening_session(
        cls,
        db: AsyncSession,
        *,
        invite_token: str,
        payload: PublicScreeningStartRequest,
    ) -> tuple[PublicScreeningSessionResponse, str]:
        if not payload.consent_accepted:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CONSENT_REQUIRED: You must accept the AI screening consent notice to begin.",
            )
        if payload.consent_version.strip() != settings.SCREENER_CONSENT_VERSION:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "CONSENT_VERSION_MISMATCH: Please refresh the page and accept the "
                    "current screening consent notice."
                ),
            )

        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=invite_token,
            expected_scope="screening",
            expected_kind="invite",
        )
        tenant_id = resolved.tenant_id
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id, for_update=True
        )
        if interview is None or interview.status in _TERMINAL_INVITE_INTERVIEW_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="INVITE_NO_LONGER_ACTIVE: This screening invitation is no longer active.",
            )
        if not interview.question_plan:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Screening question plan is not ready yet.",
            )

        # Atomic FOR UPDATE redemption & scoped session mint
        _, raw_session_token = await PortalTokenService.redeem_invite_and_mint_session(
            db,
            token_id=resolved.token_id,
            tenant_id=tenant_id,
            max_session_expiry=interview.expires_at,
        )

        now_utc = datetime.now(UTC)
        retention_days = int(settings.CANDIDATE_DATA_RETENTION_DAYS)
        candidate.consent_recorded_at = now_utc
        candidate.consent_version = settings.SCREENER_CONSENT_VERSION
        candidate.retention_expires_at = now_utc + timedelta(days=retention_days)
        candidate.updated_at = now_utc

        first_q = interview.question_plan[0]
        initial_transcript = [
            {
                "role": "assistant",
                "content": (
                    f"Welcome to the AI-assisted initial screening for {job.title}. "
                    f"Let's begin with question 1: {first_q.get('question_text', '')}"
                ),
                "message_type": "question",
                "question_id": first_q.get("question_id", "q1"),
                "criterion_key": first_q.get("criterion_key"),
                "timestamp": now_utc.isoformat(),
            }
        ]
        interview.status = "in_progress"
        interview.started_at = now_utc
        interview.current_question_index = 0
        interview.followups_used_current = 0
        interview.transcript = initial_transcript
        interview.updated_at = now_utc

        checkpoint = await save_interview_checkpoint(
            db,
            tenant_id=tenant_id,
            interview_id=interview.id,
            turn_number=0,
            state_payload={
                "status": "in_progress",
                "current_question_index": 0,
                "followups_used_current": 0,
                "transcript": initial_transcript,
                "guardrail_events": list(interview.guardrail_events or []),
            },
            metadata_payload={
                "event": "started",
                "consent_version": settings.SCREENER_CONSENT_VERSION,
            },
            parent_checkpoint_id=None,
        )

        await write_audit(
            db,
            action="screening.consent_recorded",
            target_type="candidate",
            target_id=candidate.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "consent_version": settings.SCREENER_CONSENT_VERSION,
                "retention_days": retention_days,
            },
        )
        await write_audit(
            db,
            action="screening.started",
            target_type="interview",
            target_id=interview.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "checkpoint_id": checkpoint.checkpoint_id,
            },
        )

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Our Company"
        await commit_and_reset_tenant(db, tenant_id)

        response_dto = PublicScreeningSessionResponse(
            session_token=raw_session_token,
            status="in_progress",
            role_title=job.title,
            company_name=str(company_name),
            current_question=_serialize_question_view(interview.question_plan, 0),
            current_question_index=0,
            total_questions=len(interview.question_plan),
            followups_used_current=0,
            max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
            remaining_seconds=_compute_remaining_seconds(now_utc),
            messages=_serialize_public_messages(initial_transcript),
            checkpoint_id=checkpoint.checkpoint_id,
            completed=False,
        )
        return response_dto, raw_session_token

    @classmethod
    async def request_human_interview(
        cls,
        db: AsyncSession,
        *,
        raw_token: str,
        is_session: bool,
        payload: PublicRequestHumanRequest,
    ) -> PublicPortalActionResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=raw_token,
            expected_scope="screening",
            expected_kind="session" if is_session else "invite",
        )
        tenant_id = resolved.tenant_id
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id, for_update=True
        )
        if interview is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Screening session not found.",
            )
        if interview.status in _TERMINAL_INVITE_INTERVIEW_STATUSES:
            if not is_session:
                raise HTTPException(
                    status_code=status.HTTP_410_GONE,
                    detail=(
                        "INVITE_NO_LONGER_ACTIVE: This screening invitation is no longer active."
                    ),
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "INTERVIEW_ALREADY_FINALIZED: This screening interview has already "
                    "been finalized."
                ),
            )

        now_utc = datetime.now(UTC)
        # Refinement #4: Lock & revoke token (consumed_at + revoked_at, never DELETE)
        await PortalTokenService.revoke_token_locked(
            db,
            token_id=resolved.token_id,
            tenant_id=tenant_id,
            mark_consumed=True,
        )

        interview.human_fallback_requested = True
        interview.status = "human_requested"
        interview.completed_at = now_utc
        interview.updated_at = now_utc

        if application.status == ApplicationStatus.SCREENING_INVITED.value:
            await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application.id,
                to_status=ApplicationStatus.NEEDS_REVIEW,
                actor=RecruitmentActor.SYSTEM,
                reason="Candidate requested human interview",
            )

        # Refinement #2: category strictly 'system' per ck_notifications_category
        await NotificationService.create_deduped(
            db,
            tenant_id=tenant_id,
            recipient_user_id=None,
            recipient_email=None,
            category="system",
            severity="warning",
            title="Human Interview Requested",
            message=(
                f"A candidate for {job.title} opted out of AI screening and requested "
                "a human interview."
            ),
            entity_type="application",
            entity_id=application.id,
            dedupe_key=f"screening_human_fallback:{interview.id}",
        )
        await write_audit(
            db,
            action="screening.human_fallback_requested",
            target_type="interview",
            target_id=interview.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "source": "session" if is_session else "invite",
                "has_note": bool(payload.note and payload.note.strip()),
            },
        )
        await commit_and_reset_tenant(db, tenant_id)
        return PublicPortalActionResponse(
            status="human_requested",
            message=_HUMAN_FALLBACK_MESSAGE,
        )

    @classmethod
    async def get_active_screening_session(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
    ) -> PublicScreeningSessionResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="screening",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id
        )
        if interview is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Screening session not found.",
            )

        checkpoint = await load_latest_interview_checkpoint(
            db, tenant_id=tenant_id, interview_id=interview.id
        )
        if checkpoint is not None and isinstance(checkpoint.state_payload, dict):
            cp_state = checkpoint.state_payload
            cur_idx = int(cp_state.get("current_question_index", interview.current_question_index))
            cur_followups = int(
                cp_state.get("followups_used_current", interview.followups_used_current)
            )
            transcript = list(cp_state.get("transcript", interview.transcript or []))
            effective_status = str(cp_state.get("status", interview.status))
            cp_id = checkpoint.checkpoint_id
        else:
            cur_idx = int(interview.current_question_index or 0)
            cur_followups = int(interview.followups_used_current or 0)
            transcript = list(interview.transcript or [])
            effective_status = interview.status
            cp_id = None

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Our Company"
        is_completed = effective_status in ("completed", "human_requested", "cancelled", "expired")

        return PublicScreeningSessionResponse(
            session_token=None,
            status=effective_status,
            role_title=job.title,
            company_name=str(company_name),
            current_question=_serialize_question_view(
                list(interview.question_plan or []), cur_idx, completed=is_completed
            ),
            current_question_index=cur_idx,
            total_questions=len(interview.question_plan or []),
            followups_used_current=cur_followups,
            max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
            remaining_seconds=0
            if is_completed
            else _compute_remaining_seconds(interview.started_at),
            messages=_serialize_public_messages(transcript),
            checkpoint_id=cp_id,
            completed=is_completed,
            completion_message=_COMPLETION_MESSAGE if is_completed else None,
        )

    @classmethod
    async def submit_screening_answer(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicScreeningAnswerRequest,
        gateway: ModelGateway | None = None,
    ) -> PublicScreeningAnswerResponse:
        # Phase 1: Verify session & snapshot state with optimistic turn cursor
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="screening",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        application_id = resolved.application_id
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id
        )
        if interview is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Screening session not found.",
            )
        if interview.status != "in_progress":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Screening session is not active (status: '{interview.status}').",
            )

        prev_checkpoint = await load_latest_interview_checkpoint(
            db, tenant_id=tenant_id, interview_id=interview.id
        )
        parent_cp_id = prev_checkpoint.checkpoint_id if prev_checkpoint is not None else None

        interview_id = interview.id
        job_title = job.title
        question_plan = list(interview.question_plan or [])
        transcript_snapshot = list(interview.transcript or [])
        expected_transcript_len = len(transcript_snapshot)
        guardrail_events_snapshot = list(interview.guardrail_events or [])
        cur_idx_snapshot = int(interview.current_question_index or 0)
        cur_followups_snapshot = int(interview.followups_used_current or 0)
        started_at = interview.started_at
        if started_at is not None and started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        elapsed_seconds = (
            (datetime.now(UTC) - started_at).total_seconds() if started_at is not None else 0.0
        )

        # Refinement #3 & #5: release DB transaction completely before LLM call
        await db.commit()
        db.expire_all()

        # Phase 2: Execute LangGraph turn (ZERO open DB transaction)
        turn_state = await run_screener_turn(
            interview_id=interview_id,
            job_title=job_title,
            question_plan=question_plan,
            transcript=transcript_snapshot,
            guardrail_events=guardrail_events_snapshot,
            current_question_index=cur_idx_snapshot,
            followups_used_current=cur_followups_snapshot,
            candidate_answer=payload.answer_text,
            elapsed_seconds=elapsed_seconds,
            max_duration_minutes=int(settings.SCREENER_MAX_DURATION_MINUTES),
            max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
            gateway=gateway,
        )

        # Phase 3: Re-establish RLS, lock Interview, enforce optimistic concurrency
        await set_tenant_context(db, str(tenant_id))
        locked_interview = (
            await db.execute(
                select(Interview)
                .where(
                    Interview.tenant_id == tenant_id,
                    Interview.id == interview_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked_interview is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Screening session not found.",
            )
        if (
            locked_interview.status != "in_progress"
            or len(locked_interview.transcript or []) != expected_transcript_len
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "CONCURRENT_TURN_CONFLICT: Another submission already advanced "
                    "this screening session. Please refresh and try again."
                ),
            )

        now_utc = datetime.now(UTC)
        new_status = turn_state["interview_status"]
        new_idx = int(turn_state["current_question_index"])
        new_followups = int(turn_state["followups_used_current"])
        new_transcript = list(turn_state["transcript"])
        new_guardrail_events = list(turn_state["guardrail_events"])
        abuse_terminated = bool(turn_state["abuse_terminated"])
        is_completed = new_status == "completed"

        locked_interview.current_question_index = new_idx
        locked_interview.followups_used_current = new_followups
        locked_interview.transcript = new_transcript
        locked_interview.guardrail_events = new_guardrail_events
        locked_interview.status = new_status
        if is_completed:
            locked_interview.completed_at = now_utc
        locked_interview.updated_at = now_utc

        turn_number = sum(1 for m in new_transcript if m.get("role") == "candidate")
        checkpoint = await save_interview_checkpoint(
            db,
            tenant_id=tenant_id,
            interview_id=locked_interview.id,
            turn_number=turn_number,
            state_payload={
                "status": new_status,
                "current_question_index": new_idx,
                "followups_used_current": new_followups,
                "transcript": new_transcript,
                "guardrail_events": new_guardrail_events,
            },
            metadata_payload={
                "next_action": turn_state["next_action"],
                "abuse_terminated": abuse_terminated,
                "time_limit_reached": bool(turn_state["time_limit_reached"]),
            },
            parent_checkpoint_id=parent_cp_id,
        )

        remaining_sec = (
            0 if is_completed else _compute_remaining_seconds(locked_interview.started_at)
        )
        assistant_reply = str(turn_state["assistant_reply"])
        checkpoint_id = checkpoint.checkpoint_id

        if not is_completed:
            await commit_and_reset_tenant(db, tenant_id)
            return PublicScreeningAnswerResponse(
                status=new_status,
                assistant_reply=assistant_reply,
                current_question=_serialize_question_view(question_plan, new_idx),
                current_question_index=new_idx,
                total_questions=len(question_plan),
                followups_used_current=new_followups,
                max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
                remaining_seconds=remaining_sec,
                checkpoint_id=checkpoint_id,
                completed=False,
            )

        # Phase 4: Terminal completion -> commit turn & release DB tx BEFORE ModelRoute.STRONG scorer
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        # Detach plain copies needed by scorer before committing
        job_copy = Job(
            id=job.id,
            tenant_id=job.tenant_id,
            title=job.title,
            description=job.description,
            rubric_criteria=list(job.rubric_criteria or []),
        )
        candidate_copy = Candidate(
            id=candidate.id,
            tenant_id=candidate.tenant_id,
            full_name=candidate.full_name,
            email=candidate.email,
            email_normalized=candidate.email_normalized,
            phone_e164=candidate.phone_e164,
            location=candidate.location,
            links=list(candidate.links or []),
            skills=list(candidate.skills or []),
            education=list(candidate.education or []),
            experience=list(candidate.experience or []),
            languages=list(candidate.languages or []),
            total_experience_years=candidate.total_experience_years,
        )
        interview_copy = Interview(
            id=locked_interview.id,
            tenant_id=locked_interview.tenant_id,
            application_id=locked_interview.application_id,
            interview_type=locked_interview.interview_type,
            status=new_status,
            transcript=list(new_transcript),
            guardrail_events=list(new_guardrail_events),
            human_fallback_requested=bool(locked_interview.human_fallback_requested),
        )
        await db.commit()
        db.expire_all()

        # Run bias-mitigated scoring outside any DB transaction
        try:
            score_result = await score_completed_interview(
                job=job_copy,
                candidate=candidate_copy,
                interview=interview_copy,
                gateway=gateway,
            )
        except ModelGatewayError as exc:
            error_class = type(exc).__name__
            logger.error(
                "Screening scoring unavailable for tenant=%s interview=%s error_class=%s",
                tenant_id,
                interview_id,
                error_class,
            )
            await set_tenant_context(db, str(tenant_id))
            application, job, candidate = await _load_app_bundle_or_404(
                db, tenant_id=tenant_id, application_id=application_id
            )
            if application.status == ApplicationStatus.SCREENING_INVITED.value:
                application = await transition_application_status(
                    db,
                    tenant_id=tenant_id,
                    application_id=application.id,
                    to_status=ApplicationStatus.NEEDS_REVIEW,
                    actor=RecruitmentActor.SYSTEM,
                    reason="Automated screening scoring unavailable; manual HR review required",
                )
            await NotificationService.create_deduped(
                db,
                tenant_id=tenant_id,
                recipient_user_id=None,
                recipient_email=None,
                category="system",
                severity="warning",
                title="Screening Scoring Unavailable",
                message=(
                    f"AI screening for {job.title} completed, but automated scoring was "
                    "unavailable. Manual HR review is required."
                ),
                entity_type="application",
                entity_id=application.id,
                dedupe_key=f"screening_scoring_failed:{interview_id}",
            )
            await _enqueue_app_sheets_update(
                db,
                tenant_id=tenant_id,
                application=application,
                job=job,
                candidate=candidate,
            )
            await write_audit(
                db,
                action="screening.scoring_failed",
                target_type="interview",
                target_id=interview_id,
                actor_id=None,
                tenant_id=tenant_id,
                details={
                    "application_id": str(application_id),
                    "error_class": error_class,
                },
            )
            await commit_and_reset_tenant(db, tenant_id)
            return PublicScreeningAnswerResponse(
                status="completed",
                assistant_reply=assistant_reply,
                current_question=None,
                current_question_index=new_idx,
                total_questions=len(question_plan),
                followups_used_current=new_followups,
                max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
                remaining_seconds=0,
                checkpoint_id=checkpoint_id,
                completed=True,
                completion_message=_COMPLETION_MESSAGE,
            )

        # Persist Scorecard & transition application status under RLS
        await set_tenant_context(db, str(tenant_id))
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        scorecard = Scorecard(
            tenant_id=tenant_id,
            application_id=application.id,
            interview_id=interview_id,
            evaluator_type="ai_screener",
            evaluator_user_id=None,
            criteria_scores=score_result.criteria_scores,
            overall_score=score_result.overall_score,
            advisory_recommendation=score_result.advisory_recommendation,
            evidence_verified=score_result.evidence_verified,
            verification_attempts=score_result.verification_attempts,
            needs_human_review=score_result.needs_human_review,
            guardrail_flags=score_result.guardrail_flags,
            redacted_profile_hash=score_result.redacted_profile_hash,
        )
        db.add(scorecard)
        await db.flush()

        application.screener_score = score_result.overall_score
        application.updated_at = datetime.now(UTC)

        route_to_review = abuse_terminated or (not score_result.evidence_verified)
        target_status = (
            ApplicationStatus.NEEDS_REVIEW if route_to_review else ApplicationStatus.SCREENED
        )
        transition_reason = (
            "Screening terminated due to abusive content"
            if abuse_terminated
            else (
                "Screening scorecard quotes failed verbatim verification"
                if not score_result.evidence_verified
                else "AI screening completed and evidence quotes verified"
            )
        )
        if application.status == ApplicationStatus.SCREENING_INVITED.value:
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application.id,
                to_status=target_status,
                actor=RecruitmentActor.SYSTEM,
                reason=transition_reason,
            )

        if score_result.needs_human_review:
            await NotificationService.create_deduped(
                db,
                tenant_id=tenant_id,
                recipient_user_id=None,
                recipient_email=None,
                category="system",
                severity="warning",
                title="Screening Needs Human Review",
                message=(
                    f"AI screening for {job.title} completed and was flagged for human HR review."
                ),
                entity_type="application",
                entity_id=application.id,
                dedupe_key=f"screening_needs_review:{interview_id}",
            )

        await _enqueue_app_sheets_update(
            db,
            tenant_id=tenant_id,
            application=application,
            job=job,
            candidate=candidate,
        )
        await write_audit(
            db,
            action="screening.completed",
            target_type="interview",
            target_id=interview_id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "scorecard_id": str(scorecard.id),
                "evidence_verified": score_result.evidence_verified,
                "verification_attempts": score_result.verification_attempts,
                "needs_human_review": score_result.needs_human_review,
                "abuse_terminated": abuse_terminated,
                "target_status": target_status.value,
            },
        )
        await commit_and_reset_tenant(db, tenant_id)

        # NEVER leak internal scores, recommendations, or scorecard metadata to candidate
        return PublicScreeningAnswerResponse(
            status="completed",
            assistant_reply=assistant_reply,
            current_question=None,
            current_question_index=new_idx,
            total_questions=len(question_plan),
            followups_used_current=new_followups,
            max_followups_per_question=int(settings.SCREENER_MAX_FOLLOWUPS_PER_QUESTION),
            remaining_seconds=0,
            checkpoint_id=checkpoint_id,
            completed=True,
            completion_message=_COMPLETION_MESSAGE,
        )

    @classmethod
    async def withdraw_from_screening(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicWithdrawRequest,
    ) -> PublicPortalActionResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="screening",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        interview = await _load_latest_ai_interview(
            db, tenant_id=tenant_id, application_id=application.id, for_update=True
        )
        await PortalTokenService.revoke_token_locked(
            db,
            token_id=resolved.token_id,
            tenant_id=tenant_id,
            mark_consumed=True,
        )
        now_utc = datetime.now(UTC)
        if interview is not None and interview.status not in _TERMINAL_INVITE_INTERVIEW_STATUSES:
            interview.status = "cancelled"
            interview.completed_at = now_utc
            interview.updated_at = now_utc

        if application.status in (
            ApplicationStatus.SCREENING_INVITED.value,
            ApplicationStatus.SCREENED.value,
        ):
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application.id,
                to_status=ApplicationStatus.WITHDRAWN,
                actor=RecruitmentActor.CANDIDATE,
                reason=(payload.reason or "Candidate withdrew from screening").strip(),
            )
            await _enqueue_app_sheets_update(
                db,
                tenant_id=tenant_id,
                application=application,
                job=job,
                candidate=candidate,
            )

        await write_audit(
            db,
            action="screening.candidate_withdrawn",
            target_type="application",
            target_id=application.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={"interview_id": str(interview.id) if interview is not None else None},
        )
        await commit_and_reset_tenant(db, tenant_id)
        return PublicPortalActionResponse(
            status="WITHDRAWN",
            message=_WITHDRAWN_MESSAGE,
        )
