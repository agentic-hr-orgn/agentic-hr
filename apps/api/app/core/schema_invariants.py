"""
Shared PostgreSQL Live-Schema Security Invariants (Pre-Stage-8 Criterion 9).

Pure async catalog inspection functions used by BOTH:
- `apps/api/app/core/preflight.py` (container startup preflight)
- `apps/api/tests/test_live_schema_invariants.py` (positive + planted-violation adversarial suite)

Enforces all 8 Criterion 9 invariants:
1. Forced RLS (`relrowsecurity` AND `relforcerowsecurity`) on every non-system public table
   (including every table carrying a `tenant_id` column, excluding only `roles` & `alembic_version`).
2. Every write RLS policy (`INSERT`, `UPDATE`, `ALL`) in `public` defines a non-empty `WITH CHECK`.
3. Every `public` view sets `security_invoker=true` (or `security_invoker=on`).
4. Zero `TRUNCATE` grants for `agentic_hr_app` (or `PUBLIC`) on any `public` relation.
5. Zero table-level `UPDATE`/`DELETE` grants (and zero column-level `UPDATE` grants outside the
   explicit `chat_messages` allowlist `{"topic_tag", "ticket_id"}`) on append-only tables
   (`audit_logs`, `leave_ledger`, `attendance_month_locks`, `chat_messages`).
6. Attendance month-lock trigger `trg_enforce_attendance_month_lock` is present and enabled (`'O'`)
   on `public.attendance`.
7. Every `SECURITY DEFINER` function in `public` pins `search_path` (excluding mutable `public`).
8. Runtime role `agentic_hr_app` is `NOSUPERUSER` and `NOBYPASSRLS`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

APP_ROLE_NAME = "agentic_hr_app"
NON_TENANT_TABLES: frozenset[str] = frozenset({"roles", "alembic_version"})
APPEND_ONLY_TABLES: frozenset[str] = frozenset(
    {"audit_logs", "leave_ledger", "attendance_month_locks", "chat_messages"}
)
APPEND_ONLY_ALLOWED_UPDATE_COLUMNS: dict[str, frozenset[str]] = {
    "chat_messages": frozenset({"topic_tag", "ticket_id"}),
}
ATTENDANCE_LOCK_TRIGGER_NAME = "trg_enforce_attendance_month_lock"
ATTENDANCE_LOCK_FUNCTION_NAME = "enforce_attendance_month_lock"


@dataclass(frozen=True)
class SchemaViolation:
    """Single secret-free schema invariant violation record."""

    rule: str
    object_name: str
    detail: str


@dataclass(frozen=True)
class SchemaInvariantReport:
    """Aggregated result across all 8 Criterion 9 live-schema invariants."""

    unforced_rls: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    missing_with_check: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    insecure_views: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    truncate_grants: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    append_only_grants: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    attendance_lock_trigger: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    security_definer_search_path: tuple[SchemaViolation, ...] = field(default_factory=tuple)
    app_role_attributes: tuple[SchemaViolation, ...] = field(default_factory=tuple)

    @property
    def all_violations(self) -> list[SchemaViolation]:
        return [
            *self.unforced_rls,
            *self.missing_with_check,
            *self.insecure_views,
            *self.truncate_grants,
            *self.append_only_grants,
            *self.attendance_lock_trigger,
            *self.security_definer_search_path,
            *self.app_role_attributes,
        ]

    @property
    def ok(self) -> bool:
        return len(self.all_violations) == 0


async def check_forced_rls(conn: AsyncConnection) -> list[SchemaViolation]:
    """Rule 1: Every public table (and every `tenant_id` table) outside NON_TENANT_TABLES forces RLS."""
    rows = (
        await conn.execute(
            text(
                """
                SELECT
                    c.relname,
                    c.relrowsecurity,
                    c.relforcerowsecurity,
                    EXISTS (
                        SELECT 1
                        FROM information_schema.columns col
                        WHERE col.table_schema = 'public'
                          AND col.table_name = c.relname
                          AND col.column_name = 'tenant_id'
                    ) AS has_tenant_id
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind IN ('r', 'p')
                  AND (NOT c.relrowsecurity OR NOT c.relforcerowsecurity)
                ORDER BY c.relname;
                """
            )
        )
    ).fetchall()

    violations: list[SchemaViolation] = []
    for row in rows:
        table_name = str(row[0])
        has_rls = bool(row[1])
        has_force = bool(row[2])
        has_tenant_id = bool(row[3])
        if table_name in NON_TENANT_TABLES and not has_tenant_id:
            continue
        detail_parts: list[str] = []
        if not has_rls:
            detail_parts.append("ENABLE ROW LEVEL SECURITY missing")
        if not has_force:
            detail_parts.append("FORCE ROW LEVEL SECURITY missing")
        if has_tenant_id and table_name in NON_TENANT_TABLES:
            detail_parts.append("excluded system table unexpectedly has tenant_id column")
        violations.append(
            SchemaViolation(
                rule="forced_rls",
                object_name=f"public.{table_name}",
                detail="; ".join(detail_parts) or "RLS not forced",
            )
        )
    return violations


async def check_write_policies_with_check(conn: AsyncConnection) -> list[SchemaViolation]:
    """Rule 2: No public INSERT, UPDATE, or ALL RLS policy may omit WITH CHECK."""
    rows = (
        await conn.execute(
            text(
                """
                SELECT tablename, policyname, cmd
                FROM pg_catalog.pg_policies
                WHERE schemaname = 'public'
                  AND cmd IN ('INSERT', 'UPDATE', 'ALL')
                  AND (with_check IS NULL OR btrim(with_check) = '')
                ORDER BY tablename, policyname;
                """
            )
        )
    ).fetchall()

    return [
        SchemaViolation(
            rule="write_policy_with_check",
            object_name=f"public.{row[0]}.{row[1]}",
            detail=f"Policy for {row[2]} is missing WITH CHECK expression",
        )
        for row in rows
    ]


async def check_security_invoker_views(conn: AsyncConnection) -> list[SchemaViolation]:
    """Rule 3: Every public view must declare security_invoker=true (or =on)."""
    rows = (
        await conn.execute(
            text(
                """
                SELECT c.relname, c.reloptions
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind = 'v'
                ORDER BY c.relname;
                """
            )
        )
    ).fetchall()

    violations: list[SchemaViolation] = []
    for row in rows:
        view_name = str(row[0])
        options = [str(opt).strip().lower() for opt in (row[1] or [])]
        if not any(opt in ("security_invoker=true", "security_invoker=on") for opt in options):
            violations.append(
                SchemaViolation(
                    rule="security_invoker_view",
                    object_name=f"public.{view_name}",
                    detail="View is missing security_invoker=true option",
                )
            )
    return violations


async def check_no_truncate_grants(
    conn: AsyncConnection,
    *,
    role_name: str = APP_ROLE_NAME,
) -> list[SchemaViolation]:
    """Rule 4: Zero TRUNCATE grants for `role_name` (or PUBLIC) on any public relation."""
    rows = (
        await conn.execute(
            text(
                """
                SELECT table_name, grantee
                FROM information_schema.role_table_grants
                WHERE table_schema = 'public'
                  AND grantee IN (:role_name, 'PUBLIC')
                  AND privilege_type = 'TRUNCATE'
                ORDER BY table_name, grantee;
                """
            ),
            {"role_name": role_name},
        )
    ).fetchall()

    return [
        SchemaViolation(
            rule="no_truncate_grant",
            object_name=f"public.{row[0]}",
            detail=f"Forbidden TRUNCATE grant held by {row[1]}",
        )
        for row in rows
    ]


async def check_append_only_table_grants(
    conn: AsyncConnection,
    *,
    role_name: str = APP_ROLE_NAME,
) -> list[SchemaViolation]:
    """
    Rule 5: `role_name` must hold zero table-level UPDATE/DELETE grants on append-only tables,
    and zero column-level UPDATE grants outside `APPEND_ONLY_ALLOWED_UPDATE_COLUMNS`.
    """
    violations: list[SchemaViolation] = []
    tables_list = sorted(APPEND_ONLY_TABLES)

    table_rows = (
        await conn.execute(
            text(
                """
                SELECT table_name, privilege_type
                FROM information_schema.role_table_grants
                WHERE table_schema = 'public'
                  AND grantee = :role_name
                  AND table_name = ANY(:tables)
                  AND privilege_type IN ('UPDATE', 'DELETE')
                ORDER BY table_name, privilege_type;
                """
            ),
            {"role_name": role_name, "tables": tables_list},
        )
    ).fetchall()
    for row in table_rows:
        violations.append(
            SchemaViolation(
                rule="append_only_grants",
                object_name=f"public.{row[0]}",
                detail=f"Forbidden table-level {row[1]} grant held by {role_name}",
            )
        )

    col_rows = (
        await conn.execute(
            text(
                """
                SELECT table_name, column_name
                FROM information_schema.column_privileges
                WHERE table_schema = 'public'
                  AND grantee = :role_name
                  AND table_name = ANY(:tables)
                  AND privilege_type = 'UPDATE'
                ORDER BY table_name, column_name;
                """
            ),
            {"role_name": role_name, "tables": tables_list},
        )
    ).fetchall()
    for row in col_rows:
        tbl_name = str(row[0])
        col_name = str(row[1])
        allowed = APPEND_ONLY_ALLOWED_UPDATE_COLUMNS.get(tbl_name, frozenset())
        if col_name not in allowed:
            violations.append(
                SchemaViolation(
                    rule="append_only_grants",
                    object_name=f"public.{tbl_name}.{col_name}",
                    detail=f"Forbidden column-level UPDATE grant held by {role_name}",
                )
            )

    return violations


async def check_attendance_lock_trigger(conn: AsyncConnection) -> list[SchemaViolation]:
    """Rule 6: `trg_enforce_attendance_month_lock` must exist and be enabled on public.attendance."""
    row = (
        await conn.execute(
            text(
                """
                SELECT t.tgname, t.tgenabled, p.proname
                FROM pg_catalog.pg_trigger t
                JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
                WHERE n.nspname = 'public'
                  AND c.relname = 'attendance'
                  AND t.tgname = :trigger_name
                  AND NOT t.tgisinternal;
                """
            ),
            {"trigger_name": ATTENDANCE_LOCK_TRIGGER_NAME},
        )
    ).first()

    if row is None:
        return [
            SchemaViolation(
                rule="attendance_lock_trigger",
                object_name=f"public.attendance.{ATTENDANCE_LOCK_TRIGGER_NAME}",
                detail="Attendance month-lock trigger is missing",
            )
        ]

    tgenabled = row[1].decode("ascii") if isinstance(row[1], (bytes, bytearray)) else str(row[1])
    fn_name = str(row[2])
    violations: list[SchemaViolation] = []
    if tgenabled != "O":
        violations.append(
            SchemaViolation(
                rule="attendance_lock_trigger",
                object_name=f"public.attendance.{ATTENDANCE_LOCK_TRIGGER_NAME}",
                detail=f"Trigger is not enabled for normal execution (tgenabled={tgenabled!r})",
            )
        )
    if fn_name != ATTENDANCE_LOCK_FUNCTION_NAME:
        violations.append(
            SchemaViolation(
                rule="attendance_lock_trigger",
                object_name=f"public.attendance.{ATTENDANCE_LOCK_TRIGGER_NAME}",
                detail=f"Trigger invokes unexpected function '{fn_name}'",
            )
        )
    return violations


async def check_security_definer_search_path(conn: AsyncConnection) -> list[SchemaViolation]:
    """Rule 7: Every SECURITY DEFINER function in public must pin search_path safely."""
    rows = (
        await conn.execute(
            text(
                """
                SELECT p.proname, p.proconfig
                FROM pg_catalog.pg_proc p
                JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public'
                  AND p.prosecdef IS TRUE
                ORDER BY p.proname;
                """
            )
        )
    ).fetchall()

    violations: list[SchemaViolation] = []
    for row in rows:
        fn_name = str(row[0])
        configs = [str(item) for item in (row[1] or [])]
        sp_entry = next((c for c in configs if c.lower().startswith("search_path=")), None)
        if sp_entry is None:
            violations.append(
                SchemaViolation(
                    rule="security_definer_search_path",
                    object_name=f"public.{fn_name}",
                    detail="SECURITY DEFINER function does not pin search_path",
                )
            )
            continue
        sp_value = sp_entry.split("=", 1)[1].strip()
        schemas = [s.strip().strip('"').lower() for s in sp_value.split(",") if s.strip()]
        if not schemas or "public" in schemas:
            violations.append(
                SchemaViolation(
                    rule="security_definer_search_path",
                    object_name=f"public.{fn_name}",
                    detail=f"SECURITY DEFINER function has unsafe search_path={sp_value!r}",
                )
            )
    return violations


async def check_app_role_attributes(
    conn: AsyncConnection,
    *,
    role_name: str = APP_ROLE_NAME,
) -> list[SchemaViolation]:
    """Rule 8: Runtime role must exist and have rolsuper=false and rolbypassrls=false."""
    row = (
        await conn.execute(
            text(
                """
                SELECT rolname, rolsuper, rolbypassrls
                FROM pg_catalog.pg_roles
                WHERE rolname = :role_name;
                """
            ),
            {"role_name": role_name},
        )
    ).first()

    if row is None:
        return [
            SchemaViolation(
                rule="app_role_attributes",
                object_name=role_name,
                detail="Runtime database role does not exist",
            )
        ]

    violations: list[SchemaViolation] = []
    if bool(row[1]):
        violations.append(
            SchemaViolation(
                rule="app_role_attributes",
                object_name=role_name,
                detail="Runtime role must be NOSUPERUSER",
            )
        )
    if bool(row[2]):
        violations.append(
            SchemaViolation(
                rule="app_role_attributes",
                object_name=role_name,
                detail="Runtime role must be NOBYPASSRLS",
            )
        )
    return violations


async def check_all_schema_invariants(
    conn: AsyncConnection,
    *,
    role_name: str = APP_ROLE_NAME,
) -> SchemaInvariantReport:
    """Runs all 8 Criterion 9 live-schema security invariant checks."""
    return SchemaInvariantReport(
        unforced_rls=tuple(await check_forced_rls(conn)),
        missing_with_check=tuple(await check_write_policies_with_check(conn)),
        insecure_views=tuple(await check_security_invoker_views(conn)),
        truncate_grants=tuple(await check_no_truncate_grants(conn, role_name=role_name)),
        append_only_grants=tuple(await check_append_only_table_grants(conn, role_name=role_name)),
        attendance_lock_trigger=tuple(await check_attendance_lock_trigger(conn)),
        security_definer_search_path=tuple(await check_security_definer_search_path(conn)),
        app_role_attributes=tuple(await check_app_role_attributes(conn, role_name=role_name)),
    )
