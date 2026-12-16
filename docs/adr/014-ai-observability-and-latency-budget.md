# ADR 014: AI Observability, Privacy Scrubbing, Adaptive Vector Recall & Latency Budgets

- **Status**: Decided (Builds on ADR 002, ADR 003, ADR 007, ADR 008, and ADR 010)
- **Date**: 2026-12-16
- **Scope**: `ModelGateway` (`apps/api/app/core/model_gateway.py`), `observability.py` (`apps/api/app/core/observability.py`), `policy_search_service.py`, `policy_brain_graph.py`, `run_stage7_eval.py`

---

## Context

Three production readiness gaps remained across the Stage 5/7 AI stack:

1. **Dead Langfuse Client (`P2-38`)**: `langfuse` is pinned at `5.2.0` (OpenTelemetry-backed SDK), where `Langfuse.trace()` no longer exists. `ModelGateway._record_trace()` swallowed `AttributeError` silently and emitted zero traces, while LangGraph Policy Brain nodes (`classify`, `rewrite`, `retrieve`, `grade`, `reformulate`, `answer`, `verify`, `abstain`, `respond`) were completely uninstrumented.
2. **Multi-Tenant HNSW Starvation (`P1-02`)**: `policy_chunk_embeddings` uses a single global HNSW index (`ix_policy_chunk_embeddings_hnsw_cosine`) with post-filtered `tenant_id`. Small tenants were starved when larger tenants clustered near query vectors and filled the `ef_search=100` candidate beam.
3. **Weak Substring Evals, Untested Model Nodes & Unbounded Turn Latency (`P2-11`)**: `stage7_eval_18.json` relied on weak `expected_any_substrings` checks that missed fabricated numbers, offline CI skipped `ModelGateway.structured_output` calls in all 5 Policy Brain model nodes, real-mode allowed `cheap == strong`, and unanswerable turns ran unbounded multi-loop retries up to `44.6s` `p95`.

---

## Decision

### 1. Langfuse 5.2.0 OpenTelemetry Instrumentation & Recursive Privacy Mask

- Replace `.trace()` with verified `langfuse==5.2.0` APIs inside `apps/api/app/core/observability.py`:
  - `observe_gateway_call` wraps `generate`, `structured_output`, and `embed_texts` using `Langfuse.start_as_current_observation(as_type="generation" | "embedding")`, recording `usage_details`, `cost_details`, allowlisted scalar metadata, and `level="ERROR"` with exception class name only on failure.
  - `langfuse_turn_context` wraps `PolicyBrain` graph execution inside `propagate_attributes(user_id=..., session_id=..., tags=["policy_brain", ENVIRONMENT], metadata={"tenant_id": ...})` and attaches `langfuse.langchain.CallbackHandler(public_key=...)` so every graph node emits an OpenTelemetry child span.
  - **Lazy Zero-Import Boundary**: `observability.py` holds zero top-level `langfuse` or `opentelemetry` imports; when `LANGFUSE_TRACING_ENABLED=false` or `USE_FAKE_INTEGRATIONS=true`, request handling imports nothing from `langfuse`.
  - **Fail-Safe Recursive Mask (`redact_for_langfuse`) & OTel Span Scrubber (`_mask_otel_spans`)**: Bare strings become `"[REDACTED]"`, lists become `{"count": N}`, and dictionaries retain only an explicit 23-key allowlist of safe telemetry scalars (`route`, `node`, `topic_tag`, `language`, `model_tier`, `status`, `tool_name`, `reformulate_count`, `regen_count`, `abstained`, `verification_error_code`, `retrieved_count`, `relevant_count`, `latency_ms`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `cost_usd`, `provider`, `model_id`, `retry_count`, `search_mode`, `vector_shortfall`). Zero prompts, answers, chunk text, emails, or HR PII ever leave the process.
  - **Bounded Shutdown & Staging/Production Guards**: FastAPI lifespan and Temporal worker shutdown invoke `flush_and_shutdown_observability(timeout_seconds=5.0)` on a daemon thread. `staging` and `production` reject `LANGFUSE_TRACING_ENABLED=true` combined with `USE_FAKE_INTEGRATIONS=true`, missing keys, or non-`https://` URLs.

### 2. Adaptive Multi-Tenant Vector Recall (`pgvector` Exact + Iterative HNSW)

- Probe `SELECT extversion FROM pg_extension WHERE extname = 'vector'` once at startup (non-fatal) and cache `supports_iterative_scan` (`pgvector >= 0.8`). When `< 0.8`, raise the exact-scan threshold to `50,000` rows.
- On every `search_policy` call (after `embed_texts` completes, strictly inside the active transaction via `SET LOCAL`):
  1. Run a bounded tenant vector count probe (`LIMIT effective_exact_limit + 1`).
  2. **Small-Tenant Exact Path (`count <= effective_exact_limit`, default `5,000`)**: Execute `SET LOCAL enable_indexscan = off` inside `try`, run exact cosine query via tenant B-tree bitmap scan + sort, and immediately restore `SET LOCAL enable_indexscan = on` in `finally` before FTS and trigram legs.
  3. **Large-Tenant Iterative HNSW Path (`count > effective_exact_limit`)**: Apply validated positive integer `SET LOCAL hnsw.ef_search`, `SET LOCAL hnsw.iterative_scan = 'relaxed_order'`, and `SET LOCAL hnsw.max_scan_tuples`, then re-sort returned rows in Python by cosine distance.
  4. **Shortfall Telemetry**: Flag `vector_shortfall=True` in internal telemetry (`PolicySearchResponse.telemetry`) and log `tenant_id` + counts only when HNSW yields fewer candidates than available visible tenant vectors.

### 3. Per-Node Timing, Turn Deadline Budget & Two-Tier Evaluation Gate

- **Per-Node Timing & 30s Turn Deadline**: Wrap all 11 Policy Brain graph nodes in `timed_node(name, fn)` recording `node_timings_ms`. Track `deadline_at = time.monotonic() + POLICY_BRAIN_TURN_DEADLINE_SECONDS` (`30s` default) and short-circuit `reformulate` and `answer` (including regeneration) directly to `abstain` when `< 6.0s` remain, logging `turn_deadline_exceeded` with IDs only and never cancelling an in-flight DB query.
- **Offline Model-Node CI + Nightly Real-Model Gate**:
  - `stage7_eval_18.json` v2.0 enforces exact canonical numbers (via `policy_brain_verifier`), localized refusals + DB tickets, section citations, all 37 bilingual classifier phrasings, and `faithfulness_pct == 100.0%`.
  - `POLICY_BRAIN_FORCE_MODEL_NODES=true` (strictly forbidden in `staging`/`production`) exercises all 5 model nodes through `ModelGateway.structured_output` in offline CI against deterministic `FakeModelProvider` schema handlers.
  - Nightly real-model workflow enforces `cheap != strong`, `accuracy == 100%`, `citation_verification == 100%`, `abstentions >= 90%`, `faithfulness == 100%`, and `p95_latency_ms <= POLICY_BRAIN_P95_BUDGET_MS` (`20,000ms` default).

---

## Consequences

- Small tenants gain deterministic exact cosine recall (`>= 90%` / `100%`) without maintaining per-tenant partial HNSW indexes, while large tenants benefit from `pgvector >= 0.8` iterative HNSW scanning with zero GUC leakage across pooled transactions.
- AI telemetry is live in Langfuse 5.2.0 while enforcing a zero-PII boundary across SDK masking, OTel span attribute scrubbing, and `staging`/`production` startup config validation.
- Regressions in numeric grounding, citation accuracy, bilingual intent routing, or real-model tail latency fail automated CI/nightly gates immediately.
