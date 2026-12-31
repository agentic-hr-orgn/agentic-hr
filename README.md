# Agentic HR Core

**Agentic HR Core** is a multi-tenant agentic AI workforce platform engineered for SMEs, automating high-overhead HR and recruiting workflows with deterministic PostgreSQL authority, least-privilege Google Workspace connectors, and human-in-the-loop governance.

## Platform Status (Stages 1–7 & Sprints 1–6 Remediation Complete · Next: Stage 8 Recruitment)
- **Stage 1 (Platform Skeleton)**: Monorepo (`Next.js 16` + `FastAPI` + `PostgreSQL 16/pgvector` + `Redis` + `Temporal`) — **Complete**
- **Stage 2 (Governance Core + Pass 1 Hardening)**: Forced Row-Level Security (`FORCE ROW LEVEL SECURITY`), `security_invoker` views (Migration `0013`), immutable `audit_logs`, AES-256-GCM envelope encryption, atomic `IdempotencyGate`, Temporal approval workflows, and 4-tier `ModelGateway` (`cheap`, `strong`, `reasoning`, `private`) — **Complete**
- **Stage 3 (Milestone A: Connectors + Pass 2 Hardening)**: Google Workspace least-privilege connectors (`gmail.send`, `drive.file`, `calendar.events`), Postgres-authoritative one-way Google Sheets sync & drift reconciliation, 13 `@mcp_guardrail` FastMCP tools, durable 401 circuit breaker, and `Asia/Karachi` PKT standardization — **Complete**
- **Stage 4 (Milestone B — Phase 0: Onboarding Wizard, Employees & Encrypted Record Keeper)**: Migrations `0014` & `0015`, 4-field AAD AES-256-GCM PII crypto (CNIC/IBAN), two-phase `.xlsx` bulk importer, resumable 5-step onboarding wizard & PKT launch, cycle-safe org chart, per-employee document vault (`google_drive`/`local`), daily 09:00 PKT 30/7/1-day Temporal expiry scan, and in-app notification bell — **Complete** ([docs/stage-4-verification.md](docs/stage-4-verification.md))
- **Stage 5 (Policy Ingestion & Bilingual Search — RAG Foundation)**: Migration `0016` (`pg_trgm`, 768D HNSW `VECTOR(768)`, GIN `'simple'` FTS, Forced RLS), ADR 008 bilingual Urdu/English normalizer, permissive PDF/DOCX/TXT parser & clause-aware chunker, `ModelGateway.embed_texts` (`gemini-embedding-001`), sandboxed Temporal ingestion, Stage 2 `policy.publish` versioning, hybrid RRF + reranker retrieval (`POST /api/v1/policies/search`), Next.js 16 3-tab Policy Brain UI, and 18-question Gold Set (`Recall@5 >= 90%`) — **Complete** ([docs/stage-5-verification.md](docs/stage-5-verification.md))
- **Stage 6 (Leave and Attendance)**: Migration `0017` (8 Forced-RLS tables + `pub_attendance`/`pub_leave` secure views + immutable `leave_ledger`), ADR 009 double-entry leave accounting & `SELECT ... FOR UPDATE` balance locking, pure `check_leave` policy engine, Temporal accrual/carry-forward & `LeaveRequestWorkflow`, bilingual AI leave intake, self check-in, manager daily grid, two-phase Excel attendance import, gap-checked month lock & Stage 2 `attendance.post_lock_edit` approval hook, Google Sheets `Leave Tracker` & `Attendance` sync, 3-month deterministic seed, and Next.js 16 `/leave` & `/attendance` workspaces — **Complete** ([docs/stage-6-verification.md](docs/stage-6-verification.md))
- **Stage 7 (Policy Brain Grounded Q&A & Internal HR/IT Helpdesk)**: Migration `0018` (6 Forced-RLS tables + `pub_ticket_summary` view + `doc_scope` separation), ADR 010 self-correcting LangGraph RAG pipeline (`<= 2` reformulations, `<= 1` citation regen), 6 server-session-bound tools, pure-Python citation verifier, 6 security guardrails & 18-question CI/real-model eval harness, Helpdesk KB & `TicketSLAWorkflow` ticketing (category assignment rules, upward SLA escalation, internal notes, CSAT close rating & reopen), and Next.js 16 `/chat`, `/policy-gaps`, `/helpdesk`, and `/policies/[id]/preview` citation deep-linking — **Complete (`v0.7-stage7-policy-brain-helpdesk-verified`)** ([docs/stage-7-verification.md](docs/stage-7-verification.md))
- **Pre-Stage-8 Remediation (Sprints 1–6)**: Migrations `0019`–`0031` & ADRs `011`–`018` — fail-closed `ENVIRONMENT` & `FRONTEND_BASE_URL` guards, least-privilege DB grants & row-bound `trg_enforce_attendance_month_lock` trigger, zero runtime `MIGRATION_DATABASE_URL`, single-retry Google adapters with `RAW` Sheets writes & `tenant_spreadsheets` registry, cloud SSE-KMS object storage + SHA-256 verification, Langfuse 5.2.0 OpenTelemetry privacy scrubbing & adaptive vector recall, production `OutboxEventRouter` + all-day leave calendar sync, unbounded keyset tenant paging & stuck-leave sweeper, optional secondary-provider AI failover with DPA gate, hardened KEK registry/re-wrap, live-schema invariants, `gitleaks` CI scanning, and automated 10-criterion exit runner — **Complete** ([docs/stage-0-to-7-exit-report.md](docs/stage-0-to-7-exit-report.md))
- **Next Stage**: **Stage 8 (Recruitment)**
- **Locked 14-Stage Roadmap**: Stages 1–7 Complete -> **Stage 8 Recruitment** -> **Stage 9 Training and Performance** -> **Stage 10 Payroll** -> **Stage 11 Compliance and Complaints** -> **Stage 12 Dashboards and Reports** -> **Stage 13 QA and Security** -> **Stage 14 Deploy**

---

## Core AI Agents (4 Specialized Agents)
1. **DocuVerify**: Multi-page OCR & credential validation for scanned/native CVs (Docling OCR).
2. **Screener**: Objective 0–100 rubric candidate scoring and ranking with auditable logs.
3. **Code Tester**: Isolated technical test execution inside firewalled E2B sandboxes.
4. **Policy Brain**: Bilingual (English & Urdu) `pgvector` RAG assistant grounded strictly in approved company handbooks.

---

## Architecture & Repository Layout
- `apps/web/` — Next.js 16 (App Router, React 18/19, TypeScript, Tailwind CSS, Navy `#102C54` / Royal Blue `#2A5BDB` design tokens, Clerk auth, TanStack Query).
- `apps/api/` — FastAPI (`Python 3.13`, `uv`, SQLAlchemy 2.0 `asyncpg`, Alembic, Temporal SDK, FastMCP, `openpyxl`).
- `packages/ui/` — Shared UI component primitives & canonical CSS design tokens (`packages/ui/src/styles/theme.css`).
- `packages/contracts/` — OpenAPI-generated TypeScript types & typed API client (`openapi-typescript`).
- `docs/` — Architecture Decision Records (`adr/001`–`019`), Migrations `0001`–`0033` summary, OAuth least-privilege scopes, synthetic dataset kit, operational runbooks (`docs/runbooks/`), and stage verification reports.

---

## Local Quickstart (Windows / Docker)

### 1. Prerequisites
- **Node.js** `24.x` (`pnpm` v12+)
- **Python** `3.13.x` (`uv` v0.13+)
- **Docker** & **Docker Compose**

### 2. Environment Setup
Copy `.env.example` to `.env` (never commit real secrets) and ensure local development defaults are configured:
- `ENVIRONMENT=development` & `USE_FAKE_INTEGRATIONS=true` (strictly forbidden in `production`)
- `NEXT_PUBLIC_FEATURE_RECRUITMENT=` (leave blank until Stage 8 Recruitment backend APIs ship; hides `/candidates` and `/assessments` and returns HTTP 404 when disabled)
- `DATABASE_URL` (`agentic_hr_app`) and `MIGRATION_DATABASE_URL` (`postgres`)
- `REDIS_URL=redis://localhost:6379/0`
- `TEMPORAL_ADDRESS=localhost:7233`
- `FIELD_ENCRYPTION_KEY` (32-byte base64 KEK for AES-256-GCM)

### 3. Start Databases, Apply Migrations & Seed Synthetic Tenant Data
```powershell
docker-compose up -d db redis temporal
cd apps/api
uv sync
uv run alembic upgrade head
uv run python scripts/seed.py
cd ../..
pnpm install
```

### 4. Run Services (Foreground Terminals)
```powershell
# Terminal 1: FastAPI Backend (http://localhost:8000)
cd apps/api && uv run uvicorn app.main:app --reload --port 8000

# Terminal 2: Temporal & Outbox Worker
cd apps/api && uv run python -m app.worker

# Terminal 3: Next.js 16 Frontend (http://localhost:3000)
pnpm --filter @agentic-hr/web dev
```

---

## Verification & Quality Gate Commands
```powershell
# Backend Lint, Format & Full Pytest Suite
uv run ruff check apps/api ; uv run ruff format --check apps/api
uv run --package agentic-hr-api pytest apps/api/tests -q

# OpenAPI Contract Sync
uv run --package agentic-hr-api python apps/api/scripts/export_openapi.py
pnpm --filter @agentic-hr/contracts generate

# Frontend Typecheck, Lint, Unit Tests, Build & Playwright E2E
pnpm -r typecheck
pnpm --filter @agentic-hr/web lint
pnpm --filter @agentic-hr/web test
pnpm --filter @agentic-hr/web build
pnpm --filter @agentic-hr/web exec playwright test --reporter=list
pnpm format:check
```

---

## Key Documentation, ADRs (`001–019`), Migrations (`0001–0032`) & Runbooks
- [docs/adr/001-stack.md](docs/adr/001-stack.md) — Platform Stack Decision
- [docs/adr/002-database.md](docs/adr/002-database.md) — Single PostgreSQL 16 + Forced RLS & `pgvector`
- [docs/adr/003-model-routing.md](docs/adr/003-model-routing.md) & [docs/adr/007-model-routing-tiers-2026.md](docs/adr/007-model-routing-tiers-2026.md) — 4-Tier AI Model Routing & Private PII Fail-Closed Boundary
- [docs/adr/004-scope-tiers.md](docs/adr/004-scope-tiers.md) — Scope Tiers & Cut Ladder
- [docs/adr/005-sheets-view.md](docs/adr/005-sheets-view.md) — PostgreSQL Authoritative Truth vs Google Sheets Synced View
- [docs/adr/006-workspace-workaround.md](docs/adr/006-workspace-workaround.md) & [docs/oauth-scopes.md](docs/oauth-scopes.md) — Least-Privilege Scopes (`gmail.send`, `drive.file`, `calendar.events`) & 7 Synthetic Dev Identities (`dev_identities.py`)
- [docs/adr/008-stage5-embeddings-and-parsing.md](docs/adr/008-stage5-embeddings-and-parsing.md) — Stage 5 Policy Embeddings & Permissive Parsing
- [docs/adr/009-stage6-leave-and-attendance.md](docs/adr/009-stage6-leave-and-attendance.md) — Stage 6 Leave & Attendance Architecture
- [docs/adr/010-policy-brain-and-helpdesk.md](docs/adr/010-policy-brain-and-helpdesk.md) — Stage 7 Policy Brain & Helpdesk
- [docs/adr/011-connector-resilience-and-outcome-semantics.md](docs/adr/011-connector-resilience-and-outcome-semantics.md) — Connector Resilience, Outcome Semantics & Per-Tenant Fakes
- [docs/adr/012-sheets-registry-and-sync-engine.md](docs/adr/012-sheets-registry-and-sync-engine.md) — Tenant Spreadsheet Registry & 3-Phase Sync Engine
- [docs/adr/013-object-storage.md](docs/adr/013-object-storage.md) — Cloud Object Storage, SSE-KMS & SHA-256 Integrity
- [docs/adr/014-ai-observability-and-latency-budget.md](docs/adr/014-ai-observability-and-latency-budget.md) — Langfuse 5.2.0 Scrubbing, Adaptive Vector Recall & Latency Budgets
- [docs/adr/015-outbox-dispatch-and-calendar-sync.md](docs/adr/015-outbox-dispatch-and-calendar-sync.md) — Production Outbox Event Router & All-Day Leave Calendar Sync
- [docs/adr/016-workflow-reliability-and-tenant-paging.md](docs/adr/016-workflow-reliability-and-tenant-paging.md) — Temporal Reliability, Keyset Tenant Paging & Accrual Semantics
- [docs/adr/017-attendance-lock-trigger.md](docs/adr/017-attendance-lock-trigger.md) — Database-Level Attendance Month-Lock Trigger
- [docs/adr/018-ai-provider-failover-and-privacy.md](docs/adr/018-ai-provider-failover-and-privacy.md) — AI Secondary-Provider Failover & DPA Privacy Gate
- [docs/adr/019-stage8-recruitment-and-candidate-portal.md](docs/adr/019-stage8-recruitment-and-candidate-portal.md) — Stage 8 Recruitment, Candidate Interview Portal, DocuVerify & Sandboxed Code Tester
- Operational Runbooks: [CI Actions Upgrade](docs/runbooks/ci-actions-upgrade.md) · [DB Credential Rotation](docs/runbooks/db-credential-rotation.md) · [Deploy](docs/runbooks/deploy.md) · [KEK Rotation](docs/runbooks/kek-rotation.md) · [Migrations](docs/runbooks/migrations.md) · [Policy Reindex](docs/runbooks/policy-reindex.md) · [Testing](docs/runbooks/testing.md)
- Verification Reports: [Stage 1](docs/stage-1-verification.md) · [Stage 2](docs/stage-2-verification.md) · [Stage 3](docs/stage-3-verification.md) · [Stage 4](docs/stage-4-verification.md) · [Stage 5](docs/stage-5-verification.md) · [Stage 6](docs/stage-6-verification.md) · [Stage 7](docs/stage-7-verification.md) · [Pre-Stage-8 Exit Report](docs/stage-0-to-7-exit-report.md)
