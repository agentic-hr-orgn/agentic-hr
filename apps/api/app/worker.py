"""
Temporal Background Worker Entrypoint for Agentic HR Core.
Orchestrates durable background workflows (DocuVerify, Screener, Sheets sync, approval gates,
and daily 09:00 Asia/Karachi document expiry scanning).
Connects to Temporal Server and listens on configured task queue.
"""

import asyncio
import logging
import signal
import sys
from datetime import timedelta

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.worker import Worker

from app.core.config import settings
from app.core.observability import flush_and_shutdown_observability
from app.core.temporal import connect_temporal_client
from app.db.session import AsyncSessionLocal
from app.services.outbox_dispatcher import build_production_outbox_router
from app.services.outbox_publisher import OutboxPublisherWorker, get_default_dispatcher
from app.workflows import (
    CVBatchIngestionWorkflow,
    DocumentExpiryScanInput,
    DocumentExpiryScanWorkflow,
    HumanApprovalWorkflow,
    LeaveAccrualWorkflow,
    LeaveAccrualWorkflowInput,
    LeaveCarryForwardWorkflow,
    LeaveCarryForwardWorkflowInput,
    LeaveRequestWorkflow,
    PolicyIngestionWorkflow,
    SheetsReconcileFanoutInput,
    SheetsReconcileFanoutWorkflow,
    SheetsSyncFanoutInput,
    SheetsSyncFanoutWorkflow,
    StuckLeaveRequestSweeperWorkflow,
    StuckLeaveSweeperInput,
    TicketSLAWorkflow,
    WaitForApprovalWorkflow,
    alert_leave_workflow_failure_activity,
    approve_leave_request_activity,
    chunk_policy_document_activity,
    discover_sheets_reconcile_due_tenants_activity,
    discover_sheets_sync_due_tenants_activity,
    embed_policy_chunks_activity,
    enqueue_cv_batch_sheets_sync_activity,
    escalate_leave_request_activity,
    escalate_ticket_sla_breach_activity,
    expire_leave_request_activity,
    finalize_policy_ingestion_activity,
    get_approval_decision_activity,
    list_active_tenant_ids_page_activity,
    mark_policy_ingestion_failed_activity,
    notify_approval_decision_activity,
    notify_changes_requested_activity,
    notify_leave_requested_activity,
    notify_resubmitted_activity,
    parse_policy_document_activity,
    process_single_cv_activity,
    process_tenant_sheets_queue_activity,
    reconcile_tenant_sheets_activity,
    release_leave_reservation_activity,
    release_leave_reservation_compensation_activity,
    run_tenant_carry_forward_activity,
    run_tenant_monthly_accrual_activity,
    scan_tenant_expiring_documents_activity,
    send_leave_reminder_activity,
    send_tenant_email_activity,
    send_ticket_sla_reminder_activity,
    sweep_tenant_stuck_leaves_activity,
    verify_approval_record_activity,
)

PRODUCTION_WORKFLOWS = (
    HumanApprovalWorkflow,
    WaitForApprovalWorkflow,
    DocumentExpiryScanWorkflow,
    PolicyIngestionWorkflow,
    LeaveAccrualWorkflow,
    LeaveCarryForwardWorkflow,
    LeaveRequestWorkflow,
    StuckLeaveRequestSweeperWorkflow,
    TicketSLAWorkflow,
    SheetsSyncFanoutWorkflow,
    SheetsReconcileFanoutWorkflow,
    CVBatchIngestionWorkflow,
)

PRODUCTION_ACTIVITIES = (
    notify_changes_requested_activity,
    notify_approval_decision_activity,
    notify_resubmitted_activity,
    verify_approval_record_activity,
    get_approval_decision_activity,
    send_tenant_email_activity,
    list_active_tenant_ids_page_activity,
    scan_tenant_expiring_documents_activity,
    parse_policy_document_activity,
    chunk_policy_document_activity,
    embed_policy_chunks_activity,
    finalize_policy_ingestion_activity,
    mark_policy_ingestion_failed_activity,
    run_tenant_monthly_accrual_activity,
    run_tenant_carry_forward_activity,
    notify_leave_requested_activity,
    send_leave_reminder_activity,
    escalate_leave_request_activity,
    expire_leave_request_activity,
    release_leave_reservation_activity,
    release_leave_reservation_compensation_activity,
    alert_leave_workflow_failure_activity,
    approve_leave_request_activity,
    sweep_tenant_stuck_leaves_activity,
    send_ticket_sla_reminder_activity,
    escalate_ticket_sla_breach_activity,
    discover_sheets_sync_due_tenants_activity,
    discover_sheets_reconcile_due_tenants_activity,
    process_tenant_sheets_queue_activity,
    reconcile_tenant_sheets_activity,
    process_single_cv_activity,
    enqueue_cv_batch_sheets_sync_activity,
)

# Standalone production activities invoked directly by services/dispatchers rather than a workflow.
ACTIVITIES_CALLED_FROM_SERVICES: frozenset[str] = frozenset({"send_tenant_email_activity"})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [temporal-worker] %(message)s",
)
logger = logging.getLogger("agentic_hr.worker")

DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID = "daily-document-expiry-scan"
DAILY_DOCUMENT_EXPIRY_CRON = "0 9 * * *"
DAILY_DOCUMENT_EXPIRY_TZ = "Asia/Karachi"

MONTHLY_LEAVE_ACCRUAL_SCHEDULE_ID = "monthly-leave-accrual"
MONTHLY_LEAVE_ACCRUAL_CRON = "5 0 1 * *"
ANNUAL_LEAVE_CARRY_FORWARD_SCHEDULE_ID = "annual-leave-carry-forward"
ANNUAL_LEAVE_CARRY_FORWARD_CRON = "10 0 1 1 *"
LEAVE_SCHEDULE_TZ = "Asia/Karachi"

SHEETS_SYNC_FANOUT_SCHEDULE_ID = "sheets-sync-fanout"
SHEETS_RECONCILE_NIGHTLY_SCHEDULE_ID = "sheets-reconcile-nightly"
SHEETS_RECONCILE_CRON = "0 2 * * *"
SHEETS_SCHEDULE_TZ = "Asia/Karachi"

STUCK_LEAVE_SWEEPER_SCHEDULE_ID = "stuck-leave-sweeper"
STUCK_LEAVE_SWEEPER_INTERVAL = timedelta(minutes=15)


def build_daily_document_expiry_schedule() -> Schedule:
    """Builds the canonical Temporal Schedule definition (09:00 Asia/Karachi / 04:00 UTC)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            DocumentExpiryScanWorkflow.run,
            DocumentExpiryScanInput(),
            id="document-expiry-scan",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            cron_expressions=[DAILY_DOCUMENT_EXPIRY_CRON],
            time_zone_name=DAILY_DOCUMENT_EXPIRY_TZ,
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_daily_document_expiry_schedule(client: Client) -> str:
    """
    Idempotently creates or updates the daily `daily-document-expiry-scan` Temporal Schedule
    at 09:00 Asia/Karachi (04:00 UTC).
    """
    desired_schedule = build_daily_document_expiry_schedule()
    try:
        await client.create_schedule(DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID, desired_schedule)
        logger.info(
            "Created Temporal Schedule '%s' (%s %s).",
            DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID,
            DAILY_DOCUMENT_EXPIRY_CRON,
            DAILY_DOCUMENT_EXPIRY_TZ,
        )
        return "created"
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID)

        async def _updater(_input: ScheduleUpdateInput) -> ScheduleUpdate:
            return ScheduleUpdate(schedule=desired_schedule)

        await handle.update(_updater)
        logger.info(
            "Updated existing Temporal Schedule '%s' (%s %s).",
            DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID,
            DAILY_DOCUMENT_EXPIRY_CRON,
            DAILY_DOCUMENT_EXPIRY_TZ,
        )
        return "updated"


def build_monthly_leave_accrual_schedule() -> Schedule:
    """Builds the canonical monthly leave accrual schedule (00:05 on 1st of month PKT)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            LeaveAccrualWorkflow.run,
            LeaveAccrualWorkflowInput(),
            id="leave-monthly-accrual",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            cron_expressions=[MONTHLY_LEAVE_ACCRUAL_CRON],
            time_zone_name=LEAVE_SCHEDULE_TZ,
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


def build_annual_leave_carry_forward_schedule() -> Schedule:
    """Builds the canonical year-end carry-forward schedule (00:10 on Jan 1st PKT)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            LeaveCarryForwardWorkflow.run,
            LeaveCarryForwardWorkflowInput(),
            id="leave-annual-carry-forward",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            cron_expressions=[ANNUAL_LEAVE_CARRY_FORWARD_CRON],
            time_zone_name=LEAVE_SCHEDULE_TZ,
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_leave_accrual_schedules(client: Client) -> dict[str, str]:
    """
    Idempotently creates or updates both Stage 6 leave Temporal Schedules:
    - `monthly-leave-accrual` (00:05 on the 1st of each month, Asia/Karachi)
    - `annual-leave-carry-forward` (00:10 on January 1st, Asia/Karachi)
    """
    desired_schedules: dict[str, Schedule] = {
        MONTHLY_LEAVE_ACCRUAL_SCHEDULE_ID: build_monthly_leave_accrual_schedule(),
        ANNUAL_LEAVE_CARRY_FORWARD_SCHEDULE_ID: build_annual_leave_carry_forward_schedule(),
    }
    outcomes: dict[str, str] = {}
    for schedule_id, desired_schedule in desired_schedules.items():
        try:
            await client.create_schedule(schedule_id, desired_schedule)
            logger.info("Created Temporal Schedule '%s' (%s).", schedule_id, LEAVE_SCHEDULE_TZ)
            outcomes[schedule_id] = "created"
        except ScheduleAlreadyRunningError:
            handle = client.get_schedule_handle(schedule_id)

            async def _updater(
                _input: ScheduleUpdateInput,
                _sched: Schedule = desired_schedule,
            ) -> ScheduleUpdate:
                return ScheduleUpdate(schedule=_sched)

            await handle.update(_updater)
            logger.info(
                "Updated existing Temporal Schedule '%s' (%s).",
                schedule_id,
                LEAVE_SCHEDULE_TZ,
            )
            outcomes[schedule_id] = "updated"
    return outcomes


def build_sheets_sync_schedule() -> Schedule:
    """Builds the canonical Sheets sync fan-out schedule (every 2 minutes, overlap SKIP)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            SheetsSyncFanoutWorkflow.run,
            SheetsSyncFanoutInput(),
            id="sheets-sync-fanout-run",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=timedelta(minutes=2))],
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


def build_sheets_reconcile_schedule() -> Schedule:
    """Builds the canonical nightly Sheets drift reconcile schedule (02:00 Asia/Karachi, overlap SKIP)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            SheetsReconcileFanoutWorkflow.run,
            SheetsReconcileFanoutInput(),
            id="sheets-reconcile-nightly-run",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            cron_expressions=[SHEETS_RECONCILE_CRON],
            time_zone_name=SHEETS_SCHEDULE_TZ,
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_sheets_schedules(client: Client) -> dict[str, str]:
    """
    Idempotently creates or updates both Google Sheets Temporal Schedules:
    - `sheets-sync-fanout` (every 2 minutes, overlap SKIP)
    - `sheets-reconcile-nightly` (02:00 Asia/Karachi daily, overlap SKIP)
    """
    desired_schedules: dict[str, Schedule] = {
        SHEETS_SYNC_FANOUT_SCHEDULE_ID: build_sheets_sync_schedule(),
        SHEETS_RECONCILE_NIGHTLY_SCHEDULE_ID: build_sheets_reconcile_schedule(),
    }
    outcomes: dict[str, str] = {}
    for schedule_id, desired_schedule in desired_schedules.items():
        try:
            await client.create_schedule(schedule_id, desired_schedule)
            logger.info("Created Temporal Schedule '%s' (%s).", schedule_id, SHEETS_SCHEDULE_TZ)
            outcomes[schedule_id] = "created"
        except ScheduleAlreadyRunningError:
            handle = client.get_schedule_handle(schedule_id)

            async def _updater(
                _input: ScheduleUpdateInput,
                _sched: Schedule = desired_schedule,
            ) -> ScheduleUpdate:
                return ScheduleUpdate(schedule=_sched)

            await handle.update(_updater)
            logger.info(
                "Updated existing Temporal Schedule '%s' (%s).",
                schedule_id,
                SHEETS_SCHEDULE_TZ,
            )
            outcomes[schedule_id] = "updated"
    return outcomes


def build_stuck_leave_sweeper_schedule() -> Schedule:
    """Builds the canonical stuck-leave sweeper schedule (every 15 minutes, overlap SKIP)."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            StuckLeaveRequestSweeperWorkflow.run,
            StuckLeaveSweeperInput(),
            id="stuck-leave-sweeper-run",
            task_queue=settings.TEMPORAL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=STUCK_LEAVE_SWEEPER_INTERVAL)],
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_stuck_leave_sweeper_schedule(client: Client) -> str:
    """
    Idempotently creates or updates the 15-minute `stuck-leave-sweeper` Temporal Schedule
    (guarded by `settings.LEAVE_SWEEPER_ENABLED`).
    """
    if not settings.LEAVE_SWEEPER_ENABLED:
        logger.info(
            "Skipping Temporal Schedule '%s' (LEAVE_SWEEPER_ENABLED=false).",
            STUCK_LEAVE_SWEEPER_SCHEDULE_ID,
        )
        return "disabled"

    desired_schedule = build_stuck_leave_sweeper_schedule()
    try:
        await client.create_schedule(STUCK_LEAVE_SWEEPER_SCHEDULE_ID, desired_schedule)
        logger.info(
            "Created Temporal Schedule '%s' (every 15 minutes, overlap SKIP).",
            STUCK_LEAVE_SWEEPER_SCHEDULE_ID,
        )
        return "created"
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(STUCK_LEAVE_SWEEPER_SCHEDULE_ID)

        async def _updater(_input: ScheduleUpdateInput) -> ScheduleUpdate:
            return ScheduleUpdate(schedule=desired_schedule)

        await handle.update(_updater)
        logger.info(
            "Updated existing Temporal Schedule '%s' (every 15 minutes, overlap SKIP).",
            STUCK_LEAVE_SWEEPER_SCHEDULE_ID,
        )
        return "updated"


async def run_worker() -> None:
    logger.info("Initializing Agentic HR Background Worker...")
    logger.info(f"Environment: {settings.ENVIRONMENT}")
    logger.info(f"Temporal Host: {settings.TEMPORAL_ADDRESS}")
    logger.info(f"Task Queue: {settings.TEMPORAL_TASK_QUEUE}")
    logger.info(f"Fake Integrations Mode: {settings.USE_FAKE_INTEGRATIONS}")

    try:
        logger.info(
            "Connecting to Temporal server at %s (namespace=%s, tls=%s)...",
            settings.TEMPORAL_ADDRESS,
            settings.TEMPORAL_NAMESPACE,
            settings.TEMPORAL_TLS_ENABLED,
        )
        client = await connect_temporal_client(settings)
        logger.info("Successfully connected to Temporal server.")
    except Exception as exc:
        logger.error(
            f"Failed to connect to Temporal server at {settings.TEMPORAL_ADDRESS}: {exc}\n"
            "Ensure the Temporal container is running: 'docker-compose up -d temporal'"
        )
        sys.exit(1)

    try:
        await ensure_daily_document_expiry_schedule(client)
    except Exception as exc:
        logger.warning(
            "Could not register Temporal Schedule '%s' at startup (continuing worker): %s",
            DAILY_DOCUMENT_EXPIRY_SCHEDULE_ID,
            exc,
        )

    try:
        await ensure_leave_accrual_schedules(client)
    except Exception as exc:
        logger.warning(
            "Could not register Stage 6 leave accrual schedules at startup (continuing worker): %s",
            exc,
        )

    try:
        await ensure_sheets_schedules(client)
    except Exception as exc:
        logger.warning(
            "Could not register Google Sheets fan-out schedules at startup (continuing worker): %s",
            exc,
        )

    try:
        await ensure_stuck_leave_sweeper_schedule(client)
    except Exception as exc:
        logger.warning(
            "Could not register Temporal Schedule '%s' at startup (continuing worker): %s",
            STUCK_LEAVE_SWEEPER_SCHEDULE_ID,
            exc,
        )

    # Build & validate the production OutboxEventRouter at worker startup (P1-12)
    production_router = build_production_outbox_router(session_factory=AsyncSessionLocal)
    production_router.assert_required_handlers_registered()

    worker = Worker(
        client,
        task_queue=settings.TEMPORAL_TASK_QUEUE,
        workflows=list(PRODUCTION_WORKFLOWS),
        activities=list(PRODUCTION_ACTIVITIES),
    )

    outbox_worker = OutboxPublisherWorker(
        session_factory=AsyncSessionLocal,
        dispatcher=get_default_dispatcher(),
    )

    logger.info(f"Worker registered for task queue '{settings.TEMPORAL_TASK_QUEUE}'.")
    logger.info(
        "Registered Workflows: %s",
        ", ".join(wf.__name__ for wf in PRODUCTION_WORKFLOWS),
    )

    stop_event = asyncio.Event()

    def handle_signal(*_args: object) -> None:
        logger.info("Termination signal received. Shutting down worker gracefully...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle_signal)
        except NotImplementedError:
            signal.signal(sig, handle_signal)

    logger.info("Worker started and listening for workflow executions.")

    try:
        await outbox_worker.start()
        worker_task = asyncio.create_task(worker.run())
        await stop_event.wait()
        logger.info("Stopping worker task...")
        worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)
    except asyncio.CancelledError:
        pass
    finally:
        await outbox_worker.stop()
        await asyncio.to_thread(flush_and_shutdown_observability, 5.0)
        logger.info("Temporal and Outbox workers shut down cleanly.")


def main() -> None:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        logger.info("Worker exited via keyboard interrupt.")
        sys.exit(0)


if __name__ == "__main__":
    main()
