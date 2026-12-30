"""
Health, liveness, and readiness check endpoints for Agentic HR Core.
Provides zero-dependency /health/live, bounded dependency-verifying /health/ready,
and diagnostic /health with truthful healthy/degraded status and Cache-Control: no-store.
"""

import asyncio
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.middleware import request_id_ctx
from app.core.platform_info import PLATFORM_STAGE_LABEL
from app.core.redis import check_redis_health
from app.db.session import check_db_health
from app.schemas.health import (
    DatabaseReadinessCheck,
    DatabaseReadinessStatus,
    DatabaseStatus,
    HealthResponse,
    LivenessResponse,
    ModelRoutingInfo,
    ReadinessChecks,
    ReadinessNonProdDetail,
    ReadinessResponse,
    RedisReadinessCheck,
)

router = APIRouter(tags=["Health"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _normalize_db_status(raw_status: object, db_ready: bool) -> DatabaseReadinessStatus:
    if raw_status == "ok":
        return "ok"
    if raw_status == "unavailable":
        return "unavailable"
    if raw_status == "pgvector_missing":
        return "pgvector_missing"
    if raw_status == "migrations_pending":
        return "migrations_pending"
    return "ok" if db_ready else "unavailable"


@router.get(
    "/health/live",
    response_model=LivenessResponse,
    summary="Liveness probe",
    description="Zero-dependency process liveness probe always returning HTTP 200.",
)
async def get_health_live(response: Response) -> LivenessResponse:
    response.headers["Cache-Control"] = "no-store"
    return LivenessResponse(status="alive")


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
    summary="Readiness probe",
    description=(
        "Concurrently checks Postgres connectivity, pgvector extension, Alembic head revision, "
        "and Redis PING (each bounded to 2.0s). Returns 200 only when all required checks pass."
    ),
)
async def get_health_ready() -> JSONResponse:
    db_health, redis_ok = await asyncio.gather(check_db_health(), check_redis_health())

    connected = bool(db_health.get("connected", False))
    pgvector_enabled = bool(db_health.get("pgvector_enabled", False))
    migrations_current = bool(db_health.get("migrations_current", False))
    db_ready = connected and pgvector_enabled and migrations_current
    redis_ready = bool(redis_ok)
    all_ready = db_ready and redis_ready

    db_status = _normalize_db_status(db_health.get("status"), db_ready)
    redis_status: Literal["ok", "unavailable"] = "ok" if redis_ready else "unavailable"

    detail: ReadinessNonProdDetail | None = None
    if settings.is_non_production:
        raw_current = db_health.get("current_heads") or ()
        raw_expected = db_health.get("expected_heads") or ()
        detail = ReadinessNonProdDetail(
            current_heads=[str(h) for h in raw_current],
            expected_heads=[str(h) for h in raw_expected],
            environment=settings.ENVIRONMENT,
        )

    payload = ReadinessResponse(
        status="ready" if all_ready else "not_ready",
        ready=all_ready,
        checks=ReadinessChecks(
            database=DatabaseReadinessCheck(
                ok=db_ready,
                connected=connected,
                pgvector_enabled=pgvector_enabled,
                migrations_current=migrations_current,
                status=db_status,
            ),
            redis=RedisReadinessCheck(
                ok=redis_ready,
                status=redis_status,
            ),
        ),
        detail=detail,
    )

    return JSONResponse(
        status_code=200 if all_ready else 503,
        content=payload.model_dump(exclude_none=True),
        headers=_NO_STORE_HEADERS,
    )


@router.get(
    "/health",
    response_model=HealthResponse,
    response_model_exclude_none=True,
    summary="Health check probe",
    description=(
        "Returns truthful service status ('healthy' when DB and Redis pass, else 'degraded'), "
        "database connectivity, pgvector presence, Redis availability, and (non-prod only) "
        "environment, fake-mode flag, and AI model routing."
    ),
)
async def get_health(request: Request, response: Response) -> HealthResponse:
    response.headers["Cache-Control"] = "no-store"
    request_id = getattr(request.state, "request_id", None) or request_id_ctx.get(None)
    db_health, redis_ok = await asyncio.gather(check_db_health(), check_redis_health())

    connected = bool(db_health.get("connected", False))
    pgvector_enabled = bool(db_health.get("pgvector_enabled", False))
    migrations_current = bool(db_health.get("migrations_current", True))
    redis_ready = bool(redis_ok)
    all_healthy = connected and pgvector_enabled and migrations_current and redis_ready

    is_non_prod = settings.is_non_production
    return HealthResponse(
        status="healthy" if all_healthy else "degraded",
        stage=PLATFORM_STAGE_LABEL,
        environment=settings.ENVIRONMENT if is_non_prod else None,
        version="0.1.0",
        use_fake_integrations=settings.USE_FAKE_INTEGRATIONS if is_non_prod else None,
        database_connected=connected,
        redis_connected=redis_ready,
        database=DatabaseStatus(
            connected=connected,
            pgvector_enabled=pgvector_enabled,
        ),
        models=(
            ModelRoutingInfo(
                cheap=settings.CHEAP_MODEL,
                strong=settings.STRONG_MODEL,
                embedding=settings.EMBEDDING_MODEL,
            )
            if is_non_prod
            else None
        ),
        request_id=request_id,
    )
