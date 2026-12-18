# Database Migration Safety & Operations Runbook

## 1. Safe-DDL Rules for Revisions `> 0027`

All Alembic migrations after baseline revision `0027` are guarded by `apps/api/tests/test_migration_safety.py` to prevent table-locking outages on live PostgreSQL 16 tables:

1. **Indexes on Existing Tables Must Be Concurrent:**
   - Use `create_index_concurrently(...)` and `drop_index_concurrently(...)` from `app.db.migration_helpers`.
   - Both execute inside `op.get_context().autocommit_block()` and validate identifiers strictly against `^[a-z_][a-z0-9_]{0,62}$`.
   - Plain `op.create_index` / `op.drop_index` is permitted **only** on tables created by `op.create_table` in the same migration file.
2. **Adding Columns to Existing Tables:**
   - `op.add_column` on an existing table must either keep `nullable=True` or provide a constant `server_default` (PostgreSQL 11+ metadata-only fast default).
   - Never add `nullable=False` without `server_default` on an existing table; backfill in batches before adding a `NOT NULL` constraint.
3. **Adding `CHECK` or `FOREIGN KEY` Constraints on Existing Tables:**
   - Add the constraint with `NOT VALID` first (acquires only `SHARE UPDATE EXCLUSIVE` on the referenced/target table without scanning existing rows).
   - Follow with a separate `ALTER TABLE ... VALIDATE CONSTRAINT ...` statement.

## 2. Migration Lock Timeout (`MIGRATION_LOCK_TIMEOUT_MS`)

- `Settings.MIGRATION_LOCK_TIMEOUT_MS` defaults to `5000` (`5000ms`), configured at the **session level** in `apps/api/alembic/env.py` via `apply_migration_lock_timeout`.
- Session-level `SET lock_timeout` (never `SET LOCAL`) ensures the timeout survives `autocommit_block()` transactions, and `apply_migration_lock_timeout` commits SQLAlchemy 2.0's autobegin transaction before `context.begin_transaction()` so Alembic retains ownership of `MigrationContext._transaction`.

## 3. Recovering From an `INVALID` Concurrent Index

`CREATE INDEX CONCURRENTLY` cannot run inside a transaction and may leave an `INVALID` index (`pg_index.indisvalid = false`) if interrupted (for example, duplicate values on a `UNIQUE` build, deadlock, or manual cancellation). `create_index_concurrently` automatically drops `INVALID` indexes when detected, but if a process is killed with `SIGKILL` mid-build:

1. Inspect invalid indexes on the target schema:
   ```sql
   SELECT n.nspname AS schema_name,
          c.relname AS index_name,
          t.relname AS table_name,
          i.indisvalid
   FROM pg_catalog.pg_index i
   JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
   JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
   JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
   WHERE NOT i.indisvalid
     AND n.nspname = 'public';
   ```
2. Drop each invalid index concurrently (never `DROP INDEX` without `CONCURRENTLY`):
   ```sql
   DROP INDEX CONCURRENTLY IF EXISTS public.<invalid_index_name>;
   ```
3. Resolve the underlying cause (clean duplicate rows for unique indexes or clear long-running blockers), then re-run `uv run alembic upgrade head`.

## 4. Handling `lock_timeout` (`55P03`) & Scheduling Maintenance Windows

If a migration fails with PostgreSQL `LockNotAvailableError` (`canceling statement due to lock timeout`, SQLSTATE `55P03`), an active transaction is holding a conflicting lock:

1. **Inspect active blockers** in `pg_stat_activity` and `pg_locks` (`WHERE wait_event_type = 'Lock'` or `state = 'idle in transaction'`). Wait for batch jobs or terminate stale idle-in-transaction sessions if safe.
2. **Schedule a low-traffic maintenance window** when DDL genuinely requires a brief metadata lock (`ACCESS EXCLUSIVE` during `ALTER TABLE` or `DROP TABLE`) on high-write tables:
   - Announce the maintenance window and drain/pause background workers (`Temporal` / `OutboxPublisherWorker`) and API writes.
   - Override `MIGRATION_LOCK_TIMEOUT_MS=30000` (or `0` only under an explicit maintenance window) for that single `alembic upgrade head` run, then restore `MIGRATION_LOCK_TIMEOUT_MS=5000` immediately afterward.
