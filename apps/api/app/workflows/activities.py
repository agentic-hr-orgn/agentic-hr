"""
Temporal Activities for Agentic HR Core.
Encapsulates durable execution tasks using fake integration adapters (Gmail, Calendar, Drive, Sheets).
Enforces ADR 006: strictly zero real external API calls under USE_FAKE_INTEGRATIONS=true.
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.config import settings
from app.core.dev_identities import (
    get_employee_email,
    get_owner_email,
    get_recruiter_email,
    get_role_email,
)
from app.core.timezones import to_karachi
from app.db.session import AsyncSessionLocal
from app.integrations.base import (
    EmailMessage,
    GmailDeliveryError,
    GmailPermanentDeliveryError,
)
from app.integrations.factory import get_email_service
from app.models.approval import Approval
from app.models.membership import Membership
from app.models.role import Role
from app.models.sheets import TenantSpreadsheet
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.models.user import User
from app.services.audit_service import write_audit
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorOutcomeUnknownError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    CredentialNotFoundError,
    ReadOnlyConnectorError,
)
from app.services.document_expiry_service import DocumentExpiryService
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.services.leave_accrual_service import (
    resolve_carry_forward_years_for_tenant,
    run_scheduled_monthly_accrual,
    run_year_end_carry_forward,
)
from app.services.leave_service import LeaveService
from app.services.notification_service import NotificationService
from app.services.policy_chunker import ChunkSizeError
from app.services.policy_ingestion_service import (
    PolicyDocumentNotFoundError,
    PolicyIngestionService,
)
from app.services.policy_parser import PolicyParseError
from app.services.sheets_sync_service import (
    NoSpreadsheetRegisteredError,
    SheetsSyncService,
)
from app.services.storage_helper import StorageIntegrityError
from app.services.ticket_service import TicketService

# Isolated synthetic namespace UUID for legacy Stage 1/2 fake-only demo activities.
_LEGACY_STAGE1_DEMO_TENANT_ID = uuid.uuid5(
    uuid.NAMESPACE_DNS, "stage1-legacy-demo.acme-tech.example"
)


def _require_fake_integrations(activity_name: str) -> None:
    """
    Fail-closed guard preventing direct Stage 1/2 activity adapters from bypassing
    execute_connector_call when USE_FAKE_INTEGRATIONS=false.
    Stage 4+ workflows must route live dispatches through EmailDeliveryService /
    CalendarSchedulingService with tenant-scoped sessions.
    """
    if not settings.USE_FAKE_INTEGRATIONS:
        raise ApplicationError(
            f"Activity '{activity_name}' cannot call raw integration clients when "
            "USE_FAKE_INTEGRATIONS=false; it must route through EmailDeliveryService / "
            "CalendarSchedulingService (execute_connector_call).",
            non_retryable=True,
        )


@activity.defn
async def notify_changes_requested_activity(
    approval_id: str,
    requester_email: str,
    instructions: str | None,
) -> dict[str, Any]:
    """
    Sends simulated email notification informing the requester that corrections are required.
    Routes strictly through FakeGmailService.
    """
    _require_fake_integrations("notify_changes_requested_activity")
    activity.logger.info(f"Executing notify_changes_requested_activity for approval {approval_id}")
    email_service = get_email_service(_LEGACY_STAGE1_DEMO_TENANT_ID)

    message = EmailMessage(
        to_email=requester_email,
        subject=f"Corrections Required: Approval Request #{approval_id[:8]}",
        body_text=(
            f"Dear Requester,\n\n"
            f"Your approval request #{approval_id} has been returned for corrections.\n\n"
            f"Reviewer Instructions:\n{instructions or 'No specific instructions provided.'}\n\n"
            f"Please visit the Agentic HR correction page to update and resubmit your draft.\n\n"
            f"Best regards,\nAgentic HR Workforce Governance"
        ),
        sender_email=get_recruiter_email(),
    )
    return await email_service.send_email(message)


@activity.defn
async def notify_approval_decision_activity(
    approval_id: str,
    decision: str,
    reason: str | None,
) -> dict[str, Any]:
    """
    Dispatches terminal decision notification (Approved or Rejected) to relevant parties.
    Routes strictly through FakeGmailService.
    """
    _require_fake_integrations("notify_approval_decision_activity")
    activity.logger.info(
        f"Executing notify_approval_decision_activity for approval {approval_id}: {decision}"
    )
    email_service = get_email_service(_LEGACY_STAGE1_DEMO_TENANT_ID)

    message = EmailMessage(
        to_email=get_employee_email(),
        subject=f"Approval Request #{approval_id[:8]} - Decision: {decision.upper()}",
        body_text=(
            f"Your approval request #{approval_id} has reached a terminal decision: {decision.upper()}.\n\n"
            f"Details / Remarks: {reason or 'None'}\n\n"
            f"Best regards,\nAgentic HR Workforce Governance"
        ),
        sender_email=get_owner_email(),
    )
    return await email_service.send_email(message)


@activity.defn
async def notify_resubmitted_activity(
    approval_id: str,
    revision: int,
    approver_role: str,
) -> dict[str, Any]:
    """
    Notifies the assigned approver role that a corrected draft has been resubmitted (Round N).
    Routes strictly through FakeGmailService.
    """
    _require_fake_integrations("notify_resubmitted_activity")
    activity.logger.info(
        f"Executing notify_resubmitted_activity for approval {approval_id} (rev {revision}, role {approver_role})"
    )
    email_service = get_email_service(_LEGACY_STAGE1_DEMO_TENANT_ID)

    message = EmailMessage(
        to_email=get_role_email(approver_role),
        subject=f"Corrected Approval Request #{approval_id[:8]} Ready for Review (Round {revision})",
        body_text=(
            f"Approval request #{approval_id} has been updated and resubmitted by the requester.\n\n"
            f"Revision Round: {revision}\n"
            f"Assigned Approver Role: {approver_role}\n\n"
            f"Please review the updated submission in your Approvals Inbox.\n\n"
            f"Best regards,\nAgentic HR Automated Dispatcher"
        ),
        sender_email=get_recruiter_email(),
    )
    return await email_service.send_email(message)


# ==============================================================================
# Phase 7: Authoritative Approval Verification Activities
# ==============================================================================


@activity.defn
async def verify_approval_record_activity(
    approval_id: str,
    expected_decision: str,
    decided_by: str,
    tenant_id: str,
) -> dict[str, Any]:
    """
    Validates a human approval decision against the authoritative PostgreSQL database.
    Enforces ADR 002, ADR 003, Stage 2 Phase 7, and P3-29:
    1. Validates `tenant_id` as a non-blank UUID string BEFORE opening any DB session.
    2. Connects to PostgreSQL via AsyncSessionLocal.
    3. Unconditionally sets transaction-local `app.tenant_id` for RLS validation.
    4. Fetches the Approval record by ID.
    5. Validates record existence, tenant_id, status, and decided_by.
    6. Raises ApplicationError(..., non_retryable=True) if verification fails.
    """
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ApplicationError(
            "INVALID_TENANT: tenant_id is required for approval verification",
            non_retryable=True,
        )
    try:
        expected_tenant_uuid = UUID(tenant_id.strip())
    except ValueError as exc:
        raise ApplicationError(
            f"INVALID_TENANT: malformed tenant_id UUID -- {tenant_id}",
            non_retryable=True,
        ) from exc

    activity.logger.info(
        f"Verifying approval {approval_id} in database (expected: {expected_decision}, decided_by: {decided_by})"
    )
    try:
        approval_uuid = UUID(str(approval_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid approval_id UUID: {approval_id}",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(expected_tenant_uuid))

        stmt = select(Approval).where(Approval.id == approval_uuid)
        result = await session.execute(stmt)
        record = result.scalar_one_or_none()

        if record is None:
            raise ApplicationError(
                f"Approval record '{approval_id}' not found in database or inaccessible under tenant context",
                non_retryable=True,
            )

        if record.tenant_id != expected_tenant_uuid:
            raise ApplicationError(
                f"Tenant mismatch for approval '{approval_id}': record tenant is '{record.tenant_id}', expected '{expected_tenant_uuid}'",
                non_retryable=True,
            )

        if record.status.lower() != expected_decision.lower():
            raise ApplicationError(
                f"Database status mismatch for approval '{approval_id}': record status is '{record.status}', expected '{expected_decision}'",
                non_retryable=True,
            )

        if record.decided_by is None or str(record.decided_by) != decided_by:
            raise ApplicationError(
                f"Database decided_by mismatch for approval '{approval_id}': record decided_by is '{record.decided_by}', expected '{decided_by}'",
                non_retryable=True,
            )

        activity.logger.info(
            f"Successfully verified approval {approval_id} in database: status={record.status}, decided_by={record.decided_by}"
        )
        return {
            "verified": True,
            "approval_id": str(record.id),
            "status": record.status,
            "decided_by": str(record.decided_by),
            "decision_reason": record.decision_reason,
            "current_revision": record.current_revision,
            "tenant_id": str(record.tenant_id),
        }


@activity.defn
async def get_approval_decision_activity(
    approval_id: str,
    tenant_id: str | None = None,
) -> dict[str, Any] | None:
    """
    Polls the authoritative PostgreSQL database to reconcile an approval decision
    if a Temporal signal was dropped due to a transient network or server outage.
    Returns decision metadata if the approval is already in a terminal/decided state
    ('approved' or 'rejected'), or None if still pending.
    """
    try:
        approval_uuid = UUID(approval_id)
    except ValueError:
        return None

    async with AsyncSessionLocal() as session:
        if tenant_id:
            await set_tenant_context(session, str(UUID(str(tenant_id).strip())))

        stmt = select(Approval).where(Approval.id == approval_uuid)
        result = await session.execute(stmt)
        record = result.scalar_one_or_none()
        if record is None:
            return None

        status_lower = record.status.lower()
        if status_lower in ("approved", "rejected") and record.decided_by is not None:
            return {
                "approval_id": str(record.id),
                "action": status_lower,
                "decided_by": str(record.decided_by),
                "tenant_id": str(record.tenant_id),
                "reason": record.decision_reason,
            }
        return None


# ==============================================================================
# Stage 4 Prompt 5: Tenant-Scoped Email Dispatch & Document Expiry Activities
# (Closes Pass 2 B2 handoff for Stage 4+ workflows)
# ==============================================================================


@dataclass
class TenantEmailRequest:
    """Tenant-scoped outbound email payload routed through EmailDeliveryService."""

    tenant_id: str
    to_email: str
    template_name: str
    template_variables: dict[str, Any]
    idempotency_key: str
    actor_id: str | None = None


@dataclass
class TenantExpiryScanRequest:
    """Tenant-scoped document expiry scan parameters."""

    tenant_id: str
    reference_date_iso: str | None = None
    send_emails: bool = True


@activity.defn
async def send_tenant_email_activity(req: TenantEmailRequest) -> dict[str, Any]:
    """
    Sends a tenant-scoped outbound email via `EmailDeliveryService.send_email()`
    (enforcing `execute_connector_call`, RLS, read-only mode, rate limits, and
    IdempotencyGate for onboarding invitations and expiry alerts).
    """
    try:
        t_id = UUID(str(req.tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid tenant_id UUID for send_tenant_email_activity: {req.tenant_id}",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        try:
            result = await EmailDeliveryService.send_email(
                session=session,
                tenant_id=t_id,
                to_email=req.to_email,
                template_name=req.template_name,
                template_variables=req.template_variables,
                idempotency_key=req.idempotency_key,
                actor_id=req.actor_id,
            )
            await session.commit()
            return result
        except ConnectorAuthExpiredError as exc:
            await session.commit()
            return {"status": "skipped", "reason": "auth_expired", "detail": str(exc)}
        except ConnectorRateLimitError as exc:
            await session.rollback()
            retry_seconds = max(1, int(getattr(exc, "retry_after", 1)))
            raise ApplicationError(
                f"Rate limited sending tenant email -- {exc}",
                type="ConnectorRateLimitError",
                non_retryable=False,
                next_retry_delay=timedelta(seconds=retry_seconds),
            ) from exc
        except ConnectorOutcomeUnknownError as exc:
            await session.commit()
            return {"status": "unknown_outcome", "detail": str(exc)}
        except ConnectorServiceUnavailableError as exc:
            await session.rollback()
            raise ApplicationError(
                f"Transient service unavailable sending tenant email -- {exc}",
                type="ConnectorServiceUnavailableError",
                non_retryable=False,
                next_retry_delay=None,
            ) from exc
        except GmailPermanentDeliveryError as exc:
            await session.commit()
            return {"status": "skipped", "reason": "permanent_delivery_error", "detail": str(exc)}
        except GmailDeliveryError as exc:
            await session.commit()
            return {"status": "skipped", "reason": "delivery_error", "detail": str(exc)}
        except RecipientBlockedError as exc:
            await session.rollback()
            return {"status": "skipped", "reason": "recipient_blocked", "detail": str(exc)}
        except (ReadOnlyConnectorError, CredentialNotFoundError) as exc:
            await session.rollback()
            return {"status": "skipped", "reason": type(exc).__name__, "detail": str(exc)}


@dataclass
class TenantPageRequest:
    """Keyset pagination request for active tenant discovery (P2-17)."""

    limit: int = 200
    after_tenant_id: str | None = None


@dataclass
class TenantPageResponse:
    """Keyset pagination response carrying discovered tenant IDs and next cursor."""

    tenant_ids: list[str]
    next_after: str | None = None


# DEPRECATED: Retained for Stage 4/6 compatibility imports; removed from worker PRODUCTION_ACTIVITIES.
@activity.defn
async def list_active_tenant_ids_activity(limit: int | None = None) -> list[str]:
    """
    Deprecated compatibility activity wrapping keyset-paginated `public.active_tenant_ids_page`.
    Production fan-out workflows MUST use `list_active_tenant_ids_page_activity`.
    """
    async with AsyncSessionLocal() as session:
        tenant_ids = await DocumentExpiryService.list_active_tenant_ids(session, limit=limit)
        return [str(tid) for tid in tenant_ids]


@activity.defn
async def list_active_tenant_ids_page_activity(req: TenantPageRequest) -> TenantPageResponse:
    """
    Keyset-paginated discovery of active, non-suspended tenant UUIDs via the narrow
    SECURITY DEFINER function `public.active_tenant_ids_page(integer, uuid)`.
    """
    after_uuid: UUID | None = None
    if req.after_tenant_id is not None and str(req.after_tenant_id).strip():
        try:
            after_uuid = UUID(str(req.after_tenant_id).strip())
        except ValueError as exc:
            raise ApplicationError(
                f"INVALID_TENANT: malformed after_tenant_id cursor -- {req.after_tenant_id}",
                type="INVALID_TENANT",
                non_retryable=True,
            ) from exc

    async with AsyncSessionLocal() as session:
        tenant_ids, next_after = await DocumentExpiryService.list_active_tenant_ids_page(
            session,
            limit=req.limit,
            after=after_uuid,
        )
        return TenantPageResponse(
            tenant_ids=[str(tid) for tid in tenant_ids],
            next_after=str(next_after) if next_after is not None else None,
        )


@activity.defn
async def scan_tenant_expiring_documents_activity(
    req: TenantExpiryScanRequest,
) -> dict[str, Any]:
    """
    Scans a single tenant for documents expiring in 30, 7, or 1 days (PKT),
    persists deduped in-app notifications, and dispatches idempotent Gmail alerts.
    """
    try:
        t_id = UUID(str(req.tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid tenant_id UUID for scan_tenant_expiring_documents_activity: {req.tenant_id}",
            non_retryable=True,
        ) from exc

    ref_date: date | None = None
    if req.reference_date_iso:
        try:
            ref_date = date.fromisoformat(req.reference_date_iso)
        except ValueError as exc:
            raise ApplicationError(
                f"Invalid reference_date_iso '{req.reference_date_iso}'",
                non_retryable=True,
            ) from exc

    async with AsyncSessionLocal() as session:
        summary = await DocumentExpiryService.scan_expiring_documents_for_tenant(
            session=session,
            tenant_id=t_id,
            reference_date_pkt=ref_date,
            send_emails=req.send_emails,
        )
        return summary.model_dump(mode="json")


# ==============================================================================
# Stage 5 Prompt 3: Tenant-Scoped Policy Ingestion Activities
# ==============================================================================


@dataclass
class PolicyIngestionStepRequest:
    """Tenant-scoped request for a single PolicyIngestionWorkflow activity step."""

    tenant_id: str
    document_id: str


@dataclass
class PolicyIngestionFailRequest:
    """Tenant-scoped failure recording payload for PolicyIngestionWorkflow."""

    tenant_id: str
    document_id: str
    error_message: str


def _parse_policy_activity_uuids(req: PolicyIngestionStepRequest) -> tuple[UUID, UUID]:
    try:
        t_id = UUID(str(req.tenant_id).strip())
        d_id = UUID(str(req.document_id).strip())
        return t_id, d_id
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid tenant_id or document_id UUID: ({req.tenant_id}, {req.document_id})",
            non_retryable=True,
        ) from exc


def get_policy_ingestion_activity_timeouts() -> dict[str, timedelta]:
    """Derives Temporal `start_to_close_timeout` durations from runtime settings."""
    parse_seconds = max(60, int(settings.POLICY_PARSE_TIMEOUT_SECONDS) + 60)
    gateway_budget = int(
        float(settings.MODEL_GATEWAY_TIMEOUT_SECONDS)
        * (int(settings.MODEL_GATEWAY_MAX_RETRIES) + 1)
        * 4
    )
    embed_seconds = max(120, gateway_budget + 60)
    return {
        "parse": timedelta(seconds=parse_seconds),
        "chunk": timedelta(seconds=120),
        "embed": timedelta(seconds=embed_seconds),
        "finalize": timedelta(seconds=60),
        "fail": timedelta(seconds=30),
    }


def _raise_if_non_retryable_ingestion_error(exc: Exception) -> None:
    if isinstance(
        exc,
        (PolicyParseError, ChunkSizeError, StorageIntegrityError, PolicyDocumentNotFoundError),
    ):
        raw = f"{type(exc).__name__}: {exc}"
        cleaned = " ".join("".join(ch if (32 <= ord(ch) < 127) else " " for ch in raw).split())
        raise ApplicationError(
            cleaned[:300],
            type=type(exc).__name__,
            non_retryable=True,
        ) from exc


@activity.defn
async def parse_policy_document_activity(req: PolicyIngestionStepRequest) -> dict[str, Any]:
    """Step 1 Activity: Parses stored policy file in isolated worker and persists pages."""
    t_id, d_id = _parse_policy_activity_uuids(req)
    async with AsyncSessionLocal() as session:
        try:
            result = await PolicyIngestionService.parse_and_store_pages(
                session,
                tenant_id=t_id,
                document_id=d_id,
            )
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            _raise_if_non_retryable_ingestion_error(exc)
            raise


@activity.defn
async def chunk_policy_document_activity(req: PolicyIngestionStepRequest) -> dict[str, Any]:
    """Step 2 Activity: Runs clause-aware chunker off-loop and indexes `policy_chunks`."""
    t_id, d_id = _parse_policy_activity_uuids(req)
    async with AsyncSessionLocal() as session:
        try:
            result = await PolicyIngestionService.chunk_and_index_lexical(
                session,
                tenant_id=t_id,
                document_id=d_id,
            )
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            _raise_if_non_retryable_ingestion_error(exc)
            raise


@activity.defn
async def embed_policy_chunks_activity(req: PolicyIngestionStepRequest) -> dict[str, Any]:
    """
    Step 3 Activity: Splits read-only plan, off-DB embedding computation, and atomic persist
    across independent short DB sessions so no transaction is held open during `embed_texts`.
    """
    t_id, d_id = _parse_policy_activity_uuids(req)
    async with AsyncSessionLocal() as read_session:
        try:
            plan = await PolicyIngestionService.plan_chunk_embeddings(
                read_session,
                tenant_id=t_id,
                document_id=d_id,
            )
        except Exception as exc:
            await read_session.rollback()
            _raise_if_non_retryable_ingestion_error(exc)
            raise

    try:
        computed_vectors = await PolicyIngestionService.compute_embeddings(plan)
    except Exception as exc:
        _raise_if_non_retryable_ingestion_error(exc)
        raise

    async with AsyncSessionLocal() as write_session:
        try:
            result = await PolicyIngestionService.persist_chunk_embeddings(
                write_session,
                tenant_id=t_id,
                document_id=d_id,
                plan=plan,
                computed_vectors=computed_vectors,
            )
            await write_session.commit()
            return result
        except Exception as exc:
            await write_session.rollback()
            _raise_if_non_retryable_ingestion_error(exc)
            raise


@activity.defn
async def finalize_policy_ingestion_activity(req: PolicyIngestionStepRequest) -> dict[str, Any]:
    """Step 4 Activity: Finalizes `ingestion_status` (`indexed` or `needs_review`)."""
    t_id, d_id = _parse_policy_activity_uuids(req)
    async with AsyncSessionLocal() as session:
        try:
            result = await PolicyIngestionService.finalize_ingestion(
                session,
                tenant_id=t_id,
                document_id=d_id,
            )
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            _raise_if_non_retryable_ingestion_error(exc)
            raise


@activity.defn
async def mark_policy_ingestion_failed_activity(
    req: PolicyIngestionFailRequest,
) -> dict[str, Any]:
    """Failure compensation Activity: Marks `ingestion_status='failed'` with audit log."""
    try:
        t_id = UUID(str(req.tenant_id).strip())
        d_id = UUID(str(req.document_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid tenant_id or document_id UUID: ({req.tenant_id}, {req.document_id})",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        result = await PolicyIngestionService.mark_ingestion_failed(
            session,
            tenant_id=t_id,
            document_id=d_id,
            error_message=req.error_message,
        )
        await session.commit()
        return result


# ==============================================================================
# Stage 6 Prompt 2: Tenant-Scoped Leave Accrual & Carry-Forward Activities
# ==============================================================================


@dataclass
class TenantMonthlyAccrualRequest:
    """Tenant-scoped monthly leave accrual parameters."""

    tenant_id: str
    year_month: str | None = None
    scheduled_at_iso: str | None = None
    catchup_months: int | None = None
    actor_id: str | None = None


@dataclass
class TenantCarryForwardRequest:
    """Tenant-scoped year-end leave carry-forward parameters."""

    tenant_id: str
    from_year: int | None = None
    to_year: int | None = None
    scheduled_at_iso: str | None = None
    actor_id: str | None = None


@activity.defn
async def run_tenant_monthly_accrual_activity(
    req: TenantMonthlyAccrualRequest,
) -> dict[str, Any]:
    """Executes idempotent timezone-aware monthly leave accrual (+ same-year catch-up) under RLS."""
    try:
        t_id = UUID(str(req.tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"INVALID_TENANT: invalid tenant_id UUID for run_tenant_monthly_accrual_activity -- {req.tenant_id}",
            type="INVALID_TENANT",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        summary = await run_scheduled_monthly_accrual(
            session,
            tenant_id=t_id,
            year_month=req.year_month,
            scheduled_at_utc=req.scheduled_at_iso,
            catchup_months=req.catchup_months,
            actor_id=req.actor_id,
        )
        await session.commit()
        return summary


@activity.defn
async def run_tenant_carry_forward_activity(
    req: TenantCarryForwardRequest,
) -> dict[str, Any]:
    """Executes idempotent timezone-aware year-end carry-forward under Forced RLS."""
    try:
        t_id = UUID(str(req.tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"INVALID_TENANT: invalid tenant_id UUID for run_tenant_carry_forward_activity -- {req.tenant_id}",
            type="INVALID_TENANT",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        from_year, to_year, tenant_tz = await resolve_carry_forward_years_for_tenant(
            session,
            tenant_id=t_id,
            from_year=req.from_year,
            to_year=req.to_year,
            scheduled_at_utc=req.scheduled_at_iso,
        )
        summary = await run_year_end_carry_forward(
            session,
            tenant_id=t_id,
            from_year=from_year,
            to_year=to_year,
            actor_id=req.actor_id,
        )
        summary["timezone"] = tenant_tz
        await session.commit()
        return summary


# ==============================================================================
# Stage 6 Prompt 3: Durable Leave Request Lifecycle Activities
# ==============================================================================


@dataclass
class LeaveWorkflowActivityRequest:
    """Tenant-scoped identifier payload for leave request workflow activities."""

    tenant_id: str
    leave_request_id: str
    reminder_kind: str = "24h"


@dataclass
class LeaveDecisionActivityRequest:
    """Tenant-scoped terminal decision payload for leave request workflow activities."""

    tenant_id: str
    leave_request_id: str
    target_status: str
    actor_id: str | None = None
    note: str | None = None


@dataclass
class LeaveCompensationActivityRequest:
    """Tenant-scoped compensation payload for failed negative terminal leave outcomes."""

    tenant_id: str
    leave_request_id: str
    target_status: str
    actor_id: str | None = None
    note: str | None = None


@dataclass
class LeaveWorkflowFailureAlertRequest:
    """IDs-only failure alert payload emitted when a terminal leave activity fails."""

    tenant_id: str
    leave_request_id: str
    intended_status: str
    failed_activity: str
    error_type: str
    compensated: bool = False


@dataclass
class TenantLeaveSweepRequest:
    """Tenant-scoped stuck-leave sweeper request."""

    tenant_id: str
    default_expiry_hours: float = 72.0


def _parse_leave_uuids(tenant_id: str, leave_request_id: str) -> tuple[UUID, UUID]:
    try:
        return UUID(str(tenant_id).strip()), UUID(str(leave_request_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"INVALID_TENANT: invalid UUID in leave workflow activity -- ({tenant_id}, {leave_request_id})",
            type="INVALID_TENANT",
            non_retryable=True,
        ) from exc


def _coerce_negative_target_status(raw: str) -> Literal["rejected", "cancelled", "expired"]:
    if raw == "rejected":
        return "rejected"
    if raw == "expired":
        return "expired"
    return "cancelled"


@activity.defn
async def notify_leave_requested_activity(
    req: LeaveWorkflowActivityRequest,
) -> dict[str, Any]:
    """Notifies the assigned manager in-app and via Gmail when a leave request is submitted."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.notify_leave_requested(session, tenant_id=t_id, request_id=r_id)


@activity.defn
async def send_leave_reminder_activity(
    req: LeaveWorkflowActivityRequest,
) -> dict[str, Any]:
    """
    Sends a reminder notification & Gmail to the manager if still pending using
    deterministic idempotency key `leave-reminder:{leave_request_id}:{reminder_kind}`.
    Retries only on known-not-sent transient errors; never retries `unknown_outcome`.
    """
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        try:
            return await LeaveService.send_leave_reminder(
                session,
                tenant_id=t_id,
                request_id=r_id,
                reminder_kind=req.reminder_kind,
            )
        except ConnectorRateLimitError as exc:
            retry_seconds = max(1, int(getattr(exc, "retry_after", 1)))
            raise ApplicationError(
                f"Rate limited sending leave reminder -- {exc}",
                type="ConnectorRateLimitError",
                non_retryable=False,
                next_retry_delay=timedelta(seconds=retry_seconds),
            ) from exc
        except ConnectorServiceUnavailableError as exc:
            raise ApplicationError(
                f"Transient service unavailable sending leave reminder -- {exc}",
                type="ConnectorServiceUnavailableError",
                non_retryable=False,
            ) from exc


@activity.defn
async def escalate_leave_request_activity(
    req: LeaveWorkflowActivityRequest,
) -> dict[str, Any]:
    """Escalates a pending leave request to `work_week.backup_approver_user_id` at 48h."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.escalate_leave_request(session, tenant_id=t_id, request_id=r_id)


@activity.defn
async def expire_leave_request_activity(
    req: LeaveWorkflowActivityRequest,
) -> dict[str, Any]:
    """Expires a pending leave request at 72h and releases its reserved balance."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.release_leave_reservation(
            session,
            tenant_id=t_id,
            request_id=r_id,
            target_status="expired",
            actor_id=None,
            note="Automatically expired after approval timeout.",
        )


@activity.defn
async def release_leave_reservation_activity(
    req: LeaveDecisionActivityRequest,
) -> dict[str, Any]:
    """Idempotently releases reserved leave days for rejected or cancelled requests."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    target = _coerce_negative_target_status(req.target_status)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.release_leave_reservation(
            session,
            tenant_id=t_id,
            request_id=r_id,
            target_status=target,
            actor_id=req.actor_id,
            note=req.note,
        )


@activity.defn
async def approve_leave_request_activity(
    req: LeaveDecisionActivityRequest,
) -> dict[str, Any]:
    """Single idempotent leave approval activity (balance deduct, attendance, outbox, Sheets, Calendar, email)."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.approve_leave_request(
            session,
            tenant_id=t_id,
            request_id=r_id,
            decided_by=req.actor_id,
            decision_note=req.note,
        )


@activity.defn
async def release_leave_reservation_compensation_activity(
    req: LeaveCompensationActivityRequest,
) -> dict[str, Any]:
    """Pure-DB idempotent reservation release for failed negative leave workflow outcomes."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    target = _coerce_negative_target_status(req.target_status)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.compensate_leave_reservation_db_only(
            session,
            tenant_id=t_id,
            request_id=r_id,
            target_status=target,
            actor_id=req.actor_id,
            note=req.note,
        )


@activity.defn
async def alert_leave_workflow_failure_activity(
    req: LeaveWorkflowFailureAlertRequest,
) -> dict[str, Any]:
    """Writes IDs-only `leave.workflow_failed` audit and Owner/HR Head critical notifications."""
    t_id, r_id = _parse_leave_uuids(req.tenant_id, req.leave_request_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await LeaveService.alert_workflow_failure(
            session,
            tenant_id=t_id,
            request_id=r_id,
            intended_status=req.intended_status,
            failed_activity=req.failed_activity,
            error_type=req.error_type,
            compensated=req.compensated,
        )


@activity.defn
async def sweep_tenant_stuck_leaves_activity(
    req: TenantLeaveSweepRequest,
) -> dict[str, Any]:
    """Sweeps overdue/missing/drifted pending leave requests for a single active tenant."""
    try:
        t_id = UUID(str(req.tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"INVALID_TENANT: invalid tenant_id UUID for sweep_tenant_stuck_leaves_activity -- {req.tenant_id}",
            type="INVALID_TENANT",
            non_retryable=True,
        ) from exc

    async with AsyncSessionLocal() as session:
        return await LeaveService.sweep_stuck_requests(
            session,
            tenant_id=t_id,
            default_expiry_hours=req.default_expiry_hours,
        )


# ==============================================================================
# Stage 7 Prompt 2: Helpdesk Ticket SLA Reminder & Breach Escalation Activities
# ==============================================================================


@dataclass
class TicketSLAActivityRequest:
    """Tenant-scoped identifier payload for `TicketSLAWorkflow` activities."""

    tenant_id: str
    ticket_id: str


def _parse_ticket_uuids(tenant_id: str, ticket_id: str) -> tuple[UUID, UUID]:
    try:
        return UUID(str(tenant_id).strip()), UUID(str(ticket_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid UUID in ticket SLA activity: ({tenant_id}, {ticket_id})",
            non_retryable=True,
        ) from exc


@activity.defn
async def send_ticket_sla_reminder_activity(
    req: TicketSLAActivityRequest,
) -> dict[str, Any]:
    """Sends pre-breach reminder notification + email to assigned ticket handler."""
    t_id, tk_id = _parse_ticket_uuids(req.tenant_id, req.ticket_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await TicketService.send_sla_reminder(session, tenant_id=t_id, ticket_id=tk_id)


@activity.defn
async def escalate_ticket_sla_breach_activity(
    req: TicketSLAActivityRequest,
) -> dict[str, Any]:
    """Escalates an unresolved breached ticket to HR Head / Owner and records outbox + email."""
    t_id, tk_id = _parse_ticket_uuids(req.tenant_id, req.ticket_id)
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        return await TicketService.escalate_sla_breach(session, tenant_id=t_id, ticket_id=tk_id)


# ==============================================================================
# Sprint 2 Prompt 2.3: Google Sheets Fan-Out Discovery, Sync & Nightly Reconcile
# ==============================================================================


@dataclass
class SheetsTenantPageRequest:
    """Keyset pagination parameters for Sheets fan-out tenant discovery."""

    limit: int = 100
    after_tenant_id: str | None = None


@dataclass
class TenantSheetsSyncRequest:
    """Tenant-scoped Sheets sync queue drain parameters."""

    tenant_id: str
    batch_size: int = 100


@dataclass
class TenantSheetsReconcileRequest:
    """Tenant-scoped nightly Sheets drift reconciliation parameters."""

    tenant_id: str
    sheet_name: str = "Employees"


def _parse_sheets_tenant_uuid(tenant_id: str, activity_name: str) -> UUID:
    try:
        return UUID(str(tenant_id).strip())
    except ValueError as exc:
        raise ApplicationError(
            f"Invalid tenant_id UUID for {activity_name}: {tenant_id}",
            non_retryable=True,
        ) from exc


@activity.defn
async def discover_sheets_sync_due_tenants_activity(
    req: SheetsTenantPageRequest,
) -> list[str]:
    """Keyset-paginated discovery of active tenants with due `sheets_sync_queue` work."""
    after_uuid = UUID(req.after_tenant_id) if req.after_tenant_id else None
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("SELECT tenant_id FROM public.sheets_sync_due_tenant_ids(:p_limit, :p_after)"),
            {"p_limit": req.limit, "p_after": after_uuid},
        )
        return [str(row[0]) for row in result.all() if row[0] is not None]


@activity.defn
async def discover_sheets_reconcile_due_tenants_activity(
    req: SheetsTenantPageRequest,
) -> list[str]:
    """Keyset-paginated discovery of active tenants eligible for nightly Sheets reconcile."""
    after_uuid = UUID(req.after_tenant_id) if req.after_tenant_id else None
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text(
                "SELECT tenant_id FROM public.sheets_reconcile_due_tenant_ids(:p_limit, :p_after)"
            ),
            {"p_limit": req.limit, "p_after": after_uuid},
        )
        return [str(row[0]) for row in result.all() if row[0] is not None]


@activity.defn
async def process_tenant_sheets_queue_activity(
    req: TenantSheetsSyncRequest,
) -> dict[str, Any]:
    """Drains one batch of pending `sheets_sync_queue` work for a single tenant."""
    t_id = _parse_sheets_tenant_uuid(req.tenant_id, "process_tenant_sheets_queue_activity")
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        try:
            res = await SheetsSyncService.process_sync_queue(
                session=session,
                tenant_id=t_id,
                batch_size=req.batch_size,
                raise_on_rate_limit=True,
            )
            await session.commit()
            return res.model_dump(mode="json")
        except ConnectorRateLimitError as exc:
            await session.commit()
            retry_seconds = max(1, int(getattr(exc, "retry_after", 1)))
            raise ApplicationError(
                f"Rate limited processing tenant Sheets sync -- {exc}",
                type="ConnectorRateLimitError",
                non_retryable=False,
                next_retry_delay=timedelta(seconds=retry_seconds),
            ) from exc
        except ConnectorAuthExpiredError as exc:
            await session.commit()
            raise ApplicationError(
                f"Google OAuth expired during Sheets sync -- {exc}",
                type="ConnectorAuthExpiredError",
                non_retryable=True,
            ) from exc
        except (
            ReadOnlyConnectorError,
            CredentialNotFoundError,
            NoSpreadsheetRegisteredError,
        ) as exc:
            await session.rollback()
            return {"status": "skipped", "reason": type(exc).__name__, "detail": str(exc)}


async def _emit_sheets_reconcile_alert(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    registry_row_id: UUID | None,
    spreadsheet_id: str | None,
    drifts_detected: int,
    flagged_for_review_count: int,
    scan_truncated: bool,
    failed: bool,
    error_type: str | None = None,
) -> None:
    """
    Records an immutable `sheets.reconcile_alert` audit entry (IDs + counts only) and
    creates deduped `system` notifications for all active tenant Owners and HR Heads.
    """
    today_pkt = to_karachi(datetime.now(UTC)).date().isoformat()
    severity = "critical" if failed else "warning"
    if failed:
        title = "Google Sheets drift reconciliation failed"
        message = (
            f"Nightly Google Sheets reconciliation failed ({error_type or 'error'}) "
            f"for spreadsheet {spreadsheet_id or 'unregistered'}."
        )
        alert_kind = f"failed:{error_type or 'error'}"
    else:
        title = "Google Sheets drift reconciliation requires attention"
        message = (
            f"Nightly reconcile detected {drifts_detected} drift(s), "
            f"{flagged_for_review_count} flagged row(s), scan_truncated={scan_truncated}."
        )
        alert_kind = f"d{drifts_detected}-f{flagged_for_review_count}-t{int(scan_truncated)}"

    recipient_rows = (
        await session.execute(
            select(User.id, User.email)
            .join(Membership, Membership.user_id == User.id)
            .join(Role, Role.id == Membership.role_id)
            .where(
                Membership.tenant_id == tenant_id,
                Membership.status == "active",
                (Role.role_key == "owner") | (Membership.is_hr_head.is_(True)),
            )
            .order_by(User.id)
        )
    ).all()

    seen_users: set[UUID] = set()
    notified_user_ids: list[str] = []
    for uid, email in recipient_rows:
        if uid in seen_users:
            continue
        seen_users.add(uid)
        dedupe_key = f"sheets-reconcile-alert:{tenant_id}:{today_pkt}:{alert_kind}:u:{uid}"
        await NotificationService.create_deduped(
            session,
            tenant_id=tenant_id,
            recipient_user_id=uid,
            recipient_email=email.strip().lower() if email else None,
            category="system",
            severity=severity,
            title=title,
            message=message,
            entity_type="tenant_spreadsheet",
            entity_id=registry_row_id,
            dedupe_key=dedupe_key,
        )
        notified_user_ids.append(str(uid))

    await write_audit(
        session,
        action="sheets.reconcile_alert",
        target_type="tenant_spreadsheet",
        target_id=registry_row_id or tenant_id,
        details={
            "tenant_id": str(tenant_id),
            "spreadsheet_id": spreadsheet_id,
            "drifts_detected": drifts_detected,
            "flagged_for_review_count": flagged_for_review_count,
            "scan_truncated": scan_truncated,
            "failed": failed,
            "error_type": error_type,
            "notified_user_ids": notified_user_ids,
        },
        tenant_id=tenant_id,
    )
    await commit_and_reset_tenant(session, tenant_id)


@activity.defn
async def reconcile_tenant_sheets_activity(
    req: TenantSheetsReconcileRequest,
) -> dict[str, Any]:
    """
    Runs authoritative `pub_employees`-based drift reconciliation for one tenant and emits
    Owner/HR Head alerts + `sheets.reconcile_alert` audit rows on high drift, truncation,
    human-review flags, or failures.
    """
    t_id = _parse_sheets_tenant_uuid(req.tenant_id, "reconcile_tenant_sheets_activity")
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(t_id))
        reg_row = (
            await session.execute(
                select(TenantSpreadsheet).where(
                    TenantSpreadsheet.tenant_id == t_id,
                    TenantSpreadsheet.purpose == "employee_directory",
                    TenantSpreadsheet.status == "active",
                )
            )
        ).scalar_one_or_none()
        reg_id = reg_row.id if reg_row is not None else None
        reg_sheet_id = reg_row.spreadsheet_id if reg_row is not None else None

        try:
            res = await SheetsSyncService.reconcile_drift(
                session=session,
                tenant_id=t_id,
                sheet_name=req.sheet_name,
            )
            if res.drifts_detected > 20 or res.scan_truncated or res.flagged_for_review_count > 0:
                await _emit_sheets_reconcile_alert(
                    session,
                    tenant_id=t_id,
                    registry_row_id=reg_id,
                    spreadsheet_id=res.spreadsheet_id,
                    drifts_detected=res.drifts_detected,
                    flagged_for_review_count=res.flagged_for_review_count,
                    scan_truncated=res.scan_truncated,
                    failed=False,
                )
            await session.commit()
            return res.model_dump(mode="json")
        except ConnectorRateLimitError as exc:
            await session.rollback()
            retry_seconds = max(1, int(getattr(exc, "retry_after", 1)))
            raise ApplicationError(
                f"Rate limited during Sheets reconcile -- {exc}",
                type="ConnectorRateLimitError",
                non_retryable=False,
                next_retry_delay=timedelta(seconds=retry_seconds),
            ) from exc
        except ConnectorAuthExpiredError as exc:
            await session.commit()
            await set_tenant_context(session, str(t_id))
            await _emit_sheets_reconcile_alert(
                session,
                tenant_id=t_id,
                registry_row_id=reg_id,
                spreadsheet_id=reg_sheet_id,
                drifts_detected=0,
                flagged_for_review_count=0,
                scan_truncated=False,
                failed=True,
                error_type="ConnectorAuthExpiredError",
            )
            raise ApplicationError(
                f"Google OAuth expired during Sheets reconcile -- {exc}",
                type="ConnectorAuthExpiredError",
                non_retryable=True,
            ) from exc
        except (CredentialNotFoundError, NoSpreadsheetRegisteredError) as exc:
            await session.rollback()
            return {"status": "skipped", "reason": type(exc).__name__, "detail": str(exc)}
        except Exception as exc:
            await session.rollback()
            await set_tenant_context(session, str(t_id))
            await _emit_sheets_reconcile_alert(
                session,
                tenant_id=t_id,
                registry_row_id=reg_id,
                spreadsheet_id=reg_sheet_id,
                drifts_detected=0,
                flagged_for_review_count=0,
                scan_truncated=False,
                failed=True,
                error_type=type(exc).__name__,
            )
            raise


# -------------------------------------------------------------------------
# Stage 8 Prompt 8.3: Bulk CV Intake & DocuVerify Activities
# -------------------------------------------------------------------------
@dataclass
class CVSingleProcessRequest:
    """Activity payload for processing a single stored CV artifact."""

    tenant_id: str
    job_id: str
    batch_id: str
    filename: str
    storage_provider: str
    storage_key: str
    sha256_hex: str
    mime_type: str
    size_bytes: int
    actor_user_id: str | None = None
    source_posting_id: str | None = None
    source_channel: str | None = None


@dataclass
class CVBatchSheetsSyncRequest:
    """Activity payload for batched Recruitment Pipeline Sheets enqueueing."""

    tenant_id: str
    batch_id: str
    rows: list[dict[str, Any]]
    chunk_size: int = 50
    candidate_ids: list[str] = field(default_factory=list)


@activity.defn
async def process_single_cv_activity(req: CVSingleProcessRequest) -> dict[str, Any]:
    """Parses, extracts, validates, persists, and checks duplicates for one CV artifact."""
    from app.services.cv_ingestion_service import CVIngestionService

    return await CVIngestionService.process_single_cv_item(
        tenant_id=UUID(req.tenant_id),
        job_id=UUID(req.job_id),
        batch_id=UUID(req.batch_id),
        filename=req.filename,
        storage_provider=req.storage_provider,
        storage_key=req.storage_key,
        sha256_hex=req.sha256_hex,
        mime_type=req.mime_type,
        size_bytes=req.size_bytes,
        actor_user_id=UUID(req.actor_user_id) if req.actor_user_id else None,
        source_posting_id=UUID(req.source_posting_id) if req.source_posting_id else None,
        source_channel=req.source_channel,
        run_duplicate_check=False,
    )


@activity.defn
async def enqueue_cv_batch_sheets_sync_activity(
    req: CVBatchSheetsSyncRequest,
) -> dict[str, Any]:
    """Enqueues created Recruitment Pipeline application rows into Sheets sync queue."""
    from app.services.cv_batch_progress import finalize_batch_progress
    from app.services.cv_ingestion_service import CVIngestionService

    t_id = UUID(req.tenant_id)
    b_id = UUID(req.batch_id)
    if req.candidate_ids:
        await CVIngestionService.run_post_batch_duplicate_sweep(
            tenant_id=t_id,
            candidate_ids=[UUID(cid) for cid in req.candidate_ids],
        )
    enqueued = await CVIngestionService.enqueue_batch_sheets_sync(
        tenant_id=t_id,
        batch_id=b_id,
        rows=req.rows,
        chunk_size=req.chunk_size,
    )
    final_state = await finalize_batch_progress(tenant_id=t_id, batch_id=b_id)
    return {
        "enqueued": enqueued,
        "status": final_state.get("status", "completed") if final_state else "completed",
    }
