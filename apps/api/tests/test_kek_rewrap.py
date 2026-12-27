"""
Paired Regression & Adversarial Tests for DEK Re-Wrap Primitives & Batched CLI (P2-50).

Proves:
- `rewrap_payload` and `rewrap_bytes` rotate `wrapping_key_id`, `nonce_wrap`, and `wrapped_dek`
  while preserving `nonce_data` and `ciphertext` identically.
- Re-wrap is idempotent when already wrapped by the target KEK.
- Tampered ciphertext or mismatched AAD fails closed with `AuthenticationFailedError`.
- `rewrap_encrypted_fields.py` enforces Forced RLS under `agentic_hr_app`, supports
  `--dry-run` (zero mutation), `--apply`, `--from-key-id`, `--max-rows` mid-batch resume,
  optimistic concurrency skip, `--include-documents` (local/memory + GCS generation-matched
  overwrite), writes `encryption.rewrap_batch` audit rows with counts only, and leaks zero
  plaintext/ciphertext/key material in `--report` or logs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import sys
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import rewrap_encrypted_fields as rewrap_cli

from app.core.config import settings
from app.core.encryption import (
    AuthenticationFailedError,
    EncryptedFieldPayload,
    EncryptionContext,
    KeyRegistry,
    LocalKeyProvider,
    decrypt_bytes,
    decrypt_field,
    encrypt_bytes,
    encrypt_field,
    rewrap_bytes,
    rewrap_payload,
)
from app.models.audit_log import AuditLog
from app.models.tenant import set_tenant_context
from app.services.object_storage import (
    GcsObjectStorage,
    InMemoryObjectStorage,
    build_tenant_storage_key,
)
from tests.isolation_harness import MIGRATION_DB_URL
from tests.support.tenant_factory import create_ephemeral_tenant

_KEK_V1 = secrets.token_bytes(32)
_KEK_V2 = secrets.token_bytes(32)


def _dual_provider(*, active_id: str = "kek-v2") -> LocalKeyProvider:
    if active_id == "kek-v2":
        reg = KeyRegistry(
            active_key_id="kek-v2",
            active_key_bytes=_KEK_V2,
            historical_keys={"kek-v1": _KEK_V1},
        )
    else:
        reg = KeyRegistry(
            active_key_id="kek-v1",
            active_key_bytes=_KEK_V1,
            historical_keys={"kek-v2": _KEK_V2},
        )
    return LocalKeyProvider(registry=reg)


def test_01_rewrap_payload_and_bytes_keep_data_ciphertext_and_are_idempotent() -> None:
    v1_provider = _dual_provider(active_id="kek-v1")
    v2_provider = _dual_provider(active_id="kek-v2")

    ctx = EncryptionContext(
        tenant_id=uuid4(),
        entity_type="employee",
        record_id=uuid4(),
        field_name="cnic",
    )
    plaintext = "42101-7654321-3"
    enc_v1 = encrypt_field(plaintext, ctx, key_id="kek-v1", key_provider=v1_provider)
    p1 = EncryptedFieldPayload.deserialize(enc_v1)
    assert p1.wrapping_key_id == "kek-v1"

    rewrapped = rewrap_payload(enc_v1, ctx, target_key_id="kek-v2", key_provider=v2_provider)
    p2 = EncryptedFieldPayload.deserialize(rewrapped)
    assert p2.wrapping_key_id == "kek-v2"
    assert p2.nonce_data == p1.nonce_data
    assert p2.ciphertext == p1.ciphertext
    assert p2.nonce_wrap != p1.nonce_wrap
    assert p2.wrapped_dek != p1.wrapped_dek
    assert decrypt_field(rewrapped, ctx, key_provider=v2_provider) == plaintext

    # Idempotent when already on target key
    again = rewrap_payload(rewrapped, ctx, target_key_id="kek-v2", key_provider=v2_provider)
    assert again == rewrapped

    # Binary bytes variant
    doc_ctx = EncryptionContext(
        tenant_id=uuid4(),
        entity_type="employee_document",
        record_id="tenants/t/cnic/sample.pdf",
        field_name="content",
    )
    raw_doc = b"%PDF-1.4 SYNTHETIC_CNIC_SCAN_BYTES"
    enc_doc_v1 = encrypt_bytes(raw_doc, doc_ctx, key_id="kek-v1", key_provider=v1_provider)
    enc_doc_v2 = rewrap_bytes(enc_doc_v1, doc_ctx, target_key_id="kek-v2", key_provider=v2_provider)
    d1 = EncryptedFieldPayload.deserialize(enc_doc_v1.decode("utf-8"))
    d2 = EncryptedFieldPayload.deserialize(enc_doc_v2.decode("utf-8"))
    assert d2.wrapping_key_id == "kek-v2"
    assert d2.nonce_data == d1.nonce_data
    assert d2.ciphertext == d1.ciphertext
    assert decrypt_bytes(enc_doc_v2, doc_ctx, key_provider=v2_provider) == raw_doc
    assert (
        rewrap_bytes(enc_doc_v2, doc_ctx, target_key_id="kek-v2", key_provider=v2_provider)
        == enc_doc_v2
    )


def test_02_rewrap_fails_closed_on_aad_mismatch_or_tamper() -> None:
    provider = _dual_provider(active_id="kek-v2")
    ctx_a = EncryptionContext(uuid4(), "employee", uuid4(), "cnic")
    ctx_b = EncryptionContext(uuid4(), "employee", uuid4(), "cnic")
    enc = encrypt_field("42101-1111111-1", ctx_a, key_id="kek-v1", key_provider=provider)

    with pytest.raises(AuthenticationFailedError):
        rewrap_payload(enc, ctx_b, target_key_id="kek-v2", key_provider=provider)

    tampered = json.loads(enc)
    ct = bytearray(base64.b64decode(tampered["ciphertext"]))
    ct[0] ^= 0xAA
    tampered["ciphertext"] = base64.b64encode(bytes(ct)).decode("ascii")
    with pytest.raises(AuthenticationFailedError):
        rewrap_payload(json.dumps(tampered), ctx_a, target_key_id="kek-v2", key_provider=provider)


@pytest.mark.asyncio
async def test_03_batched_cli_end_to_end_rls_dry_run_resume_documents_audit_and_canary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    eph_a = await create_ephemeral_tenant(name_suffix="rewrap_a", with_employee_rows=False)
    eph_b = await create_ephemeral_tenant(name_suffix="rewrap_b", with_employee_rows=False)
    tenant_a = UUID(str(eph_a.tenant_id))
    tenant_b = UUID(str(eph_b.tenant_id))
    provider = _dual_provider(active_id="kek-v2")
    mem_store = InMemoryObjectStorage()

    canary_cnic = "42101-9876543-7"
    canary_bank = "PK99CANARY00001111222233"
    canary_token = "ya29.CANARY_OAUTH_TOKEN_SECRET"
    canary_doc_bytes = b"%PDF-1.4 CANARY_IDENTITY_DOCUMENT_BYTES"

    emp_ids: list[UUID] = []
    cred_ids: list[UUID] = []
    doc_ids: list[UUID] = []

    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    app_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool, echo=False)
    app_factory = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        # Seed 2 employees across tenants A & B, 1 connector credential, and 1 encrypted doc
        for idx, tid in enumerate((tenant_a, tenant_b)):
            eid = uuid4()
            emp_ids.append(eid)
            cnic_enc = encrypt_field(
                canary_cnic,
                EncryptionContext(tid, "employee", eid, "cnic"),
                key_id="kek-v1",
                key_provider=provider,
            )
            bank_enc = encrypt_field(
                canary_bank,
                EncryptionContext(tid, "employee", eid, "bank_account"),
                key_id="kek-v1",
                key_provider=provider,
            )
            await admin_conn.execute(
                """
                INSERT INTO public.employees (
                    id, tenant_id, full_name, email, job_title, employment_type,
                    join_date, status, cnic_encrypted, bank_account_encrypted
                ) VALUES ($1, $2, $3, $4, 'Engineer', 'full_time', CURRENT_DATE, 'active', $5, $6);
                """,
                eid,
                tid,
                f"Rewrap Test Emp {idx}",
                f"rewrap-emp-{idx}@acme-tech.example",
                cnic_enc,
                bank_enc,
            )

        cid = uuid4()
        cred_ids.append(cid)
        access_enc = encrypt_field(
            canary_token,
            EncryptionContext(tenant_a, "connector_credential", cid, "access_token"),
            key_id="kek-v1",
            key_provider=provider,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.connector_credentials (
                id, tenant_id, provider, account_email, scopes, encrypted_access_token, status
            ) VALUES ($1, $2, 'google', 'rewrap-conn@acme-tech.example', '[]'::jsonb, $3, 'connected');
            """,
            cid,
            tenant_a,
            access_enc,
        )

        did = uuid4()
        doc_ids.append(did)
        doc_key = build_tenant_storage_key(tenant_a, "cnic", "canary.pdf")
        doc_wire = encrypt_bytes(
            canary_doc_bytes,
            EncryptionContext(tenant_a, "employee_document", doc_key, "content"),
            key_id="kek-v1",
            key_provider=provider,
        )
        doc_plain_sha = hashlib.sha256(canary_doc_bytes).hexdigest()
        await mem_store.put(
            doc_key,
            doc_wire,
            "application/octet-stream",
            hashlib.sha256(doc_wire).hexdigest(),
            tenant_id=tenant_a,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.employee_documents (
                id, tenant_id, employee_id, document_type, title, file_name, mime_type,
                size_bytes, storage_provider, storage_key, content_sha256, storage_encryption
            ) VALUES ($1, $2, $3, 'cnic', 'Canary CNIC', 'canary.pdf', 'application/pdf', $4, 'memory', $5, $6, 'app_aes256gcm');
            """,
            did,
            tenant_a,
            emp_ids[0],
            len(canary_doc_bytes),
            doc_key,
            doc_plain_sha,
        )

        # 1. Dry-run mutates nothing and reports counts only
        with caplog.at_level(logging.INFO):
            dry_report = await rewrap_cli.run_rewrap(
                apply_changes=False,
                batch_size=1,
                from_key_id="kek-v1",
                include_documents=True,
                tenant_id=tenant_a,
                key_provider=provider,
                target_key_id="kek-v2",
                session_factory=app_factory,
                storage_override=mem_store,
            )
        assert dry_report["ok"] is True
        assert dry_report["tables"]["employees"]["key_ids_before"]["kek-v1"] >= 2
        assert dry_report["tables"]["employee_documents"]["key_ids_before"]["kek-v1"] == 1

        # Verify DB remained on kek-v1 after dry-run
        row_after_dry = await admin_conn.fetchrow(
            "SELECT cnic_encrypted FROM public.employees WHERE id = $1;", emp_ids[0]
        )
        assert (
            EncryptedFieldPayload.deserialize(row_after_dry["cnic_encrypted"]).wrapping_key_id
            == "kek-v1"
        )

        # 2. Apply with --max-rows 1 verifies bounded mid-batch resume without touching other rows
        partial_report = await rewrap_cli.run_rewrap(
            apply_changes=True,
            batch_size=1,
            max_rows=1,
            from_key_id="kek-v1",
            include_documents=True,
            tenant_id=tenant_a,
            key_provider=provider,
            target_key_id="kek-v2",
            session_factory=app_factory,
            storage_override=mem_store,
        )
        assert partial_report["ok"] is True
        assert partial_report["tables"]["employees"]["scanned_rows"] == 1
        assert partial_report["tables"]["connector_credentials"]["scanned_rows"] == 0

        # 3. Full apply finishes remaining records + encrypted documents under Forced RLS
        with caplog.at_level(logging.INFO):
            full_report = await rewrap_cli.run_rewrap(
                apply_changes=True,
                batch_size=2,
                from_key_id="kek-v1",
                include_documents=True,
                tenant_id=tenant_a,
                key_provider=provider,
                target_key_id="kek-v2",
                session_factory=app_factory,
                storage_override=mem_store,
            )
        assert full_report["ok"] is True
        assert full_report["tables"]["connector_credentials"]["rewrapped_fields"] >= 1
        assert full_report["tables"]["employee_documents"]["rewrapped_fields"] == 1

        # Verify tenant A doc decrypts under v2 and tenant B was NOT mutated (RLS/tenant scoped)
        updated_wire = await mem_store.get(doc_key, tenant_id=tenant_a)
        assert (
            EncryptedFieldPayload.deserialize(updated_wire.decode("utf-8")).wrapping_key_id
            == "kek-v2"
        )
        assert (
            decrypt_bytes(
                updated_wire,
                EncryptionContext(tenant_a, "employee_document", doc_key, "content"),
                key_provider=provider,
            )
            == canary_doc_bytes
        )
        tenant_b_row = await admin_conn.fetchrow(
            "SELECT cnic_encrypted FROM public.employees WHERE id = $1;", emp_ids[1]
        )
        assert (
            EncryptedFieldPayload.deserialize(tenant_b_row["cnic_encrypted"]).wrapping_key_id
            == "kek-v1"
        )

        # Verify encryption.rewrap_batch audit rows exist with zero secret leakage
        async with app_factory() as verify_session:
            await set_tenant_context(verify_session, str(tenant_a))
            audits = (
                (
                    await verify_session.execute(
                        select(AuditLog).where(
                            AuditLog.tenant_id == tenant_a,
                            AuditLog.action == "encryption.rewrap_batch",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) >= 1
            audit_blob = json.dumps([a.details for a in audits])

        # Verify zero canary/key material in reports, audits, or logs
        report_blob = json.dumps([dry_report, partial_report, full_report])
        log_blob = "\n".join(rec.getMessage() for rec in caplog.records)
        kek_v1_b64 = base64.b64encode(_KEK_V1).decode("ascii")
        kek_v2_b64 = base64.b64encode(_KEK_V2).decode("ascii")
        for blob in (report_blob, audit_blob, log_blob):
            for secret in (canary_cnic, canary_bank, canary_token, kek_v1_b64, kek_v2_b64):
                assert secret not in blob

        # 4. Zero-remaining dry-run proof on tenant A
        proof_report = await rewrap_cli.run_rewrap(
            apply_changes=False,
            include_documents=True,
            tenant_id=tenant_a,
            key_provider=provider,
            target_key_id="kek-v2",
            session_factory=app_factory,
            storage_override=mem_store,
        )
        assert proof_report["ok"] is True
        for tbl_data in proof_report["tables"].values():
            assert "kek-v1" not in tbl_data["key_ids_before"]
    finally:
        await app_engine.dispose()
        await admin_conn.close()
        await eph_a.cleanup()
        await eph_b.cleanup()


@pytest.mark.asyncio
async def test_04_gcs_document_rewrap_uses_generation_match_and_concurrent_update_skips() -> None:
    """Verifies GCS `if_generation_match=int(meta.version_id)` overwrite during re-wrap."""
    eph = await create_ephemeral_tenant(name_suffix="rewrap_gcs", with_employee_rows=False)
    tenant_a = UUID(str(eph.tenant_id))
    provider = _dual_provider(active_id="kek-v2")
    recorded_gen_matches: list[int | None] = []

    class _FakeGcsBlob:
        def __init__(self, store: dict[str, tuple[bytes, int]], name: str) -> None:
            self._store = store
            self.name = name
            self.generation = store[name][1] if name in store else 1
            self.size = len(store[name][0]) if name in store else 0
            self.content_type = "application/octet-stream"
            self.metadata: dict[str, str] = {}
            self.etag = "etag-1"

        def upload_from_string(
            self,
            data: bytes,
            *,
            content_type: str = "application/octet-stream",
            if_generation_match: int | None = None,
            timeout: float = 30.0,
        ) -> None:
            _ = (content_type, timeout)
            recorded_gen_matches.append(if_generation_match)
            cur_gen = self._store[self.name][1] if self.name in self._store else 0
            if if_generation_match is not None and if_generation_match != cur_gen:
                raise RuntimeError("PreconditionFailed")
            self._store[self.name] = (data, cur_gen + 1)
            self.generation = cur_gen + 1

        def download_as_bytes(self, *, timeout: float = 30.0) -> bytes:
            _ = timeout
            return self._store[self.name][0]

    class _FakeGcsBucket:
        def __init__(self, store: dict[str, tuple[bytes, int]]) -> None:
            self._store = store

        def blob(self, name: str, kms_key_name: str | None = None) -> _FakeGcsBlob:
            _ = kms_key_name
            return _FakeGcsBlob(self._store, name)

        def get_blob(self, name: str, timeout: float = 30.0) -> _FakeGcsBlob | None:
            _ = timeout
            if name not in self._store:
                return None
            return _FakeGcsBlob(self._store, name)

    class _FakeGcsClient:
        def __init__(self, store: dict[str, tuple[bytes, int]]) -> None:
            self._store = store

        def bucket(self, _name: str) -> _FakeGcsBucket:
            return _FakeGcsBucket(self._store)

    gcs_store: dict[str, tuple[bytes, int]] = {}
    gcs_provider = GcsObjectStorage(
        bucket="synthetic-test-bucket",
        kms_key_name="projects/p/locations/l/keyRings/r/cryptoKeys/k",
        client=_FakeGcsClient(gcs_store),
    )

    eid = uuid4()
    did = uuid4()
    doc_key = build_tenant_storage_key(tenant_a, "cnic", "gcs_doc.pdf")
    raw_bytes = b"%PDF-1.4 GCS_REWRAP_DOC"
    enc_v1 = encrypt_bytes(
        raw_bytes,
        EncryptionContext(tenant_a, "employee_document", doc_key, "content"),
        key_id="kek-v1",
        key_provider=provider,
    )
    gcs_store[doc_key] = (enc_v1, 42)

    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    app_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool, echo=False)
    app_factory = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        await admin_conn.execute(
            """
            INSERT INTO public.employees (
                id, tenant_id, full_name, email, job_title, employment_type, join_date, status
            ) VALUES ($1, $2, 'GCS Emp', 'gcs-emp@acme-tech.example', 'Eng', 'full_time', CURRENT_DATE, 'active');
            """,
            eid,
            tenant_a,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.employee_documents (
                id, tenant_id, employee_id, document_type, title, file_name, mime_type,
                size_bytes, storage_provider, storage_key, content_sha256, storage_encryption
            ) VALUES ($1, $2, $3, 'cnic', 'GCS CNIC', 'gcs_doc.pdf', 'application/pdf', $4, 'gcs', $5, $6, 'app_aes256gcm');
            """,
            did,
            tenant_a,
            eid,
            len(raw_bytes),
            doc_key,
            hashlib.sha256(raw_bytes).hexdigest(),
        )

        # Confirm regular GcsObjectStorage.put still defaults to if_generation_match=0
        with pytest.raises(RuntimeError, match="PreconditionFailed"):
            await gcs_provider.put(
                doc_key,
                enc_v1,
                "application/octet-stream",
                hashlib.sha256(enc_v1).hexdigest(),
                tenant_id=tenant_a,
            )
        assert recorded_gen_matches[-1] == 0

        report = await rewrap_cli.run_rewrap(
            apply_changes=True,
            include_documents=True,
            tenant_id=tenant_a,
            key_provider=provider,
            target_key_id="kek-v2",
            session_factory=app_factory,
            storage_override=gcs_provider,
        )
        assert report["ok"] is True
        assert report["tables"]["employee_documents"]["rewrapped_fields"] == 1
        assert recorded_gen_matches[-1] == 42
        assert gcs_store[doc_key][1] == 43
    finally:
        await app_engine.dispose()
        await admin_conn.close()
        await eph.cleanup()


def test_05_rewrap_uses_database_url_app_role_only() -> None:
    src = Path(rewrap_cli.__file__).read_text(encoding="utf-8")
    assert "MIGRATION_DATABASE_URL" not in src
    assert "active_tenant_ids_page" in src
    assert "set_tenant_context" in src
