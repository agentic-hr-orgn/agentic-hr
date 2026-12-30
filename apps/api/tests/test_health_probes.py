"""
Paired regression & adversarial tests for P2-51:
Truthful /health/live, /health/ready, and /health probes with bounded 2.0s checks,
Alembic head verification, Redis PING, Cache-Control: no-store, staging/prod redaction,
and removal of the dead app.routers.health module.
"""

import asyncio
import importlib
from pathlib import Path

import httpx
import pytest

import app.api.v1.endpoints.health as health_endpoint_mod
import app.routers as routers_pkg
from app.core.config import settings
from app.core.platform_info import PLATFORM_STAGE_LABEL
from app.main import create_app


def _healthy_db_payload() -> dict[str, object]:
    return {
        "connected": True,
        "pgvector_enabled": True,
        "migrations_current": True,
        "status": "ok",
        "current_heads": ("0031",),
        "expected_heads": ("0031",),
    }


def test_dead_routers_health_module_removed() -> None:
    dead_path = Path(__file__).resolve().parent.parent / "app" / "routers" / "health.py"
    assert not dead_path.exists()
    assert not hasattr(routers_pkg, "health_router")
    assert "health_router" not in routers_pkg.__all__
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.routers.health")


@pytest.mark.asyncio
async def test_health_live_always_200_with_no_store_even_when_deps_down(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom_db() -> dict[str, object]:
        raise AssertionError("Liveness probe must never call DB health check")

    async def _boom_redis() -> bool:
        raise AssertionError("Liveness probe must never call Redis health check")

    monkeypatch.setattr(health_endpoint_mod, "check_db_health", _boom_db)
    monkeypatch.setattr(health_endpoint_mod, "check_redis_health", _boom_redis)

    resp = await async_client.get("/health/live")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {"status": "alive"}

    # Aliases also mounted cleanly
    assert (await async_client.get("/api/health/live")).status_code == 200
    assert (await async_client.get("/api/v1/health/live")).status_code == 200


@pytest.mark.asyncio
async def test_health_ready_returns_200_when_all_checks_pass(
    async_client: httpx.AsyncClient,
) -> None:
    resp = await async_client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["status"] == "ready"
    assert body["ready"] is True
    assert body["checks"]["database"] == {
        "ok": True,
        "connected": True,
        "pgvector_enabled": True,
        "migrations_current": True,
        "status": "ok",
    }
    assert body["checks"]["redis"] == {"ok": True, "status": "ok"}
    # Non-production includes diagnostic head detail
    assert "detail" in body
    assert body["detail"]["current_heads"] == body["detail"]["expected_heads"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("db_result", "redis_result", "expected_db_status", "expected_redis_status"),
    [
        (
            {
                "connected": False,
                "pgvector_enabled": False,
                "migrations_current": False,
                "status": "unavailable",
                "current_heads": (),
                "expected_heads": ("0031",),
            },
            True,
            "unavailable",
            "ok",
        ),
        (
            {
                "connected": True,
                "pgvector_enabled": False,
                "migrations_current": True,
                "status": "pgvector_missing",
                "current_heads": ("0031",),
                "expected_heads": ("0031",),
            },
            True,
            "pgvector_missing",
            "ok",
        ),
        (
            {
                "connected": True,
                "pgvector_enabled": True,
                "migrations_current": False,
                "status": "migrations_pending",
                "current_heads": ("0030",),
                "expected_heads": ("0031",),
            },
            True,
            "migrations_pending",
            "ok",
        ),
        (
            _healthy_db_payload(),
            False,
            "ok",
            "unavailable",
        ),
    ],
)
async def test_health_ready_returns_503_on_each_dependency_failure(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    db_result: dict[str, object],
    redis_result: bool,
    expected_db_status: str,
    expected_redis_status: str,
) -> None:
    async def _fake_db() -> dict[str, object]:
        return db_result

    async def _fake_redis() -> bool:
        return redis_result

    monkeypatch.setattr(health_endpoint_mod, "check_db_health", _fake_db)
    monkeypatch.setattr(health_endpoint_mod, "check_redis_health", _fake_redis)

    resp = await async_client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["ready"] is False
    assert body["checks"]["database"]["status"] == expected_db_status
    assert body["checks"]["redis"]["status"] == expected_redis_status


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["staging", "production"])
async def test_health_ready_redacts_internal_details_in_staging_and_production(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    async def _fake_db() -> dict[str, object]:
        return {
            "connected": True,
            "pgvector_enabled": True,
            "migrations_current": False,
            "status": "migrations_pending",
            "current_heads": ("0030",),
            "expected_heads": ("0031",),
        }

    async def _fake_redis() -> bool:
        return False

    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
    monkeypatch.setattr(health_endpoint_mod, "check_db_health", _fake_db)
    monkeypatch.setattr(health_endpoint_mod, "check_redis_health", _fake_redis)

    resp = await async_client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    raw = resp.text
    assert set(body.keys()) == {"status", "ready", "checks"}
    assert "detail" not in body
    assert "0030" not in raw
    assert "0031" not in raw
    assert "postgresql" not in raw.lower()
    assert "redis://" not in raw.lower()
    assert "localhost" not in raw.lower()

    # GET /health also omits models, environment, and use_fake_integrations in staging/prod
    h_resp = await async_client.get("/health")
    assert h_resp.status_code == 200
    h_body = h_resp.json()
    assert "models" not in h_body
    assert "environment" not in h_body
    assert "use_fake_integrations" not in h_body
    assert {
        "status",
        "database_connected",
        "redis_connected",
        "database",
        "version",
        "request_id",
    }.issubset(h_body.keys())


@pytest.mark.asyncio
async def test_health_endpoint_truthful_degraded_and_shared_stage_label(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_resp = await async_client.get("/")
    assert root_resp.status_code == 200
    assert root_resp.json()["stage"] == PLATFORM_STAGE_LABEL

    # Healthy path
    healthy_resp = await async_client.get("/health")
    assert healthy_resp.status_code == 200
    assert healthy_resp.headers.get("cache-control") == "no-store"
    h_data = healthy_resp.json()
    assert h_data["status"] == "healthy"
    assert h_data["stage"] == PLATFORM_STAGE_LABEL
    assert h_data["redis_connected"] is True

    # Degraded when Redis is down
    async def _redis_down() -> bool:
        return False

    monkeypatch.setattr(health_endpoint_mod, "check_redis_health", _redis_down)
    for path in ("/health", "/api/health", "/api/v1/health"):
        deg_resp = await async_client.get(path)
        assert deg_resp.status_code == 200
        assert deg_resp.headers.get("cache-control") == "no-store"
        deg = deg_resp.json()
        assert deg["status"] == "degraded"
        assert deg["redis_connected"] is False
        assert deg["stage"] == PLATFORM_STAGE_LABEL


@pytest.mark.asyncio
async def test_check_redis_health_bounds_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.redis as redis_mod

    async def _slow_ping() -> bool:
        await asyncio.sleep(5.0)
        return True

    monkeypatch.setattr(redis_mod, "is_redis_healthy", _slow_ping)
    started = asyncio.get_running_loop().time()
    result = await redis_mod.check_redis_health()
    elapsed = asyncio.get_running_loop().time() - started
    assert result is False
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_root_and_health_share_stage_label_on_fresh_app() -> None:
    fresh = create_app()
    transport = httpx.ASGITransport(app=fresh)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        root_stage = (await client.get("/")).json()["stage"]
        health_stage = (await client.get("/health")).json()["stage"]
    assert root_stage == health_stage == PLATFORM_STAGE_LABEL
