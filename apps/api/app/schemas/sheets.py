"""
Pydantic Schemas for Google Sheets Registry, Synchronization, and Drift Management.
"""

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.timezones import KarachiDatetime


class SheetsProvisionRequest(BaseModel):
    """Payload to idempotently provision a tenant's Google Spreadsheet and tabs."""

    title: str | None = Field(
        None,
        min_length=1,
        max_length=120,
        description="Optional spreadsheet title override.",
    )


class TenantSpreadsheetResponse(BaseModel):
    """Registered active or archived tenant spreadsheet record."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    credential_id: UUID | None
    purpose: str
    spreadsheet_id: str
    sheet_name: str
    title: str
    status: str
    last_synced_at: KarachiDatetime | None
    last_reconciled_at: KarachiDatetime | None
    created_by: UUID | None
    created_at: KarachiDatetime
    updated_at: KarachiDatetime


class SheetsProvisionResponse(BaseModel):
    """Result of idempotent tenant Google Spreadsheet provisioning."""

    spreadsheet_id: str
    title: str
    spreadsheets: list[TenantSpreadsheetResponse] = Field(default_factory=list)


class SheetsSyncRequest(BaseModel):
    """Payload to trigger immediate synchronization of pending queue or drift reconcile."""

    spreadsheet_id: str | None = Field(
        None, description="Optional Google Spreadsheet ID. Defaults to active tenant sheet."
    )
    sheet_name: str = Field("Employees", description="Target worksheet tab name.")
    entity_type: str = Field("employee", description="Entity collection to sync.")
    batch_size: int = Field(50, ge=1, le=5000, description="Max queue rows to process.")


class SheetsSyncResponse(BaseModel):
    """Result of a sync queue execution."""

    status: str
    processed_count: int
    completed_count: int
    failed_count: int
    spreadsheet_id: str
    details: list[dict[str, Any]] = Field(default_factory=list)


class SheetsDriftItem(BaseModel):
    """Detailed discrepancy between PostgreSQL and Google Sheets."""

    entity_id: str
    field_name: str
    postgres_value: str | None
    sheets_value: str | None
    resolution: str


class SheetsReconcileResponse(BaseModel):
    """Result of a drift detection and authoritative reconciliation run."""

    status: str
    spreadsheet_id: str
    scanned_rows: int
    drifts_detected: int
    reconciled_count: int
    enqueued_missing_count: int = 0
    flagged_for_review_count: int = 0
    scan_truncated: bool = False
    read_only_detect_only: bool = False
    drifts: list[SheetsDriftItem] = Field(default_factory=list)


class SheetsDriftLogResponse(BaseModel):
    """Audit log entry for a detected and reconciled drift discrepancy."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    spreadsheet_id: str
    sheet_name: str
    entity_type: str
    entity_id: str
    field_name: str
    postgres_value: str | None
    sheets_value: str | None
    resolution: str
    resolved_by: UUID | None
    created_at: KarachiDatetime
