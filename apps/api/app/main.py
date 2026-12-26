"""
FastAPI Application Entry Point for Agentic HR Core.
Configures structured JSON logging, Request ID middleware, unified error handling, and API routing.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.api import build_api_router
from app.api.v1.endpoints.health import router as health_router
from app.core.config import settings
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import RequestIDMiddleware
from app.core.observability import (
    flush_and_shutdown_observability,
    probe_pgvector_on_startup,
)
from app.core.platform_info import PLATFORM_STAGE_LABEL
from app.core.redis import close_redis
from app.db.session import close_migration_probe_engine
from app.routers.synthetic import router as synthetic_router

# 1. Initialize structured JSON logging (module-scope to prevent duplicate handlers)
setup_logging(log_level="INFO" if not settings.DEBUG else "DEBUG")
logger = logging.getLogger("agentic_hr.main")

# 2. Initialize Sentry (staging and production only, module-scope)
if settings.SENTRY_DSN and not settings.is_non_production:
    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.ENVIRONMENT,
            traces_sample_rate=0.1,
        )
        logger.info("Sentry monitoring initialized.")
    except Exception as exc:
        logger.warning(f"Failed to initialize Sentry: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan managing async connection pools and observability."""
    await probe_pgvector_on_startup()
    yield
    await close_migration_probe_engine()
    await close_redis()
    await asyncio.to_thread(flush_and_shutdown_observability, 5.0)


def create_app() -> FastAPI:
    """Create and configure a FastAPI application instance from current settings."""
    docs_enabled = settings.is_non_production

    application = FastAPI(
        title=settings.PROJECT_NAME,
        version="0.1.0",
        description="Agentic HR Core API - Workforce Automation for SMEs",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )

    # Attach Middleware (Request ID middleware must wrap request processing)
    application.add_middleware(RequestIDMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "Origin",
            "Idempotency-Key",
            "X-Idempotency-Key",
            "X-Request-ID",
        ],
    )

    # Register Unified Error Handlers (Consistent JSON error contract)
    register_error_handlers(application)

    # Mount Routers
    # Primary health probe: GET /health
    application.include_router(health_router)
    # Backward-compatibility alias: GET /api/health
    application.include_router(health_router, prefix="/api")
    # V1 API Routes: /api/v1/... (built dynamically so env-gated routes match settings)
    application.include_router(build_api_router(), prefix="/api/v1")
    # Preserved Stage 1 Synthetic Routes: /api/synthetic/... (strictly non-production only)
    if docs_enabled:
        application.include_router(synthetic_router, prefix="/api")

    @application.get("/")
    async def root() -> dict[str, object]:
        """Root platform metadata endpoint."""
        return {
            "app": settings.PROJECT_NAME,
            "stage": PLATFORM_STAGE_LABEL,
            "docs": "/docs" if docs_enabled else None,
            "health": "/health",
            "use_fake_integrations": settings.USE_FAKE_INTEGRATIONS,
        }

    return application


# 3. Module-level FastAPI application instance
app = create_app()
