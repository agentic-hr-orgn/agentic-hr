"""
Recruitment, Candidate Portal, DocuVerify, Screener & Code Tester ORM Models (Stage 8).
All 11 tables enforce Forced Row-Level Security (ADR 002) and ADR 019 invariants.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

_APPLICATION_STATUSES_SQL = (
    "'NEW', 'PARSED', 'NEEDS_REVIEW', 'SCREENING_INVITED', 'SCREENED', "
    "'CODE_TEST_INVITED', 'TESTED', 'SHORTLISTED', 'INTERVIEW_SCHEDULED', "
    "'OFFER_PENDING_APPROVAL', 'OFFER_SENT', 'HIRED', 'REJECTED', 'WITHDRAWN', 'DUPLICATE'"
)


class Job(Base):
    """Tenant-scoped job requisition with structured rubric and discrimination acknowledgements."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "employment_type IN ('full_time', 'part_time', 'contract', 'internship')",
            name="ck_jobs_employment_type",
        ),
        CheckConstraint("min_experience_years >= 0", name="ck_jobs_min_experience_years"),
        CheckConstraint(
            "max_experience_years IS NULL OR max_experience_years >= min_experience_years",
            name="ck_jobs_max_experience_years",
        ),
        CheckConstraint(
            "code_test_difficulty IN ('easy', 'medium', 'hard')",
            name="ck_jobs_code_test_difficulty",
        ),
        CheckConstraint(
            "status IN ('draft', 'pending_approval', 'open', 'closed')",
            name="ck_jobs_status",
        ),
        Index("ix_jobs_tenant_status", "tenant_id", "status"),
        Index("ix_jobs_tenant_department", "tenant_id", "department_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("departments.id", ondelete="SET NULL"),
        nullable=True,
    )
    hiring_manager_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str | None] = mapped_column(String(160), nullable=True)
    employment_type: Mapped[str] = mapped_column(
        String(32),
        default="full_time",
        server_default="full_time",
        nullable=False,
    )
    min_experience_years: Mapped[Decimal] = mapped_column(
        Numeric(precision=4, scale=1),
        default=Decimal(0),
        server_default=text("0"),
        nullable=False,
    )
    max_experience_years: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=4, scale=1),
        nullable=True,
    )
    required_skills: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    rubric_criteria: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    requires_code_test: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    code_test_difficulty: Mapped[str] = mapped_column(
        String(16),
        default="medium",
        server_default="medium",
        nullable=False,
    )
    discrimination_warnings: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    discrimination_acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    discrimination_acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default="draft",
        server_default="draft",
        nullable=False,
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    postings: Mapped[list["JobPosting"]] = relationship(
        "JobPosting",
        back_populates="job",
        cascade="all, delete-orphan",
    )
    applications: Mapped[list["Application"]] = relationship(
        "Application",
        back_populates="job",
        cascade="all, delete-orphan",
    )
    ingestion_failures: Mapped[list["IngestionFailure"]] = relationship(
        "IngestionFailure",
        back_populates="job",
        cascade="all, delete-orphan",
    )


class JobPosting(Base):
    """Channel-specific job posting with unique tracking code for attribution."""

    __tablename__ = "job_postings"
    __table_args__ = (
        UniqueConstraint("tracking_code", name="uq_job_postings_tracking_code"),
        CheckConstraint(
            "channel IN ('linkedin', 'rozee', 'social', 'fake')",
            name="ck_job_postings_channel",
        ),
        CheckConstraint(
            "posting_mode IN ('api', 'manual_required')",
            name="ck_job_postings_posting_mode",
        ),
        CheckConstraint(
            "status IN ('draft', 'pending_approval', 'published', "
            "'manual_pending', 'closed', 'failed')",
            name="ck_job_postings_status",
        ),
        Index("ix_job_postings_tenant_job", "tenant_id", "job_id"),
        Index("ix_job_postings_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    posting_mode: Mapped[str] = mapped_column(
        String(32),
        default="api",
        server_default="api",
        nullable=False,
    )
    generated_copy: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    )
    tracking_code: Mapped[str] = mapped_column(String(64), nullable=False)
    external_post_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        default="draft",
        server_default="draft",
        nullable=False,
    )
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    posted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approvals.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    job: Mapped["Job"] = relationship("Job", back_populates="postings")
    applications: Mapped[list["Application"]] = relationship(
        "Application",
        back_populates="source_posting",
    )


class Candidate(Base):
    """
    Tenant-scoped candidate profile.
    Strictly excludes CNIC numbers and candidate photos (ADR 019).
    """

    __tablename__ = "candidates"
    __table_args__ = (
        CheckConstraint(
            "total_experience_years IS NULL OR total_experience_years >= 0",
            name="ck_candidates_total_experience_years",
        ),
        Index("ix_candidates_tenant_email_normalized", "tenant_id", "email_normalized"),
        Index("ix_candidates_tenant_phone_e164", "tenant_id", "phone_e164"),
        Index(
            "ix_candidates_full_name_trgm",
            text("lower(full_name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    email_normalized: Mapped[str | None] = mapped_column(String(320), nullable=True)
    phone_e164: Mapped[str | None] = mapped_column(String(24), nullable=True)
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    links: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    skills: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    education: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    experience: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    languages: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    total_experience_years: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=4, scale=1),
        nullable=True,
    )
    extraction_confidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    )
    consent_recorded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    consent_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    retention_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    is_merged: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    merged_into_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidates.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    applications: Mapped[list["Application"]] = relationship(
        "Application",
        back_populates="candidate",
        cascade="all, delete-orphan",
    )


class Application(Base):
    """Canonical job application governed by `app.services.recruitment_state_machine`."""

    __tablename__ = "applications"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({_APPLICATION_STATUSES_SQL})",
            name="ck_applications_status",
        ),
        CheckConstraint(
            "quick_match_score IS NULL OR (quick_match_score >= 0 AND quick_match_score <= 100)",
            name="ck_applications_quick_match_score",
        ),
        CheckConstraint(
            "screener_score IS NULL OR (screener_score >= 0 AND screener_score <= 100)",
            name="ck_applications_screener_score",
        ),
        CheckConstraint(
            "code_test_score IS NULL OR (code_test_score >= 0 AND code_test_score <= 100)",
            name="ck_applications_code_test_score",
        ),
        CheckConstraint(
            "composite_score IS NULL OR (composite_score >= 0 AND composite_score <= 100)",
            name="ck_applications_composite_score",
        ),
        Index("ix_applications_tenant_job_status", "tenant_id", "job_id", "status"),
        Index("ix_applications_tenant_candidate", "tenant_id", "candidate_id"),
        Index("ix_applications_tenant_cv_sha256", "tenant_id", "cv_file_sha256"),
        Index(
            "uq_applications_active_candidate_per_job",
            "tenant_id",
            "job_id",
            "candidate_id",
            unique=True,
            postgresql_where=text("status <> 'DUPLICATE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidates.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_posting_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("job_postings.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        default="NEW",
        server_default="NEW",
        nullable=False,
    )
    cv_storage_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cv_file_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cv_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cv_mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    cv_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cv_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    quick_match_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    screener_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    code_test_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    composite_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejection_approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approvals.id", ondelete="SET NULL"),
        nullable=True,
    )
    offer_payload_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    offer_start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    offer_approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approvals.id", ondelete="SET NULL"),
        nullable=True,
    )
    offer_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    offer_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    hired_employee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="SET NULL"),
        nullable=True,
    )
    status_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    job: Mapped["Job"] = relationship("Job", back_populates="applications")
    candidate: Mapped["Candidate"] = relationship("Candidate", back_populates="applications")
    source_posting: Mapped["JobPosting | None"] = relationship(
        "JobPosting",
        back_populates="applications",
    )
    interviews: Mapped[list["Interview"]] = relationship(
        "Interview",
        back_populates="application",
        cascade="all, delete-orphan",
    )
    scorecards: Mapped[list["Scorecard"]] = relationship(
        "Scorecard",
        back_populates="application",
        cascade="all, delete-orphan",
    )
    code_tests: Mapped[list["CodeTest"]] = relationship(
        "CodeTest",
        back_populates="application",
        cascade="all, delete-orphan",
    )
    portal_tokens: Mapped[list["CandidatePortalToken"]] = relationship(
        "CandidatePortalToken",
        back_populates="application",
        cascade="all, delete-orphan",
    )


class Interview(Base):
    """AI screener session or scheduled human panel interview record."""

    __tablename__ = "interviews"
    __table_args__ = (
        CheckConstraint(
            "interview_type IN ('ai_screener', 'human_panel')",
            name="ck_interviews_interview_type",
        ),
        CheckConstraint(
            "status IN ('planned', 'invited', 'in_progress', 'completed', "
            "'human_requested', 'scheduled', 'rescheduled', 'cancelled', 'expired')",
            name="ck_interviews_status",
        ),
        Index(
            "ix_interviews_tenant_application_type",
            "tenant_id",
            "application_id",
            "interview_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="CASCADE"),
        nullable=False,
    )
    interview_type: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        default="planned",
        server_default="planned",
        nullable=False,
    )
    question_plan: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    question_plan_approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    transcript: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    current_question_index: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    followups_used_current: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    human_fallback_requested: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    guardrail_events: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    interviewer_employee_ids: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    proposed_slots: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    scheduled_start_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    scheduled_end_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    timezone: Mapped[str] = mapped_column(
        String(64),
        default="Asia/Karachi",
        server_default="Asia/Karachi",
        nullable=False,
    )
    calendar_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    meeting_link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reminder_24h_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    reminder_1h_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    application: Mapped["Application"] = relationship("Application", back_populates="interviews")
    scorecards: Mapped[list["Scorecard"]] = relationship(
        "Scorecard",
        back_populates="interview",
    )
    checkpoints: Mapped[list["InterviewCheckpoint"]] = relationship(
        "InterviewCheckpoint",
        back_populates="interview",
        cascade="all, delete-orphan",
    )


class Scorecard(Base):
    """Non-deletable AI screener or human rubric scorecard with quote verification state."""

    __tablename__ = "scorecards"
    __table_args__ = (
        CheckConstraint(
            "evaluator_type IN ('ai_screener', 'human')",
            name="ck_scorecards_evaluator_type",
        ),
        CheckConstraint(
            "overall_score >= 0 AND overall_score <= 100",
            name="ck_scorecards_overall_score",
        ),
        CheckConstraint(
            "advisory_recommendation IN ('strong_yes', 'yes', 'maybe', 'no')",
            name="ck_scorecards_advisory_recommendation",
        ),
        Index("ix_scorecards_tenant_application", "tenant_id", "application_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="CASCADE"),
        nullable=False,
    )
    interview_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("interviews.id", ondelete="SET NULL"),
        nullable=True,
    )
    evaluator_type: Mapped[str] = mapped_column(String(24), nullable=False)
    evaluator_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    criteria_scores: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    overall_score: Mapped[Decimal] = mapped_column(Numeric(precision=5, scale=2), nullable=False)
    advisory_recommendation: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    verification_attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    needs_human_review: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    guardrail_flags: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    redacted_profile_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    application: Mapped["Application"] = relationship("Application", back_populates="scorecards")
    interview: Mapped["Interview | None"] = relationship("Interview", back_populates="scorecards")


class CodeTest(Base):
    """Sandboxed candidate coding assessment with server-only hidden test results."""

    __tablename__ = "code_tests"
    __table_args__ = (
        CheckConstraint(
            "difficulty IN ('easy', 'medium', 'hard')",
            name="ck_code_tests_difficulty",
        ),
        CheckConstraint(
            "language IN ('python', 'javascript')",
            name="ck_code_tests_language",
        ),
        CheckConstraint(
            "status IN ('invited', 'in_progress', 'submitted', "
            "'scored', 'infrastructure_error', 'expired')",
            name="ck_code_tests_status",
        ),
        CheckConstraint(
            "correctness_score IS NULL OR (correctness_score >= 0 AND correctness_score <= 100)",
            name="ck_code_tests_correctness_score",
        ),
        CheckConstraint(
            "speed_score IS NULL OR (speed_score >= 0 AND speed_score <= 100)",
            name="ck_code_tests_speed_score",
        ),
        CheckConstraint(
            "overall_score IS NULL OR (overall_score >= 0 AND overall_score <= 100)",
            name="ck_code_tests_overall_score",
        ),
        CheckConstraint(
            "sandbox_provider IN ('fake', 'e2b', 'docker_gvisor')",
            name="ck_code_tests_sandbox_provider",
        ),
        Index("ix_code_tests_tenant_application", "tenant_id", "application_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_key: Mapped[str] = mapped_column(String(64), nullable=False)
    task_variant: Mapped[str] = mapped_column(
        String(32),
        default="v1",
        server_default="v1",
        nullable=False,
    )
    difficulty: Mapped[str] = mapped_column(String(16), nullable=False)
    language: Mapped[str] = mapped_column(
        String(24),
        default="python",
        server_default="python",
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default="invited",
        server_default="invited",
        nullable=False,
    )
    submitted_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    visible_results: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    hidden_results: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    correctness_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    speed_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    overall_score: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=5, scale=2),
        nullable=True,
    )
    execution_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sandbox_provider: Mapped[str] = mapped_column(
        String(24),
        default="fake",
        server_default="fake",
        nullable=False,
    )
    advisory_telemetry: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default=text("1"),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    application: Mapped["Application"] = relationship("Application", back_populates="code_tests")


class IngestionFailure(Base):
    """Per-file failure queue for bulk CV upload, malware scan, OCR, extraction, and dedup."""

    __tablename__ = "ingestion_failures"
    __table_args__ = (
        CheckConstraint(
            "failure_stage IN ('validation', 'malware', 'parse', 'ocr', 'extract', 'dedup')",
            name="ck_ingestion_failures_failure_stage",
        ),
        CheckConstraint(
            "status IN ('open', 'retried', 'resolved_manual', 'discarded')",
            name="ck_ingestion_failures_status",
        ),
        Index(
            "ix_ingestion_failures_tenant_batch_status",
            "tenant_id",
            "batch_id",
            "status",
        ),
        Index(
            "ix_ingestion_failures_tenant_job_status",
            "tenant_id",
            "job_id",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    cv_storage_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cv_file_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    failure_stage: Mapped[str] = mapped_column(String(32), nullable=False)
    error_code: Mapped[str] = mapped_column(String(64), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        default="open",
        server_default="open",
        nullable=False,
    )
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_application_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    job: Mapped["Job"] = relationship("Job", back_populates="ingestion_failures")


class CandidatePortalToken(Base):
    """Non-deletable dual invite + mobile-resume session token record (SHA-256 hashes only)."""

    __tablename__ = "candidate_portal_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_candidate_portal_tokens_token_hash"),
        UniqueConstraint(
            "session_token_hash",
            name="uq_candidate_portal_tokens_session_token_hash",
        ),
        CheckConstraint(
            "scope IN ('screening', 'code_test', 'schedule', 'offer')",
            name="ck_candidate_portal_tokens_scope",
        ),
        CheckConstraint(
            "session_token_hash IS NULL OR session_expires_at IS NOT NULL",
            name="ck_candidate_portal_tokens_session_expiry",
        ),
        Index(
            "ix_candidate_portal_tokens_tenant_app_scope",
            "tenant_id",
            "application_id",
            "scope",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope: Mapped[str] = mapped_column(String(24), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    single_use: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        nullable=False,
    )
    first_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    session_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    application: Mapped["Application"] = relationship("Application", back_populates="portal_tokens")


class CandidateMergeSuggestion(Base):
    """Non-deletable fuzzy duplicate candidate merge proposal for HR review."""

    __tablename__ = "candidate_merge_suggestions"
    __table_args__ = (
        CheckConstraint(
            "source_candidate_id <> target_candidate_id",
            name="ck_candidate_merge_suggestions_distinct",
        ),
        CheckConstraint(
            "similarity_score >= 0 AND similarity_score <= 1",
            name="ck_candidate_merge_suggestions_similarity",
        ),
        CheckConstraint(
            "status IN ('pending', 'merged', 'dismissed')",
            name="ck_candidate_merge_suggestions_status",
        ),
        UniqueConstraint(
            "tenant_id",
            "source_candidate_id",
            "target_candidate_id",
            name="uq_candidate_merge_suggestions_pair",
        ),
        Index("ix_candidate_merge_suggestions_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidates.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidates.id", ondelete="CASCADE"),
        nullable=False,
    )
    match_reasons: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    similarity_score: Mapped[Decimal] = mapped_column(
        Numeric(precision=4, scale=3),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        default="pending",
        server_default="pending",
        nullable=False,
    )
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class InterviewCheckpoint(Base):
    """LangGraph-compatible persistent checkpoint row for AI interview reconnect/resume."""

    __tablename__ = "interview_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "thread_id",
            "checkpoint_ns",
            "checkpoint_id",
            name="uq_interview_checkpoints_thread_ns_id",
        ),
        Index("ix_interview_checkpoints_tenant_interview", "tenant_id", "interview_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("interviews.id", ondelete="CASCADE"),
        nullable=False,
    )
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False)
    checkpoint_ns: Mapped[str] = mapped_column(
        String(128),
        default="",
        server_default="",
        nullable=False,
    )
    checkpoint_id: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_checkpoint_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    state_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    )
    metadata_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )

    interview: Mapped["Interview"] = relationship("Interview", back_populates="checkpoints")
