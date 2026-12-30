# Database Credential Rotation Runbook (`P0-01`)

> [!CAUTION]
> All credentials previously committed to `.env.example`, `docker-compose.yml`, `.github/workflows/ci.yml`, `scripts/init-db.sql`, `apps/api/alembic/versions/0003_enable_row_level_security.py`, `apps/api/app/core/config.py`, and `apps/api/tests/test_database_rls.py` (including the legacy `<role>_secret` defaults for `agentic_hr_app` and `agentic_hr_migrator`, the local `postgres` superuser default, and the legacy development `SECRET_KEY`) **must be treated as compromised**.

---

## 1. Rotate Local Development Credentials

### Option A (Recommended Clean Reset)

1. Remove any old compromised `POSTGRES_PASSWORD`, `DB_APP_PASSWORD`, `DB_MIGRATOR_PASSWORD`, `DATABASE_URL`, `MIGRATION_DATABASE_URL`, or `SECRET_KEY` entries in `.env` and regenerate strong random credentials:

   ```powershell
   uv run python scripts/bootstrap_env.py
   ```

2. Reset the local Docker database volume and start fresh containers with the new `POSTGRES_PASSWORD` from `.env`:

   ```powershell
   docker compose down -v
   docker compose up -d
   ```

3. Wait for `agentic_hr_db` to become healthy, then apply migrations, provision role credentials, and seed synthetic data:

   ```powershell
   docker exec agentic_hr_db pg_isready -U postgres -d agentic_hr
   cd apps/api
   uv run alembic upgrade head
   cd ../..
   uv run --package agentic-hr-api python scripts/provision_db_roles.py
   uv run python apps/api/scripts/seed.py
   ```

### Option B (In-Place Rotation Without Dropping Volume)

1. Remove any old compromised credential entries in `.env` and regenerate fresh local secrets:

   ```powershell
   uv run python scripts/bootstrap_env.py
   ```

2. Rotate the `postgres` superuser password inside the running Docker container **first** so it matches the new `POSTGRES_PASSWORD` / `MIGRATION_DATABASE_URL` in `.env` before running Alembic or role provisioning:

   ```powershell
   docker exec -it agentic_hr_db psql -U postgres -c "\password postgres"
   ```

3. Apply migrations and update `agentic_hr_app` and `agentic_hr_migrator` passwords to match `.env`:

   ```powershell
   cd apps/api
   uv run alembic upgrade head
   cd ../..
   uv run --package agentic-hr-api python scripts/provision_db_roles.py
   ```

---

## 2. Rotate Deployed / Staging / Production Credentials

1. Generate fresh >= 24-character random passwords in your secret manager (AWS Secrets Manager / GCP Secret Manager / Vault) for:
   - `DB_APP_PASSWORD` (updates `DATABASE_URL` for `agentic_hr_app`)
   - `DB_MIGRATOR_PASSWORD` (updates `MIGRATION_DATABASE_URL` for `agentic_hr_migrator`)
   - Superuser / RDS master password (updates `PROVISION_ADMIN_URL`)
   - `SECRET_KEY` (>= 32 chars) and `FIELD_ENCRYPTION_KEY` (rotated via `FIELD_ENCRYPTION_SECONDARY_KEYS` envelope re-wrapping)
2. Run `provision_db_roles.py` against the target cluster with `PROVISION_ADMIN_URL`, `DB_APP_PASSWORD`, and `DB_MIGRATOR_PASSWORD` exported in a secure admin session (never stored on disk):

   ```bash
   uv run --package agentic-hr-api python scripts/provision_db_roles.py
   ```

   Or rotate directly via parameterized PostgreSQL `format('%I', '%L')` inside `psql`:

   ```sql
   \prompt 'New app password: ' new_app_pw
   SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', 'agentic_hr_app', :'new_app_pw') \gexec
   ```

3. Roll application API and Temporal worker deployments to pick up the new `DATABASE_URL` secret (runtime containers no longer require `MIGRATION_DATABASE_URL` after Migration `0031`), then update the `migrate` job's `MIGRATION_DATABASE_URL` secret, verify `/health/ready`, and run `uv run alembic current`.

---

## 3. Audit Git History with Gitleaks

Scan the full git commit history locally and verify `.pre-commit-config.yaml` is active:

```powershell
gitleaks detect --log-opts="--all" -v
pre-commit install
```

> [!IMPORTANT]
> **Git History Rewrite Policy**: Purging historical commits with `git filter-repo` alters commit SHAs across all clones and pull requests. Rewriting git history is **strictly an explicit repository owner decision** and must only be executed after coordinating with all contributors and rotating every exposed secret first.
