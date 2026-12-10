"""create tenant_spreadsheets registry and sheets_sync_queue lease/key columns

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-09 15:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.db.rls import (
    create_tenant_rls_policies,
    disable_rls,
    drop_tenant_rls_policies,
    enable_rls,
)

# revision identifiers, used by Alembic.
revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---------------------------------------------------------
    # 1. Create 'tenant_spreadsheets' registry table (Forced RLS)
    # ---------------------------------------------------------
    op.create_table(
        "tenant_spreadsheets",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "credential_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("connector_credentials.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("spreadsheet_id", sa.Text(), nullable=False),
        sa.Column("sheet_name", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "purpose IN ('employee_directory', 'leave_tracker', 'attendance')",
            name="chk_tenant_spreadsheets_purpose",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'archived')",
            name="chk_tenant_spreadsheets_status",
        ),
    )

    op.create_index(
        "ix_tenant_spreadsheets_tenant_id",
        "tenant_spreadsheets",
        ["tenant_id"],
    )
    op.create_index(
        "uq_tenant_spreadsheets_active_purpose",
        "tenant_spreadsheets",
        ["tenant_id", "purpose"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    enable_rls("public.tenant_spreadsheets")
    create_tenant_rls_policies("public.tenant_spreadsheets")

    op.execute("ALTER TABLE public.tenant_spreadsheets OWNER TO agentic_hr_migrator;")
    op.execute("GRANT ALL ON TABLE public.tenant_spreadsheets TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.tenant_spreadsheets FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON TABLE public.tenant_spreadsheets TO agentic_hr_app;"
    )

    # ---------------------------------------------------------
    # 2. Alter 'sheets_sync_queue' for nullable spreadsheet_id,
    #    purpose/row_key, and lease-based claiming
    # ---------------------------------------------------------
    op.alter_column(
        "sheets_sync_queue",
        "spreadsheet_id",
        existing_type=sa.String(length=255),
        nullable=True,
    )
    op.add_column("sheets_sync_queue", sa.Column("purpose", sa.Text(), nullable=True))
    op.add_column("sheets_sync_queue", sa.Column("row_key", sa.Text(), nullable=True))
    op.add_column(
        "sheets_sync_queue",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sheets_sync_queue",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sheets_sync_queue",
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "chk_sheets_sync_queue_purpose",
        "sheets_sync_queue",
        "purpose IS NULL OR purpose IN ('employee_directory', 'leave_tracker', 'attendance')",
    )

    # Backfill existing rows: strip placeholder IDs and populate purpose + null-safe row_key
    op.execute(
        """
        UPDATE public.sheets_sync_queue
        SET spreadsheet_id = NULL
        WHERE spreadsheet_id LIKE 'default_%'
           OR spreadsheet_id LIKE 'fake_sheet_%';
        """
    )
    op.execute(
        """
        UPDATE public.sheets_sync_queue
        SET purpose = CASE
            WHEN lower(COALESCE(sheet_name, '')) IN ('leave tracker', 'leave')
                 OR entity_type = 'leave_request'
                THEN 'leave_tracker'
            WHEN lower(COALESCE(sheet_name, '')) = 'attendance'
                 OR entity_type LIKE 'attendance%'
                THEN 'attendance'
            ELSE 'employee_directory'
        END
        WHERE purpose IS NULL;
        """
    )
    op.execute(
        """
        UPDATE public.sheets_sync_queue
        SET row_key = COALESCE(entity_type, 'employee') || ':' || COALESCE(entity_id, id::text)
        WHERE row_key IS NULL;
        """
    )

    op.create_index(
        "ix_sheets_sync_queue_tenant_status_sched",
        "sheets_sync_queue",
        ["tenant_id", "status", "scheduled_at"],
    )
    op.create_index(
        "ix_sheets_sync_queue_tenant_row_key",
        "sheets_sync_queue",
        ["tenant_id", "row_key"],
    )


def downgrade() -> None:
    op.drop_index("ix_sheets_sync_queue_tenant_row_key", table_name="sheets_sync_queue")
    op.drop_index("ix_sheets_sync_queue_tenant_status_sched", table_name="sheets_sync_queue")
    op.drop_constraint("chk_sheets_sync_queue_purpose", "sheets_sync_queue", type_="check")
    op.drop_column("sheets_sync_queue", "attempts")
    op.drop_column("sheets_sync_queue", "lease_expires_at")
    op.drop_column("sheets_sync_queue", "claimed_at")
    op.drop_column("sheets_sync_queue", "row_key")
    op.drop_column("sheets_sync_queue", "purpose")

    op.execute(
        """
        UPDATE public.sheets_sync_queue
        SET spreadsheet_id = 'unassigned_legacy'
        WHERE spreadsheet_id IS NULL;
        """
    )
    op.alter_column(
        "sheets_sync_queue",
        "spreadsheet_id",
        existing_type=sa.String(length=255),
        nullable=False,
    )

    drop_tenant_rls_policies("public.tenant_spreadsheets")
    disable_rls("public.tenant_spreadsheets")
    op.drop_index("uq_tenant_spreadsheets_active_purpose", table_name="tenant_spreadsheets")
    op.drop_index("ix_tenant_spreadsheets_tenant_id", table_name="tenant_spreadsheets")
    op.drop_table("tenant_spreadsheets")
