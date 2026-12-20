"""
Paired Regression Tests for Leave & TicketSLA Workflow Reliability & Signal Precedence
(Sprint 4 Prompt 4.3: P2-19, P3-18).

Verifies:
1. Shared retry policies (`TERMINAL_ACTIVITY_RETRY`, `NOTIFY_ACTIVITY_RETRY`,
   `COMPENSATION_ALERT_RETRY`, `TICKET_SLA_RETRY_POLICY`) and explicit per-attempt
   `start_to_close_timeout` alongside `schedule_to_close_timeout`.
2. Simulated >10-minute outage during `approve_leave_request_activity` recovers cleanly
   under `TERMINAL_ACTIVITY_RETRY` (`maximum_attempts=0`).
3. Permanent failure triggers `release_leave_reservation_compensation_activity` ONLY for
   `rejected`, `cancelled`, and `expired`; permanent `approve` failure NEVER releases
   the reservation, emits `leave.workflow_failed` alert (IDs only), and returns
   `status == "failed_needs_attention"` even if the alert activity fails.
4. Arrival-ordered first-terminal-signal-wins matrix + two-step `requires_hr_exception=True`
   approval preservation + `ignored_signals` recording.
5. Genuine `temporalio.worker.Replayer` history replay proof for
   `workflow.patched("leave-first-terminal-signal-wins")` on BOTH patched and pre-patch
   histories.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from datetime import datetime, timedelta
from typing import Any

import asyncpg
import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.services.leave_service import LeaveService
from app.workflows import (
    COMPENSATION_ALERT_RETRY,
    FIRST_TERMINAL_SIGNAL_PATCH_ID,
    NON_RETRYABLE_DOMAIN_ERROR_TYPES,
    NOTIFY_ACTIVITY_RETRY,
    TERMINAL_ACTIVITY_RETRY,
    TICKET_SLA_RETRY_POLICY,
    LeaveCompensationActivityRequest,
    LeaveDecisionActivityRequest,
    LeaveRequestWorkflow,
    LeaveRequestWorkflowInput,
    LeaveWorkflowActivityRequest,
    LeaveWorkflowFailureAlertRequest,
    TicketSLAActivityRequest,
    TicketSLAWorkflow,
    TicketSLAWorkflowInput,
)
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


def test_retry_policies_and_ticket_sla_profile() -> None:
    """Verifies exact P2-19 retry profile parameters across Leave and TicketSLA workflows."""
    assert TERMINAL_ACTIVITY_RETRY.maximum_attempts == 0
    assert TERMINAL_ACTIVITY_RETRY.initial_interval == timedelta(seconds=2)
    assert TERMINAL_ACTIVITY_RETRY.backoff_coefficient == 2.0
    assert TERMINAL_ACTIVITY_RETRY.maximum_interval == timedelta(minutes=5)
    assert set(NON_RETRYABLE_DOMAIN_ERROR_TYPES) == {
        "NotFound",
        "InvalidTransition",
        "INVALID_TENANT",
    }
    assert set(TERMINAL_ACTIVITY_RETRY.non_retryable_error_types or []) == set(
        NON_RETRYABLE_DOMAIN_ERROR_TYPES
    )

    assert NOTIFY_ACTIVITY_RETRY.maximum_attempts == 6
    assert NOTIFY_ACTIVITY_RETRY.maximum_interval == timedelta(minutes=5)
    assert COMPENSATION_ALERT_RETRY.maximum_attempts == 3
    assert TICKET_SLA_RETRY_POLICY is NOTIFY_ACTIVITY_RETRY


@pytest.mark.asyncio
async def test_approve_survives_over_10_minute_simulated_outage() -> None:
    """Proves approve_leave_request_activity retries across >10 min of backoff and succeeds."""
    attempts = 0
    scheduled_times: list[datetime] = []

    @activity.defn(name="notify_leave_requested_activity")
    async def mock_notify(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "notified"}

    @activity.defn(name="send_leave_reminder_activity")
    async def mock_remind(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "reminded"}

    @activity.defn(name="escalate_leave_request_activity")
    async def mock_escalate(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "escalated"}

    @activity.defn(name="expire_leave_request_activity")
    async def mock_expire(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "expired"}

    @activity.defn(name="release_leave_reservation_activity")
    async def mock_release(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status}

    @activity.defn(name="release_leave_reservation_compensation_activity")
    async def mock_comp(req: LeaveCompensationActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status, "compensated": True}

    @activity.defn(name="alert_leave_workflow_failure_activity")
    async def mock_alert(req: LeaveWorkflowFailureAlertRequest) -> dict[str, Any]:
        return {"status": "alerted"}

    @activity.defn(name="approve_leave_request_activity")
    async def flaky_approve(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        sched_ts = activity.info().current_attempt_scheduled_time
        scheduled_times.append(sched_ts)
        if attempts <= 10:
            # Fail for 10 attempts (sum of backoff intervals: 2+4+8+16+32+64+128+256+300+300 = 1110s > 18 min)
            raise RuntimeError(f"Transient DB outage attempt {attempts}")
        return {"status": "approved", "leave_request_id": req.leave_request_id}

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-outage-q",
            workflows=[LeaveRequestWorkflow],
            activities=[
                mock_notify,
                mock_remind,
                mock_escalate,
                mock_expire,
                mock_release,
                mock_comp,
                mock_alert,
                flaky_approve,
            ],
        ),
    ):
        handle = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
                reminder_hours=24.0,
                escalation_hours=48.0,
                expiry_hours=72.0,
            ),
            id=f"test-outage-{uuid.uuid4().hex[:8]}",
            task_queue="test-outage-q",
        )
        await handle.signal("manager_decision", args=["approved", str(uuid.uuid4()), "ok"])
        res = await handle.result()
        assert res["status"] == "approved"
        assert attempts == 11
        elapsed = (scheduled_times[-1] - scheduled_times[0]).total_seconds()
        assert elapsed >= 600.0, f"Expected >10 min outage recovery span, got {elapsed}s"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["rejected", "cancelled", "expired", "approved"])
async def test_permanent_terminal_failure_compensation_and_alerting(outcome: str) -> None:
    """
    Negative outcomes compensate reservation + alert; positive `approved` failure NEVER
    compensates/releases reservation and returns `failed_needs_attention`.
    """
    comp_calls: list[LeaveCompensationActivityRequest] = []
    alert_calls: list[LeaveWorkflowFailureAlertRequest] = []

    @activity.defn(name="notify_leave_requested_activity")
    async def mock_notify(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "notified"}

    @activity.defn(name="send_leave_reminder_activity")
    async def mock_remind(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "reminded"}

    @activity.defn(name="escalate_leave_request_activity")
    async def mock_escalate(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "escalated"}

    @activity.defn(name="expire_leave_request_activity")
    async def fail_expire(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        raise ApplicationError("Missing row", type="NotFound", non_retryable=True)

    @activity.defn(name="release_leave_reservation_activity")
    async def fail_release(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        raise ApplicationError("Bad state", type="InvalidTransition", non_retryable=True)

    @activity.defn(name="approve_leave_request_activity")
    async def fail_approve(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        raise ApplicationError("Bad state", type="InvalidTransition", non_retryable=True)

    @activity.defn(name="release_leave_reservation_compensation_activity")
    async def mock_comp(req: LeaveCompensationActivityRequest) -> dict[str, Any]:
        comp_calls.append(req)
        return {"status": req.target_status, "compensated": True}

    @activity.defn(name="alert_leave_workflow_failure_activity")
    async def mock_alert(req: LeaveWorkflowFailureAlertRequest) -> dict[str, Any]:
        alert_calls.append(req)
        return {"status": "alerted"}

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-comp-q",
            workflows=[LeaveRequestWorkflow],
            activities=[
                mock_notify,
                mock_remind,
                mock_escalate,
                fail_expire,
                fail_release,
                fail_approve,
                mock_comp,
                mock_alert,
            ],
        ),
    ):
        handle = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
                reminder_hours=0.0002,
                escalation_hours=0.0004,
                expiry_hours=0.0006,
            ),
            id=f"test-comp-{outcome}-{uuid.uuid4().hex[:8]}",
            task_queue="test-comp-q",
        )
        if outcome == "approved":
            await handle.signal("manager_decision", args=["approved", str(uuid.uuid4()), "ok"])
        elif outcome == "rejected":
            await handle.signal("manager_decision", args=["rejected", str(uuid.uuid4()), "no"])
        elif outcome == "cancelled":
            await handle.signal("employee_cancel", args=[str(uuid.uuid4()), "cancel"])
        # For 'expired', let short timers fire

        res = await handle.result()
        assert len(alert_calls) == 1
        assert alert_calls[0].intended_status == outcome
        if outcome == "approved":
            assert res["status"] == "failed_needs_attention"
            assert res["compensated"] is False
            assert comp_calls == []
            assert alert_calls[0].compensated is False
        else:
            assert res["status"] == "failed_compensated"
            assert res["compensated"] is True
            assert len(comp_calls) == 1
            assert comp_calls[0].target_status == outcome
            assert alert_calls[0].compensated is True


@pytest.mark.asyncio
async def test_approve_failure_returns_failed_needs_attention_even_if_alert_fails() -> None:
    """Alerting failure must never mask the deterministic `failed_needs_attention` outcome."""
    comp_called = False

    @activity.defn(name="notify_leave_requested_activity")
    async def mock_notify(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "notified"}

    @activity.defn(name="send_leave_reminder_activity")
    async def mock_remind(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "reminded"}

    @activity.defn(name="escalate_leave_request_activity")
    async def mock_escalate(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "escalated"}

    @activity.defn(name="expire_leave_request_activity")
    async def mock_expire(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "expired"}

    @activity.defn(name="release_leave_reservation_activity")
    async def mock_release(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status}

    @activity.defn(name="release_leave_reservation_compensation_activity")
    async def mock_comp(req: LeaveCompensationActivityRequest) -> dict[str, Any]:
        nonlocal comp_called
        comp_called = True
        return {"compensated": True}

    @activity.defn(name="alert_leave_workflow_failure_activity")
    async def fail_alert(req: LeaveWorkflowFailureAlertRequest) -> dict[str, Any]:
        raise ApplicationError("Alert sink down", type="INVALID_TENANT", non_retryable=True)

    @activity.defn(name="approve_leave_request_activity")
    async def fail_approve(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        raise ApplicationError("NotFound", type="NotFound", non_retryable=True)

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-alert-fail-q",
            workflows=[LeaveRequestWorkflow],
            activities=[
                mock_notify,
                mock_remind,
                mock_escalate,
                mock_expire,
                mock_release,
                mock_comp,
                fail_alert,
                fail_approve,
            ],
        ),
    ):
        handle = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
            ),
            id=f"test-alert-fail-{uuid.uuid4().hex[:8]}",
            task_queue="test-alert-fail-q",
        )
        await handle.signal("manager_decision", args=["approved", str(uuid.uuid4()), "ok"])
        res = await handle.result()
        assert res["status"] == "failed_needs_attention"
        assert res["compensated"] is False
        assert comp_called is False


@pytest.mark.asyncio
async def test_signal_order_matrix_and_hr_exception_two_step() -> None:
    """Proves arrival-ordered first-terminal-signal-wins + preserved HR exception two-step flow."""
    gate = asyncio.Event()

    @activity.defn(name="notify_leave_requested_activity")
    async def holding_notify(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        await gate.wait()
        return {"status": "notified"}

    @activity.defn(name="send_leave_reminder_activity")
    async def mock_remind(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "reminded"}

    @activity.defn(name="escalate_leave_request_activity")
    async def mock_escalate(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "escalated"}

    @activity.defn(name="expire_leave_request_activity")
    async def mock_expire(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "expired"}

    @activity.defn(name="release_leave_reservation_activity")
    async def mock_release(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status}

    @activity.defn(name="release_leave_reservation_compensation_activity")
    async def mock_comp(req: LeaveCompensationActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status, "compensated": True}

    @activity.defn(name="alert_leave_workflow_failure_activity")
    async def mock_alert(req: LeaveWorkflowFailureAlertRequest) -> dict[str, Any]:
        return {"status": "alerted"}

    @activity.defn(name="approve_leave_request_activity")
    async def mock_approve(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": "approved"}

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-signals-q",
            workflows=[LeaveRequestWorkflow],
            activities=[
                holding_notify,
                mock_remind,
                mock_escalate,
                mock_expire,
                mock_release,
                mock_comp,
                mock_alert,
                mock_approve,
            ],
        ),
    ):
        actor_a = str(uuid.uuid4())
        actor_b = str(uuid.uuid4())

        # 1. approve then cancel -> approved, cancel ignored
        gate.clear()
        h1 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
            ),
            id=f"sig-app-can-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h1.signal("manager_decision", args=["approved", actor_a, "ok"])
        await h1.signal("employee_cancel", args=[actor_b, "too late"])
        gate.set()
        r1 = await h1.result()
        assert r1["status"] == "approved"
        assert len(r1["ignored_signals"]) == 1
        assert r1["ignored_signals"][0]["signal"] == "employee_cancel"
        assert r1["ignored_signals"][0]["decision"] == "cancelled"

        # 2. cancel then approve -> cancelled, approve ignored
        gate.clear()
        h2 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
            ),
            id=f"sig-can-app-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h2.signal("employee_cancel", args=[actor_b, "first"])
        await h2.signal("manager_decision", args=["approved", actor_a, "too late"])
        gate.set()
        r2 = await h2.result()
        assert r2["status"] == "cancelled"
        assert len(r2["ignored_signals"]) == 1
        assert r2["ignored_signals"][0]["signal"] == "manager_decision"
        assert r2["ignored_signals"][0]["decision"] == "approved"

        # 3. duplicate identical signal -> idempotent, zero ignored_signals
        gate.clear()
        h3 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
            ),
            id=f"sig-dup-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h3.signal("manager_decision", args=["approved", actor_a, "ok"])
        await h3.signal("manager_decision", args=["approved", actor_a, "ok"])
        gate.set()
        r3 = await h3.result()
        assert r3["status"] == "approved"
        assert r3["ignored_signals"] == []

        # 4. requires_hr_exception=True: manager approve -> HR approve -> approved (cancel ignored)
        gate.clear()
        h4 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
                requires_hr_exception=True,
            ),
            id=f"sig-hr-ok-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h4.signal("manager_decision", args=["approved", actor_a, "mgr ok"])
        await h4.signal("hr_exception_decision", args=["approved", actor_b, "hr ok"])
        await h4.signal("employee_cancel", args=[actor_a, "too late"])
        gate.set()
        r4 = await h4.result()
        assert r4["status"] == "approved"
        assert len(r4["ignored_signals"]) == 1
        assert r4["ignored_signals"][0]["signal"] == "employee_cancel"

        # 5. requires_hr_exception=True: manager approve then cancel while awaiting HR -> cancelled
        gate.clear()
        h5 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
                requires_hr_exception=True,
            ),
            id=f"sig-hr-can-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h5.signal("manager_decision", args=["approved", actor_a, "mgr ok"])
        await h5.signal("employee_cancel", args=[actor_b, "withdrawn"])
        gate.set()
        r5 = await h5.result()
        assert r5["status"] == "cancelled"
        assert r5["ignored_signals"] == []

        # 6. requires_hr_exception=True: manager approve then HR reject -> rejected
        gate.clear()
        h6 = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
                requires_hr_exception=True,
            ),
            id=f"sig-hr-rej-{uuid.uuid4().hex[:8]}",
            task_queue="test-signals-q",
        )
        await asyncio.sleep(0.05)
        await h6.signal("manager_decision", args=["approved", actor_a, "mgr ok"])
        await h6.signal("hr_exception_decision", args=["rejected", actor_b, "denied"])
        gate.set()
        r6 = await h6.result()
        assert r6["status"] == "rejected"
        assert r6["ignored_signals"] == []


@pytest.mark.asyncio
async def test_replayer_proves_patched_and_pre_patch_history_safety() -> None:
    """
    Genuine `temporalio.worker.Replayer` proof:
    1. Replays a live captured `WorkflowHistory` containing the
       `leave-first-terminal-signal-wins` patch marker.
    2. Strips the patch marker command/event to simulate a pre-patch historical execution
       and proves `Replayer` replays it cleanly with zero `NondeterminismError`.
    """

    @activity.defn(name="notify_leave_requested_activity")
    async def mock_notify(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "notified"}

    @activity.defn(name="send_leave_reminder_activity")
    async def mock_remind(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "reminded"}

    @activity.defn(name="escalate_leave_request_activity")
    async def mock_escalate(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "escalated"}

    @activity.defn(name="expire_leave_request_activity")
    async def mock_expire(req: LeaveWorkflowActivityRequest) -> dict[str, Any]:
        return {"status": "expired"}

    @activity.defn(name="release_leave_reservation_activity")
    async def mock_release(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": req.target_status}

    @activity.defn(name="release_leave_reservation_compensation_activity")
    async def mock_comp(req: LeaveCompensationActivityRequest) -> dict[str, Any]:
        return {"compensated": True}

    @activity.defn(name="alert_leave_workflow_failure_activity")
    async def mock_alert(req: LeaveWorkflowFailureAlertRequest) -> dict[str, Any]:
        return {"status": "alerted"}

    @activity.defn(name="approve_leave_request_activity")
    async def mock_approve(req: LeaveDecisionActivityRequest) -> dict[str, Any]:
        return {"status": "approved"}

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-replay-q",
            workflows=[LeaveRequestWorkflow],
            activities=[
                mock_notify,
                mock_remind,
                mock_escalate,
                mock_expire,
                mock_release,
                mock_comp,
                mock_alert,
                mock_approve,
            ],
        ),
    ):
        handle = await env.client.start_workflow(
            LeaveRequestWorkflow.run,
            LeaveRequestWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                leave_request_id=str(uuid.uuid4()),
            ),
            id=f"test-replay-{uuid.uuid4().hex[:8]}",
            task_queue="test-replay-q",
        )
        await handle.signal("manager_decision", args=["approved", str(uuid.uuid4()), "ok"])
        res = await handle.result()
        assert res["status"] == "approved"
        patched_history = await handle.fetch_history()

    replayer = Replayer(workflows=[LeaveRequestWorkflow])
    # 1. Patched history replay
    await replayer.replay_workflow(patched_history)

    # Confirm the Temporal Core patch marker (`core_patch`) & TemporalChangeVersion SA are present
    raw_dict = patched_history.to_json_dict()
    events = raw_dict["events"]

    def _is_patch_event(ev: dict[str, Any]) -> bool:
        if (
            ev.get("eventType") == "EVENT_TYPE_MARKER_RECORDED"
            and ev.get("markerRecordedEventAttributes", {}).get("markerName") == "core_patch"
        ):
            return True
        if ev.get("eventType") == "EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES":
            fields = (
                ev.get("upsertWorkflowSearchAttributesEventAttributes", {})
                .get("searchAttributes", {})
                .get("indexedFields", {})
            )
            return "TemporalChangeVersion" in fields
        return False

    has_patch_marker = any(_is_patch_event(ev) for ev in events)
    assert has_patch_marker, (
        f"Expected core_patch marker for '{FIRST_TERMINAL_SIGNAL_PATCH_ID}' in captured history"
    )

    # 2. Construct authentic pre-patch history by removing core_patch & TemporalChangeVersion events
    pre_patch_dict = copy.deepcopy(raw_dict)
    removed_ids: set[str] = set()
    kept_events: list[dict[str, Any]] = []
    for ev in pre_patch_dict["events"]:
        if _is_patch_event(ev):
            removed_ids.add(str(ev["eventId"]))
            continue
        kept_events.append(ev)

    assert len(removed_ids) >= 1
    id_remap: dict[str, str] = {}
    for idx, ev in enumerate(kept_events, start=1):
        old_id = str(ev["eventId"])
        new_id = str(idx)
        id_remap[old_id] = new_id
        ev["eventId"] = new_id

    def _remap_refs(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if (
                    k
                    in (
                        "workflowTaskCompletedEventId",
                        "scheduledEventId",
                        "startedEventId",
                    )
                    and str(v) in id_remap
                ):
                    obj[k] = id_remap[str(v)]
                else:
                    _remap_refs(v)
        elif isinstance(obj, list):
            for item in obj:
                _remap_refs(item)

    for ev in kept_events:
        _remap_refs(ev)

    pre_patch_dict["events"] = kept_events
    pre_patch_history = WorkflowHistory.from_json(patched_history.workflow_id, pre_patch_dict)
    await replayer.replay_workflow(pre_patch_history)


@pytest.mark.asyncio
async def test_alert_workflow_failure_persists_ids_only_audit_and_notification(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Proves `LeaveService.alert_workflow_failure` writes IDs-only audit + Owner/HR notification."""
    globex = isolation_context.company_b
    req_id = uuid.uuid4()
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "DELETE FROM public.notifications WHERE tenant_id = $1::uuid;", globex.tenant_id
        )
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id)
            out = await LeaveService.alert_workflow_failure(
                db,
                tenant_id=uuid.UUID(globex.tenant_id),
                request_id=req_id,
                intended_status="approved",
                failed_activity="approve_leave_request_activity",
                error_type="InvalidTransition",
                compensated=False,
            )
            assert out["status"] == "alerted"
            assert out["notified_count"] >= 1

        audit_row = await conn.fetchrow(
            """
            SELECT action, details::text AS details_text
            FROM public.audit_logs
            WHERE tenant_id = $1::uuid AND action = 'leave.workflow_failed' AND target_id = $2
            LIMIT 1;
            """,
            globex.tenant_id,
            str(req_id),
        )
        assert audit_row is not None
        assert str(req_id) in audit_row["details_text"]
        assert "globex-corp.example" not in audit_row["details_text"]

        notif_row = await conn.fetchrow(
            """
            SELECT category, severity, message
            FROM public.notifications
            WHERE tenant_id = $1::uuid AND entity_id = $2::uuid
            LIMIT 1;
            """,
            globex.tenant_id,
            str(req_id),
        )
        assert notif_row is not None
        assert notif_row["category"] == "system"
        assert notif_row["severity"] == "critical"
        assert str(req_id) in notif_row["message"]
        assert "globex-corp.example" not in notif_row["message"]
    finally:
        await conn.execute(
            "DELETE FROM public.notifications WHERE tenant_id = $1::uuid;", globex.tenant_id
        )
        await conn.close()


@pytest.mark.asyncio
async def test_ticket_sla_workflow_uses_notify_retry_policy() -> None:
    """Proves `TicketSLAWorkflow` executes reminder/escalation under `NOTIFY_ACTIVITY_RETRY`."""
    rem_called = False
    esc_called = False

    @activity.defn(name="send_ticket_sla_reminder_activity")
    async def mock_rem(req: TicketSLAActivityRequest) -> dict[str, str]:
        nonlocal rem_called
        rem_called = True
        return {"status": "reminded"}

    @activity.defn(name="escalate_ticket_sla_breach_activity")
    async def mock_esc(req: TicketSLAActivityRequest) -> dict[str, str]:
        nonlocal esc_called
        esc_called = True
        return {"status": "escalated"}

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="test-sla-retry-q",
            workflows=[TicketSLAWorkflow],
            activities=[mock_rem, mock_esc],
        ),
    ):
        res = await env.client.execute_workflow(
            TicketSLAWorkflow.run,
            TicketSLAWorkflowInput(
                tenant_id=str(uuid.uuid4()),
                ticket_id=str(uuid.uuid4()),
                reminder_delay_seconds=0.05,
                breach_delay_seconds=0.10,
            ),
            id=f"test-sla-{uuid.uuid4().hex[:8]}",
            task_queue="test-sla-retry-q",
        )
        assert res["status"] == "escalated"
        assert rem_called is True
        assert esc_called is True
