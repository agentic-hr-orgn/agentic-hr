"""
Paired Regression & Adversarial Tests for Storage Routing, Drive Decoupling & Transaction Safety (P2-31).

Verifies:
- Connected writable Drive credential causes ZERO Drive calls on employee uploads
- Policy `storage_provider='auto'` resolves strictly to configured STORAGE_BACKEND (never Drive),
  and multiple Google credentials never trigger `MultipleResultsFound`
- Legacy `google_drive` employee & policy rows remain readable
- DB failure after object PUT cleans up uploaded object across `s3`, `gcs`, `local`, and `memory`
- Document delete commits DB removal first then deletes object across `s3`, `gcs`, and `local`
- Multi-instance proof: two `S3ObjectStorage` instances sharing a moto bucket read each other's
  objects, whereas two separate `LocalDiskStorage` roots cannot
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import asyncpg
import boto3
import pytest
from moto import mock_aws

from app.core.config import settings
from app.core.encryption import EncryptionContext, encrypt_field
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.integrations.factory import get_drive_service, reset_all_fakes
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.tenant import set_tenant_context
from app.services.employee_document_service import EmployeeDocumentService
from app.services.object_storage import (
    GcsObjectStorage,
    LocalDiskStorage,
    S3ObjectStorage,
    build_tenant_storage_key,
    reset_in_memory_storage,
)
from app.services.policy_service import PolicyService
from app.services.storage_helper import StorageHelper
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext
from tests.test_object_storage_providers import FakeGcsClient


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


async def _seed_google_drive_cred(tenant_id: str, account_email: str) -> uuid.UUID:
    cred_id = uuid.uuid4()
    enc_access = encrypt_field(
        "fake-access-token",
        EncryptionContext(tenant_id, "connector_credential", cred_id, "access_token"),
    )
    enc_refresh = encrypt_field(
        "fake-refresh-token",
        EncryptionContext(tenant_id, "connector_credential", cred_id, "refresh_token"),
    )
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.connector_credentials (
                id, tenant_id, provider, account_email, scopes,
                encrypted_access_token, encrypted_refresh_token,
                token_expiry, status, is_read_only
            )
            VALUES (
                $1::uuid, $2::uuid, 'google', $3,
                '["https://www.googleapis.com/auth/drive.file"]'::jsonb,
                $4, $5, NOW() + INTERVAL '2 hours', 'connected', false
            );
            """,
            str(cred_id),
            tenant_id,
            account_email,
            enc_access,
            enc_refresh,
        )
    finally:
        await conn.close()
    return cred_id


@pytest.mark.asyncio
async def test_employee_and_policy_auto_never_route_to_drive_and_multiple_creds_safe(
    isolation_context: MultiTenantTestContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With multiple connected writable Drive credentials:
    - Employee upload uses configured STORAGE_BACKEND and issues 0 Drive API calls.
    - Policy upload with storage_provider='auto' resolves to configured STORAGE_BACKEND (never Drive)
      and does not raise MultipleResultsFound even when checking explicit 'google_drive'.
    - Legacy `google_drive` employee documents remain readable.
    """
    monkeypatch.setenv("AGENTIC_HR_LOCAL_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    reset_all_fakes()

    globex = isolation_context.company_b
    actor = _owner_actor(globex)
    emp_id = uuid.uuid4()
    cred1 = await _seed_google_drive_cred(globex.tenant_id, "drive1@globex-corp.example")
    cred2 = await _seed_google_drive_cred(globex.tenant_id, "drive2@globex-corp.example")
    created_policy_ids: list[str] = []

    try:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id)
            session.add(
                Employee(
                    id=emp_id,
                    tenant_id=uuid.UUID(globex.tenant_id),
                    full_name="Routing Test Employee",
                    email=f"route-{emp_id.hex[:8]}@globex-corp.example",
                    job_title="Engineer",
                    join_date=date(2025, 1, 1),
                )
            )
            await session.commit()

        drive_svc = get_drive_service(globex.tenant_id)
        drive_svc.recorded_requests.clear()

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            emp_doc = await EmployeeDocumentService.upload_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_type="cnic",
                title="CNIC Never Drive",
                expiry_date=None,
                file_bytes=b"\x89PNG\r\n\x1a\nNO_DRIVE_FOR_CNIC",
                filename="cnic.png",
                mime_type="image/png",
                actor=actor,
            )
        assert emp_doc.storage_provider == "local"
        assert drive_svc.recorded_requests == []

        # Policy 'auto' resolves to configured STORAGE_BACKEND ('local') with 0 Drive calls
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            pol_auto = await PolicyService.upload_policy(
                session,
                current_user=actor,
                file_name="auto_policy.txt",
                content=b"Section 1: Policy auto backend test content with enough words.",
                content_type="text/plain",
                title=f"Auto Routing Policy {uuid.uuid4().hex[:6]}",
                storage_provider="auto",
            )
            created_policy_ids.append(str(pol_auto.id))
        assert pol_auto.storage_provider == "local"
        assert drive_svc.recorded_requests == []

        # Explicit google_drive with 2 connected credentials never raises MultipleResultsFound
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            resolved = await PolicyService._resolve_storage_provider(
                session,
                tenant_id=uuid.UUID(globex.tenant_id),
                requested_provider="google_drive",
            )
        assert resolved == "google_drive"

        # Legacy google_drive employee document remains readable
        legacy_bytes = b"%PDF-1.4\n%LEGACY_GOOGLE_DRIVE_DOC\n%%EOF"
        from app.services.drive_service import DriveManagerService

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            drive_record = await DriveManagerService.upload_file(
                session=session,
                tenant_id=globex.tenant_id,
                name="legacy_drive.pdf",
                content=legacy_bytes,
                mime_type="application/pdf",
                actor_id=actor.user_id,
            )
            legacy_doc = EmployeeDocument(
                tenant_id=uuid.UUID(globex.tenant_id),
                employee_id=emp_id,
                document_type="contract",
                title="Legacy Drive Doc",
                file_name="legacy_drive.pdf",
                mime_type="application/pdf",
                size_bytes=len(legacy_bytes),
                storage_provider="google_drive",
                storage_key=drive_record.drive_file_id,
                content_sha256=None,
                storage_encryption="none",
                uploaded_by=uuid.UUID(globex.owner.user_id),
            )
            session.add(legacy_doc)
            await session.commit()
            legacy_id = legacy_doc.id
            legacy_drive_record_id = str(drive_record.id)

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
            dl_legacy, _, _ = await EmployeeDocumentService.download_document(
                session=session,
                tenant_id=globex.tenant_id,
                employee_id=emp_id,
                document_id=legacy_id,
                actor=actor,
            )
        assert dl_legacy == legacy_bytes
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            if "legacy_drive_record_id" in locals():
                await conn.execute(
                    "DELETE FROM public.drive_files WHERE tenant_id = $1::uuid AND id = $2::uuid;",
                    globex.tenant_id,
                    legacy_drive_record_id,
                )
            for pid in created_policy_ids:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE tenant_id = $1::uuid AND id = $2::uuid;",
                    globex.tenant_id,
                    pid,
                )
            await conn.execute(
                "DELETE FROM public.employee_documents WHERE tenant_id = $1::uuid AND employee_id = $2::uuid;",
                globex.tenant_id,
                str(emp_id),
            )
            await conn.execute(
                "DELETE FROM public.employees WHERE tenant_id = $1::uuid AND id = $2::uuid;",
                globex.tenant_id,
                str(emp_id),
            )
            for cid in (cred1, cred2):
                await conn.execute(
                    "DELETE FROM public.connector_credentials WHERE tenant_id = $1::uuid AND id = $2::uuid;",
                    globex.tenant_id,
                    str(cid),
                )
        finally:
            await conn.close()


@pytest.mark.parametrize("backend", ["memory", "local", "s3", "gcs"])
@pytest.mark.asyncio
async def test_db_failure_cleans_up_object_and_delete_commits_before_object_remove(
    backend: str,
    isolation_context: MultiTenantTestContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies across memory, local, s3 (moto), and gcs (injected double):
    1. DB error after object PUT removes the uploaded object (no orphan left behind).
    2. Delete commits DB deletion first, then deletes the object from storage.
    """
    reset_in_memory_storage()
    with mock_aws():
        if backend == "local":
            monkeypatch.setenv("AGENTIC_HR_LOCAL_STORAGE_ROOT", str(tmp_path / "local"))
            provider_impl = LocalDiskStorage()
        elif backend == "memory":
            from app.services.object_storage import get_object_storage

            monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
            provider_impl = get_object_storage("memory")
        elif backend == "s3":
            s3_client = boto3.client("s3", region_name="us-east-1")
            bucket = f"agentic-hr-tx-{uuid.uuid4().hex[:8]}"
            s3_client.create_bucket(Bucket=bucket)
            provider_impl = S3ObjectStorage(
                bucket=bucket,
                kms_key_id="arn:aws:kms:us-east-1:123456789012:key/tx-test",
                region="us-east-1",
                client=s3_client,
            )
        else:
            provider_impl = GcsObjectStorage(
                bucket="agentic-hr-tx-gcs",
                kms_key_name="projects/p/locations/g/keyRings/r/cryptoKeys/k",
                client=FakeGcsClient(),
            )

        monkeypatch.setattr(settings, "STORAGE_BACKEND", backend)
        globex = isolation_context.company_b
        actor = _owner_actor(globex)
        emp_id = uuid.uuid4()

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, globex.tenant_id)
            session.add(
                Employee(
                    id=emp_id,
                    tenant_id=uuid.UUID(globex.tenant_id),
                    full_name="Tx Ordering Employee",
                    email=f"tx-{emp_id.hex[:8]}@globex-corp.example",
                    job_title="Engineer",
                    join_date=date(2025, 1, 1),
                )
            )
            await session.commit()

        stored_keys: list[str] = []
        orig_put = provider_impl.put

        async def _spy_put(key: str, *args: Any, **kwargs: Any) -> Any:
            stored_keys.append(key)
            return await orig_put(key, *args, **kwargs)

        try:
            with (
                patch("app.services.storage_helper.get_object_storage", return_value=provider_impl),
                patch.object(provider_impl, "put", side_effect=_spy_put),
            ):
                # 1. DB write_audit failure -> uploaded object must be deleted
                with (
                    patch(
                        "app.services.employee_document_service.write_audit",
                        side_effect=RuntimeError("Simulated DB failure"),
                    ),
                    pytest.raises(RuntimeError, match="Simulated DB failure"),
                ):
                    async with AsyncSessionLocal() as session:
                        await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                        await EmployeeDocumentService.upload_document(
                            session=session,
                            tenant_id=globex.tenant_id,
                            employee_id=emp_id,
                            document_type="contract",
                            title="Rollback Check",
                            expiry_date=None,
                            file_bytes=b"%PDF-1.4\n%ROLLBACK\n%%EOF",
                            filename="rollback.pdf",
                            mime_type="application/pdf",
                            actor=actor,
                        )
                assert len(stored_keys) == 1
                with pytest.raises(FileNotFoundError):
                    await provider_impl.head(stored_keys[0], tenant_id=globex.tenant_id)

                # 2. Successful upload followed by delete -> DB committed BEFORE object delete
                async with AsyncSessionLocal() as session:
                    await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                    doc = await EmployeeDocumentService.upload_document(
                        session=session,
                        tenant_id=globex.tenant_id,
                        employee_id=emp_id,
                        document_type="contract",
                        title="Delete Ordering Check",
                        expiry_date=None,
                        file_bytes=b"%PDF-1.4\n%DELETE_ORDER\n%%EOF",
                        filename="del_order.pdf",
                        mime_type="application/pdf",
                        actor=actor,
                    )
                await provider_impl.head(doc.storage_key, tenant_id=globex.tenant_id)

                db_committed_before_delete: list[bool] = []
                orig_delete_file = StorageHelper.delete_file

                async def _spy_delete_file(*args: Any, **kwargs: Any) -> bool:
                    # Query DB from an independent connection to prove DB delete already committed!
                    check_conn = await asyncpg.connect(MIGRATION_DB_URL)
                    try:
                        row = await check_conn.fetchrow(
                            "SELECT id FROM public.employee_documents WHERE id = $1::uuid;",
                            str(doc.id),
                        )
                        db_committed_before_delete.append(row is None)
                    finally:
                        await check_conn.close()
                    return await orig_delete_file(*args, **kwargs)

                with patch.object(StorageHelper, "delete_file", side_effect=_spy_delete_file):
                    async with AsyncSessionLocal() as session:
                        await set_tenant_context(session, globex.tenant_id, actor.clerk_user_id)
                        await EmployeeDocumentService.delete_document(
                            session=session,
                            tenant_id=globex.tenant_id,
                            employee_id=emp_id,
                            document_id=doc.id,
                            actor=actor,
                        )

                assert db_committed_before_delete == [True]
                with pytest.raises(FileNotFoundError):
                    await provider_impl.head(doc.storage_key, tenant_id=globex.tenant_id)
        finally:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "DELETE FROM public.employee_documents WHERE tenant_id = $1::uuid AND employee_id = $2::uuid;",
                    globex.tenant_id,
                    str(emp_id),
                )
                await conn.execute(
                    "DELETE FROM public.employees WHERE tenant_id = $1::uuid AND id = $2::uuid;",
                    globex.tenant_id,
                    str(emp_id),
                )
            finally:
                await conn.close()


@pytest.mark.asyncio
async def test_multi_instance_shared_s3_succeeds_while_separate_local_roots_fail(
    tmp_path: Path,
) -> None:
    """
    Proves two independent S3ObjectStorage instances (API + worker) share objects via S3,
    whereas two separate LocalDiskStorage roots cannot read each other's files.
    """
    tenant_id = uuid.uuid4()
    key = build_tenant_storage_key(tenant_id, "policies", "shared.pdf")
    payload = b"%PDF-1.4\n%MULTI_INSTANCE_SHARED_STORE\n%%EOF"
    wire_sha = hashlib.sha256(payload).hexdigest()

    # Local separate roots fail
    api_local = LocalDiskStorage(root_dir=tmp_path / "api_node")
    worker_local = LocalDiskStorage(root_dir=tmp_path / "worker_node")
    await api_local.put(key, payload, "application/pdf", wire_sha, tenant_id=tenant_id)
    with pytest.raises(FileNotFoundError):
        await worker_local.get(key, tenant_id=tenant_id)

    # Shared S3 bucket succeeds across two independent client/provider instances
    with mock_aws():
        setup_client = boto3.client("s3", region_name="us-east-1")
        bucket = f"agentic-hr-shared-{uuid.uuid4().hex[:8]}"
        setup_client.create_bucket(Bucket=bucket)

        api_s3 = S3ObjectStorage(
            bucket=bucket,
            kms_key_id="arn:aws:kms:us-east-1:123456789012:key/shared",
            region="us-east-1",
            client=boto3.client("s3", region_name="us-east-1"),
        )
        worker_s3 = S3ObjectStorage(
            bucket=bucket,
            kms_key_id="arn:aws:kms:us-east-1:123456789012:key/shared",
            region="us-east-1",
            client=boto3.client("s3", region_name="us-east-1"),
        )
        await api_s3.put(key, payload, "application/pdf", wire_sha, tenant_id=tenant_id)
        assert await worker_s3.get(key, tenant_id=tenant_id) == payload
