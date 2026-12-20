"""
Fake Google Calendar Service with per-tenant in-memory storage and deterministic fault injection.
Enforces ADR 006: calendar.events scope least privilege.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, time
from typing import Any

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
from app.integrations.fake._faults import FakeFaultController
from app.integrations.google._http import (
    validate_calendar_id,
    validate_event_id,
    validate_iana_timezone,
)
from app.integrations.google.calendar_client import _resolve_all_day_dates
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
)

__all__ = [
    "DEFAULT_TIMEZONE",
    "FakeCalendarService",
    "get_karachi_tz",
    "normalize_to_karachi_tz",
]


class FakeCalendarService(CalendarService):
    """
    Fake Google Calendar service recording scheduled events in memory per tenant.
    Enforces ADR 006: Stage 1/3 USE_FAKE_INTEGRATIONS=true, no real calendar events.
    """

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._faults = FakeFaultController("Calendar")
        self.simulate_401_on_next_call: bool = False
        self.simulate_429_on_next_call: bool = False
        self.simulate_503_on_next_call: bool = False

    @property
    def recorded_requests(self) -> list[dict[str, Any]]:
        return self._faults.recorded_requests

    def set_before_response_hook(self, hook: Callable[[str], Awaitable[None]] | None) -> None:
        self._faults.before_response_hook = hook

    def inject_fault(
        self,
        fault_kind: str,
        *,
        retry_after: int = 1,
        reason: str | None = None,
        count: int = 1,
    ) -> None:
        self._faults.inject_fault(fault_kind, retry_after=retry_after, reason=reason, count=count)

    def reset(self) -> None:
        """Resets in-memory events and fault injection flags."""
        self.events.clear()
        self._faults.reset()
        self.simulate_401_on_next_call = False
        self.simulate_429_on_next_call = False
        self.simulate_503_on_next_call = False

    def _check_fault_injection(self, action: str = "calendar_op") -> None:
        if self.simulate_401_on_next_call:
            self.simulate_401_on_next_call = False
            raise ConnectorAuthExpiredError("Simulated Google Calendar 401 Unauthorized")
        if self.simulate_429_on_next_call:
            self.simulate_429_on_next_call = False
            raise ConnectorRateLimitError(
                "Simulated Google Calendar 429 Too Many Requests", retry_after=1
            )
        if self.simulate_503_on_next_call:
            self.simulate_503_on_next_call = False
            raise ConnectorServiceUnavailableError(
                "Simulated Google Calendar 503 Service Unavailable",
                request_sent=True,
            )
        self._faults.raise_if_injected(
            action=action,
            permanent_exc=ConnectorError,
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
        self._faults.record_request("get_free_busy", calendar_ids=validated_ids)
        await self._faults.run_before_response_hook("get_free_busy")
        self._check_fault_injection("get_free_busy")

        t_min = normalize_to_karachi_tz(time_min)
        t_max = normalize_to_karachi_tz(time_max)
        busy_map: dict[str, list[TimeSlot]] = {cal_id: [] for cal_id in validated_ids}
        for ev in self.events:
            ev_start = normalize_to_karachi_tz(datetime.fromisoformat(ev["start"]))
            ev_end = normalize_to_karachi_tz(datetime.fromisoformat(ev["end"]))
            if ev_start < t_max and ev_end > t_min:
                slot = TimeSlot(start_time=ev_start, end_time=ev_end)
                for cal_id in validated_ids:
                    if cal_id == ev.get("calendar_id", "primary") or cal_id in ev.get(
                        "attendees", []
                    ):
                        busy_map[cal_id].append(slot)
        return busy_map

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
        cal_id = validate_calendar_id(event.calendar_id or "primary")
        if event.event_id is not None:
            validate_event_id(event.event_id)
        effective_tz = (
            validate_iana_timezone(event.timezone) if event.timezone else DEFAULT_TIMEZONE
        )
        self._faults.record_request(
            "create_event",
            calendar_id=cal_id,
            event_id=event.event_id,
            add_meet_link=event.add_meet_link,
            all_day=event.all_day,
            timezone=effective_tz,
        )
        await self._faults.run_before_response_hook("create_event")
        self._check_fault_injection("create_event")

        if event.event_id:
            for existing in self.events:
                if (
                    existing["id"] == event.event_id
                    and existing.get("calendar_id", "primary") == cal_id
                ):
                    return {
                        "event_id": existing["id"],
                        "status": existing.get("status", "confirmed"),
                        "fake": True,
                        "hangout_link": existing.get("hangout_link"),
                        "details": existing,
                    }

        s_time = normalize_to_timezone(event.start_time, effective_tz)
        e_time = normalize_to_timezone(event.end_time, effective_tz)

        if event.all_day:
            start_d, excl_end_d = _resolve_all_day_dates(s_time, e_time)
            start_payload: dict[str, Any] = {"date": start_d.isoformat()}
            end_payload: dict[str, Any] = {"date": excl_end_d.isoformat()}
            stored_start = datetime.combine(start_d, time(0, 0), tzinfo=s_time.tzinfo).isoformat()
            stored_end = datetime.combine(excl_end_d, time(0, 0), tzinfo=s_time.tzinfo).isoformat()
        else:
            start_payload = {"dateTime": s_time.isoformat(), "timeZone": effective_tz}
            end_payload = {"dateTime": e_time.isoformat(), "timeZone": effective_tz}
            stored_start = s_time.isoformat()
            stored_end = e_time.isoformat()

        event_id = event.event_id or f"fake_event_{uuid.uuid4().hex[:8]}"
        hangout_link = (
            f"https://meet.google.com/fake-{uuid.uuid4().hex[:4]}" if event.add_meet_link else None
        )
        record = {
            "id": event_id,
            "title": event.title,
            "start": stored_start,
            "end": stored_end,
            "start_payload": start_payload,
            "end_payload": end_payload,
            "all_day": event.all_day,
            "timezone": effective_tz,
            "attendees": event.attendees,
            "description": event.description,
            "location": event.location,
            "calendar_id": cal_id,
            "add_meet_link": event.add_meet_link,
            "status": "confirmed",
            "hangout_link": hangout_link,
        }
        self.events.append(record)
        return {
            "event_id": event_id,
            "status": "confirmed",
            "fake": True,
            "hangout_link": hangout_link,
            "details": record,
        }

    async def update_event(
        self,
        event_id: str,
        event: CalendarEventUpdate,
        calendar_id: str = "primary",
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Updates/reschedules an existing calendar event."""
        cal_id = validate_calendar_id(calendar_id or "primary")
        valid_event_id = validate_event_id(event_id)
        self._faults.record_request("update_event", calendar_id=cal_id, event_id=valid_event_id)
        await self._faults.run_before_response_hook("update_event")
        self._check_fault_injection("update_event")

        for ev in self.events:
            if ev["id"] == valid_event_id and ev.get("calendar_id", "primary") == cal_id:
                if event.title is not None:
                    ev["title"] = event.title
                if event.start_time is not None:
                    ev["start"] = normalize_to_karachi_tz(event.start_time).isoformat()
                if event.end_time is not None:
                    ev["end"] = normalize_to_karachi_tz(event.end_time).isoformat()
                if event.attendees is not None:
                    ev["attendees"] = event.attendees
                if event.description is not None:
                    ev["description"] = event.description
                if event.location is not None:
                    ev["location"] = event.location
                return {
                    "event_id": valid_event_id,
                    "status": "updated",
                    "fake": True,
                    "details": ev,
                }
        raise ValueError(f"Event with ID '{valid_event_id}' not found in calendar '{cal_id}'.")

    async def cancel_event(
        self,
        event_id: str,
        calendar_id: str = "primary",
        access_token: str | None = None,
    ) -> bool:
        """Cancels/deletes an existing calendar event."""
        cal_id = validate_calendar_id(calendar_id or "primary")
        valid_event_id = validate_event_id(event_id)
        self._faults.record_request("cancel_event", calendar_id=cal_id, event_id=valid_event_id)
        await self._faults.run_before_response_hook("cancel_event")
        if self._faults.pop_kind("410"):
            return False
        self._check_fault_injection("cancel_event")

        for i, ev in enumerate(self.events):
            if ev["id"] == valid_event_id and ev.get("calendar_id", "primary") == cal_id:
                self.events.pop(i)
                return True
        return False
