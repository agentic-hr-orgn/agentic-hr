"""
Paired Regression & Adversarial Tests for Storage Settings Guards (P2-31 / ADR 013).

Verifies:
- `staging` and `production` reject `STORAGE_BACKEND` of `local` or `memory`
- `staging` and `production` require non-empty, non-placeholder `STORAGE_BUCKET` and `STORAGE_KMS_KEY_ID`
- `staging` and `production` accept valid `s3` and `gcs` configurations
- `development` and `test` accept `local`
- `memory` is accepted strictly in `test` and rejected in `development`, `staging`, and `production`
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings

_VALID_PROD_STORAGE_KWARGS = {
    "ENVIRONMENT": "production",
    "USE_FAKE_INTEGRATIONS": False,
    "DEBUG": False,
    "DEV_CLERK_ORG_FALLBACK": False,
    "AUTH_EMAIL_LINKING_ENABLED": False,
    "DATABASE_URL": "postgresql+asyncpg://agentic_hr_app:StrongAppPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
    "MIGRATION_DATABASE_URL": "postgresql+asyncpg://agentic_hr_migrator:StrongMigPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
    "CLERK_ISSUER": "https://clerk.example.com",
    "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
    "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
    "SECRET_KEY": "prod-secret-key-at-least-32-bytes-long-verified",
    "FIELD_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
    "RATE_LIMIT_FAIL_OPEN": False,
    "STORAGE_BACKEND": "s3",
    "STORAGE_BUCKET": "agentic-hr-prod-vault",
    "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms",
    "FRONTEND_BASE_URL": "https://app.example.com",
}


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_staging_and_production_enforce_cloud_storage_and_kms(env_name: str) -> None:
    """Staging and production reject local/memory and require bucket + KMS key on s3/gcs."""
    for backend in ("s3", "gcs"):
        cfg = Settings(
            _env_file=None,
            **{**_VALID_PROD_STORAGE_KWARGS, "ENVIRONMENT": env_name, "STORAGE_BACKEND": backend},
        )
        assert cfg.STORAGE_BACKEND == backend

    for bad_backend in ("local", "memory"):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_STORAGE_KWARGS,
                    "ENVIRONMENT": env_name,
                    "STORAGE_BACKEND": bad_backend,
                },
            )

    for missing_bucket in (None, "", "   ", "<your-bucket>"):
        with pytest.raises(ValidationError, match="STORAGE_BUCKET"):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_STORAGE_KWARGS,
                    "ENVIRONMENT": env_name,
                    "STORAGE_BUCKET": missing_bucket,
                },
            )

    for missing_kms in (None, "", "   ", "<your-kms-key>"):
        with pytest.raises(ValidationError, match="STORAGE_KMS_KEY_ID"):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_STORAGE_KWARGS,
                    "ENVIRONMENT": env_name,
                    "STORAGE_KMS_KEY_ID": missing_kms,
                },
            )


def test_dev_and_test_accept_local_and_restrict_memory_to_test() -> None:
    """Development and test accept local; memory is accepted only when ENVIRONMENT='test'."""
    db_url = "postgresql+asyncpg://u:StrongPass_9876543210_Secure@localhost:5432/db"

    for env_name in ("development", "test"):
        cfg_local = Settings(
            _env_file=None,
            ENVIRONMENT=env_name,
            DATABASE_URL=db_url,
            STORAGE_BACKEND="local",
        )
        assert cfg_local.STORAGE_BACKEND == "local"

    cfg_mem = Settings(
        _env_file=None,
        ENVIRONMENT="test",
        DATABASE_URL=db_url,
        STORAGE_BACKEND="memory",
    )
    assert cfg_mem.STORAGE_BACKEND == "memory"

    with pytest.raises(ValidationError, match="strictly restricted to ENVIRONMENT='test'"):
        Settings(
            _env_file=None,
            ENVIRONMENT="development",
            DATABASE_URL=db_url,
            STORAGE_BACKEND="memory",
        )
