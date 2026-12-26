"""
Hermetic Test Environment & Legacy Seed-Dependence Allowlist Guard Tests (P2-04).

Verifies:
1. Active test session runs on an ephemeral ``agentic_hr_test_*`` database whose
   pre-seed tenant count was strictly ``0``.
2. Two concurrent ephemeral DB creations produce distinct database names and clean
   zero-tenant schemas, and ``seed=True, include_cross_company_test_user=False``
   leaves zero ``user_test_candidate2_06`` rows in ``public.users``.
3. ``drop_stale_databases`` sweeps databases older than the threshold while sparing
   fresh ones.
4. No test file outside the frozen ``LEGACY_SEED_DEPENDENT_TESTS`` allowlist
   hardcodes legacy seed org/user literals (``org_acme_tech_01``,
   ``org_globex_corp_02``, ``user_test_owner_01``, or ``user_test_*``).
"""

from __future__ import annotations

import asyncio
import re
import secrets
from pathlib import Path

import asyncpg
import pytest

import tests.conftest as conftest_mod
from scripts.ephemeral_db import (
    CROSS_COMPANY_CLERK_USER_ID,
    create_ephemeral_database,
    drop_ephemeral_database,
    drop_stale_databases,
    normalize_asyncpg_url,
)
from tests.isolation_harness import MIGRATION_DB_URL

TESTS_DIR = Path(__file__).resolve().parent

LEGACY_SEED_DEPENDENT_TESTS: frozenset[str] = frozenset(
    {
        "test_auth_me_context.py",
        "test_clerk_auth.py",
        "test_database_rls.py",
        "test_identity_resolution_hardening.py",
        "test_maker_checker.py",
        "test_stage5_hybrid_search.py",
        "test_startup_config_guards.py",
    }
)

_FORBIDDEN_SEED_LITERALS_RE = re.compile(
    r"\b(org_acme_tech_01|org_globex_corp_02|user_test_owner_01|user_test_[a-z0-9_]+)\b"
)


@pytest.mark.asyncio
async def test_01_active_session_uses_ephemeral_zero_preseed_database() -> None:
    """Confirms the live pytest session runs on an isolated ephemeral DB created empty."""
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        current_db = await conn.fetchval("SELECT current_database();")
    finally:
        await conn.close()

    if conftest_mod.TEST_DB_MODE == "ephemeral":
        assert str(current_db).startswith("agentic_hr_test_"), (
            f"Expected ephemeral DB starting with 'agentic_hr_test_', got '{current_db}'"
        )
        assert conftest_mod.ACTIVE_EPHEMERAL_DB is not None
        assert conftest_mod.ACTIVE_EPHEMERAL_DB.pre_seed_tenant_count == 0
        assert conftest_mod.ACTIVE_EPHEMERAL_DB.name == current_db


@pytest.mark.asyncio
async def test_02_concurrent_ephemeral_dbs_and_seed_excludes_cross_company_user() -> None:
    """
    Proves:
    - Two concurrent ``create_ephemeral_database(..., seed=False)`` calls yield distinct
      names and zero pre-seed tenants.
    - ``seed.py`` (via ``include_cross_company_test_user=False``) never creates
      ``user_test_candidate2_06`` or cross-tenant memberships.
    """
    db1, db2 = await asyncio.gather(
        create_ephemeral_database(
            prefix="agentic_hr_test",
            seed=False,
            include_cross_company_test_user=False,
            bind_process_env=False,
        ),
        create_ephemeral_database(
            prefix="agentic_hr_test",
            seed=False,
            include_cross_company_test_user=False,
            bind_process_env=False,
        ),
    )
    seeded_db = None
    try:
        assert db1.name != db2.name
        assert db1.name.startswith("agentic_hr_test_")
        assert db2.name.startswith("agentic_hr_test_")
        assert db1.pre_seed_tenant_count == 0
        assert db2.pre_seed_tenant_count == 0

        seeded_db = await create_ephemeral_database(
            prefix="agentic_hr_test",
            seed=True,
            include_cross_company_test_user=False,
            bind_process_env=False,
        )
        assert seeded_db.pre_seed_tenant_count == 0
        conn = await asyncpg.connect(normalize_asyncpg_url(seeded_db.migrator_url))
        try:
            c2_count = await conn.fetchval(
                "SELECT COUNT(*) FROM public.users WHERE clerk_user_id = $1;",
                CROSS_COMPANY_CLERK_USER_ID,
            )
            tenant_count = await conn.fetchval("SELECT COUNT(*) FROM public.tenants;")
            assert c2_count == 0, "seed.py must not create cross-company user_test_candidate2_06"
            assert tenant_count == 2
        finally:
            await conn.close()
    finally:
        await drop_ephemeral_database(db1.name, db1.admin_url)
        await drop_ephemeral_database(db2.name, db2.admin_url)
        if seeded_db is not None:
            await drop_ephemeral_database(seeded_db.name, seeded_db.admin_url)


@pytest.mark.asyncio
async def test_03_drop_stale_databases_sweeps_only_expired_dbs() -> None:
    """Sweeps a stale timestamped DB while sparing a fresh DB."""
    assert conftest_mod.ACTIVE_EPHEMERAL_DB is not None
    admin_url = conftest_mod.ACTIVE_EPHEMERAL_DB.admin_url
    stale_name = f"agentic_hr_test_20200101t000000z_{secrets.token_hex(4)}"
    fresh_db = await create_ephemeral_database(
        prefix="agentic_hr_test",
        seed=False,
        include_cross_company_test_user=False,
        bind_process_env=False,
    )
    conn = await asyncpg.connect(normalize_asyncpg_url(admin_url))
    try:
        await conn.execute(f'CREATE DATABASE "{stale_name}" TEMPLATE template0;')
    finally:
        await conn.close()

    try:
        dropped = await drop_stale_databases(
            prefix="agentic_hr_test",
            admin_url=admin_url,
            older_than_hours=24.0,
        )
        assert stale_name in dropped
        assert fresh_db.name not in dropped
        assert conftest_mod.ACTIVE_EPHEMERAL_DB.name not in dropped

        check_conn = await asyncpg.connect(normalize_asyncpg_url(admin_url))
        try:
            stale_exists = await check_conn.fetchval(
                "SELECT 1 FROM pg_catalog.pg_database WHERE datname = $1;",
                stale_name,
            )
            fresh_exists = await check_conn.fetchval(
                "SELECT 1 FROM pg_catalog.pg_database WHERE datname = $1;",
                fresh_db.name,
            )
            assert stale_exists is None
            assert fresh_exists == 1
        finally:
            await check_conn.close()
    finally:
        await drop_ephemeral_database(stale_name, admin_url)
        await drop_ephemeral_database(fresh_db.name, admin_url)


def test_04_frozen_legacy_seed_dependent_allowlist() -> None:
    """Fails if any unlisted test_*.py file hardcodes legacy seed org/user literals."""
    violations: list[str] = []
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        if path.name in LEGACY_SEED_DEPENDENT_TESTS:
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _FORBIDDEN_SEED_LITERALS_RE.search(line)
            if match is not None:
                violations.append(
                    f"{path.name}:{lineno}: hardcoded legacy seed literal '{match.group(1)}'"
                )

    assert not violations, (
        "New test files must use ephemeral_tenant / isolated_outsider fixtures instead of "
        "hardcoded legacy seed identities:\n" + "\n".join(violations)
    )
