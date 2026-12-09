"""
Google Calendar FastMCP Server for Agentic HR Core.
Exposes get_calendar_free_busy_tool, create_calendar_event_tool,
update_calendar_event_tool, and cancel_calendar_event_tool under ADR 006 calendar.events scope.
Enforces Asia/Karachi (PKT, UTC+05:00) normalization and Google Meet link generation.
"""

import zoneinfo
from typing import Any

from app.core.timezones import KARACHI_TZ_NAME, iso_pkt
from app.mcp.base import FastMCP
from app.mcp.context import get_current_mcp_context, get_mcp_session
from app.mcp.exceptions import MCPInvalidArgumentError
from app.mcp.guardrails import mcp_guardrail
from app.mcp.validation import (
    parse_mcp_iso_datetime,
    validate_calendar_attendees,
    validate_calendar_ids,
    validate_drive_text_arg,
    validate_mcp_calendar_id,
    validate_mcp_timezone,
)
from app.services.calendar_service import CalendarSchedulingService
from app.services.connector_service import ConnectorInvalidArgumentError

calendar_mcp_server = FastMCP(
    name="agentic-hr-calendar",
    instructions="Google Calendar connector tools for scheduling candidate interviews, panel sessions, and querying availability in Asia/Karachi timezone.",
)


@calendar_mcp_server.tool(
    name="get_calendar_free_busy_tool",
    description="Queries free/busy availability for attendee calendars. Normalized to Asia/Karachi timezone.",
)
@mcp_guardrail("get_calendar_free_busy_tool", is_write=False)
async def get_calendar_free_busy_tool(
    calendar_ids: list[str],
    time_min: str,
    time_max: str,
) -> dict[str, list[dict[str, str]]]:
    """
    Returns busy time slots for requested calendar IDs.
    """
    ctx = get_current_mcp_context()
    clean_calendar_ids = validate_calendar_ids(calendar_ids)
    dt_min = parse_mcp_iso_datetime(time_min, "time_min")
    dt_max = parse_mcp_iso_datetime(time_max, "time_max")
    if dt_max <= dt_min:
        raise MCPInvalidArgumentError("Invalid time window -- time_max must be after time_min.")

    async with get_mcp_session(ctx) as session:
        free_busy_map = await CalendarSchedulingService.get_free_busy(
            session=session,
            tenant_id=ctx.tenant_id,
            calendar_ids=clean_calendar_ids,
            time_min=dt_min,
            time_max=dt_max,
            credential_id=ctx.credential_id,
            actor_id=ctx.user_id,
        )
        return {
            cal_id: [
                {
                    "start_time": iso_pkt(slot.start_time) or "",
                    "end_time": iso_pkt(slot.end_time) or "",
                }
                for slot in slots
            ]
            for cal_id, slots in free_busy_map.items()
        }


@calendar_mcp_server.tool(
    name="create_calendar_event_tool",
    description="Schedules a calendar event with optional Google Meet link generation in tenant or Asia/Karachi timezone. Enforces read-only check and idempotency.",
)
@mcp_guardrail("create_calendar_event_tool", is_write=True)
async def create_calendar_event_tool(
    title: str,
    start_time: str,
    end_time: str,
    attendees: list[str] | None = None,
    description: str | None = None,
    location: str | None = None,
    calendar_id: str = "primary",
    timezone: str | None = None,
    add_meet_link: bool = True,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """
    Creates a calendar event with optional Meet link.
    """
    ctx = get_current_mcp_context()
    clean_title = validate_drive_text_arg(title, "title", max_len=300)
    clean_tz = validate_mcp_timezone(timezone)
    clean_calendar_id = validate_mcp_calendar_id(calendar_id)
    parse_tz = clean_tz or KARACHI_TZ_NAME
    dt_start = parse_mcp_iso_datetime(start_time, "start_time", timezone_name=parse_tz)
    dt_end = parse_mcp_iso_datetime(end_time, "end_time", timezone_name=parse_tz)
    if dt_end <= dt_start:
        raise MCPInvalidArgumentError("Invalid event window -- end_time must be after start_time.")
    clean_attendees = validate_calendar_attendees(attendees)

    async with get_mcp_session(ctx) as session:
        try:
            record = await CalendarSchedulingService.create_event(
                session=session,
                tenant_id=ctx.tenant_id,
                title=clean_title,
                start_time=dt_start,
                end_time=dt_end,
                attendees=clean_attendees,
                description=description,
                location=location,
                calendar_id=clean_calendar_id,
                timezone=clean_tz,
                add_meet_link=add_meet_link,
                idempotency_key=idempotency_key,
                credential_id=ctx.credential_id,
                actor_id=ctx.user_id,
            )
        except (zoneinfo.ZoneInfoNotFoundError, ConnectorInvalidArgumentError, ValueError) as exc:
            raise MCPInvalidArgumentError(f"Invalid calendar argument -- {exc}") from exc
        return {
            "id": str(record.id),
            "calendar_event_id": record.google_event_id,
            "google_event_id": record.google_event_id,
            "title": record.title,
            "description": record.description,
            "location": record.location,
            "meeting_link": record.hangout_link,
            "hangout_link": record.hangout_link,
            "start_time": iso_pkt(record.start_time),
            "end_time": iso_pkt(record.end_time),
            "timezone": record.timezone,
            "attendees": record.attendees,
            "status": record.status,
            "created_at": iso_pkt(record.created_at),
        }


@calendar_mcp_server.tool(
    name="update_calendar_event_tool",
    description="Updates an existing calendar event timing, attendees, title, or description in Asia/Karachi timezone.",
)
@mcp_guardrail("update_calendar_event_tool", is_write=True)
async def update_calendar_event_tool(
    event_id: str,
    calendar_id: str = "primary",
    title: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    description: str | None = None,
    location: str | None = None,
    attendees: list[str] | None = None,
) -> dict[str, Any]:
    """
    Updates calendar event details.
    """
    ctx = get_current_mcp_context()
    clean_event_id = validate_drive_text_arg(event_id, "event_id", max_len=255)
    clean_calendar_id = validate_mcp_calendar_id(calendar_id)
    clean_title = (
        validate_drive_text_arg(title, "title", max_len=300) if title is not None else None
    )
    dt_start = parse_mcp_iso_datetime(start_time, "start_time") if start_time is not None else None
    dt_end = parse_mcp_iso_datetime(end_time, "end_time") if end_time is not None else None
    if dt_start is not None and dt_end is not None and dt_end <= dt_start:
        raise MCPInvalidArgumentError("Invalid event window -- end_time must be after start_time.")
    clean_attendees = validate_calendar_attendees(attendees)

    async with get_mcp_session(ctx) as session:
        record = await CalendarSchedulingService.update_event(
            session=session,
            tenant_id=ctx.tenant_id,
            event_id=clean_event_id,
            calendar_id=clean_calendar_id,
            title=clean_title,
            start_time=dt_start,
            end_time=dt_end,
            description=description,
            location=location,
            attendees=clean_attendees,
            credential_id=ctx.credential_id,
            actor_id=ctx.user_id,
        )
        return {
            "id": str(record.id),
            "calendar_event_id": record.google_event_id,
            "google_event_id": record.google_event_id,
            "title": record.title,
            "description": record.description,
            "location": record.location,
            "meeting_link": record.hangout_link,
            "hangout_link": record.hangout_link,
            "start_time": iso_pkt(record.start_time),
            "end_time": iso_pkt(record.end_time),
            "timezone": record.timezone,
            "attendees": record.attendees,
            "status": record.status,
            "updated_at": iso_pkt(record.updated_at),
        }


@calendar_mcp_server.tool(
    name="cancel_calendar_event_tool",
    description="Cancels an interview schedule event in Google Calendar.",
)
@mcp_guardrail("cancel_calendar_event_tool", is_write=True)
async def cancel_calendar_event_tool(
    event_id: str,
    calendar_id: str = "primary",
) -> dict[str, Any]:
    """
    Cancels a calendar event.
    """
    ctx = get_current_mcp_context()
    clean_event_id = validate_drive_text_arg(event_id, "event_id", max_len=255)
    clean_calendar_id = validate_mcp_calendar_id(calendar_id)
    async with get_mcp_session(ctx) as session:
        success = await CalendarSchedulingService.cancel_event(
            session=session,
            tenant_id=ctx.tenant_id,
            event_id=clean_event_id,
            calendar_id=clean_calendar_id,
            credential_id=ctx.credential_id,
            actor_id=ctx.user_id,
        )
        return {
            "event_id": clean_event_id,
            "status": "cancelled" if success else "failed",
            "success": bool(success),
        }
