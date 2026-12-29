"""
Security, lifecycle, and non-secret hygiene tests for ``apps/api/scripts/e2e_prepare_db.py`` (P2-15).

Proves:
1. Zero top-level ``app.*`` imports (safe to bind ephemeral DB env before app singletons load).
2. Refuses execution outside ``ENVIRONMENT in ("development", "test")`` (unset, staging, production).
3. ``create_e2e_asgi_app()`` fails closed when outside non-production or fake-integration mode,
   and permits cross-origin ``X-E2E-Test`` preflight from ``http://127.0.0.1:3000`` in test mode.
4. Full ``create`` -> verify active indexed policy & zero secrets printed/stored -> ``drop``
   removes the ephemeral DB and temporary storage directory cleanly.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from scripts import e2e_prepare_db
from scripts.ephemeral_db import _replace_database_name, _resolve_base_urls, normalize_asyncpg_url

API_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = API_DIR / "scripts" / "e2e_prepare_db.py"

_SECRET_SUBSTRINGS = (
    "postgresql://",
    "postgresql+asyncpg://",
    "PASSWORD",
    "FIELD_ENCRYPTION_KEY",
    "DATABASE_URL",
    "MIGRATION_DATABASE_URL",
)


def test_e2e_prepare_db_has_zero_top_level_app_imports() -> None:
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"), filename=str(SCRIPT_PATH))
    offenders: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app" or alias.name.startswith("app."):
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "app" or mod.startswith("app."):
                offenders.append(mod)
    assert offenders == [], f"Unexpected top-level app.* imports: {offenders}"


@pytest.mark.parametrize("bad_env", ["", "staging", "production", "prod"])
def test_e2e_prepare_db_refuses_outside_dev_or_test(bad_env: str, tmp_path: Path) -> None:
    env = os.environ.copy()
    if bad_env:
        env["ENVIRONMENT"] = bad_env
    else:
        env.pop("ENVIRONMENT", None)

    state_file = tmp_path / "state.json"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "create", "--state-file", str(state_file)],
        cwd=str(API_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "ENVIRONMENT" in proc.stderr
    assert not state_file.exists()


@pytest.mark.parametrize(
    ("fake_env", "use_fake"),
    [
        ("production", True),
        ("staging", True),
        ("test", False),
        ("development", False),
    ],
)
def test_create_e2e_asgi_app_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    fake_env: str,
    use_fake: bool,
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", fake_env)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", use_fake)
    with pytest.raises(RuntimeError, match="create_e2e_asgi_app"):
        e2e_prepare_db.create_e2e_asgi_app()


@pytest.mark.asyncio
async def test_create_e2e_asgi_app_allows_x_e2e_test_cors_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("E2E_WEB_PORT", "3000")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", True)
    app = e2e_prepare_db.create_e2e_asgi_app()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        resp = await client.options(
            "/api/health",
            headers={
                "Origin": "http://127.0.0.1:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,x-e2e-test",
            },
        )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://127.0.0.1:3000"
    allowed_headers = (resp.headers.get("access-control-allow-headers") or "").lower()
    assert "x-e2e-test" in allowed_headers


@pytest.mark.asyncio
async def test_e2e_prepare_db_create_and_drop_lifecycle_prints_zero_secrets(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "e2e-state.json"
    storage_root = tmp_path / "e2e-storage"

    env = os.environ.copy()
    env["ENVIRONMENT"] = "test"
    env["USE_FAKE_INTEGRATIONS"] = "true"

    create_proc = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            str(SCRIPT_PATH),
            "create",
            "--state-file",
            str(state_file),
            "--storage-root",
            str(storage_root),
            "--prefix",
            "agentic_hr_e2e",
            "--run-id",
            "pytest-lifecycle-01",
        ],
        cwd=str(API_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert create_proc.returncode == 0, (
        f"STDERR:\n{create_proc.stderr}\nSTDOUT:\n{create_proc.stdout}"
    )
    assert state_file.is_file()

    state_text = state_file.read_text(encoding="utf-8")
    combined_output = f"{create_proc.stdout}\n{create_proc.stderr}\n{state_text}"
    for secret_marker in _SECRET_SUBSTRINGS:
        assert secret_marker not in combined_output, f"Found sensitive token '{secret_marker}'"

    state = json.loads(state_text)
    db_name = str(state["db_name"])
    assert db_name.startswith("agentic_hr_e2e_")
    assert state["seeded_policy_id"]
    assert any(p.is_file() for p in storage_root.rglob("*")), (
        f"Expected seeded policy upload inside ephemeral storage_root ({storage_root})."
    )

    # Confirm DB exists and contains the active indexed seeded policy document
    base_mig, _base_app, _vals = _resolve_base_urls()
    admin_url = normalize_asyncpg_url(
        _replace_database_name(base_mig, "postgres", drivername="postgresql")
    )
    eph_mig_url = normalize_asyncpg_url(_replace_database_name(base_mig, db_name))

    eph_conn = await asyncpg.connect(eph_mig_url)
    try:
        active_policies = await eph_conn.fetchval(
            """
            SELECT COUNT(*) FROM public.policy_documents
            WHERE lifecycle_status = 'active' AND ingestion_status = 'indexed';
            """
        )
        assert active_policies == 1
    finally:
        await eph_conn.close()

    # Drop cleanly and verify DB + storage + state file are completely removed
    drop_proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(SCRIPT_PATH), "drop", "--state-file", str(state_file)],
        cwd=str(API_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert drop_proc.returncode == 0, f"STDERR:\n{drop_proc.stderr}\nSTDOUT:\n{drop_proc.stdout}"
    assert not state_file.exists()
    assert not storage_root.exists()

    admin_conn = await asyncpg.connect(admin_url)
    try:
        still_exists = await admin_conn.fetchval(
            "SELECT 1 FROM pg_catalog.pg_database WHERE datname = $1;",
            db_name,
        )
        assert still_exists is None
    finally:
        await admin_conn.close()
