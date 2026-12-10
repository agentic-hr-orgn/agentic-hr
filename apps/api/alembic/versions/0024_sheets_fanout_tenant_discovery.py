"""sheets fanout tenant discovery SECURITY DEFINER keyset functions

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-09 15:15:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Least-privilege column-level SELECT grants for agentic_hr_tenant_resolver (BYPASSRLS, NOLOGIN)
    op.execute(
        "GRANT SELECT (id, status, is_suspended) ON public.tenants TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "GRANT SELECT (tenant_id, status, purpose) "
        "ON public.tenant_spreadsheets TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "GRANT SELECT (tenant_id, status, scheduled_at, lease_expires_at) "
        "ON public.sheets_sync_queue TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "GRANT SELECT (tenant_id, provider, status, jobs_paused, is_read_only) "
        "ON public.connector_credentials TO agentic_hr_tenant_resolver;"
    )

    # 1. Keyset-paginated tenant discovery for Sheets sync fan-out
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.sheets_sync_due_tenant_ids(
            p_limit integer DEFAULT 100,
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
              AND EXISTS (
                  SELECT 1
                  FROM public.sheets_sync_queue q
                  WHERE q.tenant_id = t.id
                    AND (
                        (q.status = 'pending' AND q.scheduled_at <= CURRENT_TIMESTAMP)
                        OR (q.status = 'processing' AND q.lease_expires_at < CURRENT_TIMESTAMP)
                    )
              )
              AND EXISTS (
                  SELECT 1
                  FROM public.connector_credentials c
                  WHERE c.tenant_id = t.id
                    AND c.provider = 'google'
                    AND c.status = 'connected'
                    AND COALESCE(c.jobs_paused, false) = false
                    AND COALESCE(c.is_read_only, false) = false
              )
              AND EXISTS (
                  SELECT 1
                  FROM public.tenant_spreadsheets s
                  WHERE s.tenant_id = t.id
                    AND s.status = 'active'
              )
            ORDER BY t.id ASC
            LIMIT GREATEST(COALESCE(p_limit, 100), 1);
        $fn$;
        """
    )

    op.execute(
        "ALTER FUNCTION public.sheets_sync_due_tenant_ids(integer, uuid) "
        "OWNER TO agentic_hr_tenant_resolver;"
    )
    op.execute("REVOKE ALL ON FUNCTION public.sheets_sync_due_tenant_ids(integer, uuid) FROM PUBLIC;")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.sheets_sync_due_tenant_ids(integer, uuid) "
        "TO agentic_hr_app;"
    )

    # 2. Keyset-paginated tenant discovery for nightly Sheets drift reconcile
    #    (includes is_read_only=true credentials for detect-only reconciliation)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.sheets_reconcile_due_tenant_ids(
            p_limit integer DEFAULT 100,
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
              AND EXISTS (
                  SELECT 1
                  FROM public.connector_credentials c
                  WHERE c.tenant_id = t.id
                    AND c.provider = 'google'
                    AND c.status = 'connected'
                    AND COALESCE(c.jobs_paused, false) = false
              )
              AND EXISTS (
                  SELECT 1
                  FROM public.tenant_spreadsheets s
                  WHERE s.tenant_id = t.id
                    AND s.status = 'active'
                    AND s.purpose = 'employee_directory'
              )
            ORDER BY t.id ASC
            LIMIT GREATEST(COALESCE(p_limit, 100), 1);
        $fn$;
        """
    )

    op.execute(
        "ALTER FUNCTION public.sheets_reconcile_due_tenant_ids(integer, uuid) "
        "OWNER TO agentic_hr_tenant_resolver;"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.sheets_reconcile_due_tenant_ids(integer, uuid) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.sheets_reconcile_due_tenant_ids(integer, uuid) "
        "TO agentic_hr_app;"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public.sheets_reconcile_due_tenant_ids(integer, uuid);")
    op.execute("DROP FUNCTION IF EXISTS public.sheets_sync_due_tenant_ids(integer, uuid);")
    op.execute("REVOKE ALL ON TABLE public.connector_credentials FROM agentic_hr_tenant_resolver;")
    op.execute("REVOKE ALL ON TABLE public.sheets_sync_queue FROM agentic_hr_tenant_resolver;")
    op.execute("REVOKE ALL ON TABLE public.tenant_spreadsheets FROM agentic_hr_tenant_resolver;")
