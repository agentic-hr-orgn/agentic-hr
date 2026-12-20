"""
Transactional Outbox Publisher Worker for Agentic HR Core.
Complies with ADR 002 (Multi-Tenancy), ADR 006 (Fake Integrations), and Stage 2 Phase 8 specifications.

Features:
- Safe concurrency claiming via SELECT ... FOR UPDATE SKIP LOCKED
- At-least-once delivery with downstream deduplication using immutable event UUIDs
- Exponential backoff retry for transient delivery failures
- Dead-letter handling for permanent failures
- Stale lock reclamation for worker-restart resilience
- Multi-tenant event dispatching with strict fake adapters (USE_FAKE_INTEGRATIONS=true)
- Robust transaction-local RLS tenant context maintenance across claim & publish commits
"""

import asyncio
import logging
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dev_identities import get_owner_email
from app.db.session import AsyncSessionLocal
from app.integrations.base import EmailMessage
from app.integrations.fake.fake_gmail import FakeGmailService
from app.models.outbox import OutboxEvent
from app.models.tenant import get_tenant_context, set_tenant_context

logger = logging.getLogger("agentic_hr.outbox_publisher")

MAX_FAKE_DISPATCHER_ENTRIES = 1000
_HANDLER_OUTCOME_MARKERS: frozenset[str] = frozenset(
    {"no_calendar_connector", "cancelled_before_sync"}
)


class OutboxDeliveryError(Exception):
    """Base exception for outbox event dispatch failures."""


class TransientDeliveryError(OutboxDeliveryError):
    """Raised when an external transient error occurs (e.g. rate limit, temporary timeout)."""

    def __init__(
        self,
        message: str = "Transient outbox delivery error",
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentDeliveryError(OutboxDeliveryError):
    """Raised when an event cannot be delivered due to invalid payload or fatal rejection."""

    def __init__(
        self,
        message: str = "Permanent outbox delivery error",
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code


class FakeEventDispatcher:
    """
    In-memory fake event dispatcher for testing and local development.
    Enforces zero real external API calls (USE_FAKE_INTEGRATIONS=true).
    Maintains a bounded (<= 1,000 entries) delivery log and LRU deduplication registry.
    """

    def __init__(self, max_entries: int = MAX_FAKE_DISPATCHER_ENTRIES) -> None:
        self._max_entries = max(1, max_entries)
        self.dispatched_events: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        self.delivered_event_ids: OrderedDict[UUID, None] = OrderedDict()
        self._email_services: dict[UUID, FakeGmailService] = {}
        self.custom_handlers: dict[str, Callable[[OutboxEvent], Awaitable[bool]]] = {}

    def get_email_service(self, tenant_id: UUID | str) -> FakeGmailService:
        t_id = UUID(str(tenant_id))
        if t_id not in self._email_services:
            self._email_services[t_id] = FakeGmailService()
        return self._email_services[t_id]

    def register_handler(
        self,
        event_type: str,
        handler: Callable[[OutboxEvent], Awaitable[bool]],
    ) -> None:
        """Allows test suites to register custom handlers (e.g. to simulate network failure)."""
        self.custom_handlers[event_type] = handler

    def clear(self) -> None:
        """Resets in-memory tracking between test runs."""
        self.dispatched_events.clear()
        self.delivered_event_ids.clear()
        for svc in self._email_services.values():
            svc.reset()
        self._email_services.clear()
        self.custom_handlers.clear()

    def _record_delivered_id(self, event_id: UUID) -> None:
        if event_id in self.delivered_event_ids:
            self.delivered_event_ids.move_to_end(event_id)
        else:
            if len(self.delivered_event_ids) >= self._max_entries:
                self.delivered_event_ids.popitem(last=False)
            self.delivered_event_ids[event_id] = None

    async def dispatch(self, event: OutboxEvent) -> bool:
        """
        Dispatches an outbox event.
        Guarantees downstream idempotency using event.id.
        """
        if event.event_type in self.custom_handlers:
            return await self.custom_handlers[event.event_type](event)

        # Downstream deduplication check
        if event.id in self.delivered_event_ids:
            self.delivered_event_ids.move_to_end(event.id)
            logger.info(
                f"Duplicate dispatch detected for event {event.id}; downstream deduplicated."
            )
            return True

        # Default domain event routing
        if event.event_type.startswith("approval."):
            if not settings.USE_FAKE_INTEGRATIONS:
                raise PermanentDeliveryError(
                    "FakeEventDispatcher cannot dispatch live emails when USE_FAKE_INTEGRATIONS=false; "
                    "must route through EmailDeliveryService / execute_connector_call."
                )
            payload = event.event_payload
            subject = f"[Action Required] Approval {event.event_type}: {payload.get('approval_type', 'General')}"
            recipient = payload.get("approver_email") or get_owner_email()
            email_svc = self.get_email_service(event.tenant_id)
            await email_svc.send_email(
                EmailMessage(
                    to_email=recipient,
                    subject=subject,
                    body_text=f"Approval event {event.id} ({event.event_type}) has been processed.",
                )
            )

        self._record_delivered_id(event.id)
        self.dispatched_events.append(
            {
                "event_id": event.id,
                "tenant_id": event.tenant_id,
                "event_type": event.event_type,
                "event_payload": event.event_payload,
                "timestamp": datetime.now(UTC),
            }
        )
        logger.info(f"Dispatched outbox event {event.id} (type: {event.event_type})")
        return True


# Global default fake dispatcher singleton
default_fake_dispatcher = FakeEventDispatcher()


def get_default_dispatcher() -> Callable[[OutboxEvent], Awaitable[bool]]:
    """
    Returns `default_fake_dispatcher.dispatch` ONLY when `USE_FAKE_INTEGRATIONS` is True;
    otherwise returns the production `OutboxEventRouter.dispatch`.
    """
    if settings.USE_FAKE_INTEGRATIONS:
        return default_fake_dispatcher.dispatch
    from app.services.outbox_dispatcher import get_production_outbox_router

    return get_production_outbox_router().dispatch


async def fetch_due_tenant_ids(
    session: AsyncSession,
    limit: int = 50,
    stale_processing_seconds: int = 300,
) -> list[UUID]:
    """
    Discovers tenant UUIDs that currently have pending or stale processing outbox events
    using the narrow SECURITY DEFINER database function public.outbox_due_tenant_ids().
    """
    result = await session.execute(
        text("SELECT public.outbox_due_tenant_ids(:limit, :stale)"),
        {"limit": limit, "stale": stale_processing_seconds},
    )
    return [UUID(str(row[0])) for row in result.all() if row[0] is not None]


async def claim_pending_events(
    session: AsyncSession,
    tenant_id: UUID | str | None = None,
    batch_size: int = 10,
    stale_processing_seconds: int = 300,
) -> list[OutboxEvent]:
    """
    Safely claims pending or orphaned outbox events using SELECT ... FOR UPDATE SKIP LOCKED.
    Prevents lock contention and ensures multiple concurrent workers claim disjoint sets.
    Transitions claimed events to 'processing' and increments attempts counter.
    """
    active_tenant = str(tenant_id) if tenant_id else await get_tenant_context(session)
    if active_tenant:
        await set_tenant_context(session, active_tenant)

    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=stale_processing_seconds)

    conditions = [
        or_(
            and_(
                OutboxEvent.status == "pending",
                OutboxEvent.next_attempt_at <= now,
            ),
            and_(
                OutboxEvent.status == "processing",
                OutboxEvent.next_attempt_at <= stale_cutoff,
            ),
        )
    ]
    if active_tenant:
        conditions.append(OutboxEvent.tenant_id == UUID(active_tenant))

    stmt = (
        select(OutboxEvent)
        .where(and_(*conditions))
        .order_by(OutboxEvent.created_at.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )

    result = await session.execute(stmt)
    events = list(result.scalars().all())

    for event in events:
        event.status = "processing"
        event.attempts += 1
        event.next_attempt_at = now

    if events:
        await session.flush()

    return events


async def _notify_dead_letter_best_effort(event: OutboxEvent, error_code: str) -> None:
    from app.services.outbox_dispatcher import record_outbox_dead_letter

    try:
        await record_outbox_dead_letter(
            AsyncSessionLocal,
            event=event,
            error_code=error_code,
        )
    except Exception as dl_exc:
        logger.error(
            "Failed to record outbox dead-letter alert for event_id=%s error_type=%s",
            event.id,
            type(dl_exc).__name__,
        )


async def publish_single_event(
    session: AsyncSession,
    event: OutboxEvent,
    dispatcher: Callable[[OutboxEvent], Awaitable[bool]] | None = None,
    max_attempts: int = 5,
    base_backoff_seconds: float = 2.0,
) -> bool:
    """
    Dispatches a claimed outbox event with zero open write locks held during external I/O.
    - Clears `event.last_error` before invoking the dispatcher so handler markers
      (`no_calendar_connector`, `cancelled_before_sync`) reflect only the current attempt.
    - On success: marks as 'published' and updates processed_at.
    - On permanent error: transitions immediately to 'failed' and emits dead-letter alerts.
    - On transient error: schedules exponential retry (honoring `retry_after`) or dead-letters.
    """
    dispatch_fn = dispatcher or get_default_dispatcher()
    now = datetime.now(UTC)

    # Clear prior last_error without starting a DB transaction before external I/O.
    event.last_error = None

    try:
        success = await dispatch_fn(event)
        if success:
            await set_tenant_context(session, str(event.tenant_id))
            event.status = "published"
            event.processed_at = now
            if event.last_error not in _HANDLER_OUTCOME_MARKERS:
                event.last_error = None
            logger.info(f"Successfully published outbox event {event.id}")
            await session.commit()
            return True
        raise TransientDeliveryError(f"Dispatcher returned False for event {event.id}")

    except PermanentDeliveryError as fatal_err:
        await set_tenant_context(session, str(event.tenant_id))
        event.status = "failed"
        event.processed_at = now
        event.last_error = f"Permanent error: {fatal_err}"
        logger.error(f"Permanent delivery failure for outbox event {event.id}: {fatal_err}")
        await session.commit()
        err_code = fatal_err.error_code or str(fatal_err) or "permanent_error"
        await _notify_dead_letter_best_effort(event, err_code)
        return False

    except Exception as exc:
        await set_tenant_context(session, str(event.tenant_id))
        logger.warning(
            f"Transient delivery error on outbox event {event.id} (attempt {event.attempts}/{max_attempts}): {exc}"
        )
        dead_lettered = False
        if event.attempts < max_attempts:
            backoff_secs = base_backoff_seconds * (2 ** (event.attempts - 1))
            if isinstance(exc, TransientDeliveryError) and exc.retry_after is not None:
                backoff_secs = max(float(exc.retry_after), backoff_secs)
            event.status = "pending"
            event.next_attempt_at = now + timedelta(seconds=backoff_secs)
            event.last_error = f"Transient error on attempt {event.attempts}: {exc}"
        else:
            event.status = "failed"
            event.processed_at = now
            event.last_error = f"Exhausted {max_attempts} attempts. Last error: {exc}"
            dead_lettered = True
            logger.error(f"Outbox event {event.id} dead-lettered after {max_attempts} attempts.")

        await session.commit()
        if dead_lettered:
            await _notify_dead_letter_best_effort(event, "retries_exhausted")
        return False


async def publish_batch(
    session: AsyncSession,
    tenant_id: UUID | str | None = None,
    batch_size: int = 10,
    dispatcher: Callable[[OutboxEvent], Awaitable[bool]] | None = None,
    max_attempts: int = 5,
    base_backoff_seconds: float = 2.0,
    stale_processing_seconds: int = 300,
) -> int:
    """
    Claims and processes a batch of eligible outbox events.
    Returns the count of events claimed and processed.
    """
    active_tenant = str(tenant_id) if tenant_id else await get_tenant_context(session)
    events = await claim_pending_events(
        session=session,
        tenant_id=active_tenant,
        batch_size=batch_size,
        stale_processing_seconds=stale_processing_seconds,
    )
    if not events:
        return 0

    # Commit claim phase so row locks are not held during external I/O
    await session.commit()

    processed_count = 0
    for event in events:
        await publish_single_event(
            session=session,
            event=event,
            dispatcher=dispatcher,
            max_attempts=max_attempts,
            base_backoff_seconds=base_backoff_seconds,
        )
        processed_count += 1

    return processed_count


class OutboxPublisherWorker:
    """
    Background worker loop that continuously drains pending events from the outbox.
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        tenant_id: UUID | str | None = None,
        batch_size: int = 10,
        poll_interval_seconds: float = 1.0,
        dispatcher: Callable[[OutboxEvent], Awaitable[bool]] | None = None,
        max_attempts: int = 5,
        base_backoff_seconds: float = 2.0,
        stale_processing_seconds: int = 300,
    ) -> None:
        self.session_factory = session_factory
        self.tenant_id = UUID(str(tenant_id)) if tenant_id else None
        self.batch_size = batch_size
        self.poll_interval_seconds = poll_interval_seconds
        self.dispatcher = dispatcher
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base_backoff_seconds
        self.stale_processing_seconds = stale_processing_seconds
        self._running = False
        self._task: asyncio.Task[None] | None = None

    async def run_once(self) -> int:
        """
        Executes a single polling cycle over the outbox.
        If self.tenant_id is None, discovers all tenants with due outbox events via
        public.outbox_due_tenant_ids() and processes each under its strict RLS context.
        """
        async with self.session_factory() as session:
            if self.tenant_id is not None:
                return await publish_batch(
                    session=session,
                    tenant_id=self.tenant_id,
                    batch_size=self.batch_size,
                    dispatcher=self.dispatcher,
                    max_attempts=self.max_attempts,
                    base_backoff_seconds=self.base_backoff_seconds,
                    stale_processing_seconds=self.stale_processing_seconds,
                )

            due_tenants = await fetch_due_tenant_ids(
                session=session,
                limit=50,
                stale_processing_seconds=self.stale_processing_seconds,
            )
            total_processed = 0
            for t_id in due_tenants:
                count = await publish_batch(
                    session=session,
                    tenant_id=t_id,
                    batch_size=self.batch_size,
                    dispatcher=self.dispatcher,
                    max_attempts=self.max_attempts,
                    base_backoff_seconds=self.base_backoff_seconds,
                    stale_processing_seconds=self.stale_processing_seconds,
                )
                total_processed += count
            return total_processed

    async def start(self) -> None:
        """Starts the worker in the background."""
        self._running = True

        async def _loop() -> None:
            while self._running:
                try:
                    count = await self.run_once()
                    if count == 0:
                        await asyncio.sleep(self.poll_interval_seconds)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.error(f"Unhandled error in OutboxPublisherWorker loop: {exc}")
                    await asyncio.sleep(self.poll_interval_seconds)

        self._task = asyncio.create_task(_loop())
        logger.info("OutboxPublisherWorker started.")

    async def stop(self) -> None:
        """Gracefully halts the background worker."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("OutboxPublisherWorker stopped.")
