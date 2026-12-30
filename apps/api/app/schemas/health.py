"""
Pydantic Schemas for System Health, Liveness, Readiness, and Diagnostics.
Used by GET /health/live, GET /health/ready, GET /health, and monitoring probes.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.core.platform_info import PLATFORM_STAGE_LABEL

DatabaseReadinessStatus = Literal["ok", "unavailable", "pgvector_missing", "migrations_pending"]


class DatabaseStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    connected: bool
    pgvector_enabled: bool


class ModelRoutingInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cheap: str
    strong: str
    embedding: str


class LivenessResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["alive"] = "alive"


class DatabaseReadinessCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ok: bool
    connected: bool
    pgvector_enabled: bool
    migrations_current: bool
    status: DatabaseReadinessStatus


class RedisReadinessCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ok: bool
    status: Literal["ok", "unavailable"]


class ReadinessChecks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    database: DatabaseReadinessCheck
    redis: RedisReadinessCheck


class ReadinessNonProdDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    current_heads: list[str]
    expected_heads: list[str]
    environment: str


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ready", "not_ready"]
    ready: bool
    checks: ReadinessChecks
    detail: ReadinessNonProdDetail | None = None


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["healthy", "degraded"] = "healthy"
    stage: str = PLATFORM_STAGE_LABEL
    environment: str | None = None
    version: str = "0.1.0"
    use_fake_integrations: bool | None = None
    database_connected: bool
    redis_connected: bool = True
    database: DatabaseStatus
    models: ModelRoutingInfo | None = None
    request_id: str | None = None
