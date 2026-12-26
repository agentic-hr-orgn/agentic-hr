"""
Pytest Fixtures for Agentic HR Core Backend Testing (P2-04 Hermetic Ephemeral DB).

CRITICAL IMPORT ORDER:
Test environment defaults and the ephemeral PostgreSQL database lifecycle run BEFORE
any ``app.*`` or ``tests.isolation_harness`` module is imported so
``app.core.config.settings`` and ``app.db.session.engine`` bind strictly to the
isolated test database. All ``app.*`` imports inside fixtures are lazy to preserve
this ordering cleanly with zero lint suppressions.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
from collections.abc import AsyncGenerator

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from scripts.ephemeral_db import (
    EphemeralDb,
    create_ephemeral_database,
    drop_ephemeral_database,
    drop_stale_databases,
)

logger = logging.getLogger("agentic_hr.tests.conftest")

_SEED_EMAIL_ENV_VARS: tuple[str, ...] = (
    "SEED_OWNER_EMAIL",
    "SEED_RECRUITER_EMAIL",
    "SEED_HM_EMAIL",
    "SEED_EMPLOYEE_EMAIL",
    "SEED_CANDIDATE1_EMAIL",
    "SEED_CANDIDATE2_EMAIL",
    "SEED_GLOBEX_OWNER_EMAIL",
)

# 1. Sanitize process env before ANY app.* or isolation_harness import
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("USE_FAKE_INTEGRATIONS", "true")
os.environ.setdefault("CLERK_ISSUER", "https://clerk.test.agentic-hr.local")
os.environ.setdefault(
    "CLERK_JWKS_URL",
    "https://clerk.test.agentic-hr.local/.well-known/jwks.json",
)
os.environ["CLERK_AUTHORIZED_PARTY"] = ""
os.environ["DEV_CLERK_ORG_FALLBACK"] = "false"
os.environ["AUTH_EMAIL_LINKING_ENABLED"] = "false"
os.environ.setdefault("INGEST_INLINE", "true")
os.environ.setdefault(
    "FIELD_ENCRYPTION_KEY",
    "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
)
# Do NOT set LANGFUSE_TRACING_ENABLED="false": langfuse==5.2.0 disables InMemorySpanExporter
# even with force_enable=True when that env var is false. Live tracing stays off via
# USE_FAKE_INTEGRATIONS=true inside observability.is_langfuse_enabled().
os.environ.pop("LANGFUSE_TRACING_ENABLED", None)

TEST_DB_MODE = os.environ.get("TEST_DB_MODE", "ephemeral").strip().lower()
ACTIVE_EPHEMERAL_DB: EphemeralDb | None = None
_db_dropped = False


def _should_keep_ephemeral_db() -> bool:
    return os.environ.get("TEST_DB_KEEP", "").strip().lower() in ("1", "true", "yes")


def _bootstrap_test_database() -> EphemeralDb | None:
    if TEST_DB_MODE == "external":
        return None

    if TEST_DB_MODE == "reuse":
        reuse_name = os.environ.get("TEST_DB_NAME", "").strip()
        if not reuse_name:
            raise ValueError("TEST_DB_MODE=reuse requires TEST_DB_NAME to be set.")
        for var in _SEED_EMAIL_ENV_VARS:
            os.environ.pop(var, None)
        return asyncio.run(
            create_ephemeral_database(
                db_name=reuse_name,
                reuse_existing=True,
                seed=True,
                include_cross_company_test_user=True,
                bind_process_env=True,
            )
        )

    if TEST_DB_MODE != "ephemeral":
        raise ValueError(
            f"Unsupported TEST_DB_MODE='{TEST_DB_MODE}'. Expected 'ephemeral', 'reuse', or 'external'."
        )

    for var in _SEED_EMAIL_ENV_VARS:
        os.environ.pop(var, None)

    try:
        dropped_stale = asyncio.run(
            drop_stale_databases(prefix="agentic_hr_test", older_than_hours=24.0)
        )
        if dropped_stale:
            logger.info("Swept %d stale ephemeral test databases.", len(dropped_stale))
    except Exception as exc:
        logger.warning("Stale ephemeral test DB sweep skipped: %s", type(exc).__name__)

    return asyncio.run(
        create_ephemeral_database(
            prefix="agentic_hr_test",
            seed=True,
            include_cross_company_test_user=True,
            bind_process_env=True,
        )
    )


def _teardown_ephemeral_database() -> None:
    global _db_dropped
    if _db_dropped or ACTIVE_EPHEMERAL_DB is None or TEST_DB_MODE != "ephemeral":
        return
    if _should_keep_ephemeral_db():
        logger.info(
            "Keeping ephemeral test database '%s' (TEST_DB_KEEP=1).",
            ACTIVE_EPHEMERAL_DB.name,
        )
        _db_dropped = True
        return

    _db_dropped = True
    try:
        from app.db.session import close_migration_probe_engine, engine

        asyncio.run(close_migration_probe_engine())
        asyncio.run(engine.dispose())
    except Exception as exc:
        logger.warning("Engine dispose before DB drop failed (%s).", type(exc).__name__)

    try:
        asyncio.run(
            drop_ephemeral_database(ACTIVE_EPHEMERAL_DB.name, ACTIVE_EPHEMERAL_DB.admin_url)
        )
    except Exception as exc:
        logger.warning(
            "Failed to drop ephemeral test database '%s' (%s).",
            ACTIVE_EPHEMERAL_DB.name,
            type(exc).__name__,
        )


ACTIVE_EPHEMERAL_DB = _bootstrap_test_database()
atexit.register(_teardown_ephemeral_database)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Disposes the SQLAlchemy engine and drops the ephemeral DB unless TEST_DB_KEEP=1."""
    _ = (session, exitstatus)
    _teardown_ephemeral_database()


@pytest_asyncio.fixture
async def async_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """Async HTTPX client for non-blocking endpoint testing."""
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def client() -> TestClient:
    """Synchronous test client for rapid local testing."""
    from app.main import app

    return TestClient(app)


@pytest_asyncio.fixture
async def isolation_context() -> object:
    """Fixture providing multi-tenant test context for Company A & B."""
    from app.core.clerk import register_test_signing_key
    from tests.isolation_harness import (
        TEST_ISOLATION_KID,
        _public_key,
        load_multi_tenant_context,
    )

    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    return await load_multi_tenant_context()


@pytest_asyncio.fixture
async def ephemeral_tenant() -> AsyncGenerator[object, None]:
    """Pytest fixture providing an isolated ephemeral tenant cleaned up on teardown."""
    from tests.support.tenant_factory import create_ephemeral_tenant

    tenant = await create_ephemeral_tenant()
    try:
        yield tenant
    finally:
        await tenant.cleanup()


@pytest_asyncio.fixture
async def isolated_outsider() -> AsyncGenerator[object, None]:
    """Pytest fixture providing a zero-membership outsider user cleaned up on teardown."""
    from tests.support.tenant_factory import create_isolated_user

    outsider = await create_isolated_user(memberships=())
    try:
        yield outsider
    finally:
        await outsider.cleanup()


@pytest_asyncio.fixture(autouse=True)
async def cleanup_engine_connections() -> AsyncGenerator[None, None]:
    """Ensures pooled connections are cleaned up after each test."""
    yield
    from app.db.session import close_migration_probe_engine, engine

    await close_migration_probe_engine()
    await engine.dispose()
