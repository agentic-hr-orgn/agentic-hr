"""
Safe PostgreSQL migration helpers for Alembic revisions (> 0027).

Provides:
- `create_index_concurrently` / `drop_index_concurrently` executing inside Alembic's
  `autocommit_block()` with strict identifier validation and `pg_index.indisvalid` cleanup.
- `apply_migration_lock_timeout` configuring session-level `SET lock_timeout` before
  `context.begin_transaction()` so `autocommit_block()` retains the timeout and owns
  Alembic's transaction lifecycle cleanly.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import TextClause

from alembic import op
from app.core.config import settings

logger = logging.getLogger("agentic_hr.db.migrations")

SAFE_PG_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_FORBIDDEN_SQL_TOKENS: tuple[str, ...] = (";", "--", "/*", "*/")


def validate_pg_identifier(value: str, label: str) -> str:
    """Validates a PostgreSQL identifier against `^[a-z_][a-z0-9_]{0,62}$`."""
    if not isinstance(value, str) or not SAFE_PG_IDENTIFIER_RE.fullmatch(value):
        raise ValueError(
            f"Invalid PostgreSQL {label} '{value}': must match {SAFE_PG_IDENTIFIER_RE.pattern}"
        )
    return value


def _validate_sql_fragment(fragment: str, label: str) -> str:
    """Validates an expression or WHERE SQL fragment against forbidden comment/statement tokens."""
    if not isinstance(fragment, str):
        raise TypeError(f"PostgreSQL {label} must be a non-empty SQL string.")
    cleaned = fragment.strip()
    if not cleaned:
        raise ValueError(f"PostgreSQL {label} must not be empty.")
    for token in _FORBIDDEN_SQL_TOKENS:
        if token in cleaned:
            raise ValueError(f"PostgreSQL {label} contains forbidden token '{token}'.")
    return cleaned


def apply_migration_lock_timeout(
    connection: Connection,
    lock_timeout_ms: int | None = None,
) -> None:
    """
    Applies session-level `SET lock_timeout` on the migration connection.

    Never uses `SET LOCAL` (which clears when `autocommit_block()` commits). Immediately
    commits SQLAlchemy 2.0's autobegin transaction so Alembic's `context.begin_transaction()`
    retains ownership of `MigrationContext._transaction` for `autocommit_block()`.
    """
    raw_ms = settings.MIGRATION_LOCK_TIMEOUT_MS if lock_timeout_ms is None else lock_timeout_ms
    if isinstance(raw_ms, bool) or not isinstance(raw_ms, int) or raw_ms < 0:
        raise ValueError(f"lock_timeout_ms must be a non-negative integer; got {raw_ms!r}")

    literal = "0" if raw_ms == 0 else f"{raw_ms}ms"
    connection.exec_driver_sql(f"SET lock_timeout = '{literal}'")
    if connection.in_transaction():
        connection.commit()


def _query_index_valid(bind: Connection, schema: str, index_name: str) -> bool | None:
    """Returns `pg_index.indisvalid` for `(schema, index_name)` or `None` if absent."""
    row = bind.execute(
        text(
            "SELECT i.indisvalid "
            "FROM pg_catalog.pg_index i "
            "JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :index_name"
        ),
        {"schema": schema, "index_name": index_name},
    ).scalar_one_or_none()
    if row is None:
        return None
    return bool(row)


def _drop_index_concurrently_online(schema: str, index_name: str) -> None:
    ddl = f"DROP INDEX CONCURRENTLY IF EXISTS {schema}.{index_name}"
    with op.get_context().autocommit_block():
        op.get_bind().exec_driver_sql(ddl)


def create_index_concurrently(
    index_name: str,
    table_name: str,
    columns: Sequence[str | TextClause],
    *,
    unique: bool = False,
    where: str | TextClause | None = None,
    using: str | None = None,
    schema: str = "public",
) -> None:
    """
    Creates a PostgreSQL index concurrently inside `op.get_context().autocommit_block()`
    and verifies `pg_index.indisvalid == True`, dropping any `INVALID` index automatically.
    """
    safe_index = validate_pg_identifier(index_name, "index_name")
    safe_table = validate_pg_identifier(table_name, "table_name")
    safe_schema = validate_pg_identifier(schema, "schema")
    safe_using = validate_pg_identifier(using, "using") if using is not None else None

    if isinstance(columns, (str, bytes)) or not columns:
        raise ValueError(
            "columns must be a non-empty sequence of column names or TextClause expressions."
        )

    formatted_cols: list[str] = []
    for col in columns:
        if isinstance(col, str):
            formatted_cols.append(validate_pg_identifier(col, "column"))
        elif isinstance(col, TextClause):
            formatted_cols.append(_validate_sql_fragment(col.text, "column expression"))
        else:
            raise TypeError(
                f"Unsupported column entry {col!r}: expected identifier str or sqlalchemy.text()."
            )

    where_sql = ""
    if where is not None:
        raw_where = where.text if isinstance(where, TextClause) else where
        where_sql = f" WHERE {_validate_sql_fragment(raw_where, 'where clause')}"

    unique_sql = "UNIQUE " if unique else ""
    using_sql = f" USING {safe_using}" if safe_using is not None else ""
    cols_sql = ", ".join(formatted_cols)
    ddl = (
        f"CREATE {unique_sql}INDEX CONCURRENTLY IF NOT EXISTS "
        f"{safe_index} ON {safe_schema}.{safe_table}"
        f"{using_sql} ({cols_sql}){where_sql}"
    )

    migration_ctx = op.get_context()
    if migration_ctx.as_sql:
        with migration_ctx.autocommit_block():
            op.execute(ddl)
        return

    bind = op.get_bind()
    try:
        with migration_ctx.autocommit_block():
            bind.exec_driver_sql(ddl)
    except Exception:
        try:
            if _query_index_valid(bind, safe_schema, safe_index) is False:
                logger.warning(
                    "Concurrent index build failed mid-flight and left INVALID index %s.%s; "
                    "dropping concurrently.",
                    safe_schema,
                    safe_index,
                )
                _drop_index_concurrently_online(safe_schema, safe_index)
        except Exception as cleanup_exc:
            logger.error(
                "Failed to clean up INVALID index %s.%s after build error: %s",
                safe_schema,
                safe_index,
                cleanup_exc,
            )
        raise

    is_valid = _query_index_valid(bind, safe_schema, safe_index)
    if is_valid is not True:
        _drop_index_concurrently_online(safe_schema, safe_index)
        raise RuntimeError(
            f"Concurrent index '{safe_schema}.{safe_index}' failed validation "
            f"(indisvalid={is_valid}) and was dropped -- check data uniqueness or lock contention."
        )


def drop_index_concurrently(index_name: str, *, schema: str = "public") -> None:
    """Drops a PostgreSQL index concurrently inside `op.get_context().autocommit_block()`."""
    safe_index = validate_pg_identifier(index_name, "index_name")
    safe_schema = validate_pg_identifier(schema, "schema")
    ddl = f"DROP INDEX CONCURRENTLY IF EXISTS {safe_schema}.{safe_index}"

    migration_ctx = op.get_context()
    with migration_ctx.autocommit_block():
        if migration_ctx.as_sql:
            op.execute(ddl)
        else:
            op.get_bind().exec_driver_sql(ddl)
