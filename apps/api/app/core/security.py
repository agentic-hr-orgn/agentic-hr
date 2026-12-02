"""
Multi-Tenant Authentication & Role-Based Access Control (RBAC) for Agentic HR Core.
Complies with ADR 002 (Tenancy), ADR 003, ADR 006, and Clerk JWT verification.
Authoritative authorization is resolved strictly from verified JWT claims + local PostgreSQL records.
"""

import logging
from collections.abc import Callable

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.clerk import (
    DEFAULT_DEV_CLERK_ORG_ID,
    require_active_organization_claim,
    resolve_clerk_user_email,
    verify_clerk_token,
)
from app.core.config import settings
from app.db.session import get_db
from app.models.membership import Membership
from app.models.tenant import set_tenant_context
from app.models.tenant_entity import Tenant
from app.models.user import User

logger = logging.getLogger("agentic_hr.security")


def _safe_log_sub(sub: object) -> str:
    """Masks email-shaped subject claims from security logs."""
    raw = str(sub or "")
    return "<redacted-email-sub>" if "@" in raw else raw


# HTTP Bearer scheme with automatic error disabled to allow custom error handling
bearer_scheme = HTTPBearer(auto_error=False)


# --- Legacy / Stage 1 Tenant Context (Preserved for backward compatibility) ---
class TenantContext(BaseModel):
    tenant_id: str
    user_id: str | None = None
    role: str | None = None


async def get_current_tenant(
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    authorization: str | None = Header(None),
) -> TenantContext:
    """
    Extract tenant context for multi-tenant isolation (ADR 002).
    Preserved for backward compatibility with Stage 1 synthetic routes.
    """
    tenant_id = x_tenant_id or "acme-tech-01"
    user_id = "user_synthetic_admin"
    role = "owner"
    return TenantContext(
        tenant_id=tenant_id,
        user_id=user_id,
        role=role,
    )


# --- Stage 2 Verified User & Tenancy Context ---
class AuthenticatedUserContext(BaseModel):
    """
    Authoritative authenticated context populated strictly from verified Clerk JWT
    and local PostgreSQL Tenant, User, Membership, and Role records.
    """

    user_id: str  # Local PostgreSQL User UUID (as string)
    clerk_user_id: str
    email: str
    name: str | None = None
    tenant_id: str  # Local PostgreSQL Tenant UUID (as string)
    clerk_org_id: str
    tenant_name: str
    role: str  # System role key: "owner", "manager", "employee"
    is_hr_head: bool = False
    is_payroll_admin: bool = False
    permissions: list[str] = []
    is_tenant_suspended: bool = False


async def _resolve_authenticated_context(
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
    request: Request | None = None,
    allow_suspended: bool = False,
) -> AuthenticatedUserContext:
    """
    Executes the authoritative 8-step authentication and multi-tenant resolution sequence:
    1. Extracts Bearer token and cryptographically verifies signature via Clerk JWKS.
    2. Enforces presence of active Clerk organization claim (org_id) and subject (sub).
    3. Resolves Tenant UUID via hardened SECURITY DEFINER lookup (resolve_tenant_by_clerk_org).
    4. Establishes transaction-local contexts: app.tenant_id and app.clerk_user_id.
    5. Resolves Tenant entity and evaluates PostgreSQL kill-switch state.
    6. Resolves User from PostgreSQL (enforced by users RLS).
    7. Resolves active Membership connecting user to that Tenant (enforced by memberships RLS).
    8. Assembles role and permission flags.
    """
    if credentials is None or not credentials.credentials:
        logger.debug("Missing or empty Authorization header")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    # Step 1: Verify token signature and claims
    claims = verify_clerk_token(token)
    is_live_dev_fallback = bool(
        settings.is_non_production
        and settings.DEV_CLERK_ORG_FALLBACK
        and settings.USE_FAKE_INTEGRATIONS
        and claims.get("_live_clerk_dev_jwt")
    )

    # Step 2: Enforce active organization claim and subject
    org_id = require_active_organization_claim(claims)

    sub = claims.get("sub")
    if not sub or not str(sub).strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token: missing subject claim.",
        )
    sub_str = str(sub).strip()

    # Step 3: Narrow Tenant Resolution via Hardened Security Definer Function
    res = await db.execute(
        text("SELECT public.resolve_tenant_by_clerk_org(:org_id)"),
        {"org_id": org_id},
    )
    tenant_id = res.scalar()
    if not tenant_id and is_live_dev_fallback and org_id != DEFAULT_DEV_CLERK_ORG_ID:
        logger.info(
            "Local dev Clerk org_id '%s' not found in public.tenants; mapping to demo tenant '%s'.",
            org_id,
            DEFAULT_DEV_CLERK_ORG_ID,
        )
        org_id = DEFAULT_DEV_CLERK_ORG_ID
        res = await db.execute(
            text("SELECT public.resolve_tenant_by_clerk_org(:org_id)"),
            {"org_id": org_id},
        )
        tenant_id = res.scalar()

    if not tenant_id:
        logger.warning(f"Organization '{org_id}' not found or inactive in PostgreSQL")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Organization '{org_id}' is not registered or not active.",
        )

    # Step 4: Establish transaction-local tenant and user context in the current transaction
    await set_tenant_context(db, str(tenant_id), sub_str)

    # Step 5: Resolve Tenant entity (permitted by tenants RLS under app.tenant_id)
    stmt_tenant = select(Tenant).where(Tenant.id == tenant_id)
    tenant = (await db.execute(stmt_tenant)).scalar_one_or_none()
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Organization '{org_id}' is not accessible.",
        )

    # Extract plain Python scalars before any potential rollback prior to external I/O
    tenant_uuid = tenant.id
    tenant_id_str = str(tenant.id)
    tenant_name = str(tenant.name)
    tenant_clerk_org_id = str(tenant.clerk_org_id)
    is_suspended = bool(tenant.is_suspended or tenant.status == "suspended")

    # Step 5b: Authoritative Database Kill-Switch Enforcement
    # If not specifically an admin/owner executing the kill-switch restore endpoint,
    # suspended tenants are strictly prohibited from accessing protected application operations.
    if is_suspended and not allow_suspended:
        logger.warning(
            f"Access rejected: Tenant {tenant_id_str} ('{tenant_name}') is suspended (kill-switch active)"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant organization is suspended. Access to protected operations is denied.",
        )

    # Step 6: Resolve User in local PostgreSQL records (permitted by users RLS under app.tenant_id / app.clerk_user_id)
    is_mock_dev_token = bool(settings.is_non_production and claims.get("mock"))
    if is_mock_dev_token:
        stmt_user = (
            select(User).where((User.clerk_user_id == sub_str) | (User.email == sub_str)).limit(2)
        )
    else:
        stmt_user = select(User).where(User.clerk_user_id == sub_str).limit(2)

    primary_matches = list((await db.execute(stmt_user)).scalars().all())
    if len(primary_matches) > 1:
        logger.warning(
            "Ambiguous primary identity match for sub='%s' in tenant_id='%s'",
            _safe_log_sub(sub_str),
            tenant_id_str,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="AMBIGUOUS_IDENTITY: Multiple platform accounts match this identity.",
        )
    user = primary_matches[0] if primary_matches else None
    if user is not None and user.clerk_user_id != sub_str:
        await set_tenant_context(db, tenant_id_str, str(user.clerk_user_id))

    if user is None and not claims.get("mock") and settings.AUTH_EMAIL_LINKING_ENABLED:
        resolved_email: str | None = None
        if "email" in claims and claims.get("email") is not None:
            if (
                claims.get("email_verified") is True
                and isinstance(claims.get("email"), str)
                and claims["email"].strip()
            ):
                resolved_email = claims["email"].strip().lower()
        elif settings.CLERK_SECRET_KEY or resolve_clerk_user_email is not None:
            # Close read-only DB transaction before external network I/O (zero MissingGreenlet via scalars)
            await db.rollback()
            clerk_email = await resolve_clerk_user_email(sub_str)
            await set_tenant_context(db, tenant_id_str, sub_str)
            if clerk_email:
                resolved_email = clerk_email.strip().lower()

        if resolved_email:
            stmt_email_user = select(User).where(func.lower(User.email) == resolved_email).limit(2)
            email_matches = list((await db.execute(stmt_email_user)).scalars().all())
            if len(email_matches) > 1:
                logger.warning(
                    "Ambiguous verified-email identity match for sub='%s' in tenant_id='%s'",
                    _safe_log_sub(sub_str),
                    tenant_id_str,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="AMBIGUOUS_IDENTITY: Multiple platform accounts match this verified email.",
                )
            user = email_matches[0] if email_matches else None
            if user is not None:
                await set_tenant_context(db, tenant_id_str, str(user.clerk_user_id))

    if not user:
        logger.warning(
            "User sub='%s' not found in local PostgreSQL users for tenant_id='%s'",
            _safe_log_sub(sub_str),
            tenant_id_str,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User '{_safe_log_sub(sub_str)}' does not have an active platform account.",
        )

    user_uuid = user.id
    user_id_str = str(user.id)
    user_clerk_id = str(user.clerk_user_id)
    user_email = str(user.email)
    user_name = user.name

    # Step 7: Resolve active local Membership (permitted by memberships RLS under app.tenant_id)
    stmt_membership = (
        select(Membership)
        .options(joinedload(Membership.role))
        .where(
            Membership.tenant_id == tenant_uuid,
            Membership.user_id == user_uuid,
        )
    )
    membership = (await db.execute(stmt_membership)).scalar_one_or_none()
    if not membership:
        logger.warning(
            "User sub='%s' lacks membership in tenant_id='%s'",
            _safe_log_sub(user_clerk_id),
            tenant_id_str,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User is not a member of organization '{tenant_name}'.",
        )
    if membership.status != "active":
        logger.warning(
            "User sub='%s' membership in tenant_id='%s' is %s",
            _safe_log_sub(user_clerk_id),
            tenant_id_str,
            membership.status,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User membership in '{tenant_name}' is currently {membership.status}.",
        )

    # If the tenant is suspended and allow_suspended is True, enforce that only Owners can proceed
    if is_suspended and allow_suspended and membership.role.role_key != "owner":
        logger.warning(
            "Non-owner sub='%s' (%s) denied access to suspended tenant_id='%s'",
            _safe_log_sub(user_clerk_id),
            membership.role.role_key,
            tenant_id_str,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized switch change: Only tenant Owners can toggle the kill-switch.",
        )

    # Step 8: Assemble permissions
    role_key = membership.role.role_key
    permissions = [role_key]
    if role_key == "owner":
        permissions.extend(["admin", "hr_head", "payroll_admin", "recruiter", "employee"])
    if membership.is_hr_head:
        permissions.append("hr_head")
    if membership.is_payroll_admin:
        permissions.append("payroll_admin")
    if role_key == "manager":
        permissions.extend(["recruiter", "manager"])
    if role_key == "employee":
        permissions.append("employee")

    context = AuthenticatedUserContext(
        user_id=user_id_str,
        clerk_user_id=user_clerk_id,
        email=user_email,
        name=user_name,
        tenant_id=tenant_id_str,
        clerk_org_id=tenant_clerk_org_id,
        tenant_name=tenant_name,
        role=role_key,
        is_hr_head=membership.is_hr_head,
        is_payroll_admin=membership.is_payroll_admin,
        permissions=sorted(set(permissions)),
        is_tenant_suspended=is_suspended,
    )

    if request is not None:
        request.state.current_user = context

    return context


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> AuthenticatedUserContext:
    """
    Standard authenticated user dependency.
    Enforces that tenant is active and not kill-switched (fails closed with 403 if suspended).
    """
    return await _resolve_authenticated_context(
        credentials=credentials,
        db=db,
        request=request,
        allow_suspended=False,
    )


async def get_current_user_for_kill_switch(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> AuthenticatedUserContext:
    """
    Specialized authentication dependency for kill-switch administration.
    Allows authenticated Owners of suspended tenants to reach the restore action.
    """
    return await _resolve_authenticated_context(
        credentials=credentials,
        db=db,
        request=request,
        allow_suspended=True,
    )


def require_role(allowed_roles: list[str]) -> Callable[..., AuthenticatedUserContext]:
    """
    Factory creating a FastAPI dependency enforcing that the authenticated user
    holds one of the specified business roles in their active tenant membership.
    """

    async def role_dependency(
        current_user: AuthenticatedUserContext = Depends(get_current_user),
    ) -> AuthenticatedUserContext:
        if current_user.role not in allowed_roles:
            logger.warning(
                "User sub='%s' tenant_id='%s' with role '%s' denied access (required: %s)",
                _safe_log_sub(current_user.clerk_user_id),
                current_user.tenant_id,
                current_user.role,
                allowed_roles,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: current role '{current_user.role}' is not in allowed roles: {', '.join(allowed_roles)}.",
            )
        return current_user

    return role_dependency


async def require_hr_head(
    current_user: AuthenticatedUserContext = Depends(get_current_user),
) -> AuthenticatedUserContext:
    """Dependency verifying that the user has the HR Head flag (or owner role)."""
    if not (current_user.is_hr_head or current_user.role == "owner"):
        logger.warning(
            "User sub='%s' tenant_id='%s' lacks HR Head privileges",
            _safe_log_sub(current_user.clerk_user_id),
            current_user.tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: HR Head privileges required.",
        )
    return current_user


require_owner_or_hr_head = require_hr_head


async def require_owner_manager_or_hr_head(
    current_user: AuthenticatedUserContext = Depends(get_current_user),
) -> AuthenticatedUserContext:
    """Dependency allowing Owner, Manager, or HR Head roles (blocks standard employee role)."""
    if not (current_user.role in ("owner", "manager") or current_user.is_hr_head):
        logger.warning(
            "User sub='%s' tenant_id='%s' with role '%s' denied access (required: owner, manager, or hr_head)",
            _safe_log_sub(current_user.clerk_user_id),
            current_user.tenant_id,
            current_user.role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Owner, Manager, or HR Head privileges required.",
        )
    return current_user


async def require_payroll_admin(
    current_user: AuthenticatedUserContext = Depends(get_current_user),
) -> AuthenticatedUserContext:
    """Dependency verifying that the user has the Payroll Admin flag (or owner role)."""
    if not (current_user.is_payroll_admin or current_user.role == "owner"):
        logger.warning(
            "User sub='%s' tenant_id='%s' lacks Payroll Admin privileges",
            _safe_log_sub(current_user.clerk_user_id),
            current_user.tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Payroll Admin privileges required.",
        )
    return current_user
