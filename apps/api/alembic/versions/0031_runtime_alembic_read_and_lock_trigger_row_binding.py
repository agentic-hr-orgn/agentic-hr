"""grant runtime read-only alembic_version and row-bind attendance lock trigger approvals

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-30 18:45:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROW_BOUND_TRIGGER_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.enforce_attendance_month_lock()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $fn$
DECLARE
    v_guc text;
    v_tenant_id uuid;
    v_employee_id uuid;
    v_attendance_date date;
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
    --    and strict row binding to approval payload (tenant_id, employee_id, attendance_date).
    v_tenant_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END;
    v_employee_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.employee_id ELSE NEW.employee_id END;
    v_attendance_date := CASE WHEN TG_OP = 'DELETE' THEN OLD.attendance_date ELSE NEW.attendance_date END;
    v_guc := NULLIF(pg_catalog.btrim(pg_catalog.current_setting('app.post_lock_approval_id', true)), '');
    IF v_guc IS NOT NULL
       AND v_guc ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    THEN
        IF TG_OP <> 'UPDATE' OR (
            NEW.tenant_id = OLD.tenant_id
            AND NEW.employee_id = OLD.employee_id
            AND NEW.attendance_date = OLD.attendance_date
        ) THEN
            SELECT EXISTS (
                SELECT 1
                FROM public.approvals a
                WHERE a.id = v_guc::uuid
                  AND a.tenant_id = v_tenant_id
                  AND a.approval_type = 'attendance.post_lock_edit'
                  AND a.status = 'approved'
                  AND pg_catalog.jsonb_typeof(a.payload) = 'object'
                  AND pg_catalog.lower(COALESCE(a.payload->>'employee_id', '')) = v_employee_id::text
                  AND COALESCE(a.payload->>'attendance_date', '') = pg_catalog.to_char(v_attendance_date, 'YYYY-MM-DD')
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

_LEGACY_0030_TRIGGER_FUNCTION_SQL = """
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
    # 1. Grant read-only SELECT on public.alembic_version to agentic_hr_app so API/worker
    #    runtime and preflight checks never require MIGRATION_DATABASE_URL.
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_catalog.pg_tables
                WHERE schemaname = 'public' AND tablename = 'alembic_version'
            ) THEN
                EXECUTE 'REVOKE ALL ON TABLE public.alembic_version FROM agentic_hr_app';
                EXECUTE 'GRANT SELECT ON TABLE public.alembic_version TO agentic_hr_app';
            END IF;
        END
        $do$;
        """
    )

    # 2. Tighten enforce_attendance_month_lock() to bind approvals strictly to
    #    (tenant_id, employee_id, attendance_date).
    op.execute(_ROW_BOUND_TRIGGER_FUNCTION_SQL)


def downgrade() -> None:
    # 1. Restore 0030 trigger function definition.
    op.execute(_LEGACY_0030_TRIGGER_FUNCTION_SQL)

    # 2. Revoke runtime SELECT on public.alembic_version.
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_catalog.pg_tables
                WHERE schemaname = 'public' AND tablename = 'alembic_version'
            ) THEN
                EXECUTE 'REVOKE ALL ON TABLE public.alembic_version FROM agentic_hr_app';
            END IF;
        END
        $do$;
        """
    )
