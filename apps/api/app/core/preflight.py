"""
Production Startup Preflight Verifier for Agentic HR Core (P2-55).

Invocable via `python -m app.core.preflight` (automatically executed by `apps/api/Dockerfile`
when `PREFLIGHT=true`, which defaults to `true` in `staging` and `production` for `api`/`worker`).

Emits a single secret-free JSON report to stdout and exits `0` only when every check passes:
1. `settings`: validates Settings invariants.
2. `kek_registry`: validates `KeyRegistry.from_settings()` (key count & active key ID only).
3. `db_role`: rejects `SUPERUSER` or `BYPASSRLS` in `staging`/`production` via `pg_roles`.
4. `db_rls_and_grants`: asserts Forced RLS on all tenant tables and zero `TRUNCATE` grants.
5. `db_extensions`: asserts `vector` and `pg_trgm` extensions are installed.
6. `alembic_head`: asserts live `public.alembic_version` matches code Alembic head(s).
7. `redis`: bounded Redis `PING`.
8. `object_storage`: strictly read/head-only reachability check (zero directory creation or writes).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings, settings
from app.core.encryption import KeyConfigurationError, KeyRegistry
from app.core.redis import check_redis_health, close_redis
from app.core.schema_invariants import (
    APP_ROLE_NAME,
    check_all_schema_invariants,
    check_no_truncate_grants,
)
from app.db.session import get_expected_alembic_heads
from app.services.object_storage import (
    GcsObjectStorage,
    LocalDiskStorage,
    S3ObjectStorage,
    get_object_storage,
)

_REQUIRED_EXTENSIONS: tuple[str, ...] = ("vector", "pg_trgm")
_PREFLIGHT_TIMEOUT_SECONDS = 5.0


def _check_settings(cfg: Settings) -> dict[str, Any]:
    try:
        cfg._enforce_production_security_guards()
        return {"ok": True, "environment": cfg.ENVIRONMENT}
    except Exception as exc:
        return {"ok": False, "error_class": type(exc).__name__, "reason": "settings_invalid"}


def _check_kek_registry() -> dict[str, Any]:
    try:
        registry = KeyRegistry.from_settings()
        return {
            "ok": True,
            "active_key_id": registry.active_key_id,
            "key_count": len(registry.key_ids),
        }
    except KeyConfigurationError as exc:
        return {"ok": False, "error_class": type(exc).__name__, "reason": "kek_invalid"}
    except Exception as exc:
        return {"ok": False, "error_class": type(exc).__name__, "reason": "kek_check_error"}


async def _check_db_and_alembic(cfg: Settings) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    app_engine = create_async_engine(cfg.DATABASE_URL, poolclass=NullPool, echo=False)
    mig_engine = (
        create_async_engine(cfg.MIGRATION_DATABASE_URL, poolclass=NullPool, echo=False)
        if cfg.MIGRATION_DATABASE_URL
        else None
    )
    try:
        async with asyncio.timeout(_PREFLIGHT_TIMEOUT_SECONDS):
            async with app_engine.connect() as conn:
                results["db_role"] = await _check_db_role(conn, cfg)
                results["db_rls_and_grants"] = await _check_rls_and_grants(conn)
                results["db_extensions"] = await _check_extensions(conn)
                if mig_engine is not None:
                    async with mig_engine.connect() as mig_conn:
                        results["alembic_head"] = await _check_alembic_head(mig_conn)
                else:
                    results["alembic_head"] = await _check_alembic_head(conn)
    except Exception as exc:
        err_entry = {
            "ok": False,
            "error_class": type(exc).__name__,
            "reason": "db_unreachable_or_failed",
        }
        for key in ("db_role", "db_rls_and_grants", "db_extensions", "alembic_head"):
            results.setdefault(key, dict(err_entry))
    finally:
        await app_engine.dispose()
        if mig_engine is not None:
            await mig_engine.dispose()

    return results


async def _check_db_role(conn: AsyncConnection, cfg: Settings) -> dict[str, Any]:
    row = (
        await conn.execute(
            text(
                "SELECT current_user, rolsuper, rolbypassrls "
                "FROM pg_catalog.pg_roles WHERE rolname = current_user;"
            )
        )
    ).first()
    if row is None:
        return {"ok": False, "reason": "role_lookup_empty"}

    role_name = str(row[0])
    is_super = bool(row[1])
    is_bypass = bool(row[2])
    privileged = is_super or is_bypass
    ok = True if cfg.is_non_production else (not privileged)
    return {
        "ok": ok,
        "role": role_name,
        "rolsuper": is_super,
        "rolbypassrls": is_bypass,
        **({"reason": "privileged_role_forbidden"} if not ok else {}),
    }


async def _check_rls_and_grants(conn: AsyncConnection) -> dict[str, Any]:
    """Delegates all Criterion 9 live-schema invariants to `app.core.schema_invariants`."""
    current_user_val = (await conn.execute(text("SELECT current_user;"))).scalar_one_or_none()
    active_role = str(current_user_val) if current_user_val else APP_ROLE_NAME
    report = await check_all_schema_invariants(conn, role_name=APP_ROLE_NAME)

    trunc_violations = list(report.truncate_grants)
    if active_role != APP_ROLE_NAME:
        trunc_violations.extend(await check_no_truncate_grants(conn, role_name=active_role))

    unforced = [v.object_name.removeprefix("public.") for v in report.unforced_rls]
    trunc_tables = sorted({v.object_name.removeprefix("public.") for v in trunc_violations})

    extra_violation_counts = {
        "policy_violation_count": len(report.missing_with_check),
        "view_violation_count": len(report.insecure_views),
        "append_only_violation_count": len(report.append_only_grants),
        "trigger_violation_count": len(report.attendance_lock_trigger),
        "security_definer_violation_count": len(report.security_definer_search_path),
        "app_role_violation_count": len(report.app_role_attributes),
    }
    ok = report.ok and len(trunc_tables) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "unforced_table_count": len(unforced),
        "truncate_grant_count": len(trunc_tables),
        **extra_violation_counts,
    }
    if unforced:
        payload["unforced_tables"] = unforced[:20]
    if trunc_tables:
        payload["truncate_tables"] = trunc_tables[:20]
    if not ok:
        payload["reason"] = "rls_or_grant_violation"
    return payload


async def _check_extensions(conn: AsyncConnection) -> dict[str, Any]:
    rows = (
        await conn.execute(
            text("SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_trgm');")
        )
    ).fetchall()
    installed = sorted(str(r[0]) for r in rows)
    missing = [ext for ext in _REQUIRED_EXTENSIONS if ext not in installed]
    return {
        "ok": len(missing) == 0,
        "installed": installed,
        **({"missing": missing, "reason": "missing_extensions"} if missing else {}),
    }


async def _check_alembic_head(conn: AsyncConnection) -> dict[str, Any]:
    expected = list(get_expected_alembic_heads())
    rows = (await conn.execute(text("SELECT version_num FROM public.alembic_version;"))).fetchall()
    current = sorted(str(r[0]) for r in rows)
    ok = bool(expected) and set(current) == set(expected)
    return {
        "ok": ok,
        "current_heads": current,
        "expected_heads": expected,
        **({"reason": "alembic_head_mismatch"} if not ok else {}),
    }


async def _check_redis() -> dict[str, Any]:
    try:
        redis_ok = await check_redis_health()
        return {
            "ok": bool(redis_ok),
            **({"reason": "redis_unavailable"} if not redis_ok else {}),
        }
    except Exception as exc:
        return {"ok": False, "error_class": type(exc).__name__, "reason": "redis_unavailable"}


async def _check_object_storage(cfg: Settings) -> dict[str, Any]:
    """Strictly read/head-only object storage reachability probe (zero writes, zero mkdir)."""
    try:
        async with asyncio.timeout(_PREFLIGHT_TIMEOUT_SECONDS):
            provider = get_object_storage(cfg.STORAGE_BACKEND)
            if isinstance(provider, LocalDiskStorage):
                base_root = (
                    provider._explicit_root
                    if provider._explicit_root is not None
                    else Path(
                        os.environ.get("AGENTIC_HR_LOCAL_STORAGE_ROOT")
                        or (Path(__file__).resolve().parents[4] / ".local_storage")
                    )
                )
                probe_path = base_root
                while not probe_path.exists() and probe_path.parent != probe_path:
                    probe_path = probe_path.parent
                readable = probe_path.exists() and os.access(probe_path, os.R_OK)
                return {
                    "ok": readable,
                    "backend": "local",
                    "root_exists": base_root.exists(),
                    **({"reason": "storage_unreadable"} if not readable else {}),
                }
            if isinstance(provider, S3ObjectStorage):
                client = provider._get_client()
                await asyncio.to_thread(client.head_bucket, Bucket=provider.bucket)
                return {"ok": True, "backend": "s3"}
            if isinstance(provider, GcsObjectStorage):
                client = provider._get_client()
                await asyncio.to_thread(
                    client.get_bucket, provider.bucket, timeout=provider.timeout
                )
                return {"ok": True, "backend": "gcs"}
            return {"ok": provider.backend_name == "memory", "backend": provider.backend_name}
    except Exception as exc:
        return {
            "ok": False,
            "backend": cfg.STORAGE_BACKEND,
            "error_class": type(exc).__name__,
            "reason": "storage_unreachable",
        }


async def run_preflight(*, settings_obj: Settings | None = None) -> dict[str, Any]:
    """Executes all preflight checks and returns a secret-free structured status dict."""
    cfg = settings_obj or settings
    checks: dict[str, dict[str, Any]] = {}
    checks["settings"] = _check_settings(cfg)
    checks["kek_registry"] = _check_kek_registry()
    db_checks = await _check_db_and_alembic(cfg)
    checks.update(db_checks)
    checks["redis"] = await _check_redis()
    checks["object_storage"] = await _check_object_storage(cfg)

    all_ok = all(bool(entry.get("ok")) for entry in checks.values())
    return {
        "ok": all_ok,
        "status": "ok" if all_ok else "failed",
        "environment": cfg.ENVIRONMENT,
        "checks": checks,
    }


def main() -> None:
    async def _run_and_cleanup() -> dict[str, Any]:
        try:
            return await run_preflight()
        finally:
            await close_redis()

    report = asyncio.run(_run_and_cleanup())
    print(json.dumps(report, sort_keys=True))
    if not report["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
