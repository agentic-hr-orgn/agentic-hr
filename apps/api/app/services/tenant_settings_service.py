"""
Domain Service for Per-Tenant Security Settings (P3-11 Maker-Checker Control).
Fails closed (maker_checker_enforced=True) when no explicit tenant setting row exists.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthenticatedUserContext
from app.models.tenant_security_settings import TenantSecuritySettings
from app.schemas.tenant_settings import TenantSecuritySettingsResponse
from app.services.audit_service import write_audit


class TenantSettingsService:
    """Manages per-tenant security governance flags with fail-closed defaults and audit trails."""

    @staticmethod
    async def get_maker_checker_enforced(
        session: AsyncSession,
        tenant_id: UUID | str,
    ) -> bool:
        """
        Returns whether maker-checker anti-self-approval is enforced for the tenant.
        Defaults to True (fail-closed) when no row exists in tenant_security_settings.
        """
        t_uuid = UUID(str(tenant_id))
        stmt = select(TenantSecuritySettings.maker_checker_enforced).where(
            TenantSecuritySettings.tenant_id == t_uuid
        )
        value = (await session.execute(stmt)).scalar_one_or_none()
        return True if value is None else bool(value)

    @staticmethod
    async def get_security_settings(
        session: AsyncSession,
        tenant_id: UUID | str,
    ) -> TenantSecuritySettingsResponse:
        """Returns persisted tenant security settings or fail-closed defaults when unset."""
        t_uuid = UUID(str(tenant_id))
        stmt = select(TenantSecuritySettings).where(TenantSecuritySettings.tenant_id == t_uuid)
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return TenantSecuritySettingsResponse(
                tenant_id=str(t_uuid),
                maker_checker_enforced=True,
                updated_by=None,
                updated_at=None,
            )
        return TenantSecuritySettingsResponse(
            tenant_id=str(row.tenant_id),
            maker_checker_enforced=bool(row.maker_checker_enforced),
            updated_by=str(row.updated_by) if row.updated_by else None,
            updated_at=row.updated_at,
        )

    @staticmethod
    async def update_security_settings(
        session: AsyncSession,
        tenant_id: UUID | str,
        *,
        maker_checker_enforced: bool,
        actor: AuthenticatedUserContext,
    ) -> TenantSecuritySettingsResponse:
        """
        Upserts per-tenant security settings, records an immutable ID-only audit log,
        and commits the transaction.
        """
        t_uuid = UUID(str(tenant_id))
        actor_uuid = UUID(str(actor.user_id))
        now = datetime.now(UTC)

        stmt = (
            select(TenantSecuritySettings)
            .where(TenantSecuritySettings.tenant_id == t_uuid)
            .with_for_update()
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        old_value = True if row is None else bool(row.maker_checker_enforced)

        if row is None:
            row = TenantSecuritySettings(
                tenant_id=t_uuid,
                maker_checker_enforced=bool(maker_checker_enforced),
                updated_by=actor_uuid,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            row.maker_checker_enforced = bool(maker_checker_enforced)
            row.updated_by = actor_uuid
            row.updated_at = now

        await session.flush()

        await write_audit(
            session=session,
            tenant_id=t_uuid,
            actor_id=actor_uuid,
            action="tenant_security_settings.updated",
            target_type="tenant_security_settings",
            target_id=str(row.id),
            details={
                "old_maker_checker_enforced": old_value,
                "new_maker_checker_enforced": bool(maker_checker_enforced),
                "actor_user_id": str(actor_uuid),
            },
        )

        resp = TenantSecuritySettingsResponse(
            tenant_id=str(row.tenant_id),
            maker_checker_enforced=bool(row.maker_checker_enforced),
            updated_by=str(row.updated_by) if row.updated_by else None,
            updated_at=row.updated_at,
        )
        await session.commit()
        return resp
