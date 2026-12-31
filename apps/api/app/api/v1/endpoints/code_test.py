"""
Stage 8 Prompt 8.5 FastAPI Routers:
1. HR Code Test Management (`/api/v1/applications/...`, RBAC + Forced RLS)
2. HR/Manager Coding Task Bank Catalog (`/api/v1/recruitment/code-tasks`)
3. Zero-Trust Public Candidate Code Portal (`/api/v1/portal/code-test/...`, zero Clerk auth,
   explicit `RateLimiter` on every route, scoped `HttpOnly` cookie / `X-Portal-Session`)
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limit import RateLimiter
from app.core.security import (
    AuthenticatedUserContext,
    require_hr_head,
    require_owner_manager_or_hr_head,
)
from app.db.session import get_db
from app.schemas.recruitment import (
    ApplicationCodeTestDetailResponse,
    CodeTaskCatalogResponse,
    CodeTestDetailResponse,
    CodeTestInviteRequest,
    CodeTestInviteResponse,
    CodeTestRetryRequest,
    PublicCodeTestLandingResponse,
    PublicCodeTestRunRequest,
    PublicCodeTestRunResponse,
    PublicCodeTestSessionResponse,
    PublicCodeTestStartResponse,
    PublicCodeTestSubmitRequest,
    PublicCodeTestSubmitResponse,
    PublicCodeTestTelemetryRequest,
    PublicCodeTestTelemetryResponse,
    PublicPortalActionResponse,
    PublicWithdrawRequest,
)
from app.services.code_test_service import CodeTestService
from app.services.portal_token_service import (
    PORTAL_CODE_TEST_COOKIE_PATH,
    clear_portal_session_cookie,
    extract_portal_session_token,
    set_portal_session_cookie,
)

hr_router = APIRouter()
catalog_router = APIRouter()
portal_router = APIRouter()


# -------------------------------------------------------------------------
# HR-Authenticated Code Test Routes (`/api/v1/applications`)
# -------------------------------------------------------------------------
@hr_router.post(
    "/{application_id}/code-test/invite",
    response_model=CodeTestInviteResponse,
    dependencies=[Depends(RateLimiter(requests=30, window_seconds=60, scope="code_test.invite"))],
)
async def invite_to_code_test(
    application_id: UUID,
    payload: CodeTestInviteRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CodeTestInviteResponse:
    """Mints a single-use code-test link, transitions to `CODE_TEST_INVITED`, and emails."""
    req = payload if payload is not None else CodeTestInviteRequest()
    return await CodeTestService.invite_candidate_to_code_test(
        db,
        current_user=current_user,
        application_id=application_id,
        payload=req,
    )


@hr_router.post(
    "/{application_id}/code-test/retry",
    response_model=CodeTestDetailResponse,
    dependencies=[Depends(RateLimiter(requests=30, window_seconds=60, scope="code_test.retry"))],
)
async def retry_code_test(
    application_id: UUID,
    payload: CodeTestRetryRequest | None = None,
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> CodeTestDetailResponse:
    """Reopens or re-runs an infrastructure-errored or expired code test."""
    req = payload if payload is not None else CodeTestRetryRequest()
    return await CodeTestService.retry_code_test(
        db,
        current_user=current_user,
        application_id=application_id,
        payload=req,
    )


@hr_router.get(
    "/{application_id}/code-test",
    response_model=ApplicationCodeTestDetailResponse,
)
async def get_application_code_test(
    application_id: UUID,
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
    db: AsyncSession = Depends(get_db),
) -> ApplicationCodeTestDetailResponse:
    """Returns HR-only code test details, hidden results, telemetry, and 80/20 scores."""
    return await CodeTestService.get_application_code_test_detail(
        db,
        current_user=current_user,
        application_id=application_id,
    )


# -------------------------------------------------------------------------
# Coding Task Catalog Route (`/api/v1/recruitment`)
# -------------------------------------------------------------------------
@catalog_router.get(
    "/code-tasks",
    response_model=CodeTaskCatalogResponse,
)
async def list_code_tasks(
    current_user: AuthenticatedUserContext = Depends(require_owner_manager_or_hr_head),
) -> CodeTaskCatalogResponse:
    """Returns read-only metadata for all 6 curated coding assessment tasks."""
    _ = current_user
    return CodeTestService.list_code_tasks()


# -------------------------------------------------------------------------
# Public Zero-Trust Candidate Code Portal (`/api/v1/portal/code-test`)
# -------------------------------------------------------------------------
@portal_router.get(
    "/invite/{invite_token}",
    response_model=PublicCodeTestLandingResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.code_test.landing"))
    ],
)
async def get_code_test_invite_landing(
    invite_token: str,
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestLandingResponse:
    """Pre-start invite landing metadata (zero PII, zero starter code, zero hidden tests)."""
    return await CodeTestService.get_public_invite_landing(db, invite_token=invite_token)


@portal_router.post(
    "/invite/{invite_token}/start",
    response_model=PublicCodeTestStartResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.code_test.start"))
    ],
)
async def start_code_test(
    invite_token: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestStartResponse:
    """Atomically redeems single-use invite, starts timer, and sets scoped `HttpOnly` cookie."""
    dto, raw_session_token = await CodeTestService.start_code_test_session(
        db,
        invite_token=invite_token,
    )
    set_portal_session_cookie(
        response,
        raw_session_token,
        path=PORTAL_CODE_TEST_COOKIE_PATH,
        max_age_seconds=int(settings.CODE_TEST_SESSION_TTL_HOURS * 3600),
    )
    return dto


@portal_router.get(
    "/session",
    response_model=PublicCodeTestSessionResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.code_test.session"))
    ],
)
async def get_code_test_session(
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestSessionResponse:
    """Resumes an active code-test session (zero hidden tests, zero scores)."""
    return await CodeTestService.get_active_code_test_session(db, session_token=session_token)


@portal_router.post(
    "/session/run",
    response_model=PublicCodeTestRunResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.code_test.run"))
    ],
)
async def run_code_test_visible(
    payload: PublicCodeTestRunRequest,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestRunResponse:
    """Executes candidate code against visible sample tests only inside the sandbox."""
    return await CodeTestService.run_visible_tests(
        db,
        session_token=session_token,
        payload=payload,
    )


@portal_router.post(
    "/session/submit",
    response_model=PublicCodeTestSubmitResponse,
    dependencies=[
        Depends(RateLimiter(requests=20, window_seconds=60, scope="portal.code_test.submit"))
    ],
)
async def submit_code_test(
    payload: PublicCodeTestSubmitRequest,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestSubmitResponse:
    """Final submission scored server-side (zero hidden tests or scores returned)."""
    return await CodeTestService.submit_code_test(
        db,
        session_token=session_token,
        payload=payload,
    )


@portal_router.post(
    "/session/telemetry",
    response_model=PublicCodeTestTelemetryResponse,
    dependencies=[
        Depends(RateLimiter(requests=60, window_seconds=60, scope="portal.code_test.telemetry"))
    ],
)
async def record_code_test_telemetry(
    payload: PublicCodeTestTelemetryRequest,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicCodeTestTelemetryResponse:
    """Records strictly advisory tab_switch / paste telemetry (never penalizes score)."""
    return await CodeTestService.record_advisory_telemetry(
        db,
        session_token=session_token,
        payload=payload,
    )


@portal_router.post(
    "/session/withdraw",
    response_model=PublicPortalActionResponse,
    dependencies=[
        Depends(RateLimiter(requests=20, window_seconds=60, scope="portal.code_test.withdraw"))
    ],
)
async def withdraw_code_test(
    response: Response,
    payload: PublicWithdrawRequest | None = None,
    session_token: str = Depends(extract_portal_session_token),
    db: AsyncSession = Depends(get_db),
) -> PublicPortalActionResponse:
    """Candidate withdrawal (`WITHDRAWN`, `actor=CANDIDATE`); clears scoped cookie."""
    req = payload if payload is not None else PublicWithdrawRequest()
    result = await CodeTestService.withdraw_from_code_test(
        db,
        session_token=session_token,
        payload=req,
    )
    clear_portal_session_cookie(response, path=PORTAL_CODE_TEST_COOKIE_PATH)
    return result
