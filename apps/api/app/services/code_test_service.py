"""
Stage 8 Prompt 8.5 Orchestration Service: Enterprise Code Tester, Pluggable Sandboxed
Runner & Zero-Trust Candidate Code Portal.

Strict Enterprise Invariants:
- ZERO open DB transactions during sandbox execution (`await db.commit(); db.expire_all()`
  before every runner invocation, then `await set_tenant_context(...)` + `FOR UPDATE`
  with `populate_existing=True` when persisting results).
- ZERO uncommitted domain writes during Gmail sends (`await commit_and_reset_tenant(...)`
  before calling `EmailDeliveryService.send_email`).
- Single-authority status mutations via `transition_application_status`.
- One final submit (`409 CODE_TEST_ALREADY_SUBMITTED` once `submitted`/`scored`;
  penalty-free retry strictly from `infrastructure_error` incrementing `attempt_number`,
  with 15-minute minimum retry window extension and HR `Notification(category='system')`).
- Exception-safe Phase 2 runner wrapper guarantees no `CodeTest` ever strands in `'submitted'`.
- 30-second network-jitter grace window past `expires_at` on final submit.
- ZERO hidden tests, hidden outputs, failure diffs, or numeric scores serialized in any
  public `/api/v1/portal/code-test/*` response DTO.
- Advisory telemetry (`tab_switch`, `paste`) is strictly informational and NEVER alters scores.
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
from app.core.security import AuthenticatedUserContext
from app.models.recruitment import Application, Candidate, CodeTest, Job
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.models.tenant_entity import Tenant
from app.schemas.recruitment import (
    ApplicationCodeTestDetailResponse,
    CodeTaskCatalogItemResponse,
    CodeTaskCatalogResponse,
    CodeTestCaseResultDTO,
    CodeTestDetailResponse,
    CodeTestInviteRequest,
    CodeTestInviteResponse,
    CodeTestRetryRequest,
    PublicCodeTestCaseDTO,
    PublicCodeTestLandingResponse,
    PublicCodeTestRunRequest,
    PublicCodeTestRunResponse,
    PublicCodeTestSessionResponse,
    PublicCodeTestStartResponse,
    PublicCodeTestSubmitRequest,
    PublicCodeTestSubmitResponse,
    PublicCodeTestTelemetryRequest,
    PublicCodeTestTelemetryResponse,
    PublicCodeTestVisibleResultDTO,
    PublicPortalActionResponse,
    PublicWithdrawRequest,
)
from app.services.audit_service import write_audit
from app.services.code_sandbox_runner import (
    CodeSandboxRunner,
    SandboxCaseResult,
    SandboxRunResult,
    compute_code_test_scores,
    get_sandbox_runner,
)
from app.services.code_task_bank import (
    get_task_spec,
    list_task_specs,
    select_task_for_application,
    serialize_public_task_spec,
)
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
from app.services.sheets_sync_service import SheetsSyncService

logger = logging.getLogger("agentic_hr.code_test")

_TERMINAL_CODE_TEST_STATUSES: frozenset[str] = frozenset({"scored", "expired"})
_SUBMIT_GRACE_SECONDS = 30
_INFRA_RETRY_MIN_MINUTES = 15
_MAX_TELEMETRY_EVENTS = 100

_LANDING_INSTRUCTIONS = (
    "You will solve one coding task inside an isolated, offline sandbox supporting "
    "Python 3 and JavaScript (Node.js). Outbound network and host filesystem access are "
    "disabled. Once started, complete your solution and submit before the timer expires. "
    "You may run the visible sample tests multiple times, then make one final submission."
)
_SUBMIT_SUCCESS_MESSAGE = (
    "Your solution has been submitted and recorded. Our hiring team will review your "
    "assessment and follow up on next steps."
)
_SUBMIT_INFRA_ERROR_MESSAGE = (
    "Our code execution sandbox experienced a temporary infrastructure issue. "
    "No penalty has been applied and your timer has been protected—please retry submitting."
)
_WITHDRAWN_MESSAGE = "Your application has been withdrawn from the coding assessment."


def _build_portal_url(raw_invite_token: str) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/portal/code-test/{raw_invite_token}"


def _ensure_aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _remaining_seconds(expires_at: datetime | None) -> int:
    eff = _ensure_aware_utc(expires_at)
    if eff is None:
        return int(settings.CODE_TEST_DURATION_MINUTES * 60)
    return max(0, int((eff - datetime.now(UTC)).total_seconds()))


def _normalize_telemetry(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(raw or {})
    events = data.get("events")
    if not isinstance(events, list):
        events = []
    return {
        "advisory_only": True,
        "never_penalizes_score": True,
        "tab_switch_count": int(data.get("tab_switch_count") or 0),
        "paste_count": int(data.get("paste_count") or 0),
        "visible_run_count": int(data.get("visible_run_count") or 0),
        "events": events,
    }


def _remaining_visible_runs(advisory_telemetry: dict[str, Any] | None) -> int:
    norm = _normalize_telemetry(advisory_telemetry)
    return max(0, int(settings.CODE_TEST_MAX_VISIBLE_RUNS) - int(norm["visible_run_count"]))


def _serialize_case_result_hr(item: dict[str, Any]) -> CodeTestCaseResultDTO:
    return CodeTestCaseResultDTO(
        case_id=str(item.get("case_id") or ""),
        passed=bool(item.get("passed", False)),
        status=str(item.get("status") or "runtime_error"),
        execution_ms=int(item.get("execution_ms") or 0),
        stdout=str(item.get("stdout") or ""),
        stderr=str(item.get("stderr") or ""),
        error_message=str(item["error_message"]) if item.get("error_message") is not None else None,
    )


def _serialize_visible_result_public(item: dict[str, Any]) -> PublicCodeTestVisibleResultDTO:
    return PublicCodeTestVisibleResultDTO(
        case_id=str(item.get("case_id") or ""),
        passed=bool(item.get("passed", False)),
        status=str(item.get("status") or "runtime_error"),
        execution_ms=int(item.get("execution_ms") or 0),
        stdout=str(item.get("stdout") or ""),
        stderr=str(item.get("stderr") or ""),
        error_message=str(item["error_message"]) if item.get("error_message") is not None else None,
    )


def _serialize_code_test_detail(row: CodeTest) -> CodeTestDetailResponse:
    return CodeTestDetailResponse(
        id=row.id,
        application_id=row.application_id,
        task_key=row.task_key,
        task_variant=row.task_variant,
        difficulty=row.difficulty,
        language=row.language,
        status=row.status,
        submitted_code=row.submitted_code,
        visible_results=[
            _serialize_case_result_hr(r) for r in (row.visible_results or []) if isinstance(r, dict)
        ],
        hidden_results=[
            _serialize_case_result_hr(r) for r in (row.hidden_results or []) if isinstance(r, dict)
        ],
        correctness_score=(
            float(row.correctness_score) if row.correctness_score is not None else None
        ),
        speed_score=float(row.speed_score) if row.speed_score is not None else None,
        overall_score=float(row.overall_score) if row.overall_score is not None else None,
        execution_ms=int(row.execution_ms) if row.execution_ms is not None else None,
        sandbox_provider=row.sandbox_provider,
        advisory_telemetry=_normalize_telemetry(row.advisory_telemetry),
        attempt_number=int(row.attempt_number or 1),
        started_at=row.started_at,
        submitted_at=row.submitted_at,
        expires_at=row.expires_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _assert_code_size(code: str) -> None:
    max_bytes = int(settings.CODE_TEST_MAX_CODE_BYTES)
    actual_bytes = len(code.encode("utf-8"))
    if actual_bytes > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"CODE_SIZE_LIMIT_EXCEEDED: Submission exceeds {max_bytes} bytes.",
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


async def _load_latest_code_test(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    application_id: UUID,
    for_update: bool = False,
) -> CodeTest | None:
    stmt = (
        select(CodeTest)
        .where(
            CodeTest.tenant_id == tenant_id,
            CodeTest.application_id == application_id,
        )
        .order_by(desc(CodeTest.created_at), desc(CodeTest.id))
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


async def _safe_run_sandbox(
    runner: CodeSandboxRunner,
    *,
    task_spec: Any,
    language: str,
    code: str,
    test_cases: list[Any],
) -> SandboxRunResult:
    """
    Executes candidate code via the pluggable sandbox runner and converts ANY
    unexpected runner exception cleanly into `infrastructure_error` so no
    `CodeTest` row can ever strand in `'submitted'`.
    """
    try:
        return await runner.run_cases(
            task_spec=task_spec,
            language="javascript" if language == "javascript" else "python",
            code=code,
            test_cases=test_cases,
            timeout_seconds=int(settings.CODE_TEST_PER_TEST_TIMEOUT_SECONDS),
            memory_limit_mb=int(settings.CODE_TEST_MEMORY_LIMIT_MB),
            max_output_bytes=int(settings.CODE_TEST_MAX_OUTPUT_BYTES),
        )
    except Exception as exc:
        logger.warning(
            "Sandbox runner unexpected failure provider=%s error_class=%s",
            runner.provider,
            type(exc).__name__,
        )
        return SandboxRunResult(
            provider=runner.provider,
            overall_status="infrastructure_error",
            case_results=[],
            total_execution_ms=0,
            output_truncated=False,
            infrastructure_error_detail=f"Sandbox runner failed ({type(exc).__name__}).",
        )


def _active_provider_name(runner: CodeSandboxRunner | None = None) -> str:
    if runner is not None:
        return runner.provider
    if settings.USE_FAKE_INTEGRATIONS or settings.CODE_SANDBOX_PROVIDER == "fake":
        return "fake"
    return settings.CODE_SANDBOX_PROVIDER


class CodeTestService:
    """Orchestrates HR code-test management and zero-trust candidate portal flows."""

    # ------------------------------------------------------------------
    # HR-Authenticated Endpoints
    # ------------------------------------------------------------------
    @classmethod
    def list_code_tasks(cls) -> CodeTaskCatalogResponse:
        items: list[CodeTaskCatalogItemResponse] = []
        for spec in list_task_specs():
            first_variant = next(iter(spec.variants.values()))
            items.append(
                CodeTaskCatalogItemResponse(
                    task_key=spec.task_key,
                    category=spec.category,
                    title=spec.title,
                    difficulty=spec.difficulty,
                    languages=list(spec.languages),
                    function_name=spec.function_name,
                    variant_keys=sorted(spec.variants.keys()),
                    visible_test_count=len(first_variant.visible_tests),
                    hidden_test_count=len(first_variant.hidden_tests),
                    time_limit_ms=spec.time_limit_ms,
                    memory_limit_mb=spec.memory_limit_mb,
                )
            )
        return CodeTaskCatalogResponse(tasks=items)

    @classmethod
    async def invite_candidate_to_code_test(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
        payload: CodeTestInviteRequest,
    ) -> CodeTestInviteResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        actor_enum = resolve_recruitment_actor(current_user)

        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        if application.status in (
            ApplicationStatus.PARSED.value,
            ApplicationStatus.SCREENED.value,
        ):
            is_resend = False
        elif application.status == ApplicationStatus.CODE_TEST_INVITED.value and payload.resend:
            is_resend = True
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot invite application in status '{application.status}' "
                    "(requires 'PARSED' or 'SCREENED', or 'CODE_TEST_INVITED' with resend=true)."
                ),
            )

        requested_difficulty = payload.difficulty or job.code_test_difficulty or "medium"
        try:
            spec, variant = select_task_for_application(
                requested_difficulty,
                application.id,
                explicit_task_key=payload.task_key,
                explicit_variant=payload.task_variant,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

        now_utc = datetime.now(UTC)
        ttl_hours = (
            int(payload.ttl_hours)
            if payload.ttl_hours is not None
            else int(settings.CODE_TEST_INVITE_TTL_HOURS)
        )
        expires_at = now_utc + timedelta(hours=ttl_hours)

        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=application_id, for_update=True
        )
        if code_test is None:
            code_test = CodeTest(
                tenant_id=tenant_id,
                application_id=application_id,
                task_key=spec.task_key,
                task_variant=variant.variant_key,
                difficulty=spec.difficulty,
                language=payload.language,
                status="invited",
                sandbox_provider=_active_provider_name(),
                advisory_telemetry=_normalize_telemetry(None),
                attempt_number=1,
                expires_at=expires_at,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(code_test)
            await db.flush()
        else:
            if code_test.status in ("in_progress", "submitted", "scored"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot resend invite while code test is '{code_test.status}'.",
                )
            code_test.task_key = spec.task_key
            code_test.task_variant = variant.variant_key
            code_test.difficulty = spec.difficulty
            code_test.language = payload.language
            code_test.status = "invited"
            code_test.sandbox_provider = _active_provider_name()
            code_test.expires_at = expires_at
            code_test.updated_at = now_utc

        token_row, raw_invite_token = await PortalTokenService.mint_invite_token(
            db,
            tenant_id=tenant_id,
            application_id=application_id,
            scope="code_test",
            ttl_hours=ttl_hours,
        )

        if not is_resend:
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application_id,
                to_status=ApplicationStatus.CODE_TEST_INVITED,
                actor=actor_enum,
                actor_user_id=actor_id,
                reason="Invited candidate to sandboxed coding assessment",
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
            action="code_test.invited",
            target_type="code_test",
            target_id=code_test.id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            details={
                "application_id": str(application_id),
                "portal_token_id": str(token_row.id),
                "task_key": spec.task_key,
                "task_variant": variant.variant_key,
                "difficulty": spec.difficulty,
                "ttl_hours": ttl_hours,
                "resend": is_resend,
            },
        )

        portal_url = _build_portal_url(raw_invite_token)
        candidate_email = (candidate.email or "").strip()
        candidate_name = candidate.full_name or "Candidate"
        role_title = job.title
        app_status = application.status
        code_test_id = code_test.id
        code_test_status = code_test.status
        duration_minutes = int(settings.CODE_TEST_DURATION_MINUTES)
        token_id_str = str(token_row.id)

        # Commit all domain writes & reset tenant context BEFORE external Gmail send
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
                    template_name="candidate_code_test_invite",
                    template_variables={
                        "candidate_name": candidate_name,
                        "role_title": role_title,
                        "company_name": str(company_name),
                        "portal_url": portal_url,
                        "difficulty": spec.difficulty.title(),
                        "duration_minutes": duration_minutes,
                        "expires_hours": ttl_hours,
                    },
                    idempotency_key=f"code-test-invite:{code_test_id}:{token_id_str}",
                    actor_id=actor_id,
                )
                email_dispatched = True
            except (CredentialNotFoundError, ConnectorAuthExpiredError, ReadOnlyConnectorError):
                email_skip_reason = "NO_GOOGLE_CONNECTOR"
            except (RecipientBlockedError, ConnectorServiceUnavailableError):
                email_skip_reason = "EMAIL_DELIVERY_SKIPPED"
                logger.warning(
                    "Code test invite email skipped for tenant=%s code_test=%s",
                    tenant_id,
                    code_test_id,
                )

        return CodeTestInviteResponse(
            code_test_id=code_test_id,
            application_id=application_id,
            application_status=app_status,
            code_test_status=code_test_status,
            task_key=spec.task_key,
            task_variant=variant.variant_key,
            difficulty=spec.difficulty,
            language=payload.language,
            portal_url=portal_url,
            expires_at=expires_at,
            expires_hours=ttl_hours,
            duration_minutes=duration_minutes,
            email_dispatched=email_dispatched,
            email_skip_reason=email_skip_reason,
        )

    @classmethod
    async def get_application_code_test_detail(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
    ) -> ApplicationCodeTestDetailResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        application, _, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        rows = (
            (
                await db.execute(
                    select(CodeTest)
                    .where(
                        CodeTest.tenant_id == tenant_id,
                        CodeTest.application_id == application.id,
                    )
                    .order_by(desc(CodeTest.created_at), desc(CodeTest.id))
                )
            )
            .scalars()
            .all()
        )
        details = [_serialize_code_test_detail(r) for r in rows]
        return ApplicationCodeTestDetailResponse(
            application_id=application.id,
            application_status=application.status,
            code_test_score=(
                float(application.code_test_score)
                if application.code_test_score is not None
                else None
            ),
            latest_code_test=details[0] if details else None,
            code_tests=details,
        )

    @classmethod
    async def retry_code_test(
        cls,
        db: AsyncSession,
        *,
        current_user: AuthenticatedUserContext,
        application_id: UUID,
        payload: CodeTestRetryRequest,
        sandbox_runner: CodeSandboxRunner | None = None,
    ) -> CodeTestDetailResponse:
        tenant_id = UUID(str(current_user.tenant_id))
        actor_id = UUID(str(current_user.user_id))
        application, _, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        if application.status != ApplicationStatus.CODE_TEST_INVITED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"APPLICATION_NOT_RETRYABLE: Cannot retry code test while application "
                    f"is in status '{application.status}'."
                ),
            )

        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=application_id, for_update=True
        )
        if code_test is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Code test not found.",
            )
        if code_test.status not in ("infrastructure_error", "expired"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot retry code test in status '{code_test.status}'.",
            )

        now_utc = datetime.now(UTC)
        new_expiry = now_utc + timedelta(minutes=int(payload.extend_minutes))
        if payload.reset_session or not code_test.submitted_code:
            code_test.status = "in_progress"
            code_test.expires_at = new_expiry
            code_test.attempt_number = int(code_test.attempt_number or 1) + 1
            code_test.updated_at = now_utc
            await write_audit(
                db,
                action="code_test.retry_reopened",
                target_type="code_test",
                target_id=code_test.id,
                actor_id=actor_id,
                tenant_id=tenant_id,
                details={
                    "application_id": str(application_id),
                    "attempt_number": code_test.attempt_number,
                    "extend_minutes": int(payload.extend_minutes),
                },
            )
            await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
            await db.refresh(code_test)
            return _serialize_code_test_detail(code_test)

        # Re-evaluate saved submitted_code outside open DB transaction
        spec = get_task_spec(code_test.task_key)
        variant = spec.variants[code_test.task_variant]
        all_cases = list(variant.visible_tests) + list(variant.hidden_tests)
        saved_code = code_test.submitted_code
        saved_lang = code_test.language
        code_test_id = code_test.id
        code_test.attempt_number = int(code_test.attempt_number or 1) + 1
        code_test.status = "submitted"
        code_test.updated_at = now_utc
        await db.commit()
        db.expire_all()

        runner = sandbox_runner or get_sandbox_runner()
        run_result = await _safe_run_sandbox(
            runner,
            task_spec=spec,
            language=saved_lang,
            code=saved_code,
            test_cases=all_cases,
        )

        await set_tenant_context(db, str(tenant_id), current_user.clerk_user_id)
        code_test = (
            await db.execute(
                select(CodeTest)
                .where(CodeTest.tenant_id == tenant_id, CodeTest.id == code_test_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )
        await cls._persist_submit_outcome(
            db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            application=application,
            job=job,
            candidate=candidate,
            code_test=code_test,
            spec=spec,
            variant=variant,
            run_result=run_result,
        )
        await commit_and_reset_tenant(db, tenant_id, current_user.clerk_user_id)
        await db.refresh(code_test)
        return _serialize_code_test_detail(code_test)

    # ------------------------------------------------------------------
    # Public Zero-Trust Candidate Portal Endpoints (Zero Clerk Auth)
    # ------------------------------------------------------------------
    @classmethod
    async def get_public_invite_landing(
        cls,
        db: AsyncSession,
        *,
        invite_token: str,
    ) -> PublicCodeTestLandingResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=invite_token,
            expected_scope="code_test",
            expected_kind="invite",
        )
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=resolved.tenant_id, application_id=resolved.application_id
        )
        code_test = await _load_latest_code_test(
            db, tenant_id=resolved.tenant_id, application_id=application.id
        )
        if code_test is None or code_test.status in _TERMINAL_CODE_TEST_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="INVITE_NO_LONGER_ACTIVE: This coding assessment invitation is no longer active.",
            )
        spec = get_task_spec(code_test.task_key)
        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == resolved.tenant_id))
        ).scalar_one_or_none() or "Our Company"

        return PublicCodeTestLandingResponse(
            company_name=str(company_name),
            role_title=job.title,
            difficulty=code_test.difficulty,
            duration_minutes=int(settings.CODE_TEST_DURATION_MINUTES),
            languages=list(spec.languages),
            expires_at=resolved.expires_at,
            instructions=_LANDING_INSTRUCTIONS,
        )

    @classmethod
    async def start_code_test_session(
        cls,
        db: AsyncSession,
        *,
        invite_token: str,
    ) -> tuple[PublicCodeTestStartResponse, str]:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=invite_token,
            expected_scope="code_test",
            expected_kind="invite",
        )
        tenant_id = resolved.tenant_id
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=application.id, for_update=True
        )
        if code_test is None or code_test.status in _TERMINAL_CODE_TEST_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="INVITE_NO_LONGER_ACTIVE: This coding assessment invitation is no longer active.",
            )
        if code_test.status in ("in_progress", "submitted"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="CODE_TEST_ALREADY_STARTED: This coding assessment has already been started.",
            )

        now_utc = datetime.now(UTC)
        duration_expiry = now_utc + timedelta(minutes=int(settings.CODE_TEST_DURATION_MINUTES))
        token_expiry = _ensure_aware_utc(resolved.expires_at) or duration_expiry
        session_expiry = min(duration_expiry, token_expiry)

        _, raw_session_token = await PortalTokenService.redeem_invite_and_mint_session(
            db,
            token_id=resolved.token_id,
            tenant_id=tenant_id,
            max_session_expiry=resolved.expires_at,
            session_ttl_hours=int(settings.CODE_TEST_SESSION_TTL_HOURS),
        )

        code_test.status = "in_progress"
        code_test.started_at = now_utc
        code_test.expires_at = session_expiry
        code_test.updated_at = now_utc

        spec = get_task_spec(code_test.task_key)
        public_task = serialize_public_task_spec(spec, code_test.task_variant)

        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Our Company"

        await write_audit(
            db,
            action="code_test.started",
            target_type="code_test",
            target_id=code_test.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "task_key": code_test.task_key,
                "task_variant": code_test.task_variant,
            },
        )
        await commit_and_reset_tenant(db, tenant_id)

        return (
            PublicCodeTestStartResponse(
                session_token=raw_session_token,
                status="in_progress",
                company_name=str(company_name),
                role_title=job.title,
                task_key=public_task.task_key,
                task_variant=public_task.variant_key,
                title=public_task.title,
                difficulty=public_task.difficulty,
                statement=public_task.statement,
                prompt_note=public_task.prompt_note,
                function_name=public_task.function_name,
                languages=public_task.languages,
                language=code_test.language,
                starter_code=public_task.starter_code,
                visible_tests=[
                    PublicCodeTestCaseDTO(
                        case_id=tc.case_id,
                        input_args=tc.input_args,
                        expected_output=tc.expected_output,
                        description=tc.description,
                    )
                    for tc in public_task.visible_tests
                ],
                time_limit_ms=public_task.time_limit_ms,
                memory_limit_mb=public_task.memory_limit_mb,
                remaining_seconds=_remaining_seconds(session_expiry),
                remaining_runs=_remaining_visible_runs(code_test.advisory_telemetry),
                expires_at=session_expiry,
            ),
            raw_session_token,
        )

    @classmethod
    async def get_active_code_test_session(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
    ) -> PublicCodeTestSessionResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="code_test",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        application, job, _ = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=application.id
        )
        if code_test is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Code test session not found.",
            )
        spec = get_task_spec(code_test.task_key)
        public_task = serialize_public_task_spec(spec, code_test.task_variant)
        company_name = (
            await db.execute(select(Tenant.name).where(Tenant.id == tenant_id))
        ).scalar_one_or_none() or "Our Company"

        return PublicCodeTestSessionResponse(
            status=code_test.status,
            company_name=str(company_name),
            role_title=job.title,
            task_key=public_task.task_key,
            task_variant=public_task.variant_key,
            title=public_task.title,
            difficulty=public_task.difficulty,
            statement=public_task.statement,
            prompt_note=public_task.prompt_note,
            function_name=public_task.function_name,
            languages=public_task.languages,
            language=code_test.language,
            starter_code=public_task.starter_code,
            visible_tests=[
                PublicCodeTestCaseDTO(
                    case_id=tc.case_id,
                    input_args=tc.input_args,
                    expected_output=tc.expected_output,
                    description=tc.description,
                )
                for tc in public_task.visible_tests
            ],
            visible_results=[
                _serialize_visible_result_public(r)
                for r in (code_test.visible_results or [])
                if isinstance(r, dict)
            ],
            time_limit_ms=public_task.time_limit_ms,
            memory_limit_mb=public_task.memory_limit_mb,
            remaining_seconds=_remaining_seconds(code_test.expires_at),
            remaining_runs=_remaining_visible_runs(code_test.advisory_telemetry),
            retry_allowed=code_test.status == "infrastructure_error",
            expires_at=code_test.expires_at,
        )

    @classmethod
    async def run_visible_tests(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicCodeTestRunRequest,
        sandbox_runner: CodeSandboxRunner | None = None,
    ) -> PublicCodeTestRunResponse:
        _assert_code_size(payload.code)
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="code_test",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=resolved.application_id, for_update=True
        )
        if code_test is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Code test session not found.",
            )
        if code_test.status == "expired":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="CODE_TEST_EXPIRED: Your coding assessment timer has expired.",
            )
        if code_test.status not in ("in_progress", "infrastructure_error"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot run tests while code test status is '{code_test.status}'.",
            )

        now_utc = datetime.now(UTC)
        eff_expiry = _ensure_aware_utc(code_test.expires_at)
        if eff_expiry is not None and now_utc > eff_expiry:
            code_test.status = "expired"
            code_test.updated_at = now_utc
            await commit_and_reset_tenant(db, tenant_id)
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="CODE_TEST_EXPIRED: Your coding assessment timer has expired.",
            )

        telemetry = _normalize_telemetry(code_test.advisory_telemetry)
        max_runs = int(settings.CODE_TEST_MAX_VISIBLE_RUNS)
        if int(telemetry["visible_run_count"]) >= max_runs:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"VISIBLE_RUN_LIMIT_REACHED: Maximum {max_runs} test runs exceeded.",
            )

        code_test_id = code_test.id
        task_key = code_test.task_key
        task_variant = code_test.task_variant
        spec = get_task_spec(task_key)
        variant = spec.variants[task_variant]

        # Release pooled DB connection BEFORE sandbox execution
        await db.commit()
        db.expire_all()

        runner = sandbox_runner or get_sandbox_runner()
        run_result = await _safe_run_sandbox(
            runner,
            task_spec=spec,
            language=payload.language,
            code=payload.code,
            test_cases=list(variant.visible_tests),
        )

        # Re-establish Forced RLS and lock row to persist visible results
        await set_tenant_context(db, str(tenant_id))
        code_test = (
            await db.execute(
                select(CodeTest)
                .where(CodeTest.tenant_id == tenant_id, CodeTest.id == code_test_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if code_test.status not in ("in_progress", "infrastructure_error"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "CODE_TEST_ALREADY_SUBMITTED: Cannot persist visible run after "
                    f"code test moved to '{code_test.status}'."
                ),
            )
        refreshed_telemetry = _normalize_telemetry(code_test.advisory_telemetry)
        if run_result.overall_status != "infrastructure_error":
            refreshed_telemetry["visible_run_count"] = (
                int(refreshed_telemetry["visible_run_count"]) + 1
            )
        code_test.advisory_telemetry = refreshed_telemetry
        code_test.visible_results = [r.model_dump() for r in run_result.case_results]
        code_test.language = payload.language
        code_test.sandbox_provider = run_result.provider
        code_test.updated_at = datetime.now(UTC)
        expires_at_snapshot = code_test.expires_at
        await commit_and_reset_tenant(db, tenant_id)

        visible_dtos = [
            PublicCodeTestVisibleResultDTO(
                case_id=r.case_id,
                passed=r.passed,
                status=r.status,
                execution_ms=r.execution_ms,
                stdout=r.stdout,
                stderr=r.stderr,
                error_message=r.error_message,
            )
            for r in run_result.case_results
        ]
        visible_passed = sum(1 for r in visible_dtos if r.passed)
        return PublicCodeTestRunResponse(
            overall_status=run_result.overall_status,
            visible_results=visible_dtos,
            visible_passed=visible_passed,
            visible_total=len(variant.visible_tests),
            total_execution_ms=run_result.total_execution_ms,
            output_truncated=run_result.output_truncated,
            remaining_runs=max(0, max_runs - int(refreshed_telemetry["visible_run_count"])),
            remaining_seconds=_remaining_seconds(expires_at_snapshot),
        )

    @classmethod
    async def _persist_submit_outcome(
        cls,
        db: AsyncSession,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        application: Application,
        job: Job,
        candidate: Candidate,
        code_test: CodeTest,
        spec: Any,
        variant: Any,
        run_result: SandboxRunResult,
    ) -> PublicCodeTestSubmitResponse:
        now_utc = datetime.now(UTC)
        if run_result.overall_status == "infrastructure_error":
            min_retry_expiry = now_utc + timedelta(minutes=_INFRA_RETRY_MIN_MINUTES)
            eff_expiry = _ensure_aware_utc(code_test.expires_at)
            code_test.status = "infrastructure_error"
            code_test.sandbox_provider = run_result.provider
            code_test.expires_at = (
                max(eff_expiry, min_retry_expiry) if eff_expiry is not None else min_retry_expiry
            )
            code_test.updated_at = now_utc

            await NotificationService.create_deduped(
                db,
                tenant_id=tenant_id,
                recipient_user_id=None,
                recipient_email=None,
                category="system",
                severity="warning",
                title="Code Test Sandbox Infrastructure Error",
                message=(
                    f"A coding assessment submission for {job.title} encountered a sandbox "
                    "infrastructure error. No penalty was applied and retry is enabled."
                ),
                entity_type="application",
                entity_id=application.id,
                dedupe_key=f"code_test_infra_error:{code_test.id}:{code_test.attempt_number}",
            )
            await write_audit(
                db,
                action="code_test.infrastructure_error",
                target_type="code_test",
                target_id=code_test.id,
                actor_id=actor_id,
                tenant_id=tenant_id,
                details={
                    "application_id": str(application.id),
                    "attempt_number": int(code_test.attempt_number or 1),
                    "sandbox_provider": run_result.provider,
                },
            )
            return PublicCodeTestSubmitResponse(
                status="infrastructure_error",
                retry_allowed=True,
                message=_SUBMIT_INFRA_ERROR_MESSAGE,
                visible_passed=0,
                visible_total=len(variant.visible_tests),
            )

        visible_ids = {tc.case_id for tc in variant.visible_tests}
        hidden_ids = {tc.case_id for tc in variant.hidden_tests}
        visible_case_results: list[SandboxCaseResult] = [
            r for r in run_result.case_results if r.case_id in visible_ids
        ]
        hidden_case_results: list[SandboxCaseResult] = [
            r for r in run_result.case_results if r.case_id in hidden_ids
        ]

        scores = compute_code_test_scores(
            hidden_case_results,
            target_fast_ms=int(spec.target_fast_ms),
            time_limit_ms=int(spec.time_limit_ms),
        )
        code_test.visible_results = [r.model_dump() for r in visible_case_results]
        code_test.hidden_results = [r.model_dump() for r in hidden_case_results]
        code_test.correctness_score = scores.correctness_score
        code_test.speed_score = scores.speed_score
        code_test.overall_score = scores.overall_score
        code_test.execution_ms = int(run_result.total_execution_ms)
        code_test.sandbox_provider = run_result.provider
        code_test.status = "scored"
        code_test.updated_at = now_utc

        application.code_test_score = scores.overall_score
        application.updated_at = now_utc

        if application.status == ApplicationStatus.CODE_TEST_INVITED.value:
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application.id,
                to_status=ApplicationStatus.TESTED,
                actor=RecruitmentActor.SYSTEM,
                reason="Coding assessment submitted and scored in isolated sandbox",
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
            action="code_test.scored",
            target_type="code_test",
            target_id=code_test.id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            details={
                "application_id": str(application.id),
                "attempt_number": int(code_test.attempt_number or 1),
                "sandbox_provider": run_result.provider,
                "execution_ms": int(run_result.total_execution_ms),
            },
        )
        visible_passed = sum(1 for r in visible_case_results if r.passed)
        return PublicCodeTestSubmitResponse(
            status="scored",
            retry_allowed=False,
            message=_SUBMIT_SUCCESS_MESSAGE,
            visible_passed=visible_passed,
            visible_total=len(variant.visible_tests),
        )

    @classmethod
    async def submit_code_test(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicCodeTestSubmitRequest,
        sandbox_runner: CodeSandboxRunner | None = None,
    ) -> PublicCodeTestSubmitResponse:
        _assert_code_size(payload.code)
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="code_test",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=resolved.application_id, for_update=True
        )
        if code_test is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Code test session not found.",
            )
        if code_test.status in ("submitted", "scored"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="CODE_TEST_ALREADY_SUBMITTED: Only one final submission is permitted.",
            )
        if code_test.status == "expired":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="CODE_TEST_EXPIRED: Your coding assessment timer has expired.",
            )
        if code_test.status not in ("in_progress", "infrastructure_error"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot submit code test while status is '{code_test.status}'.",
            )

        now_utc = datetime.now(UTC)
        eff_expiry = _ensure_aware_utc(code_test.expires_at)
        if eff_expiry is not None and now_utc > eff_expiry + timedelta(
            seconds=_SUBMIT_GRACE_SECONDS
        ):
            code_test.status = "expired"
            code_test.updated_at = now_utc
            await commit_and_reset_tenant(db, tenant_id)
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="CODE_TEST_EXPIRED: Your coding assessment timer has expired.",
            )

        if code_test.status == "infrastructure_error":
            code_test.attempt_number = int(code_test.attempt_number or 1) + 1

        code_test_id = code_test.id
        application_id = code_test.application_id
        spec = get_task_spec(code_test.task_key)
        variant = spec.variants[code_test.task_variant]
        all_cases = list(variant.visible_tests) + list(variant.hidden_tests)

        code_test.status = "submitted"
        code_test.submitted_code = payload.code
        code_test.language = payload.language
        code_test.submitted_at = now_utc
        code_test.updated_at = now_utc

        # Release pooled DB connection BEFORE sandbox execution
        await db.commit()
        db.expire_all()

        runner = sandbox_runner or get_sandbox_runner()
        run_result = await _safe_run_sandbox(
            runner,
            task_spec=spec,
            language=payload.language,
            code=payload.code,
            test_cases=all_cases,
        )

        # Re-establish Forced RLS and lock row to persist outcome
        await set_tenant_context(db, str(tenant_id))
        code_test = (
            await db.execute(
                select(CodeTest)
                .where(CodeTest.tenant_id == tenant_id, CodeTest.id == code_test_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=application_id
        )

        response_dto = await cls._persist_submit_outcome(
            db,
            tenant_id=tenant_id,
            actor_id=None,
            application=application,
            job=job,
            candidate=candidate,
            code_test=code_test,
            spec=spec,
            variant=variant,
            run_result=run_result,
        )
        await commit_and_reset_tenant(db, tenant_id)
        return response_dto

    @classmethod
    async def record_advisory_telemetry(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicCodeTestTelemetryRequest,
    ) -> PublicCodeTestTelemetryResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="code_test",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=resolved.application_id, for_update=True
        )
        if code_test is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Code test session not found.",
            )

        telemetry = _normalize_telemetry(code_test.advisory_telemetry)
        if code_test.status in ("submitted", "scored", "expired"):
            return PublicCodeTestTelemetryResponse(
                recorded=False,
                advisory_only=True,
                never_penalizes_score=True,
                tab_switch_count=int(telemetry["tab_switch_count"]),
                paste_count=int(telemetry["paste_count"]),
            )
        if payload.event_type == "tab_switch":
            telemetry["tab_switch_count"] = int(telemetry["tab_switch_count"]) + 1
        elif payload.event_type == "paste":
            telemetry["paste_count"] = int(telemetry["paste_count"]) + 1

        events: list[dict[str, Any]] = list(telemetry["events"])
        events.append(
            {
                "event_type": payload.event_type,
                "char_count": payload.char_count,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        if len(events) > _MAX_TELEMETRY_EVENTS:
            events = events[-_MAX_TELEMETRY_EVENTS:]
        telemetry["events"] = events
        telemetry["advisory_only"] = True
        telemetry["never_penalizes_score"] = True

        # Strictly advisory: NEVER modifies scores or status
        code_test.advisory_telemetry = telemetry
        code_test.updated_at = datetime.now(UTC)
        await commit_and_reset_tenant(db, tenant_id)

        return PublicCodeTestTelemetryResponse(
            recorded=True,
            advisory_only=True,
            never_penalizes_score=True,
            tab_switch_count=int(telemetry["tab_switch_count"]),
            paste_count=int(telemetry["paste_count"]),
        )

    @classmethod
    async def withdraw_from_code_test(
        cls,
        db: AsyncSession,
        *,
        session_token: str,
        payload: PublicWithdrawRequest,
    ) -> PublicPortalActionResponse:
        resolved = await PortalTokenService.resolve_raw_token(
            db,
            raw_token=session_token,
            expected_scope="code_test",
            expected_kind="session",
        )
        tenant_id = resolved.tenant_id
        application, job, candidate = await _load_app_bundle_or_404(
            db, tenant_id=tenant_id, application_id=resolved.application_id
        )
        code_test = await _load_latest_code_test(
            db, tenant_id=tenant_id, application_id=application.id, for_update=True
        )
        await PortalTokenService.revoke_token_locked(
            db,
            token_id=resolved.token_id,
            tenant_id=tenant_id,
            mark_consumed=True,
        )
        now_utc = datetime.now(UTC)
        if code_test is not None and code_test.status not in _TERMINAL_CODE_TEST_STATUSES:
            code_test.status = "expired"
            code_test.updated_at = now_utc

        if application.status in (
            ApplicationStatus.CODE_TEST_INVITED.value,
            ApplicationStatus.TESTED.value,
        ):
            application = await transition_application_status(
                db,
                tenant_id=tenant_id,
                application_id=application.id,
                to_status=ApplicationStatus.WITHDRAWN,
                actor=RecruitmentActor.CANDIDATE,
                reason=(payload.reason or "Candidate withdrew from coding assessment").strip(),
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
            action="code_test.candidate_withdrawn",
            target_type="application",
            target_id=application.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={"code_test_id": str(code_test.id) if code_test is not None else None},
        )
        await commit_and_reset_tenant(db, tenant_id)
        return PublicPortalActionResponse(
            status="WITHDRAWN",
            message=_WITHDRAWN_MESSAGE,
        )
