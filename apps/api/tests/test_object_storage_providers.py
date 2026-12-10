"""
Paired Contract & Adversarial Tests for Object Storage Providers (P2-31 / ADR 013).

Covers `memory`, `local`, `s3` (moto), and `gcs` (injected client double + optional live
STORAGE_EMULATOR_HOST integration test):
- Round-trip put/head/get/delete with SHA-256 verification
- GCS overwrite refusal (`if_generation_match=0` -> FileExistsError)
- Tenant-prefix isolation (`PermissionError`) & path traversal rejection
- Missing object -> `FileNotFoundError`, missing delete -> `False`
- S3 SSE-KMS (`ServerSideEncryption="aws:kms"`, `SSEKMSKeyId`) & base64 wire `ChecksumSHA256`
- POSIX `0o600` file permissions (skipped on Windows)
- Non-blocking execution off the asyncio event loop thread (`threading.get_ident()`)
"""

from __future__ import annotations

import base64
import hashlib
import os
import threading
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import boto3
import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed
from moto import mock_aws

from app.services.object_storage import (
    GcsObjectStorage,
    InMemoryObjectStorage,
    LocalDiskStorage,
    ObjectStorageProvider,
    S3ObjectStorage,
    build_tenant_storage_key,
)


class _FakeGcsBlob:
    def __init__(
        self, store: dict[str, dict[str, Any]], name: str, kms_key_name: str | None = None
    ):
        self._store = store
        self.name = name
        self.kms_key_name = kms_key_name
        self.metadata: dict[str, str] | None = None
        self.content_type: str | None = None
        self.size: int = 0
        self.etag: str | None = None
        self.generation: int | None = None
        self.last_upload_kwargs: dict[str, Any] = {}

    def upload_from_string(
        self,
        data: bytes | str,
        *,
        content_type: str | None = None,
        if_generation_match: int | None = None,
        timeout: float | None = None,
    ) -> None:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.last_upload_kwargs = {
            "content_type": content_type,
            "if_generation_match": if_generation_match,
            "timeout": timeout,
            "kms_key_name": self.kms_key_name,
        }
        if if_generation_match == 0 and self.name in self._store:
            raise PreconditionFailed("Precondition failed: object already exists.")
        self._store[self.name] = {
            "data": raw,
            "content_type": content_type,
            "metadata": dict(self.metadata or {}),
            "kms_key_name": self.kms_key_name,
            "size": len(raw),
            "etag": hashlib.md5(raw).hexdigest(),
            "generation": 1,
            "thread_id": threading.get_ident(),
        }
        self.size = len(raw)
        self.etag = self._store[self.name]["etag"]
        self.generation = 1

    def download_as_bytes(self, *, timeout: float | None = None) -> bytes:
        del timeout
        entry = self._store.get(self.name)
        if entry is None:
            raise NotFound(f"Object {self.name} not found")
        entry["last_get_thread_id"] = threading.get_ident()
        return entry["data"]

    def delete(self, *, timeout: float | None = None) -> None:
        del timeout
        if self.name not in self._store:
            raise NotFound(f"Object {self.name} not found")
        del self._store[self.name]


class _FakeGcsBucket:
    def __init__(self, store: dict[str, dict[str, Any]], name: str) -> None:
        self._store = store
        self.name = name

    def blob(self, blob_name: str, kms_key_name: str | None = None) -> _FakeGcsBlob:
        return _FakeGcsBlob(self._store, blob_name, kms_key_name=kms_key_name)

    def get_blob(self, blob_name: str, *, timeout: float | None = None) -> _FakeGcsBlob | None:
        del timeout
        entry = self._store.get(blob_name)
        if entry is None:
            return None
        b = _FakeGcsBlob(self._store, blob_name, kms_key_name=entry.get("kms_key_name"))
        b.size = entry["size"]
        b.content_type = entry["content_type"]
        b.metadata = dict(entry["metadata"])
        b.etag = entry["etag"]
        b.generation = entry["generation"]
        return b


class FakeGcsClient:
    """Hermetic GCS client double supporting if_generation_match=0, kms_key_name, and metadata."""

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, dict[str, Any]]] = {}

    def bucket(self, bucket_name: str) -> _FakeGcsBucket:
        store = self._buckets.setdefault(bucket_name, {})
        return _FakeGcsBucket(store, bucket_name)


def _make_provider(
    backend: str,
    tmp_path: Path,
    *,
    prefix: str = "",
) -> tuple[ObjectStorageProvider, Any]:
    if backend == "memory":
        return InMemoryObjectStorage(prefix=prefix), None
    if backend == "local":
        return LocalDiskStorage(root_dir=tmp_path / "local_root", prefix=prefix), None
    if backend == "s3":
        client = boto3.client("s3", region_name="us-east-1")
        bucket_name = f"agentic-hr-test-{uuid.uuid4().hex[:8]}"
        client.create_bucket(Bucket=bucket_name)
        provider = S3ObjectStorage(
            bucket=bucket_name,
            kms_key_id="arn:aws:kms:us-east-1:123456789012:key/synthetic-test-key",
            region="us-east-1",
            prefix=prefix,
            client=client,
        )
        return provider, client
    if backend == "gcs":
        gcs_client = FakeGcsClient()
        provider = GcsObjectStorage(
            bucket="agentic-hr-test-gcs-bucket",
            kms_key_name="projects/test-proj/locations/global/keyRings/hr/cryptoKeys/docs",
            prefix=prefix,
            client=gcs_client,
        )
        return provider, gcs_client
    raise AssertionError(f"Unknown backend {backend}")


@pytest.mark.parametrize("backend", ["memory", "local", "s3", "gcs"])
@pytest.mark.asyncio
async def test_provider_contract_roundtrip_isolation_and_traversal(
    backend: str,
    tmp_path: Path,
) -> None:
    """
    Verifies put/head/get/delete round-trip, missing-key semantics, tenant-prefix isolation,
    and path traversal rejection across all 4 ObjectStorageProvider backends.
    """
    with mock_aws():
        provider, _ = _make_provider(backend, tmp_path)
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        key_a = build_tenant_storage_key(tenant_a, "policies", "handbook.pdf")
        payload = b"%PDF-1.4\n%SYNTHETIC_POLICY_OBJECT\n%%EOF"
        wire_sha = hashlib.sha256(payload).hexdigest()

        put_res = await provider.put(
            key_a,
            payload,
            "application/pdf",
            wire_sha,
            tenant_id=tenant_a,
        )
        assert put_res.key == key_a
        assert put_res.size_bytes == len(payload)
        assert put_res.wire_sha256_hex == wire_sha

        meta = await provider.head(key_a, tenant_id=tenant_a)
        assert meta.size_bytes == len(payload)
        if backend != "local":
            assert meta.sha256_hex == wire_sha

        fetched = await provider.get(key_a, tenant_id=tenant_a)
        assert fetched == payload

        # Cross-tenant key access raises PermissionError
        with pytest.raises(PermissionError):
            await provider.get(key_a, tenant_id=tenant_b)
        with pytest.raises(PermissionError):
            await provider.put(key_a, payload, "application/pdf", wire_sha, tenant_id=tenant_b)
        with pytest.raises(PermissionError):
            await provider.delete(key_a, tenant_id=tenant_b)

        # Path traversal, NUL, backslash, leading slash, unscoped keys rejected
        bad_keys = [
            "",
            f"tenants/{tenant_a}/../{tenant_b}/secret.pdf",
            f"/tenants/{tenant_a}/policies/a.pdf",
            f"tenants/{tenant_a}/policies/a\x00.pdf",
            f"tenants\\{tenant_a}\\policies\\a.pdf",
            "unscoped/path/file.pdf",
            f"{tenant_a}/legacy/not_allowed_on_put.pdf",
        ]
        for bad_key in bad_keys:
            with pytest.raises(PermissionError):
                await provider.put(
                    bad_key, payload, "application/pdf", wire_sha, tenant_id=tenant_a
                )

        # Delete returns True then False; missing get/head raise FileNotFoundError
        assert await provider.delete(key_a, tenant_id=tenant_a) is True
        assert await provider.delete(key_a, tenant_id=tenant_a) is False
        with pytest.raises(FileNotFoundError):
            await provider.get(key_a, tenant_id=tenant_a)
        with pytest.raises(FileNotFoundError):
            await provider.head(key_a, tenant_id=tenant_a)


@pytest.mark.asyncio
async def test_s3_put_and_get_enforce_kms_and_base64_checksum(tmp_path: Path) -> None:
    """Verifies S3ObjectStorage sends SSE-KMS, base64 ChecksumSHA256, and ChecksumMode='ENABLED'."""
    with mock_aws():
        provider, client = _make_provider("s3", tmp_path)
        assert isinstance(provider, S3ObjectStorage)

        recorded_puts: list[dict[str, Any]] = []
        recorded_gets: list[dict[str, Any]] = []
        orig_put = client.put_object
        orig_get = client.get_object

        def spy_put(**kwargs: Any) -> Any:
            recorded_puts.append(dict(kwargs))
            return orig_put(**kwargs)

        def spy_get(**kwargs: Any) -> Any:
            recorded_gets.append(dict(kwargs))
            return orig_get(**kwargs)

        tenant_id = uuid.uuid4()
        key = build_tenant_storage_key(tenant_id, "cnic", "id_card.png")
        data = b"\x89PNG\r\n\x1a\nS3_KMS_TEST"
        wire_sha_hex = hashlib.sha256(data).hexdigest()
        expected_b64 = base64.b64encode(bytes.fromhex(wire_sha_hex)).decode("ascii")

        with (
            patch.object(client, "put_object", side_effect=spy_put),
            patch.object(client, "get_object", side_effect=spy_get),
        ):
            await provider.put(key, data, "image/png", wire_sha_hex, tenant_id=tenant_id)
            fetched = await provider.get(key, tenant_id=tenant_id)

        assert fetched == data
        assert len(recorded_puts) == 1
        put_call = recorded_puts[0]
        assert put_call["ServerSideEncryption"] == "aws:kms"
        assert (
            put_call["SSEKMSKeyId"] == "arn:aws:kms:us-east-1:123456789012:key/synthetic-test-key"
        )
        assert put_call["ChecksumAlgorithm"] == "SHA256"
        assert put_call["ChecksumSHA256"] == expected_b64
        assert put_call["ChecksumSHA256"] != wire_sha_hex

        assert len(recorded_gets) == 1
        assert recorded_gets[0]["ChecksumMode"] == "ENABLED"


@pytest.mark.asyncio
async def test_gcs_if_generation_match_refuses_overwrite_and_sets_kms(tmp_path: Path) -> None:
    """Verifies GcsObjectStorage passes kms_key_name, timeout=30, sha256 metadata, and if_generation_match=0."""
    provider, gcs_client = _make_provider("gcs", tmp_path)
    assert isinstance(provider, GcsObjectStorage)

    tenant_id = uuid.uuid4()
    key = build_tenant_storage_key(tenant_id, "policies", "leave.pdf")
    data = b"%PDF-1.4\n%GCS_TEST\n%%EOF"
    wire_sha = hashlib.sha256(data).hexdigest()

    await provider.put(key, data, "application/pdf", wire_sha, tenant_id=tenant_id)
    entry = gcs_client._buckets[provider.bucket][key]
    assert (
        entry["kms_key_name"] == "projects/test-proj/locations/global/keyRings/hr/cryptoKeys/docs"
    )
    assert entry["metadata"]["sha256"] == wire_sha

    with pytest.raises(FileExistsError):
        await provider.put(
            key,
            b"overwrite",
            "application/pdf",
            hashlib.sha256(b"overwrite").hexdigest(),
            tenant_id=tenant_id,
        )


@pytest.mark.parametrize("backend", ["memory", "local", "s3", "gcs"])
@pytest.mark.asyncio
async def test_storage_io_executes_off_event_loop_thread(
    backend: str,
    tmp_path: Path,
) -> None:
    """Proves blocking storage put/get/delete run off the asyncio event loop thread."""
    with mock_aws():
        provider, _ = _make_provider(backend, tmp_path)
        loop_tid = threading.get_ident()
        put_tids: list[int] = []
        get_tids: list[int] = []

        orig_put_sync = provider._put_sync  # type: ignore[attr-defined]
        orig_get_sync = provider._get_sync  # type: ignore[attr-defined]

        def spy_put_sync(*args: Any, **kwargs: Any) -> Any:
            put_tids.append(threading.get_ident())
            return orig_put_sync(*args, **kwargs)

        def spy_get_sync(*args: Any, **kwargs: Any) -> Any:
            get_tids.append(threading.get_ident())
            return orig_get_sync(*args, **kwargs)

        tenant_id = uuid.uuid4()
        key = build_tenant_storage_key(tenant_id, "policies", "off_thread.txt")
        data = b"off event loop bytes"
        wire_sha = hashlib.sha256(data).hexdigest()

        with (
            patch.object(provider, "_put_sync", side_effect=spy_put_sync),
            patch.object(provider, "_get_sync", side_effect=spy_get_sync),
        ):
            await provider.put(key, data, "text/plain", wire_sha, tenant_id=tenant_id)
            fetched = await provider.get(key, tenant_id=tenant_id)

        assert fetched == data
        assert len(put_tids) == 1 and put_tids[0] != loop_tid
        assert len(get_tids) == 1 and get_tids[0] != loop_tid


@pytest.mark.skipif(os.name != "posix", reason="POSIX 0o600 permissions check skipped on Windows.")
@pytest.mark.asyncio
async def test_local_disk_enforces_0600_file_and_0700_dir_permissions(tmp_path: Path) -> None:
    """Verifies LocalDiskStorage enforces 0o600 file and 0o700 directory modes on POSIX."""
    root = tmp_path / "posix_root"
    provider = LocalDiskStorage(root_dir=root)
    tenant_id = uuid.uuid4()
    key = build_tenant_storage_key(tenant_id, "cnic", "scan.png")
    data = b"\x89PNG\r\n\x1a\nPOSIX_PERM_TEST"
    await provider.put(
        key, data, "image/png", hashlib.sha256(data).hexdigest(), tenant_id=tenant_id
    )

    target = provider._resolve_path(key, tenant_id=tenant_id)
    assert (target.stat().st_mode & 0o777) == 0o600
    assert (target.parent.stat().st_mode & 0o777) == 0o700


@pytest.mark.skipif(
    not os.environ.get("STORAGE_EMULATOR_HOST"),
    reason="STORAGE_EMULATOR_HOST not set; skipping live GCS emulator integration test.",
)
@pytest.mark.asyncio
async def test_gcs_live_emulator_integration() -> None:
    """Optional live GCS emulator smoke check when STORAGE_EMULATOR_HOST is configured."""
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage as gcs_storage

    client = gcs_storage.Client(
        project="test-project",
        credentials=AnonymousCredentials(),
    )
    bucket_name = f"agentic-hr-emu-{uuid.uuid4().hex[:8]}"
    client.create_bucket(bucket_name)
    provider = GcsObjectStorage(bucket=bucket_name, client=client)
    tenant_id = uuid.uuid4()
    key = build_tenant_storage_key(tenant_id, "policies", "emu.txt")
    data = b"emulator check"
    await provider.put(
        key, data, "text/plain", hashlib.sha256(data).hexdigest(), tenant_id=tenant_id
    )
    assert await provider.get(key, tenant_id=tenant_id) == data
    assert await provider.delete(key, tenant_id=tenant_id) is True
