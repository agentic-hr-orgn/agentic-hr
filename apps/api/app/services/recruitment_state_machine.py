"""
Canonical Stage 8 Recruitment Application State Machine (ADR 019).

Single authoritative source of truth for all 15 `ApplicationStatus` states,
actor-scoped transition permissions (`can_transition`, `assert_can_transition`),
and the row-locked database mutation gate (`transition_application_status`).

Invariants:
- Terminal statuses (`HIRED`, `REJECTED`, `WITHDRAWN`, `DUPLICATE`) have zero
  outgoing transitions for any actor.
- Self-transitions are strictly denied for all statuses and actors.
- `OFFER_SENT` requires a non-null `offer_approval_id`.
- `HIRED` requires a non-null `hired_employee_id`.
- `REJECTED` requires a non-empty `reason`.
- Every persisted transition acquires `SELECT ... FOR UPDATE` and writes a
  PII-free `audit_logs` record inside the same database transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthenticatedUserContext
from app.models.recruitment import Application
from app.services.audit_service import write_audit


class ApplicationStatus(str, Enum):
    """All 15 canonical recruitment application lifecycle states."""

    NEW = "NEW"
    PARSED = "PARSED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    SCREENING_INVITED = "SCREENING_INVITED"
    SCREENED = "SCREENED"
    CODE_TEST_INVITED = "CODE_TEST_INVITED"
    TESTED = "TESTED"
    SHORTLISTED = "SHORTLISTED"
    INTERVIEW_SCHEDULED = "INTERVIEW_SCHEDULED"
    OFFER_PENDING_APPROVAL = "OFFER_PENDING_APPROVAL"
    OFFER_SENT = "OFFER_SENT"
    HIRED = "HIRED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"
    DUPLICATE = "DUPLICATE"


class RecruitmentActor(str, Enum):
    """Actors authorized to execute application lifecycle transitions."""

    SYSTEM = "system"
    HR = "hr"
    MANAGER = "manager"
    OWNER = "owner"
    CANDIDATE = "candidate"


TERMINAL_APPLICATION_STATUSES: frozenset[ApplicationStatus] = frozenset(
    {
        ApplicationStatus.HIRED,
        ApplicationStatus.REJECTED,
        ApplicationStatus.WITHDRAWN,
        ApplicationStatus.DUPLICATE,
    }
)

_HR_OWNER = frozenset({RecruitmentActor.HR, RecruitmentActor.OWNER})
_HR_MANAGER_OWNER = frozenset(
    {RecruitmentActor.HR, RecruitmentActor.MANAGER, RecruitmentActor.OWNER}
)
_SYS_ONLY = frozenset({RecruitmentActor.SYSTEM})
_SYS_HR_OWNER = frozenset({RecruitmentActor.SYSTEM, RecruitmentActor.HR, RecruitmentActor.OWNER})
_CANDIDATE_HR_OWNER = frozenset(
    {RecruitmentActor.CANDIDATE, RecruitmentActor.HR, RecruitmentActor.OWNER}
)

_ALLOWED_TRANSITIONS: dict[
    ApplicationStatus,
    dict[ApplicationStatus, frozenset[RecruitmentActor]],
] = {
    ApplicationStatus.NEW: {
        ApplicationStatus.PARSED: _SYS_ONLY,
        ApplicationStatus.NEEDS_REVIEW: _SYS_ONLY,
        ApplicationStatus.DUPLICATE: _SYS_HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.NEEDS_REVIEW: {
        ApplicationStatus.PARSED: _HR_OWNER,
        ApplicationStatus.DUPLICATE: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.PARSED: {
        ApplicationStatus.SCREENING_INVITED: _HR_MANAGER_OWNER,
        ApplicationStatus.CODE_TEST_INVITED: _HR_MANAGER_OWNER,
        ApplicationStatus.SHORTLISTED: _HR_MANAGER_OWNER,
        ApplicationStatus.DUPLICATE: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.SCREENING_INVITED: {
        ApplicationStatus.SCREENED: _SYS_ONLY,
        ApplicationStatus.NEEDS_REVIEW: _SYS_HR_OWNER,
        ApplicationStatus.SHORTLISTED: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.SCREENED: {
        ApplicationStatus.CODE_TEST_INVITED: _HR_MANAGER_OWNER,
        ApplicationStatus.SHORTLISTED: _HR_MANAGER_OWNER,
        ApplicationStatus.NEEDS_REVIEW: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.CODE_TEST_INVITED: {
        ApplicationStatus.TESTED: _SYS_ONLY,
        ApplicationStatus.NEEDS_REVIEW: _SYS_HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.TESTED: {
        ApplicationStatus.SHORTLISTED: _HR_MANAGER_OWNER,
        ApplicationStatus.NEEDS_REVIEW: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.SHORTLISTED: {
        ApplicationStatus.INTERVIEW_SCHEDULED: _HR_MANAGER_OWNER,
        ApplicationStatus.OFFER_PENDING_APPROVAL: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.INTERVIEW_SCHEDULED: {
        ApplicationStatus.OFFER_PENDING_APPROVAL: _HR_OWNER,
        ApplicationStatus.SHORTLISTED: _HR_MANAGER_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.OFFER_PENDING_APPROVAL: {
        ApplicationStatus.OFFER_SENT: _SYS_ONLY,
        ApplicationStatus.SHORTLISTED: _HR_OWNER,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.OFFER_SENT: {
        ApplicationStatus.HIRED: _SYS_ONLY,
        ApplicationStatus.REJECTED: _HR_OWNER,
        ApplicationStatus.WITHDRAWN: _CANDIDATE_HR_OWNER,
    },
    ApplicationStatus.HIRED: {},
    ApplicationStatus.REJECTED: {},
    ApplicationStatus.WITHDRAWN: {},
    ApplicationStatus.DUPLICATE: {},
}


class InvalidApplicationTransitionError(ValueError):
    """Raised when an application status transition or precondition is denied."""

    def __init__(
        self,
        *,
        code: str,
        from_status: str,
        to_status: str,
        actor: str,
        reason: str,
    ) -> None:
        self.code = code
        self.from_status = from_status
        self.to_status = to_status
        self.actor = actor
        self.reason = reason
        super().__init__(
            f"{code}: {from_status} -> {to_status} by actor '{actor}' denied ({reason})"
        )


class ApplicationNotFoundError(LookupError):
    """Raised when an application does not exist in the active tenant scope."""


def _parse_status(value: ApplicationStatus | str) -> ApplicationStatus | None:
    if isinstance(value, ApplicationStatus):
        return value
    try:
        return ApplicationStatus(value)
    except ValueError:
        return None


def _parse_actor(value: RecruitmentActor | str) -> RecruitmentActor | None:
    if isinstance(value, RecruitmentActor):
        return value
    try:
        return RecruitmentActor(value)
    except ValueError:
        return None


def _coerce_uuid(value: UUID | str, label: str) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise ValueError(f"Invalid UUID for {label}.") from exc


def resolve_recruitment_actor(current_user: AuthenticatedUserContext) -> RecruitmentActor:
    """
    Deterministically maps an authenticated tenant user to a `RecruitmentActor`.
    Raises `PermissionError` for plain employees without recruiting authority.
    """
    role = (current_user.role or "").strip().lower()
    if role == "owner":
        return RecruitmentActor.OWNER
    if current_user.is_hr_head or role in ("hr", "hr_head"):
        return RecruitmentActor.HR
    if role == "manager":
        return RecruitmentActor.MANAGER
    raise PermissionError(
        f"Role '{current_user.role}' is not authorized to perform recruitment transitions."
    )


def can_transition(
    from_status: ApplicationStatus | str,
    to_status: ApplicationStatus | str,
    actor: RecruitmentActor | str,
) -> bool:
    """
    Pure transition guard covering all 15 `ApplicationStatus` states and 5 actors.
    Returns `False` for unknown values, self-transitions, terminal exits, or
    unauthorized actors.
    """
    src = _parse_status(from_status)
    dst = _parse_status(to_status)
    act = _parse_actor(actor)
    if src is None or dst is None or act is None:
        return False
    if src == dst or src in TERMINAL_APPLICATION_STATUSES:
        return False
    allowed_actors = _ALLOWED_TRANSITIONS.get(src, {}).get(dst)
    return allowed_actors is not None and act in allowed_actors


def assert_can_transition(
    from_status: ApplicationStatus | str,
    to_status: ApplicationStatus | str,
    actor: RecruitmentActor | str,
) -> ApplicationStatus:
    """
    Validates a transition and raises `InvalidApplicationTransitionError` with a
    structured error code on any denial.
    """
    src = _parse_status(from_status)
    dst = _parse_status(to_status)
    act = _parse_actor(actor)

    if src is None:
        raise InvalidApplicationTransitionError(
            code="INVALID_SOURCE_STATUS",
            from_status=str(from_status),
            to_status=str(to_status),
            actor=str(actor),
            reason=f"Unknown source status '{from_status}'.",
        )
    if dst is None:
        raise InvalidApplicationTransitionError(
            code="INVALID_TARGET_STATUS",
            from_status=src.value,
            to_status=str(to_status),
            actor=str(actor),
            reason=f"Unknown target status '{to_status}'.",
        )
    if act is None:
        raise InvalidApplicationTransitionError(
            code="INVALID_ACTOR",
            from_status=src.value,
            to_status=dst.value,
            actor=str(actor),
            reason=f"Unknown recruitment actor '{actor}'.",
        )
    if src in TERMINAL_APPLICATION_STATUSES:
        raise InvalidApplicationTransitionError(
            code="TERMINAL_STATUS",
            from_status=src.value,
            to_status=dst.value,
            actor=act.value,
            reason=f"Application status '{src.value}' is terminal and cannot transition.",
        )
    if src == dst:
        raise InvalidApplicationTransitionError(
            code="NOOP_TRANSITION",
            from_status=src.value,
            to_status=dst.value,
            actor=act.value,
            reason="Self-transitions are not permitted on application status.",
        )

    allowed_actors = _ALLOWED_TRANSITIONS.get(src, {}).get(dst)
    if allowed_actors is None:
        raise InvalidApplicationTransitionError(
            code="INVALID_TRANSITION",
            from_status=src.value,
            to_status=dst.value,
            actor=act.value,
            reason=f"Transition '{src.value}' -> '{dst.value}' is not permitted.",
        )
    if act not in allowed_actors:
        raise InvalidApplicationTransitionError(
            code="ACTOR_NOT_ALLOWED",
            from_status=src.value,
            to_status=dst.value,
            actor=act.value,
            reason=(f"Actor '{act.value}' is not authorized for '{src.value}' -> '{dst.value}'."),
        )
    return dst


async def transition_application_status(
    session: AsyncSession,
    *,
    tenant_id: UUID | str,
    application_id: UUID | str,
    to_status: ApplicationStatus | str,
    actor: RecruitmentActor | str,
    actor_user_id: UUID | str | None = None,
    reason: str | None = None,
    rejection_approval_id: UUID | str | None = None,
    offer_approval_id: UUID | str | None = None,
    hired_employee_id: UUID | str | None = None,
) -> Application:
    """
    Single authoritative DB mutation gate for `public.applications.status`.

    Acquires `SELECT ... FOR UPDATE` scoped to `(application_id, tenant_id)`,
    validates transition permissions and transition-specific preconditions,
    updates status fields, and writes a PII-free `audit_logs` record atomically.
    """
    tenant_uuid = _coerce_uuid(tenant_id, "tenant_id")
    app_uuid = _coerce_uuid(application_id, "application_id")
    actor_user_uuid = (
        _coerce_uuid(actor_user_id, "actor_user_id") if actor_user_id is not None else None
    )
    resolved_rejection_approval = (
        _coerce_uuid(rejection_approval_id, "rejection_approval_id")
        if rejection_approval_id is not None
        else None
    )
    resolved_offer_approval = (
        _coerce_uuid(offer_approval_id, "offer_approval_id")
        if offer_approval_id is not None
        else None
    )
    resolved_hired_employee = (
        _coerce_uuid(hired_employee_id, "hired_employee_id")
        if hired_employee_id is not None
        else None
    )

    stmt = (
        select(Application)
        .where(
            Application.id == app_uuid,
            Application.tenant_id == tenant_uuid,
        )
        .with_for_update()
    )
    application = (await session.execute(stmt)).scalar_one_or_none()
    if application is None:
        raise ApplicationNotFoundError(
            f"Application '{app_uuid}' not found in tenant '{tenant_uuid}'."
        )

    previous_status = application.status
    target_enum = assert_can_transition(previous_status, to_status, actor)
    actor_enum = _parse_actor(actor)
    if actor_enum is None:
        raise InvalidApplicationTransitionError(
            code="INVALID_ACTOR",
            from_status=previous_status,
            to_status=target_enum.value,
            actor=str(actor),
            reason=f"Unknown recruitment actor '{actor}'.",
        )

    cleaned_reason = reason.strip() if reason is not None else None
    if cleaned_reason == "":
        cleaned_reason = None

    now_utc = datetime.now(UTC)

    if target_enum == ApplicationStatus.OFFER_SENT:
        effective_offer_approval = resolved_offer_approval or application.offer_approval_id
        if effective_offer_approval is None:
            raise InvalidApplicationTransitionError(
                code="OFFER_APPROVAL_REQUIRED",
                from_status=previous_status,
                to_status=target_enum.value,
                actor=actor_enum.value,
                reason="Transition to 'OFFER_SENT' requires a non-null offer_approval_id.",
            )
        application.offer_approval_id = effective_offer_approval
        if application.offer_sent_at is None:
            application.offer_sent_at = now_utc

    elif target_enum == ApplicationStatus.HIRED:
        effective_employee_id = resolved_hired_employee or application.hired_employee_id
        if effective_employee_id is None:
            raise InvalidApplicationTransitionError(
                code="HIRED_EMPLOYEE_REQUIRED",
                from_status=previous_status,
                to_status=target_enum.value,
                actor=actor_enum.value,
                reason="Transition to 'HIRED' requires a non-null hired_employee_id.",
            )
        application.hired_employee_id = effective_employee_id

    elif target_enum == ApplicationStatus.REJECTED:
        if cleaned_reason is None:
            raise InvalidApplicationTransitionError(
                code="REJECTION_REASON_REQUIRED",
                from_status=previous_status,
                to_status=target_enum.value,
                actor=actor_enum.value,
                reason="Transition to 'REJECTED' requires a non-empty reason.",
            )
        application.rejection_reason = cleaned_reason
        if resolved_rejection_approval is not None:
            application.rejection_approval_id = resolved_rejection_approval

    application.status = target_enum.value
    application.status_updated_at = now_utc
    application.updated_at = now_utc

    await write_audit(
        session,
        action="application.status_transition",
        target_type="application",
        target_id=application.id,
        actor_id=actor_user_uuid,
        tenant_id=tenant_uuid,
        details={
            "from_status": previous_status,
            "to_status": target_enum.value,
            "actor": actor_enum.value,
            "reason": cleaned_reason,
        },
    )
    await session.flush()
    return application
