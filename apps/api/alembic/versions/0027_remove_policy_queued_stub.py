"""remove queued_stub from policy_documents.ingestion_status check constraint

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-13 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE public.policy_documents "
        "SET ingestion_status = 'queued' "
        "WHERE ingestion_status = 'queued_stub';"
    )
    op.drop_constraint(
        "ck_policy_documents_ingestion_status",
        "policy_documents",
        type_="check",
    )
    op.create_check_constraint(
        "ck_policy_documents_ingestion_status",
        "policy_documents",
        "ingestion_status IN ('queued', 'processing', 'needs_review', 'indexed', 'failed')",
    )
    op.alter_column(
        "policy_documents",
        "ingestion_status",
        existing_type=sa.String(length=32),
        server_default="queued",
        existing_nullable=False,
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_policy_documents_ingestion_status",
        "policy_documents",
        type_="check",
    )
    op.create_check_constraint(
        "ck_policy_documents_ingestion_status",
        "policy_documents",
        "ingestion_status IN "
        "('queued_stub', 'queued', 'processing', 'needs_review', 'indexed', 'failed')",
    )
    op.alter_column(
        "policy_documents",
        "ingestion_status",
        existing_type=sa.String(length=32),
        server_default="queued",
        existing_nullable=False,
    )
