"""object storage checksums and encryption columns

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-10 19:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Add content_sha256 and storage_encryption to public.employee_documents
    op.add_column(
        "employee_documents",
        sa.Column("content_sha256", sa.CHAR(length=64), nullable=True),
    )
    op.add_column(
        "employee_documents",
        sa.Column(
            "storage_encryption",
            sa.Text(),
            server_default=sa.text("'none'"),
            nullable=False,
        ),
    )
    op.drop_constraint(
        "ck_employee_documents_storage_provider",
        "employee_documents",
        type_="check",
    )
    op.create_check_constraint(
        "ck_employee_documents_storage_provider",
        "employee_documents",
        "storage_provider IN ('local', 'google_drive', 's3', 'gcs', 'memory')",
    )
    op.create_check_constraint(
        "ck_employee_documents_storage_encryption",
        "employee_documents",
        "storage_encryption IN ('none', 'app_aes256gcm')",
    )

    # 2. Add content_sha256, storage_encryption, and CHECK constraints to public.policy_documents
    op.add_column(
        "policy_documents",
        sa.Column("content_sha256", sa.CHAR(length=64), nullable=True),
    )
    op.add_column(
        "policy_documents",
        sa.Column(
            "storage_encryption",
            sa.Text(),
            server_default=sa.text("'none'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_policy_documents_storage_provider",
        "policy_documents",
        "storage_provider IN ('local', 'google_drive', 's3', 'gcs', 'memory')",
    )
    op.create_check_constraint(
        "ck_policy_documents_storage_encryption",
        "policy_documents",
        "storage_encryption IN ('none', 'app_aes256gcm')",
    )


def downgrade() -> None:
    # 1. Revert public.policy_documents constraints and columns
    op.drop_constraint(
        "ck_policy_documents_storage_encryption",
        "policy_documents",
        type_="check",
    )
    op.drop_constraint(
        "ck_policy_documents_storage_provider",
        "policy_documents",
        type_="check",
    )
    op.drop_column("policy_documents", "storage_encryption")
    op.drop_column("policy_documents", "content_sha256")

    # 2. Revert public.employee_documents constraints and columns
    op.drop_constraint(
        "ck_employee_documents_storage_encryption",
        "employee_documents",
        type_="check",
    )
    op.drop_constraint(
        "ck_employee_documents_storage_provider",
        "employee_documents",
        type_="check",
    )
    op.create_check_constraint(
        "ck_employee_documents_storage_provider",
        "employee_documents",
        "storage_provider IN ('local', 'google_drive')",
    )
    op.drop_column("employee_documents", "storage_encryption")
    op.drop_column("employee_documents", "content_sha256")
