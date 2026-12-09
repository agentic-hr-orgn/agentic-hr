"""
Google Drive Service Client (Real HTTP/API Implementation).
Scope: https://www.googleapis.com/auth/drive.file ONLY per ADR 006.
"""

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

from app.integrations.base import DriveFile, DriveService
from app.integrations.google._http import (
    classify_google_response,
    escape_drive_query_literal,
    execute_google_http,
    quote_path_segment,
    validate_drive_id,
)
from app.services.connector_service import ConnectorInvalidArgumentError

logger = logging.getLogger("agentic_hr.integrations.google.drive")

ALLOWED_DRIVE_MIME_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "image/png",
    "image/jpeg",
    "text/csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
}

MAX_DRIVE_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB limit
MAX_DRIVE_LIST_PAGES = 20


def _reject_control_chars(value: str, field_name: str) -> None:
    if not isinstance(value, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ConnectorInvalidArgumentError(
            f"Invalid {field_name} -- CR, LF, NUL, and control characters are forbidden."
        )


class GoogleDriveService(DriveService):
    """
    Real Google Drive service client via Google Drive API v3.
    Scope: https://www.googleapis.com/auth/drive.file ONLY per ADR 006.
    """

    ALLOWED_SCOPE = "https://www.googleapis.com/auth/drive.file"

    def __init__(
        self,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.transport = transport

    def _validate_file(self, content: bytes, mime_type: str) -> None:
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

    def _handle_error_response(self, resp: httpx.Response, action: str) -> None:
        classify_google_response(
            resp,
            service="Drive",
            action=action,
            not_found_exc=FileNotFoundError,
        )

    async def ensure_tenant_folder(
        self,
        folder_name: str,
        parent_folder_id: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Finds or creates a dedicated per-tenant root folder in Google Drive."""
        escaped_folder_name = escape_drive_query_literal(folder_name, field_name="folder_name")
        valid_parent_id: str | None = None
        if parent_folder_id is not None:
            valid_parent_id = validate_drive_id(parent_folder_id, field_name="parent_folder_id")

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }

        q_parts = [
            f"name = '{escaped_folder_name}'",
            "mimeType = 'application/vnd.google-apps.folder'",
            "trashed = false",
        ]
        if valid_parent_id is not None:
            escaped_parent_id = escape_drive_query_literal(
                valid_parent_id, field_name="parent_folder_id"
            )
            q_parts.append(f"'{escaped_parent_id}' in parents")
        query_str = " and ".join(q_parts)

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "GET",
                "https://www.googleapis.com/drive/v3/files",
                service="Drive",
                action="ensure_tenant_folder.find",
                headers=headers,
                params={"q": query_str, "fields": "files(id, name, parents)"},
            )
            self._handle_error_response(resp, "ensure_tenant_folder.find")
            files = resp.json().get("files", [])
            if files:
                return files[0]["id"]

            create_body: dict[str, Any] = {
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder",
            }
            if valid_parent_id is not None:
                create_body["parents"] = [valid_parent_id]

            resp_create = await execute_google_http(
                client,
                "POST",
                "https://www.googleapis.com/drive/v3/files",
                service="Drive",
                action="ensure_tenant_folder.create",
                headers=headers,
                json=create_body,
            )
            self._handle_error_response(resp_create, "ensure_tenant_folder.create")
            return resp_create.json()["id"]

    async def upload_file(
        self,
        name: str,
        content: bytes,
        mime_type: str,
        folder_id: str | None = None,
        access_token: str | None = None,
    ) -> DriveFile:
        """Uploads a file strictly inside the tenant folder using multipart upload."""
        _reject_control_chars(name, "name")
        if not name.strip():
            raise ConnectorInvalidArgumentError("Invalid name -- must be non-empty.")
        _reject_control_chars(mime_type, "mime_type")
        clean_mime = mime_type.strip().lower()
        self._validate_file(content, clean_mime)

        valid_folder_id: str | None = None
        if folder_id is not None:
            valid_folder_id = validate_drive_id(folder_id, field_name="folder_id")

        boundary = f"===============agentic_hr_{uuid.uuid4().hex}==============="
        metadata: dict[str, Any] = {"name": name}
        if valid_folder_id is not None:
            metadata["parents"] = [valid_folder_id]

        metadata_json = json.dumps(metadata)
        body_parts = [
            f"--{boundary}\r\n".encode(),
            b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
            metadata_json.encode(),
            b"\r\n",
            f"--{boundary}\r\n".encode(),
            f"Content-Type: {clean_mime}\r\n\r\n".encode(),
            content,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        multipart_body = b"".join(body_parts)

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
            "Content-Length": str(len(multipart_body)),
        }

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "POST",
                "https://www.googleapis.com/upload/drive/v3/files",
                service="Drive",
                action="upload_file",
                params={
                    "uploadType": "multipart",
                    "fields": "id, name, mimeType, size, webViewLink, parents, createdTime, modifiedTime",
                },
                headers=headers,
                content=multipart_body,
            )
            self._handle_error_response(resp, "upload_file")
            data = resp.json()

            created_time = (
                datetime.fromisoformat(data["createdTime"])
                if data.get("createdTime")
                else datetime.now(UTC)
            )
            modified_time = (
                datetime.fromisoformat(data["modifiedTime"])
                if data.get("modifiedTime")
                else datetime.now(UTC)
            )
            size_bytes = int(data.get("size", len(content)))
            parents = data.get("parents", [])
            parent_id = parents[0] if parents else valid_folder_id

            return DriveFile(
                file_id=data["id"],
                name=data.get("name", name),
                mime_type=data.get("mimeType", clean_mime),
                size_bytes=size_bytes,
                web_view_link=data.get("webViewLink"),
                folder_id=parent_id,
                created_time=created_time,
                modified_time=modified_time,
            )

    async def download_file(
        self,
        file_id: str,
        access_token: str | None = None,
    ) -> bytes:
        """Downloads file binary bytes from Google Drive."""
        valid_file_id = validate_drive_id(file_id, field_name="file_id")
        safe_file_id = quote_path_segment(valid_file_id)
        headers = {
            "Authorization": f"Bearer {access_token}",
        }
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                "GET",
                f"https://www.googleapis.com/drive/v3/files/{safe_file_id}",
                service="Drive",
                action="download_file",
                params={"alt": "media"},
                headers=headers,
            )
            self._handle_error_response(resp, "download_file")
            return resp.content

    async def list_files(
        self,
        folder_id: str | None = None,
        page_size: int = 50,
        access_token: str | None = None,
    ) -> list[DriveFile]:
        """Lists files in the tenant folder created/opened by the app."""
        if not isinstance(page_size, int) or page_size < 1:
            raise ConnectorInvalidArgumentError("Invalid page_size -- must be a positive integer.")

        valid_folder_id: str | None = None
        if folder_id is not None:
            valid_folder_id = validate_drive_id(folder_id, field_name="folder_id")

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        q_parts = ["trashed = false"]
        if valid_folder_id is not None:
            escaped_folder_id = escape_drive_query_literal(valid_folder_id, field_name="folder_id")
            q_parts.append(f"'{escaped_folder_id}' in parents")
        query_str = " and ".join(q_parts)

        result: list[DriveFile] = []
        page_token: str | None = None
        fields_spec = (
            "nextPageToken, "
            "files(id, name, mimeType, size, webViewLink, parents, createdTime, modifiedTime)"
        )

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            for _ in range(MAX_DRIVE_LIST_PAGES):
                remaining = page_size - len(result)
                if remaining <= 0:
                    break
                params: dict[str, Any] = {
                    "q": query_str,
                    "pageSize": min(remaining, 1000),
                    "fields": fields_spec,
                }
                if page_token:
                    params["pageToken"] = page_token

                resp = await execute_google_http(
                    client,
                    "GET",
                    "https://www.googleapis.com/drive/v3/files",
                    service="Drive",
                    action="list_files",
                    headers=headers,
                    params=params,
                )
                self._handle_error_response(resp, "list_files")
                body = resp.json()
                items = body.get("files", [])
                for item in items:
                    created_time = (
                        datetime.fromisoformat(item["createdTime"])
                        if item.get("createdTime")
                        else None
                    )
                    modified_time = (
                        datetime.fromisoformat(item["modifiedTime"])
                        if item.get("modifiedTime")
                        else None
                    )
                    parents = item.get("parents", [])
                    p_id = parents[0] if parents else valid_folder_id
                    result.append(
                        DriveFile(
                            file_id=item["id"],
                            name=item["name"],
                            mime_type=item["mimeType"],
                            size_bytes=int(item.get("size", 0)),
                            web_view_link=item.get("webViewLink"),
                            folder_id=p_id,
                            created_time=created_time,
                            modified_time=modified_time,
                        )
                    )
                    if len(result) >= page_size:
                        break

                next_token = body.get("nextPageToken")
                if not next_token or len(result) >= page_size:
                    break
                page_token = str(next_token)

        return result[:page_size]
