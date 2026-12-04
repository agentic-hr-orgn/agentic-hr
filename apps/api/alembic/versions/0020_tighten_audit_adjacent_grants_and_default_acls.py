"""tighten audit-adjacent table grants and revoke blanket default privileges

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-04 18:05:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FULL_DML_TABLES: tuple[str, ...] = (
    "memberships",
    "idempotency_keys",
    "connector_credentials",
    "sent_messages",
    "sheets_sync_queue",
    "sheets_drift_logs",
    "drive_files",
    "calendar_events",
    "departments",
    "employees",
    "employee_documents",
    "policy_documents",
    "onboarding_state",
    "notifications",
    "policy_document_pages",
    "policy_chunks",
    "policy_chunk_embeddings",
    "leave_types",
    "holidays",
    "work_week",
    "leave_balances",
    "leave_requests",
    "attendance",
    "attendance_month_locks",
    "chat_sessions",
    "tickets",
    "ticket_messages",
    "ticket_assignment_rules",
)

NON_DELETABLE_TABLES: tuple[str, ...] = (
    "approvals",
    "approval_revisions",
)

APPEND_ONLY_TABLES: tuple[str, ...] = (
    "audit_logs",
    "leave_ledger",
)

READ_ONLY_VIEWS: tuple[str, ...] = (
    "audit_log",
    "pub_employees",
    "pub_documents_expiring",
    "pub_attendance",
    "pub_leave",
    "pub_ticket_summary",
)

NON_DELETABLE_VIEWS: tuple[str, ...] = (
    "approval",
    "approval_revision",
)

FULL_DML_VIEWS: tuple[str, ...] = (
    "idempotency_key",
    "connector_credential",
    "sent_message",
    "sheets_sync_queue_item",
    "sheets_drift_log",
    "drive_file",
    "calendar_event",
)


def upgrade() -> None:
    # ---------------------------------------------------------
    # 1. Revoke blanket default table privileges (non-superuser safe)
    # ---------------------------------------------------------
    op.execute(
        """
        DO $do$
        BEGIN
            EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM agentic_hr_app';
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'postgres')
               AND pg_has_role(current_user, 'postgres', 'MEMBER') THEN
                EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON TABLES FROM agentic_hr_app';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'agentic_hr_migrator')
               AND pg_has_role(current_user, 'agentic_hr_migrator', 'MEMBER') THEN
                EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE agentic_hr_migrator IN SCHEMA public REVOKE ALL ON TABLES FROM agentic_hr_app';
            END IF;
        END
        $do$;
        """
    )

    # ---------------------------------------------------------
    # 2. Clean up init-db.sql-inherited grants on system/identity tables
    # ---------------------------------------------------------
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_tables
                WHERE schemaname = 'public' AND tablename = 'alembic_version'
            ) THEN
                EXECUTE 'REVOKE ALL ON TABLE public.alembic_version FROM agentic_hr_app';
            END IF;
        END
        $do$;
        """
    )

    op.execute("GRANT ALL ON TABLE public.roles TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.roles FROM agentic_hr_app;")
    op.execute("GRANT SELECT ON TABLE public.roles TO agentic_hr_app;")

    op.execute("GRANT ALL ON TABLE public.tenants TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.tenants FROM agentic_hr_app;")
    op.execute("GRANT SELECT ON TABLE public.tenants TO agentic_hr_app;")
    op.execute(
        "GRANT UPDATE (is_suspended, status, suspended_at, suspended_by, suspension_reason, updated_at) "
        "ON TABLE public.tenants TO agentic_hr_app;"
    )

    op.execute("GRANT ALL ON TABLE public.users TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.users FROM agentic_hr_app;")
    op.execute("GRANT SELECT ON TABLE public.users TO agentic_hr_app;")
    op.execute(
        "GRANT INSERT (id, clerk_user_id, email, name, created_at, updated_at) "
        "ON TABLE public.users TO agentic_hr_app;"
    )
    op.execute("GRANT UPDATE (name, updated_at) ON TABLE public.users TO agentic_hr_app;")

    # ---------------------------------------------------------
    # 3. Explicitly normalize Stage 0-7 tables and views
    # ---------------------------------------------------------
    for tbl in FULL_DML_TABLES:
        op.execute(f"GRANT ALL ON TABLE public.{tbl} TO agentic_hr_migrator;")
        op.execute(f"REVOKE ALL ON TABLE public.{tbl} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{tbl} TO agentic_hr_app;")

    for tbl in NON_DELETABLE_TABLES:
        op.execute(f"GRANT ALL ON TABLE public.{tbl} TO agentic_hr_migrator;")
        op.execute(f"REVOKE ALL ON TABLE public.{tbl} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE public.{tbl} TO agentic_hr_app;")

    for tbl in APPEND_ONLY_TABLES:
        op.execute(f"GRANT ALL ON TABLE public.{tbl} TO agentic_hr_migrator;")
        op.execute(f"REVOKE ALL ON TABLE public.{tbl} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT, INSERT ON TABLE public.{tbl} TO agentic_hr_app;")
        op.execute(f"REVOKE TRUNCATE ON TABLE public.{tbl} FROM agentic_hr_migrator, agentic_hr_app;")

    for view_name in READ_ONLY_VIEWS:
        op.execute(f"REVOKE ALL ON public.{view_name} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT ON public.{view_name} TO agentic_hr_app;")

    for view_name in NON_DELETABLE_VIEWS:
        op.execute(f"REVOKE ALL ON public.{view_name} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON public.{view_name} TO agentic_hr_app;")

    for view_name in FULL_DML_VIEWS:
        op.execute(f"REVOKE ALL ON public.{view_name} FROM agentic_hr_app;")
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{view_name} TO agentic_hr_app;")

    # ---------------------------------------------------------
    # 4. Tighten audit-adjacent tables (column-level UPDATE, zero DELETE/TRUNCATE)
    # ---------------------------------------------------------
    # chat_messages: runtime mutates only topic_tag and ticket_id (no updated_at column)
    op.execute("GRANT ALL ON TABLE public.chat_messages TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.chat_messages FROM agentic_hr_app;")
    op.execute("GRANT SELECT, INSERT ON TABLE public.chat_messages TO agentic_hr_app;")
    op.execute("GRANT UPDATE (topic_tag, ticket_id) ON TABLE public.chat_messages TO agentic_hr_app;")

    # answer_feedback: runtime upsert updates only rating, comment, topic_tag (no updated_at column)
    op.execute("GRANT ALL ON TABLE public.answer_feedback TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.answer_feedback FROM agentic_hr_app;")
    op.execute("GRANT SELECT, INSERT ON TABLE public.answer_feedback TO agentic_hr_app;")
    op.execute(
        "GRANT UPDATE (rating, comment, topic_tag) ON TABLE public.answer_feedback TO agentic_hr_app;"
    )

    # outbox_events (+ view outbox_event): publisher mutates only status, attempts,
    # next_attempt_at, processed_at, last_error (no updated_at column)
    op.execute("GRANT ALL ON TABLE public.outbox_events TO agentic_hr_migrator;")
    op.execute("REVOKE ALL ON TABLE public.outbox_events FROM agentic_hr_app;")
    op.execute("GRANT SELECT, INSERT ON TABLE public.outbox_events TO agentic_hr_app;")
    op.execute(
        "GRANT UPDATE (status, attempts, next_attempt_at, processed_at, last_error) "
        "ON TABLE public.outbox_events TO agentic_hr_app;"
    )

    op.execute("REVOKE ALL ON public.outbox_event FROM agentic_hr_app;")
    op.execute("GRANT SELECT, INSERT ON public.outbox_event TO agentic_hr_app;")
    op.execute(
        "GRANT UPDATE (status, attempts, next_attempt_at, processed_at, last_error) "
        "ON public.outbox_event TO agentic_hr_app;"
    )


def downgrade() -> None:
    # 1. Restore previous table/view grants on audit-adjacent tables
    op.execute("REVOKE ALL ON public.outbox_event FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.outbox_event TO agentic_hr_app;"
    )
    op.execute("REVOKE ALL ON TABLE public.outbox_events FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.outbox_events TO agentic_hr_app;"
    )

    op.execute("REVOKE ALL ON TABLE public.answer_feedback FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.answer_feedback TO agentic_hr_app;"
    )
    op.execute("REVOKE TRUNCATE ON TABLE public.answer_feedback FROM agentic_hr_app;")

    op.execute("REVOKE ALL ON TABLE public.chat_messages FROM agentic_hr_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.chat_messages TO agentic_hr_app;"
    )
    op.execute("REVOKE TRUNCATE ON TABLE public.chat_messages FROM agentic_hr_app;")

    # 2. Restore blanket default privileges (non-superuser safe)
    op.execute(
        """
        DO $do$
        BEGIN
            EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO agentic_hr_app';
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'postgres')
               AND pg_has_role(current_user, 'postgres', 'MEMBER') THEN
                EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO agentic_hr_app';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'agentic_hr_migrator')
               AND pg_has_role(current_user, 'agentic_hr_migrator', 'MEMBER') THEN
                EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE agentic_hr_migrator IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO agentic_hr_app';
            END IF;
        END
        $do$;
        """
    )
