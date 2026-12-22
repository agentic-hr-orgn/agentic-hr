"""attendance lock trigger, append-only month locks, unique tenant user link, and trigram search indexes

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-22 15:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.db.migration_helpers import create_index_concurrently, drop_index_concurrently

# revision identifiers, used by Alembic.
revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TRIGGER_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.enforce_attendance_month_lock()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $fn$
DECLARE
    v_guc text;
    v_tenant_id uuid;
    v_post_lock_ok boolean := false;
    v_is_lock_transition boolean := false;
    v_month_locked boolean := false;
BEGIN
    -- 1. Exempt migration/maintenance roles (matching 0017 leave_ledger trigger pattern)
    IF current_user <> 'agentic_hr_app' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;

    -- 2. Safe GUC validation (strict UUID regex BEFORE ::uuid cast so malformed GUCs never raise 22P02)
    v_tenant_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END;
    v_guc := NULLIF(pg_catalog.btrim(pg_catalog.current_setting('app.post_lock_approval_id', true)), '');
    IF v_guc IS NOT NULL
       AND v_guc ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    THEN
        IF TG_OP <> 'UPDATE' OR NEW.tenant_id = OLD.tenant_id THEN
            SELECT EXISTS (
                SELECT 1
                FROM public.approvals a
                WHERE a.id = v_guc::uuid
                  AND a.tenant_id = v_tenant_id
                  AND a.approval_type = 'attendance.post_lock_edit'
                  AND a.status = 'approved'
            ) INTO v_post_lock_ok;
        END IF;
    END IF;

    -- 3. Pure lock transition allowance (false -> true with zero non-timestamp column mutations)
    IF TG_OP = 'UPDATE' THEN
        v_is_lock_transition := (
            OLD.locked IS FALSE
            AND NEW.locked IS TRUE
            AND (pg_catalog.to_jsonb(NEW) - 'locked' - 'updated_at')
                = (pg_catalog.to_jsonb(OLD) - 'locked' - 'updated_at')
        );
        IF OLD.locked IS FALSE AND NEW.locked IS TRUE AND NOT v_is_lock_transition AND NOT v_post_lock_ok THEN
            RAISE EXCEPTION 'ATTENDANCE_LOCKED' USING ERRCODE = '55000';
        END IF;
    END IF;

    -- 4. Locked row protection (UPDATE / DELETE)
    IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.locked IS TRUE AND NOT v_post_lock_ok THEN
        RAISE EXCEPTION 'ATTENDANCE_LOCKED' USING ERRCODE = '55000';
    END IF;

    -- 5. Locked month protection against INSERT, UPDATE (both OLD and NEW dates), and DELETE
    IF TG_OP = 'DELETE' THEN
        SELECT EXISTS (
            SELECT 1
            FROM public.attendance_month_locks l
            WHERE l.tenant_id = OLD.tenant_id
              AND l.year_month = pg_catalog.to_char(OLD.attendance_date, 'YYYY-MM')
        ) INTO v_month_locked;
        IF v_month_locked AND NOT v_post_lock_ok THEN
            RAISE EXCEPTION 'ATTENDANCE_LOCKED' USING ERRCODE = '55000';
        END IF;
        RETURN OLD;
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM public.attendance_month_locks l
        WHERE (l.tenant_id = NEW.tenant_id AND l.year_month = pg_catalog.to_char(NEW.attendance_date, 'YYYY-MM'))
           OR (
               TG_OP = 'UPDATE'
               AND l.tenant_id = OLD.tenant_id
               AND l.year_month = pg_catalog.to_char(OLD.attendance_date, 'YYYY-MM')
           )
    ) INTO v_month_locked;

    IF v_month_locked AND NOT v_post_lock_ok AND NOT v_is_lock_transition THEN
        RAISE EXCEPTION 'ATTENDANCE_LOCKED' USING ERRCODE = '55000';
    END IF;

    RETURN NEW;
END;
$fn$;
"""


def upgrade() -> None:
    # 1. Fail fast (counts only, zero PII) if duplicate (tenant_id, user_id) links exist
    op.execute(
        """
        DO $do$
        DECLARE
            v_dup_groups bigint;
            v_dup_rows bigint;
        BEGIN
            SELECT COUNT(*), COALESCE(SUM(cnt), 0)
            INTO v_dup_groups, v_dup_rows
            FROM (
                SELECT tenant_id, user_id, COUNT(*) AS cnt
                FROM public.employees
                WHERE user_id IS NOT NULL
                GROUP BY tenant_id, user_id
                HAVING COUNT(*) > 1
            ) dup;
            IF v_dup_groups > 0 THEN
                RAISE EXCEPTION
                    'Duplicate non-null (tenant_id, user_id) employee links found: duplicate_groups=%, duplicate_rows=%',
                    v_dup_groups, v_dup_rows
                    USING ERRCODE = '23505';
            END IF;
        END
        $do$;
        """
    )

    # 2. Ensure pg_trgm is present (already enabled in 0016; preserved on downgrade)
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # 3. Install DB-level attendance month-lock trigger on public.attendance
    op.execute(_TRIGGER_FUNCTION_SQL)
    op.execute("DROP TRIGGER IF EXISTS trg_enforce_attendance_month_lock ON public.attendance;")
    op.execute(
        """
        CREATE TRIGGER trg_enforce_attendance_month_lock
        BEFORE INSERT OR UPDATE OR DELETE ON public.attendance
        FOR EACH ROW
        EXECUTE FUNCTION public.enforce_attendance_month_lock();
        """
    )

    # 4. Enforce append-only grants on public.attendance_month_locks (SELECT, INSERT only)
    op.execute(
        "REVOKE UPDATE, DELETE ON TABLE public.attendance_month_locks FROM agentic_hr_app;"
    )

    # 5. Build unique partial user link index and GIN trigram search indexes concurrently
    create_index_concurrently(
        "uq_employees_tenant_user",
        "employees",
        ["tenant_id", "user_id"],
        unique=True,
        where="user_id IS NOT NULL",
    )
    create_index_concurrently(
        "ix_employees_full_name_trgm",
        "employees",
        [sa.text("full_name gin_trgm_ops")],
        using="gin",
    )
    create_index_concurrently(
        "ix_employees_email_trgm",
        "employees",
        [sa.text("email gin_trgm_ops")],
        using="gin",
    )
    create_index_concurrently(
        "ix_employees_employee_code_trgm",
        "employees",
        [sa.text("employee_code gin_trgm_ops")],
        using="gin",
    )
    create_index_concurrently(
        "ix_employees_job_title_trgm",
        "employees",
        [sa.text("job_title gin_trgm_ops")],
        using="gin",
    )
    create_index_concurrently(
        "ix_departments_name_trgm",
        "departments",
        [sa.text("name gin_trgm_ops")],
        using="gin",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_departments_name_trgm")
    drop_index_concurrently("ix_employees_job_title_trgm")
    drop_index_concurrently("ix_employees_employee_code_trgm")
    drop_index_concurrently("ix_employees_email_trgm")
    drop_index_concurrently("ix_employees_full_name_trgm")
    drop_index_concurrently("uq_employees_tenant_user")

    op.execute(
        "GRANT UPDATE, DELETE ON TABLE public.attendance_month_locks TO agentic_hr_app;"
    )
    op.execute("DROP TRIGGER IF EXISTS trg_enforce_attendance_month_lock ON public.attendance;")
    op.execute("DROP FUNCTION IF EXISTS public.enforce_attendance_month_lock();")
