"""
SQLAlchemy 2.0 Asynchronous Database Session Management for Agentic HR Core.
Enforces a consistent asyncpg connection pipeline across all runtime queries and migrations.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from functools import lru_cache
from pathlib import Path
from typing import Any

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings

logger = logging.getLogger("agentic_hr.db")

# Asynchronous engine using asyncpg driver with bounded server-side statement_timeout
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    connect_args={"server_settings": {"statement_timeout": str(settings.DB_STATEMENT_TIMEOUT_MS)}},
)

# AsyncSession factory
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency yielding a scoped asynchronous database session.

    INVARIANT (Stage 3+ / Stage 4+):
    External connector calls must NEVER execute mid-transaction after uncommitted domain writes
    (Stage 4+ workflows must dispatch external side effects via Outbox/Temporal).
    Because of this invariant, committing on ConnectorAuthExpiredError safely persists only
    the 401 circuit-breaker trip (needs_reconnect, jobs_paused=True) and immutable audit row
    even if a route forgets an explicit `except ConnectorAuthExpiredError: await db.commit()`.
    """
    from app.services.connector_service import ConnectorAuthExpiredError

    async with AsyncSessionLocal() as session:
        try:
            yield session
        except ConnectorAuthExpiredError:
            await session.commit()
            raise
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# Common alias for FastAPI dependency injection
get_db = get_db_session

_ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"


@lru_cache(maxsize=1)
def get_expected_alembic_heads() -> tuple[str, ...]:
    """Returns the code Alembic migration head revision(s), cached per process."""
    alembic_cfg = AlembicConfig()
    alembic_cfg.set_main_option("script_location", str(_ALEMBIC_DIR))
    script_dir = ScriptDirectory.from_config(alembic_cfg)
    return tuple(sorted(script_dir.get_heads()))


async def close_migration_probe_engine() -> None:
    """No-op retained for compatibility after removing the separate migration probe engine."""
    return


async def check_db_health() -> dict[str, Any]:
    """
    Verifies database connectivity, pgvector extension presence, and Alembic head currency
    strictly using the least-privilege runtime `DATABASE_URL` (`SELECT` on `alembic_version`).
    All queries are bounded within a 2.0s deadline. Logs exception class names only.
    """
    expected_heads = get_expected_alembic_heads()
    connected = False
    pgvector_enabled = False
    migrations_current = False
    current_heads: tuple[str, ...] = ()

    try:
        async with asyncio.timeout(2.0):
            async with engine.connect() as conn:
                # 1. Runtime connectivity check
                await conn.execute(text("SELECT 1"))
                connected = True

                # 2. pgvector extension check
                result = await conn.execute(
                    text("SELECT 1 FROM pg_extension WHERE extname = 'vector';")
                )
                if result.scalar() is not None:
                    pgvector_enabled = True

                # 3. Alembic version check directly on runtime engine (SELECT-only grant)
                ver_rows = await conn.execute(
                    text("SELECT version_num FROM public.alembic_version;")
                )
                current_heads = tuple(sorted(str(r[0]) for r in ver_rows.fetchall()))

                if expected_heads and set(current_heads) == set(expected_heads):
                    migrations_current = True
    except TimeoutError:
        logger.warning("Database health check timed out.")
    except Exception as exc:
        logger.warning("Database health check failed (%s).", type(exc).__name__)

    if not connected:
        status_code = "unavailable"
    elif not pgvector_enabled:
        status_code = "pgvector_missing"
    elif not migrations_current:
        status_code = "migrations_pending"
    else:
        status_code = "ok"

    return {
        "connected": connected,
        "pgvector_enabled": pgvector_enabled,
        "migrations_current": migrations_current,
        "status": status_code,
        "current_heads": current_heads,
        "expected_heads": expected_heads,
    }
