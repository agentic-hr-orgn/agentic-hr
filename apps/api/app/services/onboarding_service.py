"""
Onboarding Wizard State, Readiness & Launch Service for Agentic HR Core (Stage 4 Prompt 2).

Key Invariants:
- Resumable per-tenant state across Steps 1..5 with Stage 6 structure_config placeholders
  (`leave_rules`, `weekends` defaulting to `["Saturday", "Sunday"]`, `holidays`).
- Immutable dict/list assignment when updating JSONB columns so SQLAlchemy always flushes changes.
- Pass 2 Transaction Invariant in `launch_tenant`:
  Phase 1 commits `onboarding_state.is_live = True`, `launched_at` (`Asia/Karachi`),
  `audit_logs`, `sheets_sync_queue`, and `outbox_events` BEFORE dispatching external
  employee invitation emails via `EmailDeliveryService.send_email`.
- CRITICAL RLS Transaction Boundary:
  Immediately re-establishes transaction-local `set_tenant_context(...)` after Phase 1 commit
  and after every per-employee commit in Phase 2 so PostgreSQL RLS never fails closed.
"""

import copy
import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.idempotency import (
    IdempotencyConflictError,
    IdempotencyGate,
    IdempotencyPayloadMismatchError,
    compute_payload_hash,
)
from app.core.timezones import DEFAULT_TIMEZONE, normalize_to_timezone, validate_iana_timezone
from app.integrations.base import GmailDeliveryError
from app.models.connector import ConnectorCredential
from app.models.department import Department
from app.models.employee import Employee
from app.models.idempotency import IdempotencyRecord
from app.models.leave import WorkWeek
from app.models.onboarding_state import OnboardingState
from app.models.policy_document import PolicyDocument
from app.models.sheets import SheetsSyncQueue, TenantSpreadsheet
from app.models.tenant import set_tenant_context
from app.models.tenant_entity import Tenant
from app.schemas.onboarding import (
    DEFAULT_LEAVE_RULES,
    DEFAULT_WEEKENDS,
    OnboardingLaunchResponse,
    OnboardingReadinessCounts,
    OnboardingReadinessResponse,
    OnboardingStateResponse,
    OnboardingStepSaveRequest,
)
from app.services.audit_service import write_audit
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    CredentialNotFoundError,
    ReadOnlyConnectorError,
)
from app.services.email_delivery_service import EmailDeliveryService, RecipientBlockedError
from app.services.leave_config_service import LeaveConfigService
from app.services.outbox_service import enqueue_outbox_event
from app.services.sheets_sync_service import SheetsSyncService

logger = logging.getLogger("agentic_hr.services.onboarding")


def _default_structure_config() -> dict[str, Any]:
    """Returns a fresh copy of the default Stage 6 structure_config placeholders."""
    return {
        "leave_rules": copy.deepcopy(DEFAULT_LEAVE_RULES),
        "weekends": list(DEFAULT_WEEKENDS),
        "holidays": [],
    }


_LEAVE_RULE_KEYS: tuple[str, ...] = (
    "annual_days",
    "sick_days",
    "casual_days",
    "carry_forward_max",
)
_PAID_ALLOWANCE_RULE_KEYS: tuple[str, ...] = (
    "annual_days",
    "sick_days",
    "casual_days",
)
_MAX_LEAVE_RULE_DAYS = Decimal(365)
_MIN_LEAVE_RULE_DAYS = Decimal(0)


def _parse_leave_rule_decimal(rule_key: str, raw_val: Any) -> Decimal:
    """Strictly parses a numeric leave rule value within [0, 365] (rejects bools/strings/NaN)."""
    if raw_val is None or isinstance(raw_val, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"INVALID_LEAVE_RULE_VALUE: structure_config.leave_rules.{rule_key} "
                "must be a numeric value between 0 and 365."
            ),
        )
    if not isinstance(raw_val, (int, float, Decimal)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"INVALID_LEAVE_RULE_VALUE: structure_config.leave_rules.{rule_key} "
                "must be a numeric value between 0 and 365."
            ),
        )
    try:
        dec_val = Decimal(str(raw_val))
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"INVALID_LEAVE_RULE_VALUE: structure_config.leave_rules.{rule_key} "
                "must be a valid finite number."
            ),
        ) from exc
    if not dec_val.is_finite():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"INVALID_LEAVE_RULE_VALUE: structure_config.leave_rules.{rule_key} "
                "must be a finite number."
            ),
        )
    if dec_val < _MIN_LEAVE_RULE_DAYS or dec_val > _MAX_LEAVE_RULE_DAYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"LEAVE_RULES_OUT_OF_RANGE: structure_config.leave_rules.{rule_key} "
                "must be between 0 and 365 days."
            ),
        )
    return dec_val


def _validate_onboarding_leave_rules(
    incoming_cfg: dict[str, Any] | None,
    merged_cfg: dict[str, Any],
    *,
    request_confirm_zero: bool,
) -> None:
    """
    Validates onboarding `structure_config.leave_rules` numeric bounds and per-request
    `confirm_zero_allowance` confirmation (P3-26) before mutating onboarding_state.
    """
    incoming_rules: dict[str, Any] = {}
    if isinstance(incoming_cfg, dict) and "leave_rules" in incoming_cfg:
        raw_rules = incoming_cfg["leave_rules"]
        if not isinstance(raw_rules, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="INVALID_LEAVE_RULES: structure_config.leave_rules must be a JSON object.",
            )
        incoming_rules = raw_rules

    for key in _LEAVE_RULE_KEYS:
        if key in incoming_rules:
            dec_val = _parse_leave_rule_decimal(key, incoming_rules[key])
            if (
                key in _PAID_ALLOWANCE_RULE_KEYS
                and dec_val == _MIN_LEAVE_RULE_DAYS
                and not request_confirm_zero
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"ZERO_ALLOWANCE_NOT_CONFIRMED: Setting {key} to 0 requires "
                        "confirm_zero_allowance=true."
                    ),
                )

    merged_rules = merged_cfg.get("leave_rules")
    if isinstance(merged_rules, dict):
        parsed_merged: dict[str, Decimal] = {}
        for key in _LEAVE_RULE_KEYS:
            if key in merged_rules:
                parsed_merged[key] = _parse_leave_rule_decimal(key, merged_rules[key])
        if (
            "carry_forward_max" in parsed_merged
            and "annual_days" in parsed_merged
            and parsed_merged["carry_forward_max"] > parsed_merged["annual_days"]
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "CARRY_FORWARD_EXCEEDS_ANNUAL: carry_forward_max cannot exceed annual_days."
                ),
            )


def _merge_structure_config(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Produces a brand-new merged structure_config dict preserving Stage 6 placeholders
    (`leave_rules`, `weekends` defaulting to `["Saturday", "Sunday"]`, `holidays`).
    Never persists transient `confirm_zero_allowance` confirmation flags in JSONB.
    """
    merged = _default_structure_config()
    if isinstance(existing, dict):
        for k, v in existing.items():
            if k == "confirm_zero_allowance":
                continue
            if k == "leave_rules" and isinstance(v, dict):
                clean_existing_rules = {
                    rk: copy.deepcopy(rv) for rk, rv in v.items() if rk != "confirm_zero_allowance"
                }
                merged["leave_rules"] = {**merged["leave_rules"], **clean_existing_rules}
            else:
                merged[k] = copy.deepcopy(v)

    if isinstance(incoming, dict):
        for k, v in incoming.items():
            if k == "confirm_zero_allowance":
                continue
            if k == "leave_rules" and isinstance(v, dict):
                clean_incoming_rules = {
                    rk: copy.deepcopy(rv) for rk, rv in v.items() if rk != "confirm_zero_allowance"
                }
                merged["leave_rules"] = {**merged["leave_rules"], **clean_incoming_rules}
            elif k == "weekends":
                merged["weekends"] = (
                    list(v) if isinstance(v, list) and v else list(DEFAULT_WEEKENDS)
                )
            elif k == "holidays":
                merged["holidays"] = copy.deepcopy(v) if isinstance(v, list) else []
            else:
                merged[k] = copy.deepcopy(v)

    if not merged.get("weekends"):
        merged["weekends"] = list(DEFAULT_WEEKENDS)
    merged.pop("confirm_zero_allowance", None)
    if isinstance(merged.get("leave_rules"), dict):
        merged["leave_rules"].pop("confirm_zero_allowance", None)
    return merged


class OnboardingService:
    """Orchestrates tenant onboarding wizard progress, readiness checks, and Go-Live launch."""

    @staticmethod
    async def get_or_create_state(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        actor_id: UUID | str | None = None,
    ) -> OnboardingState:
        """Returns the tenant's onboarding_state record, creating defaults at Step 1 if absent."""
        t_id = UUID(str(tenant_id))
        stmt = select(OnboardingState).where(OnboardingState.tenant_id == t_id)
        state = (await session.execute(stmt)).scalar_one_or_none()
        if state:
            if (
                not isinstance(state.structure_config, dict)
                or "weekends" not in state.structure_config
            ):
                state.structure_config = _merge_structure_config(state.structure_config, None)
                await session.flush()
            return state

        actor_uuid = UUID(str(actor_id)) if actor_id else None
        state = OnboardingState(
            tenant_id=t_id,
            current_step=1,
            completed_steps=[],
            business_type=None,
            structure_config=_default_structure_config(),
            is_live=False,
            launched_at=None,
            updated_by=actor_uuid,
        )
        session.add(state)
        await session.flush()
        return state

    @staticmethod
    async def resolve_tenant_timezone(
        session: AsyncSession,
        tenant_id: UUID | str,
        *,
        structure_config: dict[str, Any] | None = None,
    ) -> str:
        """
        Resolves the tenant's validated IANA timezone using the canonical precedence:
        WorkWeek.timezone (if non-default or onboarding unset) ->
        OnboardingState.structure_config["timezone"] -> WorkWeek.timezone -> Asia/Karachi.
        """
        t_id = UUID(str(tenant_id))

        ww_tz: str | None = None
        raw_ww_tz = (
            await session.execute(
                select(WorkWeek.timezone).where(WorkWeek.tenant_id == t_id).limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(raw_ww_tz, str) and raw_ww_tz.strip():
            try:
                ww_tz = validate_iana_timezone(raw_ww_tz)
            except ValueError:
                logger.warning("Invalid WorkWeek.timezone for tenant_id=%s; ignoring value", t_id)

        raw_cfg = structure_config
        if raw_cfg is None:
            raw_cfg = (
                await session.execute(
                    select(OnboardingState.structure_config)
                    .where(OnboardingState.tenant_id == t_id)
                    .limit(1)
                )
            ).scalar_one_or_none()

        onb_tz: str | None = None
        if isinstance(raw_cfg, dict):
            raw_onb_tz = raw_cfg.get("timezone")
            if isinstance(raw_onb_tz, str) and raw_onb_tz.strip():
                try:
                    onb_tz = validate_iana_timezone(raw_onb_tz)
                except ValueError:
                    logger.warning(
                        "Invalid onboarding_state timezone for tenant_id=%s; ignoring value",
                        t_id,
                    )

        if ww_tz is not None and (ww_tz != DEFAULT_TIMEZONE or onb_tz is None):
            return ww_tz
        if onb_tz is not None:
            return onb_tz
        if ww_tz is not None:
            return ww_tz
        return DEFAULT_TIMEZONE

    @classmethod
    async def to_state_response(
        cls,
        session: AsyncSession,
        state: OnboardingState,
    ) -> OnboardingStateResponse:
        """Serializes OnboardingState with launched_at formatted in the tenant's resolved timezone."""
        tz_name = await cls.resolve_tenant_timezone(
            session,
            state.tenant_id,
            structure_config=state.structure_config
            if isinstance(state.structure_config, dict)
            else None,
        )
        resp = OnboardingStateResponse.model_validate(state)
        resp._resolved_timezone = tz_name
        return resp

    @classmethod
    async def save_step(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        step: int,
        payload: OnboardingStepSaveRequest,
        actor_id: UUID | str | None = None,
    ) -> OnboardingStateResponse:
        """
        Validates step 1..5, persists step progress and structure_config (assigning new JSONB
        list/dict instances), updates completed_steps, and writes an immutable audit log entry.
        """
        if step < 1 or step > 5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid onboarding step '{step}'. Step must be between 1 and 5.",
            )

        t_id = UUID(str(tenant_id))
        state = await cls.get_or_create_state(session, tenant_id=t_id, actor_id=actor_id)

        if state.is_live:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "ONBOARDING_ALREADY_LIVE: Onboarding wizard configuration is locked after "
                    "launch. Use /api/v1/leave/config and /api/v1/settings for post-launch edits."
                ),
            )

        incoming_cfg = payload.structure_config
        incoming_rules = (
            incoming_cfg.get("leave_rules")
            if isinstance(incoming_cfg, dict) and isinstance(incoming_cfg.get("leave_rules"), dict)
            else None
        )
        request_confirm_zero = (
            payload.confirm_zero_allowance is True
            or (
                isinstance(incoming_cfg, dict)
                and incoming_cfg.get("confirm_zero_allowance") is True
            )
            or (
                isinstance(incoming_rules, dict)
                and incoming_rules.get("confirm_zero_allowance") is True
            )
        )

        # Always assign brand-new dict & list objects so SQLAlchemy flushes JSONB updates
        # (and strip transient confirm_zero_allowance before saving).
        candidate_cfg = _merge_structure_config(state.structure_config, incoming_cfg)
        _validate_onboarding_leave_rules(
            incoming_cfg,
            candidate_cfg,
            request_confirm_zero=request_confirm_zero,
        )

        if payload.business_type is not None:
            clean_bt = payload.business_type.strip()
            state.business_type = clean_bt or None

        state.structure_config = candidate_cfg

        existing_steps = [int(s) for s in (state.completed_steps or []) if isinstance(s, int)]
        state.completed_steps = sorted(set(existing_steps + [step]))

        if payload.current_step is not None:
            state.current_step = payload.current_step
        elif payload.advance_step:
            state.current_step = min(5, max(state.current_step, step + 1))

        if actor_id:
            state.updated_by = UUID(str(actor_id))
        state.updated_at = datetime.now(UTC)

        await session.flush()

        if step == 3:
            changed_rule_keys = (
                {k for k in _LEAVE_RULE_KEYS if k in incoming_rules}
                if incoming_rules is not None
                else set()
            )
            await LeaveConfigService.sync_from_onboarding_step3(
                session,
                tenant_id=t_id,
                structure_config=state.structure_config,
                actor_id=actor_id,
                confirm_zero_allowance=request_confirm_zero,
                zero_check_keys=changed_rule_keys,
            )

        await write_audit(
            session,
            action="onboarding.step_saved",
            target_type="onboarding_state",
            target_id=state.id,
            details={
                "step": step,
                "current_step": state.current_step,
                "completed_steps": list(state.completed_steps),
                "business_type": state.business_type,
            },
            actor_id=actor_id,
            tenant_id=t_id,
        )

        return await cls.to_state_response(session, state)

    @staticmethod
    async def compute_readiness(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
    ) -> OnboardingReadinessResponse:
        """
        Deterministically computes Step 5 readiness checklist:
        - connectors_ok: active writable unpaused Google connector credential exists
        - policies_ok: COUNT(non-archived policies with ingestion_status='indexed' or lifecycle_status='active') >= 1
        - departments_ok: COUNT(departments) >= 1
        - employees_ok: COUNT(employees) >= 1
        - can_go_live: all 4 true
        - sheets_registered: informational non-blocking flag for active tenant_spreadsheets rows
        """
        t_id = UUID(str(tenant_id))

        connectors_count = int(
            (
                await session.execute(
                    select(func.count(ConnectorCredential.id)).where(
                        ConnectorCredential.tenant_id == t_id,
                        ConnectorCredential.provider == "google",
                        ConnectorCredential.status == "connected",
                        ConnectorCredential.is_read_only.is_(False),
                        ConnectorCredential.jobs_paused.is_(False),
                    )
                )
            ).scalar()
            or 0
        )
        policies_count = int(
            (
                await session.execute(
                    select(func.count(PolicyDocument.id)).where(
                        PolicyDocument.tenant_id == t_id,
                        PolicyDocument.lifecycle_status != "archived",
                        or_(
                            PolicyDocument.ingestion_status == "indexed",
                            PolicyDocument.lifecycle_status == "active",
                        ),
                    )
                )
            ).scalar()
            or 0
        )
        departments_count = int(
            (
                await session.execute(
                    select(func.count(Department.id)).where(Department.tenant_id == t_id)
                )
            ).scalar()
            or 0
        )
        employees_count = int(
            (
                await session.execute(
                    select(func.count(Employee.id)).where(Employee.tenant_id == t_id)
                )
            ).scalar()
            or 0
        )
        sheets_count = int(
            (
                await session.execute(
                    select(func.count(TenantSpreadsheet.id)).where(
                        TenantSpreadsheet.tenant_id == t_id,
                        TenantSpreadsheet.status == "active",
                    )
                )
            ).scalar()
            or 0
        )

        connectors_ok = connectors_count >= 1
        policies_ok = policies_count >= 1
        departments_ok = departments_count >= 1
        employees_ok = employees_count >= 1
        can_go_live = connectors_ok and policies_ok and departments_ok and employees_ok
        sheets_registered = sheets_count >= 1

        missing_items: list[str] = []
        if not connectors_ok:
            missing_items.append(
                "Connect an active, writable Google Workspace credential "
                "(status 'connected', read-only disabled, jobs unpaused)."
            )
        if not policies_ok:
            missing_items.append(
                "Upload and index at least one corporate policy document (Step 2)."
            )
        if not departments_ok:
            missing_items.append("Create at least one organizational department (Step 3).")
        if not employees_ok:
            missing_items.append("Add at least one employee to the directory (Step 4).")

        return OnboardingReadinessResponse(
            connectors_ok=connectors_ok,
            policies_ok=policies_ok,
            departments_ok=departments_ok,
            employees_ok=employees_ok,
            can_go_live=can_go_live,
            sheets_registered=sheets_registered,
            counts=OnboardingReadinessCounts(
                connectors=connectors_count,
                policies=policies_count,
                departments=departments_count,
                employees=employees_count,
            ),
            missing_items=missing_items,
        )

    @classmethod
    async def launch_tenant(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        actor_id: UUID | str,
        clerk_user_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> OnboardingLaunchResponse:
        """
        Launches the tenant workspace:
        1. Evaluates readiness; fails with HTTP 400 (ONBOARDING_NOT_READY) if can_go_live is False.
        2. Phase 1 (Domain Transaction): Marks onboarding_state.is_live=True, sets launched_at
           in Asia/Karachi, enqueues employees into sheets_sync_queue, writes outbox & audit log,
           and COMMITS before any external connector call (Pass 2 invariant).
        3. Phase 2 (Post-Commit External Dispatch): Immediately re-establishes transaction-local
           RLS context via set_tenant_context, dispatches per-employee invitation emails with
           idempotency key `onboarding-invite-{tenant_id}-{employee_id}`, re-establishes RLS after
           each commit, and gracefully skips failed/read-only/expired connector sends without
           leaving the launch IdempotencyRecord stuck in 'started'.
        """
        t_id = UUID(str(tenant_id))
        actor_uuid = UUID(str(actor_id))

        # 1. Deterministic Readiness Gate (enforced strictly before initial Go-Live;
        # already-live tenants may re-invoke launch idempotently to invite newly added staff)
        state = await cls.get_or_create_state(session, tenant_id=t_id, actor_id=actor_uuid)
        readiness = await cls.compute_readiness(session, tenant_id=t_id)
        if not state.is_live and not readiness.can_go_live:
            missing_summary = "; ".join(readiness.missing_items)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"ONBOARDING_NOT_READY: Cannot launch tenant. Missing prerequisites: {missing_summary}",
            )

        effective_key = (idempotency_key or "").strip() or None
        payload_hash = compute_payload_hash({"tenant_id": str(t_id), "action": "onboarding.launch"})

        gate_record_id: UUID | None = None
        if effective_key:
            try:
                async with IdempotencyGate(
                    session=session,
                    tenant_id=t_id,
                    operation="onboarding.launch",
                    idempotency_key=effective_key,
                    payload_hash=payload_hash,
                ) as gate:
                    if gate.is_replay:
                        return OnboardingLaunchResponse.model_validate(gate.response_body)
                    gate_record_id = gate.record.id if gate.record else None
                    # Commit 'started' lock together with Phase 1 domain state below
            except IdempotencyPayloadMismatchError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            except IdempotencyConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc

        # ----------------------------------------------------------------------
        # Phase 1: Domain State Mutation, Sheets Queue, Outbox & Audit -> COMMIT
        # ----------------------------------------------------------------------
        state = await cls.get_or_create_state(session, tenant_id=t_id, actor_id=actor_uuid)
        if state.launched_at is not None:
            launched_utc = (
                state.launched_at.astimezone(UTC)
                if state.launched_at.tzinfo is not None
                else state.launched_at.replace(tzinfo=UTC)
            )
        else:
            launched_utc = datetime.now(UTC)
        state.is_live = True
        state.launched_at = launched_utc
        state.current_step = 5
        existing_steps = [int(s) for s in (state.completed_steps or []) if isinstance(s, int)]
        state.completed_steps = sorted(set(existing_steps + [5]))
        state.updated_by = actor_uuid
        state.updated_at = datetime.now(UTC)
        tenant_tz = await cls.resolve_tenant_timezone(
            session,
            t_id,
            structure_config=state.structure_config
            if isinstance(state.structure_config, dict)
            else None,
        )

        # Resolve tenant display name & department names for invitation templates & Sheets payload
        tenant_row = (
            await session.execute(select(Tenant).where(Tenant.id == t_id))
        ).scalar_one_or_none()
        company_name = tenant_row.name if tenant_row else "Agentic HR Workspace"

        dept_rows = (
            (await session.execute(select(Department).where(Department.tenant_id == t_id)))
            .scalars()
            .all()
        )
        dept_names: dict[UUID, str] = {d.id: d.name for d in dept_rows}

        emp_rows = (
            (
                await session.execute(
                    select(Employee)
                    .where(
                        Employee.tenant_id == t_id,
                        Employee.status.in_(["active", "invited", "on_leave"]),
                    )
                    .order_by(Employee.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

        # Check already-queued onboarding launch rows to keep sheets_sync_queue idempotent
        existing_queued_ids = set(
            (
                await session.execute(
                    select(SheetsSyncQueue.entity_id).where(
                        SheetsSyncQueue.tenant_id == t_id,
                        SheetsSyncQueue.entity_type == "employee",
                        SheetsSyncQueue.action == "onboarding_launch",
                    )
                )
            )
            .scalars()
            .all()
        )

        # Snapshot employee metadata before commit so Phase 2 never touches expired ORM objects
        employee_snapshots: list[dict[str, str]] = []
        sheets_queued = 0
        for emp in emp_rows:
            dept_name = (
                dept_names.get(emp.department_id, "General") if emp.department_id else "General"
            )
            emp_id_str = str(emp.id)
            employee_snapshots.append(
                {
                    "id": emp_id_str,
                    "employee_code": emp.employee_code or emp_id_str[:8].upper(),
                    "full_name": emp.full_name,
                    "email": emp.email,
                    "job_title": emp.job_title,
                    "department_name": dept_name,
                    "status": emp.status,
                }
            )
            if emp_id_str not in existing_queued_ids:
                await SheetsSyncService.enqueue_sync(
                    session=session,
                    tenant_id=t_id,
                    entity_type="employee",
                    entity_id=emp_id_str,
                    action="onboarding_launch",
                    purpose="employee_directory",
                    payload={
                        "employee_id": emp.employee_code or emp_id_str[:8].upper(),
                        "name": emp.full_name,
                        "email": emp.email,
                        "department": dept_name,
                        "role": emp.job_title,
                        "status": emp.status,
                    },
                )
                sheets_queued += 1

        launched_iso = normalize_to_timezone(launched_utc, tenant_tz).isoformat()

        await enqueue_outbox_event(
            session=session,
            tenant_id=t_id,
            event_type="onboarding.tenant.launched",
            event_payload={
                "tenant_id": str(t_id),
                "company_name": company_name,
                "launched_at": launched_iso,
                "employees_count": len(employee_snapshots),
                "sheets_queued": sheets_queued,
            },
        )

        await write_audit(
            session,
            action="onboarding.launched",
            target_type="onboarding_state",
            target_id=state.id,
            details={
                "is_live": True,
                "launched_at": launched_iso,
                "employees_count": len(employee_snapshots),
                "sheets_queued": sheets_queued,
            },
            actor_id=actor_uuid,
            tenant_id=t_id,
        )

        # Pass 2 Invariant: Commit all domain writes BEFORE any external connector call!
        await session.commit()
        # CRITICAL RLS Transaction Boundary: Re-establish SET LOCAL app.tenant_id after commit
        await set_tenant_context(session, str(t_id), clerk_user_id)

        # ----------------------------------------------------------------------
        # Phase 2: Post-Commit Per-Employee Invitation Dispatch (Idempotent)
        # ----------------------------------------------------------------------
        invitations_sent = 0
        invitations_skipped = 0

        for snap in employee_snapshots:
            emp_invite_key = f"onboarding-invite-{t_id}-{snap['id']}"
            try:
                await EmailDeliveryService.send_email(
                    session=session,
                    tenant_id=t_id,
                    to_email=snap["email"],
                    template_name="onboarding_invitation",
                    template_variables={
                        "company_name": company_name,
                        "employee_name": snap["full_name"],
                        "job_title": snap["job_title"],
                        "department_name": snap["department_name"],
                        "portal_url": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/",
                    },
                    idempotency_key=emp_invite_key,
                    actor_id=actor_uuid,
                )
                await session.commit()
                await set_tenant_context(session, str(t_id), clerk_user_id)
                invitations_sent += 1
            except ConnectorAuthExpiredError:
                # Pass 2 Circuit-Breaker Invariant: persist needs_reconnect + jobs_paused + audit
                await session.commit()
                await set_tenant_context(session, str(t_id), clerk_user_id)
                invitations_skipped += 1
            except GmailDeliveryError:
                # Persist failed SentMessage + audit without aborting launch
                await session.commit()
                await set_tenant_context(session, str(t_id), clerk_user_id)
                invitations_skipped += 1
            except (ReadOnlyConnectorError, RecipientBlockedError, CredentialNotFoundError) as exc:
                logger.warning(
                    f"Skipping onboarding invitation for employee {snap['id']} in tenant {t_id}: {exc}"
                )
                await session.rollback()
                await set_tenant_context(session, str(t_id), clerk_user_id)
                invitations_skipped += 1
            except Exception:
                logger.exception(
                    f"Unexpected error dispatching onboarding invitation for {snap['id']}"
                )
                await session.rollback()
                await set_tenant_context(session, str(t_id), clerk_user_id)
                invitations_skipped += 1

        response = OnboardingLaunchResponse(
            status="launched",
            is_live=True,
            launched_at=launched_iso,
            invitations_sent=invitations_sent,
            invitations_skipped=invitations_skipped,
            sheets_queued=sheets_queued,
            readiness=readiness,
        )

        # Finalize IdempotencyGate record under restored RLS context
        if gate_record_id is not None:
            await set_tenant_context(session, str(t_id), clerk_user_id)
            idem_rec = (
                await session.execute(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.tenant_id == t_id,
                        IdempotencyRecord.id == gate_record_id,
                    )
                )
            ).scalar_one_or_none()
            if idem_rec is not None:
                idem_rec.status = "completed"
                idem_rec.response_code = 200
                idem_rec.response_body = response.model_dump(mode="json")
                await session.commit()
                await set_tenant_context(session, str(t_id), clerk_user_id)

        return response
