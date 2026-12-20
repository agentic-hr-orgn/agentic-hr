"""
Durable Temporal LeaveRequestWorkflow for Agentic HR Core (Stage 6 Prompt 3, Sprint 4 Prompt 4.3).

Strictly sandboxed (`with workflow.unsafe.imports_passed_through():`) with:
- Configurable reminder/escalation/expiry timers for fast deterministic testing.
- `TERMINAL_ACTIVITY_RETRY` (24h `schedule_to_close_timeout`, 60s `start_to_close_timeout`,
  `maximum_attempts=0`) on terminal domain mutations.
- `NOTIFY_ACTIVITY_RETRY` (1h `schedule_to_close_timeout`, 30s `start_to_close_timeout`,
  `maximum_attempts=6`) on notification/reminder/escalation activities.
- `COMPENSATION_ALERT_RETRY` (`maximum_attempts=3`, 30s `start_to_close_timeout`) on
  negative-outcome reservation compensation and IDs-only failure alerting.
- Arrival-ordered first-terminal-signal-wins gated by
  `workflow.patched("leave-first-terminal-signal-wins")`, preserving legitimate two-step
  manager + HR exception approvals when `requires_hr_exception=True`.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from app.workflows.activities import (
        LeaveCompensationActivityRequest,
        LeaveDecisionActivityRequest,
        LeaveWorkflowActivityRequest,
        LeaveWorkflowFailureAlertRequest,
        alert_leave_workflow_failure_activity,
        approve_leave_request_activity,
        escalate_leave_request_activity,
        expire_leave_request_activity,
        notify_leave_requested_activity,
        release_leave_reservation_activity,
        release_leave_reservation_compensation_activity,
        send_leave_reminder_activity,
    )

NON_RETRYABLE_DOMAIN_ERROR_TYPES: tuple[str, ...] = (
    "NotFound",
    "InvalidTransition",
    "INVALID_TENANT",
)

TERMINAL_ACTIVITY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=list(NON_RETRYABLE_DOMAIN_ERROR_TYPES),
)

NOTIFY_ACTIVITY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=6,
    non_retryable_error_types=list(NON_RETRYABLE_DOMAIN_ERROR_TYPES),
)

COMPENSATION_ALERT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
    non_retryable_error_types=list(NON_RETRYABLE_DOMAIN_ERROR_TYPES),
)

# Backward-compatible alias retained for external imports.
LEAVE_ACTIVITY_RETRY_POLICY = NOTIFY_ACTIVITY_RETRY

FIRST_TERMINAL_SIGNAL_PATCH_ID = "leave-first-terminal-signal-wins"


@dataclass
class LeaveRequestWorkflowInput:
    """Workflow input with configurable reminder/escalation/expiry timers and retry windows."""

    tenant_id: str
    leave_request_id: str
    requires_hr_exception: bool = False
    reminder_hours: float = 24.0
    escalation_hours: float = 48.0
    expiry_hours: float = 72.0
    terminal_schedule_to_close_hours: float = 24.0
    notify_schedule_to_close_hours: float = 1.0


def _extract_error_type(exc: ActivityError) -> str:
    cause = exc.cause
    if isinstance(cause, ApplicationError) and cause.type:
        return cause.type
    if cause is not None:
        return type(cause).__name__
    return type(exc).__name__


@workflow.defn
class LeaveRequestWorkflow:
    """
    Durable multi-day leave request lifecycle workflow:
    1. Notify manager via Gmail + in-app (`notify_leave_requested_activity`).
    2. Wait up to `reminder_hours` -> send reminder (`send_leave_reminder_activity`).
    3. Wait up to `escalation_hours - reminder_hours` -> escalate to backup approver
       (`escalate_leave_request_activity`).
    4. Wait up to `expiry_hours - escalation_hours` -> expire & release reservation
       (`expire_leave_request_activity`).
    5. On approval (plus HR exception approved when `requires_hr_exception=True`) ->
       execute single idempotent `approve_leave_request_activity`. Never auto-release
       reservation if approval exhausts retries; emit IDs-only alert and return
       `failed_needs_attention`.
    6. On rejection, cancellation, or expiry -> execute idempotent release/expire activity;
       on failure, run DB-only reservation compensation + IDs-only alert.
    """

    def __init__(self) -> None:
        self._leave_request_id: str = ""
        self._requires_hr_exception: bool = False
        self._initialized_in_run: bool = False
        self._first_signal_wins: bool = False
        self._pre_init_signals: list[tuple[str, dict[str, Any]]] = []
        self._terminal_signal: tuple[str, dict[str, Any]] | None = None
        self._ignored_signals: list[dict[str, Any]] = []

        self._manager_decision: str | None = None
        self._manager_actor: str | None = None
        self._manager_note: str | None = None
        self._hr_decision: str | None = None
        self._hr_actor: str | None = None
        self._hr_note: str | None = None
        self._cancelled: bool = False
        self._cancel_actor: str | None = None
        self._cancel_reason: str | None = None

    def _record_ignored_signal(
        self,
        *,
        signal_name: str,
        incoming_kind: str,
        actor_id: str | None,
    ) -> None:
        entry: dict[str, Any] = {
            "signal": signal_name,
            "decision": incoming_kind,
            "actor_id": actor_id,
        }
        self._ignored_signals.append(entry)
        locked_kind = self._terminal_signal[0] if self._terminal_signal is not None else None
        workflow.logger.warning(
            "Ignoring conflicting signal on leave_request_id=%s "
            "(locked=%s, signal=%s, incoming=%s, actor_id=%s)",
            self._leave_request_id,
            locked_kind,
            signal_name,
            incoming_kind,
            actor_id,
        )

    def _lock_terminal(self, kind: str, payload: dict[str, Any]) -> None:
        if self._terminal_signal is None:
            self._terminal_signal = (kind, payload)

    def _apply_signal(self, signal_name: str, payload: dict[str, Any]) -> None:
        if not self._first_signal_wins:
            # Legacy pre-patch replay behavior (deterministic match against historical runs)
            if signal_name == "manager_decision":
                self._manager_decision = str(payload["decision"]).strip().lower()
                self._manager_actor = payload.get("actor_id")
                self._manager_note = payload.get("note")
            elif signal_name == "hr_exception_decision":
                self._hr_decision = str(payload["decision"]).strip().lower()
                self._hr_actor = payload.get("actor_id")
                self._hr_note = payload.get("note")
            elif signal_name == "employee_cancel":
                self._cancelled = True
                self._cancel_actor = payload.get("actor_id")
                self._cancel_reason = payload.get("note")
            return

        if signal_name == "employee_cancel":
            actor_id = payload.get("actor_id")
            if self._terminal_signal is not None:
                if self._terminal_signal[0] != "cancelled":
                    self._record_ignored_signal(
                        signal_name=signal_name,
                        incoming_kind="cancelled",
                        actor_id=actor_id,
                    )
                return
            self._cancelled = True
            self._cancel_actor = actor_id
            self._cancel_reason = payload.get("note")
            self._lock_terminal(
                "cancelled",
                {"actor_id": actor_id, "note": payload.get("note")},
            )
            return

        decision = str(payload["decision"]).strip().lower()
        actor_id = payload.get("actor_id")
        note = payload.get("note")

        if self._terminal_signal is not None:
            locked_kind = self._terminal_signal[0]
            if decision != locked_kind:
                self._record_ignored_signal(
                    signal_name=signal_name,
                    incoming_kind=decision,
                    actor_id=actor_id,
                )
            return

        if signal_name == "manager_decision":
            self._manager_decision = decision
            self._manager_actor = actor_id
            self._manager_note = note
            if decision == "rejected":
                self._lock_terminal("rejected", {"actor_id": actor_id, "note": note})
            elif decision == "approved" and (
                (not self._requires_hr_exception) or (self._hr_decision == "approved")
            ):
                self._lock_terminal(
                    "approved",
                    {
                        "actor_id": actor_id or self._hr_actor,
                        "note": note if note is not None else self._hr_note,
                    },
                )
            return

        if signal_name == "hr_exception_decision":
            self._hr_decision = decision
            self._hr_actor = actor_id
            self._hr_note = note
            if decision == "rejected":
                self._lock_terminal("rejected", {"actor_id": actor_id, "note": note})
            elif decision == "approved" and self._manager_decision == "approved":
                self._lock_terminal(
                    "approved",
                    {
                        "actor_id": self._manager_actor or actor_id,
                        "note": self._manager_note if self._manager_note is not None else note,
                    },
                )

    def _enqueue_or_apply_signal(self, signal_name: str, payload: dict[str, Any]) -> None:
        if not self._initialized_in_run:
            self._pre_init_signals.append((signal_name, payload))
            return
        self._apply_signal(signal_name, payload)

    @workflow.signal
    def manager_decision(
        self,
        decision: str,
        decided_by: str,
        note: str | None = None,
    ) -> None:
        self._enqueue_or_apply_signal(
            "manager_decision",
            {"decision": decision, "actor_id": decided_by, "note": note},
        )

    @workflow.signal
    def hr_exception_decision(
        self,
        decision: str,
        decided_by: str,
        note: str | None = None,
    ) -> None:
        self._enqueue_or_apply_signal(
            "hr_exception_decision",
            {"decision": decision, "actor_id": decided_by, "note": note},
        )

    @workflow.signal
    def employee_cancel(self, actor_id: str, reason: str | None = None) -> None:
        self._enqueue_or_apply_signal(
            "employee_cancel",
            {"actor_id": actor_id, "note": reason},
        )

    def _is_resolved(self, requires_hr_exception: bool) -> bool:
        if self._first_signal_wins:
            return self._terminal_signal is not None
        if self._cancelled:
            return True
        if self._manager_decision == "rejected":
            return True
        if self._hr_decision == "rejected":
            return True
        if self._manager_decision == "approved":
            return (not requires_hr_exception) or (self._hr_decision == "approved")
        return False

    def _with_ignored_signals(self, result: dict[str, Any]) -> dict[str, Any]:
        out = dict(result)
        out["ignored_signals"] = list(self._ignored_signals)
        return out

    @workflow.run
    async def run(self, inp: LeaveRequestWorkflowInput) -> dict[str, Any]:
        self._leave_request_id = inp.leave_request_id
        self._requires_hr_exception = inp.requires_hr_exception
        self._first_signal_wins = workflow.patched(FIRST_TERMINAL_SIGNAL_PATCH_ID)
        self._initialized_in_run = True

        if self._pre_init_signals:
            pending = self._pre_init_signals
            self._pre_init_signals = []
            for sig_name, sig_payload in pending:
                self._apply_signal(sig_name, sig_payload)

        req_base = LeaveWorkflowActivityRequest(
            tenant_id=inp.tenant_id,
            leave_request_id=inp.leave_request_id,
            reminder_kind="24h",
        )
        notify_schedule_timeout = timedelta(
            hours=max(float(inp.notify_schedule_to_close_hours), 0.001)
        )
        terminal_schedule_timeout = timedelta(
            hours=max(float(inp.terminal_schedule_to_close_hours), 0.001)
        )

        # 1. Notify assigned manager immediately (best-effort; must not abort decision lifecycle)
        try:
            await workflow.execute_activity(
                notify_leave_requested_activity,
                req_base,
                start_to_close_timeout=timedelta(seconds=30),
                schedule_to_close_timeout=notify_schedule_timeout,
                retry_policy=NOTIFY_ACTIVITY_RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning(
                "notify_leave_requested_activity failed for leave_request_id=%s (error_type=%s)",
                inp.leave_request_id,
                _extract_error_type(exc),
            )

        # 2. Wait up to reminder_hours (24h default)
        if not self._is_resolved(inp.requires_hr_exception):
            try:
                await workflow.wait_condition(
                    lambda: self._is_resolved(inp.requires_hr_exception),
                    timeout=timedelta(hours=max(inp.reminder_hours, 0.0001)),
                )
            except TimeoutError:
                if not self._is_resolved(inp.requires_hr_exception):
                    try:
                        await workflow.execute_activity(
                            send_leave_reminder_activity,
                            req_base,
                            start_to_close_timeout=timedelta(seconds=30),
                            schedule_to_close_timeout=notify_schedule_timeout,
                            retry_policy=NOTIFY_ACTIVITY_RETRY,
                        )
                    except ActivityError as exc:
                        workflow.logger.warning(
                            "send_leave_reminder_activity failed for leave_request_id=%s "
                            "(error_type=%s)",
                            inp.leave_request_id,
                            _extract_error_type(exc),
                        )

        # 3. Wait up to escalation_hours (48h default)
        if not self._is_resolved(inp.requires_hr_exception):
            esc_delta = max(inp.escalation_hours - inp.reminder_hours, 0.0001)
            try:
                await workflow.wait_condition(
                    lambda: self._is_resolved(inp.requires_hr_exception),
                    timeout=timedelta(hours=esc_delta),
                )
            except TimeoutError:
                if not self._is_resolved(inp.requires_hr_exception):
                    try:
                        await workflow.execute_activity(
                            escalate_leave_request_activity,
                            req_base,
                            start_to_close_timeout=timedelta(seconds=30),
                            schedule_to_close_timeout=notify_schedule_timeout,
                            retry_policy=NOTIFY_ACTIVITY_RETRY,
                        )
                    except ActivityError as exc:
                        workflow.logger.warning(
                            "escalate_leave_request_activity failed for leave_request_id=%s "
                            "(error_type=%s)",
                            inp.leave_request_id,
                            _extract_error_type(exc),
                        )

        # 4. Wait up to expiry_hours (72h default)
        if not self._is_resolved(inp.requires_hr_exception):
            exp_delta = max(inp.expiry_hours - inp.escalation_hours, 0.0001)
            try:
                await workflow.wait_condition(
                    lambda: self._is_resolved(inp.requires_hr_exception),
                    timeout=timedelta(hours=exp_delta),
                )
            except TimeoutError:
                if not self._is_resolved(inp.requires_hr_exception):
                    try:
                        exp_res = await workflow.execute_activity(
                            expire_leave_request_activity,
                            req_base,
                            start_to_close_timeout=timedelta(seconds=60),
                            schedule_to_close_timeout=terminal_schedule_timeout,
                            retry_policy=TERMINAL_ACTIVITY_RETRY,
                        )
                        return self._with_ignored_signals(exp_res)
                    except ActivityError as exc:
                        err_type = _extract_error_type(exc)
                        compensated = False
                        try:
                            comp_res = await workflow.execute_activity(
                                release_leave_reservation_compensation_activity,
                                LeaveCompensationActivityRequest(
                                    tenant_id=inp.tenant_id,
                                    leave_request_id=inp.leave_request_id,
                                    target_status="expired",
                                    actor_id=None,
                                    note="Reservation released by failure compensation (expired).",
                                ),
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=COMPENSATION_ALERT_RETRY,
                            )
                            compensated = bool(comp_res.get("compensated", False))
                        except ActivityError as comp_exc:
                            workflow.logger.error(
                                "Compensation failed for leave_request_id=%s (error_type=%s)",
                                inp.leave_request_id,
                                _extract_error_type(comp_exc),
                            )
                        try:
                            await workflow.execute_activity(
                                alert_leave_workflow_failure_activity,
                                LeaveWorkflowFailureAlertRequest(
                                    tenant_id=inp.tenant_id,
                                    leave_request_id=inp.leave_request_id,
                                    intended_status="expired",
                                    failed_activity="expire_leave_request_activity",
                                    error_type=err_type,
                                    compensated=compensated,
                                ),
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=COMPENSATION_ALERT_RETRY,
                            )
                        except ActivityError as alert_exc:
                            workflow.logger.error(
                                "Failure alert failed for leave_request_id=%s (error_type=%s)",
                                inp.leave_request_id,
                                _extract_error_type(alert_exc),
                            )
                        return self._with_ignored_signals(
                            {
                                "status": "failed_compensated"
                                if compensated
                                else "failed_needs_attention",
                                "intended_status": "expired",
                                "leave_request_id": inp.leave_request_id,
                                "compensated": compensated,
                                "error_type": err_type,
                            }
                        )

        # 5. Determine terminal outcome (arrival-ordered when patched, legacy check order otherwise)
        if self._first_signal_wins and self._terminal_signal is not None:
            terminal_kind, terminal_payload = self._terminal_signal
            actor_id = terminal_payload.get("actor_id")
            note = terminal_payload.get("note")
        elif self._cancelled:
            terminal_kind = "cancelled"
            actor_id = self._cancel_actor
            note = self._cancel_reason
        elif self._manager_decision == "rejected" or self._hr_decision == "rejected":
            terminal_kind = "rejected"
            actor_id = self._hr_actor if self._hr_decision == "rejected" else self._manager_actor
            note = self._hr_note if self._hr_decision == "rejected" else self._manager_note
        else:
            terminal_kind = "approved"
            actor_id = self._manager_actor or self._hr_actor
            note = self._manager_note or self._hr_note

        # 6. Execute terminal idempotent activity with compensation (negative only) & alerting
        if terminal_kind in ("cancelled", "rejected"):
            try:
                rel_res = await workflow.execute_activity(
                    release_leave_reservation_activity,
                    LeaveDecisionActivityRequest(
                        tenant_id=inp.tenant_id,
                        leave_request_id=inp.leave_request_id,
                        target_status=terminal_kind,
                        actor_id=actor_id,
                        note=note,
                    ),
                    start_to_close_timeout=timedelta(seconds=60),
                    schedule_to_close_timeout=terminal_schedule_timeout,
                    retry_policy=TERMINAL_ACTIVITY_RETRY,
                )
                return self._with_ignored_signals(rel_res)
            except ActivityError as exc:
                err_type = _extract_error_type(exc)
                compensated = False
                try:
                    comp_res = await workflow.execute_activity(
                        release_leave_reservation_compensation_activity,
                        LeaveCompensationActivityRequest(
                            tenant_id=inp.tenant_id,
                            leave_request_id=inp.leave_request_id,
                            target_status=terminal_kind,
                            actor_id=actor_id,
                            note=note,
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=COMPENSATION_ALERT_RETRY,
                    )
                    compensated = bool(comp_res.get("compensated", False))
                except ActivityError as comp_exc:
                    workflow.logger.error(
                        "Compensation failed for leave_request_id=%s (error_type=%s)",
                        inp.leave_request_id,
                        _extract_error_type(comp_exc),
                    )
                try:
                    await workflow.execute_activity(
                        alert_leave_workflow_failure_activity,
                        LeaveWorkflowFailureAlertRequest(
                            tenant_id=inp.tenant_id,
                            leave_request_id=inp.leave_request_id,
                            intended_status=terminal_kind,
                            failed_activity="release_leave_reservation_activity",
                            error_type=err_type,
                            compensated=compensated,
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=COMPENSATION_ALERT_RETRY,
                    )
                except ActivityError as alert_exc:
                    workflow.logger.error(
                        "Failure alert failed for leave_request_id=%s (error_type=%s)",
                        inp.leave_request_id,
                        _extract_error_type(alert_exc),
                    )
                return self._with_ignored_signals(
                    {
                        "status": "failed_compensated" if compensated else "failed_needs_attention",
                        "intended_status": terminal_kind,
                        "leave_request_id": inp.leave_request_id,
                        "compensated": compensated,
                        "error_type": err_type,
                    }
                )

        # Positive approval outcome: NEVER auto-release reservation on failure!
        try:
            app_res = await workflow.execute_activity(
                approve_leave_request_activity,
                LeaveDecisionActivityRequest(
                    tenant_id=inp.tenant_id,
                    leave_request_id=inp.leave_request_id,
                    target_status="approved",
                    actor_id=actor_id,
                    note=note,
                ),
                start_to_close_timeout=timedelta(seconds=60),
                schedule_to_close_timeout=terminal_schedule_timeout,
                retry_policy=TERMINAL_ACTIVITY_RETRY,
            )
            return self._with_ignored_signals(app_res)
        except ActivityError as exc:
            err_type = _extract_error_type(exc)
            try:
                await workflow.execute_activity(
                    alert_leave_workflow_failure_activity,
                    LeaveWorkflowFailureAlertRequest(
                        tenant_id=inp.tenant_id,
                        leave_request_id=inp.leave_request_id,
                        intended_status="approved",
                        failed_activity="approve_leave_request_activity",
                        error_type=err_type,
                        compensated=False,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=COMPENSATION_ALERT_RETRY,
                )
            except ActivityError as alert_exc:
                workflow.logger.error(
                    "Failure alert failed for leave_request_id=%s (error_type=%s)",
                    inp.leave_request_id,
                    _extract_error_type(alert_exc),
                )
            return self._with_ignored_signals(
                {
                    "status": "failed_needs_attention",
                    "intended_status": "approved",
                    "leave_request_id": inp.leave_request_id,
                    "compensated": False,
                    "error_type": err_type,
                }
            )
