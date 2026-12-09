"""
Per-tenant connector factory & isolated FakeRegistry (P3-20).
"""

from uuid import UUID

from app.core.config import settings
from app.integrations.base import (
    CalendarService,
    DriveService,
    EmailService,
    SheetsService,
)
from app.integrations.fake.fake_calendar import FakeCalendarService
from app.integrations.fake.fake_drive import FakeDriveService
from app.integrations.fake.fake_gmail import FakeGmailService
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.integrations.google.calendar_client import GoogleCalendarService
from app.integrations.google.drive_client import GoogleDriveService
from app.integrations.google.gmail_client import GoogleGmailService
from app.integrations.google.sheets_client import GoogleSheetsService


class FakeRegistry:
    """Per-tenant registry isolating fake connector state and fault injection across tenants."""

    def __init__(self) -> None:
        self._email: dict[UUID, FakeGmailService] = {}
        self._calendar: dict[UUID, FakeCalendarService] = {}
        self._drive: dict[UUID, FakeDriveService] = {}
        self._sheets: dict[UUID, FakeSheetsService] = {}

    @staticmethod
    def normalize_tenant_id(tenant_id: UUID | str | None) -> UUID:
        if tenant_id is None:
            raise ValueError("tenant_id is required when USE_FAKE_INTEGRATIONS=true -- got None.")
        raw = str(tenant_id).strip()
        if not raw:
            raise ValueError(
                "tenant_id is required when USE_FAKE_INTEGRATIONS=true -- got empty string."
            )
        return UUID(raw)

    def get_email(self, tenant_id: UUID | str | None) -> FakeGmailService:
        t_id = self.normalize_tenant_id(tenant_id)
        if t_id not in self._email:
            self._email[t_id] = FakeGmailService()
        return self._email[t_id]

    def get_calendar(self, tenant_id: UUID | str | None) -> FakeCalendarService:
        t_id = self.normalize_tenant_id(tenant_id)
        if t_id not in self._calendar:
            self._calendar[t_id] = FakeCalendarService()
        return self._calendar[t_id]

    def get_drive(self, tenant_id: UUID | str | None) -> FakeDriveService:
        t_id = self.normalize_tenant_id(tenant_id)
        if t_id not in self._drive:
            self._drive[t_id] = FakeDriveService()
        return self._drive[t_id]

    def get_sheets(self, tenant_id: UUID | str | None) -> FakeSheetsService:
        t_id = self.normalize_tenant_id(tenant_id)
        if t_id not in self._sheets:
            self._sheets[t_id] = FakeSheetsService()
        return self._sheets[t_id]

    def reset_tenant(self, tenant_id: UUID | str) -> None:
        t_id = self.normalize_tenant_id(tenant_id)
        for store in (self._email, self._calendar, self._drive, self._sheets):
            svc = store.get(t_id)
            if svc is not None:
                svc.reset()

    def reset_all(self) -> None:
        for store in (self._email, self._calendar, self._drive, self._sheets):
            for svc in store.values():
                svc.reset()
            store.clear()


_fake_registry = FakeRegistry()


def reset_fake_tenant(tenant_id: UUID | str) -> None:
    """Resets all fake connector state and fault flags for a single tenant."""
    _fake_registry.reset_tenant(tenant_id)


def reset_all_fakes() -> None:
    """Clears all per-tenant fake registries across the process (for test cleanup)."""
    _fake_registry.reset_all()


def get_email_service(tenant_id: UUID | str | None = None) -> EmailService:
    if settings.USE_FAKE_INTEGRATIONS:
        return _fake_registry.get_email(tenant_id)
    return GoogleGmailService()


def get_calendar_service(tenant_id: UUID | str | None = None) -> CalendarService:
    if settings.USE_FAKE_INTEGRATIONS:
        return _fake_registry.get_calendar(tenant_id)
    return GoogleCalendarService()


def get_drive_service(tenant_id: UUID | str | None = None) -> DriveService:
    if settings.USE_FAKE_INTEGRATIONS:
        return _fake_registry.get_drive(tenant_id)
    return GoogleDriveService()


def get_sheets_service(tenant_id: UUID | str | None = None) -> SheetsService:
    if settings.USE_FAKE_INTEGRATIONS:
        return _fake_registry.get_sheets(tenant_id)
    return GoogleSheetsService()
