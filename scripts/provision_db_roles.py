"""
Idempotent PostgreSQL Role Credential Provisioner for Agentic HR Core.
Applies LOGIN + strong password attributes to agentic_hr_migrator and agentic_hr_app
using PostgreSQL format('%I', '%L') quoting (never Python string interpolation).
"""

import asyncio
import os
import sys
from pathlib import Path

import asyncpg

REPO_ROOT = Path(__file__).resolve().parent.parent
MIN_PASSWORD_LENGTH = 24

_LEGACY_ROLE_SECRETS: frozenset[str] = frozenset(
    f"{role}_secret" for role in ("agentic_hr_app", "agentic_hr_migrator")
)
WEAK_DB_PASSWORDS: frozenset[str] = _LEGACY_ROLE_SECRETS | frozenset(
    {"postgres", "password", "changeme", "change_me", "CHANGE_ME"}
)
_WEAK_DB_PASSWORDS_LOWER: frozenset[str] = frozenset(
    p.lower() for p in WEAK_DB_PASSWORDS
)


def _read_env_fallback(env_path: Path) -> dict[str, str]:
    """Reads KEY=VALUE pairs from a local .env file without overwriting process env."""
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cleaned_key = key.strip()
        cleaned_val = val.strip()
        if (
            len(cleaned_val) >= 2
            and cleaned_val[0] == cleaned_val[-1]
            and cleaned_val[0] in ("'", '"')
        ):
            cleaned_val = cleaned_val[1:-1]
        if cleaned_key:
            values[cleaned_key] = cleaned_val
    return values


def _get_setting(name: str, env_file_values: dict[str, str]) -> str | None:
    env_val = os.environ.get(name)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    file_val = env_file_values.get(name)
    if file_val is not None and file_val.strip():
        return file_val.strip()
    return None


def normalize_asyncpg_url(raw_url: str) -> str:
    """Normalizes SQLAlchemy asyncpg URLs to standard asyncpg PostgreSQL DSNs."""
    cleaned = raw_url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    return cleaned


def validate_role_password(env_var_name: str, password: str | None) -> str:
    """Validates password presence, minimum length, and absence from weak defaults."""
    if not password or not password.strip():
        raise ValueError(f"{env_var_name} is required to provision database roles.")
    cleaned = password.strip()
    if len(cleaned) < MIN_PASSWORD_LENGTH:
        raise ValueError(
            f"{env_var_name} must be at least {MIN_PASSWORD_LENGTH} characters long."
        )
    if cleaned in WEAK_DB_PASSWORDS or cleaned.lower() in _WEAK_DB_PASSWORDS_LOWER:
        raise ValueError(
            f"{env_var_name} must not use a weak or legacy default password."
        )
    return cleaned


async def provision_roles(
    admin_url: str,
    app_password: str,
    migrator_password: str,
) -> None:
    """Grants LOGIN and sets passwords on agentic_hr_migrator and agentic_hr_app."""
    validated_app_pw = validate_role_password("DB_APP_PASSWORD", app_password)
    validated_migrator_pw = validate_role_password(
        "DB_MIGRATOR_PASSWORD", migrator_password
    )
    dsn = normalize_asyncpg_url(admin_url)

    conn = await asyncpg.connect(dsn)
    try:
        for role_name, role_password in (
            ("agentic_hr_migrator", validated_migrator_pw),
            ("agentic_hr_app", validated_app_pw),
        ):
            role_exists = await conn.fetchval(
                "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = $1",
                role_name,
            )
            if not role_exists:
                raise RuntimeError(
                    f"Required PostgreSQL role '{role_name}' does not exist. "
                    "Run 'uv run alembic upgrade head' before provisioning role passwords."
                )
            ddl = await conn.fetchval(
                "SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', $1::text, $2::text)",
                role_name,
                role_password,
            )
            if not isinstance(ddl, str) or not ddl.startswith("ALTER ROLE "):
                raise RuntimeError(f"Unexpected DDL returned for role '{role_name}'.")
            await conn.execute(ddl)

        alembic_table_exists = await conn.fetchval(
            """
            SELECT 1
            FROM pg_catalog.pg_tables
            WHERE schemaname = 'public' AND tablename = 'alembic_version'
            """
        )
        if alembic_table_exists:
            await conn.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.alembic_version "
                "TO agentic_hr_migrator;"
            )
            await conn.execute(
                "GRANT SELECT ON TABLE public.alembic_version TO agentic_hr_app;"
            )
    finally:
        await conn.close()


def main() -> None:
    env_file_values = _read_env_fallback(REPO_ROOT / ".env")
    raw_admin_url = _get_setting(
        "PROVISION_ADMIN_URL", env_file_values
    ) or _get_setting("MIGRATION_DATABASE_URL", env_file_values)
    if not raw_admin_url:
        print(
            "ERROR: PROVISION_ADMIN_URL or MIGRATION_DATABASE_URL must be set.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        app_password = validate_role_password(
            "DB_APP_PASSWORD", _get_setting("DB_APP_PASSWORD", env_file_values)
        )
        migrator_password = validate_role_password(
            "DB_MIGRATOR_PASSWORD",
            _get_setting("DB_MIGRATOR_PASSWORD", env_file_values),
        )
        asyncio.run(provision_roles(raw_admin_url, app_password, migrator_password))
    except (ValueError, RuntimeError, asyncpg.PostgresError, OSError) as exc:
        print(f"ERROR: Database role provisioning failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    print(
        "Database roles provisioned successfully (agentic_hr_migrator, agentic_hr_app)."
    )


if __name__ == "__main__":
    main()
