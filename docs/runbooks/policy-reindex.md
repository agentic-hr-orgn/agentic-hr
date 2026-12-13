# Policy Document Atomic Re-Index Runbook (`P2-40`)

## Purpose

Use `apps/api/scripts/reindex_policy_documents.py` whenever a chunker upgrade (`CHUNKER_VERSION` bump) or token-budget tightening leaves previously indexed `policy_documents` with stale chunks (missing/older `chunker_version` or `token_count > DEFAULT_MAX_TOKENS`).

## Guarantees

1. **Zero search downtime**: Active policies (`lifecycle_status = 'active'`, `ingestion_status = 'indexed'`) stay live and queryable via `search_policy` while new chunks and embeddings are computed off-transaction.
2. **Compute-then-swap isolation**: Phase 1 snapshots `updated_at` and pages; Phase 2 runs `chunk_policy_document` off-loop and computes only unseen `content_hash` embeddings via `ModelGateway.embed_texts`; Phase 3 swaps `policy_chunks` and `policy_chunk_embeddings` in one short transaction while preserving `ingestion_status` (`indexed` or `needs_review`).
3. **Concurrency & lock safety**: Phase 3 acquires a signed 64-bit `pg_try_advisory_xact_lock` and `SELECT ... FOR UPDATE`. If the lock is contended or `doc.updated_at` changed mid-compute, `ReindexConflictError` aborts the swap cleanly and the CLI records the document under `skipped_contended`.
4. **Zero-PII CLI telemetry**: Output prints tenant UUIDs, document UUIDs, and integer counters only.

## Pre-Flight Checklist

- Confirm Alembic head is at `0027` or later: `Set-Location apps/api; uv run alembic current; Set-Location ../..`
- Ensure `POLICY_PARSE_ISOLATION=subprocess` in staging/production environments.
- Confirm `DATABASE_URL` and `MIGRATION_DATABASE_URL` are configured for the target environment.

## Rollout Procedure

### 1. Dry-Run Inspection (No Writes)

```powershell
uv run --package agentic-hr-api python apps/api/scripts/reindex_policy_documents.py --all-tenants --dry-run
```

Verify the reported `stale_found` and `would_reindex` counts match expectations.

### 2. Single-Tenant Canary

Pick one canary tenant UUID from the dry-run output and run:

```powershell
uv run --package agentic-hr-api python apps/api/scripts/reindex_policy_documents.py --tenant-id <CANARY_TENANT_UUID>
```

Verify the canary tenant returns `failed=0` and re-run `--dry-run` on that tenant to confirm `stale_found=0`.

### 3. Batched Fleet Rollout

Run across all tenants in bounded batches using `--limit`:

```powershell
uv run --package agentic-hr-api python apps/api/scripts/reindex_policy_documents.py --all-tenants --limit 50
```

Repeat until `--all-tenants --dry-run` reports `stale_found=0` (excluding any `skipped_contended` documents actively undergoing edits, which can be retried once idle).

## Post-Run Verification

- Check `audit_logs` for `action = 'policy_document.reindexed'` entries with `old_chunk_count`, `new_chunk_count`, `reused_from_cache`, and `newly_embedded`.
- Re-run `--all-tenants --dry-run` to confirm zero stale documents remain.

## Failure & Contention Handling

- **`skipped_contended > 0`**: Another worker held the per-document advisory lock or updated the policy during Phase 2 compute. Re-run the CLI after the concurrent upload/edit completes; the operation is idempotent and safely reuses cached embeddings by `content_hash`.
- **`failed > 0`**: Inspect application logs by `document_id` and `error_class` (for example transient embedding gateway timeout or oversized chunk `ChunkSizeError`). Fix the underlying limit or transient outage and re-run; partial swaps never occur because Phase 3 runs inside a single atomic transaction.
