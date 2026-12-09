"""
Strict deterministic input validation and tenant-ownership checks for FastMCP tools (P2-34).
"""

import base64
import binascii
import math
import re
import zoneinfo
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezones import KARACHI_TZ_NAME, to_karachi
from app.integrations.google._http import validate_calendar_id
from app.integrations.google.drive_client import MAX_DRIVE_FILE_SIZE_BYTES
from app.mcp.exceptions import MCPInvalidArgumentError, MCPPermissionDeniedError
from app.models.drive import DriveFileRecord
from app.models.onboarding_state import OnboardingState
from app.models.sheets import SheetsDriftLog, SheetsSyncQueue
from app.services.connector_service import ConnectorInvalidArgumentError

# Sheets validation constants
ALLOWED_SHEETS_MODES: frozenset[str] = frozenset({"append", "update"})
MAX_SHEETS_ROWS: int = 500
MAX_SHEETS_COLS: int = 20
MAX_SHEETS_CELL_CHARS: int = 1000
FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@")
_SHEET_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{1,100}$")
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_A1_RANGE_RE = re.compile(
    r"^(?:(?:'[A-Za-z0-9 _-]{1,100}'|[A-Za-z0-9 _-]{1,100})!)?"
    r"[A-Z]{1,3}(?:[1-9][0-9]{0,6}(?::[A-Z]{1,3}(?:[1-9][0-9]{0,6})?)?|:[A-Z]{1,3})$"
)
_SPREADSHEET_MIME_TYPES: tuple[str, ...] = (
    "application/vnd.google-apps.spreadsheet",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)

# Drive validation constants
MAX_UPLOAD_SIZE_BYTES: int = MAX_DRIVE_FILE_SIZE_BYTES
MAX_BASE64_UPLOAD_CHARS: int = math.ceil(MAX_UPLOAD_SIZE_BYTES * 4 / 3) + 8
MAX_DRIVE_PAGE_SIZE: int = 100

# Gmail validation constants
MAX_EMAIL_SUBJECT_CHARS: int = 200
MAX_EMAIL_BODY_CHARS: int = 50_000
MAX_SENT_MESSAGES_LIMIT: int = 100
MAX_SENT_MESSAGES_OFFSET: int = 10_000
ALLOWED_SENT_MESSAGE_STATUSES: frozenset[str] = frozenset(
    {
        "sending",
        "sent",
        "deferred",
        "unknown",
        "failed",
        "bounced",
        "hard_bounced",
        "soft_bounced",
        "queued",
        "pending",
        "delivered",
    }
)
_SINGLE_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)

# Calendar validation constants
MAX_CALENDAR_ATTENDEES: int = 50
MAX_CALENDAR_IDS: int = 20
_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9._%+-]+(?:@[A-Za-z0-9.-]+)?$")


def _reject_control_chars(value: str, field_name: str) -> None:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise MCPInvalidArgumentError(
            f"Invalid {field_name} -- CR, LF, and NUL characters are forbidden."
        )


def validate_sheets_mode(mode: str) -> str:
    """Validates Sheets sync mode against allowed operations."""
    if not isinstance(mode, str):
        raise MCPInvalidArgumentError("Invalid mode -- must be 'append' or 'update'.")
    cleaned = mode.strip().lower()
    if cleaned not in ALLOWED_SHEETS_MODES:
        raise MCPInvalidArgumentError(
            f"Invalid Sheets mode {mode!r} -- expected one of: append, update."
        )
    return cleaned


def validate_sheet_name(sheet_name: str) -> str:
    """Validates worksheet tab name against safe character and length bounds."""
    if not isinstance(sheet_name, str):
        raise MCPInvalidArgumentError("Invalid sheet_name -- must be a string.")
    _reject_control_chars(sheet_name, "sheet_name")
    cleaned = sheet_name.strip()
    if not cleaned or not _SHEET_NAME_RE.fullmatch(cleaned):
        raise MCPInvalidArgumentError(
            "Invalid sheet_name -- must be 1..100 characters matching [A-Za-z0-9 _-]."
        )
    return cleaned


def validate_a1_range(range_name: str | None, *, allow_none: bool = False) -> str | None:
    """Validates an A1 notation range string (optionally sheet-qualified)."""
    if range_name is None:
        if allow_none:
            return None
        raise MCPInvalidArgumentError("Invalid range_name -- range_name is required.")
    if not isinstance(range_name, str):
        raise MCPInvalidArgumentError("Invalid range_name -- must be a string.")
    _reject_control_chars(range_name, "range_name")
    cleaned = range_name.strip()
    if not cleaned or not _A1_RANGE_RE.fullmatch(cleaned):
        raise MCPInvalidArgumentError(
            f"Invalid range_name {range_name!r} -- expected strict A1 notation (e.g. 'Employees!A1:F50')."
        )
    return cleaned


def validate_sheets_rows(rows: list[list[Any]] | None) -> list[list[Any]] | None:
    """Validates Sheets row count, column count, primitive cell types, and rejects formulas."""
    if rows is None:
        return None
    if not isinstance(rows, list):
        raise MCPInvalidArgumentError("Invalid rows -- must be a list of row lists.")
    if len(rows) > MAX_SHEETS_ROWS:
        raise MCPInvalidArgumentError(
            f"Too many Sheets rows ({len(rows)}) -- maximum allowed is {MAX_SHEETS_ROWS}."
        )
    for r_idx, row in enumerate(rows):
        if not isinstance(row, list):
            raise MCPInvalidArgumentError(
                f"Invalid row at index {r_idx} -- each row must be a list."
            )
        if len(row) > MAX_SHEETS_COLS:
            raise MCPInvalidArgumentError(
                f"Too many columns in row {r_idx} ({len(row)}) -- maximum allowed is {MAX_SHEETS_COLS}."
            )
        for c_idx, cell in enumerate(row):
            if cell is None or isinstance(cell, bool | int):
                continue
            if isinstance(cell, float):
                if not math.isfinite(cell):
                    raise MCPInvalidArgumentError(
                        f"Invalid non-finite float at row {r_idx}, col {c_idx}."
                    )
                continue
            if isinstance(cell, str):
                if "\x00" in cell:
                    raise MCPInvalidArgumentError(
                        f"Invalid NUL byte in cell at row {r_idx}, col {c_idx}."
                    )
                if len(cell) > MAX_SHEETS_CELL_CHARS:
                    raise MCPInvalidArgumentError(
                        f"Cell at row {r_idx}, col {c_idx} exceeds {MAX_SHEETS_CELL_CHARS} characters."
                    )
                stripped = cell.lstrip()
                if stripped.startswith(FORMULA_PREFIXES):
                    raise MCPInvalidArgumentError(
                        f"Formula-like cell prefix rejected at row {r_idx}, col {c_idx} -- "
                        "cells cannot start with '=', '+', '-', or '@'."
                    )
                continue
            raise MCPInvalidArgumentError(
                f"Unsupported cell type {type(cell).__name__} at row {r_idx}, col {c_idx} -- "
                "only str, int, float, bool, or None are permitted."
            )
    return rows


def validate_spreadsheet_id_format(spreadsheet_id: str) -> str:
    """Validates Google Spreadsheet ID syntax."""
    if not isinstance(spreadsheet_id, str):
        raise MCPInvalidArgumentError("Invalid spreadsheet_id -- must be a string.")
    _reject_control_chars(spreadsheet_id, "spreadsheet_id")
    cleaned = spreadsheet_id.strip()
    if not cleaned or not _SPREADSHEET_ID_RE.fullmatch(cleaned):
        raise MCPInvalidArgumentError(
            "Invalid spreadsheet_id -- must be 1..255 characters matching [A-Za-z0-9_-]."
        )
    return cleaned


async def verify_tenant_spreadsheet_ownership(
    session: AsyncSession,
    tenant_id: UUID,
    spreadsheet_id: str,
) -> str:
    """
    Fail-closed check verifying that spreadsheet_id is registered to tenant_id in at least one
    authoritative Forced-RLS table (drive_files, sheets_sync_queue, sheets_drift_logs, or
    onboarding_state.structure_config).
    """
    cleaned = validate_spreadsheet_id_format(spreadsheet_id)

    drive_match = (
        await session.execute(
            select(DriveFileRecord.id)
            .where(
                DriveFileRecord.tenant_id == tenant_id,
                DriveFileRecord.drive_file_id == cleaned,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if drive_match is not None:
        return cleaned

    queue_match = (
        await session.execute(
            select(SheetsSyncQueue.id)
            .where(
                SheetsSyncQueue.tenant_id == tenant_id,
                SheetsSyncQueue.spreadsheet_id == cleaned,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if queue_match is not None:
        return cleaned

    drift_match = (
        await session.execute(
            select(SheetsDriftLog.id)
            .where(
                SheetsDriftLog.tenant_id == tenant_id,
                SheetsDriftLog.spreadsheet_id == cleaned,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if drift_match is not None:
        return cleaned

    onb_match = (
        await session.execute(
            select(OnboardingState.id)
            .where(
                OnboardingState.tenant_id == tenant_id,
                OnboardingState.structure_config["spreadsheet_id"].astext == cleaned,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if onb_match is not None:
        return cleaned

    raise MCPPermissionDeniedError(
        f"Spreadsheet '{cleaned}' is not registered to tenant '{tenant_id}' -- access denied."
    )


async def resolve_tenant_default_spreadsheet(
    session: AsyncSession,
    tenant_id: UUID,
) -> str:
    """
    Resolves a tenant's own registered spreadsheet_id when spreadsheet_id=None.
    Fails closed with MCPPermissionDeniedError if no spreadsheet is registered for tenant_id.
    """
    onb_sheet = (
        await session.execute(
            select(OnboardingState.structure_config["spreadsheet_id"].astext)
            .where(
                OnboardingState.tenant_id == tenant_id,
                OnboardingState.structure_config["spreadsheet_id"].astext.is_not(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(onb_sheet, str) and onb_sheet.strip():
        return validate_spreadsheet_id_format(onb_sheet)

    drive_sheet = (
        await session.execute(
            select(DriveFileRecord.drive_file_id)
            .where(
                DriveFileRecord.tenant_id == tenant_id,
                DriveFileRecord.mime_type.in_(_SPREADSHEET_MIME_TYPES),
            )
            .order_by(desc(DriveFileRecord.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(drive_sheet, str) and drive_sheet.strip():
        return validate_spreadsheet_id_format(drive_sheet)

    queue_sheet = (
        await session.execute(
            select(SheetsSyncQueue.spreadsheet_id)
            .where(SheetsSyncQueue.tenant_id == tenant_id)
            .order_by(desc(SheetsSyncQueue.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(queue_sheet, str) and queue_sheet.strip():
        return validate_spreadsheet_id_format(queue_sheet)

    drift_sheet = (
        await session.execute(
            select(SheetsDriftLog.spreadsheet_id)
            .where(SheetsDriftLog.tenant_id == tenant_id)
            .order_by(desc(SheetsDriftLog.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(drift_sheet, str) and drift_sheet.strip():
        return validate_spreadsheet_id_format(drift_sheet)

    raise MCPPermissionDeniedError(
        f"No spreadsheet is registered for tenant '{tenant_id}' -- "
        "register a tenant spreadsheet before syncing."
    )


def decode_bounded_base64(content_base64: str) -> bytes:
    """
    Enforces pre-decode raw character length limit before calling .strip() or base64.b64decode,
    then strictly validates base64 and decoded byte size.
    """
    if not isinstance(content_base64, str):
        raise MCPInvalidArgumentError("Invalid content_base64 -- must be a base64 string.")
    if len(content_base64) > MAX_BASE64_UPLOAD_CHARS:
        raise MCPInvalidArgumentError(
            f"Encoded payload length ({len(content_base64)} chars) exceeds maximum allowed "
            f"{MAX_BASE64_UPLOAD_CHARS} base64 characters."
        )
    cleaned = content_base64.strip()
    if not cleaned:
        raise MCPInvalidArgumentError("Invalid content_base64 -- payload must not be empty.")
    try:
        raw_bytes = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MCPInvalidArgumentError(f"Invalid base64 content -- {exc}") from exc

    if len(raw_bytes) > MAX_UPLOAD_SIZE_BYTES:
        raise MCPInvalidArgumentError(
            f"Decoded file size ({len(raw_bytes)} bytes) exceeds maximum allowed "
            f"{MAX_UPLOAD_SIZE_BYTES} bytes."
        )
    return raw_bytes


def clamp_drive_page_size(page_size: int) -> int:
    """Validates and clamps Drive listing page_size to 1..100."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise MCPInvalidArgumentError("Invalid page_size -- must be an integer.")
    return max(1, min(page_size, MAX_DRIVE_PAGE_SIZE))


def validate_drive_text_arg(value: str, field_name: str, max_len: int = 255) -> str:
    """Validates non-empty Drive identifier/name arguments without control characters."""
    if not isinstance(value, str):
        raise MCPInvalidArgumentError(f"Invalid {field_name} -- must be a string.")
    _reject_control_chars(value, field_name)
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise MCPInvalidArgumentError(
            f"Invalid {field_name} -- must be 1..{max_len} non-whitespace characters."
        )
    return cleaned


def validate_single_email(email: str, field_name: str = "email") -> str:
    """Validates a single email address, blocking header injection and multiple recipients."""
    if not isinstance(email, str):
        raise MCPInvalidArgumentError(f"Invalid {field_name} -- must be an email string.")
    _reject_control_chars(email, field_name)
    cleaned = email.strip()
    if not cleaned or len(cleaned) > 254 or not _SINGLE_EMAIL_RE.fullmatch(cleaned):
        raise MCPInvalidArgumentError(
            f"Invalid {field_name} {email!r} -- expected a single valid email address."
        )
    return cleaned.lower()


def validate_send_email_args(
    to_email: str,
    subject: str,
    body_text: str,
) -> tuple[str, str, str]:
    """Validates outbound email recipient, subject, and body bounds."""
    clean_to = validate_single_email(to_email, "to_email")
    if not isinstance(subject, str):
        raise MCPInvalidArgumentError("Invalid subject -- must be a string.")
    _reject_control_chars(subject, "subject")
    clean_subject = subject.strip()
    if not clean_subject or len(clean_subject) > MAX_EMAIL_SUBJECT_CHARS:
        raise MCPInvalidArgumentError(
            f"Invalid subject -- length must be 1..{MAX_EMAIL_SUBJECT_CHARS} characters."
        )
    if not isinstance(body_text, str):
        raise MCPInvalidArgumentError("Invalid body_text -- must be a string.")
    if "\x00" in body_text:
        raise MCPInvalidArgumentError("Invalid body_text -- NUL bytes are forbidden.")
    if len(body_text) > MAX_EMAIL_BODY_CHARS:
        raise MCPInvalidArgumentError(
            f"Invalid body_text -- length {len(body_text)} exceeds {MAX_EMAIL_BODY_CHARS} characters."
        )
    return clean_to, clean_subject, body_text


def escape_ilike_literal(value: str) -> str:
    """Escapes backslash and SQL LIKE wildcard characters (%, _) for literal matching."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_sent_messages_query(
    status: str | None,
    recipient_email: str | None,
    limit: int,
    offset: int,
) -> tuple[str | None, str | None, int, int]:
    """Validates and bounds list_sent_messages_tool query parameters."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise MCPInvalidArgumentError("Invalid limit -- must be an integer.")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise MCPInvalidArgumentError("Invalid offset -- must be an integer.")
    if offset < 0:
        raise MCPInvalidArgumentError("Invalid offset -- must be >= 0.")

    clamped_limit = max(1, min(limit, MAX_SENT_MESSAGES_LIMIT))
    clamped_offset = min(offset, MAX_SENT_MESSAGES_OFFSET)

    clean_status: str | None = None
    if status is not None:
        if not isinstance(status, str):
            raise MCPInvalidArgumentError("Invalid status -- must be a string.")
        _reject_control_chars(status, "status")
        candidate_status = status.strip().lower()
        if candidate_status:
            if candidate_status not in ALLOWED_SENT_MESSAGE_STATUSES:
                raise MCPInvalidArgumentError(
                    f"Invalid status {status!r} -- allowed values: "
                    f"{', '.join(sorted(ALLOWED_SENT_MESSAGE_STATUSES))}."
                )
            clean_status = candidate_status

    escaped_recipient: str | None = None
    if recipient_email is not None:
        if not isinstance(recipient_email, str):
            raise MCPInvalidArgumentError("Invalid recipient_email -- must be a string.")
        _reject_control_chars(recipient_email, "recipient_email")
        stripped_email = recipient_email.strip()
        if len(stripped_email) > 254:
            raise MCPInvalidArgumentError("Invalid recipient_email -- exceeds 254 characters.")
        if stripped_email:
            escaped_recipient = escape_ilike_literal(stripped_email)

    return clean_status, escaped_recipient, clamped_limit, clamped_offset


def validate_mcp_timezone(timezone_name: str | None) -> str | None:
    """Validates an optional IANA timezone name, mapping ZoneInfo errors to MCPInvalidArgumentError."""
    if timezone_name is None:
        return None
    if not isinstance(timezone_name, str):
        raise MCPInvalidArgumentError("Invalid timezone -- must be a valid IANA timezone string.")
    _reject_control_chars(timezone_name, "timezone")
    cleaned = timezone_name.strip()
    if not cleaned or len(cleaned) > 64:
        raise MCPInvalidArgumentError("Invalid timezone -- must be a non-empty IANA timezone name.")
    try:
        zoneinfo.ZoneInfo(cleaned)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise MCPInvalidArgumentError(
            f"Invalid timezone {timezone_name!r} -- expected a valid IANA timezone name."
        ) from exc
    return cleaned


def validate_mcp_calendar_id(calendar_id: str) -> str:
    """Validates a Google Calendar ID, mapping ConnectorInvalidArgumentError to MCPInvalidArgumentError."""
    if not isinstance(calendar_id, str):
        raise MCPInvalidArgumentError("Invalid calendar_id -- must be a string.")
    _reject_control_chars(calendar_id, "calendar_id")
    cleaned = calendar_id.strip()
    try:
        return validate_calendar_id(cleaned)
    except ConnectorInvalidArgumentError as exc:
        raise MCPInvalidArgumentError(str(exc)) from exc


def parse_mcp_iso_datetime(
    value: str,
    field_name: str,
    *,
    timezone_name: str = KARACHI_TZ_NAME,
) -> datetime:
    """Parses an ISO-8601 datetime string into Asia/Karachi timezone, mapping errors cleanly."""
    if not isinstance(value, str):
        raise MCPInvalidArgumentError(f"Invalid {field_name} -- expected an ISO-8601 string.")
    _reject_control_chars(value, field_name)
    cleaned = value.strip()
    if not cleaned:
        raise MCPInvalidArgumentError(f"Invalid {field_name} -- datetime string must not be empty.")
    validated_tz = validate_mcp_timezone(timezone_name) or KARACHI_TZ_NAME
    try:
        parsed = datetime.fromisoformat(cleaned)
    except (ValueError, TypeError) as exc:
        raise MCPInvalidArgumentError(
            f"Invalid {field_name} {value!r} -- expected ISO-8601 datetime ({exc})."
        ) from exc
    try:
        return to_karachi(parsed, source_tz=validated_tz)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as exc:
        raise MCPInvalidArgumentError(f"Invalid {field_name} timezone -- {exc}") from exc


def validate_calendar_attendees(attendees: list[str] | None) -> list[str] | None:
    """Validates calendar attendee count (<= 50) and email syntax."""
    if attendees is None:
        return None
    if not isinstance(attendees, list):
        raise MCPInvalidArgumentError("Invalid attendees -- must be a list of email strings.")
    if len(attendees) > MAX_CALENDAR_ATTENDEES:
        raise MCPInvalidArgumentError(
            f"Too many attendees ({len(attendees)}) -- maximum allowed is {MAX_CALENDAR_ATTENDEES}."
        )
    return [validate_single_email(att, f"attendees[{idx}]") for idx, att in enumerate(attendees)]


def validate_calendar_ids(calendar_ids: list[str]) -> list[str]:
    """Validates free/busy calendar_ids list (1..20 entries)."""
    if not isinstance(calendar_ids, list) or not calendar_ids:
        raise MCPInvalidArgumentError(
            "Invalid calendar_ids -- must be a non-empty list of calendar IDs."
        )
    if len(calendar_ids) > MAX_CALENDAR_IDS:
        raise MCPInvalidArgumentError(
            f"Too many calendar_ids ({len(calendar_ids)}) -- maximum allowed is {MAX_CALENDAR_IDS}."
        )
    cleaned_ids: list[str] = []
    for idx, cal_id in enumerate(calendar_ids):
        if not isinstance(cal_id, str):
            raise MCPInvalidArgumentError(f"Invalid calendar_ids[{idx}] -- must be a string.")
        _reject_control_chars(cal_id, f"calendar_ids[{idx}]")
        cleaned = cal_id.strip()
        if not cleaned or len(cleaned) > 254 or not _CALENDAR_ID_RE.fullmatch(cleaned):
            raise MCPInvalidArgumentError(
                f"Invalid calendar_ids[{idx}] {cal_id!r} -- expected 'primary' or a valid calendar ID."
            )
        cleaned_ids.append(cleaned)
    return cleaned_ids
