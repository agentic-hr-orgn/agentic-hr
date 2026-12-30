# Production Deployment & Container Operations Runbook (`P2-55`)

This runbook covers building, verifying, migrating, and deploying the non-root multi-stage container images for **Agentic HR Core**.

## 1. Container Targets & Pinned Base Images

| Image / Target | Dockerfile | Base Image (Pinned Digest) | Non-Root User | Default Command |
| :--- | :--- | :--- | :--- | :--- |
| `api` (default) | `apps/api/Dockerfile` | `python:3.13.18-slim-bookworm` + `uv:0.13.17` | `10001:10001` | `uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers` |
| `worker` | `apps/api/Dockerfile` | `python:3.13.18-slim-bookworm` + `uv:0.13.17` | `10001:10001` | `python -m app.worker` |
| `migrate` | `apps/api/Dockerfile` | `python:3.13.18-slim-bookworm` + `uv:0.13.17` | `10001:10001` | `alembic upgrade head` (`PREFLIGHT=false`) |
| `web` | `apps/web/Dockerfile` | `node:24.24.0-bookworm-slim` (`pnpm@12.16.1`) | `10001:10001` | `node apps/web/server.js` (Next.js standalone) |

All builds use the repository root as the Docker build context (`.`) and respect `.dockerignore` (excludes `.env*`, `apps/api/tests`, `docs`, `node_modules`, `.next*`, `.local_storage`, and build artifacts).

## 2. Build Commands

```powershell
# Backend targets (set --build-arg WITH_OCR=false to omit Tesseract/Urdu OCR packages)
docker build -f apps/api/Dockerfile --target migrate -t agentic-hr-api:migrate .
docker build -f apps/api/Dockerfile --target worker  -t agentic-hr-api:worker  .
docker build -f apps/api/Dockerfile --target api     -t agentic-hr-api:api     .

# Frontend standalone image (NEXT_PUBLIC_* values are baked at build time!)
docker build -f apps/web/Dockerfile `
  --build-arg NEXT_PUBLIC_API_URL="https://api.example.com" `
  --build-arg NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY="pk_live_<your-publishable-key>" `
  --build-arg NEXT_PUBLIC_FEATURE_RECRUITMENT="" `
  -t agentic-hr-web:prod .
```

> [!IMPORTANT]
> Never pass server secrets (`CLERK_SECRET_KEY`, `DATABASE_URL`, `FIELD_ENCRYPTION_KEY`, model API keys) as Docker `--build-arg` values. Only `NEXT_PUBLIC_*` variables belong in `apps/web/Dockerfile` build args; changing any `NEXT_PUBLIC_*` value requires rebuilding the `web` image.

## 3. Rollout Ordering

Deploy in strict order to prevent schema skew and preflight deadlocks:

1. **Migrate** (uses `MIGRATION_DATABASE_URL`, `PREFLIGHT=false`):
   ```powershell
   docker run --rm --env-file .env.migrate agentic-hr-api:migrate
   ```
2. **Verify / provision DB roles** (initial bootstrap or credential rotation only):
   ```powershell
   docker run --rm --env-file .env.roles agentic-hr-api:migrate python /app/scripts/provision_db_roles.py
   ```
3. **API & Worker** (use least-privilege `DATABASE_URL` only — **no** `MIGRATION_DATABASE_URL` required at runtime after Migration `0031`; `PREFLIGHT=true` default in `staging`/`production`):
   - `docker-entrypoint.sh` executes `python -m app.core.preflight` and aborts startup if any check fails, then `exec "$@"` replaces PID 1 so `SIGTERM` reaches `uvicorn` / `python -m app.worker` directly.
   - `agentic_hr_app` holds read-only `SELECT` on `public.alembic_version` so both `preflight.py` and `/health/ready` verify migration currency without table-owner credentials.
4. **Web**: deploy `agentic-hr-web:prod` pointing at the verified `NEXT_PUBLIC_API_URL`.

## 4. Preflight Checks (`python -m app.core.preflight`)

Run standalone or via entrypoint (`PREFLIGHT=true`):

- `settings`: validates all `Settings` guards (incl. `FIELD_ENCRYPTION_KEY_ID != "dev-kek-v1"` and `MODEL_FALLBACK_DATA_PROCESSING_ACK=true` if AI fallback tiers are configured).
- `kek_registry`: validates `KeyRegistry.from_settings()` (active key ID + key count only).
- `db_role`: rejects `SUPERUSER` or `BYPASSRLS` in `staging`/`production`.
- `db_rls_and_grants`: asserts Forced RLS on all tenant tables and zero `TRUNCATE` grants for the app role.
- `db_extensions`: asserts `vector` and `pg_trgm` extensions are installed.
- `alembic_head`: asserts live `public.alembic_version` equals code Alembic head(s).
- `redis`: bounded Redis `PING`.
- `object_storage`: read/head-only check (`os.access(..., R_OK)` on local without writes; `head_bucket` on S3; `get_bucket` on GCS).

## 5. Health Probes & Reverse Proxy Configuration

- **Liveness Probe (`GET /health/live`)**: Zero-dependency process probe; wired into `apps/api/Dockerfile` `HEALTHCHECK` respecting `${PORT:-8000}`.
- **Readiness Probe (`GET /health/ready`)**: Verifies Postgres connectivity, `pgvector`, Alembic head match, and Redis `PING` within a 2.0s deadline; returns `503` when any dependency is degraded.
- **Web Probe (`GET /sign-in`)**: Wired into `apps/web/Dockerfile` `HEALTHCHECK` respecting `${PORT:-3000}`.
- **Reverse Proxy**: `uvicorn` runs with `--proxy-headers` and binds `0.0.0.0:${PORT:-8000}`; restrict ingress to your trusted reverse proxy / load balancer and terminate TLS at the edge.

## 6. Post-Deploy Checks

- Confirm `id -u` is `10001` inside every container.
- Confirm `/health/ready` returns HTTP `200` and `"ready": true`.
- Confirm zero `.env`, `apps/api/tests`, `docs`, or `*.map` files exist in runtime images (enforced in `.github/workflows/ci.yml`'s `docker-build` job).
