"""add recruitment_pipeline purpose to tenant_spreadsheets and sheets_sync_queue

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-31 15:45:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "DROP CONSTRAINT IF EXISTS chk_tenant_spreadsheets_purpose;"
    )
    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "ADD CONSTRAINT chk_tenant_spreadsheets_purpose "
        "CHECK (purpose IN ('employee_directory', 'leave_tracker', 'attendance', 'recruitment_pipeline')) "
        "NOT VALID;"
    )
    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "VALIDATE CONSTRAINT chk_tenant_spreadsheets_purpose;"
    )

    op.execute(
        "ALTER TABLE public.sheets_sync_queue "
        "DROP CONSTRAINT IF EXISTS chk_sheets_sync_queue_purpose;"
    )
    op.execute(
        "ALTER TABLE public.sheets_sync_queue "
        "ADD CONSTRAINT chk_sheets_sync_queue_purpose "
        "CHECK (purpose IS NULL OR purpose IN ('employee_directory', 'leave_tracker', 'attendance', 'recruitment_pipeline')) "
        "NOT VALID;"
    )
    op.execute(
        "ALTER TABLE public.sheets_sync_queue VALIDATE CONSTRAINT chk_sheets_sync_queue_purpose;"
    )


def downgrade() -> None:
    # agentic_hr_migrator is NOBYPASSRLS; temporarily relax FORCE ROW LEVEL SECURITY within this
    # DDL transaction so any scratch-DB 'recruitment_pipeline' rows across tenants are deleted
    # before restoring the 3-value CHECK constraints.
    op.execute("ALTER TABLE public.sheets_sync_queue NO FORCE ROW LEVEL SECURITY;")
    op.execute("DELETE FROM public.sheets_sync_queue WHERE purpose = 'recruitment_pipeline';")
    op.execute("ALTER TABLE public.sheets_sync_queue FORCE ROW LEVEL SECURITY;")

    op.execute("ALTER TABLE public.tenant_spreadsheets NO FORCE ROW LEVEL SECURITY;")
    op.execute("DELETE FROM public.tenant_spreadsheets WHERE purpose = 'recruitment_pipeline';")
    op.execute("ALTER TABLE public.tenant_spreadsheets FORCE ROW LEVEL SECURITY;")

    op.execute(
        "ALTER TABLE public.sheets_sync_queue "
        "DROP CONSTRAINT IF EXISTS chk_sheets_sync_queue_purpose;"
    )
    op.execute(
        "ALTER TABLE public.sheets_sync_queue "
        "ADD CONSTRAINT chk_sheets_sync_queue_purpose "
        "CHECK (purpose IS NULL OR purpose IN ('employee_directory', 'leave_tracker', 'attendance')) "
        "NOT VALID;"
    )
    op.execute(
        "ALTER TABLE public.sheets_sync_queue VALIDATE CONSTRAINT chk_sheets_sync_queue_purpose;"
    )

    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "DROP CONSTRAINT IF EXISTS chk_tenant_spreadsheets_purpose;"
    )
    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "ADD CONSTRAINT chk_tenant_spreadsheets_purpose "
        "CHECK (purpose IN ('employee_directory', 'leave_tracker', 'attendance')) "
        "NOT VALID;"
    )
    op.execute(
        "ALTER TABLE public.tenant_spreadsheets "
        "VALIDATE CONSTRAINT chk_tenant_spreadsheets_purpose;"
    )
