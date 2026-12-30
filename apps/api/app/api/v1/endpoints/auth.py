"""
Authentication & Authorization Endpoints for Agentic HR Core.
Exposes /api/v1/auth/me to return verified user, active tenant, role, and permission flags.
Provides role-testing endpoints for RBAC verification.
Provides membership management endpoint enforcing anti-self-promotion rules.
"""

import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.clerk import revoke_clerk_org_membership
from app.core.config import settings
from app.core.security import (
    AuthenticatedUserContext,
    get_current_user,
    require_hr_head,
    require_payroll_admin,
    require_role,
)
from app.core.timezones import DEFAULT_TIMEZONE, validate_iana_timezone
from app.db.session import get_db
from app.models.leave import WorkWeek
from app.models.membership import Membership
from app.models.onboarding_state import OnboardingState
from app.models.role import Role
from app.services.audit_service import write_audit

logger = logging.getLogger("agentic_hr.auth")


def require_non_production() -> None:
    """Defense-in-depth dependency hiding dev/test-only routes outside non-production."""
    if not settings.is_non_production:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not Found",
        )


class MembershipUpdateRequest(BaseModel):
    role_key: str | None = None
    is_hr_head: bool | None = None
    is_payroll_admin: bool | None = None
    status: Literal["active", "inactive"] | None = None


class MembershipResponse(BaseModel):
    membership_id: str
    user_id: str
    tenant_id: str
    role_key: str
    is_hr_head: bool
    is_payroll_admin: bool
    status: str


def build_auth_router() -> APIRouter:
    """Constructs the auth router, registering /test/* strictly in non-production."""
    auth_router = APIRouter()

    @auth_router.get("/me", response_model=AuthenticatedUserContext)
    async def get_me(
        current_user: AuthenticatedUserContext = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> AuthenticatedUserContext:
        """
        Returns the currently authenticated user's profile, active organization tenant,
        resolved business role, system permissions, tenant_timezone, and ui_locale.
        Executes a single scalar-subquery SELECT for WorkWeek.timezone and
        OnboardingState.structure_config so non-/me routes incur zero extra queries.
        """
        tenant_uuid = UUID(current_user.tenant_id)
        stmt = select(
            select(WorkWeek.timezone)
            .where(WorkWeek.tenant_id == tenant_uuid)
            .limit(1)
            .scalar_subquery()
            .label("work_week_timezone"),
            select(OnboardingState.structure_config)
            .where(OnboardingState.tenant_id == tenant_uuid)
            .limit(1)
            .scalar_subquery()
            .label("structure_config"),
        )
        row = (await db.execute(stmt)).one()

        ww_tz: str | None = None
        if isinstance(row.work_week_timezone, str) and row.work_week_timezone.strip():
            try:
                ww_tz = validate_iana_timezone(row.work_week_timezone)
            except ValueError:
                logger.warning(
                    "Invalid WorkWeek.timezone for tenant_id=%s; ignoring value",
                    tenant_uuid,
                )

        onb_tz: str | None = None
        raw_cfg = row.structure_config
        if isinstance(raw_cfg, dict):
            raw_onb_tz = raw_cfg.get("timezone")
            if isinstance(raw_onb_tz, str) and raw_onb_tz.strip():
                try:
                    onb_tz = validate_iana_timezone(raw_onb_tz)
                except ValueError:
                    logger.warning(
                        "Invalid onboarding_state timezone for tenant_id=%s; ignoring value",
                        tenant_uuid,
                    )

        if ww_tz is not None and (ww_tz != DEFAULT_TIMEZONE or onb_tz is None):
            resolved_tz = ww_tz
        elif onb_tz is not None:
            resolved_tz = onb_tz
        elif ww_tz is not None:
            resolved_tz = ww_tz
        else:
            resolved_tz = DEFAULT_TIMEZONE

        resolved_locale: Literal["en", "ur"] = "en"
        if isinstance(raw_cfg, dict) and raw_cfg.get("locale") == "ur":
            resolved_locale = "ur"

        return current_user.model_copy(
            update={"tenant_timezone": resolved_tz, "ui_locale": resolved_locale}
        )

    if settings.is_non_production:

        @auth_router.get("/test/owner", dependencies=[Depends(require_non_production)])
        async def test_owner_access(
            current_user: AuthenticatedUserContext = Depends(require_role(["owner"])),
        ) -> dict[str, str]:
            """Test endpoint restricted strictly to organization Owners (non-production only)."""
            return {
                "status": "granted",
                "role": current_user.role,
                "message": f"Welcome Owner {current_user.email}",
            }

        @auth_router.get("/test/manager", dependencies=[Depends(require_non_production)])
        async def test_manager_access(
            current_user: AuthenticatedUserContext = Depends(require_role(["owner", "manager"])),
        ) -> dict[str, str]:
            """Test endpoint accessible by Managers and Owners (non-production only)."""
            return {
                "status": "granted",
                "role": current_user.role,
                "message": f"Welcome Manager/Owner {current_user.email}",
            }

        @auth_router.get("/test/hr-head", dependencies=[Depends(require_non_production)])
        async def test_hr_head_access(
            current_user: AuthenticatedUserContext = Depends(require_hr_head),
        ) -> dict[str, str]:
            """Test endpoint accessible by HR Head permission flag or Owner (non-production only)."""
            return {
                "status": "granted",
                "is_hr_head": str(current_user.is_hr_head),
                "message": f"HR Head access granted for {current_user.email}",
            }

        @auth_router.get("/test/payroll-admin", dependencies=[Depends(require_non_production)])
        async def test_payroll_admin_access(
            current_user: AuthenticatedUserContext = Depends(require_payroll_admin),
        ) -> dict[str, str]:
            """Test endpoint accessible by Payroll Admin permission flag or Owner (non-production only)."""
            return {
                "status": "granted",
                "is_payroll_admin": str(current_user.is_payroll_admin),
                "message": f"Payroll Admin access granted for {current_user.email}",
            }

    @auth_router.patch("/memberships/{membership_id}", response_model=MembershipResponse)
    async def update_membership(
        membership_id: UUID,
        payload: MembershipUpdateRequest,
        current_user: AuthenticatedUserContext = Depends(require_role(["owner"])),
        db: AsyncSession = Depends(get_db),
    ) -> MembershipResponse:
        """
        Updates role and permission flags on a membership within the active tenant.
        Restricted strictly to Owners.
        Enforces anti-self-promotion: Users cannot change their own role or permissions.
        """
        stmt = (
            select(Membership)
            .options(joinedload(Membership.role), joinedload(Membership.user))
            .where(Membership.id == membership_id)
        )
        membership = (await db.execute(stmt)).scalar_one_or_none()
        if not membership:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Membership record not found.",
            )

        # Anti-Self-Promotion Guard: Cannot alter your own role, flags, or status
        if str(membership.user_id) == current_user.user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot alter your own membership role or permission flags.",
            )

        # Capture state before mutation
        prev_status = membership.status
        previous_state = {
            "role_key": membership.role.role_key if membership.role else None,
            "is_hr_head": membership.is_hr_head,
            "is_payroll_admin": membership.is_payroll_admin,
            "status": prev_status,
        }

        if payload.role_key is not None:
            stmt_role = select(Role).where(Role.role_key == payload.role_key)
            new_role = (await db.execute(stmt_role)).scalar_one_or_none()
            if not new_role:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid role key '{payload.role_key}'.",
                )
            membership.role_id = new_role.id
            membership.role = new_role

        if payload.is_hr_head is not None:
            membership.is_hr_head = payload.is_hr_head

        if payload.is_payroll_admin is not None:
            membership.is_payroll_admin = payload.is_payroll_admin

        if payload.status is not None:
            membership.status = payload.status

        new_state = {
            "role_key": membership.role.role_key if membership.role else None,
            "is_hr_head": membership.is_hr_head,
            "is_payroll_admin": membership.is_payroll_admin,
            "status": membership.status,
        }

        target_clerk_user_id = (
            str(membership.user.clerk_user_id)
            if membership.user is not None and membership.user.clerk_user_id
            else None
        )
        response_payload = MembershipResponse(
            membership_id=str(membership.id),
            user_id=str(membership.user_id),
            tenant_id=str(membership.tenant_id),
            role_key=membership.role.role_key,
            is_hr_head=membership.is_hr_head,
            is_payroll_admin=membership.is_payroll_admin,
            status=membership.status,
        )

        # Record immutable audit entry in the same transaction
        await write_audit(
            db,
            action="membership.update",
            target_type="membership",
            target_id=membership.id,
            actor_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            details={
                "previous": previous_state,
                "updated": new_state,
                "target_user_id": str(membership.user_id),
            },
        )

        await db.commit()

        # Best-effort post-commit Clerk org membership revocation (Guardrail #2)
        if (
            payload.status == "inactive"
            and prev_status != "inactive"
            and settings.CLERK_SECRET_KEY
            and not settings.USE_FAKE_INTEGRATIONS
            and current_user.clerk_org_id
            and target_clerk_user_id
        ):
            await revoke_clerk_org_membership(
                current_user.clerk_org_id,
                target_clerk_user_id,
            )

        return response_payload

    return auth_router


router = build_auth_router()
