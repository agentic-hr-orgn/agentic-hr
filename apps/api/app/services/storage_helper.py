"""
Reusable Tenant-Scoped File Storage Helper for Agentic HR Core (Stage 4+ / P2-31).

Supports:
- Cloud & local object storage providers via `ObjectStorageProvider` (`local`, `s3`, `gcs`, `memory`)
- Legacy read-only / explicit `google_drive` support via `DriveManagerService` (`drive.file` scope)
- Wire vs. plaintext SHA-256 checksum split (`content_sha256` verified via `hmac.compare_digest`)
- App-layer AES-256-GCM envelope encryption for identity documents (`encrypt_bytes` / `decrypt_bytes`)
"""

import hashlib
import hmac
import io
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import (
    EncryptionContext,
    FieldEncryptionError,
    decrypt_bytes,
    encrypt_bytes,
)
from app.services.drive_service import DriveManagerService
from app.services.object_storage import (
    LocalDiskStorage,
    build_tenant_storage_key,
    get_local_storage_root,
    get_object_storage,
)

logger = logging.getLogger("agentic_hr.services.storage")

MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
UPLOAD_READ_CHUNK_BYTES = 64 * 1024  # 64 KB

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_OBJECT_STORAGE_BACKENDS = frozenset({"local", "s3", "gcs", "memory"})

__all__ = [
    "DOCX_MIME",
    "MAX_UPLOAD_SIZE_BYTES",
    "UPLOAD_READ_CHUNK_BYTES",
    "XLSX_MIME",
    "StorageHelper",
    "StorageIntegrityError",
    "StoredFileRef",
    "get_local_storage_root",
    "read_upload_bytes_limited",
    "sanitize_filename",
    "validate_file_magic_bytes",
]


class StorageIntegrityError(Exception):
    """
    Raised when a stored document fails cryptographic decryption, AAD authentication,
    or plaintext SHA-256 integrity verification. Never carries file bytes or keys.
    """

    def __init__(
        self,
        message: str,
        *,
        tenant_id: str | None = None,
        storage_provider: str | None = None,
        storage_key: str | None = None,
        document_id: str | None = None,
        reason: str = "integrity_failure",
    ) -> None:
        super().__init__(message)
        self.tenant_id = tenant_id
        self.storage_provider = storage_provider
        self.storage_key = storage_key
        self.document_id = document_id
        self.reason = reason


@dataclass(frozen=True)
class StoredFileRef:
    """Reference to a persisted file in object storage or legacy Google Drive storage."""

    storage_provider: str
    storage_key: str
    size_bytes: int
    web_view_link: str | None = None
    content_sha256: str = ""
    encrypted: bool = False


def sanitize_filename(file_name: str) -> str:
    """Strips path separators, traversal tokens, and unsafe characters from an uploaded filename."""
    base = Path(str(file_name or "file")).name.replace("\x00", "").strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "uploaded_file"
    return cleaned[:180]


async def read_upload_bytes_limited(
    file: UploadFile,
    max_bytes: int = MAX_UPLOAD_SIZE_BYTES,
    *,
    error_code: str = "FILE_TOO_LARGE",
) -> bytes:
    """
    Streams an `UploadFile` in 64KB chunks and aborts immediately if total bytes
    exceed `max_bytes`, preventing unbounded `await file.read()` memory exhaustion.
    """
    buf = bytearray()
    while True:
        chunk = await file.read(UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            mb_label = round(max_bytes / (1024 * 1024), 1)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"{error_code}: Uploaded file exceeds maximum allowed limit of "
                    f"{max_bytes} bytes ({mb_label:g}MB)."
                ),
            )
    return bytes(buf)


def validate_file_magic_bytes(
    content: bytes,
    expected_mime: str,
    *,
    error_code: str = "INVALID_FILE_SIGNATURE",
) -> None:
    """
    Verifies that the binary magic bytes / container structure of `content` match
    `expected_mime`, blocking spoofed executables or invalid archives before storage or OCR/RAG.
    """
    if not content:
        return

    mime = (expected_mime or "").split(";")[0].strip().lower()
    head = content[:32].lstrip(b"\xef\xbb\xbf")

    if mime == "application/pdf":
        if not head.startswith(b"%PDF-"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Invalid PDF magic-byte signature (expected '%PDF-').",
            )
        return

    if mime == "image/png":
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Invalid PNG magic-byte signature.",
            )
        return

    if mime == "image/jpeg":
        if not content.startswith(b"\xff\xd8\xff"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Invalid JPEG magic-byte signature.",
            )
        return

    if mime in (DOCX_MIME, XLSX_MIME):
        required_prefix = "word/" if mime == DOCX_MIME else "xl/"
        fmt_label = "DOCX" if mime == DOCX_MIME else "XLSX"
        if not content.startswith(b"PK\x03\x04"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Invalid {fmt_label} OOXML signature (expected ZIP header).",
            )
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = set(zf.namelist())
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Corrupted {fmt_label} OOXML archive.",
            ) from exc

        if "[Content_Types].xml" not in names or not any(
            n.startswith(required_prefix) for n in names
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"{error_code}: Archive is missing required {fmt_label} OOXML structure "
                    f"('[Content_Types].xml' and '{required_prefix}*')."
                ),
            )
        return

    if mime == "text/plain":
        if b"\x00" in content or content.startswith(
            (b"MZ", b"\x7fELF", b"%PDF-", b"PK\x03\x04", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Binary content is not allowed for 'text/plain' uploads.",
            )
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{error_code}: Plain-text uploads must be valid UTF-8.",
            ) from exc
        return


class StorageHelper:
    """
    Tenant-isolated storage abstraction for Policy Documents and Employee Documents.
    """

    @staticmethod
    def _resolve_local_path(tenant_id: UUID | str, storage_key: str) -> Path:
        local = LocalDiskStorage(prefix=settings.STORAGE_PREFIX)
        return local._resolve_path(
            storage_key,
            tenant_id=tenant_id,
            allow_legacy_tenant_root=True,
        )

    @classmethod
    async def store_file(
        cls,
        *,
        tenant_id: UUID | str,
        category: str,
        file_name: str,
        content: bytes,
        mime_type: str,
        storage_provider: str | None = None,
        session: AsyncSession | None = None,
        actor_id: UUID | str | None = None,
        drive_folder_id: str | None = None,
        idempotency_key: str | None = None,
        encrypt: bool = False,
        encryption_entity_type: str = "employee_document",
    ) -> StoredFileRef:
        """
        Persists bytes to the configured object storage backend (`local`, `s3`, `gcs`, `memory`)
        or explicit legacy `google_drive`.

        Computes `content_sha256` on plaintext bytes, optionally envelope-encrypts the payload
        into `wire_bytes`, and sends `wire_sha256_hex = sha256(wire_bytes)` to the storage provider.
        """
        if not content:
            raise ValueError("Uploaded file content cannot be empty.")
        if len(content) > MAX_UPLOAD_SIZE_BYTES:
            raise ValueError(
                f"File size ({len(content)} bytes) exceeds maximum limit of "
                f"{MAX_UPLOAD_SIZE_BYTES} bytes (10MB)."
            )

        provider = (storage_provider or settings.STORAGE_BACKEND or "local").strip().lower()
        t_str = str(UUID(str(tenant_id)))
        safe_category = _SAFE_FILENAME_RE.sub("_", category.strip().lower()).strip("_") or "files"
        safe_name = sanitize_filename(file_name)
        plaintext_sha256 = hashlib.sha256(content).hexdigest()

        if provider in _OBJECT_STORAGE_BACKENDS:
            storage_key = build_tenant_storage_key(
                t_str,
                safe_category,
                safe_name,
                prefix=settings.STORAGE_PREFIX,
            )
            if encrypt:
                ctx = EncryptionContext(
                    tenant_id=t_str,
                    entity_type=encryption_entity_type,
                    record_id=storage_key,
                    field_name="content",
                )
                wire_bytes = encrypt_bytes(content, ctx)
                wire_content_type = "application/octet-stream"
            else:
                wire_bytes = content
                wire_content_type = mime_type

            wire_sha256_hex = hashlib.sha256(wire_bytes).hexdigest()
            backend_provider = get_object_storage(provider)
            await backend_provider.put(
                storage_key,
                wire_bytes,
                wire_content_type,
                wire_sha256_hex,
                tenant_id=t_str,
            )
            return StoredFileRef(
                storage_provider=provider,
                storage_key=storage_key,
                size_bytes=len(content),
                web_view_link=None,
                content_sha256=plaintext_sha256,
                encrypted=encrypt,
            )

        if provider == "google_drive":
            if encrypt:
                raise ValueError(
                    "App-layer encryption is not supported when storage_provider='google_drive'."
                )
            if session is None:
                raise ValueError(
                    "Database session is required when storing files with storage_provider='google_drive'."
                )
            record = await DriveManagerService.upload_file(
                session=session,
                tenant_id=t_str,
                name=safe_name,
                content=content,
                mime_type=mime_type,
                folder_id=drive_folder_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
            )
            return StoredFileRef(
                storage_provider="google_drive",
                storage_key=record.drive_file_id,
                size_bytes=record.size_bytes,
                web_view_link=record.web_view_link,
                content_sha256=plaintext_sha256,
                encrypted=False,
            )

        raise ValueError(
            f"Unsupported storage_provider '{storage_provider}'. "
            "Expected 'local', 's3', 'gcs', 'memory', or 'google_drive'."
        )

    @classmethod
    async def read_file(
        cls,
        *,
        tenant_id: UUID | str,
        storage_provider: str,
        storage_key: str,
        session: AsyncSession | None = None,
        actor_id: UUID | str | None = None,
        expected_sha256: str | None = None,
        encrypted: bool = False,
        document_id: UUID | str | None = None,
        encryption_entity_type: str = "employee_document",
    ) -> bytes:
        """
        Reads file bytes enforcing strict tenant ownership, optional AES-256-GCM envelope
        decryption, and plaintext SHA-256 integrity verification.
        """
        provider = (storage_provider or "").strip().lower()
        t_str = str(UUID(str(tenant_id)))
        doc_id_str = str(document_id) if document_id is not None else None

        if provider in _OBJECT_STORAGE_BACKENDS:
            backend_provider = get_object_storage(provider)
            wire_bytes = await backend_provider.get(storage_key, tenant_id=t_str)
        elif provider == "google_drive":
            if session is None:
                raise ValueError(
                    "Database session is required when reading files from 'google_drive'."
                )
            wire_bytes, _ = await DriveManagerService.download_file(
                session=session,
                tenant_id=t_str,
                file_id=storage_key,
                actor_id=actor_id,
            )
        else:
            raise ValueError(f"Unsupported storage_provider '{storage_provider}'.")

        if encrypted:
            ctx = EncryptionContext(
                tenant_id=t_str,
                entity_type=encryption_entity_type,
                record_id=storage_key,
                field_name="content",
            )
            try:
                plaintext = decrypt_bytes(wire_bytes, ctx)
            except FieldEncryptionError as exc:
                logger.error(
                    "Storage decryption failed: tenant_id=%s document_id=%s storage_provider=%s storage_key=%s",
                    t_str,
                    doc_id_str,
                    provider,
                    storage_key,
                )
                raise StorageIntegrityError(
                    "STORAGE_INTEGRITY_FAILURE: Stored encrypted document failed authentication.",
                    tenant_id=t_str,
                    storage_provider=provider,
                    storage_key=storage_key,
                    document_id=doc_id_str,
                    reason="decryption_failed",
                ) from exc
        else:
            plaintext = wire_bytes

        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(plaintext).hexdigest()
            if not hmac.compare_digest(actual_sha256, expected_sha256.strip().lower()):
                logger.error(
                    "Storage SHA-256 mismatch: tenant_id=%s document_id=%s storage_provider=%s storage_key=%s",
                    t_str,
                    doc_id_str,
                    provider,
                    storage_key,
                )
                raise StorageIntegrityError(
                    "STORAGE_INTEGRITY_FAILURE: Stored document checksum verification failed.",
                    tenant_id=t_str,
                    storage_provider=provider,
                    storage_key=storage_key,
                    document_id=doc_id_str,
                    reason="sha256_mismatch",
                )
        else:
            logger.warning(
                "Legacy document read without stored content_sha256: "
                "tenant_id=%s document_id=%s storage_provider=%s storage_key=%s",
                t_str,
                doc_id_str,
                provider,
                storage_key,
            )

        return plaintext

    @classmethod
    async def delete_file(
        cls,
        *,
        tenant_id: UUID | str,
        storage_provider: str,
        storage_key: str,
    ) -> bool:
        """Best-effort deletion of a tenant-owned object across local, S3, GCS, and memory."""
        provider = (storage_provider or "").strip().lower()
        t_str = str(UUID(str(tenant_id)))
        if provider not in _OBJECT_STORAGE_BACKENDS:
            logger.warning(
                "Skipping object deletion for non-object storage provider: "
                "tenant_id=%s storage_provider=%s storage_key=%s",
                t_str,
                provider,
                storage_key,
            )
            return False
        try:
            backend_provider = get_object_storage(provider)
            return await backend_provider.delete(storage_key, tenant_id=t_str)
        except Exception as exc:
            logger.warning(
                "Could not delete object: tenant_id=%s storage_provider=%s storage_key=%s error=%s",
                t_str,
                provider,
                storage_key,
                type(exc).__name__,
            )
            return False

    @classmethod
    def delete_local_file(cls, *, tenant_id: UUID | str, storage_key: str) -> bool:
        """Synchronous compatibility wrapper for best-effort deletion of a tenant-owned local file."""
        try:
            target_path = cls._resolve_local_path(tenant_id, storage_key)
            if target_path.exists() and target_path.is_file():
                target_path.unlink()
                return True
        except Exception as exc:
            logger.warning(
                "Could not delete local file: tenant_id=%s storage_key=%s error=%s",
                str(tenant_id),
                storage_key,
                type(exc).__name__,
            )
        return False
