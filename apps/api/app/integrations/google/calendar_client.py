"""
Google Calendar Service Client (Real HTTP/API Implementation).
Scope: https://www.googleapis.com/auth/calendar.events ONLY per ADR 006.
Mandatory Default Timezone: Asia/Karachi (PKT, UTC+05:00).
"""

import base64
import hashlib
import logging
import uuid
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx

from app.core.timezones import (
    DEFAULT_TIMEZONE,
    get_karachi_tz,
    normalize_to_karachi_tz,
    normalize_to_timezone,
)
from app.integrations.base import (
    CalendarEvent,
    CalendarEventUpdate,
    CalendarService,
    TimeSlot,
)
from app.integrations.google._http import (
    classify_google_response,
    execute_google_http,
    quote_path_segment,
    validate_calendar_id,
    validate_event_id,
    validate_iana_timezone,
)

logger = logging.getLogger("agentic_hr.integrations.google.calendar")

__all__ = [
    "DEFAULT_TIMEZONE",
    "GoogleCalendarService",
    "derive_google_calendar_event_id",
    "get_karachi_tz",
    "normalize_to_karachi_tz",
]


def derive_google_calendar_event_id(tenant_id: UUID | str, idempotency_key: str) -> str:
    """
    Derives a deterministic 26-char Google Calendar event ID strictly within [a-v0-9]
    using RFC 4648 base32hex encoding of SHA-256(tenant_id:idempotency_key).
    """
    t_id = UUID(str(tenant_id))
    digest = hashlib.sha256(f"{t_id}:{idempotency_key}".encode()).digest()
    return base64.b32hexencode(digest).decode("ascii").lower().rstrip("=")[:26]


class GoogleCalendarService(CalendarService):
    """
    Real Google Calendar service client via Google Calendar API v3.
    Scope: https://www.googleapis.com/auth/calendar.events ONLY per ADR 006.
    """

    ALLOWED_SCOPE = "https://www.googleapis.com/auth/calendar.events"

    def __init__(
        self,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.transport = transport

    def _handle_error_response(self, resp: httpx.Response, action: str) -> None:
        classify_google_response(
            resp,
            service="Calendar",
            action=action,
            not_found_exc=ValueError,
        )

    async def get_free_busy(
        self,
        calendar_ids: list[str],
        time_min: datetime,
        time_max: datetime,
        access_token: str | None = None,
    ) -> dict[str, list[TimeSlot]]:
        """Queries free/busy windows for given calendar IDs within the time window."""
        validated_ids = [validate_calendar_id(cid) for cid in calendar_ids]
        t_min = normalize_to_karachi_tz(time_min)
        t_max = normalize_to_karachi_tz(time_max)

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "timeMin": t_min.isoformat(),
            "timeMax": t_max.isoformat(),
            "timeZone": DEFAULT_TIMEZONE,
            "items": [{"id": cid} for cid in validated_ids],
        }

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "POST",
                "https://www.googleapis.com/calendar/v3/freeBusy",
                service="Calendar",
                action="get_free_busy",
                headers=headers,
                json=payload,
            )
            self._handle_error_response(resp, "get_free_busy")
            data = resp.json()

            calendars_data = data.get("calendars", {})
            result: dict[str, list[TimeSlot]] = {}
            for cid in validated_ids:
                busy_list = calendars_data.get(cid, {}).get("busy", [])
                slots = [
                    TimeSlot(
                        start_time=datetime.fromisoformat(b["start"]),
                        end_time=datetime.fromisoformat(b["end"]),
                    )
                    for b in busy_list
                ]
                result[cid] = slots
            return result

    async def check_conflicts(
        self,
        calendar_ids: list[str],
        start_time: datetime,
        end_time: datetime,
        access_token: str | None = None,
    ) -> bool:
        """Returns True if any busy slot conflicts with the requested window."""
        free_busy = await self.get_free_busy(
            calendar_ids, time_min=start_time, time_max=end_time, access_token=access_token
        )
        for busy_slots in free_busy.values():
            if len(busy_slots) > 0:
                return True
        return False

    async def create_event(
        self,
        event: CalendarEvent,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Creates an interview or meeting event in the configured timezone with optional Meet link."""
        effective_tz = (
            validate_iana_timezone(event.timezone) if event.timezone else DEFAULT_TIMEZONE
        )
        s_time = normalize_to_timezone(event.start_time, effective_tz)
        e_time = normalize_to_timezone(event.end_time, effective_tz)

        cal_id = quote_path_segment(validate_calendar_id(event.calendar_id or "primary"))
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        req_body: dict[str, Any] = {
            "summary": event.title,
            "start": {"dateTime": s_time.isoformat(), "timeZone": effective_tz},
            "end": {"dateTime": e_time.isoformat(), "timeZone": effective_tz},
            "attendees": [{"email": a} for a in event.attendees],
        }
        safe_event_id: str | None = None
        if event.event_id:
            valid_event_id = validate_event_id(event.event_id)
            safe_event_id = quote_path_segment(valid_event_id)
            req_body["id"] = valid_event_id

        if event.add_meet_link:
            req_body["conferenceData"] = {
                "createRequest": {
                    "requestId": event.event_id or f"meet_{uuid.uuid4().hex[:12]}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            }

        if event.description:
            req_body["description"] = event.description
        if event.location:
            req_body["location"] = event.location

        post_params = {"conferenceDataVersion": 1} if event.add_meet_link else None
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "POST",
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
                service="Calendar",
                action="create_event",
                headers=headers,
                params=post_params,
                json=req_body,
            )
            if resp.status_code == 409 and safe_event_id is not None:
                get_resp = await execute_google_http(
                    client,
                    "GET",
                    f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events/{safe_event_id}",
                    service="Calendar",
                    action="create_event.get_existing",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                    },
                )
                self._handle_error_response(get_resp, "create_event.get_existing")
                data = get_resp.json()
            else:
                self._handle_error_response(resp, "create_event")
                data = resp.json()

            hangout_link = data.get("hangoutLink")
            if not hangout_link and data.get("conferenceData", {}).get("entryPoints"):
                for ep in data["conferenceData"]["entryPoints"]:
                    if ep.get("entryPointType") == "video":
                        hangout_link = ep.get("uri")
                        break

            return {
                "event_id": data["id"],
                "status": data.get("status", "confirmed"),
                "hangout_link": hangout_link,
                "fake": False,
                "details": data,
            }

    async def update_event(
        self,
        event_id: str,
        event: CalendarEventUpdate,
        calendar_id: str = "primary",
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Updates or reschedules an existing calendar event."""
        cal_id = quote_path_segment(validate_calendar_id(calendar_id or "primary"))
        safe_event_id = quote_path_segment(validate_event_id(event_id))
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        patch_body: dict[str, Any] = {}
        if event.title is not None:
            patch_body["summary"] = event.title
        if event.description is not None:
            patch_body["description"] = event.description
        if event.location is not None:
            patch_body["location"] = event.location
        if event.start_time is not None:
            s_time = normalize_to_karachi_tz(event.start_time)
            patch_body["start"] = {"dateTime": s_time.isoformat(), "timeZone": DEFAULT_TIMEZONE}
        if event.end_time is not None:
            e_time = normalize_to_karachi_tz(event.end_time)
            patch_body["end"] = {"dateTime": e_time.isoformat(), "timeZone": DEFAULT_TIMEZONE}
        if event.attendees is not None:
            patch_body["attendees"] = [{"email": a} for a in event.attendees]

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "PATCH",
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events/{safe_event_id}",
                service="Calendar",
                action="update_event",
                headers=headers,
                json=patch_body,
            )
            self._handle_error_response(resp, "update_event")
            data = resp.json()
            return {
                "event_id": event_id,
                "status": data.get("status", "updated"),
                "fake": False,
                "details": data,
            }

    async def cancel_event(
        self,
        event_id: str,
        calendar_id: str = "primary",
        access_token: str | None = None,
    ) -> bool:
        """Cancels or deletes an existing calendar event."""
        cal_id = quote_path_segment(validate_calendar_id(calendar_id or "primary"))
        safe_event_id = quote_path_segment(validate_event_id(event_id))
        headers = {
            "Authorization": f"Bearer {access_token}",
        }
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "DELETE",
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events/{safe_event_id}",
                service="Calendar",
                action="cancel_event",
                headers=headers,
            )
            if resp.status_code in (200, 204):
                return True
            self._handle_error_response(resp, "cancel_event")
            return False
