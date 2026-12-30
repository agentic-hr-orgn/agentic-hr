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
