"""
Pluggable Posting Channels & `manual_required` Fallback for Stage 8 Recruitment (ADR 019).

Supports:
- `FakeChannel`: deterministic offline API channel with a bounded per-tenant registry.
- `LinkedInChannel`: formats LinkedIn copy; falls back cleanly to `manual_required` when
  credentials are absent, `force_manual=True`, or `USE_FAKE_INTEGRATIONS=True`.
- `RozeeChannel`: formats Rozee.pk copy; falls back cleanly to `manual_required` when
  `ROZEE_API_KEY` is absent, `force_manual=True`, or `USE_FAKE_INTEGRATIONS=True`.
- `SocialChannel`: always `manual_required` with 280-char URL-protected social text.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.models.recruitment import Job, JobPosting

_MAX_FAKE_POSTINGS_PER_TENANT = 500
_FAKE_POSTING_REGISTRY: dict[str, OrderedDict[str, dict[str, Any]]] = {}

_LINKEDIN_CHECKLIST: tuple[str, ...] = (
    "Copy the formatted LinkedIn job post text below.",
    "Open your LinkedIn Company Page -> Jobs -> Post a job.",
    "Paste the content and verify the tracking URL is intact in the application link.",
    "Return here and click 'Mark as Posted' to record the live post.",
)

_ROZEE_CHECKLIST: tuple[str, ...] = (
    "Copy the formatted Rozee.pk job post text below.",
    "Log in to the Rozee.pk Employer Dashboard and create a new job listing.",
    "Paste the summary, requirements, and tracking URL for candidate attribution.",
    "Return here and click 'Mark as Posted' once published on Rozee.pk.",
)

_SOCIAL_CHECKLIST: tuple[str, ...] = (
    "Copy the 280-character social announcement below.",
    "Open your target social channel (X, WhatsApp Broadcast, or Facebook).",
    "Verify the tracking URL at the end of the post was not altered or stripped.",
    "Return here and click 'Mark as Posted' after sharing.",
)


class PostingPublishResult(BaseModel):
    """Structured outcome returned by `PostingChannel.publish()`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["published", "manual_pending", "failed"]
    posting_mode: Literal["api", "manual_required"]
    external_post_id: str | None = None
    tracking_url: str
    copy_ready_text: str
    manual_checklist: list[str] = Field(default_factory=list)
    error_detail: str | None = None


def build_tracking_url(tracking_code: str) -> str:
    """Builds the public tracking application URL using `FRONTEND_BASE_URL`."""
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/apply/{tracking_code}"


def format_social_copy_with_url(
    body_text: str,
    tracking_url: str,
    max_len: int = 280,
) -> str:
    """
    Combines social body copy with `tracking_url` within `max_len` characters.

    Always reserves `len(tracking_url) + 1` characters FIRST and truncates ONLY
    `body_text` with `"..."` when needed so `tracking_url` stays 100% intact.
    """
    clean_url = tracking_url.strip()
    clean_body = " ".join((body_text or "").split()).strip()
    if not clean_url:
        if len(clean_body) <= max_len:
            return clean_body
        return clean_body[: max(0, max_len - 3)].rstrip() + "..." if max_len > 3 else clean_body

    body_budget = max_len - len(clean_url) - 1
    if body_budget <= 0 or not clean_body:
        return clean_url

    if len(clean_body) > body_budget:
        if body_budget > 3:
            clean_body = clean_body[: body_budget - 3].rstrip() + "..."
        else:
            clean_body = clean_body[:body_budget]

    return f"{clean_body} {clean_url}"


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def format_posting_copy_text(
    *,
    channel: str,
    job: Job,
    generated_copy: dict[str, Any] | None,
    tracking_url: str,
) -> str:
    """Formats copy-ready text for a specific posting channel including `tracking_url`."""
    copy_data = generated_copy if isinstance(generated_copy, dict) else {}
    ch = channel.strip().lower()
    location = (job.location or "Pakistan / Hybrid").strip()
    skills = [str(s).strip() for s in (job.required_skills or []) if str(s).strip()]

    if ch == "social":
        short_post = str(copy_data.get("short_post") or "").strip()
        if not short_post:
            short_post = f"We are hiring: {job.title} ({location}). Apply online today!"
        return format_social_copy_with_url(short_post, tracking_url, max_len=280)

    if ch == "rozee":
        title = str(copy_data.get("title") or job.title).strip()
        loc_line = str(copy_data.get("location_line") or f"Location: {location}").strip()
        summary = str(copy_data.get("summary") or job.description).strip()
        requirements = _str_list(copy_data.get("requirements")) or skills
        lines = [title, loc_line, "", summary]
        if requirements:
            lines.append("")
            lines.append("Requirements:")
            lines.extend(f"- {req}" for req in requirements)
        lines.append("")
        lines.append(f"Apply here: {tracking_url}")
        return "\n".join(lines)

    # LinkedIn & Fake share structured professional layout
    headline = str(copy_data.get("headline") or f"Hiring: {job.title} ({location})").strip()
    body = str(copy_data.get("body") or job.description).strip()
    bullets = _str_list(copy_data.get("bullets")) or skills
    hashtags = _str_list(copy_data.get("hashtags"))
    lines = [headline, "", body]
    if bullets:
        lines.append("")
        lines.extend(f"• {bullet}" for bullet in bullets)
    lines.append("")
    lines.append(f"Apply now: {tracking_url}")
    if hashtags:
        lines.append("")
        lines.append(" ".join(hashtags))
    return "\n".join(lines)


def get_default_manual_checklist(channel: str) -> list[str]:
    """Returns the standard HR checklist for a manual-fallback posting channel."""
    ch = channel.strip().lower()
    if ch == "linkedin":
        return list(_LINKEDIN_CHECKLIST)
    if ch == "rozee":
        return list(_ROZEE_CHECKLIST)
    if ch == "social":
        return list(_SOCIAL_CHECKLIST)
    return []


def reset_fake_posting_registry() -> None:
    """Clears the in-memory `FakeChannel` registry for hermetic test runs."""
    _FAKE_POSTING_REGISTRY.clear()


def get_fake_postings_for_tenant(tenant_id: UUID | str) -> dict[str, dict[str, Any]]:
    """Returns a shallow snapshot of fake channel postings recorded for a tenant."""
    bucket = _FAKE_POSTING_REGISTRY.get(str(tenant_id))
    if not bucket:
        return {}
    return {ext_id: dict(record) for ext_id, record in bucket.items()}


def _record_fake_posting(tenant_id: str, external_post_id: str, record: dict[str, Any]) -> None:
    bucket = _FAKE_POSTING_REGISTRY.setdefault(tenant_id, OrderedDict())
    bucket[external_post_id] = record
    bucket.move_to_end(external_post_id)
    while len(bucket) > _MAX_FAKE_POSTINGS_PER_TENANT:
        bucket.popitem(last=False)


class PostingChannel(ABC):
    """Abstract base interface for job board and social posting channels."""

    channel_name: str

    @abstractmethod
    async def publish(
        self,
        *,
        job: Job,
        posting: JobPosting,
        tracking_url: str,
    ) -> PostingPublishResult:
        """Publishes a job posting or returns a `manual_required` fallback payload."""

    @abstractmethod
    async def close(self, *, posting: JobPosting) -> bool:
        """Closes a live external posting, returning True when closed cleanly."""


class FakeChannel(PostingChannel):
    """Deterministic offline API posting adapter with bounded per-tenant registry."""

    channel_name = "fake"

    async def publish(
        self,
        *,
        job: Job,
        posting: JobPosting,
        tracking_url: str,
    ) -> PostingPublishResult:
        external_post_id = f"fake-{posting.channel}-{posting.tracking_code}"
        copy_ready_text = format_posting_copy_text(
            channel=posting.channel,
            job=job,
            generated_copy=posting.generated_copy,
            tracking_url=tracking_url,
        )
        _record_fake_posting(
            str(posting.tenant_id),
            external_post_id,
            {
                "external_post_id": external_post_id,
                "posting_id": str(posting.id),
                "job_id": str(job.id),
                "channel": posting.channel,
                "tracking_code": posting.tracking_code,
                "tracking_url": tracking_url,
                "copy_ready_text": copy_ready_text,
                "status": "published",
                "published_at": datetime.now(UTC).isoformat(),
            },
        )
        return PostingPublishResult(
            status="published",
            posting_mode="api",
            external_post_id=external_post_id,
            tracking_url=tracking_url,
            copy_ready_text=copy_ready_text,
            manual_checklist=[],
        )

    async def close(self, *, posting: JobPosting) -> bool:
        ext_id = posting.external_post_id or f"fake-{posting.channel}-{posting.tracking_code}"
        bucket = _FAKE_POSTING_REGISTRY.get(str(posting.tenant_id))
        if bucket is not None and ext_id in bucket:
            bucket[ext_id]["status"] = "closed"
            bucket[ext_id]["closed_at"] = datetime.now(UTC).isoformat()
            return True
        return False


class LinkedInChannel(PostingChannel):
    """LinkedIn posting channel with deterministic `manual_required` fallback."""

    channel_name = "linkedin"

    def __init__(self, *, force_manual: bool = False) -> None:
        self.force_manual = force_manual

    @property
    def has_api_credentials(self) -> bool:
        return bool(settings.LINKEDIN_ACCESS_TOKEN and settings.LINKEDIN_ORG_URN)

    async def publish(
        self,
        *,
        job: Job,
        posting: JobPosting,
        tracking_url: str,
    ) -> PostingPublishResult:
        copy_ready_text = format_posting_copy_text(
            channel="linkedin",
            job=job,
            generated_copy=posting.generated_copy,
            tracking_url=tracking_url,
        )
        if self.force_manual or settings.USE_FAKE_INTEGRATIONS or not self.has_api_credentials:
            return PostingPublishResult(
                status="manual_pending",
                posting_mode="manual_required",
                external_post_id=None,
                tracking_url=tracking_url,
                copy_ready_text=copy_ready_text,
                manual_checklist=list(_LINKEDIN_CHECKLIST),
            )
        return PostingPublishResult(
            status="manual_pending",
            posting_mode="manual_required",
            external_post_id=None,
            tracking_url=tracking_url,
            copy_ready_text=copy_ready_text,
            manual_checklist=list(_LINKEDIN_CHECKLIST),
            error_detail=(
                "Live LinkedIn API dispatch is not yet enabled; please complete manual posting."
            ),
        )

    async def close(self, *, posting: JobPosting) -> bool:
        _ = posting
        return False


class RozeeChannel(PostingChannel):
    """Rozee.pk posting channel with deterministic `manual_required` fallback."""

    channel_name = "rozee"

    def __init__(self, *, force_manual: bool = False) -> None:
        self.force_manual = force_manual

    @property
    def has_api_credentials(self) -> bool:
        return bool(settings.ROZEE_API_KEY)

    async def publish(
        self,
        *,
        job: Job,
        posting: JobPosting,
        tracking_url: str,
    ) -> PostingPublishResult:
        copy_ready_text = format_posting_copy_text(
            channel="rozee",
            job=job,
            generated_copy=posting.generated_copy,
            tracking_url=tracking_url,
        )
        if self.force_manual or settings.USE_FAKE_INTEGRATIONS or not self.has_api_credentials:
            return PostingPublishResult(
                status="manual_pending",
                posting_mode="manual_required",
                external_post_id=None,
                tracking_url=tracking_url,
                copy_ready_text=copy_ready_text,
                manual_checklist=list(_ROZEE_CHECKLIST),
            )
        return PostingPublishResult(
            status="manual_pending",
            posting_mode="manual_required",
            external_post_id=None,
            tracking_url=tracking_url,
            copy_ready_text=copy_ready_text,
            manual_checklist=list(_ROZEE_CHECKLIST),
            error_detail=(
                "Live Rozee.pk API dispatch is not yet enabled; please complete manual posting."
            ),
        )

    async def close(self, *, posting: JobPosting) -> bool:
        _ = posting
        return False


class SocialChannel(PostingChannel):
    """Short social sharing channel (strictly `manual_required`, <= 280 chars with intact URL)."""

    channel_name = "social"

    async def publish(
        self,
        *,
        job: Job,
        posting: JobPosting,
        tracking_url: str,
    ) -> PostingPublishResult:
        copy_ready_text = format_posting_copy_text(
            channel="social",
            job=job,
            generated_copy=posting.generated_copy,
            tracking_url=tracking_url,
        )
        return PostingPublishResult(
            status="manual_pending",
            posting_mode="manual_required",
            external_post_id=None,
            tracking_url=tracking_url,
            copy_ready_text=copy_ready_text,
            manual_checklist=list(_SOCIAL_CHECKLIST),
        )

    async def close(self, *, posting: JobPosting) -> bool:
        _ = posting
        return False


def get_posting_channel(channel: str, *, force_manual: bool = False) -> PostingChannel:
    """Factory resolving the configured `PostingChannel` adapter for a channel name."""
    ch = channel.strip().lower()
    if ch == "fake":
        return FakeChannel()
    if ch == "linkedin":
        return LinkedInChannel(force_manual=force_manual)
    if ch == "rozee":
        return RozeeChannel(force_manual=force_manual)
    if ch == "social":
        return SocialChannel()
    raise ValueError(f"Unsupported posting channel: '{channel}'.")
