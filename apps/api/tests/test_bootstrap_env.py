"""
Tests for cross-platform environment bootstrapper (scripts/bootstrap_env.py).
"""

import base64
import importlib
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_bootstrap_mod = importlib.import_module("scripts.bootstrap_env")
bootstrap_ci_env = _bootstrap_mod.bootstrap_ci_env
bootstrap_env_file = _bootstrap_mod.bootstrap_env_file
main = _bootstrap_mod.main

EXAMPLE_PATH = REPO_ROOT / ".env.example"


def _parse_env(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def test_bootstrap_creates_fills_blanks_and_is_idempotent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_file = tmp_path / ".env"
    updated = bootstrap_env_file(env_path=env_file, example_path=EXAMPLE_PATH)
    assert "POSTGRES_PASSWORD" in updated
    assert "DB_APP_PASSWORD" in updated
    assert "DB_MIGRATOR_PASSWORD" in updated
    assert "SECRET_KEY" in updated
    assert "FIELD_ENCRYPTION_KEY" in updated
    assert "DATABASE_URL" in updated
    assert "MIGRATION_DATABASE_URL" in updated

    parsed = _parse_env(env_file)
    assert len(base64.b64decode(parsed["FIELD_ENCRYPTION_KEY"], validate=True)) == 32
    assert len(parsed["SECRET_KEY"]) >= 32
    assert len(parsed["DB_APP_PASSWORD"]) >= 24
    assert len(parsed["DB_MIGRATOR_PASSWORD"]) >= 24
    assert parsed["DATABASE_URL"].startswith("postgresql+asyncpg://agentic_hr_app:")
    assert parsed["MIGRATION_DATABASE_URL"].startswith("postgresql+asyncpg://postgres:")
    assert parsed["REDIS_URL"] == "redis://localhost:6379/0"
    assert parsed["TEMPORAL_ADDRESS"] == "localhost:7233"

    # Default CLI prints no secret values
    main(["--env-file", str(env_file), "--example-file", str(EXAMPLE_PATH)])
    out = capsys.readouterr().out
    for secret_key in (
        "POSTGRES_PASSWORD",
        "DB_APP_PASSWORD",
        "DB_MIGRATOR_PASSWORD",
        "SECRET_KEY",
        "FIELD_ENCRYPTION_KEY",
    ):
        assert parsed[secret_key] not in out

    # Second run is strictly idempotent and preserves all values
    snapshot = env_file.read_text(encoding="utf-8")
    second_updated = bootstrap_env_file(env_path=env_file, example_path=EXAMPLE_PATH)
    assert second_updated == []
    assert env_file.read_text(encoding="utf-8") == snapshot


def test_bootstrap_upgrades_older_env_with_missing_keys_preserving_existing(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ENVIRONMENT=development\n"
        "GOOGLE_API_KEY=keep-existing-google-key\n"
        "DATABASE_URL=postgresql+asyncpg://keep_user:keep_pass@localhost:5432/agentic_hr\n"
        "FIELD_ENCRYPTION_KEY=\n",
        encoding="utf-8",
    )

    updated = bootstrap_env_file(env_path=env_file, example_path=EXAMPLE_PATH)
    assert "DB_APP_PASSWORD" in updated
    assert "DB_MIGRATOR_PASSWORD" in updated
    assert "SECRET_KEY" in updated
    assert "DEV_CLERK_ORG_FALLBACK" in updated
    assert "AUTH_EMAIL_LINKING_ENABLED" in updated
    assert "FIELD_ENCRYPTION_KEY" in updated

    parsed = _parse_env(env_file)
    assert parsed["GOOGLE_API_KEY"] == "keep-existing-google-key"
    assert (
        parsed["DATABASE_URL"]
        == "postgresql+asyncpg://keep_user:keep_pass@localhost:5432/agentic_hr"
    )
    assert len(base64.b64decode(parsed["FIELD_ENCRYPTION_KEY"], validate=True)) == 32
    assert parsed["DEV_CLERK_ORG_FALLBACK"] == "true"
    assert parsed["AUTH_EMAIL_LINKING_ENABLED"] == "true"


@pytest.mark.parametrize("protected_env", ["staging", "production"])
def test_bootstrap_refuses_staging_and_production(
    tmp_path: Path,
    protected_env: str,
) -> None:
    env_file = tmp_path / ".env"
    original = f"ENVIRONMENT={protected_env}\nSECRET_KEY=\n"
    env_file.write_text(original, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        bootstrap_env_file(env_path=env_file, example_path=EXAMPLE_PATH)
    assert exc_info.value.code != 0
    assert env_file.read_text(encoding="utf-8") == original


def test_bootstrap_ci_preserves_existing_postgres_password_and_url_encodes() -> None:
    special_pg_pw = "ci_pg_pw:with/special@chars#123456"
    ci_vals = bootstrap_ci_env(
        {
            "ENVIRONMENT": "test",
            "POSTGRES_PASSWORD": special_pg_pw,
        }
    )
    assert ci_vals["POSTGRES_PASSWORD"] == special_pg_pw
    assert quote(special_pg_pw, safe="") in ci_vals["MIGRATION_DATABASE_URL"]
    assert quote(ci_vals["DB_APP_PASSWORD"], safe="") in ci_vals["DATABASE_URL"]
    assert len(base64.b64decode(ci_vals["FIELD_ENCRYPTION_KEY"], validate=True)) == 32
