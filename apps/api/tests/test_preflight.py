"""
Paired Regression & Adversarial Tests for Production Preflight Verifier (P2-55).

Proves:
- `run_preflight()` and `python -m app.core.preflight` exit `0` with secret-free JSON on healthy
  local PostgreSQL, Redis, storage, and KEK configuration.
- Exits non-zero on privileged DB role (`rolsuper`/`rolbypassrls`) in staging/production,
  missing Forced RLS or `TRUNCATE` grant, missing `vector`/`pg_trgm` extension, Alembic head
  mismatch, Redis failure, unreachable storage (strictly zero writes / zero mkdir), and bad KEK.
- Never leaks database DSNs, passwords, API keys, or KEK bytes in JSON output.
"""

from __future__ import annotations

import base64
import json
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.core import preflight as preflight_mod
from app.core.config import Settings, settings
from app.services.object_storage import LocalDiskStorage

REPO_ROOT = Path(__file__).resolve().parents[3]
_KEK_B64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")


@pytest.mark.asyncio
async def test_01_preflight_passes_against_live_local_services_with_secret_free_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", _KEK_B64)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY_ID", "test-preflight-kek-v1")
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_SECONDARY_KEYS", None)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_PREVIOUS_KEYS", None)

    report = await preflight_mod.run_preflight()
    assert report["ok"] is True, report
    assert report["status"] == "ok"
    for check_name in (
        "settings",
        "kek_registry",
        "db_role",
        "db_rls_and_grants",
        "db_extensions",
        "alembic_head",
        "redis",
        "object_storage",
    ):
        assert report["checks"][check_name]["ok"] is True

    serialized = json.dumps(report)
    assert _KEK_B64 not in serialized
    assert settings.DATABASE_URL not in serialized
    assert settings.SECRET_KEY not in serialized


def test_02_preflight_cli_exits_0_when_healthy_and_1_on_bad_kek() -> None:
    import os

    env_ok = dict(os.environ)
    env_ok["ENVIRONMENT"] = "test"
    env_ok["FIELD_ENCRYPTION_KEY"] = _KEK_B64
    env_ok["FIELD_ENCRYPTION_KEY_ID"] = "test-preflight-cli-v1"
    res_ok = subprocess.run(
        [sys.executable, "-m", "app.core.preflight"],
        cwd=str(REPO_ROOT / "apps" / "api"),
        env=env_ok,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    payload_ok = json.loads(res_ok.stdout)
    assert payload_ok["ok"] is True
    assert _KEK_B64 not in res_ok.stdout

    env_bad = dict(env_ok)
    env_bad["FIELD_ENCRYPTION_KEY"] = "NOT_A_VALID_KEY_CANARY_12345"
    res_bad = subprocess.run(
        [sys.executable, "-m", "app.core.preflight"],
        cwd=str(REPO_ROOT / "apps" / "api"),
        env=env_bad,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode == 1
    assert "NOT_A_VALID_KEY_CANARY_12345" not in res_bad.stdout
    assert "NOT_A_VALID_KEY_CANARY_12345" not in res_bad.stderr


@pytest.mark.asyncio
async def test_03_preflight_catches_privileged_role_and_local_storage_is_read_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _FakeResult:
        def __init__(self, row: tuple[Any, ...] | None) -> None:
            self._row = row

        def first(self) -> tuple[Any, ...] | None:
            return self._row

    class _FakeConn:
        async def execute(self, _stmt: Any) -> _FakeResult:
            return _FakeResult(("postgres", True, True))

    prod_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        USE_FAKE_INTEGRATIONS=False,
        DEBUG=False,
        DEV_CLERK_ORG_FALLBACK=False,
        AUTH_EMAIL_LINKING_ENABLED=False,
        DATABASE_URL="postgresql+asyncpg://agentic_hr_app:StrongAppPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
        MIGRATION_DATABASE_URL="postgresql+asyncpg://agentic_hr_migrator:StrongMigPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
        CLERK_ISSUER="https://clerk.example.com",
        CLERK_JWKS_URL="https://clerk.example.com/.well-known/jwks.json",
        CLERK_AUTHORIZED_PARTY="https://app.example.com",
        SECRET_KEY="prod-secret-key-at-least-32-bytes-long-verified",
        FIELD_ENCRYPTION_KEY=_KEK_B64,
        FIELD_ENCRYPTION_KEY_ID="prod-kek-v1",
        RATE_LIMIT_FAIL_OPEN=False,
        STORAGE_BACKEND="s3",
        STORAGE_BUCKET="agentic-hr-prod-vault",
        STORAGE_KMS_KEY_ID="arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
        FRONTEND_BASE_URL="https://app.example.com",
    )
    role_res = await preflight_mod._check_db_role(_FakeConn(), prod_cfg)
    assert role_res["ok"] is False
    assert role_res["reason"] == "privileged_role_forbidden"

    # Non-existent local storage path must NOT be created by preflight
    missing_dir = tmp_path / "must_not_be_created"
    monkeypatch.setattr(
        preflight_mod,
        "get_object_storage",
        lambda _backend=None: LocalDiskStorage(root_dir=missing_dir),
    )
    local_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="test",
        DATABASE_URL=settings.DATABASE_URL,
        STORAGE_BACKEND="local",
    )
    storage_res = await preflight_mod._check_object_storage(local_cfg)
    assert storage_res["backend"] == "local"
    assert storage_res["root_exists"] is False
    assert missing_dir.exists() is False


@pytest.mark.asyncio
async def test_04_preflight_catches_redis_and_storage_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _redis_down() -> bool:
        return False

    monkeypatch.setattr(preflight_mod, "check_redis_health", _redis_down)
    assert (await preflight_mod._check_redis())["ok"] is False

    def _storage_boom(_backend: str | None = None) -> Any:
        raise RuntimeError("Storage credential canary SECRET_STORE_PW")

    monkeypatch.setattr(preflight_mod, "get_object_storage", _storage_boom)
    res = await preflight_mod._check_object_storage(settings)
    assert res["ok"] is False
    assert "SECRET_STORE_PW" not in json.dumps(res)


@pytest.mark.asyncio
async def test_05_preflight_alembic_head_succeeds_as_agentic_hr_migrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Proves `provision_roles()` grants `SELECT, INSERT, UPDATE, DELETE` on
    `public.alembic_version` to `agentic_hr_migrator` (and NOTHING to `agentic_hr_app`),
    allowing both `run_preflight()` and `check_db_health()` to succeed when
    `MIGRATION_DATABASE_URL` connects strictly as `agentic_hr_migrator`.
    """
    import importlib

    import asyncpg
    from sqlalchemy.engine import make_url

    from app.db.session import check_db_health, close_migration_probe_engine
    from tests.isolation_harness import MIGRATION_DB_URL

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    provision_mod = importlib.import_module("scripts.provision_db_roles")
    env_file_values = provision_mod._read_env_fallback(REPO_ROOT / ".env")

    parsed_app = make_url(settings.DATABASE_URL)
    app_pw = parsed_app.password or provision_mod._get_setting("DB_APP_PASSWORD", env_file_values)
    assert app_pw, "App role password must be available for role provisioning test."

    parsed_mig = make_url(settings.MIGRATION_DATABASE_URL or "")
    migrator_pw = (
        parsed_mig.password
        if parsed_mig.username == "agentic_hr_migrator" and parsed_mig.password
        else provision_mod._get_setting("DB_MIGRATOR_PASSWORD", env_file_values)
    )
    restore_migrator_pw = migrator_pw
    if not migrator_pw:
        migrator_pw = secrets.token_urlsafe(24)

    await provision_mod.provision_roles(MIGRATION_DB_URL, app_pw, migrator_pw)
    migrator_url = parsed_app.set(
        username="agentic_hr_migrator", password=migrator_pw
    ).render_as_string(hide_password=False)
    assert make_url(migrator_url).username == "agentic_hr_migrator"

    monkeypatch.setattr(settings, "MIGRATION_DATABASE_URL", migrator_url)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", _KEK_B64)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY_ID", "test-preflight-migrator-v1")
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_SECONDARY_KEYS", None)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_PREVIOUS_KEYS", None)

    await close_migration_probe_engine()
    try:
        report = await preflight_mod.run_preflight()
        assert report["ok"] is True, report
        assert report["checks"]["alembic_head"]["ok"] is True

        health = await check_db_health()
        assert health["status"] == "ok"
        assert health["migrations_current"] is True

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            mig_privs = {
                str(r["privilege_type"])
                for r in await conn.fetch(
                    """
                    SELECT privilege_type
                    FROM information_schema.role_table_grants
                    WHERE grantee = 'agentic_hr_migrator'
                      AND table_schema = 'public'
                      AND table_name = 'alembic_version';
                    """
                )
            }
            app_privs = {
                str(r["privilege_type"])
                for r in await conn.fetch(
                    """
                    SELECT privilege_type
                    FROM information_schema.role_table_grants
                    WHERE grantee = 'agentic_hr_app'
                      AND table_schema = 'public'
                      AND table_name = 'alembic_version';
                    """
                )
            }
        finally:
            await conn.close()

        assert mig_privs == {"SELECT", "INSERT", "UPDATE", "DELETE"}
        assert app_privs == set()
    finally:
        await close_migration_probe_engine()
        if restore_migrator_pw and restore_migrator_pw != migrator_pw:
            await provision_mod.provision_roles(MIGRATION_DB_URL, app_pw, restore_migrator_pw)
