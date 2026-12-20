"""active_tenant_ids_page keyset discovery SECURITY DEFINER function (P2-17)

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-21 01:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Idempotent column-level SELECT grant for agentic_hr_tenant_resolver (BYPASSRLS, NOLOGIN).
    # Shared with Migrations 0015 and 0024; never revoked on downgrade().
    op.execute(
        "GRANT SELECT (id, status, is_suspended) ON public.tenants TO agentic_hr_tenant_resolver;"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.active_tenant_ids_page(
            p_limit integer DEFAULT 200,
            p_after uuid DEFAULT NULL
        )
        RETURNS TABLE (tenant_id uuid)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $fn$
            SELECT t.id AS tenant_id
            FROM public.tenants t
            WHERE t.status = 'active'
              AND COALESCE(t.is_suspended, false) = false
              AND (p_after IS NULL OR t.id > p_after)
            ORDER BY t.id ASC
            LIMIT GREATEST(COALESCE(p_limit, 200), 1);
        $fn$;
        """
    )

    op.execute(
        "ALTER FUNCTION public.active_tenant_ids_page(integer, uuid) "
        "OWNER TO agentic_hr_tenant_resolver;"
    )
    op.execute("REVOKE ALL ON FUNCTION public.active_tenant_ids_page(integer, uuid) FROM PUBLIC;")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.active_tenant_ids_page(integer, uuid) TO agentic_hr_app;"
    )


def downgrade() -> None:
    # Intentionally preserve SELECT (id, status, is_suspended) ON public.tenants
    # for agentic_hr_tenant_resolver -- Migration 0024's Sheets fan-out functions still need it.
    op.execute("DROP FUNCTION IF EXISTS public.active_tenant_ids_page(integer, uuid);")
