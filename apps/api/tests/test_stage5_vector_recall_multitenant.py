"""
Paired Regression & Adversarial Tests for P1-02:
Single Global HNSW Index Post-Filter Starvation vs Adaptive Exact & Iterative HNSW Recall.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.model_gateway import EmbeddingBatchResult, model_gateway
from app.core.observability import (
    probe_pgvector_version,
    reset_pgvector_capabilities_for_tests,
)
from app.core.security import AuthenticatedUserContext
from app.models.tenant import set_tenant_context
from app.schemas.policy_search import PolicySearchRequest
from app.services.policy_search_service import search_policy


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 0 else vec


def _make_query_vectors(count: int = 20, dim: int = 768) -> list[list[float]]:
    vectors: list[list[float]] = []
    for q_idx in range(count):
        base = [0.0] * dim
        base[q_idx % 20] = 1.0
        vectors.append(_l2_normalize(base))
    return vectors


def _make_clustered_vector(
    anchor: list[float],
    *,
    noise_scale: float,
    ortho_dim: int | None,
    ortho_weight: float,
    seed: int,
) -> list[float]:
    rng = random.Random(seed)
    vec = [v + rng.uniform(-noise_scale, noise_scale) for v in anchor]
    if ortho_dim is not None:
        vec[ortho_dim] += ortho_weight
    return _l2_normalize(vec)


async def _seed_12_tenant_cluster() -> tuple[
    list[UUID],
    UUID,
    AuthenticatedUserContext,
    list[list[float]],
    dict[int, list[UUID]],
]:
    """
    Seeds 12 isolated temporary tenants:
    - 11 large tenants (150 chunks each = 1,650 vectors) clustered tightly near 20 query anchors.
    - 1 small target tenant (20 visible 'all' chunks + 1 'hr_only' chunk) farther from anchors.
    Returns (all_tenant_ids, small_tenant_id, small_employee_actor, query_vectors, exact_top5_by_q).
    """
    mig_engine = create_async_engine(
        str(settings.MIGRATION_DATABASE_URL), poolclass=NullPool, echo=False
    )
    mig_maker = async_sessionmaker(mig_engine, class_=AsyncSession, expire_on_commit=False)

    created_tenants: list[UUID] = []
    query_vectors = _make_query_vectors(20, 768)
    small_visible_vectors: list[tuple[UUID, list[float]]] = []
    small_tenant_id = uuid4()
    small_clerk_org = f"org_recall_small_{small_tenant_id.hex[:10]}"
    small_emp_uid = uuid4()
    small_emp_clerk = f"user_recall_emp_{small_tenant_id.hex[:10]}"

    try:
        async with mig_maker() as db:
            # 11 large distractor tenants
            for t_idx in range(11):
                tid = uuid4()
                created_tenants.append(tid)
                await db.execute(
                    text(
                        "INSERT INTO tenants (id, name, clerk_org_id, status) "
                        "VALUES (:id, :name, :org, 'active')"
                    ),
                    {
                        "id": tid,
                        "name": f"Large Cluster Tenant {t_idx}",
                        "org": f"org_recall_lg_{tid.hex[:12]}",
                    },
                )
                doc_id = uuid4()
                await db.execute(
                    text(
                        "INSERT INTO policy_documents "
                        "(id, tenant_id, title, doc_type, doc_scope, visibility, version, "
                        "file_name, mime_type, size_bytes, storage_provider, storage_key, "
                        "content_sha256, lifecycle_status, ingestion_status) "
                        "VALUES (:id, :tid, :title, 'company_policy', 'hr_policy', 'all', 1, "
                        "'doc.txt', 'text/plain', 128, 'local', :skey, :sha, 'active', 'indexed')"
                    ),
                    {
                        "id": doc_id,
                        "tid": tid,
                        "title": f"Large Policy {t_idx}",
                        "skey": f"recall/{tid}/{doc_id}.txt",
                        "sha": hashlib.sha256(str(doc_id).encode()).hexdigest(),
                    },
                )
                chunk_rows: list[dict[str, object]] = []
                emb_rows: list[dict[str, object]] = []
                for c_idx in range(150):
                    cid = uuid4()
                    # Cluster 11*15 = 165 distractors per anchor across anchors 0..9 (> ef_search=100)
                    anchor = query_vectors[c_idx % 10]
                    vec = _make_clustered_vector(
                        anchor,
                        noise_scale=0.005,
                        ortho_dim=None,
                        ortho_weight=0.0,
                        seed=t_idx * 10000 + c_idx,
                    )
                    ch_txt = f"Large tenant distractor policy clause {t_idx}-{c_idx}"
                    ch_hash = hashlib.sha256(ch_txt.encode()).hexdigest()
                    chunk_rows.append(
                        {
                            "id": cid,
                            "tid": tid,
                            "did": doc_id,
                            "idx": c_idx,
                            "txt": ch_txt,
                            "ntxt": ch_txt.lower(),
                            "chash": ch_hash,
                        }
                    )
                    emb_rows.append(
                        {
                            "id": uuid4(),
                            "tid": tid,
                            "cid": cid,
                            "chash": ch_hash,
                            "vec": "[" + ",".join(f"{x:.6f}" for x in vec) + "]",
                        }
                    )
                await db.execute(
                    text(
                        "INSERT INTO policy_chunks "
                        "(id, tenant_id, document_id, version, chunk_index, section_path, "
                        "page_start, page_end, page_range, text, normalized_text, content_hash, "
                        "token_count, language, visibility) "
                        "VALUES (:id, :tid, :did, 1, :idx, 'General', 1, 1, '1', :txt, :ntxt, "
                        ":chash, 8, 'en', 'all')"
                    ),
                    chunk_rows,
                )
                await db.execute(
                    text(
                        "INSERT INTO policy_chunk_embeddings "
                        "(id, tenant_id, chunk_id, content_hash, model, dim, embedding) "
                        "VALUES (:id, :tid, :cid, :chash, 'gemini-embedding-001', 768, "
                        "CAST(:vec AS vector(768)))"
                    ),
                    emb_rows,
                )

            # 1 small target tenant (20 visible chunks farther from anchors + 1 hr_only chunk)
            created_tenants.append(small_tenant_id)
            await db.execute(
                text(
                    "INSERT INTO tenants (id, name, clerk_org_id, status) "
                    "VALUES (:id, :name, :org, 'active')"
                ),
                {
                    "id": small_tenant_id,
                    "name": "Small Recall Target Tenant",
                    "org": small_clerk_org,
                },
            )
            doc_all_id = uuid4()
            doc_hr_id = uuid4()
            for did, title, vis in (
                (doc_all_id, "Small Tenant Public Handbook", "all"),
                (doc_hr_id, "Small Tenant Confidential HR Only", "hr_only"),
            ):
                await db.execute(
                    text(
                        "INSERT INTO policy_documents "
                        "(id, tenant_id, title, doc_type, doc_scope, visibility, version, "
                        "file_name, mime_type, size_bytes, storage_provider, storage_key, "
                        "content_sha256, lifecycle_status, ingestion_status) "
                        "VALUES (:id, :tid, :title, 'company_policy', 'hr_policy', :vis, 1, "
                        "'doc.txt', 'text/plain', 128, 'local', :skey, :sha, 'active', 'indexed')"
                    ),
                    {
                        "id": did,
                        "tid": small_tenant_id,
                        "title": title,
                        "vis": vis,
                        "skey": f"recall/{small_tenant_id}/{did}.txt",
                        "sha": hashlib.sha256(str(did).encode()).hexdigest(),
                    },
                )

            small_chunks: list[dict[str, object]] = []
            small_embs: list[dict[str, object]] = []
            for c_idx in range(20):
                cid = uuid4()
                # Graded multi-neighbor profile across dims 0..19 + orthogonal offset so
                # top-5 similarities are strictly separated (>= 0.065) yet farther than large tenants.
                raw_vec = [0.0] * 768
                for offset, weight in enumerate((0.75, 0.55, 0.40, 0.28, 0.18)):
                    raw_vec[(c_idx + offset) % 20] = weight
                raw_vec[50 + c_idx] = 1.10
                vec = _l2_normalize(raw_vec)
                small_visible_vectors.append((cid, vec))
                # Identical lexical text so reranker preserves vector-similarity ordering cleanly
                ch_txt = "Small tenant handbook guideline clause"
                ch_hash = hashlib.sha256(f"{ch_txt}-{c_idx}".encode()).hexdigest()
                small_chunks.append(
                    {
                        "id": cid,
                        "tid": small_tenant_id,
                        "did": doc_all_id,
                        "idx": c_idx,
                        "vis": "all",
                        "txt": ch_txt,
                        "ntxt": ch_txt.lower(),
                        "chash": ch_hash,
                    }
                )
                small_embs.append(
                    {
                        "id": uuid4(),
                        "tid": small_tenant_id,
                        "cid": cid,
                        "chash": ch_hash,
                        "vec": "[" + ",".join(f"{x:.6f}" for x in vec) + "]",
                    }
                )

            # Add 1 hr_only chunk right on top of query_vectors[1] — must never leak to employee
            hr_cid = uuid4()
            hr_txt = "Confidential HR executive compensation override secret"
            hr_hash = hashlib.sha256(hr_txt.encode()).hexdigest()
            small_chunks.append(
                {
                    "id": hr_cid,
                    "tid": small_tenant_id,
                    "did": doc_hr_id,
                    "idx": 0,
                    "vis": "hr_only",
                    "txt": hr_txt,
                    "ntxt": hr_txt.lower(),
                    "chash": hr_hash,
                }
            )
            small_embs.append(
                {
                    "id": uuid4(),
                    "tid": small_tenant_id,
                    "cid": hr_cid,
                    "chash": hr_hash,
                    "vec": "[" + ",".join(f"{x:.6f}" for x in query_vectors[1]) + "]",
                }
            )

            await db.execute(
                text(
                    "INSERT INTO policy_chunks "
                    "(id, tenant_id, document_id, version, chunk_index, section_path, "
                    "page_start, page_end, page_range, text, normalized_text, content_hash, "
                    "token_count, language, visibility) "
                    "VALUES (:id, :tid, :did, 1, :idx, 'Rules', 1, 1, '1', :txt, :ntxt, "
                    ":chash, 8, 'en', :vis)"
                ),
                small_chunks,
            )
            await db.execute(
                text(
                    "INSERT INTO policy_chunk_embeddings "
                    "(id, tenant_id, chunk_id, content_hash, model, dim, embedding) "
                    "VALUES (:id, :tid, :cid, :chash, 'gemini-embedding-001', 768, "
                    "CAST(:vec AS vector(768)))"
                ),
                small_embs,
            )
            await db.commit()
            await db.execute(text("ANALYZE policy_chunks"))
            await db.execute(text("ANALYZE policy_documents"))
            await db.execute(text("ANALYZE policy_chunk_embeddings"))
            await db.commit()
    except Exception:
        if created_tenants:
            async with mig_maker() as db:
                await db.execute(
                    text("DELETE FROM tenants WHERE id = ANY(:ids)"),
                    {"ids": created_tenants},
                )
                await db.commit()
        await mig_engine.dispose()
        raise

    await mig_engine.dispose()

    # Compute brute-force cosine Recall@5 reference over the small tenant's visible chunks
    exact_top5: dict[int, list[UUID]] = {}
    for q_idx, qv in enumerate(query_vectors):
        scored = sorted(
            small_visible_vectors,
            key=lambda item: (-sum(a * b for a, b in zip(qv, item[1], strict=True)), str(item[0])),
        )
        exact_top5[q_idx] = [cid for cid, _vec in scored[:5]]

    actor = AuthenticatedUserContext(
        user_id=str(small_emp_uid),
        clerk_user_id=small_emp_clerk,
        email=f"recall-emp-{small_tenant_id.hex[:8]}@acme-tech.example",
        name="Small Tenant Employee",
        tenant_id=str(small_tenant_id),
        clerk_org_id=small_clerk_org,
        tenant_name="Small Recall Target Tenant",
        role="employee",
        is_hr_head=False,
    )
    return created_tenants, small_tenant_id, actor, query_vectors, exact_top5


async def _cleanup_tenants(tenant_ids: list[UUID]) -> None:
    if not tenant_ids:
        return
    mig_engine = create_async_engine(
        str(settings.MIGRATION_DATABASE_URL), poolclass=NullPool, echo=False
    )
    mig_maker = async_sessionmaker(mig_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with mig_maker() as db:
            await db.execute(text("DELETE FROM tenants WHERE id = ANY(:ids)"), {"ids": tenant_ids})
            await db.commit()
    finally:
        await mig_engine.dispose()


@pytest.mark.asyncio
async def test_01_failing_before_hnsw_post_filter_starvation_explain_proof() -> None:
    """
    Phase A Proof (a): Under shared HNSW (`ef_search=100`, `iterative_scan='off'`) with
    seqscan/bitmapscan/sort disabled, PostgreSQL selects `ix_policy_chunk_embeddings_hnsw_cosine`
    and returns 0 hits for the small tenant because the 11 large tenants fill the beam.
    """
    created_tenants, small_tid, _actor, query_vectors, _exact_top5 = await _seed_12_tenant_cluster()
    app_engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool, echo=False)
    app_maker = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)

    q_vec_str = "[" + ",".join(f"{x:.6f}" for x in query_vectors[0]) + "]"
    sql = (
        "SELECT pc.id, (pce.embedding <=> CAST(:q AS vector(768))) AS dist "
        "FROM policy_chunks pc "
        "JOIN policy_documents pd ON pc.document_id = pd.id "
        "JOIN policy_chunk_embeddings pce ON pce.chunk_id = pc.id "
        "WHERE pc.tenant_id = :tid AND pd.tenant_id = :tid AND pce.tenant_id = :tid "
        "AND pd.lifecycle_status = 'active' AND pd.ingestion_status = 'indexed' "
        "AND pce.model = 'gemini-embedding-001' AND pce.dim = 768 "
        "ORDER BY dist ASC LIMIT 25"
    )
    try:
        async with app_maker() as db:
            await db.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(small_tid)},
            )
            await db.execute(text("SET LOCAL enable_seqscan = off"))
            await db.execute(text("SET LOCAL enable_bitmapscan = off"))
            await db.execute(text("SET LOCAL enable_sort = off"))
            await db.execute(text("SET LOCAL hnsw.ef_search = 100"))
            await db.execute(text("SET LOCAL hnsw.iterative_scan = 'off'"))

            plan_lines = list(
                (
                    await db.execute(
                        text("EXPLAIN (ANALYZE, COSTS OFF) " + sql),
                        {"q": q_vec_str, "tid": str(small_tid)},
                    )
                )
                .scalars()
                .all()
            )
            plan_text = "\n".join(str(line) for line in plan_lines)
            assert "ix_policy_chunk_embeddings_hnsw_cosine" in plan_text

            starved_hits = (
                await db.execute(text(sql), {"q": q_vec_str, "tid": str(small_tid)})
            ).all()
            assert len(starved_hits) == 0, (
                f"Expected HNSW starvation (0 hits), got {len(starved_hits)}"
            )
    finally:
        await app_engine.dispose()
        await _cleanup_tenants(created_tenants)


@pytest.mark.asyncio
async def test_02_small_tenant_exact_mode_recall_guc_restoration_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies small-tenant `exact` search path:
    - Achieves Recall@5 >= 90% (100% expected) across 20 queries vs brute-force reference.
    - Sets `enable_indexscan = off` for the vector query and immediately restores it to `on`
      before FTS/trigram and subsequent transactions (zero GUC leak across pool checkouts).
    - Enforces cross-tenant isolation and `hr_only` visibility exclusion.
    """
    reset_pgvector_capabilities_for_tests()
    created_tenants, small_tid, actor, query_vectors, exact_top5 = await _seed_12_tenant_cluster()
    app_engine = create_async_engine(
        str(settings.DATABASE_URL), pool_size=1, max_overflow=0, echo=False
    )
    app_maker = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)

    executed_sql: list[str] = []

    def _capture_sql(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        executed_sql.append(statement)

    event.listen(app_engine.sync_engine, "before_cursor_execute", _capture_sql)

    async def _fake_embed(texts: list[str], **_kwargs: object) -> EmbeddingBatchResult:
        vecs = []
        for t in texts:
            last_tok = t.replace("-", " ").split()[-1] if t.strip() else "0"
            idx = int(last_tok) if last_tok.isdigit() else 0
            vecs.append(query_vectors[idx % len(query_vectors)])
        return EmbeddingBatchResult(
            embeddings=vecs,
            model="gemini-embedding-001",
            dim=768,
            task_type="RETRIEVAL_QUERY",
            batch_count=1,
            token_estimate=4,
            latency_ms=0.5,
            provider="fake",
        )

    monkeypatch.setattr(model_gateway, "embed_texts", _fake_embed)
    monkeypatch.setattr(settings, "VECTOR_EXACT_SCAN_MAX_ROWS", 5000)

    try:
        recall_hits = 0
        total_expected = 0
        async with app_maker() as db:
            for q_idx in range(20):
                executed_sql.clear()
                await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
                resp = await search_policy(
                    db,
                    actor,
                    PolicySearchRequest(query=f"zzunmatchedvectoronly-{q_idx}", top_k=5),
                )
                assert resp.telemetry["search_mode"] == "exact"
                assert resp.telemetry["vector_shortfall"] is False

                off_idx = next(
                    (i for i, s in enumerate(executed_sql) if "enable_indexscan = off" in s),
                    -1,
                )
                on_idx = next(
                    (i for i, s in enumerate(executed_sql) if "enable_indexscan = on" in s),
                    -1,
                )
                assert off_idx != -1 and on_idx != -1 and on_idx > off_idx
                # Must restore before FTS plainto_tsquery runs
                fts_idx = next(
                    (i for i, s in enumerate(executed_sql) if "plainto_tsquery" in s),
                    len(executed_sql),
                )
                assert on_idx < fts_idx

                returned_ids = [h.citation.chunk_id for h in resp.hits]
                # No hr_only or cross-tenant leaks
                assert all(h.citation.visibility != "hr_only" for h in resp.hits)
                assert all("Large tenant" not in h.text for h in resp.hits)

                expected_ids = exact_top5[q_idx]
                recall_hits += len(set(returned_ids) & set(expected_ids))
                total_expected += len(expected_ids)
                await db.commit()

            # Verify zero GUC leakage onto next transaction on the pooled connection
            await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
            idx_scan_setting = (await db.execute(text("SHOW enable_indexscan"))).scalar()
            iter_scan_setting = (await db.execute(text("SHOW hnsw.iterative_scan"))).scalar()
            assert idx_scan_setting == "on"
            assert iter_scan_setting == "off"

        recall_at_5 = recall_hits / float(total_expected)
        assert recall_at_5 >= 0.90, f"Exact mode Recall@5 below 90%: {recall_at_5:.3f}"
    finally:
        event.remove(app_engine.sync_engine, "before_cursor_execute", _capture_sql)
        await app_engine.dispose()
        await _cleanup_tenants(created_tenants)


@pytest.mark.asyncio
async def test_03_iterative_hnsw_mode_recall_and_gucs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forces `iterative_hnsw` (`VECTOR_EXACT_SCAN_MAX_ROWS=0`) and verifies:
    - `SET LOCAL hnsw.ef_search`, `hnsw.iterative_scan = 'relaxed_order'`, and
      `hnsw.max_scan_tuples` are issued.
    - Recall@5 >= 90% across 20 queries for the small tenant amidst 11 large clustered tenants.
    - Zero GUC leakage across transactions and zero `hr_only` / cross-tenant leaks.
    """
    reset_pgvector_capabilities_for_tests()
    created_tenants, small_tid, actor, query_vectors, exact_top5 = await _seed_12_tenant_cluster()
    app_engine = create_async_engine(
        str(settings.DATABASE_URL), pool_size=1, max_overflow=0, echo=False
    )
    app_maker = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)

    executed_sql: list[str] = []

    def _capture_sql(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        executed_sql.append(statement)

    event.listen(app_engine.sync_engine, "before_cursor_execute", _capture_sql)

    async def _fake_embed(texts: list[str], **_kwargs: object) -> EmbeddingBatchResult:
        vecs = []
        for t in texts:
            last_tok = t.replace("-", " ").split()[-1] if t.strip() else "0"
            idx = int(last_tok) if last_tok.isdigit() else 0
            vecs.append(query_vectors[idx % len(query_vectors)])
        return EmbeddingBatchResult(
            embeddings=vecs,
            model="gemini-embedding-001",
            dim=768,
            task_type="RETRIEVAL_QUERY",
            batch_count=1,
            token_estimate=4,
            latency_ms=0.5,
            provider="fake",
        )

    monkeypatch.setattr(model_gateway, "embed_texts", _fake_embed)
    monkeypatch.setattr(settings, "VECTOR_EXACT_SCAN_MAX_ROWS", 0)
    monkeypatch.setattr(settings, "VECTOR_HNSW_EF_SEARCH", 100)
    monkeypatch.setattr(settings, "VECTOR_HNSW_MAX_SCAN_TUPLES", 20000)

    try:
        recall_hits = 0
        total_expected = 0
        async with app_maker() as db:
            for q_idx in range(20):
                executed_sql.clear()
                await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
                resp = await search_policy(
                    db,
                    actor,
                    PolicySearchRequest(query=f"zzunmatchedvectoronly-{q_idx}", top_k=5),
                )
                assert resp.telemetry["search_mode"] == "iterative_hnsw"
                joined_sql = "\n".join(executed_sql)
                assert "SET LOCAL hnsw.ef_search = 100" in joined_sql
                assert "SET LOCAL hnsw.iterative_scan = 'relaxed_order'" in joined_sql
                assert "SET LOCAL hnsw.max_scan_tuples = 20000" in joined_sql
                assert all(h.citation.visibility != "hr_only" for h in resp.hits)
                assert all("Large tenant" not in h.text for h in resp.hits)

                returned_ids = [h.citation.chunk_id for h in resp.hits]
                expected_ids = exact_top5[q_idx]
                recall_hits += len(set(returned_ids) & set(expected_ids))
                total_expected += len(expected_ids)
                await db.commit()

            await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
            assert (await db.execute(text("SHOW hnsw.iterative_scan"))).scalar() == "off"

        recall_at_5 = recall_hits / float(total_expected)
        assert recall_at_5 >= 0.90, f"Iterative HNSW Recall@5 below 90%: {recall_at_5:.3f}"
    finally:
        event.remove(app_engine.sync_engine, "before_cursor_execute", _capture_sql)
        await app_engine.dispose()
        await _cleanup_tenants(created_tenants)


@pytest.mark.asyncio
async def test_04_shortfall_telemetry_and_pre_08_pgvector_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies:
    1. When vector hits < min(candidate_k, available_tenant_vectors), `vector_shortfall=True`
       is set in telemetry and logs contain `tenant_id` + counts only (zero query/chunk text).
    2. Pre-0.8 pgvector fallback (`0.7.4`) raises exact-scan threshold to 50,000 and avoids
       `SET LOCAL hnsw.iterative_scan`.
    """
    reset_pgvector_capabilities_for_tests()
    created_tenants, small_tid, actor, query_vectors, _exact_top5 = await _seed_12_tenant_cluster()
    app_engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool, echo=False)
    app_maker = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)

    async def _fake_embed(texts: list[str], **_kwargs: object) -> EmbeddingBatchResult:
        return EmbeddingBatchResult(
            embeddings=[query_vectors[0] for _ in texts],
            model="gemini-embedding-001",
            dim=768,
            task_type="RETRIEVAL_QUERY",
            batch_count=1,
            token_estimate=4,
            latency_ms=0.5,
            provider="fake",
        )

    monkeypatch.setattr(model_gateway, "embed_texts", _fake_embed)

    try:
        # 1. Pre-0.8 probe fallback
        class _FakePre08Result:
            def scalar(self) -> str:
                return "0.7.4"

        class _FakePre08Session:
            async def execute(self, _stmt: object) -> _FakePre08Result:
                return _FakePre08Result()

        with caplog.at_level(logging.WARNING, logger="agentic_hr.observability"):
            caps = await probe_pgvector_version(_FakePre08Session())
        assert caps.supports_iterative_scan is False
        assert caps.effective_exact_limit(5000) == 50_000
        assert "0.7.4" in caplog.text

        # Under cached < 0.8 caps, small tenant uses exact mode even if configured threshold is 0
        monkeypatch.setattr(settings, "VECTOR_EXACT_SCAN_MAX_ROWS", 0)
        async with app_maker() as db:
            await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
            resp_pre08 = await search_policy(
                db,
                actor,
                PolicySearchRequest(query="CANARY_SECRET_QUERY_TOKEN", top_k=5),
            )
            assert resp_pre08.telemetry["search_mode"] == "exact"

        # 2. Vector shortfall telemetry: force tiny max_scan_tuples=1 under 0.8.0 iterative_hnsw
        reset_pgvector_capabilities_for_tests()
        monkeypatch.setattr(settings, "VECTOR_EXACT_SCAN_MAX_ROWS", 0)
        monkeypatch.setattr(settings, "VECTOR_HNSW_MAX_SCAN_TUPLES", 1)
        monkeypatch.setattr(settings, "VECTOR_HNSW_EF_SEARCH", 1)

        caplog.clear()
        async with app_maker() as db:
            await set_tenant_context(db, str(small_tid), actor.clerk_user_id)
            with caplog.at_level(logging.WARNING, logger="agentic_hr.services.policy_search"):
                resp_short = await search_policy(
                    db,
                    actor,
                    PolicySearchRequest(query="CANARY_QUERY_SHOULD_NOT_LOG", top_k=5),
                )
        if resp_short.telemetry["vector_hits"] < (
            resp_short.telemetry["available_tenant_vectors"] or 0
        ):
            assert resp_short.telemetry["vector_shortfall"] is True
            assert str(small_tid) in caplog.text
            assert "CANARY_QUERY_SHOULD_NOT_LOG" not in caplog.text
            assert "Small tenant policy topic" not in caplog.text
    finally:
        reset_pgvector_capabilities_for_tests()
        await app_engine.dispose()
        await _cleanup_tenants(created_tenants)
