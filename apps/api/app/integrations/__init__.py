"""Integration services abstraction layer (ADR 006)."""

from app.integrations.factory import (
    FakeRegistry,
    get_calendar_service,
    get_drive_service,
    get_email_service,
    get_sheets_service,
    reset_all_fakes,
    reset_fake_tenant,
)

__all__ = [
    "FakeRegistry",
    "get_calendar_service",
    "get_drive_service",
    "get_email_service",
    "get_sheets_service",
    "reset_all_fakes",
    "reset_fake_tenant",
]
