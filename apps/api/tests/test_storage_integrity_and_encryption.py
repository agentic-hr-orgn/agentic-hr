"""
Paired Regression & Adversarial Tests for Storage Integrity & App-Layer Encryption (P2-31 / ADR 013).

Verifies:
- Flipped byte in stored object raises StorageIntegrityError -> HTTP 502 STORAGE_INTEGRITY_FAILURE
  with ID-only error log (never raw file bytes, plaintext, or keys)
- CNIC uploads store ciphertext (no plaintext or %PDF/\x89PNG magic bytes in stored bytes)
  and download byte-identically
- Non-identity employee docs stay unencrypted unless STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS=True
- Wrong tenant AAD or tampered ciphertext fails decryption -> StorageIntegrityError (HTTP 502)
- Legacy rows with content_sha256 IS NULL download cleanly with ID-only warning and are
  idempotently backfilled by backfill_storage_checksums.py
- Moto S3 encrypted CNIC upload sends base64 wire ChecksumSHA256 while DB stores plaintext content_sha256
"""

from __future__ import annotations

import base64
import hashlib
import logging
import uuid
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import asyncpg
import boto3
import httpx
import pytest
from moto import mock_aws

from app.core.config import settings
from app.core.encryption import (
    AuthenticationFailedError,
    EncryptionContext,
    decrypt_bytes,
    encrypt_bytes,
)
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.tenant import set_tenant_context
from app.services.employee_document_service import EmployeeDocumentService
from app.services.storage_helper import StorageHelper
from scripts.backfill_storage_checksums import backfill_tenant_checksums
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


def _owner_actor(company: Any) -> AuthenticatedUserContext:
    return AuthenticatedUserContext(
        user_id=company.owner.user_id,
        clerk_user_id=company.owner.clerk_user_id,
        tenant_id=company.tenant_id,
        clerk_org_id=company.clerk_org_id,
        tenant_name=company.name,
        role="owner",
        is_hr_head=True,
        is_payroll_admin=True,
        email=company.owner.email,
    )


async def _create_temp_employee(tenant_id: str) -> uuid.UUID:
    emp_id = uuid.uuid4()
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, tenant_id)
        session.add(
            Employee(
                id=emp_id,
                tenant_id=uuid.UUID(tenant_id),
                full_name="Integrity Test Employee",
                email=f"integ-{emp_id.hex[:8]}@globex-corp.example",
                job_title="Analyst",
                join_date=date(2025, 1, 1),
            )
        )
        await session.commit()
    return emp_id


async def _cleanup_temp_employee(tenant_id: str, emp_id: uuid.UUID) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "DELETE FROM public.employee_documents WHERE tenant_id = $1::uuid AND employee_id = $2::uuid;",
            tenant_id,
            str(emp_id),
        )
        await conn.execute(
            "DELETE FROM public.employees WHERE tenant_id = $1::uuid AND id = $2::uuid;",
            tenant_id,
            str(emp_id),
        )
    finally:
        await conn.close()


def test_encrypt_bytes_and_decrypt_bytes_roundtrip_and_aad_tamper() -> None:
    """Verifies encrypt_bytes/decrypt_bytes reuse AAD envelope and reject wrong tenant AAD."""
    t_a = uuid.uuid4()
    t_b = uuid.uuid4()
    key = f"tenants/{t_a}/cnic/sample.pdf"
    raw = b"%PDF-1.4\n%BINARY_CNIC_DATA_42101-1234567-1\n%%EOF"

    ctx_a = EncryptionContext(
        tenant_id=str(t_a),
        entity_type="employee_document",
        record_id=key,
        field_name="content",
    )
    ctx_b = EncryptionContext(
        tenant_id=str(t_b),
        entity_type="employee_document",
        record_id=key,
        field_name="content",
    )

    ciphertext = encrypt_bytes(raw, ctx_a)
    assert isinstance(ciphertext, bytes)
    assert b"%PDF-1.4" not in ciphertext
    assert b"42101-1234567-1" not in ciphertext
    assert decrypt_bytes(ciphertext, ctx_a) == raw

    with pytest.raises(AuthenticationFailedError):
        decrypt_bytes(ciphertext, ctx_b)


@pytest.mark.asyncio
async def test_cnic_encrypted_at_rest_and_non_identity_respects_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies:
    - CNIC uploads store ciphertext without plaintext or magic bytes on disk and download cleanly.
    - Non-identity uploads remain plain unless STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS=True.
    """
    monkeypatch.setenv("AGENTIC_HR_LOCAL_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_ENCRYPT_IDENTITY_DOCS", True)
    monkeypatch.setattr(settings, "STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS", False)

    from tests.isolation_harness import load_multi_tenant_context

    ctx = await load_multi_tenant_context()
    globex = ctx.company_b
    actor = _owner_actor(globex)
    emp_id = await _create_temp_employee(globex.tenant_id)

    cnic_bytes = b"\x89PNG\r\n\x1a\nSENSITIVE_CNIC_42101-7654321-3_SCAN"
    contract_bytes = b"%PDF-1.4\n%STANDARD_EMPLOYMENT_CONTRACT\n%%EOF"

    try:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            cnic_doc = await EmployeeDocumentService.upload_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_type="cnic",
                title="CNIC Front",
                expiry_date=None,
                file_bytes=cnic_bytes,
                filename="cnic_front.png",
                mime_type="image/png",
                actor=actor,
            )
            contract_doc = await EmployeeDocumentService.upload_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_type="contract",
                title="Plain Contract",
                expiry_date=None,
                file_bytes=contract_bytes,
                filename="contract.pdf",
                mime_type="application/pdf",
                actor=actor,
            )

        assert cnic_doc.storage_encryption == "app_aes256gcm"
        assert cnic_doc.content_sha256 == hashlib.sha256(cnic_bytes).hexdigest()
        assert cnic_doc.size_bytes == len(cnic_bytes)

        cnic_disk = StorageHelper._resolve_local_path(
            globex.tenant_id, cnic_doc.storage_key
        ).read_bytes()
        assert b"\x89PNG" not in cnic_disk
        assert b"SENSITIVE_CNIC" not in cnic_disk
        assert b"AES-256-GCM" in cnic_disk

        assert contract_doc.storage_encryption == "none"
        assert contract_doc.content_sha256 == hashlib.sha256(contract_bytes).hexdigest()
        contract_disk = StorageHelper._resolve_local_path(
            globex.tenant_id, contract_doc.storage_key
        ).read_bytes()
        assert contract_disk == contract_bytes

        # Now toggle STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS=True -> contract encrypts too
        monkeypatch.setattr(settings, "STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS", True)
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            enc_contract_doc = await EmployeeDocumentService.upload_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_type="contract",
                title="Encrypted Contract",
                expiry_date=None,
                file_bytes=contract_bytes,
                filename="contract_enc.pdf",
                mime_type="application/pdf",
                actor=actor,
            )
        assert enc_contract_doc.storage_encryption == "app_aes256gcm"
        enc_disk = StorageHelper._resolve_local_path(
            globex.tenant_id, enc_contract_doc.storage_key
        ).read_bytes()
        assert b"%PDF-1.4" not in enc_disk

        # Downloads return exact original plaintext bytes
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            dl_cnic, _, _ = await EmployeeDocumentService.download_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_id=cnic_doc.id,
                actor=actor,
            )
            dl_enc_contract, _, _ = await EmployeeDocumentService.download_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_id=enc_contract_doc.id,
                actor=actor,
            )
        assert dl_cnic == cnic_bytes
        assert dl_enc_contract == contract_bytes
    finally:
        await _cleanup_temp_employee(globex.tenant_id, emp_id)


@pytest.mark.asyncio
async def test_flipped_byte_and_wrong_tenant_aad_return_http_502(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies:
    - Flipping 1 byte on disk raises StorageIntegrityError -> HTTP 502 STORAGE_INTEGRITY_FAILURE.
    - Swapping encrypted ciphertext encrypted under another tenant's AAD -> HTTP 502.
    - Error logs contain IDs only (never raw file bytes or plaintext).
    """
    monkeypatch.setenv("AGENTIC_HR_LOCAL_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_ENCRYPT_IDENTITY_DOCS", True)

    globex = isolation_context.company_b
    acme = isolation_context.company_a
    headers = {"Authorization": f"Bearer {globex.owner.token}"}
    emp_id = await _create_temp_employee(globex.tenant_id)

    try:
        plain_pdf = b"%PDF-1.4\n%CONFIDENTIAL_OFFER_TERMS\n%%EOF"
        up_plain = await async_client.post(
            f"/api/v1/employees/{emp_id}/documents",
            files={"file": ("offer.pdf", plain_pdf, "application/pdf")},
            data={"document_type": "contract", "title": "Offer Letter"},
            headers=headers,
        )
        assert up_plain.status_code == 201, up_plain.text
        plain_doc = up_plain.json()

        # Flip 1 byte on disk
        plain_path = StorageHelper._resolve_local_path(globex.tenant_id, plain_doc["storage_key"])
        tampered = bytearray(plain_path.read_bytes())
        tampered[10] ^= 0xFF
        plain_path.write_bytes(bytes(tampered))

        with caplog.at_level(logging.ERROR):
            dl_bad = await async_client.get(
                f"/api/v1/employees/{emp_id}/documents/{plain_doc['id']}/download",
                headers=headers,
            )
        assert dl_bad.status_code == 502
        err_json = dl_bad.json()["error"]
        assert err_json["code"] == "STORAGE_INTEGRITY_FAILURE"
        assert "CONFIDENTIAL_OFFER_TERMS" not in caplog.text

        # Now upload an encrypted CNIC and overwrite its stored file with ciphertext bound to Acme's AAD
        cnic_pdf = b"%PDF-1.4\n%CNIC_AAD_TEST\n%%EOF"
        up_cnic = await async_client.post(
            f"/api/v1/employees/{emp_id}/documents",
            files={"file": ("cnic.pdf", cnic_pdf, "application/pdf")},
            data={"document_type": "cnic", "title": "CNIC Scan"},
            headers=headers,
        )
        assert up_cnic.status_code == 201, up_cnic.text
        cnic_doc = up_cnic.json()

        wrong_aad = EncryptionContext(
            tenant_id=acme.tenant_id,
            entity_type="employee_document",
            record_id=cnic_doc["storage_key"],
            field_name="content",
        )
        cnic_path = StorageHelper._resolve_local_path(globex.tenant_id, cnic_doc["storage_key"])
        cnic_path.write_bytes(encrypt_bytes(cnic_pdf, wrong_aad))

        dl_wrong_aad = await async_client.get(
            f"/api/v1/employees/{emp_id}/documents/{cnic_doc['id']}/download",
            headers=headers,
        )
        assert dl_wrong_aad.status_code == 502
        assert dl_wrong_aad.json()["error"]["code"] == "STORAGE_INTEGRITY_FAILURE"
    finally:
        await _cleanup_temp_employee(globex.tenant_id, emp_id)


@pytest.mark.asyncio
async def test_legacy_unhashed_row_downloads_and_backfill_populates_sha256(
    isolation_context: MultiTenantTestContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies legacy rows with content_sha256 IS NULL download cleanly with ID-only warning
    and backfill_storage_checksums.py populates content_sha256 idempotently.
    """
    monkeypatch.setenv("AGENTIC_HR_LOCAL_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")

    globex = isolation_context.company_b
    actor = _owner_actor(globex)
    emp_id = await _create_temp_employee(globex.tenant_id)
    legacy_bytes = b"%PDF-1.4\n%LEGACY_PRE_0025_ROW\n%%EOF"
    legacy_key = f"{globex.tenant_id}/legacy_docs/{uuid.uuid4().hex}_legacy.pdf"

    legacy_path = StorageHelper._resolve_local_path(globex.tenant_id, legacy_key)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_bytes(legacy_bytes)

    try:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            doc = EmployeeDocument(
                tenant_id=uuid.UUID(globex.tenant_id),
                employee_id=emp_id,
                document_type="contract",
                title="Legacy Contract",
                file_name="legacy.pdf",
                mime_type="application/pdf",
                size_bytes=len(legacy_bytes),
                storage_provider="local",
                storage_key=legacy_key,
                content_sha256=None,
                storage_encryption="none",
                uploaded_by=uuid.UUID(globex.owner.user_id),
            )
            session.add(doc)
            await session.commit()
            doc_id = doc.id

        with caplog.at_level(logging.WARNING):
            async with AsyncSessionLocal() as session:
                await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                dl_bytes, _, _ = await EmployeeDocumentService.download_document(
                    session=session,
                    tenant_id=globex.tenant_id,
                    employee_id=emp_id,
                    document_id=doc_id,
                    actor=actor,
                )
        assert dl_bytes == legacy_bytes
        assert "without stored content_sha256" in caplog.text
        assert "LEGACY_PRE_0025_ROW" not in caplog.text

        # Backfill checksums (dry-run then real, then idempotent rerun)
        async with AsyncSessionLocal() as session:
            dry = await backfill_tenant_checksums(session, tenant_id=globex.tenant_id, dry_run=True)
            assert dry["updated"] >= 1
            real = await backfill_tenant_checksums(
                session, tenant_id=globex.tenant_id, dry_run=False
            )
            assert real["updated"] >= 1
            rerun = await backfill_tenant_checksums(
                session, tenant_id=globex.tenant_id, dry_run=False
            )
            assert rerun["scanned"] == 0

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id)
            refreshed = await session.get(EmployeeDocument, doc_id)
            assert refreshed is not None
            assert refreshed.content_sha256 == hashlib.sha256(legacy_bytes).hexdigest()
    finally:
        await _cleanup_temp_employee(globex.tenant_id, emp_id)


@pytest.mark.asyncio
async def test_s3_moto_encrypted_cnic_splits_wire_and_plaintext_checksums(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies S3 (moto) encrypted CNIC upload passes base64 wire ChecksumSHA256 of ciphertext
    while EmployeeDocument stores plaintext content_sha256 and downloads byte-identically.
    """
    with mock_aws():
        s3_client = boto3.client("s3", region_name="us-east-1")
        bucket_name = f"agentic-hr-cnic-{uuid.uuid4().hex[:8]}"
        s3_client.create_bucket(Bucket=bucket_name)

        monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(settings, "STORAGE_BUCKET", bucket_name)
        monkeypatch.setattr(
            settings,
            "STORAGE_KMS_KEY_ID",
            "arn:aws:kms:us-east-1:123456789012:key/synthetic-cnic-kms",
        )
        monkeypatch.setattr(settings, "STORAGE_REGION", "us-east-1")
        monkeypatch.setattr(settings, "STORAGE_PREFIX", "prod-hr")
        monkeypatch.setattr(settings, "STORAGE_ENCRYPT_IDENTITY_DOCS", True)

        from app.services.object_storage import S3ObjectStorage

        s3_provider = S3ObjectStorage(
            bucket=bucket_name,
            kms_key_id=settings.STORAGE_KMS_KEY_ID,
            region="us-east-1",
            prefix="prod-hr",
            client=s3_client,
        )

        globex = isolation_context.company_b
        actor = _owner_actor(globex)
        emp_id = await _create_temp_employee(globex.tenant_id)
        cnic_plain = b"\x89PNG\r\n\x1a\nMOTO_S3_ENCRYPTED_CNIC_SCAN"
        plaintext_sha = hashlib.sha256(cnic_plain).hexdigest()

        try:
            with patch("app.services.storage_helper.get_object_storage", return_value=s3_provider):
                async with AsyncSessionLocal() as session:
                    await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                    doc = await EmployeeDocumentService.upload_document(
                        session=session,
                        tenant_id=globex.tenant_id,
                        employee_id=emp_id,
                        document_type="cnic",
                        title="S3 Encrypted CNIC",
                        expiry_date=None,
                        file_bytes=cnic_plain,
                        filename="s3_cnic.png",
                        mime_type="image/png",
                        actor=actor,
                    )

                assert doc.storage_provider == "s3"
                assert doc.storage_encryption == "app_aes256gcm"
                assert doc.content_sha256 == plaintext_sha
                assert doc.storage_key.startswith(f"prod-hr/tenants/{globex.tenant_id}/")

                head_obj = s3_client.head_object(
                    Bucket=bucket_name,
                    Key=doc.storage_key,
                    ChecksumMode="ENABLED",
                )
                raw_obj = s3_client.get_object(Bucket=bucket_name, Key=doc.storage_key)[
                    "Body"
                ].read()
                wire_sha_b64 = base64.b64encode(hashlib.sha256(raw_obj).digest()).decode("ascii")
                assert head_obj.get("ChecksumSHA256") == wire_sha_b64
                assert head_obj.get("ChecksumSHA256") != base64.b64encode(
                    bytes.fromhex(plaintext_sha)
                ).decode("ascii")
                assert b"\x89PNG" not in raw_obj

                async with AsyncSessionLocal() as session:
                    await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                    downloaded, _, _ = await EmployeeDocumentService.download_document(
                        session=session,
                        tenant_id=globex.tenant_id,
                        employee_id=emp_id,
                        document_id=doc.id,
                        actor=actor,
                    )
                assert downloaded == cnic_plain
        finally:
            await _cleanup_temp_employee(globex.tenant_id, emp_id)
