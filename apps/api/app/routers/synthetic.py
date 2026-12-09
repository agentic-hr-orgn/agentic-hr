from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.config import settings
from app.core.dev_identities import (
    DEFAULT_OWNER_EMAIL,
    get_candidate1_email,
    get_hm_email,
)
from app.core.security import AuthenticatedUserContext, require_role
from app.integrations.base import CalendarEvent, EmailMessage
from app.integrations.factory import (
    get_calendar_service,
    get_email_service,
    get_sheets_service,
)
from app.models.synthetic import CompanyProfile, EmployeeRecord
from app.services.synthetic_service import SyntheticDataService


def _require_non_production_synthetic() -> None:
    """Blocks synthetic helper routes outside non-production environments."""
    if not settings.is_non_production:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Synthetic endpoints are disabled in production.",
        )


def _require_synthetic_org_dataset(current_user: AuthenticatedUserContext) -> str:
    if not SyntheticDataService.has_dataset(current_user.clerk_org_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Synthetic dataset not found for organization '{current_user.clerk_org_id}'.",
        )
    return current_user.clerk_org_id


router = APIRouter(
    prefix="/synthetic",
    tags=["synthetic"],
    dependencies=[Depends(_require_non_production_synthetic)],
)


@router.get("/company", response_model=CompanyProfile)
async def get_company_profile(
    current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
) -> CompanyProfile:
    """Return synthetic company profile and policy documents resolved from verified org."""
    org_id = _require_synthetic_org_dataset(current_user)
    return SyntheticDataService.get_company_profile(org_id)


@router.get("/employees", response_model=list[EmployeeRecord])
async def get_employees(
    current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
) -> list[EmployeeRecord]:
    """Return list of synthetic employees and test accounts resolved from verified org."""
    org_id = _require_synthetic_org_dataset(current_user)
    return SyntheticDataService.get_synthetic_employees(org_id)


@router.get("/sheets-view")
async def get_sheets_directory(
    current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
) -> list[dict[str, Any]]:
    """Fetch employee directory from the Google Sheets synced view (ADR 005 & ADR 006)."""
    _require_synthetic_org_dataset(current_user)
    sheets_service = get_sheets_service(current_user.tenant_id)
    return await sheets_service.get_employee_directory()


@router.post("/test-email")
async def send_test_email(
    to_email: str = DEFAULT_OWNER_EMAIL,
    subject: str = "Agentic HR Stage 1 Verification",
    body: str = "This is a simulated verification email under USE_FAKE_INTEGRATIONS=true.",
    current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
) -> dict[str, Any]:
    """Test sending an email through the integration layer (ADR 006)."""
    _require_synthetic_org_dataset(current_user)
    email_service = get_email_service(current_user.tenant_id)
    msg = EmailMessage(
        to_email=to_email,
        subject=subject,
        body_text=body,
    )
    result = await email_service.send_email(msg)
    return {
        "status": "success",
        "tenant_id": current_user.tenant_id,
        "result": result,
    }


@router.post("/test-event")
async def create_test_event(
    title: str = "Candidate Screening: DocuVerify Review",
    minutes_from_now: int = 60,
    current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
) -> dict[str, Any]:
    """Test scheduling a calendar event through the integration layer (ADR 006)."""
    _require_synthetic_org_dataset(current_user)
    calendar_service = get_calendar_service(current_user.tenant_id)
    now = datetime.now(UTC)
    event = CalendarEvent(
        title=title,
        start_time=now + timedelta(minutes=minutes_from_now),
        end_time=now + timedelta(minutes=minutes_from_now + 30),
        attendees=[
            get_hm_email(),
            get_candidate1_email(),
        ],
        description="Stage 1 synthetic screening interview.",
    )
    result = await calendar_service.create_event(event)
    return {
        "status": "success",
        "tenant_id": current_user.tenant_id,
        "result": result,
    }
