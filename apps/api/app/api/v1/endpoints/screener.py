"""
Stage 8 Prompt 8.4 FastAPI Routers:
1. HR Screening Management (`/api/v1/applications/...`, RBAC + Forced RLS)
2. Zero-Trust Public Candidate Portal (`/api/v1/portal/screening/...`, zero Clerk auth,
   explicit `RateLimiter` on every route, scoped `HttpOnly` cookie / `X-Portal-Session`)
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import RateLimiter
from app.core.security import (
    AuthenticatedUserContext,
    require_hr_head,
    require_owner_manager_or_hr_head,
)
from app.db.session import get_db
from app.schemas.recruitment import (
    ApplicationScreeningDetailResponse,
    PublicPortalActionResponse,
    PublicRequestHumanRequest,
    PublicScreeningAnswerRequest,
    PublicScreeningAnswerResponse,
    PublicScreeningLandingResponse,
    PublicScreeningSessionResponse,
    PublicScreeningStartRequest,
    PublicWithdrawRequest,
    ScreeningInviteRequest,
    ScreeningInviteResponse,
    ScreeningPlanGenerateRequest,
    ScreeningPlanResponse,
    ScreeningPlanUpdateRequest,
)
from app.services.portal_token_service import (
    clear_portal_session_cookie,
    extract_portal_session_token,
    set_portal_session_cookie,
)
from app.services.screener_service import ScreenerService

hr_router = APIRouter()
portal_router = APIRouter()


# -------------------------------------------------------------------------
# HR-Authenticated Screening Routes (`/api/v1/applications`)
# -------------------------------------------------------------------------
@hr_router.post(
    "/{application_id}/screening/plan",
    response_model=ScreeningPlanResponse,
    dependencies=[Depends(RateLimiter(requests=30, window_seconds=60, scope="screening.plan"))],
)
async def generate_screening_plan(
    application_id: UUID,
    payload: ScreeningPlanGenerateRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ScreeningPlanResponse:
    """Generates or returns the 8..10 rubric-mapped AI screening question plan."""
    req = payload if payload is not None else ScreeningPlanGenerateRequest()
    return await ScreenerService.generate_or_get_question_plan(
        db,
        current_user=current_user,
        application_id=application_id,
        regenerate=req.regenerate,
    )


@hr_router.patch(
    "/{application_id}/screening/plan",
    response_model=ScreeningPlanResponse,
)
async def update_screening_plan(
    application_id: UUID,
    payload: ScreeningPlanUpdateRequest,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ScreeningPlanResponse:
    """Updates and optionally approves the screening question plan (rejects biased edits)."""
    return await ScreenerService.approve_or_update_question_plan(
        db,
        current_user=current_user,
        application_id=application_id,
        payload=payload,
    )


@hr_router.post(
    "/{application_id}/screening/invite",
    response_model=ScreeningInviteResponse,
    dependencies=[Depends(RateLimiter(requests=30, window_seconds=60, scope="screening.invite"))],
)
async def invite_to_screening(
    application_id: UUID,
    payload: ScreeningInviteRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ScreeningInviteResponse:
    """Mints a single-use 72h screening link, transitions to `SCREENING_INVITED`, and emails."""
    req = payload if payload is not None else ScreeningInviteRequest()
    return await ScreenerService.invite_candidate_to_screening(
        db,
        current_user=current_user,
        application_id=application_id,
        payload=req,
    )


@hr_router.get(
    "/{application_id}/screening",
    response_model=ApplicationScreeningDetailResponse,
)
async def get_application_screening(
    application_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ApplicationScreeningDetailResponse:
    """Returns screening interview state, transcript, guardrail events, and scorecards."""
    return await ScreenerService.get_application_screening_detail(
        db,
        current_user=current_user,
        application_id=application_id,
    )


# -------------------------------------------------------------------------
# Public Zero-Trust Candidate Portal Routes (`/api/v1/portal/screening`)
# -------------------------------------------------------------------------
@portal_router.get(
    "/invite/{invite_token}",
    response_model=PublicScreeningLandingResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.screening.landing"))
    ],
)
async def get_screening_invite_landing(
    invite_token: str,
    db: AsyncSession = Depends(get_db),
) -> PublicScreeningLandingResponse:
    """Pre-consent AI interview notice (zero PII, zero interview questions)."""
    return await ScreenerService.get_public_invite_landing(db, invite_token=invite_token)


@portal_router.post(
    "/invite/{invite_token}/start",
    response_model=PublicScreeningSessionResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.screening.start"))
    ],
)
async def start_screening(
    invite_token: str,
    payload: PublicScreeningStartRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> PublicScreeningSessionResponse:
    """Records consent, redeems single-use invite atomically, and sets `HttpOnly` session."""
    session_dto, raw_session_token = await ScreenerService.start_screening_session(
        db,
        invite_token=invite_token,
        payload=payload,
    )
    set_portal_session_cookie(response, raw_session_token)
    return session_dto


@portal_router.post(
    "/invite/{invite_token}/request-human",
    response_model=PublicPortalActionResponse,
    dependencies=[
        Depends(RateLimiter(requests=20, window_seconds=60, scope="portal.screening.invite_human"))
    ],
)
async def request_human_from_invite(
    invite_token: str,
    payload: PublicRequestHumanRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> PublicPortalActionResponse:
    """Pre-consent opt-out requesting a human interview; revokes token & alerts HR."""
    req = payload if payload is not None else PublicRequestHumanRequest()
    return await ScreenerService.request_human_interview(
        db,
        raw_token=invite_token,
        is_session=False,
        payload=req,
    )


@portal_router.get(
    "/session",
    response_model=PublicScreeningSessionResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.screening.session"))
    ],
)
async def get_screening_session(
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicScreeningSessionResponse:
    """Resumes an active screening session from its latest PostgreSQL checkpoint."""
    return await ScreenerService.get_active_screening_session(
        db,
        session_token=session_token,
    )


@portal_router.post(
    "/session/answer",
    response_model=PublicScreeningAnswerResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.screening_answer"))
    ],
)
async def submit_screening_answer(
    payload: PublicScreeningAnswerRequest,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicScreeningAnswerResponse:
    """Submits one candidate answer through the durable LangGraph screener engine."""
    return await ScreenerService.submit_screening_answer(
        db,
        session_token=session_token,
        payload=payload,
    )


@portal_router.post(
    "/session/request-human",
    response_model=PublicPortalActionResponse,
    dependencies=[
        Depends(RateLimiter(requests=20, window_seconds=60, scope="portal.screening.session_human"))
    ],
)
async def request_human_from_session(
    response: Response,
    payload: PublicRequestHumanRequest | None = None,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicPortalActionResponse:
    """Mid-session opt-out requesting a human interview; revokes token & clears cookie."""
    req = payload if payload is not None else PublicRequestHumanRequest()
    result = await ScreenerService.request_human_interview(
        db,
        raw_token=session_token,
        is_session=True,
        payload=req,
    )
    clear_portal_session_cookie(response)
    return result


@portal_router.post(
    "/session/withdraw",
    response_model=PublicPortalActionResponse,
    dependencies=[
        Depends(RateLimiter(requests=20, window_seconds=60, scope="portal.screening.withdraw"))
    ],
)
async def withdraw_screening(
    response: Response,
    payload: PublicWithdrawRequest | None = None,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicPortalActionResponse:
    """Candidate-initiated withdrawal (`WITHDRAWN`, `actor=CANDIDATE`); clears session cookie."""
    req = payload if payload is not None else PublicWithdrawRequest()
    result = await ScreenerService.withdraw_from_screening(
        db,
        session_token=session_token,
        payload=req,
    )
    clear_portal_session_cookie(response)
    return result
