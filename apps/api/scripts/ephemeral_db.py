"""
Ephemeral PostgreSQL test database lifecycle manager for Agentic HR Core (P2-04).

CRITICAL INVARIANT:
This module MUST NOT import any ``app.*`` module at module top level so callers
(such as ``tests/conftest.py`` and Prompt 6.4 Playwright E2E scripts) can bind
``DATABASE_URL`` and ``MIGRATION_DATABASE_URL`` before ``app.core.config`` and
``app.db.session`` instantiate their module-level singletons.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import asyncpg
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
API_DIR = REPO_ROOT / "apps" / "api"
logger = logging.getLogger("agentic_hr.ephemeral_db")


def _load_provision_db_roles() -> ModuleType:
    """Loads repo-root scripts/provision_db_roles.py without colliding with apps/api/scripts."""
    module_name = "_agentic_hr_provision_db_roles"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    target = REPO_ROOT / "scripts" / "provision_db_roles.py"
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load provision_db_roles helper from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _read_env_fallback(env_path: Path) -> dict[str, str]:
    result: dict[str, str] = _load_provision_db_roles()._read_env_fallback(env_path)
    return result


def normalize_asyncpg_url(raw_url: str) -> str:
    result: str = _load_provision_db_roles().normalize_asyncpg_url(raw_url)
    return result


def validate_role_password(env_var_name: str, password: str | None) -> str:
    result: str = _load_provision_db_roles().validate_role_password(env_var_name, password)
    return result


DB_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
PROTECTED_DB_NAMES: frozenset[str] = frozenset({"postgres", "template0", "template1", "agentic_hr"})
LOCAL_DB_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


def _assert_local_db_host(raw_url: str, *, label: str = "database URL") -> None:
    """
    Fails closed unless the target database URL points strictly to a loopback host
    (`localhost`, `127.0.0.1`, or `::1`), preventing destructive DDL on remote clusters.
    """
    try:
        parsed = make_url(raw_url)
    except Exception as exc:
        raise RuntimeError(
            f"Refusing ephemeral DB operation: unable to parse {label} ({type(exc).__name__})."
        ) from None
    host = (parsed.host or "").strip().lower().strip("[]")
    if host not in LOCAL_DB_HOSTS:
        raise RuntimeError(
            f"Refusing ephemeral DB operation on non-local host '{host or '<empty>'}' ({label}). "
            "Only localhost, 127.0.0.1, and ::1 are permitted."
        )


CROSS_COMPANY_CLERK_USER_ID = "user_test_candidate2_06"
DEFAULT_CROSS_COMPANY_EMAIL = "candidate2@acme-tech.example"
_EMBEDDED_TS_RE = re.compile(r"_(\d{8}t\d{6}z)_[0-9a-f]{8}$")
_SEED_EMAIL_ENV_VARS: tuple[str, ...] = (
    "SEED_OWNER_EMAIL",
    "SEED_RECRUITER_EMAIL",
    "SEED_HM_EMAIL",
    "SEED_EMPLOYEE_EMAIL",
    "SEED_CANDIDATE1_EMAIL",
    "SEED_CANDIDATE2_EMAIL",
    "SEED_GLOBEX_OWNER_EMAIL",
)
_DEFAULT_TEST_FIELD_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


@dataclass(frozen=True)
class EphemeralDb:
    """Metadata and connection URLs for an isolated ephemeral test database."""

    name: str
    app_url: str
    migrator_url: str
    admin_url: str
    pre_seed_tenant_count: int


def validate_db_identifier(name: str) -> str:
    """Validates a PostgreSQL database identifier against a strict lowercase regex."""
    cleaned = name.strip()
    if not DB_IDENTIFIER_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid PostgreSQL database identifier '{name}'. "
            "Must match ^[a-z_][a-z0-9_]{{0,62}}$."
        )
    return cleaned


def _resolve_base_urls(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Resolves base migrator/app SQLAlchemy URLs from process env with .env fallback."""
    env_map = os.environ if environ is None else environ
    file_vals = _read_env_fallback(REPO_ROOT / ".env")

    def _get(key: str) -> str | None:
        raw = env_map.get(key)
        if raw is not None and raw.strip():
            return raw.strip()
        fallback = file_vals.get(key)
        if fallback is not None and fallback.strip():
            return fallback.strip()
        return None

    migrator_raw = _get("MIGRATION_DATABASE_URL") or _get("PROVISION_ADMIN_URL")
    app_raw = _get("DATABASE_URL")
    if not migrator_raw:
        raise RuntimeError(
            "MIGRATION_DATABASE_URL (or PROVISION_ADMIN_URL) must be set in env or .env "
            "to manage ephemeral test databases."
        )
    if not app_raw:
        raise RuntimeError(
            "DATABASE_URL must be set in env or .env to manage ephemeral test databases."
        )
    return migrator_raw, app_raw, file_vals


def _replace_database_name(
    sqlalchemy_url: str, db_name: str, *, drivername: str | None = None
) -> str:
    parsed = make_url(sqlalchemy_url)
    kwargs: dict[str, Any] = {"database": db_name}
    if drivername is not None:
        kwargs["drivername"] = drivername
    return parsed.set(**kwargs).render_as_string(hide_password=False)


def _generate_db_name(prefix: str) -> str:
    cleaned_prefix = validate_db_identifier(prefix.strip().lower())
    stamp = datetime.now(UTC).strftime("%Y%m%dt%H%M%Sz")
    suffix = secrets.token_hex(4)
    candidate = f"{cleaned_prefix}_{stamp}_{suffix}"
    if len(candidate) > 63:
        max_prefix = 63 - len(stamp) - len(suffix) - 2
        if max_prefix < 1:
            raise ValueError(f"Prefix '{prefix}' cannot fit in 63-char PostgreSQL identifier.")
        candidate = f"{cleaned_prefix[:max_prefix]}_{stamp}_{suffix}"
    return validate_db_identifier(candidate)


def _extract_role_password(
    env_key: str,
    fallback_url: str,
    file_vals: Mapping[str, str],
) -> str | None:
    raw = os.environ.get(env_key, "").strip() or file_vals.get(env_key, "").strip()
    if raw:
        return raw
    parsed = make_url(fallback_url)
    if parsed.password and parsed.password.strip():
        return parsed.password.strip()
    return None


async def _ensure_cluster_roles(
    admin_conn: asyncpg.Connection,
    *,
    app_url: str,
    migrator_url: str,
    file_vals: Mapping[str, str],
    db_name: str | None = None,
) -> None:
    """
    Guarantees cluster-global roles ``agentic_hr_migrator`` and ``agentic_hr_app`` exist
    with LOGIN and configured passwords before running Alembic migrations on an ephemeral DB.
    """
    _assert_local_db_host(app_url, label="DATABASE_URL")
    _assert_local_db_host(migrator_url, label="MIGRATION_DATABASE_URL")
    app_pw = _extract_role_password("DB_APP_PASSWORD", app_url, file_vals)
    migrator_pw = _extract_role_password("DB_MIGRATOR_PASSWORD", migrator_url, file_vals)

    for role_name, raw_pw in (
        ("agentic_hr_migrator", migrator_pw),
        ("agentic_hr_app", app_pw),
    ):
        exists = await admin_conn.fetchval(
            "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = $1",
            role_name,
        )
        if not exists:
            create_ddl = await admin_conn.fetchval(
                "SELECT format('CREATE ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS', $1::text)",
                role_name,
            )
            if not isinstance(create_ddl, str) or not create_ddl.startswith("CREATE ROLE "):
                raise RuntimeError(f"Unexpected DDL returned creating role '{role_name}'.")
            await admin_conn.execute(create_ddl)

        if raw_pw is not None:
            try:
                validated_pw = validate_role_password(
                    "DB_APP_PASSWORD" if role_name == "agentic_hr_app" else "DB_MIGRATOR_PASSWORD",
                    raw_pw,
                )
            except ValueError:
                validated_pw = raw_pw
            alter_ddl = await admin_conn.fetchval(
                "SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD %L', "
                "$1::text, $2::text)",
                role_name,
                validated_pw,
            )
            if not isinstance(alter_ddl, str) or not alter_ddl.startswith("ALTER ROLE "):
                raise RuntimeError(f"Unexpected DDL returned altering role '{role_name}'.")
            await admin_conn.execute(alter_ddl)

    if db_name is not None:
        safe_db = validate_db_identifier(db_name)
        for role_name in ("agentic_hr_migrator", "agentic_hr_app"):
            grant_ddl = await admin_conn.fetchval(
                "SELECT format('GRANT CONNECT ON DATABASE %I TO %I', $1::text, $2::text)",
                safe_db,
                role_name,
            )
            if isinstance(grant_ddl, str) and grant_ddl.startswith("GRANT CONNECT "):
                await admin_conn.execute(grant_ddl)


async def ensure_cross_company_user_conn(
    admin_conn: asyncpg.Connection,
    email: str = DEFAULT_CROSS_COMPANY_EMAIL,
) -> str:
    """
    Idempotently ensures the synthetic cross-company test user (``user_test_candidate2_06``)
    and its two memberships (Acme ``employee`` + Globex ``manager`` / ``is_hr_head=True``)
    exist in the target test database.
    """
    normalized_email = email.strip().lower()
    user_id = await admin_conn.fetchval(
        "SELECT id FROM public.users WHERE clerk_user_id = $1;",
        CROSS_COMPANY_CLERK_USER_ID,
    )
    if user_id is None:
        user_id = await admin_conn.fetchval(
            """
            INSERT INTO public.users (email, clerk_user_id, name)
            VALUES ($1, $2, 'Imran Cross-Company Candidate Two')
            ON CONFLICT (clerk_user_id) DO UPDATE SET email = EXCLUDED.email
            RETURNING id;
            """,
            normalized_email,
            CROSS_COMPANY_CLERK_USER_ID,
        )

    tenant_rows = await admin_conn.fetch(
        "SELECT id, clerk_org_id FROM public.tenants WHERE clerk_org_id IN ($1, $2);",
        "org_acme_tech_01",
        "org_globex_corp_02",
    )
    tenants = {r["clerk_org_id"]: r["id"] for r in tenant_rows}
    if "org_acme_tech_01" not in tenants or "org_globex_corp_02" not in tenants:
        raise RuntimeError(
            "Database missing seed companies (org_acme_tech_01 or org_globex_corp_02)"
        )

    role_rows = await admin_conn.fetch(
        "SELECT id, role_key FROM public.roles WHERE role_key IN ('employee', 'manager');"
    )
    roles = {r["role_key"]: r["id"] for r in role_rows}
    if "employee" not in roles or "manager" not in roles:
        raise RuntimeError("Database missing required system roles ('employee', 'manager').")

    membership_specs = (
        ("org_acme_tech_01", "employee", False, False),
        ("org_globex_corp_02", "manager", True, False),
    )
    for org_id, role_key, is_hr_head, is_payroll_admin in membership_specs:
        existing_mem = await admin_conn.fetchval(
            """
            SELECT id FROM public.memberships
            WHERE tenant_id = $1::uuid AND user_id = $2::uuid;
            """,
            tenants[org_id],
            user_id,
        )
        if existing_mem is None:
            await admin_conn.execute(
                """
                INSERT INTO public.memberships (
                    tenant_id, user_id, role_id, is_hr_head, is_payroll_admin, status
                )
                VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, 'active')
                ON CONFLICT DO NOTHING;
                """,
                tenants[org_id],
                user_id,
                roles[role_key],
                is_hr_head,
                is_payroll_admin,
            )

    return str(user_id)


def _run_alembic_upgrade(app_url: str, migrator_url: str) -> None:
    child_env = os.environ.copy()
    child_env["ENVIRONMENT"] = "test"
    child_env["USE_FAKE_INTEGRATIONS"] = "true"
    child_env["DATABASE_URL"] = app_url
    child_env["MIGRATION_DATABASE_URL"] = migrator_url
    child_env["CLERK_AUTHORIZED_PARTY"] = ""
    child_env["DEV_CLERK_ORG_FALLBACK"] = "false"
    child_env["AUTH_EMAIL_LINKING_ENABLED"] = "false"
    child_env.pop("LANGFUSE_TRACING_ENABLED", None)
    if not child_env.get("FIELD_ENCRYPTION_KEY", "").strip():
        child_env["FIELD_ENCRYPTION_KEY"] = _DEFAULT_TEST_FIELD_KEY
    for seed_var in _SEED_EMAIL_ENV_VARS:
        child_env.pop(seed_var, None)

    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(API_DIR),
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"alembic upgrade head failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


async def _seed_target_database(
    migrator_url: str,
    *,
    include_cross_company_test_user: bool,
    keep_seed_env_cleared: bool,
) -> None:
    saved_seed_vars: dict[str, str] = {}
    for var in _SEED_EMAIL_ENV_VARS:
        if var in os.environ:
            saved_seed_vars[var] = os.environ.pop(var)

    try:
        if str(API_DIR) not in sys.path:
            sys.path.insert(0, str(API_DIR))

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from scripts.seed import seed_database

        engine = create_async_engine(migrator_url, poolclass=NullPool)
        session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
        try:
            await seed_database(session_factory=session_factory)
        finally:
            await engine.dispose()

        if include_cross_company_test_user:
            conn = await asyncpg.connect(normalize_asyncpg_url(migrator_url))
            try:
                await ensure_cross_company_user_conn(conn)
            finally:
                await conn.close()
    finally:
        if not keep_seed_env_cleared:
            for var, value in saved_seed_vars.items():
                os.environ[var] = value


async def create_ephemeral_database(
    prefix: str = "agentic_hr_test",
    seed: bool = True,
    include_cross_company_test_user: bool = True,
    *,
    bind_process_env: bool = True,
    db_name: str | None = None,
    reuse_existing: bool = False,
) -> EphemeralDb:
    """
    Creates an isolated PostgreSQL database from ``template0``, ensures cluster roles exist,
    runs Alembic ``upgrade head``, asserts pre-seed tenant count == 0 (when freshly created),
    optionally seeds synthetic data + cross-company test user, and binds process env vars.
    """
    base_migrator_url, base_app_url, file_vals = _resolve_base_urls()
    _assert_local_db_host(base_migrator_url, label="MIGRATION_DATABASE_URL")
    _assert_local_db_host(base_app_url, label="DATABASE_URL")

    target_name = (
        validate_db_identifier(db_name) if db_name is not None else _generate_db_name(prefix)
    )
    if target_name in PROTECTED_DB_NAMES:
        raise ValueError(f"Refusing to create or overwrite protected database '{target_name}'.")

    admin_url = _replace_database_name(base_migrator_url, "postgres", drivername="postgresql")
    _assert_local_db_host(admin_url, label="admin_url")
    migrator_url = _replace_database_name(base_migrator_url, target_name)
    app_url = _replace_database_name(base_app_url, target_name)

    created_new_db = False
    admin_conn = await asyncpg.connect(normalize_asyncpg_url(admin_url))
    lock_acquired = False
    try:
        # Serialize cluster-global role/catalog mutations (pg_authid) across concurrent
        # ephemeral database migrations to prevent PostgreSQL "tuple concurrently updated".
        await admin_conn.execute(
            "SELECT pg_advisory_lock(hashtext('agentic_hr_ephemeral_db_bootstrap'));"
        )
        lock_acquired = True

        exists = await admin_conn.fetchval(
            "SELECT 1 FROM pg_catalog.pg_database WHERE datname = $1;",
            target_name,
        )
        if not exists:
            await admin_conn.execute(f'CREATE DATABASE "{target_name}" TEMPLATE template0;')
            created_new_db = True
        elif not reuse_existing:
            raise RuntimeError(f"Ephemeral database '{target_name}' already exists.")

        await _ensure_cluster_roles(
            admin_conn,
            app_url=base_app_url,
            migrator_url=base_migrator_url,
            file_vals=file_vals,
            db_name=target_name,
        )

        await asyncio.to_thread(_run_alembic_upgrade, app_url, migrator_url)
    except Exception:
        if created_new_db:
            try:
                await admin_conn.execute(f'DROP DATABASE IF EXISTS "{target_name}" WITH (FORCE);')
            except Exception as drop_exc:
                logger.warning(
                    "Failed to clean up partial ephemeral DB '%s' (%s).",
                    target_name,
                    type(drop_exc).__name__,
                )
        raise
    finally:
        if lock_acquired:
            try:
                await admin_conn.execute(
                    "SELECT pg_advisory_unlock(hashtext('agentic_hr_ephemeral_db_bootstrap'));"
                )
            except Exception as unlock_exc:
                logger.warning(
                    "Failed to release ephemeral DB bootstrap advisory lock (%s).",
                    type(unlock_exc).__name__,
                )
        await admin_conn.close()

    # Re-apply CONNECT grant cleanly after migrations
    check_conn = await asyncpg.connect(normalize_asyncpg_url(migrator_url))
    try:
        pre_seed_tenant_count = int(
            await check_conn.fetchval("SELECT COUNT(*) FROM public.tenants;")
        )
    finally:
        await check_conn.close()

    if not reuse_existing and pre_seed_tenant_count != 0:
        raise RuntimeError(
            f"Expected empty pre-seed database '{target_name}', found {pre_seed_tenant_count} tenants."
        )

    if bind_process_env:
        os.environ["DATABASE_URL"] = app_url
        os.environ["MIGRATION_DATABASE_URL"] = migrator_url
        os.environ["ENVIRONMENT"] = "test"
        os.environ["USE_FAKE_INTEGRATIONS"] = "true"
        os.environ.setdefault("CLERK_AUTHORIZED_PARTY", "")
        if not os.environ.get("FIELD_ENCRYPTION_KEY", "").strip():
            os.environ["FIELD_ENCRYPTION_KEY"] = _DEFAULT_TEST_FIELD_KEY
        for var in _SEED_EMAIL_ENV_VARS:
            os.environ.pop(var, None)

    if seed:
        await _seed_target_database(
            migrator_url,
            include_cross_company_test_user=include_cross_company_test_user,
            keep_seed_env_cleared=bind_process_env,
        )

    return EphemeralDb(
        name=target_name,
        app_url=app_url,
        migrator_url=migrator_url,
        admin_url=admin_url,
        pre_seed_tenant_count=pre_seed_tenant_count,
    )


async def drop_ephemeral_database(db_name: str, admin_url: str | None = None) -> None:
    """Terminates active connections and force-drops an ephemeral database safely."""
    safe_name = validate_db_identifier(db_name)
    if safe_name in PROTECTED_DB_NAMES:
        raise ValueError(f"Refusing to drop protected database '{safe_name}'.")

    if admin_url is None:
        base_migrator_url, _base_app_url, _file_vals = _resolve_base_urls()
        admin_url = _replace_database_name(base_migrator_url, "postgres", drivername="postgresql")
    _assert_local_db_host(admin_url, label="admin_url")

    conn = await asyncpg.connect(normalize_asyncpg_url(admin_url))
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{safe_name}" WITH (FORCE);')
    finally:
        await conn.close()


def _parse_embedded_timestamp(db_name: str) -> datetime | None:
    match = _EMBEDDED_TS_RE.search(db_name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dt%H%M%Sz").replace(tzinfo=UTC)
    except ValueError:
        return None


async def drop_stale_databases(
    prefix: str = "agentic_hr_test",
    admin_url: str | None = None,
    older_than_hours: float = 24.0,
) -> list[str]:
    """Sweeps leftover ephemeral databases matching ``<prefix>_%`` older than ``older_than_hours``."""
    safe_prefix = validate_db_identifier(prefix.strip().lower())
    if admin_url is None:
        base_migrator_url, _base_app_url, _file_vals = _resolve_base_urls()
        admin_url = _replace_database_name(base_migrator_url, "postgres", drivername="postgresql")
    _assert_local_db_host(admin_url, label="admin_url")

    cutoff = datetime.now(UTC) - timedelta(hours=max(0.0, float(older_than_hours)))
    dropped: list[str] = []

    conn = await asyncpg.connect(normalize_asyncpg_url(admin_url))
    try:
        try:
            rows = await conn.fetch(
                """
                SELECT
                    datname,
                    (pg_stat_file('base/' || oid || '/PG_VERSION')).modification AS mtime
                FROM pg_catalog.pg_database
                WHERE datname LIKE $1
                  AND datname <> current_database()
                ORDER BY datname;
                """,
                f"{safe_prefix}_%",
            )
        except asyncpg.exceptions.InsufficientPrivilegeError:
            rows = await conn.fetch(
                """
                SELECT datname, NULL::timestamptz AS mtime
                FROM pg_catalog.pg_database
                WHERE datname LIKE $1
                  AND datname <> current_database()
                ORDER BY datname;
                """,
                f"{safe_prefix}_%",
            )

        for row in rows:
            db_name = str(row["datname"])
            if db_name in PROTECTED_DB_NAMES or not DB_IDENTIFIER_RE.fullmatch(db_name):
                continue
            created_at = _parse_embedded_timestamp(db_name) or row["mtime"]
            if created_at is None:
                continue
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if created_at < cutoff:
                await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);')
                dropped.append(db_name)
    finally:
        await conn.close()

    return dropped
