"""
Paired Regression & Adversarial Tests for Stale-Chunk Detection & Zero-Downtime Atomic
Policy Re-Indexing (`P2-40`).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
from sqlalchemy import select, text

from app.core.model_gateway import model_gateway
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.policy_chunk import PolicyChunk
from app.models.policy_document import PolicyDocument
from app.models.tenant import set_tenant_context
from app.schemas.policy_search import PolicySearchRequest
from app.services.policy_chunker import CHUNKER_VERSION, DEFAULT_MAX_TOKENS
from app.services.policy_ingestion_service import (
    PolicyDocumentNotFoundError,
    PolicyIngestionService,
    ReindexConflictError,
    compute_reindex_advisory_lock_key,
    run_policy_ingestion_inline,
)
from app.services.policy_search_service import search_policy
from app.services.storage_helper import StorageHelper
from scripts.reindex_policy_documents import reindex_tenant_stale_documents
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


def _owner_actor(company: object) -> AuthenticatedUserContext:
    return AuthenticatedUserContext(
        user_id=company.owner.user_id,
        clerk_user_id=company.owner.clerk_user_id,
        email=company.owner.email,
        name="Tenant Owner",
        tenant_id=company.tenant_id,
        clerk_org_id=company.clerk_org_id,
        tenant_name=company.name,
        role="owner",
        is_hr_head=True,
        is_payroll_admin=False,
        permissions=["owner"],
    )


async def _seed_ingested_policy(
    *,
    tenant_id: str,
    clerk_user_id: str,
    title: str,
    body: bytes,
    make_active: bool = False,
) -> tuple[uuid.UUID, str]:
    t_id = uuid.UUID(tenant_id)
    stored = await StorageHelper.store_file(
        tenant_id=t_id,
        category="policies",
        file_name=f"{uuid.uuid4().hex[:8]}.txt",
        content=body,
        mime_type="text/plain",
        storage_provider="local",
    )
    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, tenant_id, clerk_user_id)
        doc = PolicyDocument(
            tenant_id=t_id,
            title=title,
            doc_type="company_policy",
            visibility="all",
            version=1,
            file_name=f"{uuid.uuid4().hex[:8]}.txt",
            mime_type="text/plain",
            size_bytes=stored.size_bytes,
            storage_provider="local",
            storage_key=stored.storage_key,
            content_sha256=stored.content_sha256,
            ingestion_status="queued",
            lifecycle_status="draft",
        )
        session.add(doc)
        await session.commit()
        doc_id = doc.id

        await set_tenant_context(session, tenant_id, clerk_user_id)
        await run_policy_ingestion_inline(session, t_id, doc_id)

    if make_active:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.policy_documents SET lifecycle_status = 'active' WHERE id = $1::uuid",
                str(doc_id),
            )
        finally:
            await conn.close()

    return doc_id, stored.storage_key


@pytest.mark.asyncio
async def test_01_find_stale_documents_detects_missing_v1_and_oversized_with_rls(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies `find_stale_documents` detects missing/`v1` `chunker_version` and
    `token_count > DEFAULT_MAX_TOKENS`, ignores up-to-date `v2` docs, and enforces RLS.
    """
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    created_doc_ids: list[str] = []
    stored_keys: list[tuple[uuid.UUID, str]] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        d_missing_id, k1 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Stale Missing Version {suffix}",
            body=b"Section 1: Leave\n1.1 Employees get 20 annual leave days.",
        )
        created_doc_ids.append(str(d_missing_id))
        stored_keys.append((uuid.UUID(acme.tenant_id), k1))

        d_v1_id, k2 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Stale V1 Version {suffix}",
            body=b"Section 1: Medical\n1.1 Employees receive annual medical insurance.",
        )
        created_doc_ids.append(str(d_v1_id))
        stored_keys.append((uuid.UUID(acme.tenant_id), k2))

        d_oversized_id, k3 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Stale Oversized Chunk {suffix}",
            body=b"Section 1: Travel\n1.1 Business travel reimbursement requires receipts.",
        )
        created_doc_ids.append(str(d_oversized_id))
        stored_keys.append((uuid.UUID(acme.tenant_id), k3))

        d_fresh_id, k4 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Fresh V2 Doc {suffix}",
            body=b"Section 1: Conduct\n1.1 Employees follow ethical business standards.",
        )
        created_doc_ids.append(str(d_fresh_id))
        stored_keys.append((uuid.UUID(acme.tenant_id), k4))

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.policy_chunks SET metadata_json = metadata_json - 'chunker_version' "
                "WHERE document_id = $1::uuid",
                str(d_missing_id),
            )
            await conn.execute(
                "UPDATE public.policy_chunks "
                "SET metadata_json = jsonb_set(metadata_json, '{chunker_version}', '1'::jsonb) "
                "WHERE document_id = $1::uuid",
                str(d_v1_id),
            )
            await conn.execute(
                "UPDATE public.policy_chunks SET token_count = $1 WHERE document_id = $2::uuid",
                DEFAULT_MAX_TOKENS + 50,
                str(d_oversized_id),
            )
        finally:
            await conn.close()

        async with AsyncSessionLocal() as session:
            acme_stale = await PolicyIngestionService.find_stale_documents(session, acme.tenant_id)
            assert d_missing_id in acme_stale
            assert d_v1_id in acme_stale
            assert d_oversized_id in acme_stale
            assert d_fresh_id not in acme_stale

        # Forced RLS: Globex cannot see Acme's stale docs and cannot reindex them
        async with AsyncSessionLocal() as session:
            globex_stale = await PolicyIngestionService.find_stale_documents(
                session, globex.tenant_id
            )
            assert d_missing_id not in globex_stale
            assert d_v1_id not in globex_stale

        with pytest.raises(PolicyDocumentNotFoundError):
            await PolicyIngestionService.reindex_document_atomic(globex.tenant_id, d_v1_id)
    finally:
        for t_uuid, key in stored_keys:
            StorageHelper.delete_local_file(tenant_id=t_uuid, storage_key=key)
        if created_doc_ids:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE id = ANY($1::uuid[]);",
                    created_doc_ids,
                )
            finally:
                await conn.close()


@pytest.mark.asyncio
async def test_02_atomic_reindex_zero_search_downtime_cache_reuse_idempotency_and_audit(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Proves:
    - `active` + `indexed` policy remains searchable from an independent DB session while
      `reindex_document_atomic` is paused inside `embed_texts`.
    - Stale v1 chunks upgrade cleanly to `CHUNKER_VERSION=2` with `policy_document.reindexed` audit.
    - Second `reindex_document_atomic` run is idempotent with 0 `embed_texts` calls (cache reuse).
    """
    acme = isolation_context.company_a
    t_id = uuid.UUID(acme.tenant_id)
    actor = _owner_actor(acme)
    created_doc_ids: list[str] = []
    stored_keys: list[str] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        unique_phrase = f"quantumleavepolicy{suffix}"
        doc_id, key = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Zero Downtime Policy {suffix}",
            body=(
                f"Section 1: Quantum Leave\n"
                f"1.1 Special policy keyword {unique_phrase} grants 25 annual days."
            ).encode(),
            make_active=True,
        )
        created_doc_ids.append(str(doc_id))
        stored_keys.append(key)

        # Force stale v1 + mutated content_hash so Phase 2 actually invokes embed_texts once
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.policy_chunks "
                "SET content_hash = repeat('a', 64), "
                "metadata_json = jsonb_set(metadata_json, '{chunker_version}', '1'::jsonb) "
                "WHERE document_id = $1::uuid",
                str(doc_id),
            )
            await conn.execute(
                "UPDATE public.policy_chunk_embeddings SET content_hash = repeat('a', 64) "
                "WHERE chunk_id IN (SELECT id FROM public.policy_chunks WHERE document_id = $1::uuid)",
                str(doc_id),
            )
        finally:
            await conn.close()

        in_compute = asyncio.Event()
        release_compute = asyncio.Event()
        orig_embed = model_gateway.embed_texts
        embed_calls = 0

        async def paused_embed(*args: Any, **kwargs: Any) -> Any:
            nonlocal embed_calls
            if kwargs.get("task_type") == "RETRIEVAL_DOCUMENT":
                embed_calls += 1
                in_compute.set()
                await asyncio.wait_for(release_compute.wait(), timeout=10.0)
            return await orig_embed(*args, **kwargs)

        with patch.object(model_gateway, "embed_texts", side_effect=paused_embed):
            reindex_task = asyncio.create_task(
                PolicyIngestionService.reindex_document_atomic(t_id, doc_id)
            )
            try:
                await asyncio.wait_for(in_compute.wait(), timeout=10.0)

                # While Phase 2 is paused in embed_texts, search_policy on a second connection MUST find hits
                async with AsyncSessionLocal() as search_session:
                    await set_tenant_context(
                        search_session, acme.tenant_id, acme.owner.clerk_user_id
                    )
                    mid_search = await search_policy(
                        search_session,
                        actor,
                        PolicySearchRequest(query=unique_phrase, top_k=5),
                    )
                    assert any(h.citation.document_id == doc_id for h in mid_search.hits)
            finally:
                release_compute.set()
                if not reindex_task.done():
                    try:
                        summary1 = await asyncio.wait_for(reindex_task, timeout=10.0)
                    except TimeoutError:
                        reindex_task.cancel()
                        await asyncio.gather(reindex_task, return_exceptions=True)
                        raise
                else:
                    summary1 = await reindex_task

        assert embed_calls == 1
        assert summary1["chunker_version"] == CHUNKER_VERSION
        assert summary1["ingestion_status"] == "indexed"
        assert summary1["lifecycle_status"] == "active"

        # Second run: all content_hashes already cached -> 0 embed_texts calls
        second_embed_calls = 0

        async def count_only_embed(*args: Any, **kwargs: Any) -> Any:
            nonlocal second_embed_calls
            second_embed_calls += 1
            return await orig_embed(*args, **kwargs)

        with patch.object(model_gateway, "embed_texts", side_effect=count_only_embed):
            summary2 = await PolicyIngestionService.reindex_document_atomic(t_id, doc_id)

        assert second_embed_calls == 0
        assert summary2["reused_from_cache"] == summary2["new_chunk_count"]

        # Verify audit_logs entry & remaining stale count = 0
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            stale_after = await PolicyIngestionService.find_stale_documents(session, t_id)
            assert doc_id not in stale_after

            audit = (
                (
                    await session.execute(
                        select(AuditLog)
                        .where(
                            AuditLog.tenant_id == t_id,
                            AuditLog.target_id == str(doc_id),
                            AuditLog.action == "policy_document.reindexed",
                        )
                        .order_by(AuditLog.timestamp.desc())
                    )
                )
                .scalars()
                .first()
            )
            assert audit is not None
            assert audit.details["chunker_version"] == CHUNKER_VERSION
            assert unique_phrase not in str(audit.details)
    finally:
        for key in stored_keys:
            StorageHelper.delete_local_file(tenant_id=t_id, storage_key=key)
        if created_doc_ids:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE id = ANY($1::uuid[]);",
                    created_doc_ids,
                )
            finally:
                await conn.close()


@pytest.mark.asyncio
async def test_03_reindex_conflict_advisory_lock_and_cli_dry_run_and_limit(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies:
    - `ReindexConflictError` on mid-compute `updated_at` mutation.
    - `ReindexConflictError` on `pg_try_advisory_xact_lock` contention.
    - CLI `--dry-run` performs zero writes, contended lock increments `skipped_contended`,
      and `--limit` bounds documents re-indexed.
    """
    acme = isolation_context.company_a
    t_id = uuid.UUID(acme.tenant_id)
    created_doc_ids: list[str] = []
    stored_keys: list[str] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        doc1_id, k1 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Conflict Doc 1 {suffix}",
            body=b"Section 1: Policy\n1.1 Standard HR rule one.",
        )
        created_doc_ids.append(str(doc1_id))
        stored_keys.append(k1)

        doc2_id, k2 = await _seed_ingested_policy(
            tenant_id=acme.tenant_id,
            clerk_user_id=acme.owner.clerk_user_id,
            title=f"Conflict Doc 2 {suffix}",
            body=b"Section 1: Policy\n1.1 Standard HR rule two.",
        )
        created_doc_ids.append(str(doc2_id))
        stored_keys.append(k2)

        # Mark both stale
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.policy_chunks "
                "SET metadata_json = jsonb_set(metadata_json, '{chunker_version}', '1'::jsonb) "
                "WHERE document_id = ANY($1::uuid[])",
                [str(doc1_id), str(doc2_id)],
            )
        finally:
            await conn.close()

        # 1. Dry-run leaves chunks stale and returns would_reindex >= 2
        dry_stats = await reindex_tenant_stale_documents(
            tenant_id=t_id,
            dry_run=True,
        )
        assert dry_stats["would_reindex"] >= 2
        assert dry_stats["reindexed"] == 0

        # 2. Mid-compute updated_at bump raises ReindexConflictError
        # Ensure cache misses for doc1 so compute_embeddings executes embed_texts
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.policy_chunks SET content_hash = repeat('b', 64) "
                "WHERE document_id = $1::uuid",
                str(doc1_id),
            )
            await conn.execute(
                "DELETE FROM public.policy_chunk_embeddings "
                "WHERE chunk_id IN (SELECT id FROM public.policy_chunks WHERE document_id = $1::uuid)",
                str(doc1_id),
            )
        finally:
            await conn.close()

        orig_embed = model_gateway.embed_texts

        async def mutate_doc_during_embed(*args: Any, **kwargs: Any) -> Any:
            mut_conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await mut_conn.execute(
                    "UPDATE public.policy_documents SET updated_at = $1 WHERE id = $2::uuid",
                    datetime.now(UTC) + timedelta(minutes=5),
                    str(doc1_id),
                )
            finally:
                await mut_conn.close()
            return await orig_embed(*args, **kwargs)

        with (
            patch.object(model_gateway, "embed_texts", side_effect=mutate_doc_during_embed),
            pytest.raises(ReindexConflictError, match=r"changed concurrently"),
        ):
            await PolicyIngestionService.reindex_document_atomic(t_id, doc1_id)

        # 3. Advisory lock contention from another session -> ReindexConflictError & CLI skipped_contended
        lock_key = compute_reindex_advisory_lock_key(t_id, doc2_id)
        async with AsyncSessionLocal() as lock_holder:
            await set_tenant_context(lock_holder, acme.tenant_id)
            got_lock = bool(
                (
                    await lock_holder.execute(
                        text("SELECT pg_try_advisory_xact_lock(:k)"),
                        {"k": lock_key},
                    )
                ).scalar()
            )
            assert got_lock is True

            with pytest.raises(ReindexConflictError, match=r"Advisory lock contended"):
                await PolicyIngestionService.reindex_document_atomic(t_id, doc2_id)

            contended_cli = await reindex_tenant_stale_documents(
                tenant_id=t_id,
                dry_run=False,
                remaining_limit=10,
            )
            assert contended_cli["skipped_contended"] >= 1
            assert contended_cli["failed"] == 0
            await lock_holder.rollback()

        # 4. --limit=1 reindexes at most 1 stale document
        limited_stats = await reindex_tenant_stale_documents(
            tenant_id=t_id,
            dry_run=False,
            remaining_limit=1,
        )
        assert limited_stats["reindexed"] == 1

        # Cleanup remaining stale doc via CLI
        final_stats = await reindex_tenant_stale_documents(
            tenant_id=t_id,
            dry_run=False,
        )
        assert final_stats["failed"] == 0
        async with AsyncSessionLocal() as session:
            stale_rem = await PolicyIngestionService.find_stale_documents(session, t_id)
            assert doc1_id not in stale_rem
            assert doc2_id not in stale_rem
            row = (
                await session.execute(select(PolicyChunk).where(PolicyChunk.document_id == doc1_id))
            ).scalar_one()
            assert row.metadata_json.get("chunker_version") == CHUNKER_VERSION
    finally:
        for key in stored_keys:
            StorageHelper.delete_local_file(tenant_id=t_id, storage_key=key)
        if created_doc_ids:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE id = ANY($1::uuid[]);",
                    created_doc_ids,
                )
            finally:
                await conn.close()
