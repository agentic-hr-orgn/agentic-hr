"""
Pydantic v2 Schemas for Stage 8 Jobs CRUD, Rubric Builder, Job Poster Copy,
Governance Publish Requests, Manual Posting Completion & Public Tracking Attribution.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.services.discrimination_checker import DiscriminationWarning
from app.services.job_poster_agent import JobPosterCopyDraft

EmploymentTypeLiteral = Literal["full_time", "part_time", "contract", "internship"]
CodeTestDifficultyLiteral = Literal["easy", "medium", "hard"]
JobStatusLiteral = Literal["draft", "pending_approval", "open", "closed"]
PostingChannelLiteral = Literal["linkedin", "rozee", "social", "fake"]
PostingModeLiteral = Literal["api", "manual_required"]
PostingStatusLiteral = Literal[
    "draft",
    "pending_approval",
    "published",
    "manual_pending",
    "closed",
    "failed",
]

RUBRIC_KEY_PATTERN = r"^[a-z][a-z0-9_]{1,47}$"

DEFAULT_RUBRIC_CRITERIA: tuple[dict[str, Any], ...] = (
    {
        "key": "skills",
        "label": "Technical & Role Skills",
        "description": "Depth and relevance of core technical and functional skills.",
        "weight": 40,
    },
    {
        "key": "experience",
        "label": "Relevant Experience",
        "description": "Track record in comparable roles, scope, and responsibilities.",
        "weight": 25,
    },
    {
        "key": "communication",
        "label": "Communication",
        "description": "Clarity, structure, and collaboration in written and verbal responses.",
        "weight": 15,
    },
    {
        "key": "problem_solving",
        "label": "Problem Solving",
        "description": "Analytical reasoning, trade-off judgment, and practical execution.",
        "weight": 20,
    },
)


class RubricCriterion(BaseModel):
    """Single weighted criterion inside a job requisition's scoring rubric."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=RUBRIC_KEY_PATTERN)
    label: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    weight: StrictInt = Field(..., ge=1, le=100)


def validate_rubric_criteria(criteria: list[RubricCriterion]) -> list[RubricCriterion]:
    """
    Validates rubric criteria deterministically:
    - 1..12 criteria
    - Unique lowercase keys matching `^[a-z][a-z0-9_]{1,47}$`
    - Integer weights in `1..100`
    - Exact sum MUST equal `100`
    """
    if not (1 <= len(criteria) <= 12):
        raise ValueError("RUBRIC_WEIGHTS_INVALID: Rubric must contain between 1 and 12 criteria.")

    seen_keys: set[str] = set()
    total_weight = 0
    for item in criteria:
        if item.key in seen_keys:
            raise ValueError(
                f"RUBRIC_WEIGHTS_INVALID: Duplicate rubric criterion key '{item.key}'."
            )
        seen_keys.add(item.key)
        total_weight += int(item.weight)

    if total_weight != 100:
        raise ValueError(
            f"RUBRIC_WEIGHTS_INVALID: Rubric criterion weights must sum to exactly 100 "
            f"(got {total_weight})."
        )
    return criteria


class JobCreateRequest(BaseModel):
    """Request payload for creating a draft job requisition."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=2, max_length=200)
    description: str = Field(..., min_length=10, max_length=20000)
    department_id: UUID | None = None
    hiring_manager_id: UUID | None = None
    location: str | None = Field(default=None, max_length=160)
    employment_type: EmploymentTypeLiteral = "full_time"
    min_experience_years: float = Field(default=0.0, ge=0.0, le=50.0)
    max_experience_years: float | None = Field(default=None, ge=0.0, le=50.0)
    required_skills: list[str] = Field(default_factory=list, max_length=50)
    rubric_criteria: list[RubricCriterion] | None = None
    requires_code_test: bool = False
    code_test_difficulty: CodeTestDifficultyLiteral = "medium"

    @field_validator("rubric_criteria")
    @classmethod
    def _validate_rubric(
        cls,
        value: list[RubricCriterion] | None,
    ) -> list[RubricCriterion] | None:
        if value is None:
            return None
        return validate_rubric_criteria(value)

    @model_validator(mode="after")
    def _validate_experience_range(self) -> JobCreateRequest:
        if (
            self.max_experience_years is not None
            and self.max_experience_years < self.min_experience_years
        ):
            raise ValueError(
                "max_experience_years must be greater than or equal to min_experience_years."
            )
        return self


class JobUpdateRequest(BaseModel):
    """Partial update payload for editable (`draft` / `open`) job requisitions."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=20000)
    department_id: UUID | None = None
    hiring_manager_id: UUID | None = None
    location: str | None = Field(default=None, max_length=160)
    employment_type: EmploymentTypeLiteral | None = None
    min_experience_years: float | None = Field(default=None, ge=0.0, le=50.0)
    max_experience_years: float | None = Field(default=None, ge=0.0, le=50.0)
    required_skills: list[str] | None = Field(default=None, max_length=50)
    rubric_criteria: list[RubricCriterion] | None = None
    requires_code_test: bool | None = None
    code_test_difficulty: CodeTestDifficultyLiteral | None = None

    @field_validator("rubric_criteria")
    @classmethod
    def _validate_rubric(
        cls,
        value: list[RubricCriterion] | None,
    ) -> list[RubricCriterion] | None:
        if value is None:
            return None
        return validate_rubric_criteria(value)


class JobPostingResponse(BaseModel):
    """Channel-specific job posting summary including tracking URL & manual fallback metadata."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    job_id: UUID
    channel: PostingChannelLiteral
    posting_mode: PostingModeLiteral
    status: PostingStatusLiteral
    tracking_code: str
    tracking_url: str
    external_post_id: str | None = None
    external_post_url: str | None = None
    generated_copy: dict[str, Any] = Field(default_factory=dict)
    copy_ready_text: str = ""
    manual_checklist: list[str] = Field(default_factory=list)
    error_detail: str | None = None
    approval_id: UUID | None = None
    posted_at: datetime | None = None
    posted_by: UUID | None = None
    created_at: datetime
    updated_at: datetime


class JobResponse(BaseModel):
    """Full tenant-scoped job requisition response with rubric, warnings, and postings."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    tenant_id: UUID
    department_id: UUID | None = None
    hiring_manager_id: UUID | None = None
    title: str
    description: str
    location: str | None = None
    employment_type: EmploymentTypeLiteral
    min_experience_years: float
    max_experience_years: float | None = None
    required_skills: list[str] = Field(default_factory=list)
    rubric_criteria: list[RubricCriterion] = Field(default_factory=list)
    requires_code_test: bool
    code_test_difficulty: CodeTestDifficultyLiteral
    discrimination_warnings: list[DiscriminationWarning] = Field(default_factory=list)
    discrimination_acknowledged_by: UUID | None = None
    discrimination_acknowledged_at: datetime | None = None
    status: JobStatusLiteral
    closed_at: datetime | None = None
    created_by: UUID | None = None
    application_count: int = 0
    postings: list[JobPostingResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class JobListResponse(BaseModel):
    """Paginated list envelope for tenant job requisitions."""

    model_config = ConfigDict(extra="forbid")

    items: list[JobResponse]
    total: int
    limit: int
    offset: int


class JobGenerateCopyResponse(BaseModel):
    """Response returned by `POST /api/v1/jobs/{job_id}/generate-copy`."""

    model_config = ConfigDict(extra="forbid")

    job: JobResponse
    generated_copy: JobPosterCopyDraft
    discrimination_warnings: list[DiscriminationWarning] = Field(default_factory=list)
    model_id: str
    provider: str
    route: str


class JobAcknowledgeWarningsRequest(BaseModel):
    """Optional note recorded when HR acknowledges discrimination-wording warnings."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=500)


class JobPublishRequest(BaseModel):
    """Request payload submitting a draft job requisition for `job.publish` approval."""

    model_config = ConfigDict(extra="forbid")

    channels: list[PostingChannelLiteral] = Field(..., min_length=1, max_length=4)
    approver_role: Literal["owner", "hr_head"] = "owner"
    force_manual: bool = False


class JobPublishResponse(BaseModel):
    """Response returned when submitting a job requisition for `job.publish` approval."""

    model_config = ConfigDict(extra="forbid")

    job: JobResponse
    approval_id: UUID
    approval_status: str


class MarkPostingManuallyPostedRequest(BaseModel):
    """Payload recorded when HR confirms a `manual_pending` posting is live."""

    model_config = ConfigDict(extra="forbid")

    external_post_id: str | None = Field(default=None, max_length=255)
    external_post_url: str | None = Field(default=None, max_length=1000)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("external_post_url")
    @classmethod
    def _validate_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            raise ValueError("external_post_url must be a valid http or https URL with a hostname.")
        return cleaned


class PublicTrackedJobResponse(BaseModel):
    """
    Strictly minimized public response for unauthenticated tracking links.
    Excludes tenant_id, rubric_criteria, discrimination_warnings, and hiring-manager PII.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    posting_id: UUID
    tracking_code: str
    channel: PostingChannelLiteral
    company_name: str
    title: str
    description: str
    location: str | None = None
    employment_type: EmploymentTypeLiteral
    min_experience_years: float
    max_experience_years: float | None = None
    required_skills: list[str]
    requires_code_test: bool


# -------------------------------------------------------------------------
# Stage 8 Prompt 8.3: Bulk CV Intake, Batch Progress, Failure Queue & Dedup
# -------------------------------------------------------------------------
CVFailureStageLiteral = Literal["validation", "malware", "parse", "ocr", "extract", "dedup"]
CVFailureStatusLiteral = Literal["open", "retried", "resolved_manual", "discarded"]
CVBatchStatusLiteral = Literal["running", "completed", "completed_with_errors"]
MergeSuggestionStatusLiteral = Literal["pending", "merged", "dismissed"]
MergeDecisionLiteral = Literal["merged", "dismissed"]
CVLanguageLiteral = Literal["en", "ur", "mixed"]


class CVUploadFileStatus(BaseModel):
    """Per-file intake outcome reported immediately by `POST /jobs/{job_id}/cvs/upload`."""

    model_config = ConfigDict(extra="forbid")

    filename: str
    status: Literal["queued", "skipped_exact_duplicate", "failed"]
    sha256_hex: str | None = None
    size_bytes: StrictInt | None = None
    mime_type: str | None = None
    failure_stage: CVFailureStageLiteral | None = None
    error_code: str | None = None
    error_message: str | None = None
    failure_id: UUID | None = None


class CVBatchUploadResponse(BaseModel):
    """Response returned by `POST /api/v1/jobs/{job_id}/cvs/upload` (`202 Accepted`)."""

    model_config = ConfigDict(extra="forbid")

    batch_id: UUID
    job_id: UUID
    uploaded: StrictInt
    queued: StrictInt
    skipped_exact_duplicates: StrictInt
    immediate_failures: StrictInt
    dispatch_mode: Literal["inline", "temporal", "none"]
    workflow_id: str | None = None
    items: list[CVUploadFileStatus] = Field(default_factory=list)


class CVBatchFileEvent(BaseModel):
    """Compact per-file event emitted inside batch progress snapshots & SSE frames."""

    model_config = ConfigDict(extra="forbid")

    filename: str
    status: str
    application_id: str | None = None
    error_code: str | None = None
    timestamp: str


class CVBatchProgressResponse(BaseModel):
    """Progress snapshot returned by `GET /cv-batches/{batch_id}` and SSE events."""

    model_config = ConfigDict(extra="forbid")

    batch_id: UUID
    job_id: UUID
    uploaded: StrictInt
    skipped_exact_duplicates: StrictInt
    queued: StrictInt
    processed: StrictInt
    parsed: StrictInt
    needs_review: StrictInt
    failed: StrictInt
    status: CVBatchStatusLiteral
    total_tokens: StrictInt = 0
    estimated_cost_usd: float = 0.0
    started_at: str
    completed_at: str | None = None
    events: list[CVBatchFileEvent] = Field(default_factory=list)


class CandidateSummaryResponse(BaseModel):
    """Minimized candidate summary (strictly ZERO CNIC and ZERO photo fields)."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    full_name: str
    email: str | None = None
    phone_e164: str | None = None
    location: str | None = None
    skills: list[str] = Field(default_factory=list)
    education: list[dict[str, Any]] = Field(default_factory=list)
    experience: list[dict[str, Any]] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    total_experience_years: float | None = None
    extraction_confidence: dict[str, Any] = Field(default_factory=dict)
    is_merged: bool = False
    merged_into_candidate_id: UUID | None = None


class ApplicationIntakeResponse(BaseModel):
    """Application intake record joined with minimized candidate profile."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    job_id: UUID
    candidate_id: UUID
    source_posting_id: UUID | None = None
    source_channel: str | None = None
    status: str
    cv_filename: str | None = None
    cv_mime_type: str | None = None
    cv_size_bytes: StrictInt | None = None
    cv_file_sha256: str | None = None
    cv_language: str | None = None
    quick_match_score: float | None = None
    status_updated_at: datetime
    created_at: datetime
    candidate: CandidateSummaryResponse


class ApplicationIntakeListResponse(BaseModel):
    """Paginated applications list for a job requisition."""

    model_config = ConfigDict(extra="forbid")

    items: list[ApplicationIntakeResponse]
    total: StrictInt
    limit: StrictInt
    offset: StrictInt


class IngestionFailureResponse(BaseModel):
    """Single row from `public.ingestion_failures`."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    batch_id: UUID
    job_id: UUID
    filename: str
    cv_storage_key: str | None = None
    cv_file_sha256: str | None = None
    mime_type: str | None = None
    size_bytes: StrictInt | None = None
    failure_stage: CVFailureStageLiteral
    error_code: str
    error_message: str
    status: CVFailureStatusLiteral
    resolved_by: UUID | None = None
    resolved_at: datetime | None = None
    created_application_id: UUID | None = None
    created_at: datetime
    updated_at: datetime


class IngestionFailureListResponse(BaseModel):
    """Paginated failure queue list with open/resolved aggregate counts."""

    model_config = ConfigDict(extra="forbid")

    items: list[IngestionFailureResponse]
    total: StrictInt
    open_count: StrictInt
    retried_count: StrictInt
    resolved_manual_count: StrictInt
    discarded_count: StrictInt
    limit: StrictInt
    offset: StrictInt


class IngestionFailureRetryResponse(BaseModel):
    """Result returned by `POST /ingestion-failures/{failure_id}/retry`."""

    model_config = ConfigDict(extra="forbid")

    failure: IngestionFailureResponse
    succeeded: bool
    application_id: UUID | None = None
    application_status: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class ManualCandidateEntryRequest(BaseModel):
    """Validated manual entry resolving an open ingestion failure."""

    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(..., min_length=2, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    phone: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=200)
    skills: list[str] = Field(default_factory=list, max_length=50)
    education: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    total_experience_years: float | None = Field(default=None, ge=0.0, le=60.0)


class ManualCandidateEntryResponse(BaseModel):
    """Response returned when HR resolves a failure via manual candidate entry."""

    model_config = ConfigDict(extra="forbid")

    failure: IngestionFailureResponse
    application: ApplicationIntakeResponse


class CandidateMergeSuggestionResponse(BaseModel):
    """Non-destructive duplicate candidate merge suggestion for HR review."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    source_candidate_id: UUID
    target_candidate_id: UUID
    source_candidate_name: str
    target_candidate_name: str
    source_candidate_email: str | None = None
    target_candidate_email: str | None = None
    match_reasons: list[str] = Field(default_factory=list)
    similarity_score: float
    status: MergeSuggestionStatusLiteral
    decided_by: UUID | None = None
    decided_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CandidateMergeSuggestionListResponse(BaseModel):
    """List of candidate merge suggestions scoped to a job requisition."""

    model_config = ConfigDict(extra="forbid")

    items: list[CandidateMergeSuggestionResponse]
    total: StrictInt


class MergeSuggestionDecisionRequest(BaseModel):
    """HR decision payload for resolving a pending candidate merge suggestion."""

    model_config = ConfigDict(extra="forbid")

    decision: MergeDecisionLiteral


# -------------------------------------------------------------------------
# Stage 8 Prompt 8.4: HR Screener Agent, Portal Sessions & Scorecards
# -------------------------------------------------------------------------
InterviewStatusLiteral = Literal[
    "planned",
    "invited",
    "in_progress",
    "completed",
    "human_requested",
    "scheduled",
    "rescheduled",
    "cancelled",
    "expired",
]
AdvisoryRecommendationLiteral = Literal["strong_yes", "yes", "maybe", "no"]


class ScreeningQuestionDTO(BaseModel):
    """Single rubric-mapped interview screening question."""

    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(..., pattern=r"^q(?:[1-9]|10)$")
    criterion_key: str = Field(..., min_length=1, max_length=48)
    question_text: str = Field(..., min_length=10, max_length=600)
    intent: str = Field(..., min_length=5, max_length=300)
    probing_hints: list[str] = Field(default_factory=list, max_length=4)


class ScreeningPlanGenerateRequest(BaseModel):
    """HR request to generate or fetch the AI screener question plan."""

    model_config = ConfigDict(extra="forbid")

    regenerate: bool = False


class ScreeningPlanUpdateRequest(BaseModel):
    """HR edit/approval request for the 8..10 question screening plan."""

    model_config = ConfigDict(extra="forbid")

    questions: list[ScreeningQuestionDTO] = Field(..., min_length=8, max_length=10)
    approve: bool = True


class ScreeningPlanResponse(BaseModel):
    """HR view of a job application's AI screener question plan."""

    model_config = ConfigDict(extra="forbid")

    interview_id: UUID
    application_id: UUID
    status: InterviewStatusLiteral
    question_plan: list[ScreeningQuestionDTO]
    question_plan_approved_by: UUID | None = None
    updated_at: datetime


class ScreeningInviteRequest(BaseModel):
    """HR request to invite a candidate to the AI-assisted initial screening."""

    model_config = ConfigDict(extra="forbid")

    resend: bool = False
    send_email: bool = True
    ttl_hours: StrictInt | None = Field(default=None, ge=1, le=336)


class ScreeningInviteResponse(BaseModel):
    """HR response after minting a single-use 72h screening invitation link."""

    model_config = ConfigDict(extra="forbid")

    interview_id: UUID
    application_id: UUID
    application_status: str
    interview_status: InterviewStatusLiteral
    portal_url: str
    expires_at: datetime
    expires_hours: StrictInt
    email_dispatched: bool
    email_skip_reason: str | None = None
    question_count: StrictInt


class ScorecardCriterionResponse(BaseModel):
    """Per-criterion scorecard breakdown with highlighted verbatim evidence quotes."""

    model_config = ConfigDict(extra="forbid")

    criterion_key: str
    label: str
    weight: StrictInt
    score: float
    weighted_points: float
    reason: str
    evidence_quotes: list[str] = Field(default_factory=list)


class ScorecardResponse(BaseModel):
    """HR-only AI screener or human rubric scorecard."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    application_id: UUID
    interview_id: UUID | None = None
    evaluator_type: Literal["ai_screener", "human"]
    evaluator_user_id: UUID | None = None
    criteria_scores: list[ScorecardCriterionResponse] = Field(default_factory=list)
    overall_score: float
    advisory_recommendation: AdvisoryRecommendationLiteral
    advisory_banner: str
    evidence_verified: bool
    verification_attempts: StrictInt
    needs_human_review: bool
    guardrail_flags: list[str] = Field(default_factory=list)
    redacted_profile_hash: str | None = None
    created_at: datetime
    updated_at: datetime


class InterviewDetailResponse(BaseModel):
    """HR-only view of an AI screener interview record."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    application_id: UUID
    interview_type: Literal["ai_screener", "human_panel"]
    status: InterviewStatusLiteral
    question_plan: list[dict[str, Any]] = Field(default_factory=list)
    question_plan_approved_by: UUID | None = None
    transcript: list[dict[str, Any]] = Field(default_factory=list)
    current_question_index: StrictInt
    followups_used_current: StrictInt
    started_at: datetime | None = None
    completed_at: datetime | None = None
    expires_at: datetime | None = None
    human_fallback_requested: bool
    guardrail_events: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ApplicationScreeningDetailResponse(BaseModel):
    """Complete HR-only screening detail response for an application."""

    model_config = ConfigDict(extra="forbid")

    application_id: UUID
    application_status: str
    screener_score: float | None = None
    interview: InterviewDetailResponse | None = None
    scorecards: list[ScorecardResponse] = Field(default_factory=list)


# Public Zero-Trust Candidate Portal DTOs (strictly ZERO PII / ZERO internal scores)
class PublicScreeningLandingResponse(BaseModel):
    """Pre-consent public screening landing payload (zero PII, zero interview questions)."""

    model_config = ConfigDict(extra="forbid")

    company_name: str
    role_title: str
    ai_disclosure: str
    consent_version: str
    consent_text: str
    retention_days: StrictInt
    estimated_minutes: StrictInt
    question_count: StrictInt
    expires_at: datetime
    human_interview_option_available: bool = True


class PublicScreeningStartRequest(BaseModel):
    """Candidate consent acceptance payload to redeem a single-use invite token."""

    model_config = ConfigDict(extra="forbid")

    consent_accepted: bool
    consent_version: str = Field(..., min_length=1, max_length=32)


class PublicScreeningMessageItem(BaseModel):
    """Single candidate-visible transcript message (never includes scores or guardrail flags)."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["assistant", "candidate"]
    content: str
    message_type: str | None = None
    timestamp: str | None = None


class PublicScreeningQuestionView(BaseModel):
    """Candidate-visible active screening question."""

    model_config = ConfigDict(extra="forbid")

    question_id: str
    index: StrictInt
    total: StrictInt
    question_text: str


class PublicScreeningSessionResponse(BaseModel):
    """Candidate-visible active/resumed screening session snapshot (zero scores/rubrics)."""

    model_config = ConfigDict(extra="forbid")

    session_token: str | None = None
    status: InterviewStatusLiteral
    role_title: str
    company_name: str
    current_question: PublicScreeningQuestionView | None = None
    current_question_index: StrictInt
    total_questions: StrictInt
    followups_used_current: StrictInt
    max_followups_per_question: StrictInt
    remaining_seconds: StrictInt
    messages: list[PublicScreeningMessageItem] = Field(default_factory=list)
    checkpoint_id: str | None = None
    completed: bool = False
    completion_message: str | None = None


class PublicScreeningAnswerRequest(BaseModel):
    """Candidate answer submission payload."""

    model_config = ConfigDict(extra="forbid")

    answer_text: str = Field(..., min_length=1, max_length=4000)


class PublicScreeningAnswerResponse(BaseModel):
    """Candidate-visible response after submitting a screening answer (zero scores)."""

    model_config = ConfigDict(extra="forbid")

    status: InterviewStatusLiteral
    assistant_reply: str
    current_question: PublicScreeningQuestionView | None = None
    current_question_index: StrictInt
    total_questions: StrictInt
    followups_used_current: StrictInt
    max_followups_per_question: StrictInt
    remaining_seconds: StrictInt
    checkpoint_id: str | None = None
    completed: bool = False
    completion_message: str | None = None


class PublicRequestHumanRequest(BaseModel):
    """Optional candidate note when requesting a human interviewer."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=500)


class PublicWithdrawRequest(BaseModel):
    """Optional candidate reason when withdrawing from screening."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


class PublicPortalActionResponse(BaseModel):
    """Confirmation returned for human-fallback request or candidate withdrawal."""

    model_config = ConfigDict(extra="forbid")

    status: str
    message: str


# ---------------------------------------------------------------------------
# Stage 8 Prompt 8.5: Enterprise Code Tester & Zero-Trust Code Portal DTOs
# ---------------------------------------------------------------------------
CodeTestLanguageLiteral = Literal["python", "javascript"]
CodeTestCategoryLiteral = Literal["string", "array", "algorithm"]
CodeTestStatusLiteral = Literal[
    "invited",
    "in_progress",
    "submitted",
    "scored",
    "infrastructure_error",
    "expired",
]
CodeTestSandboxProviderLiteral = Literal["fake", "e2b", "docker_gvisor"]
CodeTestTelemetryEventLiteral = Literal["tab_switch", "paste"]


class CodeTestInviteRequest(BaseModel):
    """HR request to invite a candidate to a sandboxed coding assessment."""

    model_config = ConfigDict(extra="forbid")

    difficulty: CodeTestDifficultyLiteral | None = None
    task_key: str | None = Field(default=None, min_length=1, max_length=64)
    task_variant: str | None = Field(default=None, min_length=1, max_length=32)
    language: CodeTestLanguageLiteral = "python"
    resend: bool = False
    send_email: bool = True
    ttl_hours: StrictInt | None = Field(default=None, ge=1, le=336)


class CodeTestInviteResponse(BaseModel):
    """HR response after minting a single-use coding assessment invitation link."""

    model_config = ConfigDict(extra="forbid")

    code_test_id: UUID
    application_id: UUID
    application_status: str
    code_test_status: CodeTestStatusLiteral
    task_key: str
    task_variant: str
    difficulty: CodeTestDifficultyLiteral
    language: CodeTestLanguageLiteral
    portal_url: str
    expires_at: datetime
    expires_hours: StrictInt
    duration_minutes: StrictInt
    email_dispatched: bool
    email_skip_reason: str | None = None


class CodeTestRetryRequest(BaseModel):
    """HR action to reopen or re-run an infrastructure-errored or expired code test."""

    model_config = ConfigDict(extra="forbid")

    reset_session: bool = False
    extend_minutes: StrictInt = Field(default=30, ge=10, le=180)


class CodeTestCaseResultDTO(BaseModel):
    """HR-only per-test-case sandbox execution result."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    passed: bool
    status: str
    execution_ms: StrictInt
    stdout: str = ""
    stderr: str = ""
    error_message: str | None = None


class CodeTestDetailResponse(BaseModel):
    """Complete HR-only coding assessment record including hidden results and 80/20 scores."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    application_id: UUID
    task_key: str
    task_variant: str
    difficulty: CodeTestDifficultyLiteral
    language: CodeTestLanguageLiteral
    status: CodeTestStatusLiteral
    submitted_code: str | None = None
    visible_results: list[CodeTestCaseResultDTO] = Field(default_factory=list)
    hidden_results: list[CodeTestCaseResultDTO] = Field(default_factory=list)
    correctness_score: float | None = None
    speed_score: float | None = None
    overall_score: float | None = None
    execution_ms: StrictInt | None = None
    sandbox_provider: CodeTestSandboxProviderLiteral
    advisory_telemetry: dict[str, Any] = Field(default_factory=dict)
    attempt_number: StrictInt
    started_at: datetime | None = None
    submitted_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ApplicationCodeTestDetailResponse(BaseModel):
    """HR-only view of all coding assessments linked to an application."""

    model_config = ConfigDict(extra="forbid")

    application_id: UUID
    application_status: str
    code_test_score: float | None = None
    latest_code_test: CodeTestDetailResponse | None = None
    code_tests: list[CodeTestDetailResponse] = Field(default_factory=list)


class CodeTaskCatalogItemResponse(BaseModel):
    """HR/Manager read-only metadata describing a curated coding task."""

    model_config = ConfigDict(extra="forbid")

    task_key: str
    category: CodeTestCategoryLiteral
    title: str
    difficulty: CodeTestDifficultyLiteral
    languages: list[CodeTestLanguageLiteral]
    function_name: str
    variant_keys: list[str]
    visible_test_count: StrictInt
    hidden_test_count: StrictInt
    time_limit_ms: StrictInt
    memory_limit_mb: StrictInt


class CodeTaskCatalogResponse(BaseModel):
    """HR/Manager catalog listing of all available coding tasks."""

    model_config = ConfigDict(extra="forbid")

    tasks: list[CodeTaskCatalogItemResponse]


# Public Zero-Trust Code Test Portal DTOs (STRICTLY ZERO hidden tests, ZERO scores, ZERO PII)
class PublicCodeTestCaseDTO(BaseModel):
    """Candidate-visible sample test case."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    input_args: list[Any]
    expected_output: Any
    description: str


class PublicCodeTestVisibleResultDTO(BaseModel):
    """Candidate-visible run result for sample tests only."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    passed: bool
    status: str
    execution_ms: StrictInt
    stdout: str = ""
    stderr: str = ""
    error_message: str | None = None


class PublicCodeTestLandingResponse(BaseModel):
    """Pre-start invite landing metadata (zero PII, zero starter code, zero hidden tests)."""

    model_config = ConfigDict(extra="forbid")

    company_name: str
    role_title: str
    difficulty: CodeTestDifficultyLiteral
    duration_minutes: StrictInt
    languages: list[CodeTestLanguageLiteral]
    expires_at: datetime
    instructions: str


class PublicCodeTestStartResponse(BaseModel):
    """Payload returned immediately after redeeming a single-use code-test invite."""

    model_config = ConfigDict(extra="forbid")

    session_token: str
    status: CodeTestStatusLiteral
    company_name: str
    role_title: str
    task_key: str
    task_variant: str
    title: str
    difficulty: CodeTestDifficultyLiteral
    statement: str
    prompt_note: str
    function_name: str
    languages: list[CodeTestLanguageLiteral]
    language: CodeTestLanguageLiteral
    starter_code: dict[str, str]
    visible_tests: list[PublicCodeTestCaseDTO]
    time_limit_ms: StrictInt
    memory_limit_mb: StrictInt
    remaining_seconds: StrictInt
    remaining_runs: StrictInt
    expires_at: datetime


class PublicCodeTestSessionResponse(BaseModel):
    """Resumed active code-test session state (zero hidden tests, zero scores)."""

    model_config = ConfigDict(extra="forbid")

    status: CodeTestStatusLiteral
    company_name: str
    role_title: str
    task_key: str
    task_variant: str
    title: str
    difficulty: CodeTestDifficultyLiteral
    statement: str
    prompt_note: str
    function_name: str
    languages: list[CodeTestLanguageLiteral]
    language: CodeTestLanguageLiteral
    starter_code: dict[str, str]
    visible_tests: list[PublicCodeTestCaseDTO]
    visible_results: list[PublicCodeTestVisibleResultDTO] = Field(default_factory=list)
    time_limit_ms: StrictInt
    memory_limit_mb: StrictInt
    remaining_seconds: StrictInt
    remaining_runs: StrictInt
    retry_allowed: bool = False
    expires_at: datetime | None = None


class PublicCodeTestRunRequest(BaseModel):
    """Candidate request to execute code against visible sample tests only."""

    model_config = ConfigDict(extra="forbid")

    language: CodeTestLanguageLiteral
    code: str = Field(..., min_length=1)


class PublicCodeTestRunResponse(BaseModel):
    """Candidate-safe visible test execution summary."""

    model_config = ConfigDict(extra="forbid")

    overall_status: str
    visible_results: list[PublicCodeTestVisibleResultDTO]
    visible_passed: StrictInt
    visible_total: StrictInt
    total_execution_ms: StrictInt
    output_truncated: bool = False
    remaining_runs: StrictInt
    remaining_seconds: StrictInt


class PublicCodeTestSubmitRequest(BaseModel):
    """Candidate final submission request."""

    model_config = ConfigDict(extra="forbid")

    language: CodeTestLanguageLiteral
    code: str = Field(..., min_length=1)


class PublicCodeTestSubmitResponse(BaseModel):
    """
    Candidate-safe final submit confirmation.
    STRICTLY excludes hidden test results, diffs, and numeric scores.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["scored", "infrastructure_error"]
    retry_allowed: bool
    message: str
    visible_passed: StrictInt
    visible_total: StrictInt


class PublicCodeTestTelemetryRequest(BaseModel):
    """Advisory-only candidate browser telemetry event (never penalizes score)."""

    model_config = ConfigDict(extra="forbid")

    event_type: CodeTestTelemetryEventLiteral
    char_count: StrictInt | None = Field(default=None, ge=0, le=100000)


class PublicCodeTestTelemetryResponse(BaseModel):
    """Confirmation that advisory telemetry was logged without affecting scores."""

    model_config = ConfigDict(extra="forbid")

    recorded: bool
    advisory_only: bool = True
    never_penalizes_score: bool = True
    tab_switch_count: StrictInt
    paste_count: StrictInt
