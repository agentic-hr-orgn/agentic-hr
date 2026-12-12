"""add dedupe_key and partial unique index on public.tickets for abstention deduplication

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-12 00:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tickets", sa.Column("dedupe_key", sa.Text(), nullable=True))
    op.create_index(
        "uq_tickets_open_dedupe",
        "tickets",
        ["tenant_id", "requester_user_id", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text(
            "dedupe_key IS NOT NULL AND status IN ('open', 'in_progress', 'waiting_on_employee')"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_tickets_open_dedupe", table_name="tickets")
    op.drop_column("tickets", "dedupe_key")
