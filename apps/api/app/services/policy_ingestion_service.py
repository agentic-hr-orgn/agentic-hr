"""
Idempotent 4-Step Policy Ingestion Service for Agentic HR Core (Stage 5 Prompt 3, ADR 008).

Executes:
1. `parse_and_store_pages`: Reads stored file bytes via `StorageHelper`, runs `LayeredPolicyParser`,
   persists `policy_document_pages`, sets `progress_pct=30, progress_stage="parsed"`.
2. `chunk_and_index_lexical`: Runs `chunk_policy_document`, diff-preserves unchanged
   `(chunk_index, content_hash)` `PolicyChunk` rows (so same-document re-runs keep their
   existing embeddings), populates PostgreSQL `to_tsvector('simple', normalized_text)`,
   sets `progress_pct=60, progress_stage="chunked"`.
3. `embed_chunks_idempotent`: Reuses existing embeddings by `(tenant_id, model, dim, content_hash)`
   across retries and prior policy versions (v1 -> v2), calling `ModelGateway.embed_texts`
   (`task_type="RETRIEVAL_DOCUMENT"`) ONLY for unseen chunk hashes. Sets `progress_pct=90,
   progress_stage="embedded"`.
4. `finalize_ingestion`: Transitions `processing -> needs_review` if any page requires OCR or
   failed extraction, else `processing -> indexed` (`progress_pct=100`).
   NEVER sets `lifecycle_status="active"` (`lifecycle_status` stays `"draft"` until Stage 2
   `policy.publish` approval completes).
"""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import delete, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.model_gateway import model_gateway
from app.db.session import AsyncSessionLocal
from app.models.policy_chunk import PolicyChunk
from app.models.policy_chunk_embedding import PolicyChunkEmbedding
from app.models.policy_document import PolicyDocument
from app.models.policy_document_page import PolicyDocumentPage
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.services.audit_service import write_audit
from app.services.policy_chunker import (
    CHUNKER_VERSION,
    DEFAULT_MAX_TOKENS,
    ChunkSizeError,
    PolicyChunkDraft,
    chunk_policy_document,
    estimate_embedding_input_tokens,
    estimate_token_count,
)
from app.services.policy_lifecycle import (
    PolicyIngestionStatus,
    PolicyLifecycleStatus,
    assert_ingestion_transition,
)
from app.services.policy_parse_runner import parse_policy_bytes_isolated
from app.services.policy_parser import (
    ExtractionStatus,
    ParsedPolicyDocument,
    ParsedPolicyPage,
)
from app.services.storage_helper import StorageHelper
from app.services.text_normalizer import detect_prompt_injection_signals


class PolicyDocumentNotFoundError(ValueError):
    """Raised when a target `policy_documents` record does not exist in the active tenant."""


class ReindexConflictError(RuntimeError):
    """Raised when a concurrent update or advisory lock blocks atomic policy re-indexing."""


@dataclass(frozen=True)
class PendingChunkTarget:
    """Target `PolicyChunk` awaiting an embedding row in `persist_chunk_embeddings`."""

    chunk_id: UUID
    chunk_index: int
    content_hash: str
    section_path: str
    text: str
    embedding_input: str


@dataclass(frozen=True)
class PendingEmbeddingItem:
    """Unique unseen `(content_hash, embedding_input)` pair requiring an embedding API call."""

    content_hash: str
    section_path: str
    text: str
    embedding_input: str


@dataclass(frozen=True)
class ChunkEmbeddingPlan:
    """Read-only embedding execution plan produced before calling `ModelGateway.embed_texts`."""

    tenant_id: UUID
    document_id: UUID
    model: str
    dim: int
    total_chunks: int
    already_embedded: int
    stale_embedding_ids: tuple[UUID, ...]
    targets: tuple[PendingChunkTarget, ...]
    cached_vectors_by_hash: dict[str, list[float]]
    pending_items: tuple[PendingEmbeddingItem, ...]


def _coerce_page_language(value: str) -> Literal["en", "ur", "mixed"]:
    if value == "en":
        return "en"
    if value == "ur":
        return "ur"
    return "mixed"


def _coerce_extraction_status(value: str) -> ExtractionStatus:
    if value == "ok":
        return "ok"
    if value == "needs_ocr":
        return "needs_ocr"
    return "failed"


def _sanitize_ingestion_error(exc: BaseException | str, *, max_len: int = 300) -> str:
    raw = str(exc) if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    ascii_clean = "".join(ch if (32 <= ord(ch) < 127) else " " for ch in raw)
    collapsed = " ".join(ascii_clean.split())
    return (collapsed or "Policy ingestion failed.")[:max_len]


def compute_reindex_advisory_lock_key(tenant_id: UUID | str, document_id: UUID | str) -> int:
    """Derives a deterministic signed 64-bit integer advisory lock key per `(tenant_id, document_id)`."""
    digest = hashlib.sha256(f"policy_reindex:{tenant_id}:{document_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _validate_embedding_token_budget(
    *,
    section_path: str,
    text_body: str,
    embedding_input: str,
    chunk_index: int,
    max_tokens: int,
) -> None:
    draft = PolicyChunkDraft(
        chunk_index=chunk_index,
        section_path=section_path,
        page_start=1,
        page_end=1,
        page_range="1",
        text=text_body,
        normalized_text="",
        content_hash="",
        token_count=0,
        language="en",
        has_injection_flag=False,
    )
    est_tokens = max(
        estimate_embedding_input_tokens(draft),
        estimate_token_count(embedding_input),
    )
    if est_tokens > max_tokens:
        raise ChunkSizeError(
            f"Chunk {chunk_index} embedding input exceeds token budget ({est_tokens} > {max_tokens})."
        )


class PolicyIngestionService:
    """Tenant-scoped, idempotent 4-step policy ingestion pipeline."""

    @staticmethod
    async def _load_document(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        document_id: UUID,
    ) -> PolicyDocument:
        await set_tenant_context(session, str(tenant_id))
        doc = (
            await session.execute(
                select(PolicyDocument).where(
                    PolicyDocument.tenant_id == tenant_id,
                    PolicyDocument.id == document_id,
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            raise PolicyDocumentNotFoundError(
                f"PolicyDocument '{document_id}' not found for tenant '{tenant_id}'."
            )
        return doc

    @classmethod
    async def parse_and_store_pages(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
    ) -> dict[str, Any]:
        """
        Step 1 (3-Phase I/O Isolation):
        1. Short tx: validate/transition `ingestion_status -> 'processing'`, snapshot storage
           metadata, and commit via `commit_and_reset_tenant`.
        2. Off-tx: read verified bytes via `StorageHelper` and parse via bounded isolated
           `parse_policy_bytes_isolated` (zero uncommitted domain writes held).
        3. Short tx: replace `policy_document_pages`, update metadata, and commit.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))

        # Phase 1: Short metadata & status transition transaction
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)
        curr = doc.ingestion_status
        if curr == PolicyIngestionStatus.PROCESSING.value:
            # Idempotent retry of Step 1 when Temporal retries Activity 1
            pass
        elif curr == PolicyIngestionStatus.QUEUED.value:
            doc.ingestion_status = assert_ingestion_transition(
                curr,
                PolicyIngestionStatus.PROCESSING.value,
            )
        else:
            # indexed, needs_review, or failed -> queued -> processing
            queued_state = assert_ingestion_transition(curr, PolicyIngestionStatus.QUEUED.value)
            doc.ingestion_status = assert_ingestion_transition(
                queued_state,
                PolicyIngestionStatus.PROCESSING.value,
            )

        storage_provider = doc.storage_provider
        storage_key = doc.storage_key
        content_sha256 = doc.content_sha256
        is_encrypted = doc.storage_encryption == "app_aes256gcm"
        file_name = doc.file_name
        mime_type = doc.mime_type

        doc.progress_pct = 10
        doc.progress_stage = "parsing"
        doc.error_message = None
        await commit_and_reset_tenant(session, t_id)

        # Phase 2: Storage read & isolated subprocess parse (zero uncommitted domain writes)
        raw_bytes = await StorageHelper.read_file(
            tenant_id=t_id,
            storage_provider=storage_provider,
            storage_key=storage_key,
            session=session,
            expected_sha256=content_sha256,
            encrypted=is_encrypted,
            document_id=d_id,
            encryption_entity_type="policy_document",
        )

        parsed = await parse_policy_bytes_isolated(
            raw_bytes,
            file_name=file_name,
            mime_type=mime_type,
        )

        # Phase 3: Short page replacement transaction
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)
        await session.execute(
            delete(PolicyDocumentPage).where(
                PolicyDocumentPage.tenant_id == t_id,
                PolicyDocumentPage.document_id == d_id,
            )
        )
        await session.flush()

        for page in parsed.pages:
            session.add(
                PolicyDocumentPage(
                    tenant_id=t_id,
                    document_id=d_id,
                    page_number=page.page_number,
                    raw_text=page.raw_text,
                    cleaned_text=page.cleaned_text,
                    language=page.language,
                    quality_score=page.quality_score,
                    needs_ocr=page.needs_ocr,
                    ocr_applied=page.ocr_applied,
                    extraction_status=page.extraction_status,
                    error_message=page.error_message,
                    metadata_json=page.metadata_json,
                )
            )

        doc.page_count = parsed.page_count
        doc.low_confidence_pages = parsed.low_confidence_pages
        doc.has_prompt_injection_warning = parsed.has_prompt_injection_warning
        doc.progress_pct = 30
        doc.progress_stage = "parsed"
        await commit_and_reset_tenant(session, t_id)

        return {
            "document_id": str(d_id),
            "page_count": parsed.page_count,
            "low_confidence_count": len(parsed.low_confidence_pages),
            "has_prompt_injection_warning": parsed.has_prompt_injection_warning,
            "progress_pct": 30,
            "progress_stage": "parsed",
        }

    @classmethod
    async def chunk_and_index_lexical(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
    ) -> dict[str, Any]:
        """
        Step 2: Loads `policy_document_pages` into plain DTOs, runs `chunk_policy_document`
        off the asyncio event-loop thread via `asyncio.to_thread`, diff-preserves unchanged
        `(chunk_index, content_hash)` rows, updates `tsv`, and sets `progress_pct=60`.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)
        doc_title = doc.title

        db_pages = (
            (
                await session.execute(
                    select(PolicyDocumentPage)
                    .where(
                        PolicyDocumentPage.tenant_id == t_id,
                        PolicyDocumentPage.document_id == d_id,
                    )
                    .order_by(PolicyDocumentPage.page_number.asc())
                )
            )
            .scalars()
            .all()
        )

        parsed_doc = ParsedPolicyDocument(
            file_name=doc.file_name,
            mime_type=doc.mime_type,
            page_count=len(db_pages),
            pages=[
                ParsedPolicyPage(
                    page_number=p.page_number,
                    raw_text=p.raw_text,
                    cleaned_text=p.cleaned_text,
                    language=_coerce_page_language(p.language),
                    quality_score=p.quality_score,
                    needs_ocr=p.needs_ocr,
                    ocr_applied=p.ocr_applied,
                    extraction_status=_coerce_extraction_status(p.extraction_status),
                    error_message=p.error_message,
                    metadata_json=dict(p.metadata_json or {}),
                )
                for p in db_pages
            ],
            low_confidence_pages=list(doc.low_confidence_pages or []),
            has_prompt_injection_warning=doc.has_prompt_injection_warning,
        )
        await commit_and_reset_tenant(session, t_id)

        drafts = await asyncio.to_thread(
            chunk_policy_document,
            parsed_doc,
            document_title=doc_title,
        )

        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)
        existing_chunks = (
            (
                await session.execute(
                    select(PolicyChunk)
                    .where(
                        PolicyChunk.tenant_id == t_id,
                        PolicyChunk.document_id == d_id,
                    )
                    .order_by(PolicyChunk.chunk_index.asc())
                )
            )
            .scalars()
            .all()
        )
        existing_by_idx = {c.chunk_index: c for c in existing_chunks}

        preserved_count = 0
        upserted_count = 0

        for draft in drafts:
            prev = existing_by_idx.get(draft.chunk_index)
            tsv_expr = func.to_tsvector("simple", draft.normalized_text)
            if prev is not None and prev.content_hash == draft.content_hash:
                # Preserve existing chunk ID and its linked PolicyChunkEmbedding rows
                prev.version = doc.version
                prev.section_path = draft.section_path
                prev.page_start = draft.page_start
                prev.page_end = draft.page_end
                prev.page_range = draft.page_range
                prev.text = draft.text
                prev.normalized_text = draft.normalized_text
                prev.token_count = draft.token_count
                prev.language = draft.language
                prev.visibility = doc.visibility
                prev.tsv = tsv_expr
                prev.has_injection_flag = draft.has_injection_flag
                prev.metadata_json = draft.metadata_json
                preserved_count += 1
            elif prev is not None:
                # Content changed at this chunk_index: remove stale embeddings for this chunk_id
                await session.execute(
                    delete(PolicyChunkEmbedding).where(
                        PolicyChunkEmbedding.tenant_id == t_id,
                        PolicyChunkEmbedding.chunk_id == prev.id,
                    )
                )
                prev.version = doc.version
                prev.section_path = draft.section_path
                prev.page_start = draft.page_start
                prev.page_end = draft.page_end
                prev.page_range = draft.page_range
                prev.text = draft.text
                prev.normalized_text = draft.normalized_text
                prev.content_hash = draft.content_hash
                prev.token_count = draft.token_count
                prev.language = draft.language
                prev.visibility = doc.visibility
                prev.tsv = tsv_expr
                prev.has_injection_flag = draft.has_injection_flag
                prev.metadata_json = draft.metadata_json
                upserted_count += 1
            else:
                session.add(
                    PolicyChunk(
                        tenant_id=t_id,
                        document_id=d_id,
                        version=doc.version,
                        chunk_index=draft.chunk_index,
                        section_path=draft.section_path,
                        page_start=draft.page_start,
                        page_end=draft.page_end,
                        page_range=draft.page_range,
                        text=draft.text,
                        normalized_text=draft.normalized_text,
                        content_hash=draft.content_hash,
                        token_count=draft.token_count,
                        language=draft.language,
                        visibility=doc.visibility,
                        tsv=tsv_expr,
                        has_injection_flag=draft.has_injection_flag,
                        metadata_json=draft.metadata_json,
                    )
                )
                upserted_count += 1

        # Remove any trailing chunks if the document shrank
        if len(existing_chunks) > len(drafts):
            await session.execute(
                delete(PolicyChunk).where(
                    PolicyChunk.tenant_id == t_id,
                    PolicyChunk.document_id == d_id,
                    PolicyChunk.chunk_index >= len(drafts),
                )
            )

        if any(d.has_injection_flag for d in drafts):
            doc.has_prompt_injection_warning = True

        doc.progress_pct = 60
        doc.progress_stage = "chunked"
        await commit_and_reset_tenant(session, t_id)

        return {
            "document_id": str(d_id),
            "chunk_count": len(drafts),
            "preserved_chunks": preserved_count,
            "upserted_chunks": upserted_count,
            "progress_pct": 60,
            "progress_stage": "chunked",
        }

    @classmethod
    async def plan_chunk_embeddings(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
        model: str | None = None,
        dim: int | None = None,
    ) -> ChunkEmbeddingPlan:
        """
        Phase 3A (Strictly Read-Only): Loads chunks, existing embeddings, and reusable tenant
        cached vectors by `content_hash`. Performs zero `DELETE`/`UPDATE`/`INSERT` operations.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        await cls._load_document(session, tenant_id=t_id, document_id=d_id)

        target_model = model_gateway.resolve_embedding_model(model)
        target_dim = int(dim or settings.EMBEDDING_DIM or 768)

        chunks = (
            (
                await session.execute(
                    select(PolicyChunk)
                    .where(
                        PolicyChunk.tenant_id == t_id,
                        PolicyChunk.document_id == d_id,
                    )
                    .order_by(PolicyChunk.chunk_index.asc())
                )
            )
            .scalars()
            .all()
        )

        if not chunks:
            return ChunkEmbeddingPlan(
                tenant_id=t_id,
                document_id=d_id,
                model=target_model,
                dim=target_dim,
                total_chunks=0,
                already_embedded=0,
                stale_embedding_ids=(),
                targets=(),
                cached_vectors_by_hash={},
                pending_items=(),
            )

        chunk_ids = [c.id for c in chunks]
        existing_for_doc = (
            (
                await session.execute(
                    select(PolicyChunkEmbedding).where(
                        PolicyChunkEmbedding.tenant_id == t_id,
                        PolicyChunkEmbedding.chunk_id.in_(chunk_ids),
                        PolicyChunkEmbedding.model == target_model,
                        PolicyChunkEmbedding.dim == target_dim,
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_by_chunk_id = {e.chunk_id: e for e in existing_for_doc}

        already_embedded = 0
        stale_embedding_ids: list[UUID] = []
        targets: list[PendingChunkTarget] = []

        for ch in chunks:
            curr_emb = existing_by_chunk_id.get(ch.id)
            if curr_emb is not None and curr_emb.content_hash == ch.content_hash:
                already_embedded += 1
            else:
                if curr_emb is not None:
                    stale_embedding_ids.append(curr_emb.id)
                emb_input = f"{ch.section_path}\n{ch.text}" if ch.section_path else ch.text
                targets.append(
                    PendingChunkTarget(
                        chunk_id=ch.id,
                        chunk_index=ch.chunk_index,
                        content_hash=ch.content_hash,
                        section_path=ch.section_path,
                        text=ch.text,
                        embedding_input=emb_input,
                    )
                )

        cached_vec_by_hash: dict[str, list[float]] = {}
        pending_items: list[PendingEmbeddingItem] = []

        if targets:
            needed_hashes = list({t.content_hash for t in targets})
            cached_rows = (
                (
                    await session.execute(
                        select(PolicyChunkEmbedding).where(
                            PolicyChunkEmbedding.tenant_id == t_id,
                            PolicyChunkEmbedding.model == target_model,
                            PolicyChunkEmbedding.dim == target_dim,
                            PolicyChunkEmbedding.content_hash.in_(needed_hashes),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in cached_rows:
                if row.content_hash not in cached_vec_by_hash:
                    cached_vec_by_hash[row.content_hash] = list(row.embedding)

            seen_unseen_set: set[str] = set()
            for target in targets:
                if (
                    target.content_hash not in cached_vec_by_hash
                    and target.content_hash not in seen_unseen_set
                ):
                    seen_unseen_set.add(target.content_hash)
                    pending_items.append(
                        PendingEmbeddingItem(
                            content_hash=target.content_hash,
                            section_path=target.section_path,
                            text=target.text,
                            embedding_input=target.embedding_input,
                        )
                    )

        return ChunkEmbeddingPlan(
            tenant_id=t_id,
            document_id=d_id,
            model=target_model,
            dim=target_dim,
            total_chunks=len(chunks),
            already_embedded=already_embedded,
            stale_embedding_ids=tuple(stale_embedding_ids),
            targets=tuple(targets),
            cached_vectors_by_hash=cached_vec_by_hash,
            pending_items=tuple(pending_items),
        )

    @staticmethod
    async def compute_embeddings(
        plan: ChunkEmbeddingPlan,
        *,
        batch_size: int | None = None,
    ) -> dict[str, list[float]]:
        """
        Phase 3B (Zero DB Session): Validates embedding input token budgets (raising
        `ChunkSizeError` rather than silently truncating) and batches unseen chunk texts
        to `ModelGateway.embed_texts`.
        """
        if not plan.pending_items:
            return {}

        max_tokens = int(settings.EMBEDDING_MAX_INPUT_TOKENS or 2000)
        for idx, item in enumerate(plan.pending_items):
            _validate_embedding_token_budget(
                section_path=item.section_path,
                text_body=item.text,
                embedding_input=item.embedding_input,
                chunk_index=idx,
                max_tokens=max_tokens,
            )

        effective_batch = max(1, int(batch_size or settings.EMBEDDING_BATCH_SIZE or 32))
        computed: dict[str, list[float]] = {}
        items = list(plan.pending_items)
        for start in range(0, len(items), effective_batch):
            slice_items = items[start : start + effective_batch]
            batch_res = await model_gateway.embed_texts(
                [item.embedding_input for item in slice_items],
                task_type="RETRIEVAL_DOCUMENT",
                tenant_id=str(plan.tenant_id),
                model=plan.model,
                dim=plan.dim,
            )
            for item, vec in zip(slice_items, batch_res.embeddings, strict=True):
                computed[item.content_hash] = vec

        return computed

    @classmethod
    async def persist_chunk_embeddings(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
        plan: ChunkEmbeddingPlan,
        computed_vectors: dict[str, list[float]],
    ) -> dict[str, Any]:
        """
        Phase 3C (One Short Write Tx): Atomically deletes stale `PolicyChunkEmbedding`
        rows and inserts reused + newly computed vectors, setting `progress_pct=90`.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)

        if plan.total_chunks == 0:
            doc.progress_pct = 90
            doc.progress_stage = "embedded"
            await session.flush()
            return {
                "document_id": str(d_id),
                "total_chunks": 0,
                "already_embedded": 0,
                "reused_from_cache": 0,
                "newly_embedded": 0,
                "model": plan.model,
                "dim": plan.dim,
                "progress_pct": doc.progress_pct,
                "progress_stage": doc.progress_stage,
            }

        target_chunk_ids = [t.chunk_id for t in plan.targets]
        if plan.stale_embedding_ids:
            await session.execute(
                delete(PolicyChunkEmbedding).where(
                    PolicyChunkEmbedding.tenant_id == t_id,
                    PolicyChunkEmbedding.id.in_(list(plan.stale_embedding_ids)),
                )
            )
        if target_chunk_ids:
            await session.execute(
                delete(PolicyChunkEmbedding).where(
                    PolicyChunkEmbedding.tenant_id == t_id,
                    PolicyChunkEmbedding.chunk_id.in_(target_chunk_ids),
                    PolicyChunkEmbedding.model == plan.model,
                    PolicyChunkEmbedding.dim == plan.dim,
                )
            )
            await session.flush()

        reused_from_cache = 0
        newly_embedded = 0
        for target in plan.targets:
            if target.content_hash in plan.cached_vectors_by_hash:
                vec = plan.cached_vectors_by_hash[target.content_hash]
                reused_from_cache += 1
            else:
                vec = computed_vectors[target.content_hash]
                newly_embedded += 1

            session.add(
                PolicyChunkEmbedding(
                    tenant_id=t_id,
                    chunk_id=target.chunk_id,
                    content_hash=target.content_hash,
                    model=plan.model,
                    dim=plan.dim,
                    embedding=vec,
                )
            )

        doc.progress_pct = 90
        doc.progress_stage = "embedded"
        await session.flush()

        return {
            "document_id": str(d_id),
            "total_chunks": plan.total_chunks,
            "already_embedded": plan.already_embedded,
            "reused_from_cache": reused_from_cache,
            "newly_embedded": newly_embedded,
            "model": plan.model,
            "dim": plan.dim,
            "progress_pct": doc.progress_pct,
            "progress_stage": doc.progress_stage,
        }

    @classmethod
    async def embed_chunks_idempotent(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
        model: str | None = None,
        dim: int | None = None,
    ) -> dict[str, Any]:
        """
        Step 3: 3-phase idempotent embedding pipeline (`plan -> commit -> compute -> persist -> commit`)
        ensuring zero uncommitted DB deletes or open write locks during `ModelGateway.embed_texts`.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))

        plan = await cls.plan_chunk_embeddings(
            session,
            tenant_id=t_id,
            document_id=d_id,
            model=model,
            dim=dim,
        )
        await commit_and_reset_tenant(session, t_id)

        computed = await cls.compute_embeddings(plan)

        summary = await cls.persist_chunk_embeddings(
            session,
            tenant_id=t_id,
            document_id=d_id,
            plan=plan,
            computed_vectors=computed,
        )
        await commit_and_reset_tenant(session, t_id)
        return summary

    @classmethod
    async def find_stale_documents(
        cls,
        session: AsyncSession,
        tenant_id: UUID | str,
    ) -> list[UUID]:
        """
        Returns IDs of non-archived `indexed` or `needs_review` `PolicyDocument` rows in
        `tenant_id` whose chunks either lack `chunker_version == CHUNKER_VERSION` or exceed
        `DEFAULT_MAX_TOKENS`.
        """
        t_id = UUID(str(tenant_id))
        await set_tenant_context(session, str(t_id))

        stale_chunk_exists = exists(
            select(PolicyChunk.id).where(
                PolicyChunk.tenant_id == t_id,
                PolicyChunk.document_id == PolicyDocument.id,
                or_(
                    PolicyChunk.metadata_json["chunker_version"].astext.is_distinct_from(
                        str(CHUNKER_VERSION)
                    ),
                    PolicyChunk.token_count > DEFAULT_MAX_TOKENS,
                ),
            )
        )
        stmt = (
            select(PolicyDocument.id)
            .where(
                PolicyDocument.tenant_id == t_id,
                PolicyDocument.lifecycle_status != PolicyLifecycleStatus.ARCHIVED.value,
                PolicyDocument.ingestion_status.in_(
                    (
                        PolicyIngestionStatus.INDEXED.value,
                        PolicyIngestionStatus.NEEDS_REVIEW.value,
                    )
                ),
                stale_chunk_exists,
            )
            .order_by(PolicyDocument.created_at.asc(), PolicyDocument.id.asc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def reindex_document_atomic(
        cls,
        tenant_id: UUID | str,
        document_id: UUID | str,
        *,
        actor_id: UUID | str | None = None,
        model: str | None = None,
        dim: int | None = None,
    ) -> dict[str, Any]:
        """
        Zero-downtime compute-then-swap re-indexing (P2-40):
        1. Short read tx: snapshot `updated_at`, `ingestion_status`, `pages`, and `old_chunk_count`.
        2. Off-DB compute: chunk via `asyncio.to_thread` (`CHUNKER_VERSION = 2`), lookup tenant
           cached vectors by new `content_hash`, and compute unseen embeddings via `ModelGateway`.
        3. Single swap tx: acquire signed 64-bit `pg_try_advisory_xact_lock` + `SELECT ... FOR UPDATE`,
           verify `updated_at` unchanged (else `ReindexConflictError`), replace chunks & embeddings
           atomically while preserving `ingestion_status` (`indexed`/`needs_review`), and write
           `policy_document.reindexed` audit log (IDs + counts only).
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        target_model = model_gateway.resolve_embedding_model(model)
        target_dim = int(dim or settings.EMBEDDING_DIM or 768)

        # Phase 1: Short snapshot read transaction
        async with AsyncSessionLocal() as read_session:
            doc = await cls._load_document(read_session, tenant_id=t_id, document_id=d_id)
            if doc.lifecycle_status == PolicyLifecycleStatus.ARCHIVED.value:
                raise ReindexConflictError(f"Cannot re-index archived policy document '{d_id}'.")
            if doc.ingestion_status not in (
                PolicyIngestionStatus.INDEXED.value,
                PolicyIngestionStatus.NEEDS_REVIEW.value,
            ):
                raise ReindexConflictError(
                    f"Policy document '{d_id}' has ingestion_status '{doc.ingestion_status}'; "
                    "only 'indexed' or 'needs_review' documents may be atomically re-indexed."
                )

            snapshot_updated_at: datetime = doc.updated_at
            snapshot_ingestion_status = doc.ingestion_status
            snapshot_lifecycle_status = doc.lifecycle_status
            snapshot_title = doc.title
            snapshot_version = doc.version
            snapshot_visibility = doc.visibility
            snapshot_actor_id = actor_id if actor_id is not None else doc.uploaded_by

            db_pages = (
                (
                    await read_session.execute(
                        select(PolicyDocumentPage)
                        .where(
                            PolicyDocumentPage.tenant_id == t_id,
                            PolicyDocumentPage.document_id == d_id,
                        )
                        .order_by(PolicyDocumentPage.page_number.asc())
                    )
                )
                .scalars()
                .all()
            )
            old_chunk_count = int(
                (
                    await read_session.execute(
                        select(func.count(PolicyChunk.id)).where(
                            PolicyChunk.tenant_id == t_id,
                            PolicyChunk.document_id == d_id,
                        )
                    )
                ).scalar()
                or 0
            )
            parsed_doc = ParsedPolicyDocument(
                file_name=doc.file_name,
                mime_type=doc.mime_type,
                page_count=len(db_pages),
                pages=[
                    ParsedPolicyPage(
                        page_number=p.page_number,
                        raw_text=p.raw_text,
                        cleaned_text=p.cleaned_text,
                        language=_coerce_page_language(p.language),
                        quality_score=p.quality_score,
                        needs_ocr=p.needs_ocr,
                        ocr_applied=p.ocr_applied,
                        extraction_status=_coerce_extraction_status(p.extraction_status),
                        error_message=p.error_message,
                        metadata_json=dict(p.metadata_json or {}),
                    )
                    for p in db_pages
                ],
                low_confidence_pages=list(doc.low_confidence_pages or []),
                has_prompt_injection_warning=doc.has_prompt_injection_warning,
            )

        # Phase 2: Off-DB chunking, cache lookup & embedding compute
        drafts = await asyncio.to_thread(
            chunk_policy_document,
            parsed_doc,
            document_title=snapshot_title,
        )

        cached_vec_by_hash: dict[str, list[float]] = {}
        pending_items: list[PendingEmbeddingItem] = []

        if drafts:
            needed_hashes = list({d.content_hash for d in drafts})
            async with AsyncSessionLocal() as cache_session:
                await set_tenant_context(cache_session, str(t_id))
                cached_rows = (
                    (
                        await cache_session.execute(
                            select(PolicyChunkEmbedding).where(
                                PolicyChunkEmbedding.tenant_id == t_id,
                                PolicyChunkEmbedding.model == target_model,
                                PolicyChunkEmbedding.dim == target_dim,
                                PolicyChunkEmbedding.content_hash.in_(needed_hashes),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for row in cached_rows:
                    if row.content_hash not in cached_vec_by_hash:
                        cached_vec_by_hash[row.content_hash] = list(row.embedding)

            seen_unseen: set[str] = set()
            for draft in drafts:
                if (
                    draft.content_hash not in cached_vec_by_hash
                    and draft.content_hash not in seen_unseen
                ):
                    seen_unseen.add(draft.content_hash)
                    emb_input = (
                        f"{draft.section_path}\n{draft.text}" if draft.section_path else draft.text
                    )
                    pending_items.append(
                        PendingEmbeddingItem(
                            content_hash=draft.content_hash,
                            section_path=draft.section_path,
                            text=draft.text,
                            embedding_input=emb_input,
                        )
                    )

        compute_plan = ChunkEmbeddingPlan(
            tenant_id=t_id,
            document_id=d_id,
            model=target_model,
            dim=target_dim,
            total_chunks=len(drafts),
            already_embedded=0,
            stale_embedding_ids=(),
            targets=(),
            cached_vectors_by_hash=cached_vec_by_hash,
            pending_items=tuple(pending_items),
        )
        computed_vectors = await cls.compute_embeddings(compute_plan)

        # Phase 3: Single atomic swap transaction under advisory + row locks
        lock_key = compute_reindex_advisory_lock_key(t_id, d_id)
        async with AsyncSessionLocal() as swap_session:
            await set_tenant_context(swap_session, str(t_id))
            lock_acquired = bool(
                (
                    await swap_session.execute(
                        text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
                        {"lock_key": lock_key},
                    )
                ).scalar()
            )
            if not lock_acquired:
                await swap_session.rollback()
                raise ReindexConflictError(
                    f"Advisory lock contended while re-indexing policy document '{d_id}'."
                )

            locked_doc = (
                await swap_session.execute(
                    select(PolicyDocument)
                    .where(
                        PolicyDocument.tenant_id == t_id,
                        PolicyDocument.id == d_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if locked_doc is None:
                await swap_session.rollback()
                raise PolicyDocumentNotFoundError(
                    f"PolicyDocument '{d_id}' not found for tenant '{t_id}'."
                )

            if (
                locked_doc.updated_at != snapshot_updated_at
                or locked_doc.ingestion_status != snapshot_ingestion_status
                or locked_doc.lifecycle_status != snapshot_lifecycle_status
                or locked_doc.lifecycle_status == PolicyLifecycleStatus.ARCHIVED.value
            ):
                await swap_session.rollback()
                raise ReindexConflictError(
                    f"Policy document '{d_id}' changed concurrently during atomic re-index."
                )

            old_chunk_ids = list(
                (
                    await swap_session.execute(
                        select(PolicyChunk.id).where(
                            PolicyChunk.tenant_id == t_id,
                            PolicyChunk.document_id == d_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if old_chunk_ids:
                await swap_session.execute(
                    delete(PolicyChunkEmbedding).where(
                        PolicyChunkEmbedding.tenant_id == t_id,
                        PolicyChunkEmbedding.chunk_id.in_(old_chunk_ids),
                    )
                )
                await swap_session.execute(
                    delete(PolicyChunk).where(
                        PolicyChunk.tenant_id == t_id,
                        PolicyChunk.document_id == d_id,
                    )
                )
                await swap_session.flush()

            reused_from_cache = 0
            newly_embedded = 0
            new_chunk_pairs: list[tuple[PolicyChunk, list[float]]] = []
            for draft in drafts:
                chunk_id = uuid.uuid4()
                if draft.content_hash in cached_vec_by_hash:
                    vec = cached_vec_by_hash[draft.content_hash]
                    reused_from_cache += 1
                else:
                    vec = computed_vectors[draft.content_hash]
                    newly_embedded += 1

                chunk_row = PolicyChunk(
                    id=chunk_id,
                    tenant_id=t_id,
                    document_id=d_id,
                    version=snapshot_version,
                    chunk_index=draft.chunk_index,
                    section_path=draft.section_path,
                    page_start=draft.page_start,
                    page_end=draft.page_end,
                    page_range=draft.page_range,
                    text=draft.text,
                    normalized_text=draft.normalized_text,
                    content_hash=draft.content_hash,
                    token_count=draft.token_count,
                    language=draft.language,
                    visibility=snapshot_visibility,
                    tsv=func.to_tsvector("simple", draft.normalized_text),
                    has_injection_flag=draft.has_injection_flag,
                    metadata_json=draft.metadata_json,
                )
                new_chunk_pairs.append((chunk_row, vec))

            for chunk_row, _vec in new_chunk_pairs:
                swap_session.add(chunk_row)
            await swap_session.flush()

            for chunk_row, vec in new_chunk_pairs:
                swap_session.add(
                    PolicyChunkEmbedding(
                        tenant_id=t_id,
                        chunk_id=chunk_row.id,
                        content_hash=chunk_row.content_hash,
                        model=target_model,
                        dim=target_dim,
                        embedding=vec,
                    )
                )

            await write_audit(
                swap_session,
                action="policy_document.reindexed",
                target_type="policy_document",
                target_id=d_id,
                details={
                    "document_id": str(d_id),
                    "tenant_id": str(t_id),
                    "chunker_version": CHUNKER_VERSION,
                    "old_chunk_count": old_chunk_count,
                    "new_chunk_count": len(drafts),
                    "reused_from_cache": reused_from_cache,
                    "newly_embedded": newly_embedded,
                    "ingestion_status": snapshot_ingestion_status,
                    "lifecycle_status": snapshot_lifecycle_status,
                },
                actor_id=snapshot_actor_id,
                tenant_id=t_id,
            )
            await swap_session.commit()

        return {
            "document_id": str(d_id),
            "tenant_id": str(t_id),
            "chunker_version": CHUNKER_VERSION,
            "old_chunk_count": old_chunk_count,
            "new_chunk_count": len(drafts),
            "reused_from_cache": reused_from_cache,
            "newly_embedded": newly_embedded,
            "ingestion_status": snapshot_ingestion_status,
            "lifecycle_status": snapshot_lifecycle_status,
        }

    @classmethod
    async def finalize_ingestion(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
    ) -> dict[str, Any]:
        """
        Step 4: Sets `ingestion_status='needs_review'` if any page has `needs_ocr=True` or
        `extraction_status='failed'` (or `page_count == 0`), else sets `ingestion_status='indexed'`.
        Updates `progress_pct=100`. NEVER alters `lifecycle_status` (`'draft'` stays `'draft'`).
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)

        db_pages = (
            (
                await session.execute(
                    select(PolicyDocumentPage)
                    .where(
                        PolicyDocumentPage.tenant_id == t_id,
                        PolicyDocumentPage.document_id == d_id,
                    )
                    .order_by(PolicyDocumentPage.page_number.asc())
                )
            )
            .scalars()
            .all()
        )

        has_review_pages = len(db_pages) == 0 or any(
            p.needs_ocr or p.extraction_status != "ok" for p in db_pages
        )

        # Refresh low_confidence_pages and prompt-injection flag from authoritative DB pages
        low_conf: list[dict[str, Any]] = []
        injection_found = bool(doc.has_prompt_injection_warning)
        for p in db_pages:
            if p.needs_ocr or p.extraction_status != "ok":
                reasons = (p.metadata_json or {}).get("quality_reasons", [])
                low_conf.append(
                    {
                        "page_number": p.page_number,
                        "quality_score": p.quality_score,
                        "reasons": reasons,
                        "extraction_status": p.extraction_status,
                    }
                )
            if detect_prompt_injection_signals(p.raw_text) or detect_prompt_injection_signals(
                p.cleaned_text
            ):
                injection_found = True

        doc.low_confidence_pages = low_conf
        doc.has_prompt_injection_warning = injection_found

        target_status = (
            PolicyIngestionStatus.NEEDS_REVIEW.value
            if has_review_pages
            else PolicyIngestionStatus.INDEXED.value
        )

        if doc.ingestion_status != target_status:
            doc.ingestion_status = assert_ingestion_transition(
                doc.ingestion_status,
                target_status,
            )

        doc.progress_pct = 100
        doc.progress_stage = target_status
        doc.error_message = None
        await session.flush()

        await write_audit(
            session,
            action="policy_document.ingestion_completed",
            target_type="policy_document",
            target_id=doc.id,
            details={
                "title": doc.title,
                "version": doc.version,
                "ingestion_status": doc.ingestion_status,
                "lifecycle_status": doc.lifecycle_status,
                "page_count": doc.page_count,
                "low_confidence_count": len(low_conf),
                "has_prompt_injection_warning": doc.has_prompt_injection_warning,
            },
            actor_id=doc.uploaded_by,
            tenant_id=t_id,
        )

        return {
            "document_id": str(d_id),
            "ingestion_status": doc.ingestion_status,
            "lifecycle_status": doc.lifecycle_status,
            "progress_pct": doc.progress_pct,
            "progress_stage": doc.progress_stage,
            "page_count": doc.page_count,
            "low_confidence_pages": low_conf,
            "has_prompt_injection_warning": doc.has_prompt_injection_warning,
        }

    @classmethod
    async def mark_ingestion_failed(
        cls,
        session: AsyncSession,
        *,
        tenant_id: UUID | str,
        document_id: UUID | str,
        error_message: str,
    ) -> dict[str, Any]:
        """
        Transitions `ingestion_status` to `'failed'`, stores a concise `error_message`,
        and emits a `policy_document.ingestion_failed` audit log entry.
        """
        t_id = UUID(str(tenant_id))
        d_id = UUID(str(document_id))
        doc = await cls._load_document(session, tenant_id=t_id, document_id=d_id)

        concise_err = _sanitize_ingestion_error(error_message, max_len=1000)
        curr = doc.ingestion_status
        if curr != PolicyIngestionStatus.FAILED.value:
            if curr != PolicyIngestionStatus.PROCESSING.value:
                if curr != PolicyIngestionStatus.QUEUED.value:
                    curr = assert_ingestion_transition(curr, PolicyIngestionStatus.QUEUED.value)
                curr = assert_ingestion_transition(curr, PolicyIngestionStatus.PROCESSING.value)
            doc.ingestion_status = assert_ingestion_transition(
                curr,
                PolicyIngestionStatus.FAILED.value,
            )

        doc.progress_stage = "failed"
        doc.error_message = concise_err
        await session.flush()

        await write_audit(
            session,
            action="policy_document.ingestion_failed",
            target_type="policy_document",
            target_id=doc.id,
            details={
                "title": doc.title,
                "version": doc.version,
                "ingestion_status": doc.ingestion_status,
                "lifecycle_status": doc.lifecycle_status,
                "error_message": concise_err,
            },
            actor_id=doc.uploaded_by,
            tenant_id=t_id,
        )

        return {
            "document_id": str(d_id),
            "ingestion_status": doc.ingestion_status,
            "lifecycle_status": doc.lifecycle_status,
            "progress_stage": doc.progress_stage,
            "error_message": doc.error_message,
        }


async def run_policy_ingestion_inline(
    db: AsyncSession,
    tenant_id: UUID | str,
    document_id: UUID | str,
) -> dict[str, Any]:
    """
    Executes Steps 1-4 of `PolicyIngestionService` synchronously in order inside `db`.
    On unrecoverable error, marks the document `ingestion_status='failed'` with a concise
    `error_message` and emits an audit log.
    """
    t_id = UUID(str(tenant_id))
    d_id = UUID(str(document_id))
    try:
        step1 = await PolicyIngestionService.parse_and_store_pages(
            db,
            tenant_id=t_id,
            document_id=d_id,
        )
        step2 = await PolicyIngestionService.chunk_and_index_lexical(
            db,
            tenant_id=t_id,
            document_id=d_id,
        )
        step3 = await PolicyIngestionService.embed_chunks_idempotent(
            db,
            tenant_id=t_id,
            document_id=d_id,
        )
        step4 = await PolicyIngestionService.finalize_ingestion(
            db,
            tenant_id=t_id,
            document_id=d_id,
        )
        await db.commit()
        return {
            **step4,
            "chunk_count": step2["chunk_count"],
            "already_embedded": step3["already_embedded"],
            "reused_from_cache": step3["reused_from_cache"],
            "newly_embedded": step3["newly_embedded"],
            "page_count": step1["page_count"],
        }
    except PolicyDocumentNotFoundError:
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        failed_summary = await PolicyIngestionService.mark_ingestion_failed(
            db,
            tenant_id=t_id,
            document_id=d_id,
            error_message=_sanitize_ingestion_error(exc),
        )
        await db.commit()
        return failed_summary
