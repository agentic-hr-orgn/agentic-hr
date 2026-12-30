"""
Domain Service for Human Approval Workflows with Multi-Round Revisions.
Implements transactional 3-decision state machine (Approve, Request Changes, Reject),
resubmission with append-only revisions, row-level concurrency locking, RBAC enforcement,
anti-self-approval rules, domain recalculations, and audit log integration.
Complies with Stage 2 specifications.
"""

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.security import AuthenticatedUserContext
from app.models.approval import Approval
from app.models.approval_revision import ApprovalRevision
from app.models.policy_document import PolicyDocument
from app.schemas.approval import (
    ApprovalCreateRequest,
    ApprovalResubmitRequest,
    validate_approval_payload,
)
from app.services.audit_service import write_audit
from app.services.outbox_service import enqueue_outbox_event
from app.services.policy_lifecycle import (
    PolicyLifecycleStatus,
    PolicyTransitionError,
    assert_lifecycle_transition,
)
from app.services.tenant_settings_service import TenantSettingsService

logger = logging.getLogger("agentic_hr.approvals")

APPROVAL_EAGER_LOAD = (
    joinedload(Approval.requester),
    joinedload(Approval.decider),
    joinedload(Approval.revisions).joinedload(ApprovalRevision.submitter),
    joinedload(Approval.revisions).joinedload(ApprovalRevision.decider),
)


async def create_approval(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    request: ApprovalCreateRequest,
    *,
    commit: bool = True,
) -> Approval:
    """
    Submits a new human approval request within the active tenant (Revision 1).
    Validates domain payload against the typed schema registry and creates an append-only revision record.
    """
    # 1. Validate domain payload against typed Pydantic schema
    try:
        validated_payload = validate_approval_payload(request.approval_type, request.payload)
    except Exception as exc:
        logger.warning(f"Payload validation failed for {request.approval_type}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid payload for approval_type '{request.approval_type}': {exc}",
        ) from exc

    # 2. Instantiate parent Approval entity (forces tenant_id, requester_id, status=pending, rev=1)
    approval = Approval(
        tenant_id=UUID(current_user.tenant_id),
        approval_type=request.approval_type,
        current_revision=1,
        payload=validated_payload,
        requester_id=UUID(current_user.user_id),
        approver_role=request.approver_role,
        status="pending",
        workflow_id=request.workflow_id,
    )
    db.add(approval)
    await db.flush()  # Populates approval.id

    # 3. Create initial append-only Revision 1 record
    initial_revision = ApprovalRevision(
        tenant_id=UUID(current_user.tenant_id),
        approval_id=approval.id,
        revision_number=1,
        payload=validated_payload,
        submitted_by=UUID(current_user.user_id),
        submitted_at=approval.created_at,
        decision=None,
    )
    db.add(initial_revision)
    await db.flush()

    # 4. Write transactional audit log
    await write_audit(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        actor_id=UUID(current_user.user_id),
        action="approval.create",
        target_type="approval",
        target_id=str(approval.id),
        details={
            "approval_type": request.approval_type,
            "approver_role": request.approver_role,
            "revision_number": 1,
            "payload": validated_payload,
        },
    )

    # 5. Enqueue transactional outbox event
    await enqueue_outbox_event(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        event_type="approval.created",
        event_payload={
            "approval_id": str(approval.id),
            "approval_type": request.approval_type,
            "approver_role": request.approver_role,
            "requester_id": str(current_user.user_id),
            "revision_number": 1,
        },
    )

    # 6. Eagerly load relationships before commit while transaction and RLS context are active
    stmt = select(Approval).options(*APPROVAL_EAGER_LOAD).where(Approval.id == approval.id)
    loaded_approval = (await db.execute(stmt)).unique().scalar_one()

    if commit:
        await db.commit()
    return loaded_approval


async def list_approvals(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    status_filter: str | None = None,
    limit: int = 50,
) -> list[Approval]:
    """
    Retrieves approvals for the current tenant, optionally filtered by status.
    Row-Level Security automatically confines results to the active tenant.
    """
    stmt = (
        select(Approval)
        .options(*APPROVAL_EAGER_LOAD)
        .order_by(Approval.created_at.desc())
        .limit(limit)
    )
    if status_filter:
        valid_statuses = {"pending", "changes_requested", "approved", "rejected"}
        if status_filter in valid_statuses:
            stmt = stmt.where(Approval.status == status_filter)

    result = await db.execute(stmt)
    return list(result.unique().scalars().all())


async def get_approval_by_id(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    approval_id: UUID,
) -> Approval:
    """
    Retrieves a single approval record by its primary key with loaded relationships and revisions.
    Raises 404 if not found or cross-tenant.
    """
    stmt = select(Approval).options(*APPROVAL_EAGER_LOAD).where(Approval.id == approval_id)
    approval = (await db.execute(stmt)).unique().scalar_one_or_none()
    if not approval:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval request not found.",
        )
    return approval


async def decide_approval(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    approval_id: UUID,
    decision: str,
    reason: str | None = None,
) -> Approval:
    """
    Executes a terminal decision (approved or rejected) with row-level locking.
    Enforces terminal state immutability, role permissions, anti-self-approval, and mandatory rejection reason.
    """
    if decision not in ("approved", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid decision '{decision}'. Must be 'approved' or 'rejected'.",
        )

    # 1. Row-level concurrency locking: SELECT ... FOR UPDATE
    stmt = select(Approval).where(Approval.id == approval_id).with_for_update()
    approval = (await db.execute(stmt)).scalar_one_or_none()
    if not approval:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval request not found.",
        )

    # 2. Check terminal state immutability
    if approval.status in ("approved", "rejected"):
        logger.warning(
            "User user_id=%s tenant_id=%s attempted decision on already terminal approval %s (current status: %s)",
            current_user.user_id,
            current_user.tenant_id,
            approval_id,
            approval.status,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Approval request has already been decided with status '{approval.status}'.",
        )

    # Cannot decide if approval is in 'changes_requested' (must wait for resubmission)
    if approval.status == "changes_requested":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot decide an approval awaiting changes. A corrected resubmission is required.",
        )

    # 3. Validate mandatory rejection reason
    clean_reason = reason.strip() if reason else None
    if decision == "rejected" and not clean_reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Decision reason is strictly required when rejecting an approval request.",
        )

    # 4. Check approver authorization
    _verify_approver_authorization(approval, current_user)

    # 5. Anti-self-approval / Maker-Checker enforcement
    await _enforce_maker_checker(
        db,
        approval=approval,
        current_user=current_user,
        action_label="decide",
    )

    # 6. Apply state transition on parent Approval
    previous_status = approval.status
    approval.status = decision
    approval.decided_by = UUID(current_user.user_id)
    approval.decision_reason = clean_reason
    approval.decided_at = datetime.now(UTC)

    # 7. Update active revision round in approval_revisions
    rev_stmt = (
        select(ApprovalRevision)
        .where(
            ApprovalRevision.approval_id == approval.id,
            ApprovalRevision.revision_number == approval.current_revision,
        )
        .with_for_update()
    )
    current_rev = (await db.execute(rev_stmt)).scalar_one_or_none()
    if current_rev:
        current_rev.decision = decision
        current_rev.decided_by = UUID(current_user.user_id)
        current_rev.decision_reason = clean_reason
        current_rev.decided_at = datetime.now(UTC)

    # Flush status='approved' BEFORE domain handlers run so DB triggers observe the decision
    await db.flush()

    # 8. Domain side-effects (atomic within the same DB transaction)
    if approval.approval_type == "policy.publish":
        await _apply_policy_publish_decision(
            db,
            approval=approval,
            decision=decision,
            actor_id=current_user.user_id,
        )
    elif approval.approval_type == "leave.exception":
        await _apply_leave_exception_decision(
            db,
            approval=approval,
            decision=decision,
            actor_id=current_user.user_id,
            reason=clean_reason,
        )
    elif approval.approval_type == "attendance.post_lock_edit":
        await _apply_attendance_post_lock_edit_decision(
            db,
            approval=approval,
            decision=decision,
            actor_id=current_user.user_id,
            reason=clean_reason,
        )
    elif approval.approval_type == "job.publish":
        await _apply_job_publish_decision(
            db,
            approval=approval,
            decision=decision,
            actor_id=current_user.user_id,
        )

    # 9. Write transactional audit log
    await write_audit(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        actor_id=UUID(current_user.user_id),
        action=f"approval.{decision}",
        target_type="approval",
        target_id=str(approval.id),
        details={
            "decision": decision,
            "decision_reason": clean_reason,
            "previous_status": previous_status,
            "revision_number": approval.current_revision,
            "approval_type": approval.approval_type,
            "approver_role": approval.approver_role,
        },
    )

    # 9. Enqueue transactional outbox event
    await enqueue_outbox_event(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        event_type=f"approval.{decision}",
        event_payload={
            "approval_id": str(approval.id),
            "approval_type": approval.approval_type,
            "decision": decision,
            "decided_by": str(current_user.user_id),
            "decision_reason": clean_reason,
            "revision_number": approval.current_revision,
        },
    )

    # 10. Eagerly reload relationships before commit
    stmt_reload = select(Approval).options(*APPROVAL_EAGER_LOAD).where(Approval.id == approval_id)
    loaded_approval = (await db.execute(stmt_reload)).unique().scalar_one()

    await db.commit()

    # 10a. Post-commit external channel dispatch for approved job.publish (zero open DB lock)
    if loaded_approval.approval_type == "job.publish" and decision == "approved":
        try:
            from app.services.job_service import JobService

            job_payload = loaded_approval.payload or {}
            target_job_id = UUID(str(job_payload["job_id"]))
            target_posting_ids = [UUID(str(pid)) for pid in job_payload.get("posting_ids", [])]
            await JobService.dispatch_approved_postings(
                tenant_id=loaded_approval.tenant_id,
                job_id=target_job_id,
                posting_ids=target_posting_ids,
                actor_id=UUID(str(current_user.user_id)),
                force_manual=bool(job_payload.get("force_manual", False)),
            )
        except Exception as exc:
            logger.exception(
                "Post-commit job.publish dispatch failed for approval %s (%s).",
                loaded_approval.id,
                type(exc).__name__,
            )

    # 10b. Signal any waiting Temporal workflows
    try:
        from app.core.temporal import signal_approval_workflow

        await signal_approval_workflow(
            approval_id=str(loaded_approval.id),
            action=decision,
            decided_by=str(current_user.user_id),
            tenant_id=str(current_user.tenant_id),
            reason=clean_reason,
            workflow_id=loaded_approval.workflow_id,
        )
        if loaded_approval.approval_type == "leave.exception":
            leave_req_id = (loaded_approval.payload or {}).get("leave_request_id")
            if leave_req_id:
                from app.core.temporal import get_temporal_client

                client = await get_temporal_client()
                handle = client.get_workflow_handle(str(leave_req_id))
                await handle.signal(
                    "hr_exception_decision",
                    args=[decision, str(current_user.user_id), clean_reason],
                )
    except Exception as exc:
        logger.warning(f"Temporal workflow signaling skipped: {exc}")

    return loaded_approval


async def request_changes_on_approval(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    approval_id: UUID,
    reason: str,
) -> Approval:
    """
    Approver requests modifications on a submitted request.
    Requires non-empty correction instructions. Transitions status to 'changes_requested'.
    """
    clean_reason = reason.strip() if reason else ""
    if not clean_reason or len(clean_reason) < 3:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Correction instructions (minimum 3 characters) are strictly required when requesting changes.",
        )

    # 1. Row-level concurrency locking
    stmt = select(Approval).where(Approval.id == approval_id).with_for_update()
    approval = (await db.execute(stmt)).scalar_one_or_none()
    if not approval:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval request not found.",
        )

    # 2. Check current status
    if approval.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot request changes on approval with status '{approval.status}'. Must be 'pending'.",
        )

    # 3. Check approver authorization
    _verify_approver_authorization(approval, current_user)

    # 4. Anti-self-approval / Maker-Checker enforcement
    await _enforce_maker_checker(
        db,
        approval=approval,
        current_user=current_user,
        action_label="request changes on",
    )

    # 5. Transition status to changes_requested
    previous_status = approval.status
    approval.status = "changes_requested"
    approval.decided_by = UUID(current_user.user_id)
    approval.decision_reason = clean_reason
    approval.decided_at = datetime.now(UTC)

    # 6. Update current revision round snapshot
    rev_stmt = (
        select(ApprovalRevision)
        .where(
            ApprovalRevision.approval_id == approval.id,
            ApprovalRevision.revision_number == approval.current_revision,
        )
        .with_for_update()
    )
    current_rev = (await db.execute(rev_stmt)).scalar_one_or_none()
    if current_rev:
        current_rev.decision = "changes_requested"
        current_rev.decided_by = UUID(current_user.user_id)
        current_rev.decision_reason = clean_reason
        current_rev.decided_at = datetime.now(UTC)

    # 7. Domain side-effects (atomic within the same DB transaction)
    if approval.approval_type == "policy.publish":
        await _apply_policy_publish_decision(
            db,
            approval=approval,
            decision="changes_requested",
            actor_id=current_user.user_id,
        )
    elif approval.approval_type == "job.publish":
        await _apply_job_publish_decision(
            db,
            approval=approval,
            decision="changes_requested",
            actor_id=current_user.user_id,
        )

    # 8. Write transactional audit log
    await write_audit(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        actor_id=UUID(current_user.user_id),
        action="approval.request_changes",
        target_type="approval",
        target_id=str(approval.id),
        details={
            "revision_number": approval.current_revision,
            "instructions": clean_reason,
            "previous_status": previous_status,
            "approval_type": approval.approval_type,
            "approver_role": approval.approver_role,
        },
    )

    # 8. Enqueue transactional outbox event
    await enqueue_outbox_event(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        event_type="approval.changes_requested",
        event_payload={
            "approval_id": str(approval.id),
            "approval_type": approval.approval_type,
            "decision": "changes_requested",
            "decided_by": str(current_user.user_id),
            "instructions": clean_reason,
            "revision_number": approval.current_revision,
        },
    )

    # 9. Eagerly reload relationships before commit
    stmt_reload = select(Approval).options(*APPROVAL_EAGER_LOAD).where(Approval.id == approval_id)
    loaded_approval = (await db.execute(stmt_reload)).unique().scalar_one()

    await db.commit()

    # 9. Signal waiting Temporal workflow (changes_requested)
    try:
        from app.core.temporal import signal_approval_workflow

        await signal_approval_workflow(
            approval_id=str(loaded_approval.id),
            action="changes_requested",
            decided_by=str(current_user.user_id),
            tenant_id=str(current_user.tenant_id),
            reason=clean_reason,
            workflow_id=loaded_approval.workflow_id,
        )
    except Exception as exc:
        logger.warning(f"Temporal workflow signaling skipped: {exc}")

    return loaded_approval


async def resubmit_approval(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    approval_id: UUID,
    resubmit_req: ApprovalResubmitRequest,
) -> Approval:
    """
    Requester (or organization owner) resubmits a corrected draft.
    Validates updated payload, increments revision number, stores new append-only revision,
    and returns approval to 'pending' review.
    """
    # 1. Row-level concurrency locking
    stmt = select(Approval).where(Approval.id == approval_id).with_for_update()
    approval = (await db.execute(stmt)).scalar_one_or_none()
    if not approval:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval request not found.",
        )

    # 2. Check current status: must be 'changes_requested'
    if approval.status != "changes_requested":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot resubmit approval with status '{approval.status}'. Must be 'changes_requested'.",
        )

    # 3. Check editor authorization: original requester or organization owner
    is_requester = approval.requester_id and str(approval.requester_id) == str(current_user.user_id)
    is_owner = current_user.role == "owner"
    if not (is_requester or is_owner):
        logger.warning(
            "Unauthorized user user_id=%s tenant_id=%s attempted to resubmit approval %s (requester_id=%s)",
            current_user.user_id,
            current_user.tenant_id,
            approval_id,
            approval.requester_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: only the original requester or organization owner may edit and resubmit returned drafts.",
        )

    # 4. Validate updated payload against typed domain schema
    original_payload = dict(approval.payload or {})
    try:
        validated_payload = validate_approval_payload(approval.approval_type, resubmit_req.payload)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid corrected payload for approval_type '{approval.approval_type}': {exc}",
        ) from exc

    # 5. Increment revision number and update parent Approval
    next_revision = approval.current_revision + 1
    previous_revision = approval.current_revision
    previous_instructions = approval.decision_reason

    approval.current_revision = next_revision
    approval.payload = validated_payload
    approval.status = "pending"
    approval.resubmitted_at = datetime.now(UTC)
    approval.decided_by = None
    approval.decision_reason = None
    approval.decided_at = None

    # 6. Create new append-only Revision round
    new_revision = ApprovalRevision(
        tenant_id=UUID(current_user.tenant_id),
        approval_id=approval.id,
        revision_number=next_revision,
        payload=validated_payload,
        submitted_by=UUID(current_user.user_id),
        submitted_at=datetime.now(UTC),
        decision=None,
    )
    db.add(new_revision)
    await db.flush()

    # 7. Domain side-effects (atomic within the same DB transaction)
    if approval.approval_type == "policy.publish":
        await _apply_policy_publish_decision(
            db,
            approval=approval,
            decision="changes_requested",
            actor_id=current_user.user_id,
        )
    elif approval.approval_type == "job.publish":
        await _apply_job_publish_decision(
            db,
            approval=approval,
            decision="resubmitted",
            actor_id=current_user.user_id,
            original_payload=original_payload,
        )

    # 8. Write transactional audit log
    await write_audit(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        actor_id=UUID(current_user.user_id),
        action="approval.resubmit",
        target_type="approval",
        target_id=str(approval.id),
        details={
            "previous_revision": previous_revision,
            "new_revision": next_revision,
            "previous_instructions": previous_instructions,
            "approval_type": approval.approval_type,
            "payload": validated_payload,
        },
    )

    # 8. Enqueue transactional outbox event
    await enqueue_outbox_event(
        session=db,
        tenant_id=UUID(current_user.tenant_id),
        event_type="approval.resubmitted",
        event_payload={
            "approval_id": str(approval.id),
            "approval_type": approval.approval_type,
            "resubmitted_by": str(current_user.user_id),
            "new_revision": next_revision,
        },
    )

    # 9. Eagerly reload relationships before commit
    stmt_reload = select(Approval).options(*APPROVAL_EAGER_LOAD).where(Approval.id == approval_id)
    loaded_approval = (await db.execute(stmt_reload)).unique().scalar_one()

    await db.commit()

    # 9. Signal waiting Temporal workflow (resubmitted)
    try:
        from app.core.temporal import signal_approval_workflow

        await signal_approval_workflow(
            approval_id=str(loaded_approval.id),
            action="resubmitted",
            decided_by=str(current_user.user_id),
            tenant_id=str(current_user.tenant_id),
            reason=None,
            workflow_id=loaded_approval.workflow_id,
        )
    except Exception as exc:
        logger.warning(f"Temporal workflow signaling skipped: {exc}")

    return loaded_approval


async def get_approval_revisions(
    db: AsyncSession,
    current_user: AuthenticatedUserContext,
    approval_id: UUID,
) -> list[ApprovalRevision]:
    """
    Returns the complete chronological list of revisions for an approval request.
    Tenant isolation is enforced via RLS.
    """
    # Verify approval exists and belongs to active tenant
    await get_approval_by_id(db, current_user, approval_id)

    stmt = (
        select(ApprovalRevision)
        .options(
            joinedload(ApprovalRevision.submitter),
            joinedload(ApprovalRevision.decider),
        )
        .where(ApprovalRevision.approval_id == approval_id)
        .order_by(ApprovalRevision.revision_number.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def _enforce_maker_checker(
    db: AsyncSession,
    *,
    approval: Approval,
    current_user: AuthenticatedUserContext,
    action_label: str,
) -> None:
    """
    Enforces per-tenant maker-checker anti-self-approval control.
    When maker_checker_enforced=True (default), even an Owner cannot self-decide.
    When maker_checker_enforced=False, only an Owner may self-decide.
    """
    if approval.requester_id is None or str(approval.requester_id) != str(current_user.user_id):
        return

    enforced = await TenantSettingsService.get_maker_checker_enforced(db, approval.tenant_id)
    if enforced:
        logger.warning(
            "Maker-checker violation: user_id=%s tenant_id=%s role=%s attempted to %s own approval %s",
            current_user.user_id,
            current_user.tenant_id,
            current_user.role,
            action_label,
            approval.id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "MAKER_CHECKER_VIOLATION: Access denied -- requesters cannot decide their own "
                "approval requests while maker-checker control is enforced. An organization owner "
                "may disable maker-checker via /api/v1/settings/security if single-approver mode "
                "is intentionally needed."
            ),
        )

    if current_user.role != "owner":
        logger.warning(
            "Self-decision denied: user_id=%s tenant_id=%s role=%s attempted to %s own approval %s",
            current_user.user_id,
            current_user.tenant_id,
            current_user.role,
            action_label,
            approval.id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="MAKER_CHECKER_VIOLATION: Access denied -- requesters cannot decide their own approval requests.",
        )


def _verify_approver_authorization(
    approval: Approval, current_user: AuthenticatedUserContext
) -> None:
    """Helper enforcing role and permission flag requirements for deciding approvals."""
    required_role = approval.approver_role
    user_role = current_user.role
    is_authorized = False

    if required_role == "owner":
        is_authorized = user_role == "owner"
    elif required_role == "manager":
        is_authorized = user_role in ("owner", "manager")
    elif required_role == "hr_head":
        is_authorized = current_user.is_hr_head or user_role == "owner"
    elif required_role == "payroll_admin":
        is_authorized = current_user.is_payroll_admin or user_role == "owner"

    if not is_authorized:
        logger.warning(
            "User user_id=%s tenant_id=%s (role=%s, hr_head=%s, payroll_admin=%s) "
            "denied decision on approval requiring '%s'",
            current_user.user_id,
            current_user.tenant_id,
            user_role,
            current_user.is_hr_head,
            current_user.is_payroll_admin,
            required_role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied: deciding this approval requires '{required_role}' role or permission.",
        )


async def _apply_policy_publish_decision(
    db: AsyncSession,
    *,
    approval: Approval,
    decision: str,
    actor_id: str,
) -> None:
    """
    Executes atomic Stage 5 `policy.publish` governance transitions inside the same DB transaction:
    - On `approved`: transitions target policy `review -> active`, atomically supersedes any
      previously `active` version with the same `(tenant_id, lower(title))`, and emits audit logs.
    - On `rejected` or `changes_requested`: returns target policy `review -> draft` so HR can
      edit and re-submit.
    """
    raw_doc_id = (approval.payload or {}).get("document_id")
    if not raw_doc_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid policy.publish payload: missing document_id.",
        )

    doc_uuid = UUID(str(raw_doc_id))
    doc = (
        await db.execute(
            select(PolicyDocument)
            .where(
                PolicyDocument.tenant_id == approval.tenant_id,
                PolicyDocument.id == doc_uuid,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Target policy document '{doc_uuid}' not found for policy.publish approval.",
        )

    if decision == "approved":
        try:
            doc.lifecycle_status = assert_lifecycle_transition(
                doc.lifecycle_status,
                PolicyLifecycleStatus.ACTIVE.value,
                ingestion_status=doc.ingestion_status,
                approval_id=approval.id,
                approval_status="approved",
            )
        except PolicyTransitionError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        doc.approval_id = approval.id

        # Atomically supersede any previously active version with the same (tenant_id, lower(title))
        prior_active_rows = (
            (
                await db.execute(
                    select(PolicyDocument)
                    .where(
                        PolicyDocument.tenant_id == approval.tenant_id,
                        func.lower(PolicyDocument.title) == doc.title.lower(),
                        PolicyDocument.lifecycle_status == PolicyLifecycleStatus.ACTIVE.value,
                        PolicyDocument.id != doc.id,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )

        superseded_ids: list[str] = []
        for prior in prior_active_rows:
            prior.lifecycle_status = assert_lifecycle_transition(
                prior.lifecycle_status,
                PolicyLifecycleStatus.SUPERSEDED.value,
                ingestion_status=prior.ingestion_status,
            )
            superseded_ids.append(str(prior.id))
            await write_audit(
                session=db,
                tenant_id=approval.tenant_id,
                actor_id=UUID(actor_id),
                action="policy_document.superseded",
                target_type="policy_document",
                target_id=str(prior.id),
                details={
                    "title": prior.title,
                    "superseded_version": prior.version,
                    "replaced_by_document_id": str(doc.id),
                    "replaced_by_version": doc.version,
                    "approval_id": str(approval.id),
                },
            )

        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=UUID(actor_id),
            action="policy_document.published",
            target_type="policy_document",
            target_id=str(doc.id),
            details={
                "title": doc.title,
                "version": doc.version,
                "visibility": doc.visibility,
                "doc_type": doc.doc_type,
                "approval_id": str(approval.id),
                "superseded_document_ids": superseded_ids,
            },
        )
    elif (
        decision in ("rejected", "changes_requested")
        and doc.lifecycle_status == PolicyLifecycleStatus.REVIEW.value
    ):
        doc.lifecycle_status = assert_lifecycle_transition(
            doc.lifecycle_status,
            PolicyLifecycleStatus.DRAFT.value,
            ingestion_status=doc.ingestion_status,
        )
        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=UUID(actor_id),
            action="policy_document.publish_returned_to_draft",
            target_type="policy_document",
            target_id=str(doc.id),
            details={
                "title": doc.title,
                "version": doc.version,
                "decision": decision,
                "approval_id": str(approval.id),
            },
        )


async def _apply_leave_exception_decision(
    db: AsyncSession,
    *,
    approval: Approval,
    decision: str,
    actor_id: str,
    reason: str | None = None,
) -> None:
    """
    Executes atomic Stage 6 `leave.exception` side effects inside `decide_approval`:
    - On `rejected`: releases reserved balance (`release:{request_id}`) and transitions
      the linked `LeaveRequest` to `rejected`.
    - On `approved`: records HR exception approval audit; if manager already approved
      (`status == 'pending_hr_exception'`), completes atomic balance deduction,
      working-dates attendance upsert, `leave.approved` outbox, and Sheets sync.
    """
    from app.models.leave import LeaveRequest
    from app.services.leave_service import LeaveService

    raw_req_id = (approval.payload or {}).get("leave_request_id")
    if not raw_req_id:
        return
    req_uuid = UUID(str(raw_req_id))

    leave_req = (
        await db.execute(
            select(LeaveRequest)
            .where(
                LeaveRequest.tenant_id == approval.tenant_id,
                LeaveRequest.id == req_uuid,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if leave_req is None:
        return

    if decision == "rejected":
        await LeaveService.release_leave_reservation_in_tx(
            db,
            tenant_id=approval.tenant_id,
            leave_req=leave_req,
            target_status="rejected",
            actor_id=actor_id,
            note=reason or "HR exception rejected",
        )
    elif decision == "approved":
        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=UUID(actor_id),
            action="leave.hr_exception_approved",
            target_type="leave_request",
            target_id=leave_req.id,
            details={"approval_id": str(approval.id), "reason": reason},
        )
        if leave_req.status == "pending_hr_exception":
            await LeaveService.approve_leave_request_phase1_in_tx(
                db,
                tenant_id=approval.tenant_id,
                leave_req=leave_req,
                decided_by=actor_id,
                decision_note=reason or leave_req.decision_note,
            )


async def _apply_attendance_post_lock_edit_decision(
    db: AsyncSession,
    *,
    approval: Approval,
    decision: str,
    actor_id: str,
    reason: str | None = None,
) -> None:
    """
    Executes atomic Stage 6 `attendance.post_lock_edit` side effects inside `decide_approval`:
    - On `approved`: locks/updates the target `Attendance` row (`source='post_lock_edit'`,
      preserving `locked=True`), writes `attendance.post_lock_edited` with before/after diff,
      and enqueues an `Attendance` Google Sheets sync row.
    - On `rejected`: writes `attendance.post_lock_edit_rejected` audit log without mutating data.
    """
    from datetime import date as date_cls

    from app.models.attendance import Attendance
    from app.models.employee import Employee
    from app.services.sheets_sync_service import SheetsSyncService

    payload = approval.payload or {}
    emp_id_raw = payload.get("employee_id")
    att_date_raw = payload.get("attendance_date")
    new_status = str(payload.get("new_status") or "")
    notes = payload.get("notes")

    if not emp_id_raw or not att_date_raw or not new_status:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid attendance.post_lock_edit payload.",
        )

    emp_uuid = UUID(str(emp_id_raw))
    att_date = date_cls.fromisoformat(str(att_date_raw))
    actor_uuid = UUID(str(actor_id))

    if decision == "rejected":
        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=actor_uuid,
            action="attendance.post_lock_edit_rejected",
            target_type="approval",
            target_id=str(approval.id),
            details={
                "employee_id": str(emp_uuid),
                "attendance_date": att_date.isoformat(),
                "requested_status": new_status,
                "reason": reason,
            },
        )
        return

    emp = (
        await db.execute(
            select(Employee).where(
                Employee.tenant_id == approval.tenant_id,
                Employee.id == emp_uuid,
            )
        )
    ).scalar_one_or_none()
    if emp is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Employee '{emp_uuid}' not found for post-lock attendance edit.",
        )
    emp_code_or_id = emp.employee_code or str(emp.id)[:8].upper()
    emp_name = emp.full_name

    att = (
        await db.execute(
            select(Attendance)
            .where(
                Attendance.tenant_id == approval.tenant_id,
                Attendance.employee_id == emp_uuid,
                Attendance.attendance_date == att_date,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    before_snapshot = {
        "status": att.status if att else None,
        "source": att.source if att else None,
        "notes": att.notes if att else None,
        "locked": att.locked if att else True,
    }

    # Guarantee approval.status='approved' is flushed BEFORE the attendance write triggers run
    await db.flush()

    await db.execute(
        text("SELECT set_config('app.post_lock_approval_id', :approval_id, true)"),
        {"approval_id": str(approval.id)},
    )
    try:
        if att is None:
            att = Attendance(
                tenant_id=approval.tenant_id,
                employee_id=emp_uuid,
                attendance_date=att_date,
                status=new_status,
                source="post_lock_edit",
                notes=notes,
                locked=True,
                updated_by=actor_uuid,
            )
            db.add(att)
            await db.flush()
        else:
            att.status = new_status
            att.source = "post_lock_edit"
            if notes is not None:
                att.notes = notes
            att.locked = True
            att.updated_by = actor_uuid
            att.updated_at = datetime.now(UTC)
            await db.flush()
    finally:
        try:
            await db.execute(text("SELECT set_config('app.post_lock_approval_id', '', true)"))
        except PendingRollbackError:
            pass
        except DBAPIError as reset_exc:
            orig = reset_exc.orig
            cause = getattr(orig, "__cause__", None)
            sqlstate = (
                getattr(orig, "sqlstate", None)
                or getattr(orig, "pgcode", None)
                or getattr(cause, "sqlstate", None)
                or getattr(cause, "pgcode", None)
            )
            if sqlstate != "25P02":
                raise

    att_id = att.id
    after_snapshot = {
        "status": att.status,
        "source": att.source,
        "notes": att.notes,
        "locked": att.locked,
    }

    await write_audit(
        session=db,
        tenant_id=approval.tenant_id,
        actor_id=actor_uuid,
        action="attendance.post_lock_edited",
        target_type="attendance",
        target_id=str(att_id),
        details={
            "approval_id": str(approval.id),
            "employee_id": str(emp_uuid),
            "attendance_date": att_date.isoformat(),
            "before": before_snapshot,
            "after": after_snapshot,
            "reason": reason or payload.get("reason"),
        },
    )

    await SheetsSyncService.enqueue_attendance_sync(
        session=db,
        tenant_id=approval.tenant_id,
        entity_id=f"{emp_uuid}:{att_date.isoformat()}",
        action="post_lock_edit",
        dedupe_pending=False,
        payload={
            "attendance_date": att_date.isoformat(),
            "employee_id": emp_code_or_id,
            "employee_name": emp_name,
            "status": new_status,
            "source": "post_lock_edit",
            "locked": True,
        },
    )


async def _apply_job_publish_decision(
    db: AsyncSession,
    *,
    approval: Approval,
    decision: str,
    actor_id: str,
    original_payload: dict[str, Any] | None = None,
) -> None:
    """
    Executes atomic Stage 8 `job.publish` governance transitions inside the DB transaction:
    - Enforces target-binding (`job_id` immutable on resubmit) and posting ownership.
    - Enforces discrimination acknowledgement strictly from live `Job` DB columns.
    - On `approved`: `pending_approval -> open`, links `posting.approval_id`.
    - On `rejected` / `changes_requested`: reverts `job` and targeted `pending_approval`
      postings back to `draft`.
    - On `resubmitted`: moves `draft -> pending_approval` for `job` and targeted postings.
    """
    from app.models.recruitment import Job, JobPosting

    payload = approval.payload or {}
    raw_job_id = payload.get("job_id")
    raw_posting_ids = payload.get("posting_ids") or []
    if not raw_job_id or not isinstance(raw_posting_ids, list) or not raw_posting_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid job.publish payload: job_id and non-empty posting_ids are required.",
        )

    try:
        job_uuid = UUID(str(raw_job_id))
        unique_posting_uuids: list[UUID] = list(
            dict.fromkeys(UUID(str(pid)) for pid in raw_posting_ids)
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid job.publish payload: job_id and posting_ids must be valid UUIDs.",
        ) from exc

    if decision == "resubmitted" and original_payload is not None:
        orig_job_id = str(original_payload.get("job_id") or "")
        if orig_job_id and orig_job_id != str(job_uuid):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "JOB_ID_IMMUTABLE: Cannot change job_id when resubmitting a "
                    "job.publish approval."
                ),
            )

    job = (
        await db.execute(
            select(Job)
            .where(
                Job.tenant_id == approval.tenant_id,
                Job.id == job_uuid,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Target job '{job_uuid}' not found for job.publish approval.",
        )

    postings = list(
        (
            await db.execute(
                select(JobPosting)
                .where(
                    JobPosting.tenant_id == approval.tenant_id,
                    JobPosting.job_id == job.id,
                    JobPosting.id.in_(unique_posting_uuids),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if len(postings) != len(unique_posting_uuids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more target job postings were not found for this job.",
        )

    payload_channels = {str(ch).strip().lower() for ch in (payload.get("channels") or [])}
    posting_channels = {p.channel for p in postings}
    if payload_channels != posting_channels:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "CHANNELS_POSTINGS_MISMATCH: payload channels must exactly match "
                "the channels of the targeted job postings."
            ),
        )

    now = datetime.now(UTC)
    actor_uuid = UUID(str(actor_id))
    has_unacked_warnings = (
        len(job.discrimination_warnings or []) > 0 and job.discrimination_acknowledged_at is None
    )

    if decision == "approved":
        if job.status != "pending_approval":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot approve job.publish while job status is '{job.status}'. "
                    "Expected 'pending_approval'."
                ),
            )
        if has_unacked_warnings:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "DISCRIMINATION_ACK_REQUIRED: All discrimination warnings must be "
                    "acknowledged before publishing this job."
                ),
            )

        job.status = "open"
        job.updated_at = now
        for posting in postings:
            posting.approval_id = approval.id
            posting.updated_at = now

        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=actor_uuid,
            action="job.publish_approved",
            target_type="job",
            target_id=str(job.id),
            details={
                "approval_id": str(approval.id),
                "posting_ids": [str(p.id) for p in postings],
                "channels": sorted(p.channel for p in postings),
                "warning_count": len(job.discrimination_warnings or []),
            },
        )
    elif decision in ("rejected", "changes_requested"):
        if job.status == "pending_approval":
            job.status = "draft"
            job.updated_at = now
        for posting in postings:
            if posting.status == "pending_approval":
                posting.status = "draft"
                posting.updated_at = now

        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=actor_uuid,
            action="job.publish_returned_to_draft",
            target_type="job",
            target_id=str(job.id),
            details={
                "approval_id": str(approval.id),
                "decision": decision,
                "posting_ids": [str(p.id) for p in postings],
            },
        )
    elif decision == "resubmitted":
        if job.status != "draft":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot resubmit job.publish while job status is '{job.status}'. "
                    "Expected 'draft'."
                ),
            )
        if has_unacked_warnings:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "DISCRIMINATION_ACK_REQUIRED: All discrimination warnings must be "
                    "acknowledged before resubmitting for publish."
                ),
            )
        for posting in postings:
            if posting.status not in ("draft", "pending_approval"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot resubmit posting '{posting.id}' with status '{posting.status}'."
                    ),
                )
            posting.status = "pending_approval"
            posting.approval_id = approval.id
            posting.updated_at = now

        job.status = "pending_approval"
        job.updated_at = now

        await write_audit(
            session=db,
            tenant_id=approval.tenant_id,
            actor_id=actor_uuid,
            action="job.publish_resubmitted",
            target_type="job",
            target_id=str(job.id),
            details={
                "approval_id": str(approval.id),
                "posting_ids": [str(p.id) for p in postings],
                "channels": sorted(p.channel for p in postings),
                "warning_count": len(job.discrimination_warnings or []),
            },
        )
