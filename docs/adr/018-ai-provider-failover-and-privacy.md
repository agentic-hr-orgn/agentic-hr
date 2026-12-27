# ADR 018: AI Secondary-Provider Failover, Circuit Breaker & DPA Privacy Gate

- **Status**: Decided (Amends ADR 003, ADR 007, and ADR 014)
- **Date**: 2026-12-27
- **Finding**: `P2-56`
- **Scope**: `ModelGateway` (`apps/api/app/core/model_gateway.py`), `Settings` (`apps/api/app/core/config.py`), `observability.py` (`apps/api/app/core/observability.py`), `run_stage7_eval.py`

---

## Context

Prior to Sprint 6 (`P2-56`), each `ModelGateway` chat tier (`cheap`, `strong`, `reasoning`) targeted a single configured provider. During transient vendor outages (`429`, `5xx`, timeouts, connection resets), requests exhausted primary retries and failed immediately, stalling Policy Brain answers and structured rubric workflows.

However, blindly adding cross-vendor failover introduces three severe risks:

1. **Cross-Vendor Data-Processing Boundary**: Routing prompts from Vendor A to Vendor B transmits operational data to a second sub-processor. Without contractual zero-data-retention / zero-training DPA confirmation, failover violates ADR 003 and ADR 007.
2. **Real PII Egress (`ModelRoute.PRIVATE`)**: Real sensitive HR PII (CNICs, bank accounts/IBANs, compensation) must never leave the private VPC endpoint.
3. **Incompatible Vector Spaces**: Embeddings from distinct models/vendors cannot be mixed in `public.policy_chunk_embeddings` (HNSW cosine index).

---

## Decision

### 1. Optional Per-Tier Fallback Trios & Validation

- Each non-private chat tier supports an optional fallback trio configured in environment variables:
  - `CHEAP_FALLBACK_PROVIDER`, `CHEAP_FALLBACK_MODEL_ID`, `CHEAP_FALLBACK_API_KEY`
  - `STRONG_FALLBACK_PROVIDER`, `STRONG_FALLBACK_MODEL_ID`, `STRONG_FALLBACK_API_KEY`
  - `REASONING_FALLBACK_PROVIDER`, `REASONING_FALLBACK_MODEL_ID`, `REASONING_FALLBACK_API_KEY`
- **All-3-or-None**: Partially configured trios fail startup validation.
- **Distinct Route**: A tier's fallback `(provider, model_id)` must differ from its primary `(provider, model_id)`.

### 2. Contractual Privacy Gate (`MODEL_FALLBACK_DATA_PROCESSING_ACK`)

- `MODEL_FALLBACK_DATA_PROCESSING_ACK` defaults to `false`.
- In `staging` and `production`, startup validation **fails closed** whenever any fallback trio is configured while `MODEL_FALLBACK_DATA_PROCESSING_ACK` is `false`.
- Operators may set `MODEL_FALLBACK_DATA_PROCESSING_ACK=true` only after verifying zero-data-retention and zero-training DPA coverage for **every** configured secondary provider.

### 3. Hard Exclusions (`ModelRoute.PRIVATE` & Embeddings)

- **`ModelRoute.PRIVATE`**: Has zero fallback environment variables; `ModelGateway.resolve_fallback_route(ModelRoute.PRIVATE)` unconditionally returns `None`, and `generate()` / `structured_output()` block failover on `PRIVATE`.
- **`embed_texts()`**: Strictly excluded from secondary-provider failover to preserve vector-space homogeneity.

### 4. Transient-Only Failover & Async Per-Tier Circuit Breaker

- Failover executes **only** after the primary provider exhausts retries on transient errors (`429`, `500`, `502`, `503`, `504`, timeouts, connection errors, `ModelRateLimitError`, `ModelTimeoutError`, transient `ModelProviderError`).
- Failover **never** triggers on `400`/`401`/`403`/`404`, invalid API keys, config errors, safety/content refusals, `ModelValidationError` (schema-repair exhaustion), or `ModelRouteUnavailableError`.
- Each failover-eligible tier maintains an async-safe in-process circuit breaker:
  - `MODEL_PRIMARY_CIRCUIT_THRESHOLD` (default `5`, range `1..50`) consecutive transient primary failures open the circuit for `MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS` (default `60.0`, range `1.0..600.0`).
  - While open, requests bypass the primary and route directly to the fallback (`primary_error_class="CircuitOpen"`).
  - After cooldown, **one** half-open probe request tests the primary (`max_retries=0`); success closes the circuit, while a transient failure immediately re-opens it and fails over.
- Fallback requests use bounded retries controlled by `MODEL_FALLBACK_MAX_RETRIES` (default `1`, range `0..3`).
- On dual primary + fallback failure, `ModelGateway` re-raises the **primary error class** annotated with sanitized fallback metadata (`fallback_attempted`, `fallback_error_class`, `fallback_provider`, `fallback_model_id`) so downstream handlers and `run_stage7_eval.py`'s `provider_error` isolation remain intact.

### 5. Privacy-Preserving Telemetry & Eval Integrity

- `ALLOWLISTED_LANGFUSE_KEYS` in `apps/api/app/core/observability.py` adds two scalar keys:
  - `fallback_used` (`bool`)
  - `primary_error_class` (exception class name or `"CircuitOpen"` only — zero error prose or prompt text)
- Both `InMemoryTraceSink` and Langfuse observations record the **actual** `provider` and `model_id` that produced the response.
- `run_stage7_eval.py` supports `--no-fallback` (bound via `model_fallback_disabled()`) and reports `fallback_calls` in Summary Metrics and per-route totals.
- `.github/workflows/nightly-real-eval.yml` passes `--no-fallback` so nightly quality and p95 latency gates measure the primary model directly without fallback masking regressions.

---

## Consequences

- Chat/synthesis availability survives single-vendor transient outages with bounded latency via the per-tier circuit breaker.
- Real HR PII (`PRIVATE`) and vector embeddings (`embed_texts`) remain strictly isolated from secondary external vendors.
- Staging/production cannot accidentally route prompts to an unapproved fallback sub-processor without explicit `MODEL_FALLBACK_DATA_PROCESSING_ACK=true`.
- Nightly evals stay honest about primary-model regressions via `--no-fallback`.
