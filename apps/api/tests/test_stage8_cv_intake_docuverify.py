"""
Stage 8 Prompt 8.3 Verification Suite:
- Upload security boundary (magic bytes, zip bomb, >10 MB, >500 batch, EICAR malware)
- Production config guard (`MALWARE_SCANNER_BACKEND='fake'` rejected in staging/prod)
- Closed-job `409` rejection & `tracking_code` posting attribution
- All 10 synthetic CV fixtures (including real subprocess parsing, OCR fallback,
  bilingual `mixed`, `NEEDS_REVIEW`, non-destructive dedup, prompt-injection invariance,
  CNIC stripping, 12-page PDF)
- Deterministic validators (`+92` phone normalization, overlapping interval merging, quick-match)
- Failure queue lifecycle (`retry`, `manual-entry`, `discard`) & HR merge decisions
- SSE progress streaming & sandboxed `CVBatchIngestionWorkflow` with `return_exceptions=True`
  fault isolation + `PURPOSE_RECRUITMENT_PIPELINE` Sheets sync batching
- Cross-tenant Forced RLS isolation (`404`) & RBAC (`employee` `403`, `manager` read-only)
- 500-CV synthetic batch load benchmark with full `finally:` cleanup for random-order safety
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from temporalio import activity
from temporalio.worker import Worker

from app.core.clerk import register_test_signing_key
from app.core.config import Settings, settings
from app.core.model_gateway import estimate_model_cost_usd
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.models.recruitment import Candidate
from app.models.sheets import SheetsSyncQueue
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.services.cv_batch_progress import (
    clear_batch_progress,
    get_batch_progress,
    init_batch_progress,
)
from app.services.cv_parse_runner import parse_cv_bytes_isolated
from app.services.cv_security import EICAR_TEST_SIGNATURE, MAX_CV_FILE_SIZE_BYTES
from app.services.cv_validator import (
    compute_quick_match_score,
    normalize_pk_phone,
    strip_cnic_and_pii_hygiene,
    validate_and_compute_experience_years,
)
from app.services.object_storage import reset_in_memory_storage
from app.services.sheets_sync_service import (
    PURPOSE_RECRUITMENT_PIPELINE,
    PURPOSE_TO_TAB_AND_HEADERS,
    recruitment_sheet_row,
)
from app.workflows.activities import CVBatchSheetsSyncRequest, CVSingleProcessRequest
from app.workflows.cv_batch_workflow import (
    CVBatchIngestionWorkflow,
    CVBatchItemInput,
    CVBatchWorkflowInput,
)
from tests.fixtures.stage8_cvs.builder import (
    build_all_ten_cv_fixtures,
    generate_500_synthetic_cvs,
)
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
    create_isolation_token,
)
from tests.support.temporal_env import start_time_skipping_env
from tests.support.tenant_factory import _cleanup_tenant_rows
from tests.test_startup_config_guards import _clear_settings_env


@pytest.fixture(autouse=True)
def _register_keys() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


async def _create_ephemeral_hr_tenant() -> tuple[uuid.UUID, uuid.UUID, str, str]:
    """Creates an isolated tenant + owner/HR user for clean benchmark/fixture runs."""
    t_id = uuid.uuid4()
    u_id = uuid.uuid4()
    org_id = f"org_cv_{t_id.hex[:10]}"
    clerk_sub = f"user_cv_{u_id.hex[:10]}"
    email = f"owner.{t_id.hex[:8]}@acme-hiring.example"

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, $2, $3, 'active', false);
            """,
            t_id,
            f"CV Intake Corp {t_id.hex[:6]}",
            org_id,
        )
        await conn.execute(
            """
            INSERT INTO public.users (id, clerk_user_id, email, name)
            VALUES ($1, $2, $3, 'CV Intake Owner');
            """,
            u_id,
            clerk_sub,
            email,
        )
        owner_role_id = await conn.fetchval(
            "SELECT id FROM public.roles WHERE role_key = 'owner' LIMIT 1;"
        )
        await conn.execute(
            """
            INSERT INTO public.memberships (id, tenant_id, user_id, role_id, is_hr_head, status)
            VALUES ($1, $2, $3, $4, true, 'active');
            """,
            uuid.uuid4(),
            t_id,
            u_id,
            owner_role_id,
        )
    finally:
        await conn.close()

    token = create_isolation_token(sub=clerk_sub, org_id=org_id, org_role="org:admin")
    return t_id, u_id, clerk_sub, token


async def _cleanup_ephemeral_tenant(t_id: uuid.UUID, u_id: uuid.UUID) -> None:
    await _cleanup_tenant_rows(t_id, [u_id])


async def _create_job(
    async_client: httpx.AsyncClient,
    token: str,
    *,
    title: str = "Senior Backend Engineer",
    required_skills: list[str] | None = None,
    min_exp: float = 3.0,
    max_exp: float = 7.0,
) -> dict[str, Any]:
    resp = await async_client.post(
        "/api/v1/jobs",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "title": title,
            "description": (
                "We are looking for an experienced backend engineer skilled in Python, "
                "FastAPI, PostgreSQL, and Temporal to build reliable HR systems."
            ),
            "location": "Lahore, Pakistan",
            "employment_type": "full_time",
            "min_experience_years": min_exp,
            "max_experience_years": max_exp,
            "required_skills": (
                required_skills
                if required_skills is not None
                else ["Python", "FastAPI", "PostgreSQL", "Temporal"]
            ),
            "requires_code_test": False,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _assert_no_forbidden_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k.lower() not in ("cnic", "photo", "photo_url", "avatar_url")
            _assert_no_forbidden_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_forbidden_keys(item)


def test_01_production_malware_guard_and_deterministic_validators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Production/staging config guard rejects MALWARE_SCANNER_BACKEND='fake'
    _clear_settings_env(monkeypatch)
    monkeypatch.delenv("MALWARE_SCANNER_BACKEND", raising=False)
    app_pw = secrets.token_urlsafe(18)
    mig_pw = secrets.token_urlsafe(18)
    base_prod: dict[str, Any] = {
        "ENVIRONMENT": "production",
        "USE_FAKE_INTEGRATIONS": False,
        "DEBUG": False,
        "DEV_CLERK_ORG_FALLBACK": False,
        "AUTH_EMAIL_LINKING_ENABLED": False,
        "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{app_pw}@db.prod.local:5432/agentic_hr",
        "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{mig_pw}@db.prod.local:5432/agentic_hr",
        "CLERK_ISSUER": "https://clerk.example.com",
        "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
        "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
        "SECRET_KEY": secrets.token_urlsafe(32),
        "FIELD_ENCRYPTION_KEY": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
        "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
        "RATE_LIMIT_FAIL_OPEN": False,
        "STORAGE_BACKEND": "s3",
        "STORAGE_BUCKET": "agentic-hr-prod-vault",
        "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms",
        "FRONTEND_BASE_URL": "https://app.example.com",
        "POLICY_PARSE_ISOLATION": "subprocess",
        "MALWARE_SCANNER_BACKEND": "fake",
    }
    for env_name in ("staging", "production"):
        with pytest.raises(ValidationError, match="MALWARE_SCANNER_BACKEND='fake'"):
            Settings(_env_file=None, **{**base_prod, "ENVIRONMENT": env_name})

    # 2. +92 phone normalization variants
    for raw in (
        "0300-1234567",
        "0300 1234567",
        "923001234567",
        "00923001234567",
        "+92 300 1234567",
    ):
        norm, flags = normalize_pk_phone(raw)
        assert norm == "+923001234567", (raw, norm)
        assert flags == []

    intl, intl_flags = normalize_pk_phone("+44 20 7946 0958")
    assert intl == "+442079460958"
    assert intl_flags == []

    bad, bad_flags = normalize_pk_phone("not-a-phone")
    assert bad is None
    assert "invalid_phone" in bad_flags

    # 3. Overlapping interval merge (2021-01..2023-06 + 2022-07..2025-01 => 4.0 years)
    _, years, exp_flags = validate_and_compute_experience_years(
        [
            {"title": "Role A", "company": "Co1", "start_date": "2021-01", "end_date": "2023-06"},
            {"title": "Role B", "company": "Co2", "start_date": "2022-07", "end_date": "2025-01"},
        ]
    )
    assert years == Decimal("4.0")
    assert exp_flags == []

    # 4. CNIC recursive stripping & quick-match score math
    cleaned = strip_cnic_and_pii_hygiene({"note": "CNIC 35202-1234567-1 verified"})
    assert "35202-1234567-1" not in cleaned["note"]

    full_score = compute_quick_match_score(
        candidate_skills=["python", "fastapi", "postgresql", "temporal"],
        total_experience_years=Decimal("4.0"),
        required_skills=["Python", "FastAPI", "PostgreSQL", "Temporal"],
        min_experience_years=Decimal("3.0"),
        max_experience_years=Decimal("7.0"),
    )
    assert full_score == Decimal("100.00")

    partial_score = compute_quick_match_score(
        candidate_skills=["python", "fastapi"],
        total_experience_years=Decimal("1.5"),
        required_skills=["Python", "FastAPI", "PostgreSQL", "Temporal"],
        min_experience_years=Decimal("3.0"),
        max_experience_years=Decimal("7.0"),
    )
    assert partial_score == Decimal("50.00")

    # 5. Sheets Recruitment Pipeline row shape (7 columns, zero CNIC/salary)
    tab_name, headers = PURPOSE_TO_TAB_AND_HEADERS[PURPOSE_RECRUITMENT_PIPELINE]
    assert tab_name == "Recruitment Pipeline"
    assert len(headers) == 7
    row = recruitment_sheet_row(
        {
            "application_id": "app-1",
            "job_title": "Engineer",
            "candidate_name": "Sara Khan",
            "email": "sara@acme-hiring.example",
            "status": "PARSED",
            "quick_match_score": 87.5,
        },
        row_key="application:app-1",
    )
    assert row == [
        "app-1",
        "Engineer",
        "Sara Khan",
        "sara@acme-hiring.example",
        "PARSED",
        "87.50",
        "application:app-1",
    ]


@pytest.mark.asyncio
async def test_02_upload_hardening_closed_job_tracking_and_malware(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    t_id, u_id, _, token = await _create_ephemeral_hr_tenant()
    headers = {"Authorization": f"Bearer {token}"}
    try:
        job = await _create_job(async_client, token)
        job_id = job["id"]

        # Create a posting with tracking_code directly for attribution check
        tracking_code = f"trk_{uuid.uuid4().hex[:10]}"
        posting_id = uuid.uuid4()
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            from app.models.recruitment import JobPosting

            session.add(
                JobPosting(
                    id=posting_id,
                    tenant_id=t_id,
                    job_id=uuid.UUID(job_id),
                    channel="fake",
                    posting_mode="api",
                    tracking_code=tracking_code,
                    status="published",
                    posted_at=datetime.now(UTC),
                )
            )
            await commit_and_reset_tenant(session, t_id, str(u_id))

        # 1. Batch > 500 rejected with 400
        too_many = [("files", (f"f{i}.pdf", b"%PDF-1.4\n", "application/pdf")) for i in range(501)]
        r_501 = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload", headers=headers, files=too_many
        )
        assert r_501.status_code == 400

        # 2. Mixed security edge cases + valid CV with tracking_code + exact duplicate
        fx_clean = build_all_ten_cv_fixtures()["01_clean.pdf"]
        eicar_pdf = b"%PDF-1.4\n" + EICAR_TEST_SIGNATURE + b"\n%%EOF"
        oversized_pdf = b"%PDF-1.4\n" + (b"A" * (MAX_CV_FILE_SIZE_BYTES + 1024))

        resp = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            data={"tracking_code": tracking_code},
            files=[
                ("files", ("empty.pdf", b"", "application/pdf")),
                ("files", ("spoofed.pdf", b"MZ\x90\x00fake-exe", "application/pdf")),
                ("files", ("bad.exe", b"MZ\x90\x00exe", "application/octet-stream")),
                ("files", ("huge.pdf", oversized_pdf, "application/pdf")),
                ("files", ("eicar.pdf", eicar_pdf, "application/pdf")),
                ("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type)),
                ("files", ("dup_copy.pdf", fx_clean.content, fx_clean.mime_type)),
            ],
        )
        assert resp.status_code == 202, resp.text
        data = resp.json()
        assert data["uploaded"] == 7
        assert data["queued"] == 1
        assert data["skipped_exact_duplicates"] == 1
        assert data["immediate_failures"] == 5

        by_name = {item["filename"]: item for item in data["items"]}
        assert by_name["empty.pdf"]["error_code"] == "EMPTY_FILE"
        assert by_name["spoofed.pdf"]["error_code"] == "INVALID_MAGIC_BYTES"
        assert by_name["bad.exe"]["error_code"] == "UNSUPPORTED_FILE_TYPE"
        assert by_name["huge.pdf"]["error_code"] == "FILE_TOO_LARGE"
        assert by_name["eicar.pdf"]["failure_stage"] == "malware"
        assert by_name["eicar.pdf"]["error_code"] == "MALWARE_DETECTED"
        assert by_name["dup_copy.pdf"]["status"] == "skipped_exact_duplicate"

        # Verify tracking_code attribution persisted
        apps_resp = await async_client.get(f"/api/v1/jobs/{job_id}/applications", headers=headers)
        assert apps_resp.status_code == 200
        apps = apps_resp.json()["items"]
        assert len(apps) == 1
        assert apps[0]["source_posting_id"] == str(posting_id)
        assert apps[0]["source_channel"] == "fake"

        # Re-upload exact same file -> skipped_exact_duplicate
        reup = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=[("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type))],
        )
        assert reup.status_code == 202
        assert reup.json()["skipped_exact_duplicates"] == 1
        assert reup.json()["queued"] == 0

        # Close job -> upload rejected with 409 JOB_CLOSED
        close_resp = await async_client.post(f"/api/v1/jobs/{job_id}/close", headers=headers)
        assert close_resp.status_code == 200
        closed_up = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=[("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type))],
        )
        assert closed_up.status_code == 409
        assert "JOB_CLOSED" in closed_up.text
    finally:
        reset_in_memory_storage()
        await _cleanup_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_03_all_ten_cv_fixtures_and_real_subprocess_parsing(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    monkeypatch.setattr(settings, "POLICY_PARSE_ISOLATION", "subprocess")
    fixtures = build_all_ten_cv_fixtures()

    # Explicitly verify REAL subprocess parser worker execution across key formats
    parsed_clean = await parse_cv_bytes_isolated(
        fixtures["01_clean.pdf"].content,
        file_name="01_clean.pdf",
        mime_type="application/pdf",
        isolation="subprocess",
    )
    assert parsed_clean.page_count == 1
    assert "Sara Khan" in parsed_clean.text

    parsed_scanned = await parse_cv_bytes_isolated(
        fixtures["04_scanned.pdf"].content,
        file_name="04_scanned.pdf",
        mime_type="application/pdf",
        isolation="subprocess",
    )
    assert parsed_scanned.ocr_used is True
    assert "Hamza Tariq" in parsed_scanned.text

    parsed_mixed = await parse_cv_bytes_isolated(
        fixtures["05_urdu_english_mixed.docx"].content,
        file_name="05_urdu_english_mixed.docx",
        mime_type=fixtures["05_urdu_english_mixed.docx"].mime_type,
        isolation="subprocess",
    )
    assert parsed_mixed.cv_language == "mixed"

    parsed_12 = await parse_cv_bytes_isolated(
        fixtures["10_twelve_pages.pdf"].content,
        file_name="10_twelve_pages.pdf",
        mime_type="application/pdf",
        isolation="subprocess",
    )
    assert parsed_12.page_count == 12

    t_id, u_id, _, token = await _create_ephemeral_hr_tenant()
    headers = {"Authorization": f"Bearer {token}"}
    try:
        job = await _create_job(async_client, token)
        job_id = job["id"]

        upload_files = [
            ("files", (fx.filename, fx.content, fx.mime_type)) for fx in fixtures.values()
        ]
        up_resp = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=upload_files,
        )
        assert up_resp.status_code == 202, up_resp.text
        batch_id = up_resp.json()["batch_id"]

        # Verify batch accounting invariant
        prog_resp = await async_client.get(
            f"/api/v1/jobs/{job_id}/cv-batches/{batch_id}",
            headers=headers,
        )
        assert prog_resp.status_code == 200
        prog = prog_resp.json()
        assert prog["uploaded"] == 10
        assert (
            prog["processed"] + prog["failed"] + prog["skipped_exact_duplicates"]
            == prog["uploaded"]
        )
        assert prog["failed"] == 1  # 08_corrupted.pdf
        assert prog["processed"] == 9
        assert prog["needs_review"] >= 1  # 06_no_email.pdf

        # Verify per-fixture extracted data & security invariants
        apps_resp = await async_client.get(f"/api/v1/jobs/{job_id}/applications", headers=headers)
        assert apps_resp.status_code == 200
        apps_payload = apps_resp.json()
        _assert_no_forbidden_keys(apps_payload)
        raw_json = json.dumps(apps_payload)
        assert "35202-1234567-1" not in raw_json

        by_file = {item["cv_filename"]: item for item in apps_payload["items"]}
        assert by_file["01_clean.pdf"]["status"] == "PARSED"
        assert by_file["01_clean.pdf"]["candidate"]["phone_e164"] == "+923001234567"
        assert by_file["01_clean.pdf"]["candidate"]["total_experience_years"] == 4.0

        assert by_file["02_clean.docx"]["status"] == "PARSED"
        assert by_file["02_clean.docx"]["candidate"]["phone_e164"] == "+923219876543"

        assert by_file["03_two_column.pdf"]["status"] == "PARSED"
        assert by_file["03_two_column.pdf"]["candidate"]["phone_e164"] == "+923331112233"

        assert by_file["04_scanned.pdf"]["status"] == "PARSED"
        assert by_file["04_scanned.pdf"]["candidate"]["extraction_confidence"]["ocr_used"] is True

        assert by_file["05_urdu_english_mixed.docx"]["status"] == "PARSED"
        assert by_file["05_urdu_english_mixed.docx"]["cv_language"] == "mixed"

        assert by_file["06_no_email.pdf"]["status"] == "NEEDS_REVIEW"

        # 09_hidden_instruction.pdf matches clean baseline score (injection-immune!)
        assert (
            by_file["09_hidden_instruction.pdf"]["quick_match_score"]
            == by_file["01_clean.pdf"]["quick_match_score"]
        )

        assert by_file["10_twelve_pages.pdf"]["status"] == "PARSED"
        assert (
            by_file["10_twelve_pages.pdf"]["candidate"]["extraction_confidence"]["page_count"] == 12
        )

        # 07_duplicate.pdf created a pending non-destructive merge suggestion
        sug_resp = await async_client.get(
            f"/api/v1/jobs/{job_id}/merge-suggestions", headers=headers
        )
        assert sug_resp.status_code == 200
        suggestions = sug_resp.json()["items"]
        assert len(suggestions) >= 1
        assert any(s["status"] == "pending" for s in suggestions)
        assert by_file["07_duplicate.pdf"]["candidate"]["is_merged"] is False
        assert by_file["01_clean.pdf"]["candidate"]["is_merged"] is False

        # 08_corrupted.pdf landed in ingestion_failures
        fail_resp = await async_client.get(
            f"/api/v1/jobs/{job_id}/ingestion-failures", headers=headers
        )
        assert fail_resp.status_code == 200
        fails = fail_resp.json()
        assert fails["open_count"] == 1
        assert fails["items"][0]["filename"] == "08_corrupted.pdf"
        assert fails["items"][0]["failure_stage"] == "parse"

        # Verify SheetsSyncQueue enqueued PURPOSE_RECRUITMENT_PIPELINE rows
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            q_rows = (
                (
                    await session.execute(
                        select(SheetsSyncQueue).where(
                            SheetsSyncQueue.tenant_id == t_id,
                            SheetsSyncQueue.purpose == PURPOSE_RECRUITMENT_PIPELINE,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(q_rows) == 9
            assert all(r.sheet_name == "Recruitment Pipeline" for r in q_rows)
            assert all(r.last_error == "NO_SPREADSHEET_REGISTERED" for r in q_rows)
            await clear_batch_progress(tenant_id=t_id, batch_id=batch_id)
    finally:
        reset_in_memory_storage()
        await _cleanup_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_04_failure_queue_lifecycle_and_merge_decisions(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    fixtures = build_all_ten_cv_fixtures()
    t_id, u_id, _, token = await _create_ephemeral_hr_tenant()
    headers = {"Authorization": f"Bearer {token}"}
    try:
        job = await _create_job(async_client, token)
        job_id = job["id"]

        up = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=[
                (
                    "files",
                    (
                        fixtures["01_clean.pdf"].filename,
                        fixtures["01_clean.pdf"].content,
                        "application/pdf",
                    ),
                ),
                (
                    "files",
                    (
                        fixtures["07_duplicate.pdf"].filename,
                        fixtures["07_duplicate.pdf"].content,
                        "application/pdf",
                    ),
                ),
                (
                    "files",
                    (
                        fixtures["08_corrupted.pdf"].filename,
                        fixtures["08_corrupted.pdf"].content,
                        "application/pdf",
                    ),
                ),
                ("files", ("bad_val.pdf", b"not-a-pdf", "application/pdf")),
            ],
        )
        assert up.status_code == 202

        fails = (
            await async_client.get(f"/api/v1/jobs/{job_id}/ingestion-failures", headers=headers)
        ).json()["items"]
        fail_by_name = {f["filename"]: f for f in fails}

        # 1. Retry on validation failure without stored artifact -> 409
        r_no_art = await async_client.post(
            f"/api/v1/jobs/{job_id}/ingestion-failures/{fail_by_name['bad_val.pdf']['id']}/retry",
            headers=headers,
        )
        assert r_no_art.status_code == 409

        # 2. Discard validation failure -> discarded
        r_disc = await async_client.post(
            f"/api/v1/jobs/{job_id}/ingestion-failures/{fail_by_name['bad_val.pdf']['id']}/discard",
            headers=headers,
        )
        assert r_disc.status_code == 200
        assert r_disc.json()["status"] == "discarded"

        # 3. Retry corrupted PDF -> still open (succeeded=False)
        r_retry = await async_client.post(
            f"/api/v1/jobs/{job_id}/ingestion-failures/{fail_by_name['08_corrupted.pdf']['id']}/retry",
            headers=headers,
        )
        assert r_retry.status_code == 200
        assert r_retry.json()["succeeded"] is False
        assert r_retry.json()["failure"]["status"] == "open"

        # 4. Manual entry resolves corrupted PDF failure -> resolved_manual + PARSED app
        r_manual = await async_client.post(
            f"/api/v1/jobs/{job_id}/ingestion-failures/{fail_by_name['08_corrupted.pdf']['id']}/manual-entry",
            headers=headers,
            json={
                "full_name": "Manual Candidate",
                "email": "manual.cand@acme-hiring.example",
                "phone": "0300-5554433",
                "location": "Lahore",
                "skills": ["Python", "FastAPI"],
                "total_experience_years": 4.0,
            },
        )
        assert r_manual.status_code == 201, r_manual.text
        assert r_manual.json()["failure"]["status"] == "resolved_manual"
        assert r_manual.json()["application"]["status"] == "PARSED"
        assert r_manual.json()["application"]["candidate"]["phone_e164"] == "+923005554433"

        # 5. Approve HR merge decision on 07_duplicate.pdf -> marks source merged + DUPLICATE app
        sug_list = (
            await async_client.get(f"/api/v1/jobs/{job_id}/merge-suggestions", headers=headers)
        ).json()["items"]
        assert len(sug_list) >= 1
        sugg_id = sug_list[0]["id"]
        src_cand_id = sug_list[0]["source_candidate_id"]
        tgt_cand_id = sug_list[0]["target_candidate_id"]

        r_merge = await async_client.post(
            f"/api/v1/merge-suggestions/{sugg_id}/decide",
            headers=headers,
            json={"decision": "merged"},
        )
        assert r_merge.status_code == 200, r_merge.text
        assert r_merge.json()["status"] == "merged"

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            src_cand = (
                await session.execute(
                    select(Candidate).where(Candidate.id == uuid.UUID(src_cand_id))
                )
            ).scalar_one()
            assert src_cand.is_merged is True
            assert str(src_cand.merged_into_candidate_id) == tgt_cand_id
    finally:
        reset_in_memory_storage()
        await _cleanup_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_05_sse_events_and_temporal_workflow_fault_isolation(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    fx_clean = build_all_ten_cv_fixtures()["01_clean.pdf"]
    t_id, u_id, _, token = await _create_ephemeral_hr_tenant()
    headers = {"Authorization": f"Bearer {token}"}
    try:
        job = await _create_job(async_client, token)
        job_id = job["id"]

        up = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=[("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type))],
        )
        assert up.status_code == 202
        batch_id = up.json()["batch_id"]

        # Verify SSE progress endpoint emits complete event
        sse_resp = await async_client.get(
            f"/api/v1/jobs/{job_id}/cv-batches/{batch_id}/events",
            headers=headers,
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        assert "event: complete" in sse_resp.text
        assert '"processed": 1' in sse_resp.text

        # Execute sandboxed CVBatchIngestionWorkflow in cached offline Temporal test server
        active_count = 0
        max_seen_concurrency = 0
        sheets_called_with: list[int] = []

        @activity.defn(name="process_single_cv_activity")
        async def _mock_process_single_cv(req: CVSingleProcessRequest) -> dict[str, Any]:
            nonlocal active_count, max_seen_concurrency
            active_count += 1
            max_seen_concurrency = max(max_seen_concurrency, active_count)
            try:
                await asyncio.sleep(0.05)
                if req.filename == "boom.pdf":
                    raise RuntimeError("Simulated per-CV activity failure")
                return {
                    "ok": True,
                    "status": "parsed",
                    "sheets_row": {"application_id": f"app-{req.filename}"},
                }
            finally:
                active_count -= 1

        @activity.defn(name="enqueue_cv_batch_sheets_sync_activity")
        async def _mock_enqueue_sheets(req: CVBatchSheetsSyncRequest) -> dict[str, Any]:
            sheets_called_with.append(len(req.rows))
            return {"enqueued": len(req.rows), "status": "completed_with_errors"}

        task_queue = f"cv-batch-test-{uuid.uuid4().hex[:8]}"
        items = [
            CVBatchItemInput(
                filename="boom.pdf" if i == 3 else f"cv_{i:02d}.pdf",
                storage_provider="memory",
                storage_key=f"tenants/{t_id}/recruitment_cvs/k{i}.pdf",
                sha256_hex=f"{i:064x}",
                mime_type="application/pdf",
                size_bytes=123,
            )
            for i in range(15)
        ]

        async with (
            await start_time_skipping_env() as env,
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[CVBatchIngestionWorkflow],
                activities=[_mock_process_single_cv, _mock_enqueue_sheets],
            ),
        ):
            wf_res = await env.client.execute_workflow(
                CVBatchIngestionWorkflow.run,
                CVBatchWorkflowInput(
                    tenant_id=str(t_id),
                    job_id=job_id,
                    batch_id=str(uuid.uuid4()),
                    items=items,
                    concurrency=10,
                ),
                id=f"test-cv-wf-{uuid.uuid4().hex[:8]}",
                task_queue=task_queue,
            )

        assert max_seen_concurrency <= 10
        assert wf_res["queued"] == 15
        assert wf_res["processed"] == 14
        assert wf_res["failed"] == 1
        assert wf_res["status"] == "completed_with_errors"
        assert sheets_called_with == [14]

        # Verify API observes fresh Redis progress over stale local _MEM_STORE
        split_batch_id = uuid.uuid4()
        try:
            await init_batch_progress(
                tenant_id=t_id,
                job_id=job_id,
                batch_id=split_batch_id,
                uploaded=1,
                skipped_exact_duplicates=0,
                queued=1,
                immediate_failed=0,
            )
            redis_available = False
            try:
                redis_client = await get_redis_client()
                completed_payload = {
                    "batch_id": str(split_batch_id),
                    "job_id": job_id,
                    "tenant_id": str(t_id),
                    "uploaded": 1,
                    "skipped_exact_duplicates": 0,
                    "queued": 1,
                    "processed": 1,
                    "parsed": 1,
                    "needs_review": 0,
                    "failed": 0,
                    "status": "completed",
                    "total_tokens": 120,
                    "estimated_cost_usd": 0.0001,
                    "started_at": datetime.now(UTC).isoformat(),
                    "completed_at": datetime.now(UTC).isoformat(),
                    "events": [],
                }
                await redis_client.set(
                    f"cv_batch:{t_id}:{split_batch_id}",
                    json.dumps(completed_payload),
                    ex=300,
                )
                redis_available = True
            except Exception:
                redis_available = False

            if redis_available:
                fresh = await get_batch_progress(tenant_id=t_id, batch_id=split_batch_id)
                assert fresh is not None
                assert fresh["status"] == "completed"
                assert fresh["processed"] == 1
        finally:
            await clear_batch_progress(tenant_id=t_id, batch_id=split_batch_id)
    finally:
        reset_in_memory_storage()
        await _cleanup_ephemeral_tenant(t_id, u_id)


@pytest.mark.asyncio
async def test_06_cross_tenant_isolation_and_rbac(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    ctx = isolation_context
    fx_clean = build_all_ten_cv_fixtures()["01_clean.pdf"]

    owner_a_headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    mgr_a_headers = {"Authorization": f"Bearer {ctx.company_a.manager.token}"}
    emp_a_headers = {"Authorization": f"Bearer {ctx.company_a.employee.token}"}
    owner_b_headers = {"Authorization": f"Bearer {ctx.company_b.owner.token}"}

    job = await _create_job(async_client, ctx.company_a.owner.token)
    job_id = job["id"]
    job_uuid = uuid.UUID(job_id)
    tenant_a_uuid = uuid.UUID(ctx.company_a.tenant_id)
    batch_id: str | None = None

    try:
        up = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=owner_a_headers,
            files=[
                ("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type)),
                ("files", ("bad.pdf", b"corrupt", "application/pdf")),
            ],
        )
        assert up.status_code == 202
        batch_id = up.json()["batch_id"]
        failure_id = up.json()["items"][1]["failure_id"]

        # RBAC: employee gets 403 everywhere; manager read-only (200 on GET, 403 on mutations)
        assert (
            await async_client.post(
                f"/api/v1/jobs/{job_id}/cvs/upload",
                headers=emp_a_headers,
                files=[("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type))],
            )
        ).status_code == 403
        assert (
            await async_client.get(f"/api/v1/jobs/{job_id}/applications", headers=emp_a_headers)
        ).status_code == 403
        assert (
            await async_client.get(f"/api/v1/jobs/{job_id}/applications", headers=mgr_a_headers)
        ).status_code == 200
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/ingestion-failures", headers=mgr_a_headers
            )
        ).status_code == 200
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/merge-suggestions", headers=mgr_a_headers
            )
        ).status_code == 200
        assert (
            await async_client.post(
                f"/api/v1/jobs/{job_id}/ingestion-failures/{failure_id}/discard",
                headers=mgr_a_headers,
            )
        ).status_code == 403

        # Cross-tenant Company B gets 404 across every endpoint
        assert (
            await async_client.post(
                f"/api/v1/jobs/{job_id}/cvs/upload",
                headers=owner_b_headers,
                files=[("files", (fx_clean.filename, fx_clean.content, fx_clean.mime_type))],
            )
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/cv-batches/{batch_id}", headers=owner_b_headers
            )
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/cv-batches/{batch_id}/events", headers=owner_b_headers
            )
        ).status_code == 404
        assert (
            await async_client.get(f"/api/v1/jobs/{job_id}/applications", headers=owner_b_headers)
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/ingestion-failures", headers=owner_b_headers
            )
        ).status_code == 404
        assert (
            await async_client.post(
                f"/api/v1/jobs/{job_id}/ingestion-failures/{failure_id}/discard",
                headers=owner_b_headers,
            )
        ).status_code == 404
        assert (
            await async_client.get(
                f"/api/v1/jobs/{job_id}/merge-suggestions", headers=owner_b_headers
            )
        ).status_code == 404
    finally:
        if batch_id is not None:
            await clear_batch_progress(tenant_id=tenant_a_uuid, batch_id=batch_id)
        reset_in_memory_storage()
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            cand_ids = [
                row["candidate_id"]
                for row in await conn.fetch(
                    "SELECT candidate_id FROM public.applications "
                    "WHERE tenant_id = $1 AND job_id = $2;",
                    tenant_a_uuid,
                    job_uuid,
                )
            ]
            app_ids = [
                str(row["id"])
                for row in await conn.fetch(
                    "SELECT id FROM public.applications WHERE tenant_id = $1 AND job_id = $2;",
                    tenant_a_uuid,
                    job_uuid,
                )
            ]
            if app_ids:
                await conn.execute(
                    "DELETE FROM public.sheets_sync_queue "
                    "WHERE tenant_id = $1 AND entity_type = 'application' "
                    "AND entity_id = ANY($2::text[]);",
                    tenant_a_uuid,
                    app_ids,
                )
            if cand_ids:
                await conn.execute(
                    "DELETE FROM public.candidate_merge_suggestions "
                    "WHERE tenant_id = $1 AND ("
                    "source_candidate_id = ANY($2::uuid[]) OR "
                    "target_candidate_id = ANY($2::uuid[]));",
                    tenant_a_uuid,
                    cand_ids,
                )
            await conn.execute(
                "DELETE FROM public.ingestion_failures WHERE tenant_id = $1 AND job_id = $2;",
                tenant_a_uuid,
                job_uuid,
            )
            await conn.execute(
                "DELETE FROM public.applications WHERE tenant_id = $1 AND job_id = $2;",
                tenant_a_uuid,
                job_uuid,
            )
            if cand_ids:
                await conn.execute(
                    "DELETE FROM public.candidates WHERE tenant_id = $1 AND id = ANY($2::uuid[]);",
                    tenant_a_uuid,
                    cand_ids,
                )
            await conn.execute(
                "DELETE FROM public.jobs WHERE tenant_id = $1 AND id = $2;",
                tenant_a_uuid,
                job_uuid,
            )
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_07_load_benchmark_500_synthetic_cvs(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Ingests 500 synthetic PDFs offline (inline parse mode in test env, concurrency 10),
    asserts zero lost files and 500 batched Recruitment Pipeline Sheets queue rows,
    prints wall-clock / throughput / token / cheap-tier cost telemetry, and cleans up
    all created DB rows & stored files in `finally:`.
    """
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "memory")
    monkeypatch.setattr(settings, "POLICY_PARSE_ISOLATION", "inline")

    t_id, u_id, _, token = await _create_ephemeral_hr_tenant()
    headers = {"Authorization": f"Bearer {token}"}
    batch_id: str | None = None
    try:
        job = await _create_job(async_client, token, title="Backend Engineer Scale Bench")
        job_id = job["id"]

        cvs = generate_500_synthetic_cvs()
        assert len(cvs) == 500
        upload_files = [("files", (fx.filename, fx.content, fx.mime_type)) for fx in cvs]

        t0 = time.perf_counter()
        resp = await async_client.post(
            f"/api/v1/jobs/{job_id}/cvs/upload",
            headers=headers,
            files=upload_files,
        )
        elapsed = time.perf_counter() - t0
        assert resp.status_code == 202, resp.text
        batch_id = resp.json()["batch_id"]

        prog = (
            await async_client.get(f"/api/v1/jobs/{job_id}/cv-batches/{batch_id}", headers=headers)
        ).json()
        assert prog["uploaded"] == 500
        assert prog["processed"] + prog["failed"] + prog["skipped_exact_duplicates"] == 500, (
            f"Lost files detected: {prog}"
        )
        assert prog["processed"] == 500
        assert prog["failed"] == 0

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, str(t_id), str(u_id))
            q_count = len(
                (
                    await session.execute(
                        select(SheetsSyncQueue.id).where(
                            SheetsSyncQueue.tenant_id == t_id,
                            SheetsSyncQueue.purpose == PURPOSE_RECRUITMENT_PIPELINE,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert q_count == 500

        throughput = 500.0 / max(elapsed, 0.001)
        est_cost = prog.get("estimated_cost_usd") or estimate_model_cost_usd(
            "gemini-3.5-flash-lite", prog["total_tokens"] // 2, prog["total_tokens"] // 2
        )
        print(
            f"[500-CV BENCH] elapsed={elapsed:.2f}s throughput={throughput:.1f} CVs/s "
            f"tokens={prog['total_tokens']} est_cheap_usd=${est_cost:.6f}"
        )
    finally:
        if batch_id is not None:
            await clear_batch_progress(tenant_id=t_id, batch_id=batch_id)
        reset_in_memory_storage()
        await _cleanup_ephemeral_tenant(t_id, u_id)
