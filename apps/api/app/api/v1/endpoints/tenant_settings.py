"""
Tenant Security Settings REST Endpoints for Agentic HR Core (P3-11).
Mounted under /api/v1/settings.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthenticatedUserContext, require_hr_head, require_role
from app.db.session import get_db
from app.schemas.tenant_settings import (
    TenantSecuritySettingsResponse,
    TenantSecuritySettingsUpdateRequest,
)
from app.services.tenant_settings_service import TenantSettingsService

router = APIRouter()


@router.get(
    "/security",
    response_model=TenantSecuritySettingsResponse,
    summary="Get tenant security governance settings",
)
async def get_tenant_security_settings(
    current_user: AuthenticatedUserContext = Depends(require_hr_head),
    db: AsyncSession = Depends(get_db),
) -> TenantSecuritySettingsResponse:
    """
    Returns per-tenant security settings (such as maker-checker enforcement).
    Restricted to Organization Owners and HR Heads.
    """
    return await TenantSettingsService.get_security_settings(db, current_user.tenant_id)


@router.put(
    "/security",
    response_model=TenantSecuritySettingsResponse,
    summary="Update tenant security governance settings",
)
async def update_tenant_security_settings(
    payload: TenantSecuritySettingsUpdateRequest,
    current_user: AuthenticatedUserContext = Depends(require_role(["owner"])),
    db: AsyncSession = Depends(get_db),
) -> TenantSecuritySettingsResponse:
    """
    Updates per-tenant security settings and writes an immutable audit log entry.
    Strictly restricted to Organization Owners.
    """
    return await TenantSettingsService.update_security_settings(
        db,
        current_user.tenant_id,
        maker_checker_enforced=payload.maker_checker_enforced,
        actor=current_user,
    )
