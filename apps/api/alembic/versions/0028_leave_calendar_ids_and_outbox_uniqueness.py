"""add leave_requests.calendar_event_ids and partial unique leave outbox index

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-18 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.db.migration_helpers import create_index_concurrently, drop_index_concurrently

# revision identifiers, used by Alembic.
revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "leave_requests",
        sa.Column(
            "calendar_event_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    op.execute(
        """
        UPDATE public.leave_requests
        SET calendar_event_ids = jsonb_build_array(calendar_event_id)
        WHERE calendar_event_id IS NOT NULL
          AND calendar_event_ids = '[]'::jsonb;
        """
    )

    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   ROW_NUMBER() OVER (
                       PARTITION BY tenant_id, event_type, (event_payload->>'leave_request_id')
                       ORDER BY created_at ASC, id ASC
                   ) AS rn
            FROM public.outbox_events
            WHERE event_payload ? 'leave_request_id'
              AND (event_type LIKE 'leave.%' OR event_type LIKE 'calendar.event.%')
              AND event_type <> 'leave.duplicate_suppressed'
        )
        UPDATE public.outbox_events AS o
        SET event_type = 'leave.duplicate_suppressed',
            status = CASE
                WHEN o.status IN ('pending', 'processing') THEN 'published'
                ELSE o.status
            END,
            processed_at = CASE
                WHEN o.status IN ('pending', 'processing') THEN COALESCE(o.processed_at, NOW())
                ELSE o.processed_at
            END
        FROM ranked
        WHERE o.id = ranked.id
          AND ranked.rn > 1;
        """
    )

    create_index_concurrently(
        "uq_outbox_leave_event_once",
        "outbox_events",
        ["tenant_id", "event_type", sa.text("(event_payload->>'leave_request_id')")],
        unique=True,
        where=(
            "event_payload ? 'leave_request_id' "
            "AND (event_type LIKE 'leave.%' OR event_type LIKE 'calendar.event.%') "
            "AND event_type <> 'leave.duplicate_suppressed'"
        ),
    )


def downgrade() -> None:
    drop_index_concurrently("uq_outbox_leave_event_once")
    op.drop_column("leave_requests", "calendar_event_ids")
