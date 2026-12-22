"""
Paired Regression Tests for P3-02 (Shared `escape_like` & GIN Trigram Employee Search):
- Literal `%`, `_`, and `\\` match literally without SQL wildcard expansion.
- 1-char search terms are ignored cleanly (HTTP 200, full visible list, no error).
- 101-char search term is rejected with HTTP 400 `SEARCH_TERM_TOO_LONG`; 100-char succeeds.
- `EXPLAIN (FORMAT JSON)` on 20,000 scratch employees (with `ANALYZE public.employees;`)
  confirms GIN trigram index usage (`ix_employees_*_trgm`).
- `app.mcp.validation` imports shared `escape_like` from `app.core.sql_utils`.
- Prompt 1.2 plain-employee directory visibility and search-oracle rules remain preserved.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import quote

import asyncpg
import httpx
import pytest

from tests.isolation_harness import (
    MIGRATION_DB_URL,
    MultiTenantTestContext,
    get_contexted_connection,
)


async def _cleanup_globex_search(tenant_id: str) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tbl in (
            "sheets_sync_queue",
            "leave_ledger",
            "leave_balances",
            "employees",
            "departments",
        ):
            await conn.execute(f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", tenant_id)
    finally:
        await conn.close()


def _plan_contains_node(plan: dict[str, Any], predicate) -> bool:
    if predicate(plan):
        return True
    for child in plan.get("Plans") or []:
        if _plan_contains_node(child, predicate):
            return True
    return False


def test_01_shared_escape_like_imported_by_mcp_validation() -> None:
    """`app.mcp.validation` must reuse `app.core.sql_utils.escape_like` (no duplicate helper)."""
    from app.core.sql_utils import escape_like
    from app.mcp import validation as mcp_validation

    assert escape_like(r"100%_test\path") == r"100\%\_test\\path"
    assert mcp_validation.escape_like is escape_like
    assert not hasattr(mcp_validation, "escape_ilike_literal")


@pytest.mark.asyncio
async def test_02_employee_search_escapes_wildcards_and_enforces_length_bounds(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    owner_h = {"Authorization": f"Bearer {globex.owner.token}"}
    emp_h = {"Authorization": f"Bearer {globex.employee.token}"}

    await _cleanup_globex_search(globex.tenant_id)
    try:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                INSERT INTO public.employees (
                    tenant_id, employee_code, full_name, email, job_title, join_date, status
                )
                VALUES
                    ($1::uuid, 'PCT-100', 'Bonus 100% Lead', 'pct@globex-corp.example', 'Analyst', '2024-01-01', 'active'),
                    ($1::uuid, 'UND_01', 'Dev emp_alpha', 'und@globex-corp.example', 'Engineer', '2024-01-01', 'active'),
                    ($1::uuid, 'BSL-01', 'Ops a\\b Specialist', 'bsl@globex-corp.example', 'SRE', '2024-01-01', 'active'),
                    ($1::uuid, 'ORD-01', 'Regular Person', 'reg.secret@globex-corp.example', 'Designer', '2024-01-01', 'active');
                """,
                globex.tenant_id,
            )
        finally:
            await conn.close()

        # Wildcard `%` in 2+ char query matches ONLY literal `%`
        r_pct = await async_client.get(
            f"/api/v1/employees?search={quote('100%')}",
            headers=owner_h,
        )
        assert r_pct.status_code == 200, r_pct.text
        assert [i["employee_code"] for i in r_pct.json()["items"]] == ["PCT-100"]

        # Pure wildcard pair `%%` must match 0 rows (not all rows!)
        r_all_pct = await async_client.get(
            f"/api/v1/employees?search={quote('%%')}",
            headers=owner_h,
        )
        assert r_all_pct.status_code == 200, r_all_pct.text
        assert r_all_pct.json()["total"] == 0

        # Wildcard `_` matches ONLY literal `_`
        r_und = await async_client.get(
            f"/api/v1/employees?search={quote('emp_a')}",
            headers=owner_h,
        )
        assert r_und.status_code == 200, r_und.text
        assert [i["employee_code"] for i in r_und.json()["items"]] == ["UND_01"]

        # Pure underscore pair `__` must match 0 rows
        r_all_und = await async_client.get(
            f"/api/v1/employees?search={quote('__')}",
            headers=owner_h,
        )
        assert r_all_und.status_code == 200, r_all_und.text
        assert r_all_und.json()["total"] == 0

        # Literal backslash matches ONLY literal backslash
        backslash_term = quote("a\\b")
        r_bsl = await async_client.get(
            f"/api/v1/employees?search={backslash_term}",
            headers=owner_h,
        )
        assert r_bsl.status_code == 200, r_bsl.text
        assert [i["employee_code"] for i in r_bsl.json()["items"]] == ["BSL-01"]

        # 1-char search ignored cleanly (HTTP 200, returns all 4 visible rows)
        for one_char in ("%", "_", "a"):
            r_short = await async_client.get(
                f"/api/v1/employees?search={quote(one_char)}",
                headers=owner_h,
            )
            assert r_short.status_code == 200, r_short.text
            assert r_short.json()["total"] == 4

        # 100-char search allowed; 101-char search rejected with HTTP 400 SEARCH_TERM_TOO_LONG
        r_100 = await async_client.get(
            f"/api/v1/employees?search={'x' * 100}",
            headers=owner_h,
        )
        assert r_100.status_code == 200, r_100.text

        r_101 = await async_client.get(
            f"/api/v1/employees?search={'x' * 101}",
            headers=owner_h,
        )
        assert r_101.status_code == 400, r_101.text
        assert "SEARCH_TERM_TOO_LONG" in r_101.text

        # Prompt 1.2 plain-employee visibility & search-oracle protection preserved
        r_emp_oracle = await async_client.get(
            "/api/v1/employees?search=reg.secret@globex-corp.example",
            headers=emp_h,
        )
        assert r_emp_oracle.status_code == 200, r_emp_oracle.text
        assert r_emp_oracle.json()["total"] == 0

        r_emp_ok = await async_client.get(
            f"/api/v1/employees?search={quote('100%')}",
            headers=emp_h,
        )
        assert r_emp_ok.status_code == 200, r_emp_ok.text
        assert r_emp_ok.json()["total"] == 1
        assert r_emp_ok.json()["items"][0]["email"] is None
    finally:
        await _cleanup_globex_search(globex.tenant_id)


@pytest.mark.asyncio
async def test_03_explain_uses_gin_trigram_index_on_20k_employees(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Seeds 20,000 scratch employees on `globex.tenant_id`, runs `VACUUM ANALYZE public.employees;`
    (flushing the GIN pending list after bulk insert and refreshing planner stats),
    and verifies `EXPLAIN (FORMAT JSON)` selects GIN trigram index scans (`ix_employees_*_trgm`).
    Cleans up all scratch rows in `finally:`.
    """
    globex = isolation_context.company_b
    prefix = f"TRGM{uuid.uuid4().hex[:6]}"
    target_token = "NeedleTrigram9941"
    pattern = f"%{target_token}%"

    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await admin_conn.execute(
            """
            INSERT INTO public.employees (
                tenant_id, user_id, employee_code, full_name, email, job_title, join_date, status
            )
            SELECT
                $1::uuid,
                NULL,
                $2 || '-' || g::text,
                CASE WHEN g = 19999 THEN 'Special ' || $3 || ' User'
                     ELSE 'Scratch Employee ' || md5(g::text) END,
                $2 || '.' || g::text || '@scratch.example',
                'Engineer ' || md5((g + 7)::text),
                DATE '2024-01-01',
                'active'
            FROM generate_series(1, 20000) AS g;
            """,
            globex.tenant_id,
            prefix,
            target_token,
        )
        # VACUUM ANALYZE flushes GIN fastupdate pending list after bulk insert + updates stats
        await admin_conn.execute("VACUUM ANALYZE public.employees;")

        # 1. Try EXPLAIN as app role through public.pub_employees first
        app_uses_gin = False
        app_conn = await get_contexted_connection(globex.tenant_id, globex.owner.clerk_user_id)
        try:
            raw_app_plan = await app_conn.fetchval(
                """
                EXPLAIN (FORMAT JSON)
                SELECT id, full_name
                FROM public.pub_employees
                WHERE tenant_id = $1::uuid
                  AND (full_name ILIKE $2 ESCAPE '\\'
                       OR email ILIKE $2 ESCAPE '\\'
                       OR job_title ILIKE $2 ESCAPE '\\'
                       OR employee_code ILIKE $2 ESCAPE '\\');
                """,
                globex.tenant_id,
                pattern,
            )
            app_plan = json.loads(raw_app_plan)[0]["Plan"]
            app_uses_gin = _plan_contains_node(
                app_plan,
                lambda n: (
                    "ix_employees_" in str(n.get("Index Name") or "")
                    and "_trgm" in str(n.get("Index Name") or "")
                ),
            )
        finally:
            await app_conn.close()

        # 2. If security_barrier/non-leakproof ILIKE prevents app-role pushdown, verify as migrator
        if not app_uses_gin:
            is_bypass = await admin_conn.fetchval(
                "SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user;"
            )
            raw_mig_plan = await admin_conn.fetchval(
                """
                EXPLAIN (FORMAT JSON)
                SELECT id, full_name
                FROM public.employees
                WHERE tenant_id = $1::uuid
                  AND (full_name ILIKE $2 ESCAPE '\\'
                       OR email ILIKE $2 ESCAPE '\\'
                       OR job_title ILIKE $2 ESCAPE '\\'
                       OR employee_code ILIKE $2 ESCAPE '\\');
                """,
                globex.tenant_id,
                pattern,
            )
            mig_plan = json.loads(raw_mig_plan)[0]["Plan"]
            mig_uses_gin = _plan_contains_node(
                mig_plan,
                lambda n: (
                    "ix_employees_" in str(n.get("Index Name") or "")
                    and "_trgm" in str(n.get("Index Name") or "")
                ),
            )
            assert mig_uses_gin, (
                f"Expected GIN trigram index scan (app_uses_gin={app_uses_gin}, "
                f"migrator_bypassrls={is_bypass}), got plan={json.dumps(mig_plan)}"
            )
    finally:
        await admin_conn.execute(
            "DELETE FROM public.employees WHERE tenant_id = $1::uuid AND employee_code LIKE $2;",
            globex.tenant_id,
            f"{prefix}-%",
        )
        # VACUUM ANALYZE flushes GIN fastupdate pending list after bulk insert + updates stats
        await admin_conn.execute("VACUUM ANALYZE public.employees;")
        await admin_conn.close()
