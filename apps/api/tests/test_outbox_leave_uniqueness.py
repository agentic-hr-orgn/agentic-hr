"""
Paired Regression & Adversarial Tests for Atomic Leave Outbox Uniqueness & Migration 0028 (P3-09).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

from app.db.session import AsyncSessionLocal, engine
from app.models.tenant import set_tenant_context
from app.services.leave_service import _enqueue_leave_outbox_once
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext

_API_DIR = Path(__file__).resolve().parent.parent


def _run_alembic(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(_API_DIR),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout + proc.stderr


@pytest.mark.asyncio
async def test_01_concurrent_enqueue_inserts_exactly_one_row(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Running 10 concurrent `_enqueue_leave_outbox_once` calls for the same
    `(tenant_id, event_type, leave_request_id)` inserts exactly 1 outbox row.
    """
    ctx = isolation_context
    tid = uuid.UUID(ctx.company_a.tenant_id)
    req_id = uuid.uuid4()

    async def _attempt() -> bool:
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, ctx.company_a.tenant_id, ctx.company_a.owner.clerk_user_id)
            inserted = await _enqueue_leave_outbox_once(
                db,
                tenant_id=tid,
                event_type="calendar.event.requested",
                leave_request_id=req_id,
                payload={"spans": [{"start_date": "2026-07-06", "end_date": "2026-07-07"}]},
            )
            await db.commit()
            return inserted

    try:
        results = await asyncio.gather(*[_attempt() for _ in range(10)])
        assert sum(1 for r in results if r) == 1
        assert sum(1 for r in results if not r) == 9

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            cnt = await conn.fetchval(
                """
                SELECT count(*) FROM public.outbox_events
                WHERE tenant_id = $1::uuid
                  AND event_type = 'calendar.event.requested'
                  AND event_payload->>'leave_request_id' = $2;
                """,
                ctx.company_a.tenant_id,
                str(req_id),
            )
            assert cnt == 1
        finally:
            await conn.close()
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                DELETE FROM public.outbox_events
                WHERE tenant_id = $1::uuid AND event_payload->>'leave_request_id' = $2;
                """,
                ctx.company_a.tenant_id,
                str(req_id),
            )
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_02_distinct_event_types_for_same_leave_request_coexist(
    isolation_context: MultiTenantTestContext,
) -> None:
    """Different leave/calendar event types for the same `leave_request_id` coexist cleanly."""
    ctx = isolation_context
    tid = uuid.UUID(ctx.company_a.tenant_id)
    req_id = uuid.uuid4()
    event_types = (
        "leave.requested",
        "leave.approved",
        "calendar.event.requested",
        "leave.cancelled",
        "calendar.event.cancel_requested",
    )

    try:
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, ctx.company_a.tenant_id, ctx.company_a.owner.clerk_user_id)
            for etype in event_types:
                assert (
                    await _enqueue_leave_outbox_once(
                        db,
                        tenant_id=tid,
                        event_type=etype,
                        leave_request_id=req_id,
                        payload={},
                    )
                    is True
                )
                assert (
                    await _enqueue_leave_outbox_once(
                        db,
                        tenant_id=tid,
                        event_type=etype,
                        leave_request_id=req_id,
                        payload={},
                    )
                    is False
                )
            await db.commit()

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            cnt = await conn.fetchval(
                """
                SELECT count(*) FROM public.outbox_events
                WHERE tenant_id = $1::uuid AND event_payload->>'leave_request_id' = $2;
                """,
                ctx.company_a.tenant_id,
                str(req_id),
            )
            assert cnt == len(event_types)
        finally:
            await conn.close()
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                DELETE FROM public.outbox_events
                WHERE tenant_id = $1::uuid AND event_payload->>'leave_request_id' = $2;
                """,
                ctx.company_a.tenant_id,
                str(req_id),
            )
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_03_migration_0028_deduplicates_builds_valid_index_and_is_reversible(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Downgrades to 0027, seeds duplicate `leave.approved` + `calendar.event.requested` rows,
    upgrades 0027 -> 0028, verifies 1 active row + `leave.duplicate_suppressed` history,
    verifies `uq_outbox_leave_event_once` is valid and used by EXPLAIN, and verifies
    reversible `downgrade -1 -> upgrade head`.
    """
    ctx = isolation_context
    tid = ctx.company_a.tenant_id
    req_id = str(uuid.uuid4())

    await engine.dispose()
    try:
        await asyncio.to_thread(_run_alembic, "downgrade", "0027")

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                INSERT INTO public.outbox_events (
                    tenant_id, event_type, event_payload, status, attempts, created_at
                )
                VALUES
                    ($1::uuid, 'leave.approved', $2::jsonb, 'pending', 0, NOW() - INTERVAL '2 minutes'),
                    ($1::uuid, 'leave.approved', $2::jsonb, 'pending', 0, NOW() - INTERVAL '1 minute'),
                    ($1::uuid, 'calendar.event.requested', $2::jsonb, 'pending', 0, NOW() - INTERVAL '2 minutes'),
                    ($1::uuid, 'calendar.event.requested', $2::jsonb, 'processing', 1, NOW() - INTERVAL '1 minute');
                """,
                tid,
                json.dumps({"leave_request_id": req_id}),
            )
        finally:
            await conn.close()

        await engine.dispose()
        await asyncio.to_thread(_run_alembic, "upgrade", "head")

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            active_leave = await conn.fetchval(
                """
                SELECT count(*) FROM public.outbox_events
                WHERE tenant_id = $1::uuid
                  AND event_type = 'leave.approved'
                  AND event_payload->>'leave_request_id' = $2;
                """,
                tid,
                req_id,
            )
            active_cal = await conn.fetchval(
                """
                SELECT count(*) FROM public.outbox_events
                WHERE tenant_id = $1::uuid
                  AND event_type = 'calendar.event.requested'
                  AND event_payload->>'leave_request_id' = $2;
                """,
                tid,
                req_id,
            )
            suppressed = await conn.fetch(
                """
                SELECT status, processed_at
                FROM public.outbox_events
                WHERE tenant_id = $1::uuid
                  AND event_type = 'leave.duplicate_suppressed'
                  AND event_payload->>'leave_request_id' = $2;
                """,
                tid,
                req_id,
            )
            assert active_leave == 1
            assert active_cal == 1
            assert len(suppressed) == 2
            assert all(
                r["status"] == "published" and r["processed_at"] is not None for r in suppressed
            )

            indisvalid = await conn.fetchval(
                """
                SELECT i.indisvalid
                FROM pg_catalog.pg_index i
                JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'uq_outbox_leave_event_once';
                """
            )
            assert indisvalid is True

            await conn.execute("SET enable_seqscan = off;")
            plan_rows = await conn.fetch(
                """
                EXPLAIN (FORMAT TEXT)
                SELECT id FROM public.outbox_events
                WHERE tenant_id = $1::uuid
                  AND event_type = 'leave.approved'
                  AND (event_payload->>'leave_request_id') = $2
                  AND event_payload ? 'leave_request_id'
                  AND (event_type LIKE 'leave.%' OR event_type LIKE 'calendar.event.%')
                  AND event_type <> 'leave.duplicate_suppressed';
                """,
                tid,
                req_id,
            )
            await conn.execute("SET enable_seqscan = on;")
            plan_text = "\n".join(r[0] for r in plan_rows)
            assert "uq_outbox_leave_event_once" in plan_text

            await conn.execute(
                """
                DELETE FROM public.outbox_events
                WHERE tenant_id = $1::uuid AND event_payload->>'leave_request_id' = $2;
                """,
                tid,
                req_id,
            )
        finally:
            await conn.close()

        # Verify reversible downgrade -1 -> upgrade head cleanly
        await engine.dispose()
        await asyncio.to_thread(_run_alembic, "downgrade", "-1")
        await asyncio.to_thread(_run_alembic, "upgrade", "head")
    finally:
        await engine.dispose()
        await asyncio.to_thread(_run_alembic, "upgrade", "head")
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                """
                DELETE FROM public.outbox_events
                WHERE tenant_id = $1::uuid AND event_payload->>'leave_request_id' = $2;
                """,
                tid,
                req_id,
            )
        finally:
            await conn.close()
