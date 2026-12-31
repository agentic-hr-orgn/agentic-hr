"""
Zero-Trust Dual-Token Candidate Portal Lifecycle Service (Stage 8 Prompt 8.4, ADR 019).

Security Invariants:
- Invite tokens and mobile-resume session tokens are generated via `secrets.token_urlsafe(32)`
  and stored strictly as lowercase hex SHA-256 digests (`token_hash` / `session_token_hash`).
- Raw invite/session tokens are NEVER logged or persisted in plaintext.
- Token resolution routes strictly through `public.resolve_candidate_portal_token(text)`
  (`SECURITY DEFINER` bridge), rejecting unknown/expired/revoked/wrong-scope/suspended-tenant
  tokens with uniform HTTP `404 Not Found` (zero tenant or candidate enumeration).
- Single-use invite replay returns HTTP `410 Gone` (`INVITE_ALREADY_USED`) and commits a
  PII-free `portal_token.replay_blocked` audit row.
- `agentic_hr_app` has zero `DELETE` grant on `public.candidate_portal_tokens`; invalidation
  strictly stamps `revoked_at` / `consumed_at` under `SELECT ... FOR UPDATE`.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import Header, HTTPException, Request, Response, status
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.recruitment import CandidatePortalToken
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.services.audit_service import write_audit

PORTAL_SESSION_COOKIE_NAME = "agentic_hr_portal_session"
PORTAL_SESSION_HEADER_NAME = "X-Portal-Session"
PORTAL_SCREENING_COOKIE_PATH = "/api/v1/portal/screening"
PORTAL_CODE_TEST_COOKIE_PATH = "/api/v1/portal/code-test"

_UNIFORM_NOT_FOUND_DETAIL = "Screening portal link not found or expired."
_MAX_RAW_TOKEN_LENGTH = 256


@dataclass(frozen=True)
class ResolvedPortalToken:
    """Verified token metadata returned by `public.resolve_candidate_portal_token`."""

    token_id: UUID
    tenant_id: UUID
    application_id: UUID
    scope: str
    matched_kind: Literal["invite", "session"]
    single_use: bool
    consumed_at: datetime | None
    expires_at: datetime
    session_expires_at: datetime | None


def hash_portal_token(raw_token: str) -> str:
    """Computes the canonical lowercase SHA-256 hex digest of a raw portal token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def set_portal_session_cookie(
    response: Response,
    raw_session_token: str,
    *,
    path: str = PORTAL_SCREENING_COOKIE_PATH,
    max_age_seconds: int | None = None,
) -> None:
    """Sets the scoped `HttpOnly` mobile-resume portal session cookie."""
    effective_max_age = (
        int(max_age_seconds)
        if max_age_seconds is not None
        else int(settings.SCREENER_SESSION_TTL_HOURS * 3600)
    )
    response.set_cookie(
        key=PORTAL_SESSION_COOKIE_NAME,
        value=raw_session_token,
        httponly=True,
        secure=not settings.is_non_production,
        samesite="lax",
        path=path,
        max_age=effective_max_age,
    )


def clear_portal_session_cookie(
    response: Response,
    *,
    path: str = PORTAL_SCREENING_COOKIE_PATH,
) -> None:
    """Clears the scoped portal session cookie."""
    response.delete_cookie(
        key=PORTAL_SESSION_COOKIE_NAME,
        path=path,
        httponly=True,
        secure=not settings.is_non_production,
        samesite="lax",
    )


def extract_portal_session_token(
    request: Request,
    x_portal_session: str | None = Header(default=None, alias=PORTAL_SESSION_HEADER_NAME),
) -> str:
    """
    FastAPI dependency extracting the candidate session token from either the
    `X-Portal-Session` header or the scoped `HttpOnly` portal session cookie.
    """
    header_token = (x_portal_session or "").strip()
    if header_token:
        return header_token
    cookie_token = (request.cookies.get(PORTAL_SESSION_COOKIE_NAME) or "").strip()
    if cookie_token:
        return cookie_token
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=_UNIFORM_NOT_FOUND_DETAIL,
    )


class PortalTokenService:
    """Manages zero-trust dual invite/session candidate portal tokens under Forced RLS."""

    @staticmethod
    def hash_portal_token(raw_token: str) -> str:
        return hash_portal_token(raw_token)

    @staticmethod
    async def mint_invite_token(
        db: AsyncSession,
        *,
        tenant_id: UUID,
        application_id: UUID,
        scope: str = "screening",
        ttl_hours: int | None = None,
    ) -> tuple[CandidatePortalToken, str]:
        """
        Revokes any prior active unconsumed invite tokens for `(tenant_id, application_id, scope)`
        and mints a new single-use invite token storing ONLY its SHA-256 hash.
        """
        now_utc = datetime.now(UTC)
        if ttl_hours is not None:
            effective_ttl = int(ttl_hours)
        elif scope == "code_test":
            effective_ttl = int(settings.CODE_TEST_INVITE_TTL_HOURS)
        else:
            effective_ttl = int(settings.SCREENER_INVITE_TTL_HOURS)

        await db.execute(
            update(CandidatePortalToken)
            .where(
                CandidatePortalToken.tenant_id == tenant_id,
                CandidatePortalToken.application_id == application_id,
                CandidatePortalToken.scope == scope,
                CandidatePortalToken.revoked_at.is_(None),
                CandidatePortalToken.consumed_at.is_(None),
            )
            .values(revoked_at=now_utc, updated_at=now_utc)
        )

        raw_token = secrets.token_urlsafe(32)
        token_row = CandidatePortalToken(
            tenant_id=tenant_id,
            application_id=application_id,
            scope=scope,
            token_hash=hash_portal_token(raw_token),
            single_use=True,
            expires_at=now_utc + timedelta(hours=effective_ttl),
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(token_row)
        await db.flush()
        return token_row, raw_token

    @staticmethod
    async def resolve_raw_token(
        db: AsyncSession,
        *,
        raw_token: str,
        expected_scope: str,
        expected_kind: Literal["invite", "session"] | None = None,
    ) -> ResolvedPortalToken:
        """
        Resolves an invite or session token strictly via `public.resolve_candidate_portal_token`.

        Immediately establishes transaction-local RLS context (`app.tenant_id`) on match.
        Blocks replayed single-use invites with an audited `410 Gone` response.
        """
        cleaned = (raw_token or "").strip()
        if not cleaned or len(cleaned) > _MAX_RAW_TOKEN_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_UNIFORM_NOT_FOUND_DETAIL,
            )

        token_hash = hash_portal_token(cleaned)
        row = (
            await db.execute(
                text(
                    "SELECT token_id, tenant_id, application_id, scope, matched_kind, "
                    "single_use, consumed_at, expires_at, session_expires_at "
                    "FROM public.resolve_candidate_portal_token(:token_hash)"
                ),
                {"token_hash": token_hash},
            )
        ).first()

        if row is None or str(row.scope) != expected_scope:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_UNIFORM_NOT_FOUND_DETAIL,
            )

        tenant_id = UUID(str(row.tenant_id))
        token_id = UUID(str(row.token_id))
        application_id = UUID(str(row.application_id))
        matched_kind_str = str(row.matched_kind)
        matched_kind: Literal["invite", "session"] = (
            "invite" if matched_kind_str == "invite" else "session"
        )

        await set_tenant_context(db, str(tenant_id))

        if matched_kind == "invite" and bool(row.single_use) and row.consumed_at is not None:
            await write_audit(
                db,
                action="portal_token.replay_blocked",
                target_type="candidate_portal_token",
                target_id=token_id,
                actor_id=None,
                tenant_id=tenant_id,
                details={
                    "application_id": str(application_id),
                    "scope": str(row.scope),
                    "stage": "resolve",
                },
            )
            await commit_and_reset_tenant(db, tenant_id)
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=(
                    "INVITE_ALREADY_USED: This single-use screening invitation link "
                    "has already been used."
                ),
            )

        if expected_kind is not None and matched_kind != expected_kind:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_UNIFORM_NOT_FOUND_DETAIL,
            )

        return ResolvedPortalToken(
            token_id=token_id,
            tenant_id=tenant_id,
            application_id=application_id,
            scope=str(row.scope),
            matched_kind=matched_kind,
            single_use=bool(row.single_use),
            consumed_at=row.consumed_at,
            expires_at=row.expires_at,
            session_expires_at=row.session_expires_at,
        )

    @staticmethod
    async def redeem_invite_and_mint_session(
        db: AsyncSession,
        *,
        token_id: UUID,
        tenant_id: UUID,
        max_session_expiry: datetime | None = None,
        session_ttl_hours: int | None = None,
    ) -> tuple[CandidatePortalToken, str]:
        """
        Atomically redeems a single-use invite token under `SELECT ... FOR UPDATE`
        and mints a separate scoped mobile-resume session token with mandatory expiry.
        """
        now_utc = datetime.now(UTC)
        token_row = (
            await db.execute(
                select(CandidatePortalToken)
                .where(
                    CandidatePortalToken.id == token_id,
                    CandidatePortalToken.tenant_id == tenant_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

        if token_row is None or token_row.revoked_at is not None or token_row.expires_at <= now_utc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_UNIFORM_NOT_FOUND_DETAIL,
            )

        if token_row.single_use and token_row.consumed_at is not None:
            await write_audit(
                db,
                action="portal_token.replay_blocked",
                target_type="candidate_portal_token",
                target_id=token_row.id,
                actor_id=None,
                tenant_id=tenant_id,
                details={
                    "application_id": str(token_row.application_id),
                    "scope": token_row.scope,
                    "stage": "redeem",
                },
            )
            await commit_and_reset_tenant(db, tenant_id)
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=(
                    "INVITE_ALREADY_USED: This single-use screening invitation link "
                    "has already been used."
                ),
            )

        raw_session = secrets.token_urlsafe(32)
        if session_ttl_hours is not None:
            eff_session_ttl = int(session_ttl_hours)
        elif token_row.scope == "code_test":
            eff_session_ttl = int(settings.CODE_TEST_SESSION_TTL_HOURS)
        else:
            eff_session_ttl = int(settings.SCREENER_SESSION_TTL_HOURS)
        default_session_expiry = now_utc + timedelta(hours=eff_session_ttl)
        if max_session_expiry is not None and max_session_expiry > now_utc:
            session_expiry = min(default_session_expiry, max_session_expiry)
        else:
            session_expiry = default_session_expiry

        token_row.first_used_at = token_row.first_used_at or now_utc
        token_row.consumed_at = now_utc
        token_row.session_token_hash = hash_portal_token(raw_session)
        token_row.session_expires_at = session_expiry
        token_row.updated_at = now_utc

        await write_audit(
            db,
            action="portal_token.redeemed",
            target_type="candidate_portal_token",
            target_id=token_row.id,
            actor_id=None,
            tenant_id=tenant_id,
            details={
                "application_id": str(token_row.application_id),
                "scope": token_row.scope,
            },
        )
        await db.flush()
        return token_row, raw_session

    @staticmethod
    async def revoke_token_locked(
        db: AsyncSession,
        *,
        token_id: UUID,
        tenant_id: UUID,
        mark_consumed: bool = False,
    ) -> CandidatePortalToken | None:
        """
        Locks a portal token row with `SELECT ... FOR UPDATE` and stamps `revoked_at`
        (and optionally `consumed_at` / `first_used_at`). Never executes `DELETE`.
        """
        now_utc = datetime.now(UTC)
        token_row = (
            await db.execute(
                select(CandidatePortalToken)
                .where(
                    CandidatePortalToken.id == token_id,
                    CandidatePortalToken.tenant_id == tenant_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if token_row is None:
            return None

        token_row.revoked_at = token_row.revoked_at or now_utc
        if mark_consumed:
            token_row.first_used_at = token_row.first_used_at or now_utc
            token_row.consumed_at = token_row.consumed_at or now_utc
        token_row.updated_at = now_utc
        await db.flush()
        return token_row
