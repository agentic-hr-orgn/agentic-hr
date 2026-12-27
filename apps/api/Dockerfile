# syntax=docker/dockerfile:1
# Agentic HR Core Backend Image (P2-55)
# Multi-stage non-root targets: `migrate`, `worker`, `api` (default)
# Keep monorepo root at /app and WORKDIR /app/apps/api so module-relative paths
# (alembic/, scripts/, repo root config) resolve identically to local development.

FROM python:3.13.18-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Install third-party dependencies first for layer caching
COPY pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/README.md ./apps/api/
RUN uv sync --frozen --no-dev --no-install-project --package agentic-hr-api

# Copy application source, migrations, and operational scripts (zero tests, zero .env)
COPY apps/api/alembic.ini ./apps/api/alembic.ini
COPY apps/api/alembic ./apps/api/alembic
COPY apps/api/app ./apps/api/app
COPY apps/api/scripts ./apps/api/scripts
COPY scripts/provision_db_roles.py scripts/bootstrap_env.py ./scripts/

RUN uv sync --frozen --no-dev --package agentic-hr-api

FROM python:3.13.18-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7 AS runtime-base

ARG WITH_OCR=true

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    AGENTIC_HR_LOCAL_STORAGE_ROOT=/var/lib/agentic-hr/storage \
    PORT=8000

RUN set -eux; \
    apt-get update; \
    if [ "${WITH_OCR}" = "true" ]; then \
        apt-get install -y --no-install-recommends ca-certificates tesseract-ocr tesseract-ocr-urd; \
    else \
        apt-get install -y --no-install-recommends ca-certificates; \
    fi; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 10001 appuser; \
    useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --no-create-home appuser; \
    mkdir -p /var/lib/agentic-hr/storage; \
    chown 10001:10001 /var/lib/agentic-hr/storage; \
    chmod 0700 /var/lib/agentic-hr/storage

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --from=builder --chown=10001:10001 /app/apps/api /app/apps/api
COPY --from=builder --chown=10001:10001 /app/scripts /app/scripts

RUN printf '%s\n' \
    '#!/bin/sh' \
    'set -eu' \
    'preflight_flag="${PREFLIGHT:-}"' \
    'if [ -z "$preflight_flag" ]; then' \
    '  case "${ENVIRONMENT:-}" in' \
    '    staging|production) preflight_flag="true" ;;' \
    '    *) preflight_flag="false" ;;' \
    '  esac' \
    'fi' \
    'if [ "$preflight_flag" = "true" ] || [ "$preflight_flag" = "1" ]; then' \
    '  python -m app.core.preflight' \
    'fi' \
    'exec "$@"' \
    > /usr/local/bin/docker-entrypoint.sh && chmod 0755 /usr/local/bin/docker-entrypoint.sh

WORKDIR /app/apps/api
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# --- Target: migrate (skips preflight to avoid alembic-head deadlock prior to upgrade) ---
FROM runtime-base AS migrate
ENV PREFLIGHT=false
HEALTHCHECK NONE
CMD ["alembic", "upgrade", "head"]

# --- Target: worker (Temporal + OutboxPublisherWorker) ---
FROM runtime-base AS worker
CMD ["python", "-m", "app.worker"]

# --- Target: api (default final stage) ---
FROM runtime-base AS api
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; port = os.environ.get('PORT') or os.environ.get('API_PORT') or '8000'; resp = urllib.request.urlopen(f'http://127.0.0.1:{port}/health/live', timeout=3); sys.exit(0 if resp.status == 200 else 1)"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers"]
