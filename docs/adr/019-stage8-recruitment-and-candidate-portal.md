# ADR 019: Stage 8 Recruitment, Candidate Interview Portal, DocuVerify & Sandboxed Code Tester

- **Status**: Decided (Builds on ADR 002, ADR 003, ADR 005, ADR 007, ADR 008, ADR 012, ADR 013, ADR 015, ADR 016, ADR 018)
- **Date**: 2026-12-31

## Context

Stage 8 introduces **Recruitment** for SMEs on top of Agentic HR Core's multi-tenant PostgreSQL + Forced Row-Level Security (RLS) foundation (ADR 002), Stage 2 governance approvals and immutable audit logs, object storage integrity guarantees (ADR 013), transactional outbox routing (ADR 015), Temporal durability (ADR 016), and multi-tier `ModelGateway` privacy routing (ADR 003, ADR 007, ADR 018).

Recruitment handles high-risk untrusted inputs (external CVs, public portal tokens, candidate source code submissions), sensitive employment decisions (rejections, offers, compensation), and strict fairness/privacy boundaries. Consistent with **Rule 3 (LLM proposes, code decides)** and **Rule 6 (Untrusted data defense)**, every status transition, token validation, scoring formula, sandbox limit, and hiring mutation must be enforced deterministically in Python and PostgreSQL.

---

## Decision

### 1. Single-Authority Application State Machine (`can_transition`)

- All 15 `ApplicationStatus` states (`NEW`, `PARSED`, `NEEDS_REVIEW`, `SCREENING_INVITED`, `SCREENED`, `CODE_TEST_INVITED`, `TESTED`, `SHORTLISTED`, `INTERVIEW_SCHEDULED`, `OFFER_PENDING_APPROVAL`, `OFFER_SENT`, `HIRED`, `REJECTED`, `WITHDRAWN`, `DUPLICATE`) are governed exclusively by `apps/api/app/services/recruitment_state_machine.py`.
- Pure guard functions `can_transition(from_status, to_status, actor)` and `assert_can_transition(...)` enforce actor-scoped transitions across `system`, `hr`, `manager`, `owner`, and `candidate`, forbidding all self-transitions and all exits from terminal states (`HIRED`, `REJECTED`, `WITHDRAWN`, `DUPLICATE`).
- All database status mutations must route through `transition_application_status(...)`, which:
  - Acquires `SELECT ... FOR UPDATE` on `public.applications` scoped by `(id, tenant_id)`.
  - Verifies transition preconditions (`OFFER_SENT` requires `offer_approval_id`; `HIRED` requires `hired_employee_id`; `REJECTED` requires non-empty `reason`).
  - Updates `status`, `status_updated_at`, and `updated_at`, and writes a PII-free `audit_logs` entry (`action = "application.status_transition"`) in the same transaction.

```mermaid
flowchart LR
    NEW --> PARSED
    NEW --> NEEDS_REVIEW
    NEW --> DUPLICATE
    NEEDS_REVIEW --> PARSED
    PARSED --> SCREENING_INVITED
    PARSED --> CODE_TEST_INVITED
    PARSED --> SHORTLISTED
    SCREENING_INVITED --> SCREENED
    SCREENING_INVITED --> SHORTLISTED
    SCREENED --> CODE_TEST_INVITED
    SCREENED --> SHORTLISTED
    CODE_TEST_INVITED --> TESTED
    TESTED --> SHORTLISTED
    SHORTLISTED --> INTERVIEW_SCHEDULED
    SHORTLISTED --> OFFER_PENDING_APPROVAL
    INTERVIEW_SCHEDULED --> OFFER_PENDING_APPROVAL
    OFFER_PENDING_APPROVAL --> OFFER_SENT
    OFFER_SENT --> HIRED
```

---

### 2. Zero-Trust Candidate Identity Isolation & Dual Invite/Session Token Lifecycle

- Candidates **never** receive Clerk user accounts, tenant memberships, or employee portal access.
- Public candidate routes are strictly isolated under `/portal/*` (frontend) and `/api/v1/portal/*` (backend API).
- **Dual Invite / Mobile-Resume Session Lifecycle (`public.candidate_portal_tokens`)**:
  - Single-use 72-hour invite links store only `SHA-256(invite_token)` in `token_hash` (never plaintext tokens).
  - Redeeming an invite stamps `consumed_at` (and `first_used_at` on first access) and mints a separate scoped `session_token_hash` (delivered via `HttpOnly; Secure; SameSite=Lax` cookie or scoped session bearer) with a mandatory `session_expires_at` enforced by `ck_candidate_portal_tokens_session_expiry` (`session_token_hash IS NULL OR session_expires_at IS NOT NULL`).
  - Dropped mobile connections seamlessly resume with the scoped session token without permitting invite-link replay.
- **Narrow `SECURITY DEFINER` Bridge Functions (`OWNER TO agentic_hr_tenant_resolver`, `SET search_path = pg_catalog, pg_temp`)**:
  - `public.resolve_candidate_portal_token(p_token_hash text)` guards against `NULL` / empty-whitespace inputs, requires active non-suspended tenants and `revoked_at IS NULL`, matches either unexpired invite `token_hash` (`matched_kind = 'invite'`) or unexpired `session_token_hash` (`matched_kind = 'session'`), and establishes `set_tenant_context(tenant_id)` without weakening Forced RLS.
  - **Replay Audit Note:** Returning `consumed_at` for unexpired single-use invites allows server-side `410 Gone` responses and tenant-scoped replay audit logging without exposing candidate or tenant data to unauthenticated clients.
  - `public.resolve_job_posting_tracking(p_tracking_code text)` guards against `NULL` / empty-whitespace inputs and resolves only active, non-suspended tenants with `jobs.status = 'open'` and `job_postings.status IN ('published', 'manual_pending')`.

---

### 3. CV Upload Hardening, Malware Boundary & Subprocess DocuVerify

- **Upload Validation Limits:** Magic-byte verification (`%PDF-`, safe OOXML ZIP-bomb checks for DOCX, PNG/JPEG/WEBP signatures), maximum `10 MB` per file, maximum `500` files per batch, and SHA-256 exact deduplication (`applications.cv_file_sha256`).
- **Malware Boundary:** Every uploaded artifact passes through a pluggable `MalwareScanner` boundary before parsing; failures are recorded in `public.ingestion_failures` (`failure_stage = 'malware'`).
- **Subprocess Isolation & Prompt-Injection Defense:** Document parsing runs in a killable subprocess (following the `policy_parse_runner` pattern). Structured field extraction invokes tool-less `ModelRoute.CHEAP` with all raw text wrapped via `wrap_untrusted_text()` (`app/core/untrusted.py`).
- **Deterministic Validation & Privacy Minimization:** Phone numbers (`+92` E.164 normalization), emails (`email_normalized`), dates, and total experience years are validated deterministically in Python. **CNIC numbers and candidate photos are strictly excluded** from `public.candidates` and CV extraction schemas. Potential cross-application matches produce non-destructive `public.candidate_merge_suggestions` for human review.

---

### 4. Candidate Consent, Retention & Bias-Mitigated HR Screener

- Before any AI screening interaction begins, candidates receive an explicit AI-interview notice, record `consent_version` and `consent_recorded_at`, inherit tenant-scoped `retention_expires_at`, and may click **Request Human Interview** (`human_fallback_requested = true`) at any time.
- Conversational state persists in `public.interview_checkpoints` (LangGraph checkpoint format scoped by `(tenant_id, thread_id, checkpoint_ns, checkpoint_id)`) so disconnected sessions resume cleanly.
- Prior to rubric scoring, candidate profiles are deterministically redacted (storing `redacted_profile_hash` on `public.scorecards`). Every cited evidence quote is verified verbatim in Python against the interview transcript (`evidence_verified`, `verification_attempts`), and final `overall_score` (`0..100`) is calculated deterministically from rubric weights.

---

### 5. Sandboxed Code Tester (`E2B` / `Docker+gVisor` / `Fake`)

- Hidden test cases and expected outputs remain strictly server-side and are never serialized to browser DTOs.
- Execution enforces hard resource ceilings: `5s` per test, `256 MB` RAM, `64 KB` stdout/stderr cap, zero outbound network access, and immediate kill on timeout across pluggable `e2b`, `docker_gvisor`, and offline `fake` providers.
- Final score uses deterministic `80%` correctness + `20%` speed weighting (`correctness_score`, `speed_score`, `overall_score`).
- The coding editor uses a **self-hosted Monaco bundle** compatible with `apps/web/security-headers.mjs` CSP (zero third-party CDN script loads).

---

### 6. Governance Approvals & HireFlow Outbox Contract

- Stage 2 human approvals are mandatory for `job.publish`, `candidate.reject` (single and bulk), and `offer.send`.
- Offer compensation payloads are stored strictly as AES-256-GCM envelope ciphertext in `applications.offer_payload_encrypted` bound to a 4-field AAD (`tenant_id`, entity type, record ID, field name) — never plaintext salary columns.
- Hiring executes via an idempotent transactional outbox flow (`candidate.hired` -> Stage 4 `employee.created` -> `HIRED`) protected by the concurrent partial unique index `uq_outbox_recruitment_hire_once` on `public.outbox_events (tenant_id, event_type, (event_payload->>'application_id')) WHERE event_payload ? 'application_id' AND event_type IN ('candidate.hired', 'employee.created')`.

---

### 7. Corporate Navy Blue + Royal Blue Theme & Feature Flag Gating

- All Stage 8 UI strictly consumes semantic HSL design tokens from `packages/ui/src/styles/theme.css`: Corporate Navy Blue (`#102C54`), Royal Blue (`#2A5BDB`), and White (`#F8F9FD`) Light Default with Midnight Navy Dark Mode.
- `NEXT_PUBLIC_FEATURE_RECRUITMENT` remains locked (`false`) until Stage 8 backend APIs ship (Prompt 8.7).

---

## Consequences

- Multi-tenant isolation extends uniformly across all 11 Stage 8 tables (Forced RLS, explicit least-privilege grants, zero `TRUNCATE`, zero `DELETE` on `scorecards`, `candidate_portal_tokens`, and `candidate_merge_suggestions`), `public.pub_recruitment_funnel` (`security_invoker = true, security_barrier = true`), and both `SECURITY DEFINER` resolver functions.
- Unauthenticated candidate portal flows stay strictly separated from Clerk employee authentication while supporting seamless mobile session resume and replay auditing.
- Recruitment decisions remain auditable, bias-mitigated, deterministic in code, and free of stored CNICs, candidate photos, or plaintext salaries.
