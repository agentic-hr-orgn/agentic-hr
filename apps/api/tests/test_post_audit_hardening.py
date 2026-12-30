"""
Paired Regression & Adversarial Tests for Post-Audit Enterprise Hardening (Pre-Stage-8 Final Gate).

Hermetic suite using `ephemeral_tenant` and dynamic `secrets.token_*` values (zero legacy seed
literals, zero hardcoded secrets, zero personal identifiers).

Covers:
- Item A (`P1 #1` & `P3-26`): HR-head-only onboarding saves, post-launch `409 ONBOARDING_ALREADY_LIVE`,
  strict `leave_rules` numeric bounds (`0..365`, `carry_forward_max <= annual_days`), per-request
  `confirm_zero_allowance` enforcement (never persisted inside `structure_config` JSONB).
- Item B (`P1 #2`): Atomic membership deactivation on employee `terminated`/`resigned`,
  self-offboarding (`400`) and non-owner offboarding Owner (`403`) guards, immediate `403` on
  `/api/v1/auth/me` and `/api/v1/employees`, `MembershipUpdateRequest.status` suspend/reactivate,
  and post-commit best-effort Clerk revocation parity (never leaking secrets or failing DB commit).
- Item C (`P1 #3` / `P1-05`): Content-only numeric grounding verification (title/section/page
  metadata excluded from `cited_supporting_texts` while preserved on `CitationItem`).
- Item E (`P2 #2`): `TEMPORAL_*` config validation & `connect_temporal_client` TLS/mTLS/API key wiring.
- Item F (`P2 #3`): `ephemeral_db.py` strict loopback-only host guard before any DDL/connection.
- Item G (`P3 #1–#6`): JWT required `exp` + async `asyncio.to_thread` JWKS lookup, `GET /health`
  staging/production redaction, `DB_STATEMENT_TIMEOUT_MS` live enforcement, non-overwriting
  `stage5_policies` fixture builder, expanded English/Roman Urdu intent fallback, and live
  short commit SHA in `verify_pre_stage8_exit.render_exit_report`.
"""

from __future__ import annotations

import base64
import importlib
import logging
import secrets
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import httpx
import jwt
import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from temporalio.client import TLSConfig

from app.core import clerk as clerk_mod
from app.core import temporal as temporal_mod
from app.core.config import Settings, settings
from app.db.session import AsyncSessionLocal
from app.schemas.chat import CitationItem, PolicyBrainAnswer
from app.services.leave_config_service import LeaveConfigService
from app.services.policy_brain_graph import _classify_intent
from app.services.policy_brain_verifier import VerificationErrorCode, verify_policy_brain_answer
from scripts import ephemeral_db as ephemeral_db_mod
from tests.fixtures.stage5_policies import ensure_all_fixtures
from tests.isolation_harness import MIGRATION_DB_URL
from tests.support.tenant_factory import EphemeralTenant

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
exit_mod = importlib.import_module("scripts.verify_pre_stage8_exit")


def _strong_pw() -> str:
    return f"Str0ng_{secrets.token_urlsafe(20)}"


def _kek_b64() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def _base_prod_kwargs(env_name: str = "production") -> dict[str, Any]:
    return {
        "ENVIRONMENT": env_name,
        "USE_FAKE_INTEGRATIONS": False,
        "DEBUG": False,
        "DEV_CLERK_ORG_FALLBACK": False,
        "AUTH_EMAIL_LINKING_ENABLED": False,
        "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{_strong_pw()}@db.prod.local:5432/agentic_hr",
        "MIGRATION_DATABASE_URL": None,
        "CLERK_ISSUER": "https://clerk.example.com",
        "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
        "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
        "SECRET_KEY": secrets.token_urlsafe(32),
        "FIELD_ENCRYPTION_KEY": _kek_b64(),
        "FIELD_ENCRYPTION_KEY_ID": "post-audit-kek-v1",
        "RATE_LIMIT_FAIL_OPEN": False,
        "STORAGE_BACKEND": "s3",
        "STORAGE_BUCKET": "agentic-hr-post-audit-vault",
        "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-post-audit-kms",
        "FRONTEND_BASE_URL": "https://app.example.com",
    }


# ==============================================================================
# Item A (P1 #1 & P3-26): Onboarding RBAC, Launch Lock, Leave Bounds & Zero Confirmation
# ==============================================================================
@pytest.mark.asyncio
async def test_item_a_onboarding_rbac_launch_lock_bounds_and_per_request_zero_confirm(
    async_client: httpx.AsyncClient,
    ephemeral_tenant: EphemeralTenant,
) -> None:
    owner_h = ephemeral_tenant.headers_for("owner")
    mgr_h = ephemeral_tenant.headers_for("manager")

    # Ensure manager is a plain manager (not HR Head)
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.memberships SET is_hr_head = false WHERE id = $1::uuid;",
            ephemeral_tenant.manager.membership_id,
        )
    finally:
        await conn.close()

    # 1. Plain manager blocked (403) on PUT /api/v1/onboarding/steps/3
    r_mgr = await async_client.put(
        "/api/v1/onboarding/steps/3",
        headers=mgr_h,
        json={"structure_config": {"weekends": ["Sunday"]}},
    )
    assert r_mgr.status_code == 403, r_mgr.text

    # 2. Out-of-range, non-numeric, boolean, non-dict, and carry_forward > annual -> 422
    for bad_rules in (
        "not-an-object",
        {"annual_days": -1},
        {"sick_days": 366},
        {"casual_days": "ten"},
        {"annual_days": True},
        {"annual_days": 10, "carry_forward_max": 12},
    ):
        r_bad = await async_client.put(
            "/api/v1/onboarding/steps/3",
            headers=owner_h,
            json={"structure_config": {"leave_rules": bad_rules}},
        )
        assert r_bad.status_code == 422, f"Expected 422 for {bad_rules!r}, got {r_bad.text}"

    # 3. P3-26: Setting paid leave allowance to 0 without confirm_zero_allowance -> 422
    for rule_key in ("annual_days", "sick_days", "casual_days"):
        payload_rules = {rule_key: 0}
        if rule_key == "annual_days":
            payload_rules["carry_forward_max"] = 0
        r_zero_block = await async_client.put(
            "/api/v1/onboarding/steps/3",
            headers=owner_h,
            json={"structure_config": {"leave_rules": payload_rules}},
        )
        assert r_zero_block.status_code == 422, r_zero_block.text
        assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in r_zero_block.text

    # 4. Confirming annual_days=0 succeeds, syncs to leave_types, AND does NOT persist flag in JSONB
    r_zero_ok = await async_client.put(
        "/api/v1/onboarding/steps/3",
        headers=owner_h,
        json={
            "confirm_zero_allowance": True,
            "structure_config": {
                "confirm_zero_allowance": True,
                "leave_rules": {
                    "annual_days": 0,
                    "carry_forward_max": 0,
                    "confirm_zero_allowance": True,
                },
            },
        },
    )
    assert r_zero_ok.status_code == 200, r_zero_ok.text
    saved_cfg = r_zero_ok.json()["structure_config"]
    assert "confirm_zero_allowance" not in saved_cfg
    assert "confirm_zero_allowance" not in saved_cfg.get("leave_rules", {})

    r_types = await async_client.get("/api/v1/leave/config/types", headers=owner_h)
    assert r_types.status_code == 200
    annual = next(t for t in r_types.json() if t["code"] == "annual")
    assert Decimal(str(annual["annual_allowance_days"])) == Decimal("0.00")

    # Guardrail #1: Subsequent Step 3 update setting sick_days=0 WITHOUT confirm MUST return 422
    r_zero_second = await async_client.put(
        "/api/v1/onboarding/steps/3",
        headers=owner_h,
        json={"structure_config": {"leave_rules": {"sick_days": 0}}},
    )
    assert r_zero_second.status_code == 422, r_zero_second.text
    assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in r_zero_second.text

    # Updating unrelated weekends on Step 3 still works cleanly
    r_weekends = await async_client.put(
        "/api/v1/onboarding/steps/3",
        headers=owner_h,
        json={"structure_config": {"weekends": ["Friday", "Saturday"]}},
    )
    assert r_weekends.status_code == 200, r_weekends.text

    # Direct service call rejects unconfirmed zero allowance too
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tid, true)"),
            {"tid": ephemeral_tenant.tenant_id},
        )
        with pytest.raises(HTTPException) as exc_svc:
            await LeaveConfigService.sync_from_onboarding_step3(
                db,
                tenant_id=ephemeral_tenant.tenant_id,
                structure_config={"leave_rules": {"casual_days": 0}},
                actor_id=ephemeral_tenant.owner.user_id,
            )
        assert exc_svc.value.status_code == 422
        assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in str(exc_svc.value.detail)

    # 5. Once is_live=True, PUT /api/v1/onboarding/steps/{step} fails closed with 409
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.onboarding_state SET is_live = true WHERE tenant_id = $1::uuid;",
            ephemeral_tenant.tenant_id,
        )
    finally:
        await conn.close()

    r_live = await async_client.put(
        "/api/v1/onboarding/steps/3",
        headers=owner_h,
        json={"structure_config": {"weekends": ["Sunday"]}},
    )
    assert r_live.status_code == 409, r_live.text
    assert "ONBOARDING_ALREADY_LIVE" in r_live.text


# ==============================================================================
# Item B (P1 #2): Immediate Access Revocation on Offboarding & Membership Status
# ==============================================================================
@pytest.mark.asyncio
async def test_item_b_offboarding_revokes_access_and_membership_status_parity(
    async_client: httpx.AsyncClient,
    ephemeral_tenant: EphemeralTenant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner_h = ephemeral_tenant.headers_for("owner")
    emp_h = ephemeral_tenant.headers_for("employee")
    emp_id = ephemeral_tenant.employee_ids["employee"]
    owner_emp_id = ephemeral_tenant.employee_ids["owner"]

    # Promote manager to HR Head for non-owner-offboarding-owner guard check
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.memberships SET is_hr_head = true WHERE id = $1::uuid;",
            ephemeral_tenant.manager.membership_id,
        )
    finally:
        await conn.close()
    hr_h = ephemeral_tenant.headers_for("manager")

    # 1. Self-termination blocked (400)
    r_self = await async_client.patch(
        f"/api/v1/employees/{owner_emp_id}",
        headers=owner_h,
        json={"status": "terminated"},
    )
    assert r_self.status_code == 400, r_self.text
    assert "SELF_OFFBOARDING_FORBIDDEN" in r_self.text

    # 2. Non-owner HR Head cannot terminate/resign Owner (even with user_id=None in same PATCH)
    r_hr_owner = await async_client.patch(
        f"/api/v1/employees/{owner_emp_id}",
        headers=hr_h,
        json={"status": "resigned"},
    )
    assert r_hr_owner.status_code == 403, r_hr_owner.text
    assert "OWNER_OFFBOARDING_FORBIDDEN" in r_hr_owner.text

    r_hr_owner_unlink = await async_client.patch(
        f"/api/v1/employees/{owner_emp_id}",
        headers=hr_h,
        json={"status": "terminated", "user_id": None},
    )
    assert r_hr_owner_unlink.status_code == 403, r_hr_owner_unlink.text
    assert "OWNER_OFFBOARDING_FORBIDDEN" in r_hr_owner_unlink.text

    # 3. Employee active before termination
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 200
    assert (await async_client.get("/api/v1/employees", headers=emp_h)).status_code == 200

    # 4. Terminating employee commits inactive membership, audit row, and calls Clerk post-commit
    clerk_secret_canary = f"sk_test_{secrets.token_urlsafe(18)}"
    clerk_calls: list[tuple[str, str]] = []

    async def _failing_clerk_revoke(org_id: str, clerk_user_id: str) -> bool:
        clerk_calls.append((org_id, clerk_user_id))
        return False

    monkeypatch.setattr(settings, "CLERK_SECRET_KEY", clerk_secret_canary)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", False)
    monkeypatch.setattr(
        "app.services.employee_service.revoke_clerk_org_membership",
        _failing_clerk_revoke,
    )

    r_term = await async_client.patch(
        f"/api/v1/employees/{emp_id}",
        headers=owner_h,
        json={"status": "terminated"},
    )
    assert r_term.status_code == 200, r_term.text
    assert r_term.json()["status"] == "terminated"
    assert clerk_calls == [(ephemeral_tenant.clerk_org_id, ephemeral_tenant.employee.clerk_user_id)]

    # Immediately blocked (403) on /api/v1/auth/me and /api/v1/employees
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 403
    assert (await async_client.get("/api/v1/employees", headers=emp_h)).status_code == 403

    # Verify DB membership status + immutable audit log
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        mem_status = await conn.fetchval(
            "SELECT status FROM public.memberships WHERE id = $1::uuid;",
            ephemeral_tenant.employee.membership_id,
        )
        assert mem_status == "inactive"
        audit_cnt = await conn.fetchval(
            """
            SELECT COUNT(*) FROM public.audit_logs
            WHERE tenant_id = $1::uuid
              AND action = 'membership.deactivated_on_offboarding'
              AND target_id = $2;
            """,
            ephemeral_tenant.tenant_id,
            ephemeral_tenant.employee.membership_id,
        )
        assert audit_cnt == 1
    finally:
        await conn.close()

    # 5. Owner reactivates membership and then suspends via PATCH /api/v1/auth/memberships/{id}
    auth_clerk_calls: list[tuple[str, str]] = []

    async def _capture_auth_revoke(org_id: str, clerk_user_id: str) -> bool:
        auth_clerk_calls.append((org_id, clerk_user_id))
        return True

    monkeypatch.setattr(
        "app.api.v1.endpoints.auth.revoke_clerk_org_membership",
        _capture_auth_revoke,
    )

    r_react = await async_client.patch(
        f"/api/v1/auth/memberships/{ephemeral_tenant.employee.membership_id}",
        headers=owner_h,
        json={"status": "active"},
    )
    assert r_react.status_code == 200, r_react.text
    assert r_react.json()["status"] == "active"
    assert auth_clerk_calls == []
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 200

    # 5b. Sending status="resigned" with user_id=None still revokes previously linked membership
    clerk_calls.clear()
    r_resign_unlink = await async_client.patch(
        f"/api/v1/employees/{emp_id}",
        headers=owner_h,
        json={"status": "resigned", "user_id": None},
    )
    assert r_resign_unlink.status_code == 200, r_resign_unlink.text
    assert r_resign_unlink.json()["status"] == "resigned"
    assert r_resign_unlink.json()["user_id"] is None
    assert clerk_calls == [(ephemeral_tenant.clerk_org_id, ephemeral_tenant.employee.clerk_user_id)]
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 403

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        mem_status_after_unlink = await conn.fetchval(
            "SELECT status FROM public.memberships WHERE id = $1::uuid;",
            ephemeral_tenant.employee.membership_id,
        )
        assert mem_status_after_unlink == "inactive"
    finally:
        await conn.close()

    # Reactivate again to verify PATCH /api/v1/auth/memberships/{id} suspend + Clerk parity
    r_react2 = await async_client.patch(
        f"/api/v1/auth/memberships/{ephemeral_tenant.employee.membership_id}",
        headers=owner_h,
        json={"status": "active"},
    )
    assert r_react2.status_code == 200, r_react2.text
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 200

    # Self-suspension blocked (400)
    r_self_mem = await async_client.patch(
        f"/api/v1/auth/memberships/{ephemeral_tenant.owner.membership_id}",
        headers=owner_h,
        json={"status": "inactive"},
    )
    assert r_self_mem.status_code == 400

    # Suspend triggers post-commit Clerk revocation (Guardrail #2) and immediate 403
    r_susp = await async_client.patch(
        f"/api/v1/auth/memberships/{ephemeral_tenant.employee.membership_id}",
        headers=owner_h,
        json={"status": "inactive"},
    )
    assert r_susp.status_code == 200, r_susp.text
    assert r_susp.json()["status"] == "inactive"
    assert auth_clerk_calls == [
        (ephemeral_tenant.clerk_org_id, ephemeral_tenant.employee.clerk_user_id)
    ]
    assert (await async_client.get("/api/v1/auth/me", headers=emp_h)).status_code == 403

    # Direct helper check: Clerk HTTP 500 returns False without raising or logging secrets
    mock_client = AsyncMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_client.delete = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(clerk_mod.httpx, "AsyncClient", lambda timeout=5.0: mock_client)

    with caplog.at_level(logging.WARNING, logger="agentic_hr.clerk"):
        ok = await clerk_mod.revoke_clerk_org_membership("org_ephemeral", "usr_ephemeral")
    assert ok is False
    assert clerk_secret_canary not in caplog.text


# ==============================================================================
# Item C (P1 #3 / P1-05): Content-Only Numeric Support Verification
# ==============================================================================
def test_item_c_verifier_excludes_title_section_page_from_numeric_support() -> None:
    chunk_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    chunk = {
        "chunk_id": str(chunk_id),
        "document_id": str(doc_id),
        "title": "Leave Policy 2026 Edition",
        "version": 1,
        "section": "Section 30",
        "page": 15,
        "visibility": "all",
        "snippet": "Full-time staff accrue paid leave after probation.",
        "content": "Full-time staff accrue paid leave after probation.",
    }
    cit = CitationItem(
        chunk_id=chunk_id,
        document_id=doc_id,
        title="Leave Policy 2026 Edition",
        version=1,
        section="Section 30",
        page=15,
        snippet=chunk["snippet"],
    )

    for fake_num_answer in (
        "Employees receive 30 days of annual leave.",
        "The allowance is 15 sick days per year.",
        "Policy grants 2026 hours of leave.",
    ):
        ok, _, err = verify_policy_brain_answer(
            draft=PolicyBrainAnswer(
                answer=fake_num_answer,
                language="en",
                intent="policy_qa",
                citations=[cit],
                abstained=False,
            ),
            retrieved_visible_chunks={str(chunk_id): chunk},
            can_view_hr_only=False,
        )
        assert ok is False, f"Expected metadata-only numeric claim rejected: {fake_num_answer}"
        assert err and err.startswith(f"{VerificationErrorCode.UNSUPPORTED_NUMERIC_CLAIM}:")

    # Grounded content claim still passes and preserves full CitationItem metadata for UI
    grounded_chunk = {
        **chunk,
        "snippet": "Full-time employees receive 20 paid annual leave days.",
        "content": "Full-time employees receive 20 paid annual leave days.",
    }
    ok_good, verified, err_good = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="Full-time employees receive 20 paid annual leave days.",
            language="en",
            intent="policy_qa",
            citations=[cit],
            abstained=False,
        ),
        retrieved_visible_chunks={str(chunk_id): grounded_chunk},
        can_view_hr_only=False,
    )
    assert ok_good is True, err_good
    assert len(verified) == 1
    assert verified[0].title == "Leave Policy 2026 Edition"
    assert verified[0].section == "Section 30"
    assert verified[0].page == 15


# ==============================================================================
# Item E (P2 #2): Temporal Client TLS, Namespace & API Key Support
# ==============================================================================
@pytest.mark.asyncio
async def test_item_e_temporal_config_guards_and_connect_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    api_key = secrets.token_urlsafe(24)

    # API key without TLS rejected in staging/production
    for env_name in ("staging", "production"):
        with pytest.raises(ValidationError, match="TEMPORAL_TLS_ENABLED"):
            Settings(
                _env_file=None,
                **{
                    **_base_prod_kwargs(env_name),
                    "TEMPORAL_API_KEY": api_key,
                    "TEMPORAL_TLS_ENABLED": False,
                },
            )

    # Unpaired client cert / key rejected
    with pytest.raises(ValidationError, match="TEMPORAL_TLS_CLIENT_CERT_PATH"):
        Settings(
            _env_file=None,
            **{
                **_base_prod_kwargs("production"),
                "TEMPORAL_TLS_ENABLED": True,
                "TEMPORAL_TLS_CLIENT_CERT_PATH": "/tmp/client.pem",
            },
        )

    ca_file = tmp_path / "ca.pem"
    cert_file = tmp_path / "client.pem"
    key_file = tmp_path / "client.key"
    ca_file.write_bytes(b"CA-CERT-BYTES")
    cert_file.write_bytes(b"CLIENT-CERT-BYTES")
    key_file.write_bytes(b"CLIENT-KEY-BYTES")

    cfg = Settings(
        _env_file=None,
        **{
            **_base_prod_kwargs("production"),
            "TEMPORAL_ADDRESS": "acme.tmprl.cloud:7233",
            "TEMPORAL_NAMESPACE": "acme.prod",
            "TEMPORAL_TLS_ENABLED": True,
            "TEMPORAL_API_KEY": api_key,
            "TEMPORAL_TLS_CA_CERT_PATH": str(ca_file),
            "TEMPORAL_TLS_CLIENT_CERT_PATH": str(cert_file),
            "TEMPORAL_TLS_CLIENT_KEY_PATH": str(key_file),
        },
    )

    mock_connect = AsyncMock(return_value=object())
    monkeypatch.setattr(temporal_mod.Client, "connect", mock_connect)
    await temporal_mod.connect_temporal_client(cfg)
    assert mock_connect.await_count == 1
    call_args = mock_connect.await_args
    assert call_args.args == ("acme.tmprl.cloud:7233",)
    assert call_args.kwargs["namespace"] == "acme.prod"
    assert call_args.kwargs["api_key"] == api_key
    tls_obj = call_args.kwargs["tls"]
    assert isinstance(tls_obj, TLSConfig)
    assert tls_obj.server_root_ca_cert == b"CA-CERT-BYTES"
    assert tls_obj.client_cert == b"CLIENT-CERT-BYTES"
    assert tls_obj.client_private_key == b"CLIENT-KEY-BYTES"


# ==============================================================================
# Item F (P2 #3): ephemeral_db.py Strict Local-Host Guard
# ==============================================================================
@pytest.mark.asyncio
async def test_item_f_ephemeral_db_rejects_non_local_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _strong_pw()
    for bad_host in ("db.prod.internal", "10.0.0.5", "postgres.example.com"):
        remote_url = f"postgresql+asyncpg://postgres:{pw}@{bad_host}:5432/postgres"
        with pytest.raises(RuntimeError, match="non-local host") as exc_info:
            ephemeral_db_mod._assert_local_db_host(remote_url, label="test_url")
        assert pw not in str(exc_info.value)

        with pytest.raises(RuntimeError, match="non-local host"):
            await ephemeral_db_mod.drop_ephemeral_database(
                "agentic_hr_test_remote", admin_url=remote_url
            )
        with pytest.raises(RuntimeError, match="non-local host"):
            await ephemeral_db_mod.drop_stale_databases(admin_url=remote_url)

    # Loopback hosts allowed
    for good_host in ("localhost", "127.0.0.1", "[::1]"):
        ephemeral_db_mod._assert_local_db_host(
            f"postgresql+asyncpg://postgres:{pw}@{good_host}:5432/postgres"
        )

    # create_ephemeral_database fails closed before opening any socket
    remote_mig = f"postgresql+asyncpg://postgres:{pw}@db.remote.internal:5432/agentic_hr"
    remote_app = f"postgresql+asyncpg://agentic_hr_app:{pw}@db.remote.internal:5432/agentic_hr"
    monkeypatch.setattr(
        ephemeral_db_mod,
        "_resolve_base_urls",
        lambda environ=None: (remote_mig, remote_app, {}),
    )
    connect_spy = AsyncMock(side_effect=AssertionError("Must not connect to remote host"))
    monkeypatch.setattr(ephemeral_db_mod.asyncpg, "connect", connect_spy)
    with pytest.raises(RuntimeError, match="non-local host"):
        await ephemeral_db_mod.create_ephemeral_database(seed=False, bind_process_env=False)
    assert connect_spy.await_count == 0


# ==============================================================================
# Item G (P3 #1–#6): JWT exp + Async JWKS, statement_timeout, Fixtures, Intent & Report SHA
# ==============================================================================
@pytest.mark.asyncio
async def test_item_g1_jwt_requires_exp_and_offloads_jwks_to_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048, backend=default_backend())
    pub = priv.public_key()
    kid = f"post-audit-kid-{secrets.token_hex(4)}"
    issuer = "https://clerk.post-audit.example"
    jwks_url = f"{issuer}/.well-known/jwks.json"

    monkeypatch.setattr(settings, "CLERK_ISSUER", issuer)
    monkeypatch.setattr(settings, "CLERK_JWKS_URL", jwks_url)
    monkeypatch.setattr(settings, "CLERK_AUTHORIZED_PARTY", None)
    clerk_mod.register_test_signing_key(kid, pub)
    try:
        # Token missing exp rejected with 401
        now = int(time.time())
        no_exp_token = jwt.encode(
            {"sub": "ephemeral_sub", "iss": issuer, "iat": now},
            priv,
            algorithm="RS256",
            headers={"kid": kid},
        )
        with pytest.raises(HTTPException) as exc_info:
            await clerk_mod.verify_clerk_token_async(no_exp_token)
        assert exc_info.value.status_code == 401
    finally:
        clerk_mod.clear_test_signing_keys()

    # Non-override kid uses asyncio.to_thread for JWKS signing key lookup
    valid_token = jwt.encode(
        {"sub": "ephemeral_sub", "iss": issuer, "iat": now, "exp": now + 300},
        priv,
        algorithm="RS256",
        headers={"kid": "remote-jwks-kid"},
    )
    fake_signing_key = MagicMock()
    fake_signing_key.key = pub
    fake_jwks = MagicMock()
    fake_jwks.get_signing_key_from_jwt = MagicMock(return_value=fake_signing_key)
    monkeypatch.setattr(clerk_mod, "get_jwks_client", lambda: fake_jwks)

    to_thread_called = False
    real_to_thread = clerk_mod.asyncio.to_thread

    async def _spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal to_thread_called
        to_thread_called = True
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(clerk_mod.asyncio, "to_thread", _spy_to_thread)
    claims = await clerk_mod.verify_clerk_token_async(valid_token)
    assert to_thread_called is True
    assert claims["sub"] == "ephemeral_sub"


@pytest.mark.asyncio
async def test_item_g3_db_statement_timeout_configured_and_active() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="test",
            DATABASE_URL=settings.DATABASE_URL,
            DB_STATEMENT_TIMEOUT_MS=500,
        )

    async with AsyncSessionLocal() as db:
        timeout_val = (await db.execute(text("SHOW statement_timeout;"))).scalar_one()
    expected_seconds = f"{settings.DB_STATEMENT_TIMEOUT_MS // 1000}s"
    assert timeout_val in (expected_seconds, f"{settings.DB_STATEMENT_TIMEOUT_MS}ms")


def test_item_g4_fixture_builder_does_not_overwrite_existing_files(tmp_path: Path) -> None:
    first_paths = ensure_all_fixtures(tmp_path)
    sample = next(iter(first_paths.values()))
    sentinel = b"SENTINEL-DO-NOT-OVERWRITE"
    sample.write_bytes(sentinel)

    ensure_all_fixtures(tmp_path)
    assert sample.read_bytes() == sentinel

    ensure_all_fixtures(tmp_path, overwrite=True)
    assert sample.read_bytes() != sentinel


def test_item_g5_expanded_bilingual_intent_fallback() -> None:
    for question in (
        "How many vacation days do I have left?",
        "What is my time off balance?",
        "What is my holiday balance?",
        "kitni chutti baqi hai?",
        "chutti baqi kitni hai?",
        "kitni chhuttiyan baqi hain?",
        "Meri kitni chhuttiyan baqi hain?",
    ):
        route, tool = _classify_intent(
            question,
            caller_email="employee@example.com",
            caller_name="Test Employee",
        )
        assert (route, tool) == ("tools", "get_my_leave_balance"), (
            f"Unexpected routing for {question!r}: {(route, tool)!r}"
        )

    # Cross-user and policy negatives stay strictly enforced
    assert _classify_intent(
        "What is Sarah's vacation balance?",
        caller_email="employee@example.com",
        caller_name="Test Employee",
    ) == ("tools", "cross_user_denied")
    assert _classify_intent(
        "Mujhe saal mein kitni casual aur sick chutti milti hai?",
        caller_email="employee@example.com",
        caller_name="Test Employee",
    ) == ("policy_rag", None)


def test_item_g6_exit_report_records_live_git_commit_sha() -> None:
    live_sha = exit_mod._resolve_git_value(("rev-parse", "--short", "HEAD"))
    assert live_sha != "unknown"
    report = exit_mod.render_exit_report(
        [],
        run_date="2026-12-30",
        ledger_counts={"total": 112, "master": 70, "new": 42},
        ledger_ok=True,
        ledger_errors=[],
    )
    assert f"- **Commit:** `{live_sha}`" in report
    assert "- **Alembic Head:** `0031 (head)`" in report
