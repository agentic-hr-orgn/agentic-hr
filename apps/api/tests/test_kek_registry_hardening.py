"""
Paired Regression & Adversarial Tests for Hardened KEK Registry (P2-50).

Proves:
- Active key is never overwritten by colliding historical key ID.
- Duplicate key IDs, duplicate raw JSON keys, and identical 32-byte key material across
  distinct key IDs are rejected with `KeyConfigurationError`.
- Invalid key ID formats (spaces, slashes, empty, >64 chars) are rejected.
- `FIELD_ENCRYPTION_SECONDARY_KEYS` rejects lists, scalars, non-strings, invalid JSON, and
  wrong byte lengths — naming the setting only and never leaking raw key material.
- `FIELD_ENCRYPTION_PREVIOUS_KEYS` works as a validated alias; setting both with differing
  values raises `ValidationError` / `KeyConfigurationError`.
- Staging and production reject `FIELD_ENCRYPTION_KEY_ID == 'dev-kek-v1'` and active key
  matching any historical key.
"""

from __future__ import annotations

import base64
import json
import secrets

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.encryption import (
    KeyConfigurationError,
    KeyRegistry,
    parse_secondary_keys_json,
    validate_key_id,
)

_STRONG_APP_PW = "StrongAppPass_9876543210_Secure"
_STRONG_MIG_PW = "StrongMigPass_9876543210_Secure"
_KEY_1 = secrets.token_bytes(32)
_KEY_2 = secrets.token_bytes(32)
_KEY_3 = secrets.token_bytes(32)
_KEY_1_B64 = base64.b64encode(_KEY_1).decode("ascii")
_KEY_2_B64 = base64.b64encode(_KEY_2).decode("ascii")
_KEY_3_B64 = base64.b64encode(_KEY_3).decode("ascii")

_VALID_PROD_KWARGS: dict[str, object] = {
    "ENVIRONMENT": "production",
    "USE_FAKE_INTEGRATIONS": False,
    "DEBUG": False,
    "DEV_CLERK_ORG_FALLBACK": False,
    "AUTH_EMAIL_LINKING_ENABLED": False,
    "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{_STRONG_APP_PW}@db.prod.local:5432/agentic_hr",
    "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{_STRONG_MIG_PW}@db.prod.local:5432/agentic_hr",
    "CLERK_ISSUER": "https://clerk.example.com",
    "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
    "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
    "SECRET_KEY": "prod-secret-key-at-least-32-bytes-long-verified",
    "FIELD_ENCRYPTION_KEY": _KEY_2_B64,
    "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v2",
    "RATE_LIMIT_FAIL_OPEN": False,
    "STORAGE_BACKEND": "s3",
    "STORAGE_BUCKET": "agentic-hr-prod-vault",
    "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
    "FRONTEND_BASE_URL": "https://app.example.com",
}


def test_01_colliding_historical_key_id_never_overwrites_active() -> None:
    """Fix for (a): historical key ID colliding with active_key_id raises KeyConfigurationError."""
    with pytest.raises(KeyConfigurationError, match="collides"):
        KeyRegistry(
            active_key_id="v2",
            active_key_bytes=_KEY_2,
            historical_keys={"v2": _KEY_1},
        )


def test_02_duplicate_key_material_across_distinct_ids_rejected() -> None:
    """Two distinct key IDs sharing identical 32-byte key material must fail closed."""
    with pytest.raises(KeyConfigurationError, match="identical 32-byte key material"):
        KeyRegistry(
            active_key_id="v2",
            active_key_bytes=_KEY_2,
            historical_keys={"v1": _KEY_2},
        )

    with pytest.raises(KeyConfigurationError, match="identical 32-byte key material"):
        KeyRegistry(
            active_key_id="v3",
            active_key_bytes=_KEY_3,
            historical_keys={"v1": _KEY_1, "v2": _KEY_1},
        )

    reg = KeyRegistry(active_key_id="v1", active_key_bytes=_KEY_1)
    with pytest.raises(KeyConfigurationError, match="already registered"):
        reg.register_key("v1", _KEY_2)
    with pytest.raises(KeyConfigurationError, match="identical 32-byte key material"):
        reg.register_key("v2", _KEY_1)


@pytest.mark.parametrize(
    "bad_id",
    ["", " ", "v1 ", " v1", "v1/v2", "v1:v2", "a" * 65, "key with spaces", "bad$id"],
)
def test_03_invalid_key_ids_rejected(bad_id: str) -> None:
    with pytest.raises(KeyConfigurationError, match="Invalid key ID format"):
        validate_key_id(bad_id)


def test_04_secondary_keys_json_strict_parsing_and_no_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix for (b): non-dict JSON, bad Base64, duplicate JSON keys, and wrong lengths fail closed."""
    assert parse_secondary_keys_json(None) == {}
    assert parse_secondary_keys_json("") == {}
    assert parse_secondary_keys_json("   ") == {}

    secret_canary = base64.b64encode(b"S" * 16).decode("ascii")
    bad_inputs = (
        '["x"]',
        '"scalar"',
        "123",
        "true",
        "{not-json",
        f'{{"v1":"{_KEY_1_B64}","v1":"{_KEY_3_B64}"}}',
        '{"v1": 12345}',
        '{"bad id":"' + _KEY_1_B64 + '"}',
        json.dumps({"short-v1": secret_canary}),
    )
    for raw in bad_inputs:
        with pytest.raises(KeyConfigurationError) as exc_info:
            parse_secondary_keys_json(raw)
        msg = str(exc_info.value)
        assert "FIELD_ENCRYPTION_SECONDARY_KEYS" in msg
        assert secret_canary not in msg
        assert _KEY_1_B64 not in msg

    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY_ID", "dev-kek-v2")
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", _KEY_2_B64)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_SECONDARY_KEYS", '["x"]')
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_PREVIOUS_KEYS", None)
    with pytest.raises(KeyConfigurationError, match="FIELD_ENCRYPTION_SECONDARY_KEYS"):
        KeyRegistry.from_settings()


def test_05_previous_keys_alias_and_mismatch_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev_json = json.dumps({"prod-kek-v1": _KEY_1_B64})
    other_json = json.dumps({"prod-kek-v0": _KEY_3_B64})

    # Alias accepted when secondary is unset
    cfg = Settings(
        _env_file=None, **{**_VALID_PROD_KWARGS, "FIELD_ENCRYPTION_PREVIOUS_KEYS": prev_json}
    )
    assert cfg.FIELD_ENCRYPTION_SECONDARY_KEYS == prev_json

    # Matching both values accepted
    cfg_both = Settings(
        _env_file=None,
        **{
            **_VALID_PROD_KWARGS,
            "FIELD_ENCRYPTION_SECONDARY_KEYS": prev_json,
            "FIELD_ENCRYPTION_PREVIOUS_KEYS": prev_json,
        },
    )
    assert cfg_both.FIELD_ENCRYPTION_SECONDARY_KEYS == prev_json

    # Mismatch rejected at startup Settings validation
    with pytest.raises(ValidationError, match="differing values"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "FIELD_ENCRYPTION_SECONDARY_KEYS": prev_json,
                "FIELD_ENCRYPTION_PREVIOUS_KEYS": other_json,
            },
        )

    # Also rejected in KeyRegistry.from_settings() when mutated directly
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY_ID", "prod-kek-v2")
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", _KEY_2_B64)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_SECONDARY_KEYS", prev_json)
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_PREVIOUS_KEYS", other_json)
    with pytest.raises(KeyConfigurationError, match="differing values"):
        KeyRegistry.from_settings()


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_06_staging_and_production_reject_dev_kek_and_reused_material(env_name: str) -> None:
    with pytest.raises(ValidationError, match="dev-kek-v1"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "FIELD_ENCRYPTION_KEY_ID": "dev-kek-v1",
            },
        )

    reused_secondary = json.dumps({"prod-kek-v1": _KEY_2_B64})
    with pytest.raises(ValidationError, match="identical 32-byte key material"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "FIELD_ENCRYPTION_SECONDARY_KEYS": reused_secondary,
            },
        )

    # Valid dual-key staging/production config passes
    valid_secondary = json.dumps({"prod-kek-v1": _KEY_1_B64})
    cfg = Settings(
        _env_file=None,
        **{
            **_VALID_PROD_KWARGS,
            "ENVIRONMENT": env_name,
            "FIELD_ENCRYPTION_SECONDARY_KEYS": valid_secondary,
        },
    )
    assert cfg.FIELD_ENCRYPTION_KEY_ID == "prod-kek-v2"
