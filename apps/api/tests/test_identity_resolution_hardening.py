"""
Paired regression & adversarial tests for P2-03 and P2-33:
- AUTH_EMAIL_LINKING_ENABLED fail-closed default (403 even with matching verified email)
- Strict email_verified=True requirement (unverified / omitted / legacy claims rejected)
- Duplicate case-variant email rows -> 403 AMBIGUOUS_IDENTITY (never 500)
- Verified Clerk API email lookup executes outside open DB transaction (zero MissingGreenlet)
- Zero email addresses leaked into application logs across all denial paths
- Live pg_policies catalog check confirming email branch removed from users_select_policy
"""

import logging
import time
import uuid

import asyncpg
import httpx
import jwt
import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.clerk import clear_test_signing_keys, register_test_signing_key
from app.core.config import settings
from tests.isolation_harness import (
    APP_DB_URL,
    MIGRATION_DB_URL,
    MultiTenantTestContext,
)

TEST_KID = "test-id-hardening-kid-01"
TEST_ISSUER = "https://clerk.test.agentic-hr.local"
TEST_JWKS_URL = "https://clerk.test.agentic-hr.local/.well-known/jwks.json"

_private_key = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)
_public_key = _private_key.public_key()


def _sign_token(
    sub: str,
    org_id: str = "org_acme_tech_01",
    extra_claims: dict[str, object] | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "sub": sub,
        "iss": TEST_ISSUER,
        "iat": now,
        "nbf": now - 5,
        "exp": now + 600,
        "org_id": org_id,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, _private_key, algorithm="RS256", headers={"kid": TEST_KID})


@pytest.fixture(autouse=True)
def _register_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "CLERK_ISSUER", TEST_ISSUER)
    monkeypatch.setattr(settings, "CLERK_JWKS_URL", TEST_JWKS_URL)
    register_test_signing_key(TEST_KID, _public_key)
    yield
    clear_test_signing_keys()


@pytest.mark.asyncio
async def test_email_linking_disabled_by_default_and_unverified_rejected(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    target_email = "agentic.hr.test.ubaid.employee@gmail.com"
    caplog.set_level(logging.DEBUG, logger="agentic_hr")

    # 1. AUTH_EMAIL_LINKING_ENABLED=False -> 403 even with email_verified=True
    monkeypatch.setattr(settings, "AUTH_EMAIL_LINKING_ENABLED", False)
    tok_verified = _sign_token(
        sub="user_unlinked_emp_disabled",
        extra_claims={"email": target_email, "email_verified": True},
    )
    r_disabled = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tok_verified}"},
    )
    assert r_disabled.status_code == 403
    assert target_email not in caplog.text

    # 2. AUTH_EMAIL_LINKING_ENABLED=True + email_verified=False / omitted / legacy fields -> 403
    monkeypatch.setattr(settings, "AUTH_EMAIL_LINKING_ENABLED", True)
    for bad_claims in (
        {"email": target_email, "email_verified": False},
        {"email": target_email},
        {"primary_email": target_email, "email_verified": True},
        {"email_address": target_email, "email_verified": True},
    ):
        tok_bad = _sign_token(sub="user_unlinked_emp_unverified", extra_claims=bad_claims)
        r_bad = await async_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {tok_bad}"},
        )
        assert r_bad.status_code == 403
    assert target_email not in caplog.text


@pytest.mark.asyncio
async def test_verified_email_linking_jwt_and_clerk_api_fallback_succeed(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.security as security_mod

    monkeypatch.setattr(settings, "AUTH_EMAIL_LINKING_ENABLED", True)

    # 1. Verified email claim (mixed-case) links cleanly to seeded employee
    tok_upper = _sign_token(
        sub="user_unlinked_emp_verified",
        extra_claims={
            "email": "AGENTIC.HR.TEST.UBAID.EMPLOYEE@gmail.com",
            "email_verified": True,
        },
    )
    r_upper = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tok_upper}"},
    )
    assert r_upper.status_code == 200, r_upper.text
    assert r_upper.json()["email"] == "agentic.hr.test.ubaid.employee@gmail.com"
    assert r_upper.json()["role"] == "employee"

    # 2. Clerk Backend API fallback (when email omitted from JWT)
    lookup_calls = 0

    async def _fake_clerk_lookup(clerk_user_id: str) -> str | None:
        nonlocal lookup_calls
        lookup_calls += 1
        if clerk_user_id == "user_unlinked_emp_api":
            return "agentic.hr.test.ubaid.employee@gmail.com"
        return None

    monkeypatch.setattr(security_mod, "resolve_clerk_user_email", _fake_clerk_lookup)
    tok_api = _sign_token(sub="user_unlinked_emp_api")

    # When CLERK_SECRET_KEY is None, resolve_clerk_user_email must NOT be called
    monkeypatch.setattr(settings, "CLERK_SECRET_KEY", None)
    r_no_secret = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tok_api}"},
    )
    assert r_no_secret.status_code == 403
    assert lookup_calls == 0

    # When CLERK_SECRET_KEY is configured, fallback succeeds without MissingGreenlet
    monkeypatch.setattr(settings, "CLERK_SECRET_KEY", "sk_test_dummy")
    r_api = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tok_api}"},
    )
    assert r_api.status_code == 200, r_api.text
    assert r_api.json()["email"] == "agentic.hr.test.ubaid.employee@gmail.com"
    assert lookup_calls == 1


@pytest.mark.asyncio
async def test_duplicate_case_variant_emails_return_403_ambiguous_identity(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    acme = isolation_context.company_a
    suffix = uuid.uuid4().hex[:8]
    email_lower = f"dup.identity.{suffix}@acme.test"
    email_mixed = f"Dup.Identity.{suffix}@acme.test"
    u1_id = uuid.uuid4()
    u2_id = uuid.uuid4()
    m1_id = uuid.uuid4()
    m2_id = uuid.uuid4()

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        emp_role_id = await conn.fetchval(
            "SELECT id FROM public.roles WHERE role_key = 'employee';"
        )
        await conn.execute(
            """
            INSERT INTO public.users (id, clerk_user_id, email, name)
            VALUES ($1, $2, $3, 'Dup User One'), ($4, $5, $6, 'Dup User Two');
            """,
            u1_id,
            f"user_dup_one_{suffix}",
            email_lower,
            u2_id,
            f"user_dup_two_{suffix}",
            email_mixed,
        )
        await conn.execute(
            """
            INSERT INTO public.memberships (id, tenant_id, user_id, role_id, status)
            VALUES ($1, $2::uuid, $3, $4, 'active'), ($5, $2::uuid, $6, $4, 'active');
            """,
            m1_id,
            acme.tenant_id,
            u1_id,
            emp_role_id,
            m2_id,
            u2_id,
        )

        monkeypatch.setattr(settings, "AUTH_EMAIL_LINKING_ENABLED", True)
        caplog.set_level(logging.DEBUG, logger="agentic_hr")

        tok_dup = _sign_token(
            sub=f"user_incoming_dup_{suffix}",
            org_id=acme.clerk_org_id,
            extra_claims={"email": email_lower, "email_verified": True},
        )
        resp = await async_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {tok_dup}"},
        )
        assert resp.status_code == 403
        assert "AMBIGUOUS_IDENTITY" in resp.json()["error"]["message"]
        assert email_lower not in caplog.text
        assert email_mixed not in caplog.text
    finally:
        await conn.execute("DELETE FROM public.memberships WHERE id IN ($1, $2);", m1_id, m2_id)
        await conn.execute("DELETE FROM public.users WHERE id IN ($1, $2);", u1_id, u2_id)
        await conn.close()


@pytest.mark.asyncio
async def test_users_select_policy_rls_has_no_email_branch() -> None:
    conn = await asyncpg.connect(APP_DB_URL)
    try:
        qual = await conn.fetchval(
            """
            SELECT qual
            FROM pg_catalog.pg_policies
            WHERE schemaname = 'public'
              AND tablename = 'users'
              AND policyname = 'users_select_policy';
            """
        )
        assert qual is not None
        assert "email" not in qual.lower(), (
            f"users_select_policy still contains email branch: {qual}"
        )

        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', '', true);")
            await conn.execute(
                "SELECT set_config('app.clerk_user_id', 'agentic.hr.test.ubaid.owner@gmail.com', true);"
            )
            count = await conn.fetchval("SELECT count(*) FROM public.users;")
            assert count == 0
    finally:
        await conn.close()
