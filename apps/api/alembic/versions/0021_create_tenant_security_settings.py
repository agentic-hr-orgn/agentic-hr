"""create tenant_security_settings table with forced rls and least privilege grants

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-04 18:10:00.000000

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
revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tenant_security_settings",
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
            unique=True,
        ),
        sa.Column(
            "maker_checker_enforced",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "updated_by",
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
    )

    op.create_index(
        "ix_tenant_security_settings_tenant_id",
        "tenant_security_settings",
        ["tenant_id"],
    )

    enable_rls("public.tenant_security_settings")
    create_tenant_rls_policies("public.tenant_security_settings")

    op.execute("ALTER TABLE public.tenant_security_settings OWNER TO agentic_hr_migrator;")
    op.execute("GRANT ALL ON TABLE public.tenant_security_settings TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.tenant_security_settings FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON TABLE public.tenant_security_settings TO agentic_hr_app;"
    )


def downgrade() -> None:
    drop_tenant_rls_policies("public.tenant_security_settings")
    disable_rls("public.tenant_security_settings")
    op.drop_index(
        "ix_tenant_security_settings_tenant_id",
        table_name="tenant_security_settings",
    )
    op.drop_table("tenant_security_settings")
