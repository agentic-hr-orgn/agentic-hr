"""
Pydantic DTOs for Tenant Security Settings (P3-11 Maker-Checker Control).
"""

from datetime import datetime

from pydantic import BaseModel, Field


class TenantSecuritySettingsUpdateRequest(BaseModel):
    """Payload to update per-tenant security governance flags."""

    maker_checker_enforced: bool = Field(
        ...,
        description="When True (default), requesters including Owners cannot self-decide approvals.",
    )


class TenantSecuritySettingsResponse(BaseModel):
    """Authoritative response describing active per-tenant security settings."""

    tenant_id: str
    maker_checker_enforced: bool
    updated_by: str | None = None
    updated_at: datetime | None = None
