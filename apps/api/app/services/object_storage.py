"""
Multi-Provider Async Object Storage Abstraction for Agentic HR Core (P2-31 / ADR 013).

Supports:
- `LocalDiskStorage` (development/test fallback; atomic temp-file + os.replace; 0o600 POSIX perms)
- `S3ObjectStorage` (AWS S3 / MinIO with SSE-KMS + base64 wire SHA-256 checksums)
- `GcsObjectStorage` (Google Cloud Storage with CMEK kms_key_name + if_generation_match=0)
- `InMemoryObjectStorage` (strictly ENVIRONMENT='test' hermetic unit-test store)

All blocking disk and cloud SDK operations are offloaded via `asyncio.to_thread`.
All providers enforce strict tenant-prefix isolation (`tenants/{tenant_id}/...` or
`{prefix}/tenants/{tenant_id}/...`) and block path traversal (`..`, NUL, backslashes).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import tempfile
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from app.core.config import settings

logger = logging.getLogger("agentic_hr.services.object_storage")

_REPO_ROOT_LOCAL_STORAGE = Path(__file__).resolve().parents[4] / ".local_storage"
DEFAULT_STORAGE_TIMEOUT_SECONDS = 30.0


def get_local_storage_root() -> Path:
    """Returns the resolved root directory for tenant-isolated local disk storage."""
    override = os.environ.get("AGENTIC_HR_LOCAL_STORAGE_ROOT")
    root = Path(override) if override else _REPO_ROOT_LOCAL_STORAGE
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
    return root.resolve()


def _normalize_prefix(prefix: str | None) -> str:
    return (prefix or "").strip().strip("/")


def validate_object_key(
    key: str,
    *,
    prefix: str = "",
    tenant_id: UUID | str | None = None,
    allow_legacy_tenant_root: bool = False,
) -> str:
    """
    Validates an object key against path traversal, malformed segments, and tenant isolation.

    Canonical keys must begin with `tenants/{tenant_id}/...` (or `{prefix}/tenants/{tenant_id}/...`).
    When `allow_legacy_tenant_root=True` (local disk read/head/delete compatibility for pre-0025
    rows), `{tenant_id}/...` is also permitted when `prefix` is empty.
    """
    if not isinstance(key, str) or not key.strip():
        raise PermissionError("Storage key must be a non-empty string.")
    if "\x00" in key or "\\" in key or key.startswith("/") or key.endswith("/"):
        raise PermissionError(f"Unsafe storage key rejected: '{key}'.")

    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PermissionError(f"Path traversal or empty segment blocked for key '{key}'.")

    clean_prefix = _normalize_prefix(prefix)
    prefix_parts = clean_prefix.split("/") if clean_prefix else []

    remainder = parts
    if prefix_parts:
        if parts[: len(prefix_parts)] != prefix_parts:
            raise PermissionError(
                f"Storage key '{key}' does not match configured prefix '{clean_prefix}'."
            )
        remainder = parts[len(prefix_parts) :]

    extracted_tenant_str: str | None = None
    if len(remainder) >= 3 and remainder[0] == "tenants":
        extracted_tenant_str = remainder[1]
    elif allow_legacy_tenant_root and not prefix_parts and len(remainder) >= 2:
        extracted_tenant_str = remainder[0]
    else:
        raise PermissionError(
            f"Storage key '{key}' is missing required 'tenants/<tenant_id>/' prefix."
        )

    try:
        key_tenant_uuid = UUID(extracted_tenant_str)
    except ValueError as exc:
        raise PermissionError(
            f"Storage key '{key}' contains invalid tenant UUID '{extracted_tenant_str}'."
        ) from exc

    if tenant_id is not None:
        expected_uuid = UUID(str(tenant_id))
        if key_tenant_uuid != expected_uuid:
            raise PermissionError(
                f"Storage key '{key}' does not belong to tenant '{expected_uuid}'."
            )

    return key


def build_tenant_storage_key(
    tenant_id: UUID | str,
    category: str,
    safe_file_name: str,
    *,
    prefix: str = "",
) -> str:
    """Builds a canonical tenant-scoped object key: `[prefix/]tenants/{tenant_id}/{category}/{uuid}_{file}`."""
    t_str = str(UUID(str(tenant_id)))
    clean_category = (category or "files").strip().strip("/").replace("..", "_") or "files"
    clean_file = (safe_file_name or "file").strip().lstrip("/").replace("/", "_")
    unique_part = f"{uuid.uuid4().hex}_{clean_file}"
    clean_prefix = _normalize_prefix(prefix)
    if clean_prefix:
        return f"{clean_prefix}/tenants/{t_str}/{clean_category}/{unique_part}"
    return f"tenants/{t_str}/{clean_category}/{unique_part}"


@dataclass(frozen=True)
class PutResult:
    """Result returned by an `ObjectStorageProvider.put` operation."""

    key: str
    size_bytes: int
    wire_sha256_hex: str
    etag: str | None = None
    version_id: str | None = None


@dataclass(frozen=True)
class ObjectMetadata:
    """Metadata returned by an `ObjectStorageProvider.head` operation."""

    key: str
    size_bytes: int
    content_type: str | None = None
    sha256_hex: str | None = None
    etag: str | None = None
    version_id: str | None = None


class ObjectStorageProvider(ABC):
    """Abstract async object storage backend contract."""

    backend_name: str

    @abstractmethod
    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> PutResult:
        """Uploads exact wire bytes with transport integrity checksum."""

    @abstractmethod
    async def get(
        self,
        key: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> bytes:
        """Retrieves exact stored wire bytes or raises FileNotFoundError."""

    @abstractmethod
    async def delete(
        self,
        key: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> bool:
        """Deletes object if present; returns True if deleted, False if missing."""

    @abstractmethod
    async def head(
        self,
        key: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> ObjectMetadata:
        """Retrieves object metadata or raises FileNotFoundError."""


class LocalDiskStorage(ObjectStorageProvider):
    """
    Development/test local disk storage provider.
    Uses atomic sibling temp-file + `os.replace`, POSIX `0o700`/`0o600` permissions,
    and offloads all filesystem I/O via `asyncio.to_thread`.
    """

    backend_name = "local"

    def __init__(self, root_dir: Path | str | None = None, prefix: str = "") -> None:
        self._explicit_root = Path(root_dir) if root_dir is not None else None
        self.prefix = _normalize_prefix(prefix)

    def _get_root(self) -> Path:
        if self._explicit_root is not None:
            self._explicit_root.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    os.chmod(self._explicit_root, 0o700)
                except OSError:
                    pass
            return self._explicit_root.resolve()
        return get_local_storage_root()

    def _resolve_path(
        self,
        key: str,
        *,
        tenant_id: UUID | str | None = None,
        allow_legacy_tenant_root: bool = False,
    ) -> Path:
        validated = validate_object_key(
            key,
            prefix=self.prefix,
            tenant_id=tenant_id,
            allow_legacy_tenant_root=allow_legacy_tenant_root,
        )
        root = self._get_root()
        parts = validated.split("/")
        prefix_parts = self.prefix.split("/") if self.prefix else []
        rem = parts[len(prefix_parts) :]
        if len(rem) >= 3 and rem[0] == "tenants":
            tenant_root = (root / Path(*prefix_parts) / "tenants" / rem[1]).resolve()
        else:
            tenant_root = (root / rem[0]).resolve()

        candidate = (root / Path(*parts)).resolve()
        try:
            candidate.relative_to(tenant_root)
        except ValueError as exc:
            raise PermissionError(f"Path traversal blocked for storage key '{key}'.") from exc
        return candidate

    @staticmethod
    def _ensure_dir_posix_0700(directory: Path, stop_at: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            curr = directory
            while True:
                try:
                    os.chmod(curr, 0o700)
                except OSError:
                    pass
                if curr == stop_at or curr.parent == curr:
                    break
                curr = curr.parent

    def _put_sync(
        self,
        key: str,
        data: bytes,
        wire_sha256_hex: str,
        tenant_id: UUID | str | None,
    ) -> PutResult:
        target = self._resolve_path(key, tenant_id=tenant_id, allow_legacy_tenant_root=False)
        root = self._get_root()
        self._ensure_dir_posix_0700(target.parent, root)

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            if os.name == "posix":
                os.chmod(target, 0o600)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

        return PutResult(
            key=key,
            size_bytes=len(data),
            wire_sha256_hex=wire_sha256_hex,
        )

    def _get_sync(self, key: str, tenant_id: UUID | str | None) -> bytes:
        target = self._resolve_path(key, tenant_id=tenant_id, allow_legacy_tenant_root=True)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"Stored file '{key}' not found.")
        return target.read_bytes()

    def _delete_sync(self, key: str, tenant_id: UUID | str | None) -> bool:
        target = self._resolve_path(key, tenant_id=tenant_id, allow_legacy_tenant_root=True)
        if target.exists() and target.is_file():
            target.unlink()
            return True
        return False

    def _head_sync(self, key: str, tenant_id: UUID | str | None) -> ObjectMetadata:
        target = self._resolve_path(key, tenant_id=tenant_id, allow_legacy_tenant_root=True)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"Stored file '{key}' not found.")
        st = target.stat()
        return ObjectMetadata(key=key, size_bytes=int(st.st_size))

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> PutResult:
        del content_type
        return await asyncio.to_thread(self._put_sync, key, data, wire_sha256_hex, tenant_id)

    async def get(self, key: str, *, tenant_id: UUID | str | None = None) -> bytes:
        return await asyncio.to_thread(self._get_sync, key, tenant_id)

    async def delete(self, key: str, *, tenant_id: UUID | str | None = None) -> bool:
        return await asyncio.to_thread(self._delete_sync, key, tenant_id)

    async def head(self, key: str, *, tenant_id: UUID | str | None = None) -> ObjectMetadata:
        return await asyncio.to_thread(self._head_sync, key, tenant_id)


class S3ObjectStorage(ObjectStorageProvider):
    """
    AWS S3 / MinIO object storage provider with SSE-KMS and base64 wire SHA-256 verification.
    """

    backend_name = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        kms_key_id: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
        prefix: str = "",
        client: Any | None = None,
    ) -> None:
        if not bucket or not bucket.strip():
            raise ValueError("STORAGE_BUCKET is required for S3ObjectStorage.")
        self.bucket = bucket.strip()
        self.kms_key_id = kms_key_id.strip() if kms_key_id and kms_key_id.strip() else None
        self.region = region.strip() if region and region.strip() else None
        self.endpoint_url = endpoint_url.strip() if endpoint_url and endpoint_url.strip() else None
        self.prefix = _normalize_prefix(prefix)
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config

            cfg = Config(
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
            )
            kwargs: dict[str, Any] = {"config": cfg}
            if self.region:
                kwargs["region_name"] = self.region
            if self.endpoint_url:
                kwargs["endpoint_url"] = self.endpoint_url
            self._client = boto3.client("s3", **kwargs)
        return self._client

    @staticmethod
    def _hex_to_base64(sha256_hex: str) -> str:
        raw = bytes.fromhex(sha256_hex.strip())
        if len(raw) != 32:
            raise ValueError("wire_sha256_hex must decode to 32 bytes.")
        return base64.b64encode(raw).decode("ascii")

    @staticmethod
    def _base64_to_hex(checksum_b64: str | None) -> str | None:
        if not checksum_b64:
            return None
        return base64.b64decode(checksum_b64).hex()

    @staticmethod
    def _is_not_found_error(exc: Exception) -> bool:
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            code = str(response.get("Error", {}).get("Code", ""))
            http_status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("NoSuchKey", "NotFound", "404") or http_status == 404:
                return True
        return False

    def _put_sync(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        tenant_id: UUID | str | None,
    ) -> PutResult:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        checksum_b64 = self._hex_to_base64(wire_sha256_hex)
        client = self._get_client()

        put_kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": validated,
            "Body": data,
            "ContentType": content_type or "application/octet-stream",
            "ChecksumAlgorithm": "SHA256",
            "ChecksumSHA256": checksum_b64,
        }
        if self.kms_key_id:
            put_kwargs["ServerSideEncryption"] = "aws:kms"
            put_kwargs["SSEKMSKeyId"] = self.kms_key_id
        elif not self.endpoint_url:
            put_kwargs["ServerSideEncryption"] = "aws:kms"

        resp = client.put_object(**put_kwargs)
        return PutResult(
            key=validated,
            size_bytes=len(data),
            wire_sha256_hex=wire_sha256_hex,
            etag=resp.get("ETag"),
            version_id=resp.get("VersionId"),
        )

    def _get_sync(self, key: str, tenant_id: UUID | str | None) -> bytes:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        client = self._get_client()
        try:
            resp = client.get_object(
                Bucket=self.bucket,
                Key=validated,
                ChecksumMode="ENABLED",
            )
            body = resp["Body"]
            try:
                return body.read()
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    close_fn()
        except Exception as exc:
            if self._is_not_found_error(exc):
                raise FileNotFoundError(f"S3 object '{validated}' not found.") from exc
            raise

    def _delete_sync(self, key: str, tenant_id: UUID | str | None) -> bool:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        client = self._get_client()
        try:
            client.head_object(Bucket=self.bucket, Key=validated)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise
        client.delete_object(Bucket=self.bucket, Key=validated)
        return True

    def _head_sync(self, key: str, tenant_id: UUID | str | None) -> ObjectMetadata:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        client = self._get_client()
        try:
            resp = client.head_object(
                Bucket=self.bucket,
                Key=validated,
                ChecksumMode="ENABLED",
            )
        except Exception as exc:
            if self._is_not_found_error(exc):
                raise FileNotFoundError(f"S3 object '{validated}' not found.") from exc
            raise

        return ObjectMetadata(
            key=validated,
            size_bytes=int(resp.get("ContentLength", 0)),
            content_type=resp.get("ContentType"),
            sha256_hex=self._base64_to_hex(resp.get("ChecksumSHA256")),
            etag=resp.get("ETag"),
            version_id=resp.get("VersionId"),
        )

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> PutResult:
        return await asyncio.to_thread(
            self._put_sync, key, data, content_type, wire_sha256_hex, tenant_id
        )

    async def get(self, key: str, *, tenant_id: UUID | str | None = None) -> bytes:
        return await asyncio.to_thread(self._get_sync, key, tenant_id)

    async def delete(self, key: str, *, tenant_id: UUID | str | None = None) -> bool:
        return await asyncio.to_thread(self._delete_sync, key, tenant_id)

    async def head(self, key: str, *, tenant_id: UUID | str | None = None) -> ObjectMetadata:
        return await asyncio.to_thread(self._head_sync, key, tenant_id)


class GcsObjectStorage(ObjectStorageProvider):
    """
    Google Cloud Storage provider with CMEK `kms_key_name`, `if_generation_match=0`,
    30s request timeout, and blob metadata `sha256` storage.
    """

    backend_name = "gcs"

    def __init__(
        self,
        *,
        bucket: str,
        kms_key_name: str | None = None,
        prefix: str = "",
        client: Any | None = None,
        timeout: float = DEFAULT_STORAGE_TIMEOUT_SECONDS,
    ) -> None:
        if not bucket or not bucket.strip():
            raise ValueError("STORAGE_BUCKET is required for GcsObjectStorage.")
        self.bucket = bucket.strip()
        self.kms_key_name = kms_key_name.strip() if kms_key_name and kms_key_name.strip() else None
        self.prefix = _normalize_prefix(prefix)
        self._client = client
        self.timeout = float(timeout)

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import storage as gcs_storage

            self._client = gcs_storage.Client()
        return self._client

    @staticmethod
    def _is_not_found(exc: Exception) -> bool:
        from google.api_core.exceptions import NotFound

        return isinstance(exc, (NotFound, FileNotFoundError))

    @staticmethod
    def _is_precondition_failed(exc: Exception) -> bool:
        from google.api_core.exceptions import PreconditionFailed

        return isinstance(exc, (PreconditionFailed, FileExistsError))

    def _put_sync(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        tenant_id: UUID | str | None,
        if_generation_match: int | None = 0,
    ) -> PutResult:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        bucket = self._get_client().bucket(self.bucket)
        blob = bucket.blob(validated, kms_key_name=self.kms_key_name)
        blob.metadata = {"sha256": wire_sha256_hex}
        upload_kwargs: dict[str, Any] = {
            "content_type": content_type or "application/octet-stream",
            "timeout": self.timeout,
        }
        if if_generation_match is not None:
            upload_kwargs["if_generation_match"] = if_generation_match
        try:
            blob.upload_from_string(data, **upload_kwargs)
        except Exception as exc:
            if if_generation_match == 0 and self._is_precondition_failed(exc):
                raise FileExistsError(f"GCS object '{validated}' already exists.") from exc
            raise

        generation = getattr(blob, "generation", None)
        return PutResult(
            key=validated,
            size_bytes=len(data),
            wire_sha256_hex=wire_sha256_hex,
            etag=getattr(blob, "etag", None),
            version_id=str(generation) if generation is not None else None,
        )

    def _get_sync(self, key: str, tenant_id: UUID | str | None) -> bytes:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        blob = self._get_client().bucket(self.bucket).blob(validated)
        try:
            return blob.download_as_bytes(timeout=self.timeout)
        except Exception as exc:
            if self._is_not_found(exc):
                raise FileNotFoundError(f"GCS object '{validated}' not found.") from exc
            raise

    def _delete_sync(self, key: str, tenant_id: UUID | str | None) -> bool:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        blob = self._get_client().bucket(self.bucket).blob(validated)
        try:
            blob.delete(timeout=self.timeout)
            return True
        except Exception as exc:
            if self._is_not_found(exc):
                return False
            raise

    def _head_sync(self, key: str, tenant_id: UUID | str | None) -> ObjectMetadata:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        blob = self._get_client().bucket(self.bucket).get_blob(validated, timeout=self.timeout)
        if blob is None:
            raise FileNotFoundError(f"GCS object '{validated}' not found.")
        meta = getattr(blob, "metadata", None) or {}
        generation = getattr(blob, "generation", None)
        return ObjectMetadata(
            key=validated,
            size_bytes=int(getattr(blob, "size", 0) or 0),
            content_type=getattr(blob, "content_type", None),
            sha256_hex=meta.get("sha256"),
            etag=getattr(blob, "etag", None),
            version_id=str(generation) if generation is not None else None,
        )

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        *,
        tenant_id: UUID | str | None = None,
        if_generation_match: int | None = 0,
    ) -> PutResult:
        return await asyncio.to_thread(
            self._put_sync,
            key,
            data,
            content_type,
            wire_sha256_hex,
            tenant_id,
            if_generation_match,
        )

    async def get(self, key: str, *, tenant_id: UUID | str | None = None) -> bytes:
        return await asyncio.to_thread(self._get_sync, key, tenant_id)

    async def delete(self, key: str, *, tenant_id: UUID | str | None = None) -> bool:
        return await asyncio.to_thread(self._delete_sync, key, tenant_id)

    async def head(self, key: str, *, tenant_id: UUID | str | None = None) -> ObjectMetadata:
        return await asyncio.to_thread(self._head_sync, key, tenant_id)


class InMemoryObjectStorage(ObjectStorageProvider):
    """
    Thread-safe in-memory object store restricted strictly to `ENVIRONMENT == 'test'`.
    Executes via `asyncio.to_thread` for parity with I/O-bound providers.
    """

    backend_name = "memory"

    def __init__(self, prefix: str = "") -> None:
        self.prefix = _normalize_prefix(prefix)
        self._lock = threading.Lock()
        self._objects: dict[str, tuple[bytes, str, str]] = {}

    def clear(self) -> None:
        with self._lock:
            self._objects.clear()

    def raw_bytes_for(self, key: str) -> bytes | None:
        with self._lock:
            entry = self._objects.get(key)
            return entry[0] if entry is not None else None

    def overwrite_raw_bytes(self, key: str, data: bytes) -> None:
        """Test helper for simulating silent storage corruption."""
        with self._lock:
            entry = self._objects.get(key)
            if entry is None:
                raise FileNotFoundError(f"In-memory object '{key}' not found.")
            _, content_type, wire_sha = entry
            self._objects[key] = (data, content_type, wire_sha)

    def _put_sync(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        tenant_id: UUID | str | None,
    ) -> PutResult:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        with self._lock:
            self._objects[validated] = (
                data,
                content_type or "application/octet-stream",
                wire_sha256_hex,
            )
        return PutResult(
            key=validated,
            size_bytes=len(data),
            wire_sha256_hex=wire_sha256_hex,
        )

    def _get_sync(self, key: str, tenant_id: UUID | str | None) -> bytes:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        with self._lock:
            entry = self._objects.get(validated)
        if entry is None:
            raise FileNotFoundError(f"In-memory object '{validated}' not found.")
        return entry[0]

    def _delete_sync(self, key: str, tenant_id: UUID | str | None) -> bool:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        with self._lock:
            return self._objects.pop(validated, None) is not None

    def _head_sync(self, key: str, tenant_id: UUID | str | None) -> ObjectMetadata:
        validated = validate_object_key(key, prefix=self.prefix, tenant_id=tenant_id)
        with self._lock:
            entry = self._objects.get(validated)
        if entry is None:
            raise FileNotFoundError(f"In-memory object '{validated}' not found.")
        data, content_type, wire_sha = entry
        return ObjectMetadata(
            key=validated,
            size_bytes=len(data),
            content_type=content_type,
            sha256_hex=wire_sha,
        )

    async def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        wire_sha256_hex: str,
        *,
        tenant_id: UUID | str | None = None,
    ) -> PutResult:
        return await asyncio.to_thread(
            self._put_sync, key, data, content_type, wire_sha256_hex, tenant_id
        )

    async def get(self, key: str, *, tenant_id: UUID | str | None = None) -> bytes:
        return await asyncio.to_thread(self._get_sync, key, tenant_id)

    async def delete(self, key: str, *, tenant_id: UUID | str | None = None) -> bool:
        return await asyncio.to_thread(self._delete_sync, key, tenant_id)

    async def head(self, key: str, *, tenant_id: UUID | str | None = None) -> ObjectMetadata:
        return await asyncio.to_thread(self._head_sync, key, tenant_id)


_in_memory_stores: dict[str, InMemoryObjectStorage] = {}


def reset_in_memory_storage() -> None:
    """Clears all cached in-memory object stores (for test isolation)."""
    for store in _in_memory_stores.values():
        store.clear()
    _in_memory_stores.clear()


def get_object_storage(backend: str | None = None) -> ObjectStorageProvider:
    """
    Factory selecting the configured `ObjectStorageProvider` by `backend` or `settings.STORAGE_BACKEND`.
    """
    selected = (backend or settings.STORAGE_BACKEND or "local").strip().lower()
    prefix = _normalize_prefix(settings.STORAGE_PREFIX)

    if selected == "local":
        return LocalDiskStorage(prefix=prefix)

    if selected == "s3":
        if not settings.STORAGE_BUCKET:
            raise ValueError("STORAGE_BUCKET must be configured when STORAGE_BACKEND='s3'.")
        return S3ObjectStorage(
            bucket=settings.STORAGE_BUCKET,
            kms_key_id=settings.STORAGE_KMS_KEY_ID,
            region=settings.STORAGE_REGION,
            endpoint_url=settings.STORAGE_ENDPOINT_URL,
            prefix=prefix,
        )

    if selected == "gcs":
        if not settings.STORAGE_BUCKET:
            raise ValueError("STORAGE_BUCKET must be configured when STORAGE_BACKEND='gcs'.")
        return GcsObjectStorage(
            bucket=settings.STORAGE_BUCKET,
            kms_key_name=settings.STORAGE_KMS_KEY_ID,
            prefix=prefix,
        )

    if selected == "memory":
        if settings.ENVIRONMENT != "test":
            raise PermissionError(
                "STORAGE_BACKEND='memory' is strictly restricted to ENVIRONMENT='test'."
            )
        store = _in_memory_stores.get(prefix)
        if store is None:
            store = InMemoryObjectStorage(prefix=prefix)
            _in_memory_stores[prefix] = store
        return store

    raise ValueError(
        f"Unsupported storage backend '{selected}'. Expected 'local', 's3', 'gcs', or 'memory'."
    )
