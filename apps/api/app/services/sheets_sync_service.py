"""
Google Sheets Registry, One-Way Synchronization, and Authoritative Drift Reconciliation Service.
Complies with ADR 002 (Multi-Tenancy & Forced RLS), ADR 005 (Postgres is Authoritative, Sheets is
Synced View), ADR 006 (drive.file scope least privilege), ADR 011 (Outcome Semantics), and
ADR 012 (Tenant Spreadsheet Registry & 3-Phase Batched Sync Engine).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import check_rate_limit
from app.integrations.factory import get_sheets_service
from app.integrations.google._http import a1_range, validate_spreadsheet_id
from app.models.sheets import SheetsDriftLog, SheetsSyncQueue, TenantSpreadsheet
from app.models.tenant import commit_and_reset_tenant
from app.models.tenant_entity import Tenant
from app.schemas.sheets import SheetsDriftItem, SheetsReconcileResponse, SheetsSyncResponse
from app.services.audit_service import write_audit
from app.services.connector_call_wrapper import execute_connector_call
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorOutcomeUnknownError,
    ConnectorRateLimitError,
    ConnectorService,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
    ReadOnlyConnectorError,
)

logger = logging.getLogger("agentic_hr.sheets_sync")

PURPOSE_EMPLOYEE_DIRECTORY = "employee_directory"
PURPOSE_LEAVE_TRACKER = "leave_tracker"
PURPOSE_ATTENDANCE = "attendance"
PURPOSE_RECRUITMENT_PIPELINE = "recruitment_pipeline"

ALL_SPREADSHEET_PURPOSES: tuple[str, ...] = (
    PURPOSE_EMPLOYEE_DIRECTORY,
    PURPOSE_LEAVE_TRACKER,
    PURPOSE_ATTENDANCE,
    PURPOSE_RECRUITMENT_PIPELINE,
)

PURPOSE_TO_TAB_AND_HEADERS: dict[str, tuple[str, list[str]]] = {
    PURPOSE_EMPLOYEE_DIRECTORY: (
        "Employees",
        ["Employee ID", "Name", "Email", "Department", "Role", "Status", "Sync Key"],
    ),
    PURPOSE_LEAVE_TRACKER: (
        "Leave Tracker",
        [
            "Leave Request ID",
            "Employee ID",
            "Employee Name",
            "Leave Type",
            "Dates",
            "Status",
            "Sync Key",
        ],
    ),
    PURPOSE_ATTENDANCE: (
        "Attendance",
        ["Date / Period", "Employee ID", "Employee Name", "Status", "Source", "Locked", "Sync Key"],
    ),
    PURPOSE_RECRUITMENT_PIPELINE: (
        "Recruitment Pipeline",
        [
            "Application ID",
            "Job Title",
            "Candidate Name",
            "Email",
            "Status",
            "Quick Match",
            "Sync Key",
        ],
    ),
}

_STATUS_DISPLAY_MAP: dict[str, str] = {
    "active": "Active",
    "invited": "Invited",
    "on_leave": "On Leave",
    "terminated": "Terminated",
    "resigned": "Resigned",
    "removed": "Removed",
    "approved": "Approved",
    "pending": "Pending",
    "rejected": "Rejected",
    "cancelled": "Cancelled",
    "expired": "Expired",
    "present": "Present",
    "absent": "Absent",
    "half_day": "Half Day",
    "late": "Late",
    "wfh": "WFH",
    "locked": "Locked",
}

_SYNC_COL_G_PAGE_SIZE = 5000
_RECONCILE_PAGE_SIZE = 1000
_RECONCILE_MAX_PAGES = 20
_LEASE_DURATION = timedelta(minutes=5)


class NoSpreadsheetRegisteredError(Exception):
    """Raised when a tenant has no active provisioned TenantSpreadsheet for the operation."""


class SpreadsheetNotRegisteredError(Exception):
    """Raised when a caller-supplied spreadsheet_id is not active for the tenant."""


@dataclass(slots=True)
class _ClaimedSyncItem:
    id: UUID
    purpose: str
    sheet_name: str
    row_key: str
    entity_type: str
    entity_id: str
    action: str
    payload: dict[str, Any]
    retry_count: int
    max_retries: int


def display_status(raw_status: str | None, *, default: str = "Active") -> str:
    """Normalizes internal status values into human-readable display strings."""
    if raw_status is None:
        return default
    cleaned = str(raw_status).strip()
    if not cleaned:
        return default
    mapped = _STATUS_DISPLAY_MAP.get(cleaned.lower())
    if mapped is not None:
        return mapped
    return cleaned.replace("_", " ").title()


def resolve_sync_purpose(
    *,
    purpose: str | None = None,
    entity_type: str | None = None,
    sheet_name: str | None = None,
) -> str:
    """Resolves canonical TenantSpreadsheet purpose from explicit purpose, entity_type, or tab."""
    if purpose in PURPOSE_TO_TAB_AND_HEADERS:
        return purpose
    tab_lower = (sheet_name or "").strip().lower()
    ent_lower = (entity_type or "").strip().lower()
    if tab_lower in ("leave tracker", "leave") or ent_lower == "leave_request":
        return PURPOSE_LEAVE_TRACKER
    if tab_lower == "attendance" or ent_lower.startswith("attendance"):
        return PURPOSE_ATTENDANCE
    if tab_lower in (
        "recruitment pipeline",
        "recruitment_pipeline",
        "recruitment",
    ) or ent_lower in ("application", "recruitment_application"):
        return PURPOSE_RECRUITMENT_PIPELINE
    return PURPOSE_EMPLOYEE_DIRECTORY


def build_row_key(entity_type: str, entity_id: str) -> str:
    """Builds the deterministic Column G Sync Key for a synced entity."""
    return f"{entity_type}:{entity_id}"


def employee_sheet_row(
    emp: Any,
    department_name: str | None = None,
    *,
    row_key: str | None = None,
) -> list[Any]:
    """
    Pure single-source-of-truth builder for the 7-column `Employees` tab row (A..G).
    Accepts either an ORM/row mapping from `pub_employees` or an enqueue payload dict.
    """
    if isinstance(emp, dict):
        key = row_key or build_row_key("employee", str(emp.get("id") or emp.get("employee_id", "")))
        emp_id_display = str(
            emp.get("employee_id")
            or emp.get("employee_code")
            or (key.split(":", 1)[1][:8].upper() if ":" in key else "")
        )
        full_name = str(emp.get("name") or emp.get("full_name") or "")
        email = str(emp.get("email") or "")
        dept = str(
            department_name
            if department_name is not None
            else (emp.get("department") or "Unassigned")
        )
        role = str(emp.get("role") or emp.get("job_title") or "Staff")
        status_val = display_status(emp.get("status"), default="Active")
        return [emp_id_display, full_name, email, dept, role, status_val, key]

    emp_uuid = getattr(emp, "id", None) if not isinstance(emp, dict) else None
    if emp_uuid is None and hasattr(emp, "__getitem__"):
        emp_uuid = emp["id"]
        emp_code = emp["employee_code"]
        full_name = emp["full_name"]
        email = emp["email"]
        job_title = emp["job_title"]
        raw_status = emp["status"]
    else:
        emp_code = getattr(emp, "employee_code", None)
        full_name = getattr(emp, "full_name", "")
        email = getattr(emp, "email", "")
        job_title = getattr(emp, "job_title", "")
        raw_status = getattr(emp, "status", "active")

    emp_uuid_str = str(emp_uuid)
    key = row_key or build_row_key("employee", emp_uuid_str)
    emp_id_display = str(emp_code or emp_uuid_str[:8].upper())
    dept = department_name or "Unassigned"
    return [
        emp_id_display,
        str(full_name or ""),
        str(email or ""),
        str(dept),
        str(job_title or "Staff"),
        display_status(raw_status, default="Active"),
        key,
    ]


def leave_sheet_row(payload: dict[str, Any], *, row_key: str) -> list[Any]:
    """Pure builder for the 7-column `Leave Tracker` tab row (A..G)."""
    leave_req_id = str(payload.get("leave_request_id") or row_key.split(":", 1)[-1])
    emp_id = str(payload.get("employee_id") or "")
    emp_name = str(payload.get("employee_name") or "")
    leave_type = str(payload.get("leave_type") or "")
    date_range = f"{payload.get('start_date', '')}..{payload.get('end_date', '')}"
    status_val = display_status(payload.get("status"), default="Pending")
    return [leave_req_id, emp_id, emp_name, leave_type, date_range, status_val, row_key]


def attendance_sheet_row(payload: dict[str, Any], *, row_key: str, action: str = "") -> list[Any]:
    """Pure builder for the 7-column `Attendance` tab row (A..G)."""
    period = str(
        payload.get("attendance_date") or payload.get("year_month") or row_key.split(":", 1)[-1]
    )
    emp_id = str(payload.get("employee_id") or "")
    emp_name = str(payload.get("employee_name") or "")
    status_val = display_status(payload.get("status"), default="Present")
    source_val = str(payload.get("source") or action or "")
    locked_val = bool(payload.get("locked", False))
    return [period, emp_id, emp_name, status_val, source_val, locked_val, row_key]


def recruitment_sheet_row(payload: dict[str, Any], *, row_key: str) -> list[Any]:
    """
    Pure builder for the 7-column `Recruitment Pipeline` tab row (A..G).
    Strictly excludes CNIC and salary/compensation fields (ADR 019).
    """
    app_id = str(payload.get("application_id") or row_key.split(":", 1)[-1])
    job_title = str(payload.get("job_title") or "")
    candidate_name = str(payload.get("candidate_name") or "")
    email = str(payload.get("email") or "")
    raw_status = str(payload.get("status") or "NEW")
    raw_score = payload.get("quick_match_score")
    if raw_score is None or raw_score == "":
        score_str = ""
    else:
        try:
            score_str = f"{float(raw_score):.2f}"
        except (TypeError, ValueError):
            score_str = ""
    return [app_id, job_title, candidate_name, email, raw_status, score_str, row_key]


def _build_queue_row(item: _ClaimedSyncItem) -> list[Any]:
    if item.purpose == PURPOSE_LEAVE_TRACKER:
        return leave_sheet_row(item.payload, row_key=item.row_key)
    if item.purpose == PURPOSE_ATTENDANCE:
        return attendance_sheet_row(item.payload, row_key=item.row_key, action=item.action)
    if item.purpose == PURPOSE_RECRUITMENT_PIPELINE:
        return recruitment_sheet_row(item.payload, row_key=item.row_key)
    return employee_sheet_row(item.payload, row_key=item.row_key)


def _parse_employee_sync_key(raw_value: Any) -> UUID | None:
    if not isinstance(raw_value, str):
        return None
    cleaned = raw_value.strip()
    if not cleaned.startswith("employee:"):
        return None
    suffix = cleaned[len("employee:") :].strip()
    if not suffix:
        return None
    try:
        return UUID(suffix)
    except ValueError:
        return None


def _extract_retry_after(exc: Exception) -> int:
    if isinstance(exc, ConnectorRateLimitError):
        return max(1, int(getattr(exc, "retry_after", 1)))
    if isinstance(exc, HTTPException) and exc.headers:
        raw = exc.headers.get("Retry-After")
        if raw is not None:
            try:
                return max(1, int(str(raw).strip()))
            except ValueError:
                return 5
    return 5


class SheetsSyncService:
    """
    Orchestrates tenant spreadsheet registry provisioning, one-way batched synchronization from
    PostgreSQL to Google Sheets, and authoritative `pub_employees`-based drift reconciliation.
    """

    @staticmethod
    async def list_tenant_spreadsheets(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        include_archived: bool = False,
    ) -> list[TenantSpreadsheet]:
        t_id = UUID(str(tenant_id))
        stmt = select(TenantSpreadsheet).where(TenantSpreadsheet.tenant_id == t_id)
        if not include_archived:
            stmt = stmt.where(TenantSpreadsheet.status == "active")
        stmt = stmt.order_by(TenantSpreadsheet.purpose.asc(), TenantSpreadsheet.created_at.asc())
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def _get_active_registry_map(
        cls,
        session: AsyncSession,
        tenant_id: UUID,
    ) -> dict[str, TenantSpreadsheet]:
        rows = await cls.list_tenant_spreadsheets(session, tenant_id=tenant_id)
        return {r.purpose: r for r in rows}

    @classmethod
    async def _resolve_target_registry_row(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        purpose: str,
        spreadsheet_id: str | None = None,
    ) -> TenantSpreadsheet:
        registry_by_purpose = await cls._get_active_registry_map(session, tenant_id)
        if not registry_by_purpose:
            raise NoSpreadsheetRegisteredError(
                f"NO_SPREADSHEET_REGISTERED: Tenant '{tenant_id}' has no active provisioned Google Spreadsheet."
            )

        if spreadsheet_id is not None:
            cleaned = validate_spreadsheet_id(spreadsheet_id)
            if (
                purpose in registry_by_purpose
                and registry_by_purpose[purpose].spreadsheet_id == cleaned
            ):
                return registry_by_purpose[purpose]
            for row in registry_by_purpose.values():
                if row.spreadsheet_id == cleaned:
                    return row
            raise SpreadsheetNotRegisteredError(
                f"SPREADSHEET_NOT_REGISTERED: Spreadsheet '{cleaned}' is not registered to tenant '{tenant_id}'."
            )

        if purpose in registry_by_purpose:
            return registry_by_purpose[purpose]
        raise NoSpreadsheetRegisteredError(
            f"NO_SPREADSHEET_REGISTERED: Tenant '{tenant_id}' has no active spreadsheet for purpose '{purpose}'."
        )

    @classmethod
    async def ensure_tenant_spreadsheets(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        title: str | None = None,
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
    ) -> list[TenantSpreadsheet]:
        """
        Idempotently provisions one Google Spreadsheet per tenant with all 3 tabs
        ('Employees', 'Leave Tracker', 'Attendance') and 7-column headers (A1:G1),
        persisting active TenantSpreadsheet registry rows.
        External calls always execute after committing prior DB state.
        """
        t_id = UUID(str(tenant_id))
        act_uuid = UUID(str(actor_id)) if actor_id else None

        cred = (
            await ConnectorService.get_credential_by_id(session, t_id, credential_id)
            if credential_id
            else await ConnectorService.get_active_credential(session, t_id, provider="google")
        )
        if cred.is_read_only:
            raise ReadOnlyConnectorError(
                f"Connector '{cred.id}' is configured in read-only mode. Spreadsheet provisioning is blocked."
            )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred.id}' requires reconnect. Spreadsheet provisioning is paused."
            )

        existing_map = await cls._get_active_registry_map(session, t_id)
        if all(p in existing_map for p in ALL_SPREADSHEET_PURPOSES):
            return [existing_map[p] for p in ALL_SPREADSHEET_PURPOSES]

        tenant_name = (
            await session.execute(select(Tenant.name).where(Tenant.id == t_id))
        ).scalar_one_or_none()
        resolved_title = (
            title.strip()
            if title and title.strip()
            else f"Agentic HR - {tenant_name or 'Workspace'}"
        )

        # Snapshot existing spreadsheet_id (if partially provisioned) and commit before external I/O
        existing_sheet_id = next(
            (row.spreadsheet_id for row in existing_map.values() if row.spreadsheet_id),
            None,
        )
        cred_id = cred.id
        await commit_and_reset_tenant(session, t_id)

        sheets_service = get_sheets_service(t_id)
        if existing_sheet_id is None:
            target_sheet_id = await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="sheets.create_or_find_spreadsheet",
                is_write=True,
                idempotent=True,
                call_factory=lambda token: sheets_service.create_or_find_spreadsheet(
                    title=resolved_title, access_token=token
                ),
                actor_id=act_uuid,
                rate_limit_scope="sheets.sync",
                max_requests_per_minute=30,
                audit_target_type="connector_credential",
                audit_target_id=cred_id,
                audit_details={"title": resolved_title, "provider": "google"},
            )
        else:
            target_sheet_id = existing_sheet_id

        tab_headers = {tab: list(hdrs) for tab, hdrs in PURPOSE_TO_TAB_AND_HEADERS.values()}
        await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation="sheets.ensure_headers",
            is_write=True,
            idempotent=True,
            call_factory=lambda token: sheets_service.ensure_headers(
                target_sheet_id, tab_headers, access_token=token
            ),
            actor_id=act_uuid,
            rate_limit_scope="sheets.sync",
            max_requests_per_minute=30,
            audit_target_type="tenant_spreadsheet",
            audit_target_id=target_sheet_id,
            audit_details={"tabs": list(tab_headers.keys())},
        )

        # Persist missing active TenantSpreadsheet rows in a short transaction
        current_map = await cls._get_active_registry_map(session, t_id)
        created_purposes: list[str] = []
        for purpose in ALL_SPREADSHEET_PURPOSES:
            if purpose in current_map:
                continue
            tab_name, _ = PURPOSE_TO_TAB_AND_HEADERS[purpose]
            row = TenantSpreadsheet(
                tenant_id=t_id,
                credential_id=cred_id,
                purpose=purpose,
                spreadsheet_id=target_sheet_id,
                sheet_name=tab_name,
                title=resolved_title,
                status="active",
                created_by=act_uuid,
            )
            session.add(row)
            created_purposes.append(purpose)

        if created_purposes:
            await session.flush()
            await write_audit(
                session,
                action="sheets.spreadsheets_provisioned",
                target_type="tenant_spreadsheet",
                target_id=target_sheet_id,
                details={
                    "spreadsheet_id": target_sheet_id,
                    "purposes": created_purposes,
                },
                actor_id=act_uuid,
                tenant_id=t_id,
            )

        await commit_and_reset_tenant(session, t_id)
        final_map = await cls._get_active_registry_map(session, t_id)
        return [final_map[p] for p in ALL_SPREADSHEET_PURPOSES if p in final_map]

    @classmethod
    async def get_or_create_spreadsheet(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        title: str = "Agentic HR - Employee Directory",
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
    ) -> str:
        """
        Idempotently provisions and registers the tenant's Google Spreadsheet and returns its ID.
        """
        rows = await cls.ensure_tenant_spreadsheets(
            session,
            tenant_id=tenant_id,
            title=title,
            credential_id=credential_id,
            actor_id=actor_id,
        )
        for row in rows:
            if row.purpose == PURPOSE_EMPLOYEE_DIRECTORY:
                return row.spreadsheet_id
        return rows[0].spreadsheet_id

    @staticmethod
    async def enqueue_sync(
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        entity_type: str,
        entity_id: str,
        action: str,
        payload: dict[str, Any],
        spreadsheet_id: str | None = None,
        sheet_name: str = "Employees",
        credential_id: UUID | str | None = None,
        purpose: str | None = None,
        row_key: str | None = None,
    ) -> SheetsSyncQueue:
        """
        Adds a pending synchronization event to `sheets_sync_queue`.
        Never stores placeholder IDs (`default_*`, `fake_sheet_*`): resolves active
        `tenant_spreadsheets` ID when provisioned, or stores `None` while waiting.
        """
        t_id = UUID(str(tenant_id))
        resolved_purpose = resolve_sync_purpose(
            purpose=purpose, entity_type=entity_type, sheet_name=sheet_name
        )
        canonical_tab, _ = PURPOSE_TO_TAB_AND_HEADERS[resolved_purpose]
        resolved_row_key = row_key or build_row_key(entity_type, str(entity_id))

        resolved_sheet_id = spreadsheet_id
        if resolved_sheet_id is None:
            resolved_sheet_id = (
                await session.execute(
                    select(TenantSpreadsheet.spreadsheet_id)
                    .where(
                        TenantSpreadsheet.tenant_id == t_id,
                        TenantSpreadsheet.purpose == resolved_purpose,
                        TenantSpreadsheet.status == "active",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()

        c_id = UUID(str(credential_id)) if credential_id else None
        item = SheetsSyncQueue(
            tenant_id=t_id,
            credential_id=c_id,
            spreadsheet_id=resolved_sheet_id,
            sheet_name=canonical_tab,
            purpose=resolved_purpose,
            row_key=resolved_row_key,
            direction="postgres_to_sheets",
            entity_type=entity_type,
            entity_id=str(entity_id),
            action=action,
            payload=payload,
            status="pending",
            last_error="NO_SPREADSHEET_REGISTERED" if resolved_sheet_id is None else None,
        )
        session.add(item)
        await session.flush()
        return item

    @classmethod
    async def enqueue_attendance_sync(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        entity_id: str,
        action: str,
        payload: dict[str, Any],
        spreadsheet_id: str | None = None,
        entity_type: str = "attendance",
        dedupe_pending: bool = True,
        purpose: str = PURPOSE_ATTENDANCE,
    ) -> SheetsSyncQueue | None:
        """
        Idempotently enqueues an Attendance sheet synchronization row targeting
        `purpose='attendance'` / `sheet_name='Attendance'`. Never performs live network calls inline.
        """
        t_id = UUID(str(tenant_id))
        if dedupe_pending:
            existing = (
                await session.execute(
                    select(SheetsSyncQueue.id)
                    .where(
                        SheetsSyncQueue.tenant_id == t_id,
                        SheetsSyncQueue.entity_type == entity_type,
                        SheetsSyncQueue.entity_id == str(entity_id),
                        SheetsSyncQueue.action == action,
                        SheetsSyncQueue.sheet_name == "Attendance",
                        SheetsSyncQueue.status == "pending",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return None

        return await cls.enqueue_sync(
            session=session,
            tenant_id=t_id,
            entity_type=entity_type,
            entity_id=str(entity_id),
            action=action,
            payload=payload,
            spreadsheet_id=spreadsheet_id,
            sheet_name="Attendance",
            purpose=purpose,
        )

    @classmethod
    async def enqueue_leave_tracker_sync(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        leave_request_id: str,
        action: str,
        payload: dict[str, Any],
        spreadsheet_id: str | None = None,
        purpose: str = PURPOSE_LEAVE_TRACKER,
    ) -> SheetsSyncQueue | None:
        """
        Idempotently enqueues a Leave Tracker sheet synchronization row targeting
        `purpose='leave_tracker'` / `sheet_name='Leave Tracker'`.
        """
        t_id = UUID(str(tenant_id))
        existing = (
            await session.execute(
                select(SheetsSyncQueue.id)
                .where(
                    SheetsSyncQueue.tenant_id == t_id,
                    SheetsSyncQueue.entity_type == "leave_request",
                    SheetsSyncQueue.entity_id == str(leave_request_id),
                    SheetsSyncQueue.action == action,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None

        return await cls.enqueue_sync(
            session=session,
            tenant_id=t_id,
            entity_type="leave_request",
            entity_id=str(leave_request_id),
            action=action,
            payload=payload,
            spreadsheet_id=spreadsheet_id,
            sheet_name="Leave Tracker",
            purpose=purpose,
        )

    @classmethod
    async def enqueue_recruitment_sync_batch(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        rows: list[dict[str, Any]],
        chunk_size: int = 50,
    ) -> list[SheetsSyncQueue]:
        """
        Idempotently enqueues Recruitment Pipeline sheet sync rows in chunks (default 50).
        Never performs live Google Sheets network calls inline; records
        `last_error='NO_SPREADSHEET_REGISTERED'` when no active spreadsheet is provisioned.
        """
        if not rows:
            return []

        t_id = UUID(str(tenant_id))
        eff_chunk_size = max(1, int(chunk_size))
        canonical_tab, _ = PURPOSE_TO_TAB_AND_HEADERS[PURPOSE_RECRUITMENT_PIPELINE]

        resolved_sheet_id = (
            await session.execute(
                select(TenantSpreadsheet.spreadsheet_id)
                .where(
                    TenantSpreadsheet.tenant_id == t_id,
                    TenantSpreadsheet.purpose == PURPOSE_RECRUITMENT_PIPELINE,
                    TenantSpreadsheet.status == "active",
                )
                .limit(1)
            )
        ).scalar_one_or_none()

        created: list[SheetsSyncQueue] = []
        for idx in range(0, len(rows), eff_chunk_size):
            chunk = rows[idx : idx + eff_chunk_size]
            entity_ids: list[str] = []
            for raw_row in chunk:
                app_id = str(raw_row.get("application_id") or "").strip()
                if app_id:
                    entity_ids.append(app_id)
            if not entity_ids:
                continue

            existing_rows_by_id = {
                row.entity_id: row
                for row in (
                    await session.execute(
                        select(SheetsSyncQueue).where(
                            SheetsSyncQueue.tenant_id == t_id,
                            SheetsSyncQueue.entity_type == "application",
                            SheetsSyncQueue.purpose == PURPOSE_RECRUITMENT_PIPELINE,
                            SheetsSyncQueue.status == "pending",
                            SheetsSyncQueue.entity_id.in_(entity_ids),
                        )
                    )
                )
                .scalars()
                .all()
            }

            now_utc = datetime.now(UTC)
            seen_in_chunk: set[str] = set()
            for raw_row in chunk:
                app_id = str(raw_row.get("application_id") or "").strip()
                if not app_id or app_id in seen_in_chunk:
                    continue
                seen_in_chunk.add(app_id)

                safe_payload = {
                    "application_id": app_id,
                    "job_title": str(raw_row.get("job_title") or ""),
                    "candidate_name": str(raw_row.get("candidate_name") or ""),
                    "email": str(raw_row.get("email") or ""),
                    "status": str(raw_row.get("status") or "NEW"),
                    "quick_match_score": raw_row.get("quick_match_score"),
                }
                existing_row = existing_rows_by_id.get(app_id)
                if existing_row is not None:
                    existing_row.payload = safe_payload
                    existing_row.updated_at = now_utc
                    continue
                item = SheetsSyncQueue(
                    tenant_id=t_id,
                    credential_id=None,
                    spreadsheet_id=resolved_sheet_id,
                    sheet_name=canonical_tab,
                    purpose=PURPOSE_RECRUITMENT_PIPELINE,
                    row_key=build_row_key("application", app_id),
                    direction="postgres_to_sheets",
                    entity_type="application",
                    entity_id=app_id,
                    action=str(raw_row.get("action") or "upsert"),
                    payload=safe_payload,
                    status="pending",
                    last_error="NO_SPREADSHEET_REGISTERED" if resolved_sheet_id is None else None,
                )
                session.add(item)
                created.append(item)

            await session.flush()

        return created

    @classmethod
    async def process_sync_queue(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        batch_size: int = 50,
        spreadsheet_id: str | None = None,
        actor_id: UUID | str | None = None,
        raise_on_rate_limit: bool = False,
    ) -> SheetsSyncResponse:
        """
        3-phase batched queue processor:
        - Phase 1 (Short Claim Tx): validate cred & registry, reclaim expired leases, claim due rows
          with `FOR UPDATE SKIP LOCKED`, copy to plain dataclasses, and `commit_and_reset_tenant`.
        - Phase 2 (Zero Uncommitted Domain Writes): group by purpose, coalesce by `row_key`, page
          Column G (`G2:G5001`, 5,000 rows/page), batch `batch_update_values(idempotent=True)` and
          `append_rows(idempotent=False)`, tracking per-sub-operation outcomes.
        - Phase 3 (Short Outcome Tx): commit completed / pending requeues / rate-limit reschedules /
          permanent failures, update `last_synced_at`, write audit, and `commit_and_reset_tenant`.
        """
        t_id = UUID(str(tenant_id))
        act_uuid = UUID(str(actor_id)) if actor_id else None

        # ------------------------------------------------------------------
        # Phase 1: Short Claim Transaction (ZERO External Network I/O)
        # ------------------------------------------------------------------
        cred = await ConnectorService.get_active_credential(session, t_id, provider="google")
        if cred.is_read_only:
            raise ReadOnlyConnectorError(
                f"Connector '{cred.id}' is configured in read-only mode. Sheets sync is blocked."
            )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred.id}' requires reconnect. Automated Sheets sync is paused."
            )

        registry_by_purpose = await cls._get_active_registry_map(session, t_id)
        if not registry_by_purpose:
            raise NoSpreadsheetRegisteredError(
                f"NO_SPREADSHEET_REGISTERED: Tenant '{t_id}' must provision a Google Spreadsheet before syncing."
            )

        validated_caller_sheet_id: str | None = None
        if spreadsheet_id is not None:
            cleaned = validate_spreadsheet_id(spreadsheet_id)
            if not any(r.spreadsheet_id == cleaned for r in registry_by_purpose.values()):
                raise SpreadsheetNotRegisteredError(
                    f"SPREADSHEET_NOT_REGISTERED: Spreadsheet '{cleaned}' is not registered to tenant '{t_id}'."
                )
            validated_caller_sheet_id = cleaned

        default_sheet_id = validated_caller_sheet_id or (
            registry_by_purpose[PURPOSE_EMPLOYEE_DIRECTORY].spreadsheet_id
            if PURPOSE_EMPLOYEE_DIRECTORY in registry_by_purpose
            else next(iter(registry_by_purpose.values())).spreadsheet_id
        )

        now = datetime.now(UTC)

        # Reclaim expired leases cleanly before claiming new rows
        await session.execute(
            update(SheetsSyncQueue)
            .where(
                SheetsSyncQueue.tenant_id == t_id,
                SheetsSyncQueue.status == "processing",
                SheetsSyncQueue.lease_expires_at.is_not(None),
                SheetsSyncQueue.lease_expires_at < now,
            )
            .values(
                status="pending",
                claimed_at=None,
                lease_expires_at=None,
                attempts=SheetsSyncQueue.attempts + 1,
                updated_at=now,
            )
        )

        claim_stmt = (
            select(SheetsSyncQueue)
            .where(
                SheetsSyncQueue.tenant_id == t_id,
                SheetsSyncQueue.status == "pending",
                SheetsSyncQueue.scheduled_at <= now,
            )
            .order_by(
                SheetsSyncQueue.scheduled_at.asc(),
                SheetsSyncQueue.created_at.asc(),
                SheetsSyncQueue.id.asc(),
            )
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        queue_items = list((await session.execute(claim_stmt)).scalars().all())

        if not queue_items:
            rl = await check_rate_limit(
                tenant_id=str(t_id),
                user_id=str(act_uuid) if act_uuid else None,
                scope="sheets.sync",
                max_requests=30,
                window_seconds=60,
            )
            if not rl.allowed:
                await commit_and_reset_tenant(session, t_id)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded for Sheets synchronization.",
                    headers={"Retry-After": str(rl.retry_after)},
                )
            await commit_and_reset_tenant(session, t_id)
            return SheetsSyncResponse(
                status="completed",
                processed_count=0,
                completed_count=0,
                failed_count=0,
                spreadsheet_id=default_sheet_id,
                details=[],
            )

        lease_until = now + _LEASE_DURATION
        claimed: list[_ClaimedSyncItem] = []
        for item in queue_items:
            resolved_purpose = resolve_sync_purpose(
                purpose=item.purpose, entity_type=item.entity_type, sheet_name=item.sheet_name
            )
            canonical_tab, _ = PURPOSE_TO_TAB_AND_HEADERS[resolved_purpose]
            resolved_row_key = item.row_key or build_row_key(item.entity_type, item.entity_id)

            item.status = "processing"
            item.claimed_at = now
            item.lease_expires_at = lease_until
            item.attempts = int(item.attempts or 0) + 1
            item.updated_at = now

            claimed.append(
                _ClaimedSyncItem(
                    id=item.id,
                    purpose=resolved_purpose,
                    sheet_name=canonical_tab,
                    row_key=resolved_row_key,
                    entity_type=item.entity_type,
                    entity_id=item.entity_id,
                    action=item.action,
                    payload=dict(item.payload),
                    retry_count=int(item.retry_count or 0),
                    max_retries=int(item.max_retries or 3),
                )
            )

        # Commit claim transaction and reset Forced RLS context before any external I/O
        await commit_and_reset_tenant(session, t_id)

        # ------------------------------------------------------------------
        # Phase 2: Batched External I/O (Zero Uncommitted Domain Writes)
        # ------------------------------------------------------------------
        sheets_service = get_sheets_service(t_id)

        completed_ids: set[UUID] = set()
        requeue_ids: set[UUID] = set()
        rate_limited_until: dict[UUID, datetime] = {}
        failed_errors: dict[UUID, str] = {}
        synced_purposes: set[str] = set()
        used_sheet_ids: dict[UUID, str] = {}
        details: list[dict[str, Any]] = []

        auth_exc: ConnectorAuthExpiredError | None = None
        rl_exc: Exception | None = None
        rate_limited = False

        grouped: dict[str, list[_ClaimedSyncItem]] = {}
        for c_item in claimed:
            grouped.setdefault(c_item.purpose, []).append(c_item)

        purpose_order = list(grouped.keys())
        for p_idx, purpose in enumerate(purpose_order):
            group_items = grouped[purpose]
            reg_row = registry_by_purpose.get(purpose)
            if reg_row is None:
                for c_item in group_items:
                    requeue_ids.add(c_item.id)
                    details.append(
                        {
                            "id": str(c_item.id),
                            "status": "pending",
                            "entity_id": c_item.entity_id,
                            "error": "NO_SPREADSHEET_REGISTERED",
                        }
                    )
                continue

            target_sheet_id = validated_caller_sheet_id or reg_row.spreadsheet_id
            tab_name = reg_row.sheet_name
            for c_item in group_items:
                used_sheet_ids[c_item.id] = target_sheet_id

            # Coalesce multiple rows with the same row_key (last queued action wins)
            coalesced: dict[str, tuple[_ClaimedSyncItem, list[UUID]]] = {}
            for c_item in group_items:
                if c_item.row_key in coalesced:
                    _, existing_ids = coalesced[c_item.row_key]
                    existing_ids.append(c_item.id)
                    coalesced[c_item.row_key] = (c_item, existing_ids)
                else:
                    coalesced[c_item.row_key] = (c_item, [c_item.id])

            # Helper to abort remaining purposes cleanly on 401 or 429
            def _defer_remaining_purposes(
                *,
                until: datetime | None = None,
                is_auth: bool = False,
                start_idx: int = p_idx,
            ) -> None:
                for rem_p in purpose_order[start_idx + 1 :]:
                    for rem_item in grouped[rem_p]:
                        if until is not None:
                            rate_limited_until[rem_item.id] = until
                        else:
                            requeue_ids.add(rem_item.id)
                        details.append(
                            {
                                "id": str(rem_item.id),
                                "status": "auth_expired" if is_auth else "rate_limited",
                                "entity_id": rem_item.entity_id,
                            }
                        )

            # Step 2a: Narrow Column G scan in 5,000-row pages (Guardrail #1)
            key_to_row: dict[str, int] = {}
            all_group_ids = [c.id for c in group_items]
            scan_aborted = False
            start_row = 2
            while True:
                end_row = start_row + _SYNC_COL_G_PAGE_SIZE - 1
                col_range = a1_range(tab_name, f"G{start_row}:G{end_row}")
                try:
                    col_values = await execute_connector_call(
                        session=session,
                        tenant_id=t_id,
                        credential=cred,
                        operation="sheets.read_range",
                        is_write=False,
                        call_factory=lambda token, r=col_range, sid=target_sheet_id: (
                            sheets_service.read_range(sid, r, access_token=token)
                        ),
                        actor_id=act_uuid,
                        rate_limit_scope="sheets.read",
                        max_requests_per_minute=120,
                    )
                except ConnectorAuthExpiredError as exc:
                    auth_exc = exc
                    requeue_ids.update(all_group_ids)
                    _defer_remaining_purposes(is_auth=True)
                    scan_aborted = True
                    break
                except (ConnectorRateLimitError, HTTPException) as exc:
                    if isinstance(exc, HTTPException) and exc.status_code != 429:
                        for c_item in group_items:
                            failed_errors[c_item.id] = str(exc)
                        scan_aborted = True
                        break
                    retry_after = _extract_retry_after(exc)
                    until_dt = datetime.now(UTC) + timedelta(seconds=retry_after)
                    rate_limited = True
                    rl_exc = exc
                    for gid in all_group_ids:
                        rate_limited_until[gid] = until_dt
                    _defer_remaining_purposes(until=until_dt)
                    scan_aborted = True
                    break
                except (
                    ConnectorOutcomeUnknownError,
                    ConnectorTimeoutError,
                    ConnectorServiceUnavailableError,
                ) as exc:
                    requeue_ids.update(all_group_ids)
                    for c_item in group_items:
                        details.append(
                            {
                                "id": str(c_item.id),
                                "status": "requeued",
                                "entity_id": c_item.entity_id,
                                "error": str(exc),
                            }
                        )
                    scan_aborted = True
                    break
                except Exception as exc:
                    for c_item in group_items:
                        failed_errors[c_item.id] = str(exc)
                        details.append(
                            {
                                "id": str(c_item.id),
                                "status": "failed",
                                "entity_id": c_item.entity_id,
                                "error": str(exc),
                            }
                        )
                    scan_aborted = True
                    break

                for offset, cell_row in enumerate(col_values):
                    if cell_row and cell_row[0] is not None:
                        key_val = str(cell_row[0]).strip()
                        if key_val and key_val not in key_to_row:
                            key_to_row[key_val] = start_row + offset

                if len(col_values) < _SYNC_COL_G_PAGE_SIZE:
                    break
                start_row += _SYNC_COL_G_PAGE_SIZE

            if scan_aborted:
                if auth_exc is not None or rate_limited:
                    break
                continue

            # Step 2b: Partition coalesced operations into updates vs appends
            updates_data: list[dict[str, Any]] = []
            update_covered_ids: list[UUID] = []
            update_covered_items: list[_ClaimedSyncItem] = []

            append_rows_list: list[list[Any]] = []
            append_covered_ids: list[UUID] = []
            append_covered_items: list[_ClaimedSyncItem] = []

            for rk, (latest_item, covered_ids) in coalesced.items():
                matched_row = key_to_row.get(rk)
                if matched_row is not None:
                    if latest_item.action == "delete":
                        # Overwrite ONLY Status cell F{row} with "Removed" (never delete row)
                        updates_data.append(
                            {
                                "range": a1_range(tab_name, f"F{matched_row}:F{matched_row}"),
                                "values": [["Removed"]],
                            }
                        )
                    else:
                        updates_data.append(
                            {
                                "range": a1_range(tab_name, f"A{matched_row}:G{matched_row}"),
                                "values": [_build_queue_row(latest_item)],
                            }
                        )
                    update_covered_ids.extend(covered_ids)
                    update_covered_items.append(latest_item)
                else:
                    if latest_item.action == "delete":
                        # Row not in Sheet -> delete is already satisfied idempotently
                        completed_ids.update(covered_ids)
                        details.append(
                            {
                                "id": str(latest_item.id),
                                "status": "completed",
                                "entity_id": latest_item.entity_id,
                            }
                        )
                    else:
                        append_rows_list.append(_build_queue_row(latest_item))
                        append_covered_ids.extend(covered_ids)
                        append_covered_items.append(latest_item)

            # Step 2c: Sub-operation 1 -> batch_update_values (idempotent=True)
            abort_after_update = False
            if updates_data:
                try:
                    await execute_connector_call(
                        session=session,
                        tenant_id=t_id,
                        credential=cred,
                        operation="sheets.batch_update_values",
                        is_write=True,
                        idempotent=True,
                        call_factory=lambda token, d=updates_data, sid=target_sheet_id: (
                            sheets_service.batch_update_values(sid, d, access_token=token)
                        ),
                        actor_id=act_uuid,
                        rate_limit_scope="sheets.sync",
                        max_requests_per_minute=30,
                        audit_target_type="sheets_sync_queue",
                        audit_target_id=update_covered_ids[0],
                        audit_details={
                            "spreadsheet_id": target_sheet_id,
                            "purpose": purpose,
                            "updated_rows": len(updates_data),
                        },
                    )
                    completed_ids.update(update_covered_ids)
                    synced_purposes.add(purpose)
                    for u_item in update_covered_items:
                        details.append(
                            {
                                "id": str(u_item.id),
                                "status": "completed",
                                "entity_id": u_item.entity_id,
                            }
                        )
                except ConnectorAuthExpiredError as exc:
                    auth_exc = exc
                    requeue_ids.update(update_covered_ids)
                    requeue_ids.update(append_covered_ids)
                    _defer_remaining_purposes(is_auth=True)
                    abort_after_update = True
                except (ConnectorRateLimitError, HTTPException) as exc:
                    if isinstance(exc, HTTPException) and exc.status_code != 429:
                        for uid in update_covered_ids:
                            failed_errors[uid] = str(exc)
                    else:
                        retry_after = _extract_retry_after(exc)
                        until_dt = datetime.now(UTC) + timedelta(seconds=retry_after)
                        rate_limited = True
                        rl_exc = exc
                        for uid in update_covered_ids + append_covered_ids:
                            rate_limited_until[uid] = until_dt
                        _defer_remaining_purposes(until=until_dt)
                        abort_after_update = True
                except (
                    ConnectorOutcomeUnknownError,
                    ConnectorTimeoutError,
                    ConnectorServiceUnavailableError,
                ) as exc:
                    requeue_ids.update(update_covered_ids)
                    for u_item in update_covered_items:
                        details.append(
                            {
                                "id": str(u_item.id),
                                "status": "requeued",
                                "entity_id": u_item.entity_id,
                                "error": str(exc),
                            }
                        )
                except Exception as exc:
                    for uid in update_covered_ids:
                        failed_errors[uid] = str(exc)
                    for u_item in update_covered_items:
                        details.append(
                            {
                                "id": str(u_item.id),
                                "status": "failed",
                                "entity_id": u_item.entity_id,
                                "error": str(exc),
                            }
                        )

            if abort_after_update:
                break

            # Step 2d: Sub-operation 2 -> append_rows (idempotent=False for post-send safety)
            if append_rows_list:
                append_range = a1_range(tab_name, "A:G")
                try:
                    await execute_connector_call(
                        session=session,
                        tenant_id=t_id,
                        credential=cred,
                        operation="sheets.append_rows",
                        is_write=True,
                        idempotent=False,
                        call_factory=lambda token, ar=append_range, rows=append_rows_list, sid=target_sheet_id: (
                            sheets_service.append_rows(sid, ar, rows, access_token=token)
                        ),
                        actor_id=act_uuid,
                        rate_limit_scope="sheets.sync",
                        max_requests_per_minute=30,
                        audit_target_type="sheets_sync_queue",
                        audit_target_id=append_covered_ids[0],
                        audit_details={
                            "spreadsheet_id": target_sheet_id,
                            "purpose": purpose,
                            "appended_rows": len(append_rows_list),
                        },
                    )
                    completed_ids.update(append_covered_ids)
                    synced_purposes.add(purpose)
                    for a_item in append_covered_items:
                        details.append(
                            {
                                "id": str(a_item.id),
                                "status": "completed",
                                "entity_id": a_item.entity_id,
                            }
                        )
                except ConnectorAuthExpiredError as exc:
                    auth_exc = exc
                    requeue_ids.update(append_covered_ids)
                    _defer_remaining_purposes(is_auth=True)
                    break
                except (ConnectorRateLimitError, HTTPException) as exc:
                    if isinstance(exc, HTTPException) and exc.status_code != 429:
                        for aid in append_covered_ids:
                            failed_errors[aid] = str(exc)
                    else:
                        retry_after = _extract_retry_after(exc)
                        until_dt = datetime.now(UTC) + timedelta(seconds=retry_after)
                        rate_limited = True
                        rl_exc = exc
                        for aid in append_covered_ids:
                            rate_limited_until[aid] = until_dt
                        _defer_remaining_purposes(until=until_dt)
                        break
                except (
                    ConnectorOutcomeUnknownError,
                    ConnectorTimeoutError,
                    ConnectorServiceUnavailableError,
                ) as exc:
                    # Guardrail #2: ONLY uncertain append rows revert to 'pending';
                    # already-succeeded update_covered_ids stay in completed_ids!
                    requeue_ids.update(append_covered_ids)
                    for a_item in append_covered_items:
                        details.append(
                            {
                                "id": str(a_item.id),
                                "status": "outcome_unknown_requeued",
                                "entity_id": a_item.entity_id,
                                "error": str(exc),
                            }
                        )
                except Exception as exc:
                    for aid in append_covered_ids:
                        failed_errors[aid] = str(exc)
                    for a_item in append_covered_items:
                        details.append(
                            {
                                "id": str(a_item.id),
                                "status": "failed",
                                "entity_id": a_item.entity_id,
                                "error": str(exc),
                            }
                        )

        # ------------------------------------------------------------------
        # Phase 3: Short Outcome Transaction (Per-Operation Precision)
        # ------------------------------------------------------------------
        outcome_now = datetime.now(UTC)
        claimed_by_id = {c.id: c for c in claimed}

        completed_by_sheet: dict[str, list[UUID]] = {}
        for cid in completed_ids:
            sid = used_sheet_ids.get(cid, default_sheet_id)
            completed_by_sheet.setdefault(sid, []).append(cid)

        for sid, cids in completed_by_sheet.items():
            await session.execute(
                update(SheetsSyncQueue)
                .where(
                    SheetsSyncQueue.tenant_id == t_id,
                    SheetsSyncQueue.id.in_(cids),
                )
                .values(
                    status="completed",
                    spreadsheet_id=sid,
                    claimed_at=None,
                    lease_expires_at=None,
                    last_error=None,
                    updated_at=outcome_now,
                )
            )

        if requeue_ids:
            await session.execute(
                update(SheetsSyncQueue)
                .where(
                    SheetsSyncQueue.tenant_id == t_id,
                    SheetsSyncQueue.id.in_(list(requeue_ids)),
                )
                .values(
                    status="pending",
                    claimed_at=None,
                    lease_expires_at=None,
                    updated_at=outcome_now,
                )
            )

        rl_by_until: dict[datetime, list[UUID]] = {}
        for lid, until_dt in rate_limited_until.items():
            rl_by_until.setdefault(until_dt, []).append(lid)

        for until_dt, lids in rl_by_until.items():
            await session.execute(
                update(SheetsSyncQueue)
                .where(
                    SheetsSyncQueue.tenant_id == t_id,
                    SheetsSyncQueue.id.in_(lids),
                )
                .values(
                    status="pending",
                    scheduled_at=until_dt,
                    claimed_at=None,
                    lease_expires_at=None,
                    updated_at=outcome_now,
                )
            )

        terminal_failed_count = 0
        retryable_failed_count = 0
        for fid, err_msg in failed_errors.items():
            c_item = claimed_by_id[fid]
            new_retry_count = c_item.retry_count + 1
            new_status = "failed" if new_retry_count >= c_item.max_retries else "pending"
            if new_status == "failed":
                terminal_failed_count += 1
            else:
                retryable_failed_count += 1
            await session.execute(
                update(SheetsSyncQueue)
                .where(
                    SheetsSyncQueue.tenant_id == t_id,
                    SheetsSyncQueue.id == fid,
                )
                .values(
                    status=new_status,
                    retry_count=new_retry_count,
                    last_error=err_msg,
                    claimed_at=None,
                    lease_expires_at=None,
                    updated_at=outcome_now,
                )
            )

        if synced_purposes:
            await session.execute(
                update(TenantSpreadsheet)
                .where(
                    TenantSpreadsheet.tenant_id == t_id,
                    TenantSpreadsheet.status == "active",
                    TenantSpreadsheet.purpose.in_(list(synced_purposes)),
                )
                .values(last_synced_at=outcome_now, updated_at=outcome_now)
            )

        total_failed_outcomes = len(failed_errors)
        await write_audit(
            session,
            action="sheets.sync_executed",
            target_type="sheets_sync_queue",
            target_id=uuid.uuid4(),
            details={
                "processed_count": len(claimed),
                "completed_count": len(completed_ids),
                "requeued_count": len(requeue_ids) + len(rate_limited_until),
                "failed_count": total_failed_outcomes,
                "terminal_failed_count": terminal_failed_count,
                "rate_limited": rate_limited,
                "spreadsheet_id": default_sheet_id,
            },
            actor_id=act_uuid,
            tenant_id=t_id,
        )

        await commit_and_reset_tenant(session, t_id)

        if auth_exc is not None:
            raise auth_exc
        if rl_exc is not None and raise_on_rate_limit:
            raise rl_exc

        if rate_limited:
            batch_status = "rate_limited"
        elif total_failed_outcomes > 0 or requeue_ids:
            batch_status = "partial_failure" if completed_ids else "requeued"
        else:
            batch_status = "completed"

        return SheetsSyncResponse(
            status=batch_status,
            processed_count=len(claimed),
            completed_count=len(completed_ids),
            failed_count=total_failed_outcomes,
            spreadsheet_id=default_sheet_id,
            details=details,
        )

    @classmethod
    async def reconcile_drift(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        spreadsheet_id: str | None = None,
        sheet_name: str = "Employees",
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
    ) -> SheetsReconcileResponse:
        """
        Rebuilt authoritative drift reconciliation (P1-10):
        - Reads authoritative employees from `public.pub_employees` LEFT JOIN `public.departments`.
        - Reads the Sheet in 1,000-row pages (A2:G1001.. up to 20 pages / 20,000 rows).
        - Overwrites ONLY drifted A..F cells via `batch_update_values` (never touching Column G).
        - Enqueues missing employees via `enqueue_sync` (never direct-appending inside reconcile).
        - Flags unknown keys and keyless rows as `flagged_for_human_review` without deleting/overwriting.
        - Runs in detect-only mode (zero write calls) when `cred.is_read_only` is True.
        """
        t_id = UUID(str(tenant_id))
        act_uuid = UUID(str(actor_id)) if actor_id else None

        rl = await check_rate_limit(
            tenant_id=str(t_id),
            user_id=str(act_uuid) if act_uuid else None,
            scope="sheets.reconcile",
            max_requests=30,
            window_seconds=60,
        )
        if not rl.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded for Sheets reconciliation.",
                headers={"Retry-After": str(rl.retry_after)},
            )

        cred = (
            await ConnectorService.get_credential_by_id(session, t_id, credential_id)
            if credential_id
            else await ConnectorService.get_active_credential(session, t_id, provider="google")
        )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred.id}' requires reconnect. Sheets reconciliation is paused."
            )

        read_only_mode = bool(cred.is_read_only)
        registry_row = await cls._resolve_target_registry_row(
            session,
            tenant_id=t_id,
            purpose=PURPOSE_EMPLOYEE_DIRECTORY,
            spreadsheet_id=spreadsheet_id,
        )
        target_sheet_id = registry_row.spreadsheet_id
        target_tab = (
            sheet_name.strip() if sheet_name and sheet_name.strip() else registry_row.sheet_name
        )

        # Query authoritative non-PII employee directory via pub_employees + departments
        emp_sql = text(
            """
            SELECT
                e.id,
                e.employee_code,
                e.full_name,
                e.email,
                e.job_title,
                e.status,
                d.name AS department_name
            FROM public.pub_employees e
            LEFT JOIN public.departments d
              ON d.id = e.department_id AND d.tenant_id = e.tenant_id
            WHERE e.tenant_id = :tenant_id
            ORDER BY e.created_at ASC, e.id ASC
            """
        )
        emp_rows = (await session.execute(emp_sql, {"tenant_id": t_id})).mappings().all()

        authoritative_by_key: dict[str, tuple[UUID, list[Any]]] = {}
        for row in emp_rows:
            emp_uuid = UUID(str(row["id"]))
            rk = build_row_key("employee", str(emp_uuid))
            expected_row = employee_sheet_row(
                dict(row),
                department_name=row["department_name"] or "Unassigned",
                row_key=rk,
            )
            authoritative_by_key[rk] = (emp_uuid, expected_row)

        # Commit prior state before external Sheets network I/O
        await commit_and_reset_tenant(session, t_id)

        sheets_service = get_sheets_service(t_id)
        scanned_entries: list[tuple[int, list[Any]]] = []
        scan_truncated = False

        for page_idx in range(_RECONCILE_MAX_PAGES):
            start_row = 2 + page_idx * _RECONCILE_PAGE_SIZE
            end_row = start_row + _RECONCILE_PAGE_SIZE - 1
            page_range = a1_range(target_tab, f"A{start_row}:G{end_row}")
            page_rows = await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="sheets.read_range",
                is_write=False,
                call_factory=lambda token, pr=page_range: sheets_service.read_range(
                    target_sheet_id, pr, access_token=token
                ),
                actor_id=act_uuid,
                rate_limit_scope="sheets.read",
                max_requests_per_minute=120,
            )
            for offset, srow in enumerate(page_rows):
                scanned_entries.append((start_row + offset, srow))

            if len(page_rows) < _RECONCILE_PAGE_SIZE:
                break

            if page_idx == _RECONCILE_MAX_PAGES - 1:
                probe_row_num = end_row + 1
                probe_range = a1_range(target_tab, f"A{probe_row_num}:G{probe_row_num}")
                probe_rows = await execute_connector_call(
                    session=session,
                    tenant_id=t_id,
                    credential=cred,
                    operation="sheets.read_range",
                    is_write=False,
                    call_factory=lambda token, pr=probe_range: sheets_service.read_range(
                        target_sheet_id, pr, access_token=token
                    ),
                    actor_id=act_uuid,
                    rate_limit_scope="sheets.read",
                    max_requests_per_minute=120,
                )
                if any(any(str(c or "").strip() for c in pr) for pr in probe_rows):
                    scan_truncated = True

        field_names = ("employee_id", "name", "email", "department", "role", "status")
        drifts: list[SheetsDriftItem] = []
        drift_logs_to_insert: list[SheetsDriftLog] = []
        cell_patches: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        reconciled_rows = 0
        flagged_for_review_count = 0

        for row_num, sheet_row in scanned_entries:
            if not sheet_row or all(str(c or "").strip() == "" for c in sheet_row):
                continue

            raw_key = sheet_row[6] if len(sheet_row) > 6 else None
            parsed_emp_uuid = _parse_employee_sync_key(raw_key)
            if parsed_emp_uuid is None:
                flagged_for_review_count += 1
                raw_key_str = str(raw_key).strip() if raw_key is not None else None
                row_entity_id = f"row:{row_num}"
                drift_logs_to_insert.append(
                    SheetsDriftLog(
                        tenant_id=t_id,
                        spreadsheet_id=target_sheet_id,
                        sheet_name=target_tab,
                        entity_type="employee",
                        entity_id=row_entity_id,
                        field_name="sync_key",
                        postgres_value=None,
                        sheets_value=raw_key_str,
                        resolution="flagged_for_human_review",
                        resolved_by=act_uuid,
                    )
                )
                drifts.append(
                    SheetsDriftItem(
                        entity_id=row_entity_id,
                        field_name="sync_key",
                        postgres_value=None,
                        sheets_value=raw_key_str,
                        resolution="flagged_for_human_review",
                    )
                )
                continue

            rk = build_row_key("employee", str(parsed_emp_uuid))
            if rk in seen_keys or rk not in authoritative_by_key:
                flagged_for_review_count += 1
                field_label = "duplicate_sync_key" if rk in seen_keys else "unknown_row"
                drift_logs_to_insert.append(
                    SheetsDriftLog(
                        tenant_id=t_id,
                        spreadsheet_id=target_sheet_id,
                        sheet_name=target_tab,
                        entity_type="employee",
                        entity_id=str(parsed_emp_uuid),
                        field_name=field_label,
                        postgres_value=None,
                        sheets_value=rk,
                        resolution="flagged_for_human_review",
                        resolved_by=act_uuid,
                    )
                )
                drifts.append(
                    SheetsDriftItem(
                        entity_id=str(parsed_emp_uuid),
                        field_name=field_label,
                        postgres_value=None,
                        sheets_value=rk,
                        resolution="flagged_for_human_review",
                    )
                )
                continue

            seen_keys.add(rk)
            emp_uuid, expected_row = authoritative_by_key[rk]
            row_drifted = False

            for col_idx, field_name in enumerate(field_names):
                pg_val = str(expected_row[col_idx])
                sheet_val = (
                    str(sheet_row[col_idx])
                    if col_idx < len(sheet_row) and sheet_row[col_idx] is not None
                    else ""
                )
                if pg_val != sheet_val:
                    row_drifted = True
                    resolution = (
                        "flagged_for_human_review"
                        if read_only_mode
                        else "postgres_overwrote_sheets"
                    )
                    if read_only_mode:
                        flagged_for_review_count += 1
                    else:
                        col_letter = chr(ord("A") + col_idx)
                        cell_patches.append(
                            {
                                "range": a1_range(
                                    target_tab, f"{col_letter}{row_num}:{col_letter}{row_num}"
                                ),
                                "values": [[pg_val]],
                            }
                        )
                    drift_logs_to_insert.append(
                        SheetsDriftLog(
                            tenant_id=t_id,
                            spreadsheet_id=target_sheet_id,
                            sheet_name=target_tab,
                            entity_type="employee",
                            entity_id=str(emp_uuid),
                            field_name=field_name,
                            postgres_value=pg_val,
                            sheets_value=sheet_val,
                            resolution=resolution,
                            resolved_by=act_uuid,
                        )
                    )
                    drifts.append(
                        SheetsDriftItem(
                            entity_id=str(emp_uuid),
                            field_name=field_name,
                            postgres_value=pg_val,
                            sheets_value=sheet_val,
                            resolution=resolution,
                        )
                    )

            if row_drifted and not read_only_mode:
                reconciled_rows += 1

        # Apply drifted A..F cell updates in a single idempotent batch_update_values call
        if cell_patches and not read_only_mode:
            await execute_connector_call(
                session=session,
                tenant_id=t_id,
                credential=cred,
                operation="sheets.batch_update_values",
                is_write=True,
                idempotent=True,
                call_factory=lambda token: sheets_service.batch_update_values(
                    target_sheet_id, cell_patches, access_token=token
                ),
                actor_id=act_uuid,
                rate_limit_scope="sheets.sync",
                max_requests_per_minute=30,
                audit_target_type="sheets_drift_logs",
                audit_target_id=uuid.uuid4(),
                audit_details={
                    "spreadsheet_id": target_sheet_id,
                    "action": "overwrite_drifted_cells",
                    "cell_count": len(cell_patches),
                },
            )

        # Handle authoritative employees missing from Sheet
        enqueued_missing_count = 0
        missing_keys = [rk for rk in authoritative_by_key if rk not in seen_keys]
        if missing_keys:
            if read_only_mode:
                for rk in missing_keys:
                    emp_uuid, expected_row = authoritative_by_key[rk]
                    flagged_for_review_count += 1
                    drift_logs_to_insert.append(
                        SheetsDriftLog(
                            tenant_id=t_id,
                            spreadsheet_id=target_sheet_id,
                            sheet_name=target_tab,
                            entity_type="employee",
                            entity_id=str(emp_uuid),
                            field_name="missing_row",
                            postgres_value=str(expected_row[0]),
                            sheets_value=None,
                            resolution="flagged_for_human_review",
                            resolved_by=act_uuid,
                        )
                    )
                    drifts.append(
                        SheetsDriftItem(
                            entity_id=str(emp_uuid),
                            field_name="missing_row",
                            postgres_value=str(expected_row[0]),
                            sheets_value=None,
                            resolution="flagged_for_human_review",
                        )
                    )
            else:
                pending_keys = set(
                    (
                        await session.execute(
                            select(SheetsSyncQueue.row_key).where(
                                SheetsSyncQueue.tenant_id == t_id,
                                SheetsSyncQueue.row_key.in_(missing_keys),
                                SheetsSyncQueue.status == "pending",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for rk in missing_keys:
                    if rk in pending_keys:
                        continue
                    emp_uuid, expected_row = authoritative_by_key[rk]
                    await cls.enqueue_sync(
                        session=session,
                        tenant_id=t_id,
                        entity_type="employee",
                        entity_id=str(emp_uuid),
                        action="reconcile_upsert",
                        payload={
                            "employee_id": expected_row[0],
                            "name": expected_row[1],
                            "email": expected_row[2],
                            "department": expected_row[3],
                            "role": expected_row[4],
                            "status": expected_row[5],
                        },
                        spreadsheet_id=target_sheet_id,
                        sheet_name=target_tab,
                        purpose=PURPOSE_EMPLOYEE_DIRECTORY,
                        row_key=rk,
                    )
                    enqueued_missing_count += 1

        for log_entry in drift_logs_to_insert:
            session.add(log_entry)

        reconcile_now = datetime.now(UTC)
        await session.execute(
            update(TenantSpreadsheet)
            .where(
                TenantSpreadsheet.tenant_id == t_id,
                TenantSpreadsheet.id == registry_row.id,
            )
            .values(last_reconciled_at=reconcile_now, updated_at=reconcile_now)
        )

        if drifts or enqueued_missing_count > 0 or scan_truncated:
            await write_audit(
                session,
                action="sheets.drift_reconciled",
                target_type="sheets_drift_logs",
                target_id=uuid.uuid4(),
                details={
                    "spreadsheet_id": target_sheet_id,
                    "scanned_rows": len(scanned_entries),
                    "drifts_detected": len(drifts),
                    "reconciled_count": reconciled_rows,
                    "enqueued_missing_count": enqueued_missing_count,
                    "flagged_for_review_count": flagged_for_review_count,
                    "scan_truncated": scan_truncated,
                    "read_only_detect_only": read_only_mode,
                },
                actor_id=act_uuid,
                tenant_id=t_id,
            )

        await commit_and_reset_tenant(session, t_id)

        return SheetsReconcileResponse(
            status="completed",
            spreadsheet_id=target_sheet_id,
            scanned_rows=len(scanned_entries),
            drifts_detected=len(drifts),
            reconciled_count=reconciled_rows,
            enqueued_missing_count=enqueued_missing_count,
            flagged_for_review_count=flagged_for_review_count,
            scan_truncated=scan_truncated,
            read_only_detect_only=read_only_mode,
            drifts=drifts,
        )

    @classmethod
    async def sync_rows(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        spreadsheet_id: str | None = None,
        sheet_name: str = "Employees",
        rows: list[list[Any]] | None = None,
        mode: str = "append",
        range_name: str | None = None,
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """
        Appends or updates cell rows in an active registered Google Sheet for the tenant.
        Re-verifies active `tenant_spreadsheets` ownership at the service layer.
        """
        t_id = UUID(str(tenant_id))
        target_rows = rows or []
        purpose = resolve_sync_purpose(sheet_name=sheet_name)
        registry_row = await cls._resolve_target_registry_row(
            session,
            tenant_id=t_id,
            purpose=purpose,
            spreadsheet_id=spreadsheet_id,
        )
        target_sheet_id = registry_row.spreadsheet_id
        target_range = range_name or f"{sheet_name}!A2:G"

        cred = (
            await ConnectorService.get_credential_by_id(session, t_id, credential_id)
            if credential_id
            else await ConnectorService.get_active_credential(session, t_id, provider="google")
        )
        if cred.is_read_only:
            raise ReadOnlyConnectorError(
                f"Connector '{cred.id}' is configured in read-only mode. Sheets sync write is blocked."
            )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred.id}' requires reconnect. Sheets sync is paused."
            )

        sheets_service = get_sheets_service(t_id)
        op_name = "sheets.append_rows" if mode == "append" else "sheets.update_rows"

        async def _call(token: str) -> dict[str, Any]:
            if mode == "append":
                return await sheets_service.append_rows(
                    target_sheet_id, target_range, target_rows, access_token=token
                )
            return await sheets_service.update_rows(
                target_sheet_id, target_range, target_rows, access_token=token
            )

        result = await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation=op_name,
            is_write=True,
            idempotent=(mode != "append"),
            call_factory=_call,
            actor_id=actor_id,
            rate_limit_scope="sheets.sync",
            max_requests_per_minute=30,
            audit_target_type="sheets_sync",
            audit_target_id=target_sheet_id,
            audit_details={"mode": mode, "rows_count": len(target_rows), "range": target_range},
        )
        return result

    @classmethod
    async def read_range(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        spreadsheet_id: str,
        range_name: str,
        credential_id: UUID | str | None = None,
        actor_id: UUID | str | None = None,
    ) -> list[list[Any]]:
        """
        Reads cell values from an active registered spreadsheet range under drive.file scope.
        Re-verifies active `tenant_spreadsheets` ownership at the service layer.
        """
        t_id = UUID(str(tenant_id))
        registry_row = await cls._resolve_target_registry_row(
            session,
            tenant_id=t_id,
            purpose=PURPOSE_EMPLOYEE_DIRECTORY,
            spreadsheet_id=spreadsheet_id,
        )
        target_sheet_id = registry_row.spreadsheet_id

        cred = (
            await ConnectorService.get_credential_by_id(session, t_id, credential_id)
            if credential_id
            else await ConnectorService.get_active_credential(session, t_id, provider="google")
        )
        if cred.status == "needs_reconnect" or cred.jobs_paused:
            raise ConnectorAuthExpiredError(
                f"Connector '{cred.id}' requires reconnect. Sheets read is paused."
            )

        sheets_service = get_sheets_service(t_id)
        rows = await execute_connector_call(
            session=session,
            tenant_id=t_id,
            credential=cred,
            operation="sheets.read_range",
            is_write=False,
            call_factory=lambda token: sheets_service.read_range(
                target_sheet_id,
                range_name,
                access_token=token,
            ),
            actor_id=actor_id,
            rate_limit_scope="sheets.sync",
            max_requests_per_minute=30,
        )
        return rows
