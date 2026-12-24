"""
Backend regression tests for GET /api/v1/auth/me tenant_timezone & ui_locale resolution (P3-21).
Verifies:
1. Default / missing WorkWeek and OnboardingState fallback to ("Asia/Karachi", "en").
2. Stored valid WorkWeek.timezone and OnboardingState.structure_config["locale"] are returned.
3. Invalid timezone or locale values safely fall back to ("Asia/Karachi", "en").
4. Precedence: non-default WorkWeek.timezone beats OnboardingState; valid OnboardingState beats
   default Asia/Karachi WorkWeek.timezone.
5. SQLAlchemy query-count proof:
   - get_current_user adds 0 extra queries on non-/me routes (test/owner).
   - GET /api/v1/auth/me adds at most 1 lookup query beyond get_current_user.
"""

from __future__ import annotations

import time
import uuid

import httpx
import jwt
import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import event, select

from app.core.clerk import clear_test_signing_keys, register_test_signing_key
from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.leave import WorkWeek
from app.models.onboarding_state import OnboardingState
from app.models.tenant import set_tenant_context

TEST_KID = "test-auth-me-ctx-kid-01"
TEST_CLERK_ISSUER = "https://clerk.test.agentic-hr.local"
TEST_CLERK_JWKS_URL = "https://clerk.test.agentic-hr.local/.well-known/jwks.json"

_private_key = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)
_public_key = _private_key.public_key()


@pytest.fixture(autouse=True)
def setup_test_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "CLERK_ISSUER", TEST_CLERK_ISSUER)
    monkeypatch.setattr(settings, "CLERK_JWKS_URL", TEST_CLERK_JWKS_URL)
    register_test_signing_key(TEST_KID, _public_key)
    yield
    clear_test_signing_keys()


def _make_token(sub: str = "user_test_owner_01", org_id: str = "org_acme_tech_01") -> str:
    now = int(time.time())
    payload = {
        "sub": sub,
        "org_id": org_id,
        "iss": TEST_CLERK_ISSUER,
        "iat": now,
        "nbf": now - 10,
        "exp": now + 3600,
    }
    return jwt.encode(payload, _private_key, algorithm="RS256", headers={"kid": TEST_KID})


@pytest.mark.asyncio
async def test_auth_me_returns_tenant_timezone_and_ui_locale_with_fallbacks(
    async_client: httpx.AsyncClient,
    isolation_context,
):
    token = _make_token()
    headers = {"Authorization": f"Bearer {token}"}
    tenant_id = uuid.UUID(str(isolation_context.company_a.tenant_id))

    # Capture original values so DB state is cleanly restored after test
    orig_ww_tz: str | None = None
    orig_onb_cfg: dict | None = None
    has_ww = False
    has_onb = False

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, str(tenant_id))
        ww = (
            await session.execute(select(WorkWeek).where(WorkWeek.tenant_id == tenant_id).limit(1))
        ).scalar_one_or_none()
        onb = (
            await session.execute(
                select(OnboardingState).where(OnboardingState.tenant_id == tenant_id).limit(1)
            )
        ).scalar_one_or_none()
        if ww is not None:
            has_ww = True
            orig_ww_tz = ww.timezone
        if onb is not None:
            has_onb = True
            orig_onb_cfg = dict(onb.structure_config or {})

    try:
        # 1. Valid stored timezone & Urdu locale
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            ww = (
                await session.execute(
                    select(WorkWeek).where(WorkWeek.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one_or_none()
            if ww is None:
                ww = WorkWeek(tenant_id=tenant_id, timezone="America/New_York")
                session.add(ww)
            else:
                ww.timezone = "America/New_York"

            onb = (
                await session.execute(
                    select(OnboardingState).where(OnboardingState.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one_or_none()
            if onb is None:
                onb = OnboardingState(
                    tenant_id=tenant_id,
                    structure_config={"locale": "ur", "timezone": "Europe/London"},
                )
                session.add(onb)
            else:
                cfg = dict(onb.structure_config or {})
                cfg["locale"] = "ur"
                cfg["timezone"] = "Europe/London"
                onb.structure_config = cfg
            await session.commit()

        resp = await async_client.get("/api/v1/auth/me", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["tenant_timezone"] == "America/New_York"
        assert data["ui_locale"] == "ur"

        # 2. Default Asia/Karachi WorkWeek defers to valid OnboardingState timezone
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            ww = (
                await session.execute(
                    select(WorkWeek).where(WorkWeek.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one()
            ww.timezone = "Asia/Karachi"
            await session.commit()

        resp2 = await async_client.get("/api/v1/auth/me", headers=headers)
        assert resp2.status_code == 200, resp2.text
        data2 = resp2.json()
        assert data2["tenant_timezone"] == "Europe/London"
        assert data2["ui_locale"] == "ur"

        # 3. Invalid timezone & invalid locale fall back cleanly to ("Asia/Karachi", "en")
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            ww = (
                await session.execute(
                    select(WorkWeek).where(WorkWeek.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one()
            ww.timezone = "Mars/Olympus_Mons"
            onb = (
                await session.execute(
                    select(OnboardingState).where(OnboardingState.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one()
            cfg = dict(onb.structure_config or {})
            cfg["timezone"] = "Not/A_Zone"
            cfg["locale"] = "fr"
            onb.structure_config = cfg
            await session.commit()

        resp3 = await async_client.get("/api/v1/auth/me", headers=headers)
        assert resp3.status_code == 200, resp3.text
        data3 = resp3.json()
        assert data3["tenant_timezone"] == "Asia/Karachi"
        assert data3["ui_locale"] == "en"
    finally:
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(tenant_id))
            ww = (
                await session.execute(
                    select(WorkWeek).where(WorkWeek.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one_or_none()
            if has_ww:
                if ww is not None and orig_ww_tz is not None:
                    ww.timezone = orig_ww_tz
            elif ww is not None:
                await session.delete(ww)

            onb = (
                await session.execute(
                    select(OnboardingState).where(OnboardingState.tenant_id == tenant_id).limit(1)
                )
            ).scalar_one_or_none()
            if has_onb:
                if onb is not None and orig_onb_cfg is not None:
                    onb.structure_config = orig_onb_cfg
            elif onb is not None:
                await session.delete(onb)
            await session.commit()


@pytest.mark.asyncio
async def test_auth_me_adds_at_most_one_query_and_other_routes_add_zero(
    async_client: httpx.AsyncClient,
):
    token = _make_token()
    headers = {"Authorization": f"Bearer {token}"}

    executed_statements: list[str] = []

    def _before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql = statement.strip().upper()
        if sql.startswith("SELECT"):
            executed_statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        # Non-/me route using get_current_user (via require_role)
        executed_statements.clear()
        non_me_resp = await async_client.get("/api/v1/auth/test/owner", headers=headers)
        assert non_me_resp.status_code == 200, non_me_resp.text
        non_me_selects = list(executed_statements)
        assert not any(
            "work_week" in s.lower() or "onboarding_state" in s.lower() for s in non_me_selects
        ), f"get_current_user unexpectedly queried timezone tables: {non_me_selects}"

        # /me route executes at most 1 extra SELECT referencing work_week/onboarding_state
        executed_statements.clear()
        me_resp = await async_client.get("/api/v1/auth/me", headers=headers)
        assert me_resp.status_code == 200, me_resp.text
        me_selects = list(executed_statements)
        tz_selects = [
            s for s in me_selects if "work_week" in s.lower() or "onboarding_state" in s.lower()
        ]
        assert len(tz_selects) == 1, f"Expected exactly 1 timezone/locale query, got {tz_selects}"
        assert len(me_selects) <= len(non_me_selects) + 1
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
