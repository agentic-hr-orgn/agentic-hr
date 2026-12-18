"""
Migration Safety, Concurrent Index Helper & Lock Timeout Tests (P3-14).

Enforces zero-downtime DDL rules for every Alembic revision > "0027":
1. AST/SQL linter verifying concurrent index creation/dropping, nullable/server_default
   on new columns, and two-step NOT VALID + VALIDATE CONSTRAINT on existing tables.
2. Negative and positive self-tests (including docstrings/comments and newly created tables).
3. Unit tests for `app.db.migration_helpers` identifier validation, lock_timeout, and
   `indisvalid=False` / mid-build exception auto-cleanup.
4. Functional PostgreSQL 10,000-row scratch-table concurrency test proving plain `CREATE INDEX`
   times out under an uncommitted writer lock while `create_index_concurrently` allows
   concurrent writers without blocking and builds a valid index cleanly.
"""

from __future__ import annotations

import ast
import asyncio
import re
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import asyncpg
import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.db.migration_helpers import (
    apply_migration_lock_timeout,
    create_index_concurrently,
    drop_index_concurrently,
    validate_pg_identifier,
)
from tests.isolation_harness import MIGRATION_DB_URL

BASELINE_MAX_REVISION = "0027"
ALLOWED: dict[str, str] = {}

_ALEMBIC_VERSIONS_DIR = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_ALEMBIC_INI_PATH = Path(__file__).resolve().parent.parent / "alembic.ini"
_ALEMBIC_SCRIPT_DIR = Path(__file__).resolve().parent.parent / "alembic"

_CREATE_TABLE_SQL_RE = re.compile(
    r"\bCREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?",
    re.IGNORECASE,
)
_CREATE_INDEX_SQL_RE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?\s+)?"
    r"ON\s+(?:ONLY\s+)?(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?",
    re.IGNORECASE,
)
_DROP_INDEX_SQL_RE = re.compile(
    r"\bDROP\s+INDEX\s+(CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?"
    r"(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?",
    re.IGNORECASE,
)
_ADD_COLUMN_SQL_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?\s+"
    r"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.+)",
    re.IGNORECASE | re.DOTALL,
)
_ADD_CONSTRAINT_SQL_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?\s+"
    r"ADD\s+CONSTRAINT\s+\"?([a-z_][a-z0-9_]*)\"?\s+(CHECK|FOREIGN\s+KEY)\b(.*)",
    re.IGNORECASE | re.DOTALL,
)
_VALIDATE_CONSTRAINT_SQL_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:[a-z_][a-z0-9_]*\.)?\"?([a-z_][a-z0-9_]*)\"?\s+"
    r"VALIDATE\s+CONSTRAINT\s+\"?([a-z_][a-z0-9_]*)\"?",
    re.IGNORECASE,
)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _normalize_ident(raw: str) -> str:
    cleaned = raw.strip().strip('"').lower()
    if "." in cleaned:
        cleaned = cleaned.split(".")[-1].strip('"')
    return cleaned


def _strip_sql_comments(sql: str) -> str:
    no_block = _SQL_BLOCK_COMMENT_RE.sub(" ", sql)
    return _SQL_LINE_COMMENT_RE.sub(" ", no_block)


def _extract_str_constant(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("__EXPR__")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_str_constant(node.left)
        right = _extract_str_constant(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.Call):
        func_name = _get_call_name(node.func)
        if func_name in ("text", "sa.text") and node.args:
            return _extract_str_constant(node.args[0])
    return None


def _get_call_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parent = _get_call_name(func.value)
        return f"{parent}.{func.attr}" if parent else func.attr
    return ""


def _get_kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_bool_constant(node: ast.AST | None, expected: bool) -> bool:
    return isinstance(node, ast.Constant) and node.value is expected


def _is_none_constant(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _collect_docstring_expr_ids(tree: ast.AST) -> set[int]:
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstring_ids.add(id(first))
    return docstring_ids


def _extract_revision_from_source(source: str) -> str | None:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "revision":
                    return _extract_str_constant(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "revision"
        ):
            return _extract_str_constant(node.value)
    return None


def lint_migration_source(source: str, *, filename: str = "<memory>") -> list[str]:
    """
    AST + SQL safety linter for Alembic migrations (> BASELINE_MAX_REVISION).

    Ignores docstrings and Python/SQL comments. Allows non-concurrent index DDL and
    single-step constraints on tables created by `op.create_table` / `CREATE TABLE` in the
    same migration file (both `upgrade()` and `downgrade()`). Recognizes
    `create_index_concurrently` and `drop_index_concurrently` as compliant.
    """
    tree = ast.parse(source, filename=filename)
    docstring_ids = _collect_docstring_expr_ids(tree)

    tables_created: set[str] = set()
    indexes_on_new_tables: set[str] = set()
    validated_constraints: set[tuple[str, str]] = set()
    validated_names: set[str] = set()
    raw_sql_calls: list[tuple[int, str]] = []
    op_calls: list[ast.Call] = []

    def _visit(node: ast.AST) -> None:
        if id(node) in docstring_ids:
            return
        if isinstance(node, ast.Call):
            op_calls.append(node)
            call_name = _get_call_name(node.func)
            if call_name == "op.create_table":
                tbl_node = node.args[0] if node.args else _get_kwarg(node, "table_name")
                tbl_name = _extract_str_constant(tbl_node)
                if tbl_name:
                    tables_created.add(_normalize_ident(tbl_name))
            elif call_name in ("op.execute", "execute", "exec_driver_sql") or call_name.endswith(
                (".execute", ".exec_driver_sql")
            ):
                sql_text = _extract_str_constant(node.args[0]) if node.args else None
                if sql_text:
                    cleaned_sql = _strip_sql_comments(sql_text)
                    raw_sql_calls.append((node.lineno, cleaned_sql))
                    for m in _CREATE_TABLE_SQL_RE.finditer(cleaned_sql):
                        tables_created.add(_normalize_ident(m.group(1)))
                    for m in _VALIDATE_CONSTRAINT_SQL_RE.finditer(cleaned_sql):
                        t_name = _normalize_ident(m.group(1))
                        c_name = _normalize_ident(m.group(2))
                        validated_constraints.add((t_name, c_name))
                        validated_names.add(c_name)
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(tree)

    # Second pass to know which indexes were created on tables born in this file
    for call in op_calls:
        call_name = _get_call_name(call.func)
        if call_name == "op.create_index":
            idx_node = call.args[0] if len(call.args) >= 1 else _get_kwarg(call, "index_name")
            tbl_node = call.args[1] if len(call.args) >= 2 else _get_kwarg(call, "table_name")
            idx_name = _extract_str_constant(idx_node)
            tbl_name = _extract_str_constant(tbl_node)
            if idx_name and tbl_name and _normalize_ident(tbl_name) in tables_created:
                indexes_on_new_tables.add(_normalize_ident(idx_name))
    for _lineno, cleaned_sql in raw_sql_calls:
        for stmt in cleaned_sql.split(";"):
            m = _CREATE_INDEX_SQL_RE.search(stmt)
            if m and m.group(2) and _normalize_ident(m.group(3)) in tables_created:
                indexes_on_new_tables.add(_normalize_ident(m.group(2)))

    violations: list[str] = []

    for call in op_calls:
        call_name = _get_call_name(call.func)
        lineno = getattr(call, "lineno", 0)

        if call_name in ("create_index_concurrently", "drop_index_concurrently"):
            continue

        if call_name == "op.create_index":
            tbl_node = call.args[1] if len(call.args) >= 2 else _get_kwarg(call, "table_name")
            tbl_name = _extract_str_constant(tbl_node)
            is_concurrent = _is_bool_constant(_get_kwarg(call, "postgresql_concurrently"), True)
            if not is_concurrent and (
                tbl_name is None or _normalize_ident(tbl_name) not in tables_created
            ):
                violations.append(
                    f"{filename}:{lineno}: op.create_index on existing table "
                    f"'{tbl_name or '<dynamic>'}' must use create_index_concurrently()"
                )

        elif call_name == "op.drop_index":
            tbl_node = _get_kwarg(call, "table_name")
            idx_node = call.args[0] if call.args else _get_kwarg(call, "index_name")
            tbl_name = _extract_str_constant(tbl_node)
            idx_name = _extract_str_constant(idx_node)
            is_concurrent = _is_bool_constant(_get_kwarg(call, "postgresql_concurrently"), True)
            created_here = (
                tbl_name is not None and _normalize_ident(tbl_name) in tables_created
            ) or (idx_name is not None and _normalize_ident(idx_name) in indexes_on_new_tables)
            if not is_concurrent and not created_here:
                violations.append(
                    f"{filename}:{lineno}: op.drop_index '{idx_name or '<dynamic>'}' on "
                    "existing table must use drop_index_concurrently()"
                )

        elif call_name == "op.add_column":
            tbl_node = call.args[0] if call.args else _get_kwarg(call, "table_name")
            col_node = call.args[1] if len(call.args) >= 2 else _get_kwarg(call, "column")
            tbl_name = _extract_str_constant(tbl_node)
            if (
                tbl_name is None or _normalize_ident(tbl_name) not in tables_created
            ) and isinstance(col_node, ast.Call):
                nullable_kw = _get_kwarg(col_node, "nullable")
                server_default_kw = _get_kwarg(col_node, "server_default")
                if _is_bool_constant(nullable_kw, False) and (
                    server_default_kw is None or _is_none_constant(server_default_kw)
                ):
                    violations.append(
                        f"{filename}:{lineno}: op.add_column on existing table "
                        f"'{tbl_name or '<dynamic>'}' sets nullable=False without server_default"
                    )

        elif call_name in ("op.create_check_constraint", "op.create_foreign_key"):
            c_node = call.args[0] if call.args else _get_kwarg(call, "constraint_name")
            tbl_kw_name = (
                "table_name" if call_name == "op.create_check_constraint" else "source_table"
            )
            tbl_node = call.args[1] if len(call.args) > 1 else _get_kwarg(call, tbl_kw_name)
            c_name = _extract_str_constant(c_node)
            tbl_name = _extract_str_constant(tbl_node)
            if tbl_name is None or _normalize_ident(tbl_name) not in tables_created:
                not_valid = _is_bool_constant(_get_kwarg(call, "postgresql_not_valid"), True)
                has_validate = bool(
                    c_name
                    and tbl_name
                    and (_normalize_ident(tbl_name), _normalize_ident(c_name))
                    in validated_constraints
                )
                if not (not_valid and has_validate):
                    violations.append(
                        f"{filename}:{lineno}: {call_name} on existing table "
                        f"'{tbl_name or '<dynamic>'}' must use NOT VALID followed by "
                        "ALTER TABLE ... VALIDATE CONSTRAINT"
                    )

    for lineno, cleaned_sql in raw_sql_calls:
        for raw_stmt in cleaned_sql.split(";"):
            stmt = raw_stmt.strip()
            if not stmt:
                continue

            m_ci = _CREATE_INDEX_SQL_RE.search(stmt)
            if m_ci:
                concurrently_kw = m_ci.group(1)
                tbl_name = _normalize_ident(m_ci.group(3))
                if not concurrently_kw and tbl_name not in tables_created:
                    violations.append(
                        f"{filename}:{lineno}: raw CREATE INDEX on existing table '{tbl_name}' "
                        "must use CONCURRENTLY (or create_index_concurrently)"
                    )

            m_di = _DROP_INDEX_SQL_RE.search(stmt)
            if m_di:
                concurrently_kw = m_di.group(1)
                idx_name = _normalize_ident(m_di.group(2))
                if not concurrently_kw and idx_name not in indexes_on_new_tables:
                    violations.append(
                        f"{filename}:{lineno}: raw DROP INDEX '{idx_name}' on existing table "
                        "must use CONCURRENTLY (or drop_index_concurrently)"
                    )

            m_ac = _ADD_COLUMN_SQL_RE.search(stmt)
            if m_ac:
                tbl_name = _normalize_ident(m_ac.group(1))
                col_def = m_ac.group(2)
                if (
                    tbl_name not in tables_created
                    and re.search(r"\bNOT\s+NULL\b", col_def, re.IGNORECASE)
                    and not re.search(r"\bDEFAULT\b", col_def, re.IGNORECASE)
                ):
                    violations.append(
                        f"{filename}:{lineno}: raw ALTER TABLE ADD COLUMN NOT NULL without "
                        f"DEFAULT on existing table '{tbl_name}'"
                    )

            m_con = _ADD_CONSTRAINT_SQL_RE.search(stmt)
            if m_con:
                tbl_name = _normalize_ident(m_con.group(1))
                c_name = _normalize_ident(m_con.group(2))
                c_tail = m_con.group(4)
                if tbl_name not in tables_created:
                    has_not_valid = bool(re.search(r"\bNOT\s+VALID\b", c_tail, re.IGNORECASE))
                    has_validate = (tbl_name, c_name) in validated_constraints or (
                        c_name in validated_names
                    )
                    if not (has_not_valid and has_validate):
                        violations.append(
                            f"{filename}:{lineno}: raw ADD CONSTRAINT '{c_name}' on existing table "
                            f"'{tbl_name}' must specify NOT VALID and a separate VALIDATE CONSTRAINT"
                        )

    return violations


def test_existing_migrations_respect_baseline_and_future_revisions_pass_lint() -> None:
    """Verifies BASELINE_MAX_REVISION='0027', ALLOWED={}, and lints all revisions > '0027'."""
    assert BASELINE_MAX_REVISION == "0027"
    assert ALLOWED == {}

    files = sorted(_ALEMBIC_VERSIONS_DIR.glob("*.py"))
    revisions: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        rev = _extract_revision_from_source(source)
        assert rev is not None, f"Missing revision variable in {path.name}"
        revisions.append(rev)
        if rev > BASELINE_MAX_REVISION and rev not in ALLOWED:
            violations = lint_migration_source(source, filename=path.name)
            assert not violations, f"Unsafe DDL in {path.name}: {violations}"

    assert BASELINE_MAX_REVISION in revisions


def test_lint_negative_and_positive_self_tests() -> None:
    """Proves every lint rule fires on planted unsafe DDL and ignores docstrings/new tables."""
    # 1. Non-concurrent op.create_index on existing table
    bad_op_create = (
        '"""CREATE INDEX fake_doc ON employees (email);"""\n'
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.create_index("ix_emp_email", "employees", ["email"])\n'
    )
    assert any("op.create_index" in v for v in lint_migration_source(bad_op_create))

    # 2. Non-concurrent op.drop_index on existing table
    bad_op_drop = (
        "from alembic import op\n"
        "def downgrade():\n"
        '    op.drop_index("ix_emp_email", table_name="employees")\n'
    )
    assert any("op.drop_index" in v for v in lint_migration_source(bad_op_drop))

    # 3. Non-concurrent raw CREATE INDEX and DROP INDEX
    bad_raw_idx = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("CREATE UNIQUE INDEX uq_emp_x ON public.employees (email)")\n'
        "def downgrade():\n"
        '    op.execute("DROP INDEX IF EXISTS public.uq_emp_x")\n'
    )
    raw_idx_violations = lint_migration_source(bad_raw_idx)
    assert any("CREATE INDEX" in v for v in raw_idx_violations)
    assert any("DROP INDEX" in v for v in raw_idx_violations)

    # 4. op.add_column nullable=False without server_default
    bad_add_col = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.add_column("employees", sa.Column("badge", sa.String(32), nullable=False))\n'
    )
    assert any(
        "nullable=False without server_default" in v for v in lint_migration_source(bad_add_col)
    )

    # 5. Constraints without NOT VALID + VALIDATE CONSTRAINT
    bad_constraints = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.create_check_constraint("ck_emp_age", "employees", "age > 0")\n'
        '    op.create_foreign_key("fk_emp_dept", "employees", "departments", ["department_id"], ["id"])\n'
        '    op.execute("ALTER TABLE public.employees ADD CONSTRAINT ck_two CHECK (days >= 0)")\n'
    )
    c_violations = lint_migration_source(bad_constraints)
    assert any("create_check_constraint" in v for v in c_violations)
    assert any("create_foreign_key" in v for v in c_violations)
    assert any("ADD CONSTRAINT 'ck_two'" in v for v in c_violations)

    # 6. NOT VALID without separate VALIDATE CONSTRAINT must still fail
    missing_validate = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("ALTER TABLE public.employees ADD CONSTRAINT ck_nv CHECK (days >= 0) NOT VALID")\n'
    )
    assert any("VALIDATE CONSTRAINT" in v for v in lint_migration_source(missing_validate))

    # 7. Positive compliant migration: new table + concurrent helpers + safe add_column + 2-step constraint + docstring/comments
    good_migration = (
        '"""\n'
        "Docstring mentioning CREATE INDEX bad_idx ON employees (id) and ADD CONSTRAINT ck_doc CHECK (true).\n"
        '"""\n'
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "from app.db.migration_helpers import create_index_concurrently, drop_index_concurrently\n"
        "def upgrade():\n"
        "    # Comment: DROP INDEX old_idx; ALTER TABLE employees ADD COLUMN x text NOT NULL;\n"
        '    op.create_table("new_items", sa.Column("id", sa.Integer, primary_key=True), sa.Column("code", sa.String(32)))\n'
        '    op.create_index("ix_new_items_code", "new_items", ["code"])\n'
        '    op.execute("CREATE INDEX ix_new_items_raw ON public.new_items (id)")\n'
        '    create_index_concurrently("ix_employees_badge", "employees", ["badge"])\n'
        '    op.add_column("employees", sa.Column("badge", sa.String(32), nullable=False, server_default=sa.text("\'\'")))\n'
        '    op.execute("ALTER TABLE public.employees ADD CONSTRAINT ck_badge_len CHECK (length(badge) >= 0) NOT VALID")\n'
        '    op.execute("ALTER TABLE public.employees VALIDATE CONSTRAINT ck_badge_len")\n'
        "def downgrade():\n"
        '    drop_index_concurrently("ix_employees_badge")\n'
        '    op.drop_index("ix_new_items_code", table_name="new_items")\n'
        '    op.execute("DROP INDEX IF EXISTS public.ix_new_items_raw")\n'
        '    op.drop_table("new_items")\n'
    )
    assert lint_migration_source(good_migration) == []


def test_migration_helpers_validation_and_invalid_index_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies identifier regex, fragment checks, lock_timeout, and INVALID index auto-drop."""
    assert validate_pg_identifier("ix_valid_idx_01", "index_name") == "ix_valid_idx_01"
    for bad_ident in ("", "BadUpper", "1leading_digit", "has-dash", "a;DROP TABLE x", "a" * 64):
        with pytest.raises(ValueError):
            validate_pg_identifier(bad_ident, "index_name")

    # Bare string passed as columns or empty columns rejected
    with pytest.raises(ValueError):
        bad_args: tuple[str, str, object] = ("ix_ok", "tbl_ok", "email")
        create_index_concurrently(*bad_args)
    with pytest.raises(ValueError):
        create_index_concurrently("ix_ok", "tbl_ok", [])
    with pytest.raises(ValueError):
        create_index_concurrently("ix_ok", "tbl_ok", [sa.text("lower(email); DROP TABLE x")])
    with pytest.raises(ValueError):
        create_index_concurrently(
            "ix_ok", "tbl_ok", ["email"], where="deleted_at IS NULL -- comment"
        )
    with pytest.raises(ValueError):
        create_index_concurrently("ix_ok", "tbl_ok", ["email"], where="/* bad */ id > 0")

    # apply_migration_lock_timeout sets session GUC and commits autobegin transaction
    fake_conn = MagicMock()
    fake_conn.in_transaction.return_value = True
    apply_migration_lock_timeout(fake_conn, 5000)
    fake_conn.exec_driver_sql.assert_called_once_with("SET lock_timeout = '5000ms'")
    fake_conn.commit.assert_called_once()

    fake_conn_zero = MagicMock()
    fake_conn_zero.in_transaction.return_value = False
    apply_migration_lock_timeout(fake_conn_zero, 0)
    fake_conn_zero.exec_driver_sql.assert_called_once_with("SET lock_timeout = '0'")
    fake_conn_zero.commit.assert_not_called()

    with pytest.raises(ValueError):
        apply_migration_lock_timeout(fake_conn, -1)

    # Simulate indisvalid=False after build -> auto-drop + RuntimeError
    import app.db.migration_helpers as helpers_mod

    executed_sql: list[str] = []
    fake_bind = MagicMock()
    fake_bind.exec_driver_sql.side_effect = lambda sql: executed_sql.append(sql)
    fake_ctx = MagicMock()
    fake_ctx.as_sql = False

    class _FakeAutocommit:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    fake_ctx.autocommit_block.return_value = _FakeAutocommit()
    monkeypatch.setattr(helpers_mod.op, "get_context", lambda: fake_ctx)
    monkeypatch.setattr(helpers_mod.op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(helpers_mod, "_query_index_valid", lambda _b, _s, _n: False)

    with pytest.raises(RuntimeError, match="ix_broken_idx"):
        create_index_concurrently("ix_broken_idx", "employees", ["email"])
    assert any(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_broken_idx ON public.employees" in s
        for s in executed_sql
    )
    assert any("DROP INDEX CONCURRENTLY IF EXISTS public.ix_broken_idx" in s for s in executed_sql)

    # Simulate mid-build exception leaving an INVALID index -> auto-drop before re-raising
    executed_sql.clear()

    def _boom_on_create(sql: str) -> None:
        executed_sql.append(sql)
        if sql.startswith("CREATE "):
            raise RuntimeError("duplicate key value violates unique constraint")

    fake_bind.exec_driver_sql.side_effect = _boom_on_create
    with pytest.raises(RuntimeError, match="duplicate key"):
        create_index_concurrently("ix_mid_fail", "employees", ["email"], unique=True)
    assert any("DROP INDEX CONCURRENTLY IF EXISTS public.ix_mid_fail" in s for s in executed_sql)


@pytest.mark.asyncio
async def test_concurrent_index_lock_timeout_and_non_blocking_writers() -> None:
    """
    Functional PostgreSQL proof on a 10,000-row scratch table (dropped in finally:,
    never touching alembic/versions/ or alembic_version):
    1. Plain CREATE INDEX fails with LockNotAvailableError under lock_timeout=200ms while
       Connection B holds an uncommitted UPDATE (ROW EXCLUSIVE).
    2. create_index_concurrently runs through env.py's async run_sync + autocommit_block()
       without blocking Connection C's INSERT/UPDATE, then completes with indisvalid=True.
    3. Idempotent re-run, expression + WHERE partial index, and drop_index_concurrently succeed.
    """
    suffix = uuid.uuid4().hex[:8]
    scratch_table = f"_test_mig_safety_{suffix}"
    plain_index = f"ix_plain_{suffix}"
    conc_index = f"ix_conc_{suffix}"
    expr_index = f"ix_expr_{suffix}"
    mig_sqlalchemy_url = settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL

    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    conn_b = await asyncpg.connect(MIGRATION_DB_URL)
    conn_c = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            f"""
            CREATE TABLE public.{scratch_table} (
                id integer PRIMARY KEY,
                email text NOT NULL,
                val text NOT NULL
            );
            INSERT INTO public.{scratch_table} (id, email, val)
            SELECT g, 'user' || g || '@acme-tech.example', 'initial'
            FROM generate_series(1, 10000) AS g;
            """
        )

        # Connection B holds an uncommitted ROW EXCLUSIVE lock
        tx_b = conn_b.transaction()
        await tx_b.start()
        await conn_b.execute(f"UPDATE public.{scratch_table} SET val = 'held' WHERE id = 1;")

        # 1. Plain CREATE INDEX with 200ms lock_timeout MUST fail with LockNotAvailableError
        conn_a = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn_a.execute("SET lock_timeout = '200ms';")
            with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                await conn_a.execute(
                    f"CREATE INDEX {plain_index} ON public.{scratch_table} (email);"
                )
        finally:
            await conn_a.close()

        # 2. Start create_index_concurrently via Alembic EnvironmentContext + async run_sync
        alembic_cfg = Config(str(_ALEMBIC_INI_PATH))
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(_ALEMBIC_SCRIPT_DIR))
        script = ScriptDirectory.from_config(alembic_cfg)

        async def _run_helper_via_alembic(action_fn: object) -> None:
            engine = async_engine_from_config(
                {"sqlalchemy.url": mig_sqlalchemy_url},
                prefix="sqlalchemy.",
                poolclass=pool.NullPool,
            )
            try:
                async with engine.connect() as connection:

                    def _sync(sync_conn: sa.Connection) -> None:
                        apply_migration_lock_timeout(sync_conn, 0)

                        def _mig_fn(_rev: object, _ctx: object) -> list[object]:
                            assert callable(action_fn)
                            action_fn()
                            return []

                        with EnvironmentContext(alembic_cfg, script, fn=_mig_fn) as env_ctx:
                            env_ctx.configure(connection=sync_conn, target_metadata=None)
                            with env_ctx.begin_transaction():
                                env_ctx.run_migrations()

                    await connection.run_sync(_sync)
            finally:
                await engine.dispose()

        conc_task = asyncio.create_task(
            _run_helper_via_alembic(
                lambda: create_index_concurrently(conc_index, scratch_table, ["email"])
            )
        )

        # Wait briefly until CREATE INDEX CONCURRENTLY acquires ShareUpdateExclusiveLock
        lock_seen = False
        for _ in range(50):
            if conc_task.done():
                await conc_task
                break
            row = await admin_conn.fetchrow(
                """
                SELECT 1
                FROM pg_locks l
                JOIN pg_class c ON c.oid = l.relation
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = $1
                  AND l.mode = 'ShareUpdateExclusiveLock'
                  AND l.granted = true
                LIMIT 1;
                """,
                scratch_table,
            )
            if row is not None:
                lock_seen = True
                break
            await asyncio.sleep(0.05)

        assert lock_seen, (
            "Expected concurrent index build to hold ShareUpdateExclusiveLock while waiting"
        )

        # While CONCURRENTLY waits on Connection B, Connection C must write & commit without blocking
        tx_c = conn_c.transaction()
        await tx_c.start()
        await conn_c.execute(
            f"INSERT INTO public.{scratch_table} (id, email, val) "
            "VALUES (10001, 'writer_c@acme-tech.example', 'inserted');"
        )
        await conn_c.execute(
            f"UPDATE public.{scratch_table} SET val = 'updated_by_c' WHERE id = 2;"
        )
        await tx_c.commit()

        # Commit Connection B so Phase 2/3 of CREATE INDEX CONCURRENTLY finishes
        await tx_b.commit()
        await asyncio.wait_for(conc_task, timeout=15.0)

        is_valid = await admin_conn.fetchval(
            """
            SELECT i.indisvalid
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = $1;
            """,
            conc_index,
        )
        assert is_valid is True

        # 3. Idempotent re-run + partial expression index + drop_index_concurrently
        await _run_helper_via_alembic(
            lambda: create_index_concurrently(conc_index, scratch_table, ["email"])
        )
        await _run_helper_via_alembic(
            lambda: create_index_concurrently(
                expr_index,
                scratch_table,
                [sa.text("lower(email)")],
                unique=True,
                where="id > 100",
            )
        )
        expr_valid = await admin_conn.fetchval(
            """
            SELECT i.indisvalid
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = $1;
            """,
            expr_index,
        )
        assert expr_valid is True

        await _run_helper_via_alembic(lambda: drop_index_concurrently(conc_index))
        await _run_helper_via_alembic(lambda: drop_index_concurrently(conc_index))
        await _run_helper_via_alembic(lambda: drop_index_concurrently(expr_index))
        assert await admin_conn.fetchval(f"SELECT to_regclass('public.{conc_index}')") is None
        assert await admin_conn.fetchval(f"SELECT to_regclass('public.{expr_index}')") is None
    finally:
        for conn in (conn_b, conn_c):
            try:
                if conn.is_in_transaction():
                    await conn.execute("ROLLBACK;")
            finally:
                await conn.close()
        try:
            await admin_conn.execute(f"DROP TABLE IF EXISTS public.{scratch_table};")
        finally:
            await admin_conn.close()
