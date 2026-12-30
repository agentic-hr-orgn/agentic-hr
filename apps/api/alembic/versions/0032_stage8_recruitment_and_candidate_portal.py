"""stage 8 prompt 8.1: recruitment schema, candidate portal, resolvers & hire outbox index

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-31 00:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.db.migration_helpers import create_index_concurrently, drop_index_concurrently
from app.db.rls import (
    create_tenant_rls_policies,
    disable_rls,
    drop_tenant_rls_policies,
    enable_rls,
)

# revision identifiers, used by Alembic.
revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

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

STAGE8_FULL_DML_TABLES: tuple[str, ...] = (
    "jobs",
    "job_postings",
    "candidates",
    "applications",
    "interviews",
    "code_tests",
    "ingestion_failures",
    "interview_checkpoints",
)

STAGE8_NON_DELETABLE_TABLES: tuple[str, ...] = (
    "scorecards",
    "candidate_portal_tokens",
    "candidate_merge_suggestions",
)

_APPLICATION_STATUSES_SQL = (
    "'NEW', 'PARSED', 'NEEDS_REVIEW', 'SCREENING_INVITED', 'SCREENED', "
    "'CODE_TEST_INVITED', 'TESTED', 'SHORTLISTED', 'INTERVIEW_SCHEDULED', "
    "'OFFER_PENDING_APPROVAL', 'OFFER_SENT', 'HIRED', 'REJECTED', 'WITHDRAWN', 'DUPLICATE'"
)


def upgrade() -> None:
    # Ensure pg_trgm is available (already enabled in 0016; preserved on downgrade)
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # ---------------------------------------------------------
    # 1. Create public.jobs
    # ---------------------------------------------------------
    op.create_table(
        "jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("departments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "hiring_manager_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("location", sa.String(length=160), nullable=True),
        sa.Column(
            "employment_type",
            sa.String(length=32),
            server_default="full_time",
            nullable=False,
        ),
        sa.Column(
            "min_experience_years",
            sa.Numeric(precision=4, scale=1),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("max_experience_years", sa.Numeric(precision=4, scale=1), nullable=True),
        sa.Column(
            "required_skills",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "rubric_criteria",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "requires_code_test",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "code_test_difficulty",
            sa.String(length=16),
            server_default="medium",
            nullable=False,
        ),
        sa.Column(
            "discrimination_warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "discrimination_acknowledged_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("discrimination_acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "employment_type IN ('full_time', 'part_time', 'contract', 'internship')",
            name="ck_jobs_employment_type",
        ),
        sa.CheckConstraint(
            "min_experience_years >= 0",
            name="ck_jobs_min_experience_years",
        ),
        sa.CheckConstraint(
            "max_experience_years IS NULL OR max_experience_years >= min_experience_years",
            name="ck_jobs_max_experience_years",
        ),
        sa.CheckConstraint(
            "code_test_difficulty IN ('easy', 'medium', 'hard')",
            name="ck_jobs_code_test_difficulty",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'pending_approval', 'open', 'closed')",
            name="ck_jobs_status",
        ),
    )
    op.create_index("ix_jobs_tenant_status", "jobs", ["tenant_id", "status"])
    op.create_index("ix_jobs_tenant_department", "jobs", ["tenant_id", "department_id"])

    # ---------------------------------------------------------
    # 2. Create public.job_postings
    # ---------------------------------------------------------
    op.create_table(
        "job_postings",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column(
            "posting_mode",
            sa.String(length=32),
            server_default="api",
            nullable=False,
        ),
        sa.Column(
            "generated_copy",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("tracking_code", sa.String(length=64), nullable=False),
        sa.Column("external_post_id", sa.String(length=255), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "posted_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("approvals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("tracking_code", name="uq_job_postings_tracking_code"),
        sa.CheckConstraint(
            "channel IN ('linkedin', 'rozee', 'social', 'fake')",
            name="ck_job_postings_channel",
        ),
        sa.CheckConstraint(
            "posting_mode IN ('api', 'manual_required')",
            name="ck_job_postings_posting_mode",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'pending_approval', 'published', "
            "'manual_pending', 'closed', 'failed')",
            name="ck_job_postings_status",
        ),
    )
    op.create_index("ix_job_postings_tenant_job", "job_postings", ["tenant_id", "job_id"])
    op.create_index("ix_job_postings_tenant_status", "job_postings", ["tenant_id", "status"])

    # ---------------------------------------------------------
    # 3. Create public.candidates (strictly ZERO CNIC or photo columns)
    # ---------------------------------------------------------
    op.create_table(
        "candidates",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("full_name", sa.String(length=200), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("email_normalized", sa.String(length=320), nullable=True),
        sa.Column("phone_e164", sa.String(length=24), nullable=True),
        sa.Column("location", sa.String(length=200), nullable=True),
        sa.Column(
            "links",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "skills",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "education",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "experience",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "languages",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("total_experience_years", sa.Numeric(precision=4, scale=1), nullable=True),
        sa.Column(
            "extraction_confidence",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("consent_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consent_version", sa.String(length=32), nullable=True),
        sa.Column("retention_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "is_merged",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "merged_into_candidate_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("candidates.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "total_experience_years IS NULL OR total_experience_years >= 0",
            name="ck_candidates_total_experience_years",
        ),
    )
    op.create_index(
        "ix_candidates_tenant_email_normalized",
        "candidates",
        ["tenant_id", "email_normalized"],
    )
    op.create_index(
        "ix_candidates_tenant_phone_e164",
        "candidates",
        ["tenant_id", "phone_e164"],
    )
    op.execute(
        "CREATE INDEX ix_candidates_full_name_trgm "
        "ON public.candidates USING gin (lower(full_name) gin_trgm_ops);"
    )

    # ---------------------------------------------------------
    # 4. Create public.applications
    # ---------------------------------------------------------
    op.create_table(
        "applications",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "candidate_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("candidates.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "source_posting_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("job_postings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source_channel", sa.String(length=32), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="NEW",
            nullable=False,
        ),
        sa.Column("cv_storage_key", sa.String(length=512), nullable=True),
        sa.Column("cv_file_sha256", sa.String(length=64), nullable=True),
        sa.Column("cv_filename", sa.String(length=255), nullable=True),
        sa.Column("cv_mime_type", sa.String(length=128), nullable=True),
        sa.Column("cv_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("cv_language", sa.String(length=16), nullable=True),
        sa.Column("quick_match_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("screener_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("code_test_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("composite_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column(
            "rejection_approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("approvals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("offer_payload_encrypted", sa.Text(), nullable=True),
        sa.Column("offer_start_date", sa.Date(), nullable=True),
        sa.Column(
            "offer_approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("approvals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("offer_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("offer_accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "hired_employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "status_updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"status IN ({_APPLICATION_STATUSES_SQL})",
            name="ck_applications_status",
        ),
        sa.CheckConstraint(
            "quick_match_score IS NULL OR (quick_match_score >= 0 AND quick_match_score <= 100)",
            name="ck_applications_quick_match_score",
        ),
        sa.CheckConstraint(
            "screener_score IS NULL OR (screener_score >= 0 AND screener_score <= 100)",
            name="ck_applications_screener_score",
        ),
        sa.CheckConstraint(
            "code_test_score IS NULL OR (code_test_score >= 0 AND code_test_score <= 100)",
            name="ck_applications_code_test_score",
        ),
        sa.CheckConstraint(
            "composite_score IS NULL OR (composite_score >= 0 AND composite_score <= 100)",
            name="ck_applications_composite_score",
        ),
    )
    op.create_index(
        "ix_applications_tenant_job_status",
        "applications",
        ["tenant_id", "job_id", "status"],
    )
    op.create_index(
        "ix_applications_tenant_candidate",
        "applications",
        ["tenant_id", "candidate_id"],
    )
    op.create_index(
        "ix_applications_tenant_cv_sha256",
        "applications",
        ["tenant_id", "cv_file_sha256"],
    )
    op.create_index(
        "uq_applications_active_candidate_per_job",
        "applications",
        ["tenant_id", "job_id", "candidate_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'DUPLICATE'"),
    )

    # ---------------------------------------------------------
    # 5. Create public.interviews
    # ---------------------------------------------------------
    op.create_table(
        "interviews",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("interview_type", sa.String(length=24), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="planned",
            nullable=False,
        ),
        sa.Column(
            "question_plan",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "question_plan_approved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "transcript",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "current_question_index",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "followups_used_current",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "human_fallback_requested",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "guardrail_events",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "interviewer_employee_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "proposed_slots",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("scheduled_start_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scheduled_end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "timezone",
            sa.String(length=64),
            server_default="Asia/Karachi",
            nullable=False,
        ),
        sa.Column("calendar_event_id", sa.String(length=255), nullable=True),
        sa.Column("meeting_link", sa.String(length=512), nullable=True),
        sa.Column("reminder_24h_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reminder_1h_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "interview_type IN ('ai_screener', 'human_panel')",
            name="ck_interviews_interview_type",
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'invited', 'in_progress', 'completed', "
            "'human_requested', 'scheduled', 'rescheduled', 'cancelled', 'expired')",
            name="ck_interviews_status",
        ),
    )
    op.create_index(
        "ix_interviews_tenant_application_type",
        "interviews",
        ["tenant_id", "application_id", "interview_type"],
    )

    # ---------------------------------------------------------
    # 6. Create public.scorecards
    # ---------------------------------------------------------
    op.create_table(
        "scorecards",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "interview_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("interviews.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("evaluator_type", sa.String(length=24), nullable=False),
        sa.Column(
            "evaluator_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "criteria_scores",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("overall_score", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("advisory_recommendation", sa.String(length=24), nullable=False),
        sa.Column(
            "evidence_verified",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "verification_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "needs_human_review",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "guardrail_flags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("redacted_profile_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "evaluator_type IN ('ai_screener', 'human')",
            name="ck_scorecards_evaluator_type",
        ),
        sa.CheckConstraint(
            "overall_score >= 0 AND overall_score <= 100",
            name="ck_scorecards_overall_score",
        ),
        sa.CheckConstraint(
            "advisory_recommendation IN ('strong_yes', 'yes', 'maybe', 'no')",
            name="ck_scorecards_advisory_recommendation",
        ),
    )
    op.create_index(
        "ix_scorecards_tenant_application",
        "scorecards",
        ["tenant_id", "application_id"],
    )

    # ---------------------------------------------------------
    # 7. Create public.code_tests
    # ---------------------------------------------------------
    op.create_table(
        "code_tests",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task_key", sa.String(length=64), nullable=False),
        sa.Column(
            "task_variant",
            sa.String(length=32),
            server_default="v1",
            nullable=False,
        ),
        sa.Column("difficulty", sa.String(length=16), nullable=False),
        sa.Column(
            "language",
            sa.String(length=24),
            server_default="python",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="invited",
            nullable=False,
        ),
        sa.Column("submitted_code", sa.Text(), nullable=True),
        sa.Column(
            "visible_results",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "hidden_results",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("correctness_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("speed_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("overall_score", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("execution_ms", sa.Integer(), nullable=True),
        sa.Column(
            "sandbox_provider",
            sa.String(length=24),
            server_default="fake",
            nullable=False,
        ),
        sa.Column(
            "advisory_telemetry",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "attempt_number",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "difficulty IN ('easy', 'medium', 'hard')",
            name="ck_code_tests_difficulty",
        ),
        sa.CheckConstraint(
            "language IN ('python', 'javascript')",
            name="ck_code_tests_language",
        ),
        sa.CheckConstraint(
            "status IN ('invited', 'in_progress', 'submitted', "
            "'scored', 'infrastructure_error', 'expired')",
            name="ck_code_tests_status",
        ),
        sa.CheckConstraint(
            "correctness_score IS NULL OR (correctness_score >= 0 AND correctness_score <= 100)",
            name="ck_code_tests_correctness_score",
        ),
        sa.CheckConstraint(
            "speed_score IS NULL OR (speed_score >= 0 AND speed_score <= 100)",
            name="ck_code_tests_speed_score",
        ),
        sa.CheckConstraint(
            "overall_score IS NULL OR (overall_score >= 0 AND overall_score <= 100)",
            name="ck_code_tests_overall_score",
        ),
        sa.CheckConstraint(
            "sandbox_provider IN ('fake', 'e2b', 'docker_gvisor')",
            name="ck_code_tests_sandbox_provider",
        ),
    )
    op.create_index(
        "ix_code_tests_tenant_application",
        "code_tests",
        ["tenant_id", "application_id"],
    )

    # ---------------------------------------------------------
    # 8. Create public.ingestion_failures
    # ---------------------------------------------------------
    op.create_table(
        "ingestion_failures",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("cv_storage_key", sa.String(length=512), nullable=True),
        sa.Column("cv_file_sha256", sa.String(length=64), nullable=True),
        sa.Column("mime_type", sa.String(length=128), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("failure_stage", sa.String(length=32), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="open",
            nullable=False,
        ),
        sa.Column(
            "resolved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_application_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("applications.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "failure_stage IN ('validation', 'malware', 'parse', 'ocr', 'extract', 'dedup')",
            name="ck_ingestion_failures_failure_stage",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'retried', 'resolved_manual', 'discarded')",
            name="ck_ingestion_failures_status",
        ),
    )
    op.create_index(
        "ix_ingestion_failures_tenant_batch_status",
        "ingestion_failures",
        ["tenant_id", "batch_id", "status"],
    )
    op.create_index(
        "ix_ingestion_failures_tenant_job_status",
        "ingestion_failures",
        ["tenant_id", "job_id", "status"],
    )

    # ---------------------------------------------------------
    # 9. Create public.candidate_portal_tokens
    # ---------------------------------------------------------
    op.create_table(
        "candidate_portal_tokens",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope", sa.String(length=24), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "single_use",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column("first_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_token_hash", sa.String(length=64), nullable=True),
        sa.Column("session_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("token_hash", name="uq_candidate_portal_tokens_token_hash"),
        sa.UniqueConstraint(
            "session_token_hash",
            name="uq_candidate_portal_tokens_session_token_hash",
        ),
        sa.CheckConstraint(
            "scope IN ('screening', 'code_test', 'schedule', 'offer')",
            name="ck_candidate_portal_tokens_scope",
        ),
        sa.CheckConstraint(
            "session_token_hash IS NULL OR session_expires_at IS NOT NULL",
            name="ck_candidate_portal_tokens_session_expiry",
        ),
    )
    op.create_index(
        "ix_candidate_portal_tokens_tenant_app_scope",
        "candidate_portal_tokens",
        ["tenant_id", "application_id", "scope"],
    )

    # ---------------------------------------------------------
    # 10. Create public.candidate_merge_suggestions
    # ---------------------------------------------------------
    op.create_table(
        "candidate_merge_suggestions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "source_candidate_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("candidates.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_candidate_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("candidates.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "match_reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("similarity_score", sa.Numeric(precision=4, scale=3), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_candidate_id <> target_candidate_id",
            name="ck_candidate_merge_suggestions_distinct",
        ),
        sa.CheckConstraint(
            "similarity_score >= 0 AND similarity_score <= 1",
            name="ck_candidate_merge_suggestions_similarity",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'merged', 'dismissed')",
            name="ck_candidate_merge_suggestions_status",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "source_candidate_id",
            "target_candidate_id",
            name="uq_candidate_merge_suggestions_pair",
        ),
    )
    op.create_index(
        "ix_candidate_merge_suggestions_tenant_status",
        "candidate_merge_suggestions",
        ["tenant_id", "status"],
    )

    # ---------------------------------------------------------
    # 11. Create public.interview_checkpoints
    # ---------------------------------------------------------
    op.create_table(
        "interview_checkpoints",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "interview_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("interviews.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("thread_id", sa.String(length=128), nullable=False),
        sa.Column(
            "checkpoint_ns",
            sa.String(length=128),
            server_default="",
            nullable=False,
        ),
        sa.Column("checkpoint_id", sa.String(length=128), nullable=False),
        sa.Column("parent_checkpoint_id", sa.String(length=128), nullable=True),
        sa.Column(
            "state_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "metadata_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "thread_id",
            "checkpoint_ns",
            "checkpoint_id",
            name="uq_interview_checkpoints_thread_ns_id",
        ),
    )
    op.create_index(
        "ix_interview_checkpoints_tenant_interview",
        "interview_checkpoints",
        ["tenant_id", "interview_id"],
    )

    # ---------------------------------------------------------
    # 12. Forced RLS, Ownership & Explicit Least-Privilege Grants
    # ---------------------------------------------------------
    for tbl in STAGE8_TABLES:
        qualified = f"public.{tbl}"
        enable_rls(qualified)
        create_tenant_rls_policies(qualified)
        op.execute(f"ALTER TABLE {qualified} OWNER TO agentic_hr_migrator;")
        op.execute(f"GRANT ALL ON TABLE {qualified} TO agentic_hr_migrator;")
        op.execute(f"REVOKE ALL ON TABLE {qualified} FROM PUBLIC;")
        op.execute(f"REVOKE ALL ON TABLE {qualified} FROM agentic_hr_app;")

    for tbl in STAGE8_FULL_DML_TABLES:
        qualified = f"public.{tbl}"
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {qualified} TO agentic_hr_app;")
        op.execute(f"REVOKE TRUNCATE ON TABLE {qualified} FROM agentic_hr_app;")

    for tbl in STAGE8_NON_DELETABLE_TABLES:
        qualified = f"public.{tbl}"
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE {qualified} TO agentic_hr_app;")
        op.execute(f"REVOKE TRUNCATE ON TABLE {qualified} FROM agentic_hr_app;")

    # ---------------------------------------------------------
    # 13. Public Analytics View (zero candidate PII, zero salary)
    # ---------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE VIEW public.pub_recruitment_funnel
        WITH (security_invoker = true, security_barrier = true) AS
        SELECT
            a.tenant_id,
            a.job_id,
            j.title AS job_title,
            j.department_id,
            j.status AS job_status,
            COALESCE(a.source_channel, 'direct')::varchar(32) AS source_channel,
            a.status AS application_status,
            COUNT(*)::int AS application_count,
            ROUND(AVG(a.quick_match_score), 2) AS avg_quick_match_score,
            ROUND(AVG(a.screener_score), 2) AS avg_screener_score,
            ROUND(AVG(a.code_test_score), 2) AS avg_code_test_score,
            ROUND(AVG(a.composite_score), 2) AS avg_composite_score,
            MAX(a.status_updated_at) AS last_activity_at
        FROM public.applications a
        JOIN public.jobs j
          ON j.id = a.job_id
         AND j.tenant_id = a.tenant_id
        GROUP BY
            a.tenant_id,
            a.job_id,
            j.title,
            j.department_id,
            j.status,
            COALESCE(a.source_channel, 'direct'),
            a.status;
        """
    )
    op.execute("ALTER VIEW public.pub_recruitment_funnel OWNER TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON public.pub_recruitment_funnel FROM PUBLIC;")
    op.execute(
        "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.pub_recruitment_funnel "
        "FROM agentic_hr_app;"
    )
    op.execute("GRANT SELECT ON public.pub_recruitment_funnel TO agentic_hr_app;")

    # ---------------------------------------------------------
    # 14. Column-Scoped Grants & Narrow SECURITY DEFINER Resolvers
    # ---------------------------------------------------------
    op.execute(
        "GRANT SELECT (id, status, is_suspended) ON public.tenants TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "GRANT SELECT ("
        "id, tenant_id, application_id, scope, token_hash, single_use, "
        "consumed_at, session_token_hash, session_expires_at, revoked_at, expires_at"
        ") ON public.candidate_portal_tokens TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "GRANT SELECT (id, tenant_id, job_id, channel, tracking_code, status) "
        "ON public.job_postings TO agentic_hr_tenant_resolver;"
    )
    op.execute("GRANT SELECT (id, tenant_id, status) ON public.jobs TO agentic_hr_tenant_resolver;")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.resolve_candidate_portal_token(
            p_token_hash text
        )
        RETURNS TABLE (
            token_id uuid,
            tenant_id uuid,
            application_id uuid,
            scope text,
            matched_kind text,
            single_use boolean,
            consumed_at timestamptz,
            expires_at timestamptz,
            session_expires_at timestamptz
        )
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $fn$
            SELECT
                cpt.id AS token_id,
                cpt.tenant_id,
                cpt.application_id,
                cpt.scope::text AS scope,
                CASE
                    WHEN cpt.token_hash = p_token_hash THEN 'invite'::text
                    ELSE 'session'::text
                END AS matched_kind,
                cpt.single_use,
                cpt.consumed_at,
                cpt.expires_at,
                cpt.session_expires_at
            FROM public.candidate_portal_tokens cpt
            JOIN public.tenants t ON t.id = cpt.tenant_id
            WHERE p_token_hash IS NOT NULL
              AND pg_catalog.btrim(p_token_hash) <> ''
              AND t.status = 'active'
              AND COALESCE(t.is_suspended, false) = false
              AND cpt.revoked_at IS NULL
              AND (
                  (cpt.token_hash = p_token_hash AND cpt.expires_at > pg_catalog.now())
                  OR (
                      cpt.session_token_hash = p_token_hash
                      AND cpt.session_expires_at IS NOT NULL
                      AND cpt.session_expires_at > pg_catalog.now()
                  )
              )
            LIMIT 1;
        $fn$;
        """
    )
    op.execute(
        "ALTER FUNCTION public.resolve_candidate_portal_token(text) "
        "OWNER TO agentic_hr_tenant_resolver;"
    )
    op.execute("REVOKE ALL ON FUNCTION public.resolve_candidate_portal_token(text) FROM PUBLIC;")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.resolve_candidate_portal_token(text) TO agentic_hr_app;"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.resolve_job_posting_tracking(
            p_tracking_code text
        )
        RETURNS TABLE (
            posting_id uuid,
            tenant_id uuid,
            job_id uuid,
            channel text
        )
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $fn$
            SELECT
                jp.id AS posting_id,
                jp.tenant_id,
                jp.job_id,
                jp.channel::text AS channel
            FROM public.job_postings jp
            JOIN public.jobs j
              ON j.id = jp.job_id
             AND j.tenant_id = jp.tenant_id
            JOIN public.tenants t ON t.id = jp.tenant_id
            WHERE p_tracking_code IS NOT NULL
              AND pg_catalog.btrim(p_tracking_code) <> ''
              AND t.status = 'active'
              AND COALESCE(t.is_suspended, false) = false
              AND j.status = 'open'
              AND jp.status IN ('published', 'manual_pending')
              AND jp.tracking_code = p_tracking_code
            LIMIT 1;
        $fn$;
        """
    )
    op.execute(
        "ALTER FUNCTION public.resolve_job_posting_tracking(text) "
        "OWNER TO agentic_hr_tenant_resolver;"
    )
    op.execute("REVOKE ALL ON FUNCTION public.resolve_job_posting_tracking(text) FROM PUBLIC;")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.resolve_job_posting_tracking(text) TO agentic_hr_app;"
    )

    # ---------------------------------------------------------
    # 15. Concurrent Outbox Hire Uniqueness Index (must run last)
    # ---------------------------------------------------------
    create_index_concurrently(
        "uq_outbox_recruitment_hire_once",
        "outbox_events",
        ["tenant_id", "event_type", sa.text("(event_payload->>'application_id')")],
        unique=True,
        where=(
            "event_payload ? 'application_id' "
            "AND event_type IN ('candidate.hired', 'employee.created')"
        ),
    )


def downgrade() -> None:
    # 1. Drop concurrent outbox uniqueness index first
    drop_index_concurrently("uq_outbox_recruitment_hire_once")

    # 2. Drop SECURITY DEFINER resolver functions
    op.execute("DROP FUNCTION IF EXISTS public.resolve_job_posting_tracking(text);")
    op.execute("DROP FUNCTION IF EXISTS public.resolve_candidate_portal_token(text);")

    # 3. Revoke resolver grants on Stage 8 tables only (preserve public.tenants grant)
    op.execute(
        "REVOKE ALL ON TABLE public.candidate_portal_tokens FROM agentic_hr_tenant_resolver;"
    )
    op.execute("REVOKE ALL ON TABLE public.job_postings FROM agentic_hr_tenant_resolver;")
    op.execute("REVOKE ALL ON TABLE public.jobs FROM agentic_hr_tenant_resolver;")

    # 4. Drop secure analytics view
    op.execute("DROP VIEW IF EXISTS public.pub_recruitment_funnel CASCADE;")

    # 5. Drop RLS policies, disable RLS, and drop Stage 8 tables in reverse dependency order
    for tbl in reversed(STAGE8_TABLES):
        qualified = f"public.{tbl}"
        drop_tenant_rls_policies(qualified)
        disable_rls(qualified)
        op.drop_table(tbl)
