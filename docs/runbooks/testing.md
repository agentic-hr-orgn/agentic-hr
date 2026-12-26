# Backend Testing & Offline-Hermetic Execution Runbook

This runbook documents the Sprint 6 hermetic backend testing setup introduced for `P2-04`, `P2-05`, and `P3-51`.

## 1. Ephemeral Hermetic Test Databases (`P2-04`)

By default, `pytest` creates a fresh, isolated PostgreSQL database (`agentic_hr_test_<timestamp>_<hex>`) from `template0`, ensures cluster-global roles (`agentic_hr_migrator`, `agentic_hr_app`) exist, applies Alembic migrations (`0001` -> `head`), verifies pre-seed tenant count is `0`, seeds synthetic Acme Tech / Globex Corp data (plus the test-only cross-company user `user_test_candidate2_06` via `ensure_cross_company_user()`), and force-drops the database on teardown via `DROP DATABASE IF EXISTS ... WITH (FORCE)`.

### Environment Variables

| Variable | Values / Default | Purpose |
| :--- | :--- | :--- |
| `TEST_DB_MODE` | `ephemeral` (default), `reuse`, `external` | Selects database lifecycle mode before `app.*` imports. |
| `TEST_DB_NAME` | `<identifier>` | Required when `TEST_DB_MODE=reuse` to reuse a specific scratch DB without dropping it. |
| `TEST_DB_KEEP` | `0` (default), `1` | Keeps the ephemeral database after `pytest_sessionfinish` for post-mortem SQL inspection. |

### Stale Database Cleanup

On session start in `ephemeral` mode, `apps/api/scripts/ephemeral_db.py` automatically sweeps leftover `agentic_hr_test_*` databases older than 24 hours.

To inspect leftover ephemeral databases manually:

```powershell
@"
import asyncio, asyncpg
from scripts.ephemeral_db import _resolve_base_urls, _replace_database_name, normalize_asyncpg_url
async def main():
    m, _, _ = _resolve_base_urls()
    url = normalize_asyncpg_url(_replace_database_name(m, "postgres", drivername="postgresql"))
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch("SELECT datname FROM pg_database WHERE datname LIKE 'agentic_hr_test_%' ORDER BY datname")
        for row in rows:
            print(row["datname"])
    finally:
        await conn.close()
asyncio.run(main())
"@ | uv run --package agentic-hr-api python -
```

### Tenant Factory for All New Tests (Stage 8+)

Do **not** hardcode legacy seed identities (`org_acme_tech_01`, `org_globex_corp_02`, `user_test_*`) in new tests. `apps/api/tests/test_hermetic_environment.py` enforces a frozen 7-file allowlist (`LEGACY_SEED_DEPENDENT_TESTS`).

Use the fixtures exported from `apps/api/tests/support/tenant_factory.py` instead:

```python
async def test_feature(async_client, ephemeral_tenant, isolated_outsider):
    resp = await async_client.get("/api/v1/auth/me", headers=ephemeral_tenant.headers_for("owner"))
    assert resp.status_code == 200
```

`ephemeral_tenant.cleanup()` atomically deletes tenant rows—including rows protected by `trg_audit_logs_immutable`, `trg_leave_ledger_immutable`, and `trg_enforce_attendance_month_lock` (using transactional `ALTER TABLE ... DISABLE/ENABLE TRIGGER`, never `session_replication_role = 'replica'`)—and verifies all three triggers remain enabled.

## 2. Offline-Hermetic Cached Temporal Test Server (`P2-05`)

All Temporal workflow tests MUST route through `apps/api/tests/support/temporal_env.py` (`start_time_skipping_env()` / `start_dev_server_env()`). Direct `WorkflowEnvironment.start_time_skipping()` or `WorkflowEnvironment.start_local()` calls are blocked by `apps/api/tests/test_temporal_helper_usage.py`.

### One-Time Local Prefetch

```powershell
uv run --package agentic-hr-api python apps/api/scripts/prefetch_temporal_test_server.py
```

The binary is stored under `.cache/temporal-test-server/` (git-ignored). In CI, `.github/workflows/ci.yml` caches this directory with `actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0` keyed by OS and the `temporalio` version pinned in `uv.lock`.

### Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `TEMPORAL_TEST_OFFLINE` | unset | When `1`/`true`/`yes`, prohibits downloads on cache miss and fails immediately with the prefetch command. |
| `TEMPORAL_TEST_SERVER_CACHE_DIR` | `<repo>/.cache/temporal-test-server` | Overrides cache directory location. |
| `TEMPORAL_TEST_SERVER_PATH` | unset | Explicit path to a pre-installed Temporal test server binary. |
| `TEMPORAL_DEV_SERVER_PATH` | unset | Explicit path to a pre-installed Temporal CLI dev server binary. |

## 3. Running Offline, Socket-Restricted & Random-Order Suites

### Standard Offline Hermetic Run (PowerShell)

```powershell
$env:TEMPORAL_TEST_OFFLINE='1'
uv run --package agentic-hr-api pytest apps/api/tests -q --disable-socket --allow-hosts=127.0.0.1,localhost,::1 -o faulthandler_timeout=60
Remove-Item Env:TEMPORAL_TEST_OFFLINE
```

Loopback hosts `127.0.0.1,localhost,::1` are allowed so IPv4/IPv6 connections to PostgreSQL, Redis, the local Temporal test server, and Windows `asyncio` self-pipes succeed while all external network traffic is blocked immediately.

### Reproducing Order-Dependent Failures

```powershell
$env:TEMPORAL_TEST_OFFLINE='1'
uv run --package agentic-hr-api pytest apps/api/tests -q --random-order --random-order-seed=6101 --disable-socket --allow-hosts=127.0.0.1,localhost,::1 -o faulthandler_timeout=60
Remove-Item Env:TEMPORAL_TEST_OFFLINE
```

## 4. Planner GUC Safety (`P3-51`)

Tests that inspect PostgreSQL query plans (such as `apps/api/tests/test_outbox_leave_uniqueness.py`) must:

1. Seed enough synthetic rows (`>= 500`) to give the planner realistic statistics.
2. Execute `ANALYZE <table>;` outside the transaction.
3. Scope `SET LOCAL enable_seqscan = off;` / `SET LOCAL enable_bitmapscan = off;` inside an explicit `BEGIN ... ROLLBACK` block (`ROLLBACK` in `finally:`).
4. Assert `EXPLAIN (FORMAT JSON)` plan trees structurally rather than fragile text substring matching.
5. Verify `SHOW enable_seqscan;` and `SHOW enable_bitmapscan;` return `"on"` on the same connection after rollback.

## 5. Dev Seed Identity Separation

`apps/api/scripts/seed.py` does **not** create the cross-company test user `user_test_candidate2_06`. Test sessions inject it exclusively via `ensure_cross_company_user()` in `apps/api/tests/isolation_harness.py` / `apps/api/scripts/ephemeral_db.py`.
