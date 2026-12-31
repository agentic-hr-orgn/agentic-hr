"""
Stage 8 Prompt 8.1 Verification Suite:
- Exhaustive 15 x 15 x 5 matrix for `can_transition` & `assert_can_transition`
  plus `resolve_recruitment_actor` RBAC checks
- DB mutation gate (`transition_application_status`) as `agentic_hr_app` with
  `SELECT ... FOR UPDATE`, precondition guards, and PII-free `audit_logs`
- Forced RLS, `agentic_hr_migrator` ownership, 6-point cross-tenant isolation across
  all 11 Stage 8 tables, `DELETE` denial on 3 non-deletable tables, zero CNIC/photo
  columns on `public.candidates`, `ck_candidate_portal_tokens_session_expiry`, and
  `uq_applications_active_candidate_per_job` partial uniqueness
- Dual portal token resolver & job posting tracking resolver (`SECURITY DEFINER`)
- `public.pub_recruitment_funnel` view security options, isolation, and aggregation
- `uq_outbox_recruitment_hire_once` partial unique outbox index enforcement
- Live schema invariants check (`check_all_schema_invariants`)
- Scratch-DB-only Alembic `downgrade base -> upgrade head` round-trip
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.schema_invariants import APP_ROLE_NAME, check_all_schema_invariants
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal, get_expected_alembic_heads
from app.models.audit_log import AuditLog
from app.models.recruitment import Application
from app.models.tenant import set_tenant_context
from app.services.recruitment_state_machine import (
    TERMINAL_APPLICATION_STATUSES,
    ApplicationNotFoundError,
    ApplicationStatus,
    InvalidApplicationTransitionError,
    RecruitmentActor,
    assert_can_transition,
    can_transition,
    resolve_recruitment_actor,
    transition_application_status,
)
from scripts.ephemeral_db import create_ephemeral_database, drop_ephemeral_database
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    assert_table_tenant_isolation,
    get_app_connection,
    get_contexted_connection,
)

STAGE8_TABLES: tuple[str, ...] = (
    "jobs",
    "job_postings",
    "candidates",
    "applications",
    "interviews",
    "scorecards",
    "code_tests",
    "ingestion_failures",
    "candidate_portal_tokens",
    "candidate_merge_suggestions",
    "interview_checkpoints",
)

STAGE8_NON_DELETABLE_TABLES: tuple[str, ...] = (
    "scorecards",
    "candidate_portal_tokens",
    "candidate_merge_suggestions",
)

_EXPECTED_VALID_TRANSITIONS: dict[
    tuple[ApplicationStatus, ApplicationStatus], set[RecruitmentActor]
] = {
    (ApplicationStatus.NEW, ApplicationStatus.PARSED): {RecruitmentActor.SYSTEM},
    (ApplicationStatus.NEW, ApplicationStatus.NEEDS_REVIEW): {RecruitmentActor.SYSTEM},
    (ApplicationStatus.NEW, ApplicationStatus.DUPLICATE): {
        RecruitmentActor.SYSTEM,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEW, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEW, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEEDS_REVIEW, ApplicationStatus.PARSED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEEDS_REVIEW, ApplicationStatus.DUPLICATE): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEEDS_REVIEW, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.NEEDS_REVIEW, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.SCREENING_INVITED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.CODE_TEST_INVITED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.DUPLICATE): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.PARSED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENING_INVITED, ApplicationStatus.SCREENED): {RecruitmentActor.SYSTEM},
    (ApplicationStatus.SCREENING_INVITED, ApplicationStatus.NEEDS_REVIEW): {
        RecruitmentActor.SYSTEM,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENING_INVITED, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENING_INVITED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENING_INVITED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENED, ApplicationStatus.CODE_TEST_INVITED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENED, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENED, ApplicationStatus.NEEDS_REVIEW): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SCREENED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.CODE_TEST_INVITED, ApplicationStatus.TESTED): {RecruitmentActor.SYSTEM},
    (ApplicationStatus.CODE_TEST_INVITED, ApplicationStatus.NEEDS_REVIEW): {
        RecruitmentActor.SYSTEM,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.CODE_TEST_INVITED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.CODE_TEST_INVITED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.TESTED, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.TESTED, ApplicationStatus.NEEDS_REVIEW): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.TESTED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.TESTED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SHORTLISTED, ApplicationStatus.INTERVIEW_SCHEDULED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SHORTLISTED, ApplicationStatus.OFFER_PENDING_APPROVAL): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SHORTLISTED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.SHORTLISTED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.OFFER_PENDING_APPROVAL): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.MANAGER,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.OFFER_PENDING_APPROVAL, ApplicationStatus.OFFER_SENT): {
        RecruitmentActor.SYSTEM
    },
    (ApplicationStatus.OFFER_PENDING_APPROVAL, ApplicationStatus.SHORTLISTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.OFFER_PENDING_APPROVAL, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.OFFER_PENDING_APPROVAL, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.OFFER_SENT, ApplicationStatus.HIRED): {RecruitmentActor.SYSTEM},
    (ApplicationStatus.OFFER_SENT, ApplicationStatus.REJECTED): {
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
    (ApplicationStatus.OFFER_SENT, ApplicationStatus.WITHDRAWN): {
        RecruitmentActor.CANDIDATE,
        RecruitmentActor.HR,
        RecruitmentActor.OWNER,
    },
}


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _make_user_ctx(
    role: str,
    *,
    is_hr_head: bool = False,
) -> AuthenticatedUserContext:
    return AuthenticatedUserContext(
        user_id=str(uuid.uuid4()),
        clerk_user_id=f"user_stage8_{uuid.uuid4().hex[:8]}",
        email="recruiter@acme-hiring.example",
        name="Synthetic Reviewer",
        tenant_id=str(uuid.uuid4()),
        clerk_org_id=f"org_stage8_{uuid.uuid4().hex[:8]}",
        tenant_name="Acme Tech Solutions",
        role=role,
        is_hr_head=is_hr_head,
    )


def _migrator_sqlalchemy_url() -> str:
    if MIGRATION_DB_URL.startswith("postgresql://"):
        return MIGRATION_DB_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
    return MIGRATION_DB_URL


def test_01_exhaustive_state_machine_matrix_and_actor_resolution() -> None:
    """Exhaustively verifies all 15 x 15 x 5 = 1,125 (from, to, actor) triples."""
    statuses = list(ApplicationStatus)
    actors = list(RecruitmentActor)
    assert len(statuses) == 15
    assert len(actors) == 5

    valid_count = 0
    invalid_count = 0

    for src in statuses:
        for dst in statuses:
            for actor in actors:
                expected = actor in _EXPECTED_VALID_TRANSITIONS.get((src, dst), set())
                actual = can_transition(src, dst, actor)
                assert actual is expected, (
                    f"Mismatch for ({src.value} -> {dst.value}, {actor.value}): "
                    f"expected={expected}, actual={actual}"
                )
                assert can_transition(src.value, dst.value, actor.value) is expected
                if expected:
                    valid_count += 1
                    assert assert_can_transition(src, dst, actor) == dst
                else:
                    invalid_count += 1
                    with pytest.raises(InvalidApplicationTransitionError):
                        assert_can_transition(src, dst, actor)

    assert valid_count == 112
    assert invalid_count == 1013

    # Explicitly confirm zero outgoing transitions from terminal statuses and zero self-loops
    for term in TERMINAL_APPLICATION_STATUSES:
        for dst in statuses:
            for actor in actors:
                assert can_transition(term, dst, actor) is False
    for status in statuses:
        for actor in actors:
            assert can_transition(status, status, actor) is False

    # Unknown values fail closed
    assert can_transition("UNKNOWN", ApplicationStatus.PARSED, RecruitmentActor.SYSTEM) is False
    assert can_transition(ApplicationStatus.NEW, "UNKNOWN", RecruitmentActor.SYSTEM) is False
    assert can_transition(ApplicationStatus.NEW, ApplicationStatus.PARSED, "unknown") is False
    with pytest.raises(InvalidApplicationTransitionError):
        assert_can_transition("UNKNOWN", ApplicationStatus.PARSED, RecruitmentActor.SYSTEM)

    # Actor resolver mapping
    assert resolve_recruitment_actor(_make_user_ctx("owner")) == RecruitmentActor.OWNER
    assert (
        resolve_recruitment_actor(_make_user_ctx("manager", is_hr_head=True)) == RecruitmentActor.HR
    )
    assert resolve_recruitment_actor(_make_user_ctx("manager")) == RecruitmentActor.MANAGER
    with pytest.raises(PermissionError):
        resolve_recruitment_actor(_make_user_ctx("employee"))


async def _seed_tenant_recruitment_graph(
    admin_conn: asyncpg.Connection,
    *,
    tenant_id: str,
    user_id: str,
    label: str,
    suffix: str,
) -> dict[str, Any]:
    """Seeds one connected row across all 11 Stage 8 tables for a single tenant."""
    now = datetime.now(UTC)
    expires_at = now + timedelta(hours=72)
    session_expires_at = now + timedelta(hours=24)

    job_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.jobs (
                tenant_id, title, description, location, employment_type,
                min_experience_years, max_experience_years, required_skills,
                rubric_criteria, requires_code_test, code_test_difficulty,
                status, created_by
            )
            VALUES (
                $1::uuid, $2, 'Synthetic backend engineering role.', 'Lahore', 'full_time',
                2.0, 5.0, '["python", "postgresql"]'::jsonb,
                '[{"key": "python", "weight": 1.0}]'::jsonb, true, 'medium',
                'open', $3::uuid
            )
            RETURNING id;
            """,
            tenant_id,
            f"Senior Backend Engineer {label} {suffix}",
            user_id,
        )
    )

    tracking_code = f"trk-{label}-{suffix}"
    posting_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.job_postings (
                tenant_id, job_id, channel, posting_mode, generated_copy,
                tracking_code, status, posted_at, posted_by
            )
            VALUES (
                $1::uuid, $2::uuid, 'fake', 'api', '{"headline": "Join us"}'::jsonb,
                $3, 'published', $4, $5::uuid
            )
            RETURNING id;
            """,
            tenant_id,
            job_id,
            tracking_code,
            now,
            user_id,
        )
    )

    cand_1_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.candidates (
                tenant_id, full_name, email, email_normalized, phone_e164,
                location, skills, total_experience_years, consent_recorded_at,
                consent_version, retention_expires_at
            )
            VALUES (
                $1::uuid, $2, $3, $3, '+923001112233',
                'Lahore', '["python"]'::jsonb, 3.5, $4,
                'v1', $5
            )
            RETURNING id;
            """,
            tenant_id,
            f"Synthetic Candidate One {label} {suffix}",
            f"candidate1-{label}-{suffix}@acme-hiring.example",
            now,
            now + timedelta(days=180),
        )
    )
    cand_2_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.candidates (
                tenant_id, full_name, email, email_normalized, phone_e164,
                location, skills, total_experience_years
            )
            VALUES (
                $1::uuid, $2, $3, $3, '+923004445566',
                'Karachi', '["sql"]'::jsonb, 4.0
            )
            RETURNING id;
            """,
            tenant_id,
            f"Synthetic Candidate Two {label} {suffix}",
            f"candidate2-{label}-{suffix}@globex-hiring.example",
        )
    )

    app_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.applications (
                tenant_id, job_id, candidate_id, source_posting_id, source_channel,
                status, cv_storage_key, cv_file_sha256, cv_filename, cv_mime_type,
                cv_size_bytes, cv_language, quick_match_score, screener_score,
                code_test_score, composite_score
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, $4::uuid, 'fake',
                'NEW', $5, $6, 'synthetic_cv.pdf', 'application/pdf',
                10240, 'en', 80.00, 85.00,
                90.00, 86.00
            )
            RETURNING id;
            """,
            tenant_id,
            job_id,
            cand_1_id,
            posting_id,
            f"tenants/{tenant_id}/recruitment/{suffix}/synthetic_cv.pdf",
            _sha256_hex(f"cv-{label}-{suffix}"),
        )
    )

    interview_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.interviews (
                tenant_id, application_id, interview_type, status, timezone
            )
            VALUES ($1::uuid, $2::uuid, 'ai_screener', 'invited', 'Asia/Karachi')
            RETURNING id;
            """,
            tenant_id,
            app_id,
        )
    )

    scorecard_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.scorecards (
                tenant_id, application_id, interview_id, evaluator_type,
                evaluator_user_id, criteria_scores, overall_score,
                advisory_recommendation, evidence_verified, redacted_profile_hash
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, 'ai_screener',
                $4::uuid, '[]'::jsonb, 85.00,
                'yes', true, $5
            )
            RETURNING id;
            """,
            tenant_id,
            app_id,
            interview_id,
            user_id,
            _sha256_hex(f"redacted-{label}-{suffix}"),
        )
    )

    code_test_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.code_tests (
                tenant_id, application_id, task_key, difficulty, language,
                status, correctness_score, speed_score, overall_score,
                sandbox_provider
            )
            VALUES (
                $1::uuid, $2::uuid, 'lru_cache', 'medium', 'python',
                'scored', 90.00, 80.00, 88.00, 'fake'
            )
            RETURNING id;
            """,
            tenant_id,
            app_id,
        )
    )

    failure_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.ingestion_failures (
                tenant_id, batch_id, job_id, filename, failure_stage,
                error_code, error_message, status
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, 'corrupt.pdf', 'validation',
                'INVALID_MAGIC_BYTES', 'File header did not match allowed signatures.', 'open'
            )
            RETURNING id;
            """,
            tenant_id,
            str(uuid.uuid4()),
            job_id,
        )
    )

    raw_invite = f"invite-{label}-{suffix}"
    raw_session = f"session-{label}-{suffix}"
    token_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.candidate_portal_tokens (
                tenant_id, application_id, scope, token_hash, single_use,
                session_token_hash, session_expires_at, expires_at
            )
            VALUES ($1::uuid, $2::uuid, 'screening', $3, true, $4, $5, $6)
            RETURNING id;
            """,
            tenant_id,
            app_id,
            _sha256_hex(raw_invite),
            _sha256_hex(raw_session),
            session_expires_at,
            expires_at,
        )
    )

    merge_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.candidate_merge_suggestions (
                tenant_id, source_candidate_id, target_candidate_id,
                match_reasons, similarity_score, status
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid,
                '["trigram_name"]'::jsonb, 0.875, 'pending'
            )
            RETURNING id;
            """,
            tenant_id,
            cand_1_id,
            cand_2_id,
        )
    )

    checkpoint_id = str(
        await admin_conn.fetchval(
            """
            INSERT INTO public.interview_checkpoints (
                tenant_id, interview_id, thread_id, checkpoint_ns, checkpoint_id,
                state_payload, metadata_payload
            )
            VALUES (
                $1::uuid, $2::uuid, $3, '', $4,
                '{"step": 1}'::jsonb, '{}'::jsonb
            )
            RETURNING id;
            """,
            tenant_id,
            interview_id,
            f"thread-{label}-{suffix}",
            f"ckpt-{label}-{suffix}",
        )
    )

    return {
        "jobs": job_id,
        "job_postings": posting_id,
        "candidates": cand_1_id,
        "candidate_2": cand_2_id,
        "applications": app_id,
        "interviews": interview_id,
        "scorecards": scorecard_id,
        "code_tests": code_test_id,
        "ingestion_failures": failure_id,
        "candidate_portal_tokens": token_id,
        "candidate_merge_suggestions": merge_id,
        "interview_checkpoints": checkpoint_id,
        "tracking_code": tracking_code,
        "raw_invite": raw_invite,
        "raw_session": raw_session,
    }


@pytest.mark.asyncio
async def test_02_stage8_forced_rls_grants_and_privacy_schema(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies Forced RLS, 6-point isolation, DELETE denial, partial uniqueness & zero CNIC/photo."""
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    suffix = uuid.uuid4().hex[:8]
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    data_a: dict[str, Any] = {}
    data_b: dict[str, Any] = {}

    try:
        # 1. Forced RLS & owner metadata on all 11 tables
        meta_rows = await admin_conn.fetch(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                   pg_get_userbyid(c.relowner) AS owner
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = ANY($1::text[]);
            """,
            list(STAGE8_TABLES),
        )
        meta_by_name = {r["relname"]: r for r in meta_rows}
        assert set(meta_by_name.keys()) == set(STAGE8_TABLES)
        for tbl in STAGE8_TABLES:
            row = meta_by_name[tbl]
            assert row["relrowsecurity"] is True, f"{tbl} missing ENABLE RLS"
            assert row["relforcerowsecurity"] is True, f"{tbl} missing FORCE RLS"
            assert row["owner"] == "agentic_hr_migrator", f"{tbl} wrong owner: {row['owner']}"

        # 2. Strictly zero CNIC or photo columns on public.candidates
        cand_cols = {
            r["column_name"].lower()
            for r in await admin_conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'candidates';
                """
            )
        }
        forbidden_tokens = ("cnic", "photo", "avatar", "headshot", "image", "picture")
        for col in cand_cols:
            assert not any(tok in col for tok in forbidden_tokens), (
                f"Forbidden privacy column on public.candidates: {col}"
            )

        # 3. Seed isolated Acme and Globex graphs
        data_a = await _seed_tenant_recruitment_graph(
            admin_conn,
            tenant_id=acme.tenant_id,
            user_id=acme.owner.user_id,
            label="a",
            suffix=suffix,
        )
        data_b = await _seed_tenant_recruitment_graph(
            admin_conn,
            tenant_id=globex.tenant_id,
            user_id=globex.owner.user_id,
            label="b",
            suffix=suffix,
        )

        # 4. 6-point isolation across all 11 Stage 8 tables under agentic_hr_app
        for tbl in STAGE8_TABLES:
            await assert_table_tenant_isolation(
                table_name=tbl,
                company_a_tenant_id=acme.tenant_id,
                company_b_tenant_id=globex.tenant_id,
                company_a_row_id=data_a[tbl],
                company_b_row_id=data_b[tbl],
            )

        # 5. Same-tenant DELETE MUST fail with InsufficientPrivilegeError on 3 non-deletable tables
        for tbl in STAGE8_NON_DELETABLE_TABLES:
            conn = await get_contexted_connection(acme.tenant_id, acme.owner.clerk_user_id)
            try:
                with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                    await conn.execute(
                        f"DELETE FROM public.{tbl} WHERE id = $1::uuid;",
                        data_a[tbl],
                    )
            finally:
                await conn.close()

        # 6. ck_candidate_portal_tokens_session_expiry rejects session hash without expiry
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            await admin_conn.execute(
                """
                INSERT INTO public.candidate_portal_tokens (
                    tenant_id, application_id, scope, token_hash,
                    session_token_hash, session_expires_at, expires_at
                )
                VALUES ($1::uuid, $2::uuid, 'screening', $3, $4, NULL, $5);
                """,
                acme.tenant_id,
                data_a["applications"],
                _sha256_hex(f"bad-tok-{suffix}"),
                _sha256_hex(f"bad-sess-{suffix}"),
                datetime.now(UTC) + timedelta(hours=24),
            )

        # 7. uq_applications_active_candidate_per_job allows DUPLICATE alongside 1 active app
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            await admin_conn.execute(
                """
                INSERT INTO public.applications (tenant_id, job_id, candidate_id, status)
                VALUES ($1::uuid, $2::uuid, $3::uuid, 'PARSED');
                """,
                acme.tenant_id,
                data_a["jobs"],
                data_a["candidates"],
            )
        dup_app_id = await admin_conn.fetchval(
            """
            INSERT INTO public.applications (tenant_id, job_id, candidate_id, status)
            VALUES ($1::uuid, $2::uuid, $3::uuid, 'DUPLICATE')
            RETURNING id;
            """,
            acme.tenant_id,
            data_a["jobs"],
            data_a["candidates"],
        )
        assert dup_app_id is not None
    finally:
        for data in (data_a, data_b):
            if "jobs" in data:
                await admin_conn.execute(
                    "DELETE FROM public.jobs WHERE id = $1::uuid;",
                    data["jobs"],
                )
            for cand_key in ("candidates", "candidate_2"):
                if cand_key in data:
                    await admin_conn.execute(
                        "DELETE FROM public.candidates WHERE id = $1::uuid;",
                        data[cand_key],
                    )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_03_transition_application_status_db_gate_and_audit(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Tests row-locked DB mutation gate, precondition enforcement & PII-free audit logs."""
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    suffix = uuid.uuid4().hex[:8]
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    data: dict[str, Any] = {}
    approval_id = uuid.uuid4()
    employee_id = uuid.uuid4()

    try:
        data = await _seed_tenant_recruitment_graph(
            admin_conn,
            tenant_id=acme.tenant_id,
            user_id=acme.owner.user_id,
            label="sm",
            suffix=suffix,
        )
        app_id = uuid.UUID(data["applications"])
        tenant_id = uuid.UUID(acme.tenant_id)
        owner_id = uuid.UUID(acme.owner.user_id)

        await admin_conn.execute(
            """
            INSERT INTO public.approvals (
                id, tenant_id, approval_type, payload, requester_id, approver_role, status
            )
            VALUES ($1, $2::uuid, 'offer.send', '{}'::jsonb, $3::uuid, 'owner', 'approved');
            """,
            approval_id,
            acme.tenant_id,
            acme.owner.user_id,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.employees (
                id, tenant_id, full_name, email, job_title, employment_type, join_date, status
            )
            VALUES ($1, $2::uuid, 'Hired Synthetic', $3, 'Engineer', 'full_time', $4, 'active');
            """,
            employee_id,
            acme.tenant_id,
            f"hired-{suffix}@acme-hiring.example",
            date.today(),
        )

        # Cross-tenant application lookup fails closed
        async with AsyncSessionLocal() as session, session.begin():
            await set_tenant_context(session, globex.tenant_id, globex.owner.clerk_user_id)
            with pytest.raises(ApplicationNotFoundError):
                await transition_application_status(
                    session,
                    tenant_id=globex.tenant_id,
                    application_id=app_id,
                    to_status=ApplicationStatus.PARSED,
                    actor=RecruitmentActor.SYSTEM,
                )

        # Valid progression NEW -> PARSED -> SHORTLISTED -> OFFER_PENDING_APPROVAL
        async with AsyncSessionLocal() as session, session.begin():
            await set_tenant_context(session, acme.tenant_id, acme.owner.clerk_user_id)
            app_row = await transition_application_status(
                session,
                tenant_id=tenant_id,
                application_id=app_id,
                to_status=ApplicationStatus.PARSED,
                actor=RecruitmentActor.SYSTEM,
            )
            assert app_row.status == "PARSED"

            app_row = await transition_application_status(
                session,
                tenant_id=tenant_id,
                application_id=app_id,
                to_status=ApplicationStatus.SHORTLISTED,
                actor=RecruitmentActor.MANAGER,
                actor_user_id=owner_id,
            )
            assert app_row.status == "SHORTLISTED"

            app_row = await transition_application_status(
                session,
                tenant_id=tenant_id,
                application_id=app_id,
                to_status=ApplicationStatus.OFFER_PENDING_APPROVAL,
                actor=RecruitmentActor.HR,
                actor_user_id=owner_id,
            )
            assert app_row.status == "OFFER_PENDING_APPROVAL"

            # OFFER_SENT without offer_approval_id fails
            with pytest.raises(InvalidApplicationTransitionError) as offer_exc:
                await transition_application_status(
                    session,
                    tenant_id=tenant_id,
                    application_id=app_id,
                    to_status=ApplicationStatus.OFFER_SENT,
                    actor=RecruitmentActor.SYSTEM,
                )
            assert offer_exc.value.code == "OFFER_APPROVAL_REQUIRED"

            # REJECTED without reason fails
            with pytest.raises(InvalidApplicationTransitionError) as rej_exc:
                await transition_application_status(
                    session,
                    tenant_id=tenant_id,
                    application_id=app_id,
                    to_status=ApplicationStatus.REJECTED,
                    actor=RecruitmentActor.HR,
                    reason="   ",
                )
            assert rej_exc.value.code == "REJECTION_REASON_REQUIRED"

            app_row = await transition_application_status(
                session,
                tenant_id=tenant_id,
                application_id=app_id,
                to_status=ApplicationStatus.OFFER_SENT,
                actor=RecruitmentActor.SYSTEM,
                offer_approval_id=approval_id,
            )
            assert app_row.status == "OFFER_SENT"
            assert app_row.offer_approval_id == approval_id
            assert app_row.offer_sent_at is not None

            # HIRED without hired_employee_id fails
            with pytest.raises(InvalidApplicationTransitionError) as hire_exc:
                await transition_application_status(
                    session,
                    tenant_id=tenant_id,
                    application_id=app_id,
                    to_status=ApplicationStatus.HIRED,
                    actor=RecruitmentActor.SYSTEM,
                )
            assert hire_exc.value.code == "HIRED_EMPLOYEE_REQUIRED"

            app_row = await transition_application_status(
                session,
                tenant_id=tenant_id,
                application_id=app_id,
                to_status=ApplicationStatus.HIRED,
                actor=RecruitmentActor.SYSTEM,
                hired_employee_id=employee_id,
            )
            assert app_row.status == "HIRED"
            assert app_row.hired_employee_id == employee_id

            # Confirm persisted status and PII-free audit rows
            reloaded = (
                await session.execute(select(Application).where(Application.id == app_id))
            ).scalar_one()
            assert reloaded.status == "HIRED"

            audits = list(
                (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.tenant_id == tenant_id,
                            AuditLog.target_type == "application",
                            AuditLog.target_id == str(app_id),
                            AuditLog.action == "application.status_transition",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 5
            for entry in audits:
                assert set(entry.details.keys()) >= {
                    "from_status",
                    "to_status",
                    "actor",
                    "reason",
                }
                assert "email" not in entry.details
                assert "full_name" not in entry.details
    finally:
        if "jobs" in data:
            await admin_conn.execute(
                "DELETE FROM public.jobs WHERE id = $1::uuid;",
                data["jobs"],
            )
        for cand_key in ("candidates", "candidate_2"):
            if cand_key in data:
                await admin_conn.execute(
                    "DELETE FROM public.candidates WHERE id = $1::uuid;",
                    data[cand_key],
                )
        await admin_conn.execute("DELETE FROM public.employees WHERE id = $1;", employee_id)
        await admin_conn.execute("DELETE FROM public.approvals WHERE id = $1;", approval_id)
        await admin_conn.close()


@pytest.mark.asyncio
async def test_04_portal_token_and_tracking_resolvers_and_funnel_view(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Verifies dual token/tracking resolvers, funnel view isolation & outbox hire uniqueness."""
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    suffix = uuid.uuid4().hex[:8]
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    data_a: dict[str, Any] = {}
    data_b: dict[str, Any] = {}

    try:
        data_a = await _seed_tenant_recruitment_graph(
            admin_conn,
            tenant_id=acme.tenant_id,
            user_id=acme.owner.user_id,
            label="res_a",
            suffix=suffix,
        )
        data_b = await _seed_tenant_recruitment_graph(
            admin_conn,
            tenant_id=globex.tenant_id,
            user_id=globex.owner.user_id,
            label="res_b",
            suffix=suffix,
        )

        # 1. Uncontexted resolver calls strictly as agentic_hr_app
        app_conn = await get_app_connection()
        try:
            invite_row = await app_conn.fetchrow(
                "SELECT * FROM public.resolve_candidate_portal_token($1);",
                _sha256_hex(data_a["raw_invite"]),
            )
            assert invite_row is not None
            assert str(invite_row["tenant_id"]) == acme.tenant_id
            assert str(invite_row["application_id"]) == data_a["applications"]
            assert invite_row["matched_kind"] == "invite"
            assert invite_row["consumed_at"] is None

            session_row = await app_conn.fetchrow(
                "SELECT * FROM public.resolve_candidate_portal_token($1);",
                _sha256_hex(data_a["raw_session"]),
            )
            assert session_row is not None
            assert session_row["matched_kind"] == "session"
            assert session_row["session_expires_at"] is not None

            # NULL / empty / whitespace inputs return empty
            for blank in (None, "", "   "):
                assert (
                    await app_conn.fetchrow(
                        "SELECT * FROM public.resolve_candidate_portal_token($1);",
                        blank,
                    )
                    is None
                )
                assert (
                    await app_conn.fetchrow(
                        "SELECT * FROM public.resolve_job_posting_tracking($1);",
                        blank,
                    )
                    is None
                )

            # Active open + published posting resolves
            track_row = await app_conn.fetchrow(
                "SELECT * FROM public.resolve_job_posting_tracking($1);",
                data_a["tracking_code"],
            )
            assert track_row is not None
            assert str(track_row["tenant_id"]) == acme.tenant_id
            assert str(track_row["job_id"]) == data_a["jobs"]
            assert track_row["channel"] == "fake"

            # Consumed invite still returns row with non-null consumed_at (for 410 Gone audit)
            await admin_conn.execute(
                "UPDATE public.candidate_portal_tokens SET consumed_at = now() WHERE id = $1::uuid;",
                data_a["candidate_portal_tokens"],
            )
            consumed_row = await app_conn.fetchrow(
                "SELECT * FROM public.resolve_candidate_portal_token($1);",
                _sha256_hex(data_a["raw_invite"]),
            )
            assert consumed_row is not None
            assert consumed_row["consumed_at"] is not None

            # Revoked token returns empty
            await admin_conn.execute(
                "UPDATE public.candidate_portal_tokens SET revoked_at = now() WHERE id = $1::uuid;",
                data_a["candidate_portal_tokens"],
            )
            assert (
                await app_conn.fetchrow(
                    "SELECT * FROM public.resolve_candidate_portal_token($1);",
                    _sha256_hex(data_a["raw_invite"]),
                )
                is None
            )
            assert (
                await app_conn.fetchrow(
                    "SELECT * FROM public.resolve_candidate_portal_token($1);",
                    _sha256_hex(data_a["raw_session"]),
                )
                is None
            )

            # Closed job posting returns empty
            await admin_conn.execute(
                "UPDATE public.jobs SET status = 'closed' WHERE id = $1::uuid;",
                data_a["jobs"],
            )
            assert (
                await app_conn.fetchrow(
                    "SELECT * FROM public.resolve_job_posting_tracking($1);",
                    data_a["tracking_code"],
                )
                is None
            )
            await admin_conn.execute(
                "UPDATE public.jobs SET status = 'open' WHERE id = $1::uuid;",
                data_a["jobs"],
            )

            # Suspended tenant denies both resolvers
            await admin_conn.execute(
                "UPDATE public.tenants SET is_suspended = true WHERE id = $1::uuid;",
                acme.tenant_id,
            )
            await admin_conn.execute(
                "UPDATE public.candidate_portal_tokens SET revoked_at = NULL WHERE id = $1::uuid;",
                data_a["candidate_portal_tokens"],
            )
            assert (
                await app_conn.fetchrow(
                    "SELECT * FROM public.resolve_candidate_portal_token($1);",
                    _sha256_hex(data_a["raw_invite"]),
                )
                is None
            )
            assert (
                await app_conn.fetchrow(
                    "SELECT * FROM public.resolve_job_posting_tracking($1);",
                    data_a["tracking_code"],
                )
                is None
            )
        finally:
            await admin_conn.execute(
                "UPDATE public.tenants SET is_suspended = false WHERE id = $1::uuid;",
                acme.tenant_id,
            )
            await app_conn.close()

        # 2. pub_recruitment_funnel view security, zero PII/salary & tenant isolation
        view_meta = await admin_conn.fetchrow(
            """
            SELECT c.reloptions, pg_get_userbyid(c.relowner) AS owner
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'pub_recruitment_funnel';
            """
        )
        assert view_meta is not None
        opts = list(view_meta["reloptions"] or [])
        assert "security_invoker=true" in opts
        assert "security_barrier=true" in opts
        assert view_meta["owner"] == "agentic_hr_migrator"

        view_cols = {
            r["column_name"].lower()
            for r in await admin_conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'pub_recruitment_funnel';
                """
            )
        }
        for forbidden in ("email", "phone_e164", "full_name", "offer_payload_encrypted", "salary"):
            assert forbidden not in view_cols

        conn_a = await get_contexted_connection(acme.tenant_id, acme.owner.clerk_user_id)
        try:
            funnel_rows = await conn_a.fetch(
                "SELECT * FROM public.pub_recruitment_funnel WHERE job_id = $1::uuid;",
                data_a["jobs"],
            )
            assert len(funnel_rows) == 1
            assert funnel_rows[0]["application_count"] == 1
            assert funnel_rows[0]["avg_composite_score"] == Decimal("86.00")

            cross_rows = await conn_a.fetch(
                "SELECT * FROM public.pub_recruitment_funnel WHERE job_id = $1::uuid;",
                data_b["jobs"],
            )
            assert cross_rows == []
        finally:
            await conn_a.close()

        # 3. uq_outbox_recruitment_hire_once prevents duplicate hire events per application_id
        app_id_1 = data_a["applications"]
        app_id_2 = data_b["applications"]
        await admin_conn.execute(
            """
            INSERT INTO public.outbox_events (tenant_id, event_type, event_payload)
            VALUES ($1::uuid, 'candidate.hired', jsonb_build_object('application_id', $2::text));
            """,
            acme.tenant_id,
            app_id_1,
        )
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            await admin_conn.execute(
                """
                INSERT INTO public.outbox_events (tenant_id, event_type, event_payload)
                VALUES ($1::uuid, 'candidate.hired', jsonb_build_object('application_id', $2::text));
                """,
                acme.tenant_id,
                app_id_1,
            )
        # Distinct application_id succeeds
        await admin_conn.execute(
            """
            INSERT INTO public.outbox_events (tenant_id, event_type, event_payload)
            VALUES ($1::uuid, 'candidate.hired', jsonb_build_object('application_id', $2::text));
            """,
            acme.tenant_id,
            app_id_2,
        )
        # Clean up test outbox events
        await admin_conn.execute(
            """
            DELETE FROM public.outbox_events
            WHERE event_type = 'candidate.hired'
              AND event_payload->>'application_id' = ANY($1::text[]);
            """,
            [app_id_1, app_id_2],
        )
    finally:
        for data in (data_a, data_b):
            if "jobs" in data:
                await admin_conn.execute(
                    "DELETE FROM public.jobs WHERE id = $1::uuid;",
                    data["jobs"],
                )
            for cand_key in ("candidates", "candidate_2"):
                if cand_key in data:
                    await admin_conn.execute(
                        "DELETE FROM public.candidates WHERE id = $1::uuid;",
                        data[cand_key],
                    )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_05_live_schema_invariants_include_stage8() -> None:
    """All 8 Criterion 9 live-schema invariants pass with zero violations at head 0032."""
    engine = create_async_engine(_migrator_sqlalchemy_url(), poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as conn:
            report = await check_all_schema_invariants(conn, role_name=APP_ROLE_NAME)
            assert report.ok is True, f"Live schema invariant violations: {report.all_violations}"
    finally:
        await engine.dispose()


async def _run_alembic_against_env(env: dict[str, str], *args: str) -> None:
    api_dir = Path(__file__).resolve().parents[1]
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        *args,
        cwd=str(api_dir),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    if proc.returncode != 0:
        raise AssertionError(
            f"alembic {' '.join(args)} failed (rc={proc.returncode}): "
            f"{stdout_b.decode('utf-8', errors='replace')} "
            f"{stderr_b.decode('utf-8', errors='replace')}"
        )


@pytest.mark.asyncio
async def test_06_migration_0032_scratch_db_roundtrip() -> None:
    """
    Scratch-DB-only round-trip (`upgrade head -> downgrade base -> upgrade head`).
    Never downgrades the shared test database; safe under `pytest-random-order`.
    """
    eph = await create_ephemeral_database(
        prefix="agentic_hr_s8_rt",
        seed=False,
        bind_process_env=False,
    )
    scratch_env = {
        **os.environ,
        "ENVIRONMENT": "test",
        "DATABASE_URL": eph.app_url,
        "MIGRATION_DATABASE_URL": eph.migrator_url,
    }
    try:
        await _run_alembic_against_env(scratch_env, "downgrade", "base")
        await _run_alembic_against_env(scratch_env, "upgrade", "head")

        conn = await asyncpg.connect(
            eph.migrator_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        )
        try:
            ver = await conn.fetchval("SELECT version_num FROM public.alembic_version;")
            expected_heads = get_expected_alembic_heads()
            assert (ver,) == expected_heads, f"Expected head {expected_heads}, got {ver!r}"
        finally:
            await conn.close()
    finally:
        await drop_ephemeral_database(eph.name, admin_url=eph.admin_url)
