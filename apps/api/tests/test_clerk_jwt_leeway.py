"""
Paired regression & adversarial tests for P2-53:
Bounded Clerk JWT clock-skew leeway on exp, nbf, and iat claims.
"""

import logging
import time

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

_TEST_KID = "leeway-test-kid-01"
_TEST_ISSUER = "https://clerk.leeway-test.local"
_TEST_JWKS_URL = "https://clerk.leeway-test.local/.well-known/jwks.json"
_STRONG_APP_PW = "StrongAppPass_9876543210_Secure"
_STRONG_MIG_PW = "StrongMigPass_9876543210_Secure"

_PRIVATE_KEY = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)
_PUBLIC_KEY = _PRIVATE_KEY.public_key()
_OTHER_KEY = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)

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
    "FIELD_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
    "RATE_LIMIT_FAIL_OPEN": False,
    "STORAGE_BACKEND": "s3",
    "STORAGE_BUCKET": "agentic-hr-prod-vault",
    "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
    "FRONTEND_BASE_URL": "https://app.example.com",
}


@pytest.fixture(autouse=True)
def _setup_leeway_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CLERK_ISSUER", _TEST_ISSUER)
    monkeypatch.setattr(settings, "CLERK_JWKS_URL", _TEST_JWKS_URL)
    monkeypatch.setattr(settings, "CLERK_AUTHORIZED_PARTY", None)
    monkeypatch.setattr(settings, "CLERK_JWT_LEEWAY_SECONDS", 15)
    register_test_signing_key(_TEST_KID, _PUBLIC_KEY)
    try:
        yield
    finally:
        clear_test_signing_keys()


def _sign(
    payload: dict[str, object],
    *,
    key: object = _PRIVATE_KEY,
    algorithm: str = "RS256",
    kid: str = _TEST_KID,
) -> str:
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})


def test_default_leeway_accepts_8s_skew_on_exp_nbf_iat() -> None:
    now = int(time.time())

    # exp 8s in the past -> accepted under 15s leeway
    exp_tok = _sign(
        {"sub": "user_1", "iss": _TEST_ISSUER, "iat": now - 68, "nbf": now - 68, "exp": now - 8}
    )
    assert verify_clerk_token(exp_tok)["sub"] == "user_1"

    # nbf 8s in the future -> accepted under 15s leeway
    nbf_tok = _sign(
        {"sub": "user_2", "iss": _TEST_ISSUER, "iat": now, "nbf": now + 8, "exp": now + 60}
    )
    assert verify_clerk_token(nbf_tok)["sub"] == "user_2"

    # iat 8s in the future -> accepted under 15s leeway
    iat_tok = _sign(
        {"sub": "user_3", "iss": _TEST_ISSUER, "iat": now + 8, "nbf": now, "exp": now + 60}
    )
    assert verify_clerk_token(iat_tok)["sub"] == "user_3"


def test_default_leeway_rejects_25s_skew_and_logs_leeway_without_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = int(time.time())

    exp_tok = _sign(
        {"sub": "user_1", "iss": _TEST_ISSUER, "iat": now - 90, "nbf": now - 90, "exp": now - 25}
    )
    with (
        caplog.at_level(logging.INFO, logger="agentic_hr.clerk"),
        pytest.raises(HTTPException) as exc_exp,
    ):
        verify_clerk_token(exp_tok)
    assert exc_exp.value.status_code == 401
    assert "expired" in exc_exp.value.detail.lower()
    assert "leeway_s=15" in caplog.text
    assert exp_tok not in caplog.text

    caplog.clear()
    nbf_tok = _sign(
        {"sub": "user_2", "iss": _TEST_ISSUER, "iat": now, "nbf": now + 25, "exp": now + 120}
    )
    with (
        caplog.at_level(logging.INFO, logger="agentic_hr.clerk"),
        pytest.raises(HTTPException) as exc_nbf,
    ):
        verify_clerk_token(nbf_tok)
    assert exc_nbf.value.status_code == 401
    assert "not yet valid" in exc_nbf.value.detail.lower()
    assert "leeway_s=15" in caplog.text
    assert nbf_tok not in caplog.text

    caplog.clear()
    iat_tok = _sign(
        {"sub": "user_3", "iss": _TEST_ISSUER, "iat": now + 25, "nbf": now, "exp": now + 120}
    )
    with (
        caplog.at_level(logging.INFO, logger="agentic_hr.clerk"),
        pytest.raises(HTTPException) as exc_iat,
    ):
        verify_clerk_token(iat_tok)
    assert exc_iat.value.status_code == 401
    assert "not yet valid" in exc_iat.value.detail.lower()
    assert "leeway_s=15" in caplog.text
    assert iat_tok not in caplog.text


def test_invalid_iat_type_returns_401_and_logs_leeway_without_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = int(time.time())
    bad_iat_tok = _sign(
        {"sub": "user_bad_iat", "iss": _TEST_ISSUER, "iat": "not-an-int", "exp": now + 60}
    )
    with (
        caplog.at_level(logging.INFO, logger="agentic_hr.clerk"),
        pytest.raises(HTTPException) as exc_info,
    ):
        verify_clerk_token(bad_iat_tok)
    assert exc_info.value.status_code == 401
    assert "issued-at" in exc_info.value.detail.lower()
    assert "leeway_s=15" in caplog.text
    assert bad_iat_tok not in caplog.text


def test_zero_leeway_strictly_rejects_2s_skew(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CLERK_JWT_LEEWAY_SECONDS", 0)
    now = int(time.time())

    exp_tok = _sign({"sub": "u1", "iss": _TEST_ISSUER, "exp": now - 2})
    with pytest.raises(HTTPException) as exc_exp:
        verify_clerk_token(exp_tok)
    assert exc_exp.value.status_code == 401

    nbf_tok = _sign({"sub": "u2", "iss": _TEST_ISSUER, "nbf": now + 2, "exp": now + 60})
    with pytest.raises(HTTPException) as exc_nbf:
        verify_clerk_token(nbf_tok)
    assert exc_nbf.value.status_code == 401


def test_security_checks_remain_strict_at_max_leeway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CLERK_JWT_LEEWAY_SECONDS", 60)
    monkeypatch.setattr(settings, "CLERK_AUTHORIZED_PARTY", "https://allowed.example")
    now = int(time.time())

    # Wrong signature
    forged = _sign(
        {"sub": "u1", "iss": _TEST_ISSUER, "azp": "https://allowed.example", "exp": now + 60},
        key=_OTHER_KEY,
    )
    with pytest.raises(HTTPException) as exc_sig:
        verify_clerk_token(forged)
    assert exc_sig.value.status_code == 401

    # Unsupported HS256 algorithm
    hs_tok = jwt.encode(
        {"sub": "u1", "iss": _TEST_ISSUER, "exp": now + 60},
        "symmetric-secret-at-least-32-bytes-long",
        algorithm="HS256",
        headers={"kid": _TEST_KID},
    )
    with pytest.raises(HTTPException) as exc_alg:
        verify_clerk_token(hs_tok)
    assert exc_alg.value.status_code == 401

    # Wrong issuer
    bad_iss = _sign(
        {
            "sub": "u1",
            "iss": "https://evil.example",
            "azp": "https://allowed.example",
            "exp": now + 60,
        }
    )
    with pytest.raises(HTTPException) as exc_iss:
        verify_clerk_token(bad_iss)
    assert exc_iss.value.status_code == 401

    # Disallowed azp
    bad_azp = _sign(
        {"sub": "u1", "iss": _TEST_ISSUER, "azp": "https://evil.example", "exp": now + 60}
    )
    with pytest.raises(HTTPException) as exc_azp:
        verify_clerk_token(bad_azp)
    assert exc_azp.value.status_code == 401


def test_settings_leeway_bounds_and_staging_prod_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLERK_JWT_LEEWAY_SECONDS", raising=False)

    # Non-production allows 0..60 and rejects outside
    for env_name in ("development", "test"):
        for valid_val in (0, 15, 60):
            cfg = Settings(
                _env_file=None,
                ENVIRONMENT=env_name,
                DATABASE_URL=f"postgresql+asyncpg://u:{_STRONG_APP_PW}@localhost:5432/db",
                CLERK_JWT_LEEWAY_SECONDS=valid_val,
            )
            assert cfg.CLERK_JWT_LEEWAY_SECONDS == valid_val
        for invalid_val in (-1, 61):
            with pytest.raises(ValidationError):
                Settings(
                    _env_file=None,
                    ENVIRONMENT=env_name,
                    DATABASE_URL=f"postgresql+asyncpg://u:{_STRONG_APP_PW}@localhost:5432/db",
                    CLERK_JWT_LEEWAY_SECONDS=invalid_val,
                )

    # Staging/production allows 0..30 and rejects > 30
    for env_name in ("staging", "production"):
        for valid_val in (0, 15, 30):
            cfg = Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_KWARGS,
                    "ENVIRONMENT": env_name,
                    "CLERK_JWT_LEEWAY_SECONDS": valid_val,
                },
            )
            assert cfg.CLERK_JWT_LEEWAY_SECONDS == valid_val
        for invalid_val in (31, 60):
            with pytest.raises(ValidationError, match="CLERK_JWT_LEEWAY_SECONDS must be <= 30"):
                Settings(
                    _env_file=None,
                    **{
                        **_VALID_PROD_KWARGS,
                        "ENVIRONMENT": env_name,
                        "CLERK_JWT_LEEWAY_SECONDS": invalid_val,
                    },
                )
