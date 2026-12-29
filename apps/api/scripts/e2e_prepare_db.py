"""
Ephemeral E2E PostgreSQL database & test-only ASGI factory for Playwright live E2E runs (P2-15).

CRITICAL INVARIANTS:
- Zero top-level ``app.*`` imports so callers can bind ``DATABASE_URL`` /
  ``MIGRATION_DATABASE_URL`` / ``AGENTIC_HR_LOCAL_STORAGE_ROOT`` before ``app.core.config``
  and ``app.db.session`` instantiate singletons.
- Strictly refuses execution outside ``ENVIRONMENT in ("development", "test")``.
- ``create_e2e_asgi_app()`` additionally requires ``USE_FAKE_INTEGRATIONS=true``
  and fails closed with ``RuntimeError`` otherwise.
- Never writes or prints database URLs, passwords, or encryption keys.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
API_DIR = REPO_ROOT / "apps" / "api"

ALLOWED_ENVIRONMENTS: frozenset[str] = frozenset({"development", "test"})
DEFAULT_E2E_DB_PREFIX = "agentic_hr_e2e"
DEFAULT_SEEDED_POLICY_TITLE = "Acme Leave & Working Hours Handbook"
DEFAULT_SEEDED_POLICY_CONTENT = (
    "# Acme Leave & Working Hours Handbook\n\n"
    "## Section 1.1 Working Hours & Grace Period\n"
    "Standard working hours at Acme Tech Solutions are 9:00 AM to 6:00 PM PKT (Monday to Friday). "
    "Employees receive a 15-minute grace period for morning check-in.\n\n"
    "## Section 1.2 Annual Leave Entitlement\n"
    "Full-time employees receive 20 paid annual leave days per calendar year. "
    "Up to 5 unused annual leave days may carry forward to the following calendar year. "
    "Annual leave requests require at least 3 days advance notice when possible.\n\n"
    "## Section 1.3 Sick & Casual Leave\n"
    "Full-time employees receive 10 paid sick leave days and 10 paid casual leave days per year. "
    "A medical certificate is required for sick leave lasting more than 2 consecutive days.\n"
)
_DEFAULT_TEST_FIELD_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
_SEED_ORG_KEY = "org_acme_tech_01"
_SEED_OWNER_SUB = "user_test_owner_01"


def _load_ephemeral_db() -> ModuleType:
    """Loads apps/api/scripts/ephemeral_db.py regardless of cwd / sys.path layout."""
    module_name = "_agentic_hr_ephemeral_db_mod"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    target = API_DIR / "scripts" / "ephemeral_db.py"
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load ephemeral_db helper from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def require_non_production_env(environ: Mapping[str, str] | None = None) -> str:
    """Fails closed unless ENVIRONMENT is explicitly 'development' or 'test'."""
    env_map = os.environ if environ is None else environ
    raw_env = (env_map.get("ENVIRONMENT") or "").strip().lower()
    if raw_env not in ALLOWED_ENVIRONMENTS:
        raise RuntimeError(
            f"Refusing to run e2e_prepare_db.py when ENVIRONMENT='{raw_env or '<unset>'}'. "
            "Allowed values: 'development', 'test'."
        )
    return raw_env


def _remove_dir_with_retries(target: Path, attempts: int = 8) -> None:
    """Removes a temporary storage directory tolerating brief Windows file-lock release."""
    if not target.exists():
        return
    for idx in range(attempts):
        try:
            shutil.rmtree(target)
            return
        except OSError:
            if idx == attempts - 1:
                shutil.rmtree(target, ignore_errors=True)
                return
            time.sleep(0.25)


def _read_state_file(state_file: Path) -> dict[str, Any] | None:
    if not state_file.is_file():
        return None
    try:
        parsed = json.loads(state_file.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_state_file(state_file: Path, payload: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(f"{state_file.suffix}.tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_file)


async def _seed_active_policy_in_process() -> dict[str, str]:
    """
    Uploads, indexes inline, and approves one deterministic active HR policy document.
    MUST run only in a freshly spawned subprocess bound to the ephemeral E2E database.
    """
    require_non_production_env()
    if str(API_DIR) not in sys.path:
        sys.path.insert(0, str(API_DIR))

    from sqlalchemy import select, text
    from sqlalchemy.orm import joinedload

    from app.core.config import settings
    from app.core.security import AuthenticatedUserContext
    from app.db.session import AsyncSessionLocal
    from app.models.approval import Approval
    from app.models.membership import Membership
    from app.models.policy_document import PolicyDocument
    from app.models.tenant import set_tenant_context
    from app.models.tenant_entity import Tenant
    from app.models.user import User
    from app.services.approval_service import decide_approval
    from app.services.policy_ingestion_service import run_policy_ingestion_inline
    from app.services.policy_service import PolicyService

    if not (settings.is_non_production and settings.USE_FAKE_INTEGRATIONS):
        raise RuntimeError(
            "Seeded E2E policy helper requires non-production fake-integration mode."
        )

    async with AsyncSessionLocal() as db:
        tenant_id = (
            await db.execute(
                text("SELECT public.resolve_tenant_by_clerk_org(:org_id)"),
                {"org_id": _SEED_ORG_KEY},
            )
        ).scalar()
        if tenant_id is None:
            raise RuntimeError("Seeded primary tenant missing from ephemeral E2E database.")

        await set_tenant_context(db, str(tenant_id), _SEED_OWNER_SUB)
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
        owner_user = (
            await db.execute(select(User).where(User.clerk_user_id == _SEED_OWNER_SUB))
        ).scalar_one()
        membership = (
            await db.execute(
                select(Membership)
                .options(joinedload(Membership.role))
                .where(
                    Membership.tenant_id == tenant.id,
                    Membership.user_id == owner_user.id,
                )
            )
        ).scalar_one()

        owner_actor = AuthenticatedUserContext(
            user_id=str(owner_user.id),
            clerk_user_id=str(owner_user.clerk_user_id),
            email=str(owner_user.email),
            name=owner_user.name,
            tenant_id=str(tenant.id),
            clerk_org_id=str(tenant.clerk_org_id),
            tenant_name=str(tenant.name),
            role=str(membership.role.role_key),
            is_hr_head=bool(membership.is_hr_head),
            is_payroll_admin=bool(membership.is_payroll_admin),
            permissions=["owner", "admin", "hr_head", "payroll_admin", "recruiter", "employee"],
            is_tenant_suspended=False,
        )

        existing = (
            await db.execute(
                select(PolicyDocument).where(
                    PolicyDocument.tenant_id == tenant.id,
                    PolicyDocument.title == DEFAULT_SEEDED_POLICY_TITLE,
                    PolicyDocument.lifecycle_status == "active",
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return {
                "seeded_policy_id": str(existing.id),
                "seeded_policy_title": existing.title,
            }

        uploaded = await PolicyService.upload_policy(
            db,
            current_user=owner_actor,
            file_name="acme-leave-and-working-hours-handbook.txt",
            content=DEFAULT_SEEDED_POLICY_CONTENT.encode("utf-8"),
            content_type="text/plain",
            title=DEFAULT_SEEDED_POLICY_TITLE,
            doc_type="company_policy",
            visibility="all",
            language="en",
            storage_provider="local",
        )
        doc_row = (
            await db.execute(select(PolicyDocument).where(PolicyDocument.id == uploaded.id))
        ).scalar_one()
        if doc_row.ingestion_status != "indexed":
            await run_policy_ingestion_inline(db, tenant.id, doc_row.id)
            await set_tenant_context(db, str(tenant.id), _SEED_OWNER_SUB)

        publish_resp = await PolicyService.submit_for_publish(
            db,
            current_user=owner_actor,
            policy_id=doc_row.id,
            approver_role="owner",
        )
        approval = (
            await db.execute(
                select(Approval).where(
                    Approval.tenant_id == tenant.id,
                    Approval.id == publish_resp.approval_id,
                )
            )
        ).scalar_one()
        await decide_approval(
            db=db,
            current_user=owner_actor,
            approval_id=approval.id,
            decision="approved",
            reason="Seeded active handbook for live E2E Policy Brain QA.",
        )
        await db.commit()

        return {
            "seeded_policy_id": str(doc_row.id),
            "seeded_policy_title": DEFAULT_SEEDED_POLICY_TITLE,
        }


def _run_seed_policy_subprocess(
    *,
    app_url: str,
    migrator_url: str,
    storage_root: Path,
) -> dict[str, str]:
    """Runs active policy seeding in a fresh process bound strictly to the ephemeral DB."""
    child_env = os.environ.copy()
    child_env["ENVIRONMENT"] = "test"
    child_env["USE_FAKE_INTEGRATIONS"] = "true"
    child_env["INGEST_INLINE"] = "true"
    child_env["RATE_LIMIT_ENABLED"] = "false"
    child_env["STORAGE_BACKEND"] = "local"
    child_env["AGENTIC_HR_LOCAL_STORAGE_ROOT"] = str(storage_root)
    child_env["DATABASE_URL"] = app_url
    child_env["MIGRATION_DATABASE_URL"] = migrator_url
    child_env.setdefault("CLERK_ISSUER", "https://clerk.ci.agentic-hr.local")
    child_env.setdefault(
        "CLERK_JWKS_URL", "https://clerk.ci.agentic-hr.local/.well-known/jwks.json"
    )
    if not child_env.get("FIELD_ENCRYPTION_KEY", "").strip():
        child_env["FIELD_ENCRYPTION_KEY"] = _DEFAULT_TEST_FIELD_KEY
    child_env.setdefault("FIELD_ENCRYPTION_KEY_ID", "e2e-test-kek-v1")
    child_env.pop("LANGFUSE_TRACING_ENABLED", None)

    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_seed-policy"],
        cwd=str(API_DIR),
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Seeded E2E policy subprocess failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("Seeded E2E policy subprocess produced no metadata output.")
    parsed = json.loads(lines[-1])
    if not isinstance(parsed, dict) or "seeded_policy_id" not in parsed:
        raise RuntimeError("Seeded E2E policy subprocess returned malformed metadata.")
    return {
        "seeded_policy_id": str(parsed["seeded_policy_id"]),
        "seeded_policy_title": str(parsed["seeded_policy_title"]),
    }


async def prepare_e2e_database(
    *,
    state_file: Path,
    storage_root: Path | None = None,
    prefix: str = DEFAULT_E2E_DB_PREFIX,
    run_id: str | None = None,
) -> dict[str, Any]:
    """
    Idempotently creates, migrates, seeds (synthetic tenants/employees + active policy),
    and records non-secret metadata for an isolated Playwright live E2E database.
    """
    require_non_production_env()
    eph_mod = _load_ephemeral_db()
    safe_prefix = eph_mod.validate_db_identifier(prefix.strip().lower())
    effective_run_id = (run_id or secrets.token_hex(8)).strip()

    existing = _read_state_file(state_file)
    if (
        existing is not None
        and existing.get("run_id") == effective_run_id
        and isinstance(existing.get("db_name"), str)
        and existing["db_name"]
    ):
        return existing

    resolved_storage = (
        storage_root.resolve()
        if storage_root is not None
        else Path(tempfile.mkdtemp(prefix="agentic_hr_e2e_storage_")).resolve()
    )
    resolved_storage.mkdir(parents=True, exist_ok=True)

    eph_db = await eph_mod.create_ephemeral_database(
        prefix=safe_prefix,
        seed=True,
        include_cross_company_test_user=True,
        bind_process_env=False,
    )
    try:
        policy_meta = await asyncio.to_thread(
            _run_seed_policy_subprocess,
            app_url=eph_db.app_url,
            migrator_url=eph_db.migrator_url,
            storage_root=resolved_storage,
        )
    except Exception:
        await eph_mod.drop_ephemeral_database(eph_db.name, eph_db.admin_url)
        if storage_root is None:
            _remove_dir_with_retries(resolved_storage)
        raise

    metadata: dict[str, Any] = {
        "run_id": effective_run_id,
        "db_name": eph_db.name,
        "storage_root": str(resolved_storage),
        "seeded_policy_id": policy_meta["seeded_policy_id"],
        "seeded_policy_title": policy_meta["seeded_policy_title"],
        "created_at": datetime.now(UTC).isoformat(),
    }
    _write_state_file(state_file, metadata)
    return metadata


async def teardown_e2e_database(
    *,
    state_file: Path | None = None,
    db_name: str | None = None,
) -> dict[str, Any]:
    """Force-drops the ephemeral E2E database and deletes its temp storage + state file."""
    require_non_production_env()
    eph_mod = _load_ephemeral_db()

    target_db = db_name.strip() if db_name else None
    storage_root: Path | None = None
    if state_file is not None:
        state = _read_state_file(state_file)
        if state is not None:
            if not target_db and isinstance(state.get("db_name"), str):
                target_db = state["db_name"].strip()
            if isinstance(state.get("storage_root"), str) and state["storage_root"].strip():
                storage_root = Path(state["storage_root"])

    dropped_name: str | None = None
    if target_db:
        safe_name = eph_mod.validate_db_identifier(target_db)
        await eph_mod.drop_ephemeral_database(safe_name)
        dropped_name = safe_name

    if storage_root is not None:
        _remove_dir_with_retries(storage_root)

    if state_file is not None and state_file.exists():
        state_file.unlink(missing_ok=True)

    return {"dropped_db": dropped_name, "storage_removed": storage_root is not None}


async def sweep_stale_e2e_databases(
    *,
    prefix: str = DEFAULT_E2E_DB_PREFIX,
    older_than_hours: float = 2.0,
) -> list[str]:
    """Drops stale leftover ephemeral E2E databases older than ``older_than_hours``."""
    require_non_production_env()
    eph_mod = _load_ephemeral_db()
    dropped: list[str] = await eph_mod.drop_stale_databases(
        prefix=prefix,
        older_than_hours=older_than_hours,
    )
    return dropped


def create_e2e_asgi_app() -> Any:
    """
    Test-only ASGI factory for Playwright live E2E runs (`uvicorn --factory`).
    Wraps `app.main:create_app()` to permit the `X-E2E-Test` header and uniform
    `127.0.0.1` web origin on cross-origin browser preflights without modifying
    production `apps/api/app/main.py`.
    """
    if str(API_DIR) not in sys.path:
        sys.path.insert(0, str(API_DIR))

    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware

    from app.core.config import settings
    from app.main import create_app

    if not (settings.is_non_production and settings.USE_FAKE_INTEGRATIONS):
        raise RuntimeError(
            "create_e2e_asgi_app is strictly disabled outside non-production fake-integration mode."
        )

    web_port = (os.environ.get("E2E_WEB_PORT") or "3000").strip()
    required_origins = [
        f"http://127.0.0.1:{web_port}",
        f"http://localhost:{web_port}",
    ]
    for origin in required_origins:
        if origin not in settings.CORS_ORIGINS:
            settings.CORS_ORIGINS.append(origin)

    application = create_app()
    updated_middleware: list[Middleware] = []
    for mw in application.user_middleware:
        if mw.cls is CORSMiddleware:
            kwargs = dict(mw.kwargs)
            existing_headers = [str(h) for h in (kwargs.get("allow_headers") or [])]
            if not any(h.lower() == "x-e2e-test" for h in existing_headers):
                existing_headers.append("X-E2E-Test")
            existing_origins = [str(o) for o in (kwargs.get("allow_origins") or [])]
            for origin in required_origins:
                if origin not in existing_origins:
                    existing_origins.append(origin)
            kwargs["allow_headers"] = existing_headers
            kwargs["allow_origins"] = existing_origins
            updated_middleware.append(Middleware(CORSMiddleware, **kwargs))
        else:
            updated_middleware.append(mw)
    application.user_middleware = updated_middleware
    application.middleware_stack = application.build_middleware_stack()
    return application


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage isolated ephemeral PostgreSQL databases for Playwright live E2E."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create and seed an ephemeral E2E database.")
    p_create.add_argument("--state-file", required=True, help="Path to non-secret state JSON.")
    p_create.add_argument("--storage-root", default=None, help="Optional temp storage root dir.")
    p_create.add_argument("--prefix", default=DEFAULT_E2E_DB_PREFIX)
    p_create.add_argument("--run-id", default=None)

    p_drop = sub.add_parser("drop", help="Force-drop an ephemeral E2E database and clean files.")
    p_drop.add_argument("--state-file", default=None, help="Path to non-secret state JSON.")
    p_drop.add_argument("--db-name", default=None, help="Explicit ephemeral database name.")

    p_sweep = sub.add_parser("sweep-stale", help="Sweep leftover ephemeral E2E databases.")
    p_sweep.add_argument("--prefix", default=DEFAULT_E2E_DB_PREFIX)
    p_sweep.add_argument("--older-than-hours", type=float, default=2.0)

    sub.add_parser("_seed-policy", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        require_non_production_env()
        if args.command == "create":
            result = asyncio.run(
                prepare_e2e_database(
                    state_file=Path(args.state_file).resolve(),
                    storage_root=Path(args.storage_root).resolve() if args.storage_root else None,
                    prefix=args.prefix,
                    run_id=args.run_id,
                )
            )
            print(json.dumps(result))
            return 0
        if args.command == "drop":
            result = asyncio.run(
                teardown_e2e_database(
                    state_file=Path(args.state_file).resolve() if args.state_file else None,
                    db_name=args.db_name,
                )
            )
            print(json.dumps(result))
            return 0
        if args.command == "sweep-stale":
            dropped = asyncio.run(
                sweep_stale_e2e_databases(
                    prefix=args.prefix,
                    older_than_hours=args.older_than_hours,
                )
            )
            print(json.dumps({"dropped": dropped}))
            return 0
        if args.command == "_seed-policy":
            policy_meta = asyncio.run(_seed_active_policy_in_process())
            print(json.dumps(policy_meta))
            return 0
        parser.error(f"Unknown command: {args.command}")
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: e2e_prepare_db failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
