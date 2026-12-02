"""harden users_select_policy rls by removing dev-only email branch

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-02 17:05:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP POLICY IF EXISTS users_select_policy ON public.users;")
    op.execute("""
    CREATE POLICY users_select_policy ON public.users
    FOR SELECT
    USING (
        EXISTS (
            SELECT 1 FROM public.memberships m
            WHERE m.user_id = users.id
              AND m.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        )
        OR
        (
            clerk_user_id = NULLIF(current_setting('app.clerk_user_id', true), '')
            AND NULLIF(current_setting('app.clerk_user_id', true), '') IS NOT NULL
        )
    );
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS users_select_policy ON public.users;")
    op.execute("""
    CREATE POLICY users_select_policy ON public.users
    FOR SELECT
    USING (
        EXISTS (
            SELECT 1 FROM public.memberships m
            WHERE m.user_id = users.id
              AND m.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        )
        OR
        (
            (
                clerk_user_id = NULLIF(current_setting('app.clerk_user_id', true), '')
                OR email = NULLIF(current_setting('app.clerk_user_id', true), '')
            )
            AND NULLIF(current_setting('app.clerk_user_id', true), '') IS NOT NULL
        )
    );
    """)
