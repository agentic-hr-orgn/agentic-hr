"""
Paired Regression & Adversarial Tests for P3-52 & P3-53:
- Onboarding readiness `policies_ok` counts only non-archived `indexed` or `active` policies
  (excluding `failed`, `queued`, and unapproved draft `needs_review`).
- Onboarding readiness `connectors_ok` counts only Google credentials where
  `status == "connected"` AND `is_read_only == False` AND `jobs_paused == False`, with
  truthful `missing_items` copy and HTTP 400 `ONBOARDING_NOT_READY` on unlaunched tenants.
- `sheets_registered` reflects active `tenant_spreadsheets` rows without blocking `can_go_live`.
- `launched_at` stores UTC in PostgreSQL and serializes in the tenant's resolved IANA timezone
  (defaulting to `Asia/Karachi` `+05:00`, respecting `Asia/Dubai` `+04:00` via both
  `structure_config["timezone"]` and `WorkWeek.timezone`).
- `FRONTEND_BASE_URL` rejects non-https, localhost, loopback, and placeholder values in
  `staging`/`production`, and drives `portal_url` in `onboarding_invitation` and
  `action_url` in `document_expiry_alert` emails.
"""

from __future__ import annotations

import base64
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.encryption import EncryptionContext, encrypt_field
from app.db.session import AsyncSessionLocal
from app.services.document_expiry_service import DocumentExpiryService
from app.services.email_delivery_service import EmailDeliveryService
from tests.isolation_harness import MIGRATION_DB_URL
from tests.support.tenant_factory import EphemeralTenant


def _make_prod_settings_kwargs(env_name: str, frontend_base_url: str) -> dict[str, object]:
    """Builds valid staging/production Settings kwargs using dynamic secrets."""
    app_pw = secrets.token_urlsafe(24)
    mig_pw = secrets.token_urlsafe(24)
    kek_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    return {
        "_env_file": None,
        "ENVIRONMENT": env_name,
        "USE_FAKE_INTEGRATIONS": False,
        "DEBUG": False,
        "DEV_CLERK_ORG_FALLBACK": False,
        "AUTH_EMAIL_LINKING_ENABLED": False,
        "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{app_pw}@db.example.com:5432/agentic_hr",
        "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{mig_pw}@db.example.com:5432/agentic_hr",
        "CLERK_ISSUER": "https://clerk.example.com",
        "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
        "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
        "SECRET_KEY": secrets.token_urlsafe(36),
        "FIELD_ENCRYPTION_KEY": kek_b64,
        "FIELD_ENCRYPTION_KEY_ID": "prod-kek-tail-v1",
        "RATE_LIMIT_FAIL_OPEN": False,
        "STORAGE_BACKEND": "s3",
        "STORAGE_BUCKET": "agentic-hr-tail-vault",
        "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-tail-kms",
        "FRONTEND_BASE_URL": frontend_base_url,
    }


async def _insert_google_cred(
    conn: asyncpg.Connection,
    tenant_id: str,
    *,
    is_read_only: bool = False,
    jobs_paused: bool = False,
    status: str = "connected",
) -> uuid.UUID:
    cred_id = uuid.uuid4()
    enc_access = encrypt_field(
        secrets.token_urlsafe(18),
        EncryptionContext(
            tenant_id=tenant_id,
            entity_type="connector_credential",
            record_id=cred_id,
            field_name="access_token",
        ),
    )
    enc_refresh = encrypt_field(
        secrets.token_urlsafe(18),
        EncryptionContext(
            tenant_id=tenant_id,
            entity_type="connector_credential",
            record_id=cred_id,
            field_name="refresh_token",
        ),
    )
    await conn.execute(
        """
        INSERT INTO public.connector_credentials (
            id, tenant_id, provider, account_email, scopes,
            encrypted_access_token, encrypted_refresh_token,
            token_expiry, status, is_read_only, jobs_paused
        )
        VALUES (
            $1::uuid, $2::uuid, 'google', 'ops@acme-tail.example',
            '["https://www.googleapis.com/auth/gmail.send"]'::jsonb,
            $3, $4, $5, $6, $7, $8
        );
        """,
        cred_id,
        uuid.UUID(tenant_id),
        enc_access,
        enc_refresh,
        datetime.now(UTC) + timedelta(hours=2),
        status,
        is_read_only,
        jobs_paused,
    )
    return cred_id


async def _insert_policy(
    conn: asyncpg.Connection,
    tenant_id: str,
    *,
    title: str,
    ingestion_status: str,
    lifecycle_status: str = "draft",
) -> uuid.UUID:
    doc_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO public.policy_documents (
            id, tenant_id, title, file_name, mime_type, size_bytes,
            storage_provider, storage_key, doc_type, doc_scope,
            visibility, version, ingestion_status, lifecycle_status
        )
        VALUES (
            $1::uuid, $2::uuid, $3, 'policy.txt', 'text/plain', 128,
            'local', $4, 'company_policy', 'hr_policy',
            'all', 1, $5, $6
        );
        """,
        doc_id,
        uuid.UUID(tenant_id),
        title,
        f"tenants/{tenant_id}/policies/{doc_id}.txt",
        ingestion_status,
        lifecycle_status,
    )
    return doc_id


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_frontend_base_url_guard_in_staging_and_production(env_name: str) -> None:
    ok_cfg = Settings(**_make_prod_settings_kwargs(env_name, "https://hr.acme-tech.example"))
    assert ok_cfg.FRONTEND_BASE_URL == "https://hr.acme-tech.example"

    for bad_url in (
        "",
        "http://hr.acme-tech.example",
        "https://localhost:3000",
        "https://127.0.0.1:3000",
        "https://[::1]:3000",
        "https://app.localhost",
        "https://<placeholder>.example.com",
    ):
        with pytest.raises(ValidationError, match="FRONTEND_BASE_URL"):
            Settings(**_make_prod_settings_kwargs(env_name, bad_url))


@pytest.mark.asyncio
async def test_readiness_filters_policies_connectors_and_reports_sheets_non_blocking(
    async_client: httpx.AsyncClient,
    ephemeral_tenant: EphemeralTenant,
) -> None:
    headers = ephemeral_tenant.headers_for("owner")
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        # 1. Seed read-only connector + failed/queued/needs_review policies -> both must be False
        cred_id = await _insert_google_cred(
            conn, ephemeral_tenant.tenant_id, is_read_only=True, jobs_paused=False
        )
        await _insert_policy(
            conn, ephemeral_tenant.tenant_id, title="Failed", ingestion_status="failed"
        )
        await _insert_policy(
            conn, ephemeral_tenant.tenant_id, title="Queued", ingestion_status="queued"
        )
        await _insert_policy(
            conn,
            ephemeral_tenant.tenant_id,
            title="Needs Review Draft",
            ingestion_status="needs_review",
        )
    finally:
        await conn.close()

    r_bad = await async_client.get("/api/v1/onboarding/readiness", headers=headers)
    assert r_bad.status_code == 200, r_bad.text
    body_bad = r_bad.json()
    assert body_bad["connectors_ok"] is False
    assert body_bad["counts"]["connectors"] == 0
    assert body_bad["policies_ok"] is False
    assert body_bad["counts"]["policies"] == 0
    assert body_bad["sheets_registered"] is False
    assert body_bad["can_go_live"] is False
    assert any("read-only" in msg.lower() for msg in body_bad["missing_items"])
    assert any("index" in msg.lower() for msg in body_bad["missing_items"])

    # Unlaunched tenant MUST fail closed with 400 ONBOARDING_NOT_READY
    r_launch_blocked = await async_client.post("/api/v1/onboarding/launch", headers=headers)
    assert r_launch_blocked.status_code == 400
    assert "ONBOARDING_NOT_READY" in r_launch_blocked.text

    # 2. Switch to writable but jobs_paused=True -> still blocked
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.connector_credentials SET is_read_only = false, jobs_paused = true "
            "WHERE id = $1::uuid;",
            cred_id,
        )
    finally:
        await conn.close()

    r_paused = await async_client.get("/api/v1/onboarding/readiness", headers=headers)
    assert r_paused.status_code == 200
    assert r_paused.json()["connectors_ok"] is False
    assert r_paused.json()["can_go_live"] is False

    # 3. Unpause connector and add one indexed + one active policy -> can_go_live=True even with no Sheets
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "UPDATE public.connector_credentials SET is_read_only = false, jobs_paused = false "
            "WHERE id = $1::uuid;",
            cred_id,
        )
        await _insert_policy(
            conn, ephemeral_tenant.tenant_id, title="Indexed Draft", ingestion_status="indexed"
        )
        await _insert_policy(
            conn,
            ephemeral_tenant.tenant_id,
            title="Active Policy",
            ingestion_status="needs_review",
            lifecycle_status="active",
        )
    finally:
        await conn.close()

    r_ready = await async_client.get("/api/v1/onboarding/readiness", headers=headers)
    assert r_ready.status_code == 200
    body_ready = r_ready.json()
    assert body_ready["connectors_ok"] is True
    assert body_ready["counts"]["connectors"] == 1
    assert body_ready["policies_ok"] is True
    assert body_ready["counts"]["policies"] == 2
    assert body_ready["sheets_registered"] is False
    assert body_ready["can_go_live"] is True

    # 4. Registering an active TenantSpreadsheet flips sheets_registered=True
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.tenant_spreadsheets (
                tenant_id, credential_id, purpose, spreadsheet_id, sheet_name, title, status
            )
            VALUES (
                $1::uuid, $2::uuid, 'employee_directory', 'sheet_tail_01',
                'Employees', 'Tail Directory', 'active'
            );
            """,
            uuid.UUID(ephemeral_tenant.tenant_id),
            cred_id,
        )
    finally:
        await conn.close()

    r_sheets = await async_client.get("/api/v1/onboarding/readiness", headers=headers)
    assert r_sheets.status_code == 200
    assert r_sheets.json()["sheets_registered"] is True
    assert r_sheets.json()["can_go_live"] is True


@pytest.mark.asyncio
async def test_launched_at_utc_storage_and_tenant_timezone_plus_email_urls(
    async_client: httpx.AsyncClient,
    ephemeral_tenant: EphemeralTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = ephemeral_tenant.headers_for("owner")
    custom_frontend = "https://hr.acme-tech.example"
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", custom_frontend + "/")

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await _insert_google_cred(conn, ephemeral_tenant.tenant_id)
        await _insert_policy(
            conn, ephemeral_tenant.tenant_id, title="Indexed Policy", ingestion_status="indexed"
        )
    finally:
        await conn.close()

    # Configure non-PKT tenant timezone Asia/Dubai (+04:00) via Step 1 structure_config
    r_step = await async_client.put(
        "/api/v1/onboarding/steps/1",
        headers=headers,
        json={"structure_config": {"timezone": "Asia/Dubai"}},
    )
    assert r_step.status_code == 200, r_step.text

    captured_calls: list[dict[str, object]] = []

    async def _capture_send_email(**kwargs: object) -> dict[str, object]:
        captured_calls.append(dict(kwargs))
        return {"status": "sent", "message_id": f"msg-{uuid.uuid4().hex[:8]}"}

    monkeypatch.setattr(
        EmailDeliveryService, "send_email", AsyncMock(side_effect=_capture_send_email)
    )

    launch_key = f"tail-launch-{uuid.uuid4().hex[:8]}"
    r_launch = await async_client.post(
        "/api/v1/onboarding/launch",
        headers={**headers, "Idempotency-Key": launch_key},
    )
    assert r_launch.status_code == 200, r_launch.text
    launched_iso = r_launch.json()["launched_at"]
    assert launched_iso.endswith("+04:00"), f"Expected Asia/Dubai +04:00 offset, got {launched_iso}"

    # Verify onboarding_invitation uses FRONTEND_BASE_URL
    invite_calls = [c for c in captured_calls if c.get("template_name") == "onboarding_invitation"]
    assert invite_calls, "Expected at least one onboarding_invitation email call"
    for call in invite_calls:
        tv = call["template_variables"]
        assert isinstance(tv, dict)
        assert tv["portal_url"] == f"{custom_frontend}/"

    # Verify GET /api/v1/onboarding/state preserves resolved Asia/Dubai timezone (never forces +05:00)
    r_state = await async_client.get("/api/v1/onboarding/state", headers=headers)
    assert r_state.status_code == 200, r_state.text
    state_launched = r_state.json()["launched_at"]
    assert state_launched.endswith("+04:00"), (
        f"Expected GET /onboarding/state launched_at in +04:00, got {state_launched}"
    )

    # Verify DB stores valid aware timestamp representing the same instant as UTC
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        db_launched = await conn.fetchval(
            "SELECT launched_at FROM public.onboarding_state WHERE tenant_id = $1::uuid;",
            uuid.UUID(ephemeral_tenant.tenant_id),
        )
        assert db_launched is not None
        assert db_launched.tzinfo is not None
        assert (
            abs(
                (
                    db_launched.astimezone(UTC)
                    - datetime.fromisoformat(launched_iso).astimezone(UTC)
                ).total_seconds()
            )
            < 1.0
        )

        # Insert a WorkWeek override timezone (UTC) and confirm GET /state follows it
        await conn.execute(
            """
            INSERT INTO public.work_week (tenant_id, timezone, weekend_days)
            VALUES ($1::uuid, 'UTC', '["Saturday", "Sunday"]'::jsonb)
            ON CONFLICT (tenant_id) DO UPDATE SET timezone = EXCLUDED.timezone;
            """,
            uuid.UUID(ephemeral_tenant.tenant_id),
        )
    finally:
        await conn.close()

    r_state_utc = await async_client.get("/api/v1/onboarding/state", headers=headers)
    assert r_state_utc.status_code == 200
    assert r_state_utc.json()["launched_at"].endswith("+00:00")

    # Verify document_expiry_alert action_url uses FRONTEND_BASE_URL + /employees
    ref_date = date(2030, 7, 1)
    emp_id_str = ephemeral_tenant.employee_ids["employee"]
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.employee_documents (
                tenant_id, employee_id, document_type, title,
                file_name, mime_type, size_bytes,
                storage_provider, storage_key, expiry_date, uploaded_by
            )
            VALUES (
                $1::uuid, $2::uuid, 'contract', 'Tail Expiry Contract',
                'contract.pdf', 'application/pdf', 256,
                'local', $3, $4, $5::uuid
            );
            """,
            uuid.UUID(ephemeral_tenant.tenant_id),
            uuid.UUID(emp_id_str),
            f"tenants/{ephemeral_tenant.tenant_id}/docs/tail.pdf",
            ref_date + timedelta(days=7),
            uuid.UUID(ephemeral_tenant.owner.user_id),
        )
    finally:
        await conn.close()

    captured_calls.clear()
    async with AsyncSessionLocal() as session:
        await DocumentExpiryService.scan_expiring_documents_for_tenant(
            session=session,
            tenant_id=ephemeral_tenant.tenant_id,
            reference_date_pkt=ref_date,
            send_emails=True,
        )

    expiry_calls = [c for c in captured_calls if c.get("template_name") == "document_expiry_alert"]
    assert expiry_calls, "Expected document_expiry_alert email call"
    for call in expiry_calls:
        tv = call["template_variables"]
        assert isinstance(tv, dict)
        assert tv["action_url"] == f"{custom_frontend}/employees"
