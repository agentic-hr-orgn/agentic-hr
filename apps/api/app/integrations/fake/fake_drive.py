"""
Fake Google Drive Service with per-tenant in-memory storage and deterministic fault injection.
Enforces ADR 006: drive.file scope least privilege.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.integrations.base import DriveFile, DriveFolder, DriveService
from app.integrations.fake._faults import FakeFaultController
from app.integrations.google._http import escape_drive_query_literal, validate_drive_id
from app.integrations.google.drive_client import (
    ALLOWED_DRIVE_MIME_TYPES,
    MAX_DRIVE_FILE_SIZE_BYTES,
    _reject_control_chars,
)
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorInvalidArgumentError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
)


class FakeDriveService(DriveService):
    """
    Fake Google Drive service storing files and folders in memory per tenant.
    Enforces ADR 006 & docs/oauth-scopes.md: drive.file only, no broad Drive access.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.metadata: dict[str, DriveFile] = {}
        self.folders: dict[str, DriveFolder] = {}
        self._faults = FakeFaultController("Drive")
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
        """Resets in-memory storage and fault injection flags."""
        self.files.clear()
        self.metadata.clear()
        self.folders.clear()
        self._faults.reset()
        self.simulate_401_on_next_call = False
        self.simulate_429_on_next_call = False
        self.simulate_503_on_next_call = False

    def _check_fault_injection(self, action: str = "drive_op") -> None:
        if self.simulate_401_on_next_call:
            self.simulate_401_on_next_call = False
            raise ConnectorAuthExpiredError("Simulated Google Drive 401 Unauthorized")
        if self.simulate_429_on_next_call:
            self.simulate_429_on_next_call = False
            raise ConnectorRateLimitError(
                "Simulated Google Drive 429 Too Many Requests", retry_after=1
            )
        if self.simulate_503_on_next_call:
            self.simulate_503_on_next_call = False
            raise ConnectorServiceUnavailableError(
                "Simulated Google Drive 503 Service Unavailable",
                request_sent=True,
            )
        self._faults.raise_if_injected(
            action=action,
            permanent_exc=ConnectorError,
            not_found_exc=FileNotFoundError,
        )

    async def ensure_tenant_folder(
        self,
        folder_name: str,
        parent_folder_id: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Ensures a dedicated tenant folder exists under drive.file; returns folder_id."""
        escape_drive_query_literal(folder_name, field_name="folder_name")
        valid_parent_id: str | None = None
        if parent_folder_id is not None:
            valid_parent_id = validate_drive_id(parent_folder_id, field_name="parent_folder_id")

        self._faults.record_request(
            "ensure_tenant_folder", folder_name=folder_name, parent_folder_id=valid_parent_id
        )
        await self._faults.run_before_response_hook("ensure_tenant_folder")
        self._check_fault_injection("ensure_tenant_folder")

        for f in self.folders.values():
            if f.name == folder_name and f.parent_folder_id == valid_parent_id:
                return f.folder_id

        folder_id = f"fake_folder_{uuid.uuid4().hex[:12]}"
        folder = DriveFolder(
            folder_id=folder_id,
            name=folder_name,
            parent_folder_id=valid_parent_id,
            web_view_link=f"https://drive.google.com/drive/folders/{folder_id}?usp=fake",
        )
        self.folders[folder_id] = folder
        return folder_id

    async def upload_file(
        self,
        name: str,
        content: bytes,
        mime_type: str,
        folder_id: str | None = None,
        access_token: str | None = None,
    ) -> DriveFile:
        """Upload a file (e.g., CV) created or opened by the app."""
        _reject_control_chars(name, "name")
        if not name.strip():
            raise ConnectorInvalidArgumentError("Invalid name -- must be non-empty.")
        _reject_control_chars(mime_type, "mime_type")
        clean_mime = mime_type.strip().lower()
        if clean_mime not in ALLOWED_DRIVE_MIME_TYPES:
            raise ValueError(
                f"MIME type '{mime_type}' is not permitted for Drive upload. "
                f"Allowed types: {sorted(ALLOWED_DRIVE_MIME_TYPES)}"
            )
        if len(content) > MAX_DRIVE_FILE_SIZE_BYTES:
            raise ValueError(
                f"File size ({len(content)} bytes) exceeds the maximum allowed limit of "
                f"{MAX_DRIVE_FILE_SIZE_BYTES} bytes (10MB)."
            )
        valid_folder_id: str | None = None
        if folder_id is not None:
            valid_folder_id = validate_drive_id(folder_id, field_name="folder_id")

        self._faults.record_request(
            "upload_file", name=name, mime_type=clean_mime, folder_id=valid_folder_id
        )
        await self._faults.run_before_response_hook("upload_file")
        self._check_fault_injection("upload_file")

        file_id = f"fake_file_{uuid.uuid4().hex[:12]}"
        self.files[file_id] = content
        now = datetime.now(UTC)
        drive_file = DriveFile(
            file_id=file_id,
            name=name,
            mime_type=clean_mime,
            size_bytes=len(content),
            web_view_link=f"https://drive.google.com/file/d/{file_id}/view?usp=fake",
            folder_id=valid_folder_id,
            created_time=now,
            modified_time=now,
        )
        self.metadata[file_id] = drive_file
        return drive_file

    async def download_file(
        self,
        file_id: str,
        access_token: str | None = None,
    ) -> bytes:
        """Downloads the binary content of a file owned by the app."""
        valid_file_id = validate_drive_id(file_id, field_name="file_id")
        self._faults.record_request("download_file", file_id=valid_file_id)
        await self._faults.run_before_response_hook("download_file")
        self._check_fault_injection("download_file")

        if self._faults.pop_content_invalid_grant():
            return b"%PDF-1.4\nNote: invalid_grant must not trip tenant circuit breaker\n"

        if valid_file_id not in self.files:
            raise FileNotFoundError(f"File with ID '{valid_file_id}' not found in Drive.")
        return self.files[valid_file_id]

    async def list_files(
        self,
        folder_id: str | None = None,
        page_size: int = 50,
        access_token: str | None = None,
    ) -> list[DriveFile]:
        """Lists files created/opened by the app, optionally filtered by folder_id."""
        if not isinstance(page_size, int) or isinstance(page_size, bool) or page_size < 1:
            raise ConnectorInvalidArgumentError("Invalid page_size -- must be a positive integer.")
        valid_folder_id: str | None = None
        if folder_id is not None:
            valid_folder_id = validate_drive_id(folder_id, field_name="folder_id")

        self._faults.record_request("list_files", folder_id=valid_folder_id, page_size=page_size)
        await self._faults.run_before_response_hook("list_files")
        self._check_fault_injection("list_files")

        results = list(self.metadata.values())
        if valid_folder_id is not None:
            results = [f for f in results if f.folder_id == valid_folder_id]
        return results[:page_size]
