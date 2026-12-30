"""
Paired Regression & Adversarial Tests for PostgreSQL Least-Privilege Grants (P2-06).
Verifies live role_table_grants, column_privileges, pg_default_acl, audit-adjacent
table immutability, and fail-closed default privileges on newly created tables.
"""

import uuid

import asyncpg
import pytest

from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    get_app_connection,
    get_contexted_connection,
)


@pytest.mark.asyncio
async def test_01_live_role_table_and_column_grants_hardened() -> None:
    """
    Asserts agentic_hr_app holds zero TRUNCATE, zero blanket default privileges,
    append-only grants on audit_logs/leave_ledger, and strict column-level UPDATE
    allowlists on chat_messages, answer_feedback, outbox_events, and tenants.
    """
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        # 1. Zero TRUNCATE on any relation for agentic_hr_app
        trunc_rows = await conn.fetch(
            """
            SELECT table_name
            FROM information_schema.role_table_grants
            WHERE grantee = 'agentic_hr_app'
              AND privilege_type = 'TRUNCATE';
            """
        )
        assert trunc_rows == [], (
            f"Unexpected TRUNCATE grants: {[r['table_name'] for r in trunc_rows]}"
        )

        # 2. Helper to read table-level privileges
        async def _table_privs(tbl: str) -> set[str]:
            rows = await conn.fetch(
                """
                SELECT privilege_type
                FROM information_schema.role_table_grants
                WHERE grantee = 'agentic_hr_app'
                  AND table_schema = 'public'
                  AND table_name = $1;
                """,
                tbl,
            )
            return {r["privilege_type"] for r in rows}

        async def _col_update_privs(tbl: str) -> set[str]:
            rows = await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.column_privileges
                WHERE grantee = 'agentic_hr_app'
                  AND table_schema = 'public'
                  AND table_name = $1
                  AND privilege_type = 'UPDATE';
                """,
                tbl,
            )
            return {r["column_name"] for r in rows}

        # Append-only tables: strictly INSERT + SELECT
        assert await _table_privs("audit_logs") == {"INSERT", "SELECT"}
        assert await _table_privs("leave_ledger") == {"INSERT", "SELECT"}
        assert await _table_privs("attendance_month_locks") == {"INSERT", "SELECT"}

        # Audit-adjacent tables: NO DELETE, NO table-wide UPDATE, exact UPDATE column allowlist
        assert await _table_privs("chat_messages") == {"INSERT", "SELECT"}
        assert await _col_update_privs("chat_messages") == {"topic_tag", "ticket_id"}

        assert await _table_privs("answer_feedback") == {"INSERT", "SELECT"}
        assert await _col_update_privs("answer_feedback") == {"rating", "comment", "topic_tag"}

        assert await _table_privs("outbox_events") == {"INSERT", "SELECT"}
        assert await _col_update_privs("outbox_events") == {
            "status",
            "attempts",
            "next_attempt_at",
            "processed_at",
            "last_error",
        }
        assert await _table_privs("outbox_event") == {"INSERT", "SELECT"}
        assert await _col_update_privs("outbox_event") == {
            "status",
            "attempts",
            "next_attempt_at",
            "processed_at",
            "last_error",
        }

        # System & tenancy tables tightened (Migration 0031 grants SELECT-only on alembic_version)
        assert await _table_privs("alembic_version") == {"SELECT"}
        assert await _table_privs("roles") == {"SELECT"}
        assert await _table_privs("tenants") == {"SELECT"}
        assert await _col_update_privs("tenants") == {
            "is_suspended",
            "status",
            "suspended_at",
            "suspended_by",
            "suspension_reason",
            "updated_at",
        }

        # Maker-checker settings & tenant_spreadsheets tables: NO DELETE, NO TRUNCATE
        assert await _table_privs("tenant_security_settings") == {"INSERT", "SELECT", "UPDATE"}
        assert await _table_privs("tenant_spreadsheets") == {"INSERT", "SELECT", "UPDATE"}

        # Stage 8 Recruitment tables (Migration 0032): explicit least-privilege grants
        for tbl in (
            "jobs",
            "job_postings",
            "candidates",
            "applications",
            "interviews",
            "code_tests",
            "ingestion_failures",
            "interview_checkpoints",
        ):
            assert await _table_privs(tbl) == {"DELETE", "INSERT", "SELECT", "UPDATE"}, (
                f"Unexpected privileges on Stage 8 table {tbl}"
            )
        for tbl in (
            "scorecards",
            "candidate_portal_tokens",
            "candidate_merge_suggestions",
        ):
            assert await _table_privs(tbl) == {"INSERT", "SELECT", "UPDATE"}, (
                f"Unexpected privileges on non-deletable Stage 8 table {tbl}"
            )
        assert await _table_privs("pub_recruitment_funnel") == {"SELECT"}

        # Migration 0024 & 0029 SECURITY DEFINER fan-out functions: EXECUTE granted ONLY to agentic_hr_app
        for fn_name in (
            "sheets_sync_due_tenant_ids",
            "sheets_reconcile_due_tenant_ids",
            "active_tenant_ids_page",
        ):
            app_can_exec = await conn.fetchval(
                "SELECT has_function_privilege('agentic_hr_app', $1, 'EXECUTE');",
                f"public.{fn_name}(integer, uuid)",
            )
            public_can_exec = await conn.fetchval(
                "SELECT has_function_privilege('public', $1, 'EXECUTE');",
                f"public.{fn_name}(integer, uuid)",
            )
            assert app_can_exec is True, f"agentic_hr_app missing EXECUTE on {fn_name}"
            assert public_can_exec is False, f"PUBLIC unexpectedly has EXECUTE on {fn_name}"

        # Migration 0032 SECURITY DEFINER resolvers: EXECUTE granted ONLY to agentic_hr_app
        for fn_sig in (
            "public.resolve_candidate_portal_token(text)",
            "public.resolve_job_posting_tracking(text)",
        ):
            app_can_exec = await conn.fetchval(
                "SELECT has_function_privilege('agentic_hr_app', $1, 'EXECUTE');",
                fn_sig,
            )
            public_can_exec = await conn.fetchval(
                "SELECT has_function_privilege('public', $1, 'EXECUTE');",
                fn_sig,
            )
            assert app_can_exec is True, f"agentic_hr_app missing EXECUTE on {fn_sig}"
            assert public_can_exec is False, f"PUBLIC unexpectedly has EXECUTE on {fn_sig}"

        # 3. pg_default_acl must hold zero agentic_hr_app table grants for postgres or migrator
        default_acl_rows = await conn.fetch(
            """
            SELECT r.rolname AS owner_role, d.defaclacl::text AS acl
            FROM pg_default_acl d
            JOIN pg_roles r ON r.oid = d.defaclrole
            LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
            WHERE d.defaclobjtype = 'r'
              AND (n.nspname = 'public' OR n.nspname IS NULL)
              AND r.rolname IN ('postgres', 'agentic_hr_migrator');
            """
        )
        for row in default_acl_rows:
            assert "agentic_hr_app=" not in (row["acl"] or ""), (
                f"Blanket default privilege still present for {row['owner_role']}: {row['acl']}"
            )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_02_chat_messages_content_update_and_delete_blocked_for_app(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Direct SQL adversarial check: executing UPDATE on immutable content or DELETE
    on public.chat_messages as agentic_hr_app raises InsufficientPrivilegeError.
    """
    ctx = isolation_context
    acme = ctx.company_a
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    session_id = uuid.uuid4()
    msg_id = uuid.uuid4()

    try:
        await admin_conn.execute(
            """
            INSERT INTO public.chat_sessions (id, tenant_id, user_id, title, language)
            VALUES ($1, $2::uuid, $3::uuid, 'Grant Probe Session', 'en');
            """,
            session_id,
            acme.tenant_id,
            acme.owner.user_id,
        )
        await admin_conn.execute(
            """
            INSERT INTO public.chat_messages (id, tenant_id, session_id, role, content, language)
            VALUES ($1, $2::uuid, $3::uuid, 'assistant', 'Original grounded answer', 'en');
            """,
            msg_id,
            acme.tenant_id,
            session_id,
        )

        app_conn = await get_contexted_connection(acme.tenant_id, acme.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn.execute(
                    "UPDATE public.chat_messages SET content = 'tampered' WHERE id = $1::uuid;",
                    msg_id,
                )
        finally:
            await app_conn.close()

        app_conn_del = await get_contexted_connection(acme.tenant_id, acme.owner.clerk_user_id)
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn_del.execute(
                    "DELETE FROM public.chat_messages WHERE id = $1::uuid;",
                    msg_id,
                )
        finally:
            await app_conn_del.close()
    finally:
        await admin_conn.execute("DELETE FROM public.chat_messages WHERE id = $1::uuid;", msg_id)
        await admin_conn.execute(
            "DELETE FROM public.chat_sessions WHERE id = $1::uuid;", session_id
        )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_03_new_table_fails_closed_without_explicit_grant() -> None:
    """
    Commits a uniquely named scratch table as superuser/migrator and proves
    agentic_hr_app receives InsufficientPrivilegeError (not UndefinedTableError)
    on both SELECT and INSERT when no explicit GRANT was issued.
    """
    probe_name = f"_grant_probe_{uuid.uuid4().hex[:12]}"
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            f"""
            CREATE TABLE public.{probe_name} (
                id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                note text NOT NULL
            );
            """
        )

        app_conn_sel = await get_app_connection()
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn_sel.fetch(f"SELECT * FROM public.{probe_name};")
        finally:
            await app_conn_sel.close()

        app_conn_ins = await get_app_connection()
        try:
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await app_conn_ins.execute(
                    f"INSERT INTO public.{probe_name} (note) VALUES ('blocked');"
                )
        finally:
            await app_conn_ins.close()
    finally:
        await admin_conn.execute(f"DROP TABLE IF EXISTS public.{probe_name};")
        await admin_conn.close()
