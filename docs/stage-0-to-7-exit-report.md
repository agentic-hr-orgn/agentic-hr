# Stage 0 to 7 Pre-Stage-8 Exit Verification Report

- **Generated:** `2026-12-29T19:29:12.291183+00:00` (Run date `2026-12-29`)
- **Branch:** `chore/s6-exit-signoff-docs-tails`
- **Alembic Head:** `0030 (head)`
- **Overall Verdict:** **PASS (Criterion 6 PENDING-OWNER)**
- **Finding Ledger (`docs/verification/finding-ledger.json`):** `112` total (`70` Master Audit + `42` Sprint 1–6 hardening), valid=`True`

> **Note on Criterion 6 (`PENDING-OWNER`):** Real-model Stage 7 evaluation requires live provider API keys and is never marked `PASS` without a verified real-model artifact (`--real-eval-report <path>`). Trigger `.github/workflows/nightly-real-eval.yml` with live secrets to close Criterion 6.

## Pre-Stage-8 Exit Criteria Results (Master Audit Section 6)

| # | Criterion | Status | Exit Code | Duration (s) | Log Path | Notes |
| :---: | :--- | :---: | :---: | :---: | :--- | :--- |
| 1 | Ruff lint & format checks | **PASS** | `0` | `0.32` | `docs/verification/pre-stage8/2026-12-29/01-lint.log` |  |
| 2 | Empty-DB Alembic upgrade/downgrade/upgrade & zero SQL password literals | **PASS** | `0` | `21.75` | `docs/verification/pre-stage8/2026-12-29/02-migrations.log` | Empty-DB upgrade -> downgrade base -> upgrade head succeeded; scratch DB dropped. |
| 3 | Full offline socket-restricted hermetic pytest suite | **PASS** | `0` | `725.78` | `docs/verification/pre-stage8/2026-12-29/03-backend-hermetic.log` |  |
| 4 | Startup config, Clerk auth, JWT leeway & test-route gating guards | **PASS** | `0` | `17.23` | `docs/verification/pre-stage8/2026-12-29/04-startup-guards.log` |  |
| 5 | Multi-tenant vector recall (>= 90% Recall@5 across 12+ tenants) | **PASS** | `0` | `20.69` | `docs/verification/pre-stage8/2026-12-29/05-multitenant-recall.log` |  |
| 6 | Real-model Stage 7 evaluation gate (accuracy, citations, abstentions, p95) | **PENDING-OWNER** | `—` | `0.00` | `docs/verification/pre-stage8/2026-12-29/06-real-model-eval.log` | Requires live provider keys (run nightly-real-eval.yml or pass --real-eval-report <path>). |
| 7 | Web typecheck, lint, unit tests, build, bundle scan, build:e2e, mocked+live E2E & axe | **PASS** | `0` | `256.35` | `docs/verification/pre-stage8/2026-12-29/07-web-live-e2e-axe.log` | Fresh `.next-e2e` rebuilt via `build:e2e` before `test:e2e` (27 mocked + 13 live Playwright E2E, 0 serious/critical axe). |
| 8 | Dependency audits (pnpm + pip-audit) and gitleaks full-history scan | **PASS** | `0` | `112.86` | `docs/verification/pre-stage8/2026-12-29/08-deps-and-secrets.log` | pnpm audit --prod: 0 vulnerabilities; pip-audit: 0 fixable advisories; 5 upstream-unfixed: orjson==3.13.0 PYSEC-2026-4403 (no upstream fix), orjson==3.13.0 PYSEC-2026-4404 (no upstream fix), orjson==3.13.0 PYSEC-2026-4405 (no upstream fix), orjson==3.13.0 PYSEC-2026-4406 (no upstream fix), pillow==13.0.0 CVE-2026-137940 (no upstream fix); gitleaks: exit 0 (Option B baseline) |
| 9 | Live-schema invariants, least-privilege grants & preflight contract | **PASS** | `0` | `13.66` | `docs/verification/pre-stage8/2026-12-29/09-live-schema-invariants.log` |  |
| 10 | Employees-based Sheets reconcile_drift, RAW formula safety & contract fixtures | **PASS** | `0` | `12.42` | `docs/verification/pre-stage8/2026-12-29/10-sheets-reconcile-raw.log` |  |

## Documented Upstream-Unfixed Dependency Advisories (Criterion 8)

Verified zero-fix-available via `uv lock --dry-run --upgrade-package orjson --upgrade-package pillow` on `2026-12-29`:
- `orjson==3.13.0`: `PYSEC-2026-4403`, `PYSEC-2026-4404`, `PYSEC-2026-4405`, `PYSEC-2026-4406` (no upstream fix)
- `pillow==13.0.0`: `CVE-2026-137940` (no upstream fix)

## Raw Log Hygiene

Teed secret-scrubbed logs reside under `docs/verification/pre-stage8/2026-12-29/` and are excluded from git via `*.log` in `.gitignore`.
