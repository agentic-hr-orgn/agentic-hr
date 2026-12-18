"""
Relocated Stage 1/2 Demo Workflows & Activities (Test-Only, P3-15).

These symbols were removed from the production Temporal worker and FastAPI surface and
relocated strictly under `tests/support/` so existing Temporal integration tests continue
to exercise worker restart, signal queueing, fake-mode boundaries, and privacy invariants.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from app.core.dev_identities import (
        DEFAULT_CANDIDATE1_EMAIL,
        get_hm_email,
        get_recruiter_email,
    )
    from app.core.temporal import ApprovalDecisionSignal
    from app.integrations.base import CalendarEvent, EmailMessage
    from app.integrations.factory import get_calendar_service, get_email_service
    from app.workflows.activities import (
        _LEGACY_STAGE1_DEMO_TENANT_ID,
        _require_fake_integrations,
    )
    from app.workflows.approval_workflow import ApprovalOutcome, wait_for_approval


@activity.defn
async def greeting_activity(name: str) -> str:
    """Test-only demo activity returning a formatted workflow greeting."""
    activity.logger.info(f"Executing greeting_activity for: {name}")
    return f"Hello from Agentic HR Temporal Workflow, {name}!"


@activity.defn
async def send_welcome_notification(
    candidate_name: str,
    candidate_email: str,
) -> dict[str, Any]:
    """Test-only demo onboarding notification routed strictly through FakeGmailService."""
    _require_fake_integrations("send_welcome_notification")
    activity.logger.info("Executing send_welcome_notification")
    email_service = get_email_service(_LEGACY_STAGE1_DEMO_TENANT_ID)

    message = EmailMessage(
        to_email=candidate_email,
        subject="Welcome to Agentic HR Platform - Application Received",
        body_text=(
            f"Dear {candidate_name},\n\n"
            "Thank you for submitting your profile. Your application has been ingested "
            "into our autonomous recruiting workflow (DocuVerify & Screener).\n\n"
            "Best regards,\nRecruitment Team\nAcme Tech Solutions"
        ),
        sender_email=get_recruiter_email(),
    )

    result = await email_service.send_email(message)
    activity.logger.info(
        f"Email notification result: {result.get('status')} (fake={result.get('fake')})"
    )
    return dict(result)


@activity.defn
async def schedule_interview_activity(
    candidate_name: str,
    candidate_email: str,
) -> dict[str, Any]:
    """Test-only demo activity scheduling an interview via FakeCalendarService."""
    _require_fake_integrations("schedule_interview_activity")
    activity.logger.info(f"Executing schedule_interview_activity for {candidate_name}")
    calendar_service = get_calendar_service(_LEGACY_STAGE1_DEMO_TENANT_ID)

    start_time = datetime.now(UTC) + timedelta(days=2)
    end_time = start_time + timedelta(minutes=45)

    event = CalendarEvent(
        title=f"Technical Assessment Interview - {candidate_name}",
        start_time=start_time,
        end_time=end_time,
        attendees=[
            candidate_email,
            get_hm_email(),
            get_recruiter_email(),
        ],
        description="Autonomous initial candidate screening and rubric evaluation discussion.",
        location="Google Meet",
    )

    result = await calendar_service.create_event(event)
    details = result.get("details")
    hangout_link = details.get("hangout_link") if isinstance(details, dict) else None
    activity.logger.info(f"Calendar event result: {result.get('status')} (meet={hangout_link})")
    return dict(result)


@activity.defn
async def execute_dummy_approved_action_activity(approval_id: str) -> dict[str, Any]:
    """Test-only downstream action for an approved dummy approval request."""
    activity.logger.info(f"Executing approved business action for approval {approval_id}")
    return {
        "status": "SUCCESS",
        "action": "APPROVED_ACTION_EXECUTED",
        "approval_id": approval_id,
        "executed_at": datetime.now(UTC).isoformat(),
    }


@activity.defn
async def execute_dummy_rejected_action_activity(approval_id: str) -> dict[str, Any]:
    """Test-only downstream cleanup action for a rejected dummy approval request."""
    activity.logger.info(f"Executing rejected cleanup action for approval {approval_id}")
    return {
        "status": "SUCCESS",
        "action": "REJECTED_CLEANUP_EXECUTED",
        "approval_id": approval_id,
        "executed_at": datetime.now(UTC).isoformat(),
    }


@workflow.defn(sandboxed=False)
class SampleOnboardingWorkflow:
    """Test-only Stage 1 sample onboarding workflow."""

    @workflow.run
    async def run(
        self,
        candidate_name: str = "Alex Mercer",
        candidate_email: str = DEFAULT_CANDIDATE1_EMAIL,
    ) -> dict[str, Any]:
        workflow.logger.info("Starting SampleOnboardingWorkflow")

        greeting = await workflow.execute_activity(
            greeting_activity,
            candidate_name,
            start_to_close_timeout=timedelta(seconds=10),
        )
        email_result = await workflow.execute_activity(
            send_welcome_notification,
            args=[candidate_name, candidate_email],
            start_to_close_timeout=timedelta(seconds=10),
        )
        calendar_result = await workflow.execute_activity(
            schedule_interview_activity,
            args=[candidate_name, candidate_email],
            start_to_close_timeout=timedelta(seconds=10),
        )

        workflow.logger.info(
            f"SampleOnboardingWorkflow completed successfully for {candidate_name}"
        )
        return {
            "status": "COMPLETED",
            "workflow": "SampleOnboardingWorkflow",
            "candidate_name": candidate_name,
            "candidate_email": candidate_email,
            "greeting": greeting,
            "email_dispatch": email_result,
            "calendar_event": calendar_result,
            "fake_integrations": True,
        }


@dataclass
class DummyWorkflowInput:
    """Input parameters for initiating DummyApprovalWorkflow in tests."""

    workflow_id: str
    approval_id: str
    tenant_id: str


@workflow.defn(sandboxed=False)
class DummyApprovalWorkflow:
    """Test-only Stage 2 Phase 7 approval lifecycle workflow."""

    def __init__(self) -> None:
        self.status: str = "WAITING_FOR_APPROVAL"
        self.outcome: dict[str, Any] | None = None
        self.pending_signals: list[ApprovalDecisionSignal] = []
        self.decision_signal: ApprovalDecisionSignal | None = None
        self.side_effects_executed: int = 0

    @workflow.signal(name="approval_decision_signal")
    def receive_signal(self, signal: ApprovalDecisionSignal) -> None:
        if self.side_effects_executed > 0:
            workflow.logger.warning(
                f"Ignoring duplicate signal on DummyApprovalWorkflow for {signal.approval_id}"
            )
            return
        self.pending_signals.append(signal)
        if self.decision_signal is None:
            self.decision_signal = signal
        workflow.logger.info(
            f"DummyApprovalWorkflow received decision signal '{signal.action}' for "
            f"{signal.approval_id} by {signal.decided_by}"
        )

    @workflow.query(name="get_status")
    def get_status(self) -> str:
        return self.status

    @workflow.query(name="get_outcome")
    def get_outcome(self) -> dict[str, Any] | None:
        return self.outcome

    @workflow.run
    async def run(self, input_data: DummyWorkflowInput) -> dict[str, Any]:
        workflow.logger.info(
            f"DummyApprovalWorkflow started: id={input_data.workflow_id}, "
            f"approval_id={input_data.approval_id}"
        )
        self.status = "WAITING_FOR_APPROVAL"

        def _get_signal() -> ApprovalDecisionSignal | None:
            if self.pending_signals:
                return self.pending_signals[0]
            return self.decision_signal

        def _reset_signal() -> None:
            if self.pending_signals:
                self.pending_signals.pop(0)
                self.decision_signal = self.pending_signals[0] if self.pending_signals else None
            else:
                self.decision_signal = None

        decision_outcome: ApprovalOutcome = await wait_for_approval(
            approval_id=input_data.approval_id,
            tenant_id=input_data.tenant_id,
            wait_fn=lambda: len(self.pending_signals) > 0 or self.decision_signal is not None,
            get_signal_fn=_get_signal,
            reset_signal_fn=_reset_signal,
        )
        self.pending_signals.clear()
        self.decision_signal = None

        workflow.logger.info(
            f"DummyApprovalWorkflow resumed: approval {input_data.approval_id} "
            f"received decision '{decision_outcome.status}'"
        )

        if self.side_effects_executed > 0:
            workflow.logger.warning("Side effects already executed; ignoring duplicate execution.")
            return self.outcome or {"status": "COMPLETED", "outcome": decision_outcome.status}

        self.side_effects_executed += 1

        if decision_outcome.status == "approved":
            side_effect = await workflow.execute_activity(
                execute_dummy_approved_action_activity,
                args=[input_data.approval_id],
                start_to_close_timeout=timedelta(seconds=10),
            )
            self.status = "COMPLETED_APPROVED"
            self.outcome = {
                "status": "COMPLETED",
                "outcome": "APPROVED",
                "approval_id": input_data.approval_id,
                "decided_by": decision_outcome.decided_by,
                "decision_reason": decision_outcome.decision_reason,
                "side_effect": side_effect,
            }
            return self.outcome

        if decision_outcome.status == "rejected":
            side_effect = await workflow.execute_activity(
                execute_dummy_rejected_action_activity,
                args=[input_data.approval_id],
                start_to_close_timeout=timedelta(seconds=10),
            )
            self.status = "COMPLETED_REJECTED"
            self.outcome = {
                "status": "COMPLETED",
                "outcome": "REJECTED",
                "approval_id": input_data.approval_id,
                "decided_by": decision_outcome.decided_by,
                "rejection_reason": decision_outcome.decision_reason,
                "side_effect": side_effect,
            }
            return self.outcome

        self.status = f"COMPLETED_{decision_outcome.status.upper()}"
        self.outcome = {
            "status": "COMPLETED",
            "outcome": decision_outcome.status.upper(),
            "approval_id": input_data.approval_id,
            "decided_by": decision_outcome.decided_by,
            "details": decision_outcome.details,
        }
        return self.outcome


DEMO_WORKFLOWS = (
    SampleOnboardingWorkflow,
    DummyApprovalWorkflow,
)

DEMO_ACTIVITIES = (
    greeting_activity,
    send_welcome_notification,
    schedule_interview_activity,
    execute_dummy_approved_action_activity,
    execute_dummy_rejected_action_activity,
)


def register_demo_workflows(worker_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Merges relocated demo workflows and activities into Temporal Worker kwargs for tests."""
    merged = dict(worker_kwargs)

    raw_workflows = merged.get("workflows")
    workflows: list[Any] = list(raw_workflows) if isinstance(raw_workflows, (list, tuple)) else []
    for wf in DEMO_WORKFLOWS:
        if wf not in workflows:
            workflows.append(wf)
    merged["workflows"] = workflows

    raw_activities = merged.get("activities")
    activities: list[Any] = (
        list(raw_activities) if isinstance(raw_activities, (list, tuple)) else []
    )
    for act in DEMO_ACTIVITIES:
        if act not in activities:
            activities.append(act)
    merged["activities"] = activities

    return merged
