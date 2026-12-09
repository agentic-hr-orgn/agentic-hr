"""expand sent_messages status check constraint for durable 3-phase email intent

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-09 14:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE public.sent_messages DROP CONSTRAINT IF EXISTS chk_sent_messages_status;"
    )
    op.execute(
        "ALTER TABLE public.sent_messages ADD CONSTRAINT chk_sent_messages_status "
        "CHECK (status IN ("
        "'sending', 'sent', 'deferred', 'unknown', "
        "'bounced', 'hard_bounced', 'soft_bounced', 'failed', "
        "'queued', 'pending', 'delivered'"
        "));"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE public.sent_messages "
        "SET status = 'failed' "
        "WHERE status NOT IN ('sent', 'bounced', 'failed');"
    )
    op.execute(
        "ALTER TABLE public.sent_messages DROP CONSTRAINT IF EXISTS chk_sent_messages_status;"
    )
    op.execute(
        "ALTER TABLE public.sent_messages ADD CONSTRAINT chk_sent_messages_status "
        "CHECK (status IN ('sent', 'bounced', 'failed'));"
    )
