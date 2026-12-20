"""
Production Outbox Event Router and Domain Handlers for Agentic HR Core (P1-12, P2-10, P2-42).

Architectural Invariants:
- Never imports `app.integrations.factory` or raw Google/Fake clients directly; delegates
  exclusively through `CalendarSchedulingService` and `EmailDeliveryService` (`test_t5` safe).
- Every handler executes in a fresh tenant-scoped `AsyncSessionLocal` session strictly separate
  from `OutboxPublisherWorker`'s claim/outcome transactions (zero uncommitted domain writes or
  `SKIP LOCKED` locks held during external connector I/O).
- Unknown non-informational event types fail closed with `PermanentDeliveryError("no_handler")`.
- Terminal dead letters emit IDs-only `outbox.dead_letter` audit rows and deduped `system`
  notifications to tenant Owners and HR Heads.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.integrations.base import GmailPermanentDeliveryError
from app.integrations.google.calendar_client import derive_google_calendar_event_id
from app.models.approval import Approval
from app.models.connector import ConnectorCredential
from app.models.employee import Employee
from app.models.leave import LeaveRequest, LeaveType
from app.models.membership import Membership
from app.models.outbox import OutboxEvent
from app.models.role import Role
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.models.user import User
from app.services.audit_service import write_audit
from app.services.calendar_service import CalendarSchedulingService
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorInvalidArgumentError,
    ConnectorOutcomeUnknownError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
    CredentialNotFoundError,
    ReadOnlyConnectorError,
)
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.services.notification_service import NotificationService
from app.services.outbox_publisher import PermanentDeliveryError, TransientDeliveryError

logger = logging.getLogger("agentic_hr.outbox_dispatcher")

OutboxHandler = Callable[[AsyncSession, OutboxEvent], Awaitable[None]]

INFORMATIONAL_EVENT_PREFIXES: tuple[str, ...] = (
    "ticket.",
    "policy.",
    "leave.requested",
    "leave.escalated",
    "leave.approved",
    "leave.rejected",
    "leave.expired",
    "leave.cancelled",
    "leave.duplicate_suppressed",
    "sheets.",
    "attendance.month_locked",
    "onboarding.tenant.launched",
)

REQUIRED_OUTBOX_HANDLERS: tuple[str, ...] = (
    "calendar.event.requested",
    "calendar.event.cancel_requested",
    "approval.",
)

_SAFE_ERROR_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")


def _is_informational_event(event_type: str) -> bool:
    return any(
        event_type.startswith(pattern) if pattern.endswith(".") else event_type == pattern
        for pattern in INFORMATIONAL_EVENT_PREFIXES
    )


def sanitize_dead_letter_error_code(raw: str | None) -> str:
    """Normalizes an error code for IDs-only dead-letter audit logs and notifications."""
    if not raw:
        return "delivery_failed"
    candidate = raw.strip().lower().replace(" ", "_")
    if _SAFE_ERROR_CODE_RE.fullmatch(candidate):
        return candidate
    return "delivery_failed"


class OutboxEventRouter:
    """Routes live outbox events to registered async domain handlers in isolated tenant sessions."""

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession] = AsyncSessionLocal,
        *,
        required_handlers: tuple[str, ...] = REQUIRED_OUTBOX_HANDLERS,
    ) -> None:
        self._session_factory = session_factory
        self._exact_handlers: dict[str, OutboxHandler] = {}
        self._prefix_handlers: dict[str, OutboxHandler] = {}
        self._required_keys: set[str] = set(required_handlers)

    def register(
        self,
        event_type_or_prefix: str,
        handler: OutboxHandler,
        *,
        required: bool = False,
    ) -> None:
        """
        Registers a handler for an exact event type (e.g. 'calendar.event.requested')
        or a prefix ending with '.' (e.g. 'approval.'). Exact matches take precedence.
        """
        key = event_type_or_prefix.strip()
        if not key:
            raise ValueError("event_type_or_prefix must be non-empty.")
        if key.endswith("."):
            self._prefix_handlers[key] = handler
        else:
            self._exact_handlers[key] = handler
        if required:
            self._required_keys.add(key)

    def unregister(self, event_type_or_prefix: str) -> None:
        """Removes a registered handler while preserving required-key startup assertions."""
        key = event_type_or_prefix.strip()
        self._exact_handlers.pop(key, None)
        self._prefix_handlers.pop(key, None)

    def assert_required_handlers_registered(self) -> None:
        """Fails worker startup if any required event type or prefix lacks a registered handler."""
        missing = sorted(
            key
            for key in self._required_keys
            if key not in self._exact_handlers and key not in self._prefix_handlers
        )
        if missing:
            raise RuntimeError(
                f"OutboxEventRouter missing required handler(s): {', '.join(missing)}"
            )

    def _resolve_handler(self, event_type: str) -> OutboxHandler | None:
        if event_type in self._exact_handlers:
            return self._exact_handlers[event_type]
        matched_prefix = ""
        matched_handler: OutboxHandler | None = None
        for prefix, handler in self._prefix_handlers.items():
            if event_type.startswith(prefix) and len(prefix) > len(matched_prefix):
                matched_prefix = prefix
                matched_handler = handler
        return matched_handler

    async def dispatch(self, event: OutboxEvent) -> bool:
        """Dispatches an outbox event using exact/prefix routing or informational ack."""
        handler = self._resolve_handler(event.event_type)
        if handler is None:
            if _is_informational_event(event.event_type):
                return True
            raise PermanentDeliveryError("no_handler", error_code="no_handler")

        async with self._session_factory() as handler_session:
            await set_tenant_context(handler_session, str(event.tenant_id))
            try:
                await handler(handler_session, event)
                if handler_session.in_transaction():
                    await handler_session.commit()
                return True
            except (PermanentDeliveryError, TransientDeliveryError):
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise
            except ConnectorRateLimitError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise TransientDeliveryError(
                    "connector_rate_limited",
                    retry_after=float(exc.retry_after),
                ) from exc
            except (
                ConnectorTimeoutError,
                ConnectorOutcomeUnknownError,
                ConnectorServiceUnavailableError,
            ) as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise TransientDeliveryError("connector_unavailable") from exc
            except ConnectorAuthExpiredError as exc:
                # Circuit-breaker trip (needs_reconnect, jobs_paused=True, audit) must commit.
                if handler_session.in_transaction():
                    await handler_session.commit()
                raise PermanentDeliveryError(
                    "connector_auth_expired",
                    error_code="connector_auth_expired",
                ) from exc
            except CredentialNotFoundError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise PermanentDeliveryError(
                    "credential_not_found",
                    error_code="credential_not_found",
                ) from exc
            except ReadOnlyConnectorError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise PermanentDeliveryError(
                    "connector_read_only",
                    error_code="connector_read_only",
                ) from exc
            except ConnectorInvalidArgumentError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise PermanentDeliveryError(
                    "connector_invalid_argument",
                    error_code="connector_invalid_argument",
                ) from exc
            except GmailPermanentDeliveryError as exc:
                if handler_session.in_transaction():
                    await handler_session.commit()
                raise PermanentDeliveryError(
                    "gmail_permanent_failure",
                    error_code="gmail_permanent_failure",
                ) from exc
            except RecipientBlockedError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise PermanentDeliveryError(
                    "recipient_blocked",
                    error_code="recipient_blocked",
                ) from exc
            except ConnectorError as exc:
                if handler_session.in_transaction():
                    await handler_session.rollback()
                raise PermanentDeliveryError(
                    "connector_error",
                    error_code="connector_error",
                ) from exc


def _parse_leave_request_id(payload: dict[str, Any]) -> UUID:
    raw_id = payload.get("leave_request_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload")
    try:
        return UUID(raw_id.strip())
    except ValueError as exc:
        raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload") from exc


def _parse_spans(payload: dict[str, Any]) -> list[tuple[date, date, bool, str | None]]:
    raw_spans = payload.get("spans")
    if not isinstance(raw_spans, list):
        raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload")
    parsed: list[tuple[date, date, bool, str | None]] = []
    for item in raw_spans:
        if not isinstance(item, dict):
            raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload")
        try:
            s_date = date.fromisoformat(str(item["start_date"]))
            e_date = date.fromisoformat(str(item["end_date"]))
        except (KeyError, ValueError, TypeError) as exc:
            raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload") from exc
        if e_date < s_date:
            raise PermanentDeliveryError("invalid_payload", error_code="invalid_payload")
        half_day = bool(item.get("half_day", False))
        raw_period = item.get("half_day_period")
        period = str(raw_period) if raw_period in ("morning", "afternoon") else None
        parsed.append((s_date, e_date, half_day, period))
    return parsed


async def handle_calendar_event_requested(session: AsyncSession, event: OutboxEvent) -> None:
    """Creates one all-day (or half-day timed) Calendar event per working-date span."""
    payload = event.event_payload if isinstance(event.event_payload, dict) else {}
    leave_req_id = _parse_leave_request_id(payload)
    spans = _parse_spans(payload)

    leave_req = (
        await session.execute(
            select(LeaveRequest).where(
                LeaveRequest.tenant_id == event.tenant_id,
                LeaveRequest.id == leave_req_id,
            )
        )
    ).scalar_one_or_none()
    if leave_req is None or leave_req.status == "cancelled":
        event.last_error = "cancelled_before_sync"
        return
    if leave_req.status != "approved":
        return

    emp = (
        await session.execute(
            select(Employee).where(
                Employee.tenant_id == event.tenant_id,
                Employee.id == leave_req.employee_id,
            )
        )
    ).scalar_one_or_none()
    lt = (
        await session.execute(
            select(LeaveType).where(
                LeaveType.tenant_id == event.tenant_id,
                LeaveType.id == leave_req.leave_type_id,
            )
        )
    ).scalar_one_or_none()
    if emp is None or lt is None:
        raise PermanentDeliveryError(
            "leave_entity_not_found",
            error_code="leave_entity_not_found",
        )

    tenant_tz = await CalendarSchedulingService.resolve_tenant_timezone(session, event.tenant_id)

    connected_cred_id = (
        await session.execute(
            select(ConnectorCredential.id)
            .where(
                ConnectorCredential.tenant_id == event.tenant_id,
                ConnectorCredential.provider == "google",
                ConnectorCredential.status == "connected",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if connected_cred_id is None:
        needs_reconn_id = (
            await session.execute(
                select(ConnectorCredential.id)
                .where(
                    ConnectorCredential.tenant_id == event.tenant_id,
                    ConnectorCredential.provider == "google",
                    ConnectorCredential.status == "needs_reconnect",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if needs_reconn_id is not None:
            raise ConnectorAuthExpiredError("Google Calendar connector requires reconnect.")
        event.last_error = "no_calendar_connector"
        return

    # Snapshot plain scalars before committing and executing per-span external I/O.
    req_id_str = str(leave_req.id)
    emp_name = emp.full_name
    emp_email = emp.email
    lt_name = lt.name
    working_days_str = str(leave_req.working_days)
    recorded_ids: list[str] = [
        str(eid)
        for eid in (
            leave_req.calendar_event_ids
            or ([leave_req.calendar_event_id] if leave_req.calendar_event_id else [])
        )
        if eid
    ]
    attendees = (
        [emp_email] if emp_email and not emp_email.strip().lower().endswith(".internal") else []
    )
    await commit_and_reset_tenant(session, event.tenant_id)

    tz_zone = ZoneInfo(tenant_tz)
    title = f"Leave: {emp_name} ({lt_name})"
    description = f"Approved {lt_name} leave ({working_days_str} working day(s))."

    for span_start, span_end, is_half_day, period in spans:
        idem_key = f"leave-cal:{req_id_str}:{span_start.isoformat()}"
        expected_gid = derive_google_calendar_event_id(event.tenant_id, idem_key)
        if expected_gid in recorded_ids:
            continue

        if is_half_day:
            if period == "afternoon":
                s_time, e_time = time(13, 0), time(17, 0)
            else:
                s_time, e_time = time(9, 0), time(13, 0)
            start_dt = datetime.combine(span_start, s_time, tzinfo=tz_zone)
            end_dt = datetime.combine(span_start, e_time, tzinfo=tz_zone)
            all_day = False
        else:
            start_dt = datetime.combine(span_start, time(0, 0), tzinfo=tz_zone)
            end_dt = datetime.combine(span_end + timedelta(days=1), time(0, 0), tzinfo=tz_zone)
            all_day = True

        try:
            cal_rec = await CalendarSchedulingService.create_event(
                session=session,
                tenant_id=event.tenant_id,
                title=title,
                start_time=start_dt,
                end_time=end_dt,
                attendees=attendees,
                description=description,
                location="Out of Office",
                calendar_id="primary",
                timezone=tenant_tz,
                add_meet_link=False,
                all_day=all_day,
                idempotency_key=idem_key,
            )
        except CredentialNotFoundError:
            if session.in_transaction():
                await session.rollback()
            event.last_error = "no_calendar_connector"
            return

        if cal_rec.google_event_id not in recorded_ids:
            recorded_ids.append(cal_rec.google_event_id)

        req_update = (
            await session.execute(
                select(LeaveRequest).where(
                    LeaveRequest.tenant_id == event.tenant_id,
                    LeaveRequest.id == leave_req_id,
                )
            )
        ).scalar_one_or_none()
        if req_update is not None:
            req_update.calendar_event_ids = list(recorded_ids)
            req_update.calendar_event_id = recorded_ids[0] if recorded_ids else None
            req_update.updated_at = datetime.now(UTC)
        await commit_and_reset_tenant(session, event.tenant_id)


async def handle_calendar_event_cancel_requested(
    session: AsyncSession,
    event: OutboxEvent,
) -> None:
    """
    Cancels Google Calendar events for a cancelled leave request and short-circuits any
    unsynced `calendar.event.requested` row to `cancelled_before_sync`.
    """
    payload = event.event_payload if isinstance(event.event_payload, dict) else {}
    leave_req_id = _parse_leave_request_id(payload)

    create_rows = (
        (
            await session.execute(
                select(OutboxEvent)
                .where(
                    OutboxEvent.tenant_id == event.tenant_id,
                    OutboxEvent.event_type == "calendar.event.requested",
                    OutboxEvent.event_payload["leave_request_id"].astext == str(leave_req_id),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    now_utc = datetime.now(UTC)
    for cr in create_rows:
        if cr.status in ("pending", "failed"):
            cr.status = "published"
            cr.processed_at = now_utc
            cr.last_error = "cancelled_before_sync"
    await commit_and_reset_tenant(session, event.tenant_id)

    leave_req = (
        await session.execute(
            select(LeaveRequest).where(
                LeaveRequest.tenant_id == event.tenant_id,
                LeaveRequest.id == leave_req_id,
            )
        )
    ).scalar_one_or_none()
    if leave_req is None:
        return

    raw_ids: list[str] = [
        str(eid)
        for eid in [
            *(leave_req.calendar_event_ids or []),
            *([leave_req.calendar_event_id] if leave_req.calendar_event_id else []),
        ]
        if eid
    ]
    event_ids = list(dict.fromkeys(raw_ids))
    await commit_and_reset_tenant(session, event.tenant_id)

    for eid in event_ids:
        try:
            await CalendarSchedulingService.cancel_event(
                session=session,
                tenant_id=event.tenant_id,
                event_id=eid,
                calendar_id="primary",
            )
            await commit_and_reset_tenant(session, event.tenant_id)
        except ValueError:
            # HTTP 404 Not Found means the event is already absent in Google Calendar.
            if session.in_transaction():
                await session.rollback()
                await set_tenant_context(session, str(event.tenant_id))

    req_clear = (
        await session.execute(
            select(LeaveRequest).where(
                LeaveRequest.tenant_id == event.tenant_id,
                LeaveRequest.id == leave_req_id,
            )
        )
    ).scalar_one_or_none()
    if req_clear is not None and (
        req_clear.calendar_event_ids or req_clear.calendar_event_id is not None
    ):
        req_clear.calendar_event_ids = []
        req_clear.calendar_event_id = None
        req_clear.updated_at = datetime.now(UTC)
    await commit_and_reset_tenant(session, event.tenant_id)


async def _resolve_role_recipient(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    approver_role: str | None,
) -> tuple[str | None, str | None]:
    role_key = (approver_role or "owner").strip().lower()
    stmt = (
        select(User.email, User.name)
        .join(Membership, Membership.user_id == User.id)
        .join(Role, Membership.role_id == Role.id)
        .where(
            Membership.tenant_id == tenant_id,
            Membership.status == "active",
        )
    )
    if role_key == "hr_head":
        role_stmt = stmt.where(or_(Membership.is_hr_head.is_(True), Role.role_key == "owner"))
    elif role_key == "payroll_admin":
        role_stmt = stmt.where(or_(Membership.is_payroll_admin.is_(True), Role.role_key == "owner"))
    else:
        role_stmt = stmt.where(Role.role_key == role_key)

    row = (await session.execute(role_stmt.order_by(Membership.created_at.asc()).limit(1))).first()
    if row is None and role_key != "owner":
        row = (
            await session.execute(
                stmt.where(Role.role_key == "owner").order_by(Membership.created_at.asc()).limit(1)
            )
        ).first()
    if row is None:
        return None, None
    return row[0], row[1]


async def handle_approval_outbox_event(session: AsyncSession, event: OutboxEvent) -> None:
    """Dispatches `approval.*` notifications via EmailDeliveryService with idempotency."""
    payload = event.event_payload if isinstance(event.event_payload, dict) else {}
    approval_id_raw = payload.get("approval_id")
    approval_row: Approval | None = None
    if isinstance(approval_id_raw, str) and approval_id_raw.strip():
        try:
            approval_uuid = UUID(approval_id_raw.strip())
            approval_row = (
                await session.execute(
                    select(Approval).where(
                        Approval.tenant_id == event.tenant_id,
                        Approval.id == approval_uuid,
                    )
                )
            ).scalar_one_or_none()
        except ValueError:
            approval_row = None

    recipient_email: str | None = None
    recipient_name: str | None = None
    if approval_row is not None:
        is_requester_event = event.event_type in (
            "approval.approved",
            "approval.rejected",
            "approval.changes_requested",
        )
        if is_requester_event and approval_row.requester_id is not None:
            req_row = (
                await session.execute(
                    select(User.email, User.name)
                    .join(Membership, Membership.user_id == User.id)
                    .where(
                        Membership.tenant_id == event.tenant_id,
                        User.id == approval_row.requester_id,
                    )
                    .limit(1)
                )
            ).first()
            if req_row is not None:
                recipient_email, recipient_name = req_row[0], req_row[1]
        if recipient_email is None:
            recipient_email, recipient_name = await _resolve_role_recipient(
                session,
                tenant_id=event.tenant_id,
                approver_role=approval_row.approver_role,
            )

    if recipient_email is None:
        raw_fallback = payload.get("approver_email")
        if isinstance(raw_fallback, str) and raw_fallback.strip():
            recipient_email = raw_fallback.strip()
        else:
            recipient_email, recipient_name = await _resolve_role_recipient(
                session,
                tenant_id=event.tenant_id,
                approver_role="owner",
            )

    if not recipient_email or recipient_email.strip().lower().endswith(".internal"):
        return

    approval_type = str(
        approval_row.approval_type
        if approval_row is not None
        else payload.get("approval_type", "approval")
    )
    status_label = str(
        approval_row.status
        if approval_row is not None
        else payload.get("decision", event.event_type.split(".")[-1])
    ).title()
    revision_number = str(
        approval_row.current_revision
        if approval_row is not None
        else payload.get("revision_number", payload.get("new_revision", 1))
    )
    approval_id_label = (
        str(approval_row.id) if approval_row is not None else str(approval_id_raw or event.id)
    )
    event_label = event.event_type.split(".")[-1].replace("_", " ").title()

    await commit_and_reset_tenant(session, event.tenant_id)

    try:
        send_res = await EmailDeliveryService.send_email(
            session=session,
            tenant_id=event.tenant_id,
            to_email=recipient_email,
            template_name="approval_event_notification",
            template_variables={
                "recipient_name": recipient_name or "Team Member",
                "event_label": event_label,
                "approval_type": approval_type,
                "approval_id": approval_id_label,
                "status_label": status_label,
                "revision_number": revision_number,
            },
            idempotency_key=f"outbox:{event.id}",
        )
    except ConnectorOutcomeUnknownError:
        await set_tenant_context(session, str(event.tenant_id))
        await write_audit(
            session,
            tenant_id=event.tenant_id,
            actor_id=None,
            action="outbox.approval_email_outcome_unknown",
            target_type="outbox_event",
            target_id=event.id,
            details={"outbox_event_id": str(event.id), "event_type": event.event_type},
        )
        await commit_and_reset_tenant(session, event.tenant_id)
        return

    if send_res.get("status") == "unknown_outcome":
        await set_tenant_context(session, str(event.tenant_id))
        await write_audit(
            session,
            tenant_id=event.tenant_id,
            actor_id=None,
            action="outbox.approval_email_outcome_unknown",
            target_type="outbox_event",
            target_id=event.id,
            details={"outbox_event_id": str(event.id), "event_type": event.event_type},
        )
        await commit_and_reset_tenant(session, event.tenant_id)


async def record_outbox_dead_letter(
    session_factory: Callable[[], AsyncSession],
    *,
    event: OutboxEvent,
    error_code: str,
) -> None:
    """
    Records an IDs-only `outbox.dead_letter` audit entry and deduped `system` notifications
    for every active tenant Owner and HR Head.
    """
    clean_code = sanitize_dead_letter_error_code(error_code)
    async with session_factory() as dl_session:
        await set_tenant_context(dl_session, str(event.tenant_id))
        await write_audit(
            dl_session,
            tenant_id=event.tenant_id,
            actor_id=None,
            action="outbox.dead_letter",
            target_type="outbox_event",
            target_id=event.id,
            details={
                "outbox_event_id": str(event.id),
                "event_type": event.event_type,
                "attempts": event.attempts,
                "error_code": clean_code,
            },
        )
        recipients = (
            await dl_session.execute(
                select(User.id, User.email)
                .join(Membership, Membership.user_id == User.id)
                .join(Role, Membership.role_id == Role.id)
                .where(
                    Membership.tenant_id == event.tenant_id,
                    Membership.status == "active",
                    or_(Role.role_key == "owner", Membership.is_hr_head.is_(True)),
                )
            )
        ).all()
        seen_users: set[UUID] = set()
        for user_id, email in recipients:
            if user_id in seen_users:
                continue
            seen_users.add(user_id)
            await NotificationService.create_deduped(
                dl_session,
                tenant_id=event.tenant_id,
                recipient_user_id=user_id,
                recipient_email=email,
                category="system",
                severity="critical",
                title="Outbox delivery failed",
                message=(
                    f"Outbox event {event.id} ({event.event_type}) failed permanently "
                    f"({clean_code})."
                ),
                entity_type="outbox_event",
                entity_id=event.id,
                dedupe_key=f"outbox:dead_letter:{event.id}:{user_id}",
            )
        await dl_session.commit()


def build_production_outbox_router(
    session_factory: Callable[[], AsyncSession] = AsyncSessionLocal,
) -> OutboxEventRouter:
    """Builds and validates the production OutboxEventRouter with all required handlers."""
    router = OutboxEventRouter(session_factory=session_factory)
    router.register("calendar.event.requested", handle_calendar_event_requested, required=True)
    router.register(
        "calendar.event.cancel_requested",
        handle_calendar_event_cancel_requested,
        required=True,
    )
    router.register("approval.", handle_approval_outbox_event, required=True)
    router.assert_required_handlers_registered()
    return router


_production_router: OutboxEventRouter | None = None


def get_production_outbox_router() -> OutboxEventRouter:
    """Returns the lazily initialized production OutboxEventRouter singleton."""
    global _production_router
    if _production_router is None:
        _production_router = build_production_outbox_router()
    return _production_router
