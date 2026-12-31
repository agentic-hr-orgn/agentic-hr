"""
Batch Progress & SSE Event Store for Stage 8 Bulk CV Intake (ADR 019).

Stores per-batch progress under Redis key `cv_batch:{tenant_id}:{batch_id}` (TTL 24h)
with an automatic process-local in-memory fallback for hermetic offline tests.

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
_MAX_STORED_EVENTS = 500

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


async def _write_state(key: str, state: dict[str, Any]) -> None:
    _MEM_STORE[key] = json.loads(json.dumps(state))
    try:
        client = await get_redis_client()
        await client.set(key, json.dumps(state), ex=CV_BATCH_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Redis unavailable for CV batch progress write (%s)", type(exc).__name__)


async def _read_state(key: str) -> dict[str, Any] | None:
    try:
        client = await get_redis_client()
        raw = await client.get(key)
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
    except Exception as exc:
        logger.debug("Redis unavailable for CV batch progress read (%s)", type(exc).__name__)
    cached = _MEM_STORE.get(key)
    if cached is not None:
        return json.loads(json.dumps(cached))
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
    """Initializes batch progress tracking and returns the created snapshot."""
    now_iso = datetime.now(UTC).isoformat()
    is_done = queued == 0
    final_status = "running"
    if is_done:
        final_status = "completed_with_errors" if immediate_failed > 0 else "completed"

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
        "events": list((initial_events or [])[:_MAX_STORED_EVENTS]),
    }
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        await _write_state(key, state)
    return state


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
    """
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        state = await _read_state(key)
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

        events: list[dict[str, Any]] = list(state.get("events") or [])
        if len(events) < _MAX_STORED_EVENTS:
            events.append(
                {
                    "filename": filename,
                    "status": outcome_status,
                    "application_id": application_id,
                    "error_code": error_code,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        state["events"] = events

        await _write_state(key, state)
        return state


async def finalize_batch_progress(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
) -> dict[str, Any] | None:
    """Marks batch progress terminal (`completed` or `completed_with_errors`)."""
    key = _redis_key(tenant_id, batch_id)
    async with _get_lock():
        state = await _read_state(key)
        if state is None:
            return None
        state["completed_at"] = datetime.now(UTC).isoformat()
        state["status"] = (
            "completed_with_errors" if int(state.get("failed", 0)) > 0 else "completed"
        )
        await _write_state(key, state)
        return state


async def get_batch_progress(
    *,
    tenant_id: UUID | str,
    batch_id: UUID | str,
) -> dict[str, Any] | None:
    """Reads the latest batch progress snapshot scoped strictly to `(tenant_id, batch_id)`."""
    key = _redis_key(tenant_id, batch_id)
    state = await _read_state(key)
    if state is None:
        return None
    if str(state.get("tenant_id")) != str(UUID(str(tenant_id))):
        return None
    return state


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
