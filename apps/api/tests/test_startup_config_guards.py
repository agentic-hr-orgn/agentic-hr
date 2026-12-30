"""
Paired regression & adversarial tests for P1-01, P3-28, P2-01, P0-01d, and P3-03:
- Fail-closed ENVIRONMENT validation (no default; rejects missing/local/ci/prod)
- Identical staging & production hardening (DB credentials, Clerk HTTPS/host/azp, fallback bans)
- Import-time & runtime isolation of app.core.dev_auth and mock tokens
- Non-production enforcement on register_test_signing_key / clear_test_signing_keys / overrides
- 503 AUTH_NOT_CONFIGURED when Clerk issuer/JWKS unset; azp allowlist; malformed JWT -> 401
- seed.py exit code 2 on missing FIELD_ENCRYPTION_KEY; provision_db_roles password validation
"""

import importlib
import logging
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.clerk import (
    clear_test_signing_keys,
    register_test_signing_key,
    verify_clerk_token,
)
from app.core.config import Settings, settings
from tests.isolation_harness import MultiTenantTestContext

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

validate_role_password = importlib.import_module(
    "scripts.provision_db_roles"
).validate_role_password

_STRONG_APP_PW = "StrongAppPass_9876543210_Secure"
_STRONG_MIG_PW = "StrongMigPass_9876543210_Secure"
_VALID_PROD_KWARGS = {
    "ENVIRONMENT": "production",
    "USE_FAKE_INTEGRATIONS": False,
    "DEBUG": False,
    "DEV_CLERK_ORG_FALLBACK": False,
    "AUTH_EMAIL_LINKING_ENABLED": False,
    "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{_STRONG_APP_PW}@db.prod.local:5432/agentic_hr",
    "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{_STRONG_MIG_PW}@db.prod.local:5432/agentic_hr",
    "CLERK_ISSUER": "https://clerk.example.com",
    "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
    "CLERK_AUTHORIZED_PARTY": "https://app.example.com,https://admin.example.com",
    "SECRET_KEY": "prod-secret-key-at-least-32-bytes-long-verified",
    "FIELD_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
    "RATE_LIMIT_FAIL_OPEN": False,
    "STORAGE_BACKEND": "s3",
    "STORAGE_BUCKET": "agentic-hr-prod-vault",
    "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
    "FRONTEND_BASE_URL": "https://app.example.com",
}

_SENSITIVE_ENV_VARS = (
    "ENVIRONMENT",
    "APP_ENV",
    "DATABASE_URL",
    "MIGRATION_DATABASE_URL",
    "CLERK_ISSUER",
    "CLERK_JWKS_URL",
    "CLERK_AUTHORIZED_PARTY",
    "CLERK_JWT_LEEWAY_SECONDS",
    "DEV_CLERK_ORG_FALLBACK",
    "AUTH_EMAIL_LINKING_ENABLED",
    "USE_FAKE_INTEGRATIONS",
    "DEBUG",
    "SECRET_KEY",
    "FIELD_ENCRYPTION_KEY",
    "FIELD_ENCRYPTION_KEY_ID",
    "FIELD_ENCRYPTION_SECONDARY_KEYS",
    "FIELD_ENCRYPTION_PREVIOUS_KEYS",
    "RATE_LIMIT_FAIL_OPEN",
    "REDIS_URL",
    "TEMPORAL_ADDRESS",
    "TEMPORAL_NAMESPACE",
    "TEMPORAL_TLS_ENABLED",
    "TEMPORAL_API_KEY",
    "TEMPORAL_TLS_CA_CERT_PATH",
    "TEMPORAL_TLS_CLIENT_CERT_PATH",
    "TEMPORAL_TLS_CLIENT_KEY_PATH",
    "DB_STATEMENT_TIMEOUT_MS",
    "FRONTEND_BASE_URL",
    "CHEAP_FALLBACK_PROVIDER",
    "CHEAP_FALLBACK_MODEL_ID",
    "CHEAP_FALLBACK_API_KEY",
    "STRONG_FALLBACK_PROVIDER",
    "STRONG_FALLBACK_MODEL_ID",
    "STRONG_FALLBACK_API_KEY",
    "REASONING_FALLBACK_PROVIDER",
    "REASONING_FALLBACK_MODEL_ID",
    "REASONING_FALLBACK_API_KEY",
    "MODEL_FALLBACK_DATA_PROCESSING_ACK",
    "MODEL_FALLBACK_MAX_RETRIES",
    "MODEL_PRIMARY_CIRCUIT_THRESHOLD",
    "MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS",
    "STORAGE_BACKEND",
    "STORAGE_BUCKET",
    "STORAGE_PREFIX",
    "STORAGE_REGION",
    "STORAGE_ENDPOINT_URL",
    "STORAGE_KMS_KEY_ID",
    "POLICY_PARSE_ISOLATION",
    "POLICY_BRAIN_FORCE_MODEL_NODES",
    "LANGFUSE_TRACING_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
)


def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _SENSITIVE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_environment_required_and_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_settings_env(monkeypatch)

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            DATABASE_URL=f"postgresql+asyncpg://u:{_STRONG_APP_PW}@localhost:5432/db",
        )

    for bad_env in ("prod", "local", "ci", ""):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                ENVIRONMENT=bad_env,
                DATABASE_URL=f"postgresql+asyncpg://u:{_STRONG_APP_PW}@localhost:5432/db",
            )


def test_development_and_test_construct_cleanly_with_extra_ignore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_settings_env(monkeypatch)
    for env_name in ("development", "test", "  Test  "):
        cfg = Settings(
            _env_file=None,
            ENVIRONMENT=env_name,
            APP_ENV="legacy-ignored",
            DATABASE_URL=f"postgresql+asyncpg://u:{_STRONG_APP_PW}@localhost:5432/db",
            REDIS_URL="",
            TEMPORAL_ADDRESS="   ",
        )
        assert cfg.is_non_production is True
        assert cfg.REDIS_URL == "redis://localhost:6379/0"
        assert cfg.TEMPORAL_ADDRESS == "localhost:7233"


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_staging_and_production_enforce_all_fail_closed_guards(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_name: str,
) -> None:
    _clear_settings_env(monkeypatch)

    valid_cfg = Settings(_env_file=None, **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name})
    assert valid_cfg.is_non_production is False

    # Runtime API/worker no longer requires MIGRATION_DATABASE_URL in staging/production
    # (Migration 0031), but still validates its credentials when explicitly supplied.
    no_mig_cfg = Settings(
        _env_file=None,
        **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "MIGRATION_DATABASE_URL": None},
    )
    assert no_mig_cfg.MIGRATION_DATABASE_URL is None
    with pytest.raises(ValidationError, match="MIGRATION_DATABASE_URL"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "MIGRATION_DATABASE_URL": "postgresql+asyncpg://agentic_hr_migrator:postgres@db.prod.local:5432/agentic_hr",
            },
        )

    # Weak / default / empty DB passwords rejected
    legacy_app_pw = "agentic_hr_app" + "_secret"
    legacy_mig_pw = "agentic_hr_migrator" + "_secret"
    for weak_pw in (
        "",
        "postgres",
        "password",
        "changeme",
        "CHANGE_ME",
        legacy_app_pw,
        legacy_mig_pw,
    ):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_KWARGS,
                    "ENVIRONMENT": env_name,
                    "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{weak_pw}@db.prod.local:5432/agentic_hr",
                },
            )

    # Clerk URLs & azp guards
    with pytest.raises(ValidationError, match="CLERK_ISSUER"):
        Settings(
            _env_file=None,
            **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "CLERK_ISSUER": None},
        )
    with pytest.raises(ValidationError, match="CLERK_ISSUER"):
        Settings(
            _env_file=None,
            **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "CLERK_AUTHORIZED_PARTY": None},
        )
    with pytest.raises(ValidationError, match="https://"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "CLERK_ISSUER": "http://clerk.example.com",
                "CLERK_JWKS_URL": "http://clerk.example.com/.well-known/jwks.json",
            },
        )
    with pytest.raises(ValidationError, match="host must match"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "CLERK_JWKS_URL": "https://other.example.com/.well-known/jwks.json",
            },
        )
    with pytest.raises(ValidationError, match="empty entries"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "CLERK_AUTHORIZED_PARTY": "https://app.example.com,",
            },
        )

    # Redis & Temporal guards in staging/production
    for bad_redis in ("", "   ", "http://redis.local:6379"):
        with pytest.raises(ValidationError, match="REDIS_URL"):
            Settings(
                _env_file=None,
                **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "REDIS_URL": bad_redis},
            )
    with pytest.raises(ValidationError, match="TEMPORAL_ADDRESS"):
        Settings(
            _env_file=None,
            **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "TEMPORAL_ADDRESS": "   "},
        )

    # FRONTEND_BASE_URL guards in staging/production (P3-53)
    for bad_frontend_url in (
        "",
        "   ",
        "http://app.example.com",
        "https://localhost:3000",
        "https://127.0.0.1:3000",
        "https://sub.localhost",
        "https://<your-app>.example.com",
    ):
        with pytest.raises(ValidationError, match="FRONTEND_BASE_URL"):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_KWARGS,
                    "ENVIRONMENT": env_name,
                    "FRONTEND_BASE_URL": bad_frontend_url,
                },
            )

    # Fallback / debug / fake-integration bans
    for bad_override in (
        {"DEV_CLERK_ORG_FALLBACK": True},
        {"DEBUG": True},
        {"USE_FAKE_INTEGRATIONS": True},
        {"POLICY_PARSE_ISOLATION": "inline"},
        {"POLICY_BRAIN_FORCE_MODEL_NODES": True},
        {
            "LANGFUSE_TRACING_ENABLED": True,
            "USE_FAKE_INTEGRATIONS": True,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",
            "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        },
        {
            "LANGFUSE_TRACING_ENABLED": True,
            "LANGFUSE_PUBLIC_KEY": "",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",
            "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        },
        {
            "LANGFUSE_TRACING_ENABLED": True,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "",
            "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        },
        {
            "LANGFUSE_TRACING_ENABLED": True,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",
            "LANGFUSE_BASE_URL": "http://langfuse.internal",
        },
    ):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, **bad_override},
            )

    # Valid Langfuse config in staging/production passes
    lf_valid = Settings(
        _env_file=None,
        **{
            **_VALID_PROD_KWARGS,
            "ENVIRONMENT": env_name,
            "LANGFUSE_TRACING_ENABLED": True,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-valid",
            "LANGFUSE_SECRET_KEY": "sk-lf-valid",
            "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        },
    )
    assert lf_valid.LANGFUSE_TRACING_ENABLED is True

    # AUTH_EMAIL_LINKING_ENABLED=True allowed with explicit startup warning
    with caplog.at_level(logging.WARNING, logger="agentic_hr.config"):
        Settings(
            _env_file=None,
            **{**_VALID_PROD_KWARGS, "ENVIRONMENT": env_name, "AUTH_EMAIL_LINKING_ENABLED": True},
        )
    assert "verified-email login linking is opted in" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["staging", "production"])
async def test_mock_tokens_dev_auth_and_test_keys_blocked_in_restricted_envs(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    import app.core.dev_auth as dev_auth_mod

    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", True)

    # 1. API rejects mock:, MOCK:, and whitespace-padded mock tokens with 401
    for header_val in (
        "Bearer mock:x@y.z:org_acme_tech_01",
        "Bearer MOCK:x@y.z:org_acme_tech_01",
        "Bearer   mock:x@y.z:org_acme_tech_01",
    ):
        resp = await async_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": header_val},
        )
        assert resp.status_code == 401
        assert "disabled" in resp.json()["error"]["message"].lower()

    # 2. Direct call to parse_mock_token raises RuntimeError
    with pytest.raises(RuntimeError, match="strictly disabled"):
        dev_auth_mod.parse_mock_token("mock:x@y.z:org_acme_tech_01")

    # 3. Re-importing app.core.dev_auth raises RuntimeError at import time
    saved_mod = sys.modules.pop("app.core.dev_auth", None)
    try:
        with pytest.raises(RuntimeError, match="strictly disabled"):
            importlib.import_module("app.core.dev_auth")
    finally:
        if saved_mod is not None:
            sys.modules["app.core.dev_auth"] = saved_mod

    # 4. Test signing key registration & clearing forbidden outside non-production
    priv = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )
    with pytest.raises(RuntimeError, match="strictly forbidden"):
        register_test_signing_key("evil-kid", priv.public_key())
    with pytest.raises(RuntimeError, match="strictly forbidden"):
        clear_test_signing_keys()


def test_jwks_override_ignored_and_clerk_config_and_azp_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )
    pub = priv.public_key()
    kid = "guard-test-kid-01"
    issuer = "https://clerk.guard-test.local"
    jwks_url = "https://clerk.guard-test.local/.well-known/jwks.json"

    register_test_signing_key(kid, pub)
    try:
        monkeypatch.setattr(settings, "CLERK_ISSUER", issuer)
        monkeypatch.setattr(settings, "CLERK_JWKS_URL", jwks_url)
        monkeypatch.setattr(
            settings,
            "CLERK_AUTHORIZED_PARTY",
            "https://app.example.com,https://admin.example.com",
        )

        now = int(time.time())
        valid_token = jwt.encode(
            {
                "sub": "user_test_owner_01",
                "iss": issuer,
                "iat": now,
                "nbf": now - 5,
                "exp": now + 600,
                "azp": "https://admin.example.com",
            },
            priv,
            algorithm="RS256",
            headers={"kid": kid},
        )
        claims = verify_clerk_token(valid_token)
        assert claims["azp"] == "https://admin.example.com"

        # Missing or wrong azp -> 401
        for bad_payload in (
            {"sub": "u1", "iss": issuer, "exp": now + 600},
            {"sub": "u1", "iss": issuer, "exp": now + 600, "azp": "https://evil.example.com"},
        ):
            bad_token = jwt.encode(
                bad_payload,
                priv,
                algorithm="RS256",
                headers={"kid": kid},
            )
            with pytest.raises(HTTPException) as exc_info:
                verify_clerk_token(bad_token)
            assert exc_info.value.status_code == 401

        # Malformed JWT header -> 401 (never 500)
        with pytest.raises(HTTPException) as exc_mal:
            verify_clerk_token("not-even-a-jwt")
        assert exc_mal.value.status_code == 401

        # Unconfigured Clerk issuer -> 503 AUTH_NOT_CONFIGURED
        monkeypatch.setattr(settings, "CLERK_ISSUER", None)
        with pytest.raises(HTTPException) as exc_503:
            verify_clerk_token(valid_token)
        assert exc_503.value.status_code == 503
        assert "AUTH_NOT_CONFIGURED" in exc_503.value.detail

        # In production, registered _jwks_override_keys is ignored -> cannot pass via override
        monkeypatch.setattr(settings, "CLERK_ISSUER", issuer)
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        with pytest.raises(HTTPException) as exc_override:
            verify_clerk_token(valid_token)
        assert exc_override.value.status_code == 401
    finally:
        monkeypatch.setattr(settings, "ENVIRONMENT", "test")
        clear_test_signing_keys()


def test_seed_exits_2_on_missing_field_encryption_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = dict(os.environ)
    env["ENVIRONMENT"] = "test"
    env["FIELD_ENCRYPTION_KEY"] = ""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "apps" / "api" / "scripts" / "seed.py")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "FIELD_ENCRYPTION_KEY missing or invalid" in result.stderr


def test_provision_db_roles_rejects_short_and_weak_passwords() -> None:
    with pytest.raises(ValueError, match="at least 24 characters"):
        validate_role_password("DB_APP_PASSWORD", "too-short")
    legacy_app = "agentic_hr_app" + "_secret"
    with pytest.raises(ValueError, match="at least 24 characters"):
        validate_role_password("DB_APP_PASSWORD", legacy_app)
    legacy_migrator_26 = "agentic_hr_migrator" + "_secret"
    with pytest.raises(ValueError, match="weak or legacy"):
        validate_role_password("DB_MIGRATOR_PASSWORD", legacy_migrator_26)
    strong = validate_role_password("DB_APP_PASSWORD", "A" * 24)
    assert len(strong) == 24


@pytest.mark.asyncio
async def test_isolation_context_still_works_with_explicit_issuer(
    isolation_context: MultiTenantTestContext,
) -> None:
    assert isolation_context.company_a.clerk_org_id == "org_acme_tech_01"


def test_uv_lock_filelock_minimum_version() -> None:
    """Verifies P3-06: uv.lock constrains and resolves filelock >= 4.3.2."""
    lock_data = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = [pkg for pkg in lock_data.get("package", []) if pkg.get("name") == "filelock"]
    assert packages, "filelock package entry missing from uv.lock"
    for pkg in packages:
        version_str = str(pkg["version"])
        parts = tuple(int(p) for p in version_str.split(".")[:3])
        assert parts >= (4, 3, 2), f"Expected filelock >= 4.3.2 in uv.lock, got {version_str}"
