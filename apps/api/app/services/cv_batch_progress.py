"""
Batch Progress & SSE Event Store for Stage 8 Bulk CV Intake (ADR 019).

Stores per-batch progress in-memory under a per-event-loop lock and flushes
to Redis key `cv_batch:{tenant_id}:{batch_id}` (TTL 24h) on init, finalize,
every 10th processed item (or every item when `queued <= 25`), eliminating
O(N^2) Redis rewrite overhead on 500-CV batches.

Invariant:
At completion, `processed + failed + skipped_exact_duplicates == uploaded`
and `processed == parsed + needs_review`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.core.redis import get_redis_client

logger = logging.getLogger("agentic_hr.services.cv_batch_progress")

CV_BATCH_TTL_SECONDS = 86400  # 24 hours
_MAX_STORED_EVENTS = 100
_SMALL_BATCH_FLUSH_THRESHOLD = 25
_REDIS_FLUSH_INTERVAL = 10

_MEM_STORE: dict[str, dict[str, Any]] = {}
_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOOP_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOCKS[loop] = lock
    return lock


def _redis_key(tenant_id: UUID | str, batch_id: UUID | str) -> str:
    return f"cv_batch:{UUID(str(tenant_id))}:{UUID(str(batch_id))}"


def _snapshot_copy(state: dict[str, Any]) -> dict[str, Any]:
    copied = dict(state)
    copied["events"] = [dict(ev) for ev in (state.get("events") or [])]
    return copied


async def _flush_to_redis(key: str, state: dict[str, Any]) -> None:
    try:
        client = await get_redis_client()
        await client.set(key, json.dumps(state), ex=CV_BATCH_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Redis unavailable for CV batch progress write (%s)", type(exc).__name__)


async def _read_from_redis(key: str) -> dict[str, Any] | None:
    """Reads and parses a batch progress snapshot directly from Redis."""
    try:
        client = await get_redis_client()
        raw = await client.get(key)
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
    except Exception as exc:
        logger.debug("Redis unavailable for CV batch progress read (%s)", type(exc).__name__)
    return None


async def _read_state_locked(key: str) -> dict[str, Any] | None:
    cached = _MEM_STORE.get(key)
    if cached is not None:
        return cached
    parsed = await _read_from_redis(key)
    if parsed is not None:
        _MEM_STORE[key] = parsed
        return parsed
    return None


async def init_batch_progress(
    *,
    tenant_id: UUID | str,
    job_id: UUID | str,
    batch_id: UUID | str,
    uploaded: int,
    skipped_exact_duplicates: int,
    queued: int,
    immediate_failed: int,
    initial_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Initializes batch progress tracking and flushes the initial snapshot to Redis."""
    now_iso = datetime.now(UTC).isoformat()
    is_done = queued == 0
    final_status = "running"
    if is_done:
        final_status = "completed_with_errors" if immediate_failed > 0 else "completed"

    trimmed_events = [dict(ev) for ev in (initial_events or [])[-_MAX_STORED_EVENTS:]]
    state: dict[str, Any] = {
        "batch_id": str(batch_id),
        "job_id": str(job_id),
        "tenant_id": str(tenant_id),
        "uploaded": int(uploaded),
        "skipped_exact_duplicates": int(skipped_exact_duplicates),
        "queued": int(queued),
        "processed": 0,
        "parsed": 0,
        "needs_review": 0,
        "failed": int(immediate_failed),
        "status": final_status,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "started_at": now_iso,
        "completed_at": now_iso if is_done else None,
        "events": trimmed_events,
    }
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        _MEM_STORE[key] = state
        await _flush_to_redis(key, state)
        return _snapshot_copy(state)


async def record_batch_item_outcome(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
    filename: str,
    outcome_status: str,
    application_id: str | None = None,
    error_code: str | None = None,
    total_tokens: int = 0,
    estimated_cost_usd: float | None = None,
) -> dict[str, Any] | None:
    """
    Atomically increments batch progress counters after one CV item finishes.
    `outcome_status`: `'parsed'`, `'needs_review'`, or `'failed'`.
    Flushes to Redis every item when `queued <= 25` or every 10th settled item.
    """
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        state = await _read_state_locked(key)
        if state is None:
            return None

        if outcome_status == "parsed":
            state["processed"] = int(state["processed"]) + 1
            state["parsed"] = int(state["parsed"]) + 1
        elif outcome_status == "needs_review":
            state["processed"] = int(state["processed"]) + 1
            state["needs_review"] = int(state["needs_review"]) + 1
        else:
            state["failed"] = int(state["failed"]) + 1

        state["total_tokens"] = int(state.get("total_tokens", 0)) + max(0, int(total_tokens))
        if estimated_cost_usd is not None:
            state["estimated_cost_usd"] = round(
                float(state.get("estimated_cost_usd", 0.0)) + float(estimated_cost_usd),
                8,
            )

        events: list[dict[str, Any]] = state["events"]
        events.append(
            {
                "filename": filename,
                "status": outcome_status,
                "application_id": application_id,
                "error_code": error_code,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        if len(events) > _MAX_STORED_EVENTS:
            del events[: len(events) - _MAX_STORED_EVENTS]

        queued = int(state.get("queued", 0))
        settled = int(state["processed"]) + int(state["failed"])
        if queued <= _SMALL_BATCH_FLUSH_THRESHOLD or (settled % _REDIS_FLUSH_INTERVAL == 0):
            await _flush_to_redis(key, state)

        return _snapshot_copy(state)


async def finalize_batch_progress(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
) -> dict[str, Any] | None:
    """Marks batch progress terminal (`completed` or `completed_with_errors`) and flushes Redis."""
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        state = await _read_state_locked(key)
        if state is None:
            return None
        state["completed_at"] = datetime.now(UTC).isoformat()
        state["status"] = (
            "completed_with_errors" if int(state.get("failed", 0)) > 0 else "completed"
        )
        await _flush_to_redis(key, state)
        return _snapshot_copy(state)


async def get_batch_progress(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
) -> dict[str, Any] | None:
    """
    Reads the latest batch progress snapshot scoped strictly to `(tenant_id, batch_id)`.
    Reads Redis first so the `api` container always observes progress flushed by a
    separate Temporal `worker` container, falling back to `_MEM_STORE` only when Redis
    returns `None`.
    """
    key = _redis_key(tenant_id, batch_id)
    redis_state = await _read_from_redis(key)
    async with _get_lock():
        state = redis_state if redis_state is not None else _MEM_STORE.get(key)
        if state is None:
            return None
        if str(state.get("tenant_id")) != str(UUID(str(tenant_id))):
            return None
        return _snapshot_copy(state)


async def clear_batch_progress(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
) -> None:
    """Deletes a batch progress record (used in test cleanup)."""
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        _MEM_STORE.pop(key, None)
        try:
            client = await get_redis_client()
            await client.delete(key)
        except Exception as exc:
            logger.debug("Redis unavailable for CV batch progress delete (%s)", type(exc).__name__)
