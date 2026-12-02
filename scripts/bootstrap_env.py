"""
Cross-platform environment bootstrapper for Agentic HR Core (stdlib only).
Populates blank local secrets and DB connection URLs in .env without ever overwriting
existing non-empty values, and supports --ci output for GitHub Actions $GITHUB_ENV.
"""

import argparse
import base64
import os
import secrets
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote, urlunsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = REPO_ROOT / ".env"
DEFAULT_EXAMPLE_PATH = REPO_ROOT / ".env.example"

_PROTECTED_ENVIRONMENTS = frozenset({"staging", "production"})


def _strip_quotes(val: str) -> str:
    cleaned = val.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1]
    return cleaned


def _parse_example_defaults(example_path: Path) -> list[tuple[str, str]]:
    """Extracts ordered (KEY, default_value) pairs from .env.example."""
    pairs: list[tuple[str, str]] = []
    for raw_line in example_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            continue
        key, val = raw_line.split("=", 1)
        cleaned_key = key.strip()
        if cleaned_key:
            pairs.append((cleaned_key, val.strip()))
    return pairs


def _build_asyncpg_url(
    username: str,
    password: str,
    host: str = "localhost",
    port: int = 5432,
    db: str = "agentic_hr",
) -> str:
    """Composes an asyncpg SQLAlchemy URL with URL-encoded credentials."""
    encoded_pw = quote(password, safe="")
    return urlunsplit(
        (
            "postgresql+asyncpg",
            f"{username}:{encoded_pw}@{host}:{port}",
            f"/{db}",
            "",
            "",
        )
    )


def _generate_secret_for_key(key: str) -> str:
    if key in ("POSTGRES_PASSWORD", "DB_APP_PASSWORD", "DB_MIGRATOR_PASSWORD"):
        return secrets.token_urlsafe(32)
    if key == "SECRET_KEY":
        return secrets.token_urlsafe(48)
    if key == "FIELD_ENCRYPTION_KEY":
        return base64.b64encode(os.urandom(32)).decode("ascii")
    raise KeyError(f"Unsupported generated secret key: {key}")


def bootstrap_env_file(
    env_path: Path = DEFAULT_ENV_PATH,
    example_path: Path = DEFAULT_EXAMPLE_PATH,
) -> list[str]:
    """
    Creates .env from .env.example if missing, appends any keys from .env.example missing
    from an older .env, and populates blank secrets/DB URLs without overwriting non-empty values.
    Refuses to modify staging or production environment files.
    Returns the list of key names that were populated or added (never secret values).
    """
    if not example_path.exists():
        print(f"ERROR: Template file not found: {example_path}", file=sys.stderr)
        raise SystemExit(1)

    created_from_example = False
    if not env_path.exists():
        shutil.copyfile(example_path, env_path)
        created_from_example = True

    raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    parsed_values: dict[str, str] = {}
    key_line_indices: dict[str, int] = {}

    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cleaned_key = key.strip()
        if cleaned_key:
            key_line_indices[cleaned_key] = idx
            parsed_values[cleaned_key] = _strip_quotes(val)

    current_env = parsed_values.get("ENVIRONMENT", "").strip().lower()
    if current_env in _PROTECTED_ENVIRONMENTS:
        print(
            f"ERROR: Refusing to bootstrap '{env_path}' with ENVIRONMENT={current_env}.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    updated_keys: list[str] = []

    # Append any keys present in .env.example that are completely absent from an older .env
    for ex_key, ex_val in _parse_example_defaults(example_path):
        if ex_key not in key_line_indices:
            key_line_indices[ex_key] = len(raw_lines)
            raw_lines.append(f"{ex_key}={ex_val}")
            parsed_values[ex_key] = _strip_quotes(ex_val)
            updated_keys.append(ex_key)

    # Populate blank secret values only (never overwrite existing non-empty values)
    secret_keys = (
        "POSTGRES_PASSWORD",
        "DB_APP_PASSWORD",
        "DB_MIGRATOR_PASSWORD",
        "SECRET_KEY",
        "FIELD_ENCRYPTION_KEY",
    )
    for key in secret_keys:
        if not parsed_values.get(key, "").strip():
            new_val = _generate_secret_for_key(key)
            parsed_values[key] = new_val
            raw_lines[key_line_indices[key]] = f"{key}={new_val}"
            if key not in updated_keys:
                updated_keys.append(key)

    # Compose blank DB URLs using the active passwords
    if not parsed_values.get("DATABASE_URL", "").strip():
        db_url = _build_asyncpg_url("agentic_hr_app", parsed_values["DB_APP_PASSWORD"])
        parsed_values["DATABASE_URL"] = db_url
        raw_lines[key_line_indices["DATABASE_URL"]] = f"DATABASE_URL={db_url}"
        if "DATABASE_URL" not in updated_keys:
            updated_keys.append("DATABASE_URL")

    if not parsed_values.get("MIGRATION_DATABASE_URL", "").strip():
        mig_url = _build_asyncpg_url("postgres", parsed_values["POSTGRES_PASSWORD"])
        parsed_values["MIGRATION_DATABASE_URL"] = mig_url
        raw_lines[key_line_indices["MIGRATION_DATABASE_URL"]] = (
            f"MIGRATION_DATABASE_URL={mig_url}"
        )
        if "MIGRATION_DATABASE_URL" not in updated_keys:
            updated_keys.append("MIGRATION_DATABASE_URL")

    if created_from_example or updated_keys:
        env_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    return updated_keys


def bootstrap_ci_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """
    Generates ephemeral CI credentials while honoring an already-set POSTGRES_PASSWORD
    from the CI PostgreSQL service container.
    """
    env_map = environ if environ is not None else os.environ
    current_env = env_map.get("ENVIRONMENT", "").strip().lower()
    if current_env in _PROTECTED_ENVIRONMENTS:
        print(
            f"ERROR: --ci mode is forbidden when ENVIRONMENT={current_env}.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    pg_password = env_map.get(
        "POSTGRES_PASSWORD", ""
    ).strip() or _generate_secret_for_key("POSTGRES_PASSWORD")
    db_app_password = env_map.get(
        "DB_APP_PASSWORD", ""
    ).strip() or _generate_secret_for_key("DB_APP_PASSWORD")
    db_migrator_password = env_map.get(
        "DB_MIGRATOR_PASSWORD", ""
    ).strip() or _generate_secret_for_key("DB_MIGRATOR_PASSWORD")
    secret_key = env_map.get("SECRET_KEY", "").strip() or _generate_secret_for_key(
        "SECRET_KEY"
    )
    field_key = env_map.get(
        "FIELD_ENCRYPTION_KEY", ""
    ).strip() or _generate_secret_for_key("FIELD_ENCRYPTION_KEY")

    database_url = env_map.get("DATABASE_URL", "").strip() or _build_asyncpg_url(
        "agentic_hr_app", db_app_password
    )
    migration_url = env_map.get(
        "MIGRATION_DATABASE_URL", ""
    ).strip() or _build_asyncpg_url("postgres", pg_password)

    return {
        "POSTGRES_PASSWORD": pg_password,
        "DB_APP_PASSWORD": db_app_password,
        "DB_MIGRATOR_PASSWORD": db_migrator_password,
        "SECRET_KEY": secret_key,
        "FIELD_ENCRYPTION_KEY": field_key,
        "DATABASE_URL": database_url,
        "MIGRATION_DATABASE_URL": migration_url,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Bootstrap Agentic HR environment configuration."
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Emit generated/resolved KEY=VALUE pairs for CI masking and $GITHUB_ENV export.",
    )
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--example-file", type=Path, default=DEFAULT_EXAMPLE_PATH)
    args = parser.parse_args(argv)

    if args.ci:
        ci_values = bootstrap_ci_env(os.environ)
        for key, val in ci_values.items():
            print(f"{key}={val}")
        return

    updated = bootstrap_env_file(env_path=args.env_file, example_path=args.example_file)
    if updated:
        print(
            f"Bootstrapped environment keys in {args.env_file.name}: {', '.join(updated)}"
        )
    else:
        print(
            f"Environment file {args.env_file.name} already complete; no changes needed."
        )


if __name__ == "__main__":
    main()
