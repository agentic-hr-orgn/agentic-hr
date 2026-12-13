"""
Paired Regression & Adversarial Tests for Ingestion Transaction Boundaries,
Off-Loop Parsing/Chunking, Embedding Splitting, and Non-Retryable Temporal Mapping
(P2-32, P2-39).
"""

from __future__ import annotations

import io
import threading
import uuid
import zipfile
from typing import Any
from unittest.mock import patch

import asyncpg
import docx
import pytest
from sqlalchemy import func, select
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.core.config import settings
from app.core.model_gateway import model_gateway
from app.db.session import AsyncSessionLocal
from app.models.policy_chunk import PolicyChunk
from app.models.policy_chunk_embedding import PolicyChunkEmbedding
from app.models.policy_document import PolicyDocument
from app.models.tenant import set_tenant_context
from app.services import policy_ingestion_service, policy_parse_runner
from app.services.policy_chunker import ChunkSizeError
from app.services.policy_ingestion_service import PolicyIngestionService
from app.services.policy_parser import LayeredPolicyParser
from app.services.storage_helper import StorageHelper
from app.workflows import (
    PolicyIngestionWorkflow,
    chunk_policy_document_activity,
    embed_policy_chunks_activity,
    finalize_policy_ingestion_activity,
    mark_policy_ingestion_failed_activity,
    parse_policy_document_activity,
)
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


def _build_docx_bomb_bytes(uncompressed_mb: int = 120) -> bytes:
    base_buf = io.BytesIO()
    d = docx.Document()
    d.add_paragraph("Acme Tech policy body")
    d.save(base_buf)
    base_buf.seek(0)

    out_buf = io.BytesIO()
    one_mb_zeros = b"\x00" * (1024 * 1024)
    with (
        zipfile.ZipFile(base_buf, "r") as src,
        zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst,
    ):
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        with dst.open("word/bomb.bin", "w") as handle:
            for _ in range(uncompressed_mb):
                handle.write(one_mb_zeros)
    return out_buf.getvalue()


@pytest.mark.asyncio
async def test_01_parse_and_store_pages_splits_transactions_and_runs_off_loop(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies:
    - Phase 1 commits `ingestion_status='processing'` to PostgreSQL (visible from an independent
      connection) BEFORE `StorageHelper.read_file` runs.
    - Zero dirty/new/deleted ORM objects exist on `session` during storage read and parse.
    - In inline mode, parsing runs off the asyncio event-loop thread (`parse_tid != loop_tid`).
    - Step 1 retry while `ingestion_status='processing'` is idempotent.
    """
    acme = isolation_context.company_a
    t_id = uuid.UUID(acme.tenant_id)
    created_doc_ids: list[str] = []
    stored_keys: list[str] = []

    try:
        txt_bytes = (
            b"Section 1: Leave Policy\n"
            b"1.1 Full-time employees receive 20 annual leave days each calendar year.\n"
        )
        stored = await StorageHelper.store_file(
            tenant_id=t_id,
            category="policies",
            file_name="boundary_check.txt",
            content=txt_bytes,
            mime_type="text/plain",
            storage_provider="local",
        )
        stored_keys.append(stored.storage_key)

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            doc = PolicyDocument(
                tenant_id=t_id,
                title=f"Boundary Check {uuid.uuid4().hex[:6]}",
                doc_type="company_policy",
                visibility="all",
                version=1,
                file_name="boundary_check.txt",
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
            created_doc_ids.append(str(doc_id))

        loop_tid = threading.get_ident()
        parse_tids: list[int] = []
        observed_status_during_read: list[str | None] = []
        dirty_counts_during_io: list[tuple[int, int, int]] = []

        orig_read = StorageHelper.read_file
        orig_parse = LayeredPolicyParser.parse
        orig_isolated = policy_parse_runner.parse_policy_bytes_isolated

        monkeypatch.setattr(settings, "POLICY_PARSE_ISOLATION", "inline")

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)

            async def spy_read(*args: Any, **kwargs: Any) -> bytes:
                dirty_counts_during_io.append(
                    (len(session.new), len(session.dirty), len(session.deleted))
                )
                conn = await asyncpg.connect(MIGRATION_DB_URL)
                try:
                    status_val = await conn.fetchval(
                        "SELECT ingestion_status FROM public.policy_documents WHERE id = $1::uuid",
                        str(doc_id),
                    )
                    observed_status_during_read.append(status_val)
                finally:
                    await conn.close()
                return await orig_read(*args, **kwargs)

            async def spy_isolated(*args: Any, **kwargs: Any) -> Any:
                dirty_counts_during_io.append(
                    (len(session.new), len(session.dirty), len(session.deleted))
                )
                return await orig_isolated(*args, **kwargs)

            def spy_parse(self: LayeredPolicyParser, *args: Any, **kwargs: Any) -> Any:
                parse_tids.append(threading.get_ident())
                return orig_parse(self, *args, **kwargs)

            with (
                patch.object(StorageHelper, "read_file", side_effect=spy_read),
                patch.object(
                    policy_ingestion_service,
                    "parse_policy_bytes_isolated",
                    side_effect=spy_isolated,
                ),
                patch.object(LayeredPolicyParser, "parse", autospec=True, side_effect=spy_parse),
            ):
                step1 = await PolicyIngestionService.parse_and_store_pages(
                    session,
                    tenant_id=t_id,
                    document_id=doc_id,
                )
                assert step1["progress_pct"] == 30

                # Retry while ingestion_status='processing' must remain idempotent
                step1_retry = await PolicyIngestionService.parse_and_store_pages(
                    session,
                    tenant_id=t_id,
                    document_id=doc_id,
                )
                assert step1_retry["page_count"] == 1

        assert observed_status_during_read[0] == "processing"
        assert all(counts == (0, 0, 0) for counts in dirty_counts_during_io)
        assert len(parse_tids) == 2
        assert all(tid != loop_tid for tid in parse_tids)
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
async def test_02_embed_chunks_splits_tx_preserves_rows_on_failure_and_enforces_token_budget(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies P2-39:
    - Zero uncommitted DELETEs or dirty ORM state are held during `model_gateway.embed_texts`.
    - When `model_gateway.embed_texts` fails, prior `PolicyChunkEmbedding` rows remain intact.
    - Oversized embedding input (> `EMBEDDING_MAX_INPUT_TOKENS`) raises `ChunkSizeError`.
    """
    acme = isolation_context.company_a
    t_id = uuid.UUID(acme.tenant_id)
    created_doc_ids: list[str] = []
    stored_keys: list[str] = []

    try:
        txt_bytes = (
            b"Section 1: Leave Policy\n"
            b"1.1 Employees receive twenty annual leave days and ten sick leave days.\n"
        )
        stored = await StorageHelper.store_file(
            tenant_id=t_id,
            category="policies",
            file_name="embed_split.txt",
            content=txt_bytes,
            mime_type="text/plain",
            storage_provider="local",
        )
        stored_keys.append(stored.storage_key)

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            doc = PolicyDocument(
                tenant_id=t_id,
                title=f"Embed Split {uuid.uuid4().hex[:6]}",
                doc_type="company_policy",
                visibility="all",
                version=1,
                file_name="embed_split.txt",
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
            created_doc_ids.append(str(doc_id))

            await PolicyIngestionService.parse_and_store_pages(
                session, tenant_id=t_id, document_id=doc_id
            )
            await PolicyIngestionService.chunk_and_index_lexical(
                session, tenant_id=t_id, document_id=doc_id
            )
            await PolicyIngestionService.embed_chunks_idempotent(
                session, tenant_id=t_id, document_id=doc_id
            )

            chunk = (
                await session.execute(
                    select(PolicyChunk).where(
                        PolicyChunk.tenant_id == t_id,
                        PolicyChunk.document_id == doc_id,
                    )
                )
            ).scalar_one()
            chunk_id = chunk.id

            # Change chunk content_hash so embed_chunks_idempotent needs to replace its embedding
            chunk.content_hash = "e" * 64
            await session.commit()

        # 1. Fail inside embed_texts -> pre-existing PolicyChunkEmbedding row MUST stay intact
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)

            async def failing_embed(*args: Any, **kwargs: Any) -> Any:
                assert len(session.new) == 0
                assert len(session.dirty) == 0
                assert len(session.deleted) == 0
                same_tx_cnt = (
                    await session.execute(
                        select(func.count(PolicyChunkEmbedding.id)).where(
                            PolicyChunkEmbedding.chunk_id == chunk_id
                        )
                    )
                ).scalar()
                assert same_tx_cnt == 1
                raise RuntimeError("Simulated embedding provider outage")

            with (
                patch.object(model_gateway, "embed_texts", side_effect=failing_embed),
                pytest.raises(RuntimeError, match="Simulated embedding provider outage"),
            ):
                await PolicyIngestionService.embed_chunks_idempotent(
                    session, tenant_id=t_id, document_id=doc_id
                )

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            surviving_cnt = await conn.fetchval(
                "SELECT COUNT(*) FROM public.policy_chunk_embeddings WHERE chunk_id = $1::uuid",
                str(chunk_id),
            )
            assert surviving_cnt == 1
        finally:
            await conn.close()

        # 2. Oversized embedding input (> EMBEDDING_MAX_INPUT_TOKENS) raises ChunkSizeError
        monkeypatch.setattr(settings, "EMBEDDING_MAX_INPUT_TOKENS", 5)
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            with pytest.raises(ChunkSizeError, match=r"exceeds token budget"):
                await PolicyIngestionService.embed_chunks_idempotent(
                    session, tenant_id=t_id, document_id=doc_id
                )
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
async def test_03_temporal_parse_error_is_non_retryable_and_marks_document_failed(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Verifies Temporal `PolicyIngestionWorkflow`:
    - `PARSE_*` errors map to `ApplicationError(..., non_retryable=True)` (executed ONCE, not 3x).
    - Workflow invokes `mark_policy_ingestion_failed_activity` with concise `PARSE_LIMIT_EXCEEDED`
      cause (never generic `'Activity task failed'`).
    """
    acme = isolation_context.company_a
    t_id = uuid.UUID(acme.tenant_id)
    created_doc_ids: list[str] = []
    stored_keys: list[str] = []
    suffix = uuid.uuid4().hex[:8]

    try:
        bomb_bytes = _build_docx_bomb_bytes(120)
        stored = await StorageHelper.store_file(
            tenant_id=t_id,
            category="policies",
            file_name=f"bomb_{suffix}.docx",
            content=bomb_bytes,
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            storage_provider="local",
        )
        stored_keys.append(stored.storage_key)

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            doc = PolicyDocument(
                tenant_id=t_id,
                title=f"Temporal NonRetryable {suffix}",
                doc_type="company_policy",
                visibility="all",
                version=1,
                file_name=f"bomb_{suffix}.docx",
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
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
            created_doc_ids.append(str(doc_id))

        parse_attempts = 0
        orig_isolated = policy_ingestion_service.parse_policy_bytes_isolated

        async def counting_isolated(*args: Any, **kwargs: Any) -> Any:
            nonlocal parse_attempts
            parse_attempts += 1
            return await orig_isolated(*args, **kwargs)

        task_queue = f"test-s3-nonretryable-{suffix}"
        with patch.object(
            policy_ingestion_service,
            "parse_policy_bytes_isolated",
            side_effect=counting_isolated,
        ):
            async with (
                await WorkflowEnvironment.start_time_skipping() as env,
                Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[PolicyIngestionWorkflow],
                    activities=[
                        parse_policy_document_activity,
                        chunk_policy_document_activity,
                        embed_policy_chunks_activity,
                        finalize_policy_ingestion_activity,
                        mark_policy_ingestion_failed_activity,
                    ],
                ),
            ):
                wf_result = await env.client.execute_workflow(
                    PolicyIngestionWorkflow.run,
                    args=[str(t_id), str(doc_id)],
                    id=f"policy-nonretry-{doc_id}",
                    task_queue=task_queue,
                )

        assert parse_attempts == 1
        assert wf_result["ingestion_status"] == "failed"
        assert "PARSE_LIMIT_EXCEEDED" in wf_result["error_message"]
        assert "Activity task failed" not in wf_result["error_message"]

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            refreshed = (
                await session.execute(select(PolicyDocument).where(PolicyDocument.id == doc_id))
            ).scalar_one()
            assert refreshed.ingestion_status == "failed"
            assert refreshed.error_message is not None
            assert "PARSE_LIMIT_EXCEEDED" in refreshed.error_message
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
