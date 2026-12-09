# ADR 011: Connector Resilience, Outcome Semantics & Per-Tenant Fake Parity

Status: Decided (Builds on ADR 002, ADR 005, and ADR 006)
Date: 2026-12-09

## Context

Stages 1–7 established Google Workspace connectors (`gmail.send`, `drive.file`, `calendar.events`, and Google Sheets synced views) routed through `execute_connector_call` (`apps/api/app/services/connector_call_wrapper.py`). Production reliability audits (`P2-21`, `P2-37`, `P3-16`, `P3-20`) identified four systemic failure modes:

1. **Nested retries and blind write retries (`P2-21`):** `GoogleSheetsService` executed a 3-attempt internal retry loop inside `execute_connector_call`'s 4-attempt loop (up to 12 HTTP requests per call), while non-idempotent writes (`email.send`, `drive.upload`) retried blindly on 5xx and unmapped `httpx` timeouts, risking duplicate outbound emails or duplicate uploaded files.
2. **Missing outcome-unknown durability (`P2-21` & `P2-37`):** `EmailDeliveryService` persisted `sent_messages` only after the external HTTP call returned, lacked a durable `"sending"` intent row committed prior to I/O, and mapped all `GmailDeliveryError` failures to `"failed"`, permanently blocking recipients with `RecipientBlockedError` even after transient 403/429 quota throttling.
3. **Random Calendar request IDs & rigid Calendar defaults (`P2-21` & `P3-16`):** `GoogleCalendarService.create_event` generated a fresh random `conferenceData.createRequest.requestId` on every retry, always requested a Google Meet link, ignored per-tenant timezones, and hard-coded `calendars/primary` in `update_event` and `cancel_event`.
4. **Process-wide fake singletons (`P3-20`):** `factory.py` returned global singleton fakes shared across tenants with incomplete fault injection, hiding tenant-isolation bugs and adapter error-classification mismatches in CI.

## Decision

### 1. Single Authoritative Retry Layer & `request_sent` Error Taxonomy

- **One Retry Loop:** All adapter-level retry loops (including `GoogleSheetsService._execute_with_retry`) are removed. Each Google adapter issues exactly one HTTP attempt per invocation via `execute_google_http` (`apps/api/app/integrations/google/_http.py`) and classifies responses via `classify_google_response`. `execute_connector_call` owns all retries.
- **Explicit Pre-Send vs. Post-Send Exceptions (`apps/api/app/services/connector_service.py`):**
  - `ConnectorServiceUnavailableError(..., request_sent: bool = True)`
  - `ConnectorTimeoutError(ConnectorServiceUnavailableError)` (`request_sent: bool = True`)
  - `ConnectorOutcomeUnknownError(ConnectorServiceUnavailableError)` (`request_sent = True`)
  - Transport mapping in `execute_google_http`:
    - `ConnectError`, `ConnectTimeout`, `PoolTimeout` -> `ConnectorServiceUnavailableError(..., request_sent=False)` (safe to retry).
    - `ReadTimeout`, `WriteTimeout`, `RemoteProtocolError` -> `ConnectorTimeoutError(..., request_sent=True)`.
- **`execute_connector_call(..., idempotent: bool = False, max_inline_wait_seconds: float = 30.0)` Rules:**
  - `ConnectorAuthExpiredError` (401 / `invalid_grant`): trips and commits the circuit breaker via `commit_and_reset_tenant` immediately with 0 retries while keeping Forced RLS context intact.
  - `ConnectorRateLimitError` (429 / 403 rate or quota): retries ONLY if `retry_after <= max_inline_wait_seconds`; otherwise raises immediately without sleeping so durable callers (e.g. Temporal) reschedule with `retry_after`.
  - `request_sent is False`: always safe to retry up to `max_retries`.
  - `request_sent is True` (HTTP 5xx, `ConnectorTimeoutError`): retries ONLY when `not is_write or idempotent`. Non-idempotent writes (`email.send`, `drive.upload`) raise `ConnectorOutcomeUnknownError` immediately on attempt 1 with zero retries.
- **Best-Effort Post-Write Audit:** Once an external write has succeeded, audit persistence runs inside a savepoint (`session.begin_nested()`). If audit insertion fails, the wrapper logs at `ERROR` with IDs only and never masks or fails the succeeded external write.

### 2. At-Most-Once Outbound Email & 3-Phase Durable Intent (`EmailDeliveryService`)

- **3-Phase Transaction Discipline (`commit_and_reset_tenant`):**
  - **Phase 1 (Short Commit):** Persist `IdempotencyRecord(status="started")` and `SentMessage(status="sending")`, then call `commit_and_reset_tenant(session, tenant_id)` before any external network I/O.
  - **Phase 2 (External Send):** Execute `execute_connector_call(..., is_write=True, idempotent=False)` with zero uncommitted domain writes.
  - **Phase 3 (Explicit Outcome Commit):**
    - `2xx` -> `SentMessage.status = "sent"`, `IdempotencyRecord.status = "completed"`.
    - `ConnectorOutcomeUnknownError` -> `SentMessage.status = "unknown"`, best-effort `email.outcome_unknown` audit (IDs only), `IdempotencyRecord.status = "completed"` with `{"status": "unknown_outcome", ...}`.
    - `GmailPermanentDeliveryError` -> `SentMessage.status = "failed"`, best-effort `email.failed` audit, `IdempotencyRecord.status = "failed"`.
    - Known-not-sent transient / auth errors (`429`, `403` rate/quota, `ConnectTimeout`, `401`) -> `SentMessage.status = "deferred"`, `IdempotencyRecord.status = "failed"`.
- **At-Most-Once Guarantee on `unknown_outcome` & Temporal Non-Retry:**
  - Replaying the same `idempotency_key` when status is `"unknown"` or `"sending"` returns `unknown_outcome` without resending. Only an explicit `force_retry=True` performs a new attempt.
  - `send_tenant_email_activity` catches `ConnectorOutcomeUnknownError` before `ConnectorServiceUnavailableError` and returns `{"status": "unknown_outcome", ...}` without Temporal retries.
- **Recipient Blocking Boundary (`P2-37`):** `is_recipient_failed` blocks ONLY on `status IN ('bounced', 'hard_bounced', 'failed')`. Transient `"deferred"` and `"unknown"` rows never trigger `RecipientBlockedError`. Migration `0022` expands `chk_sent_messages_status` accordingly.

### 3. Deterministic Calendar Event IDs, Optional Meet & Tenant Timezones

- **Deterministic Base32hex IDs:** `CalendarSchedulingService.create_event` derives one stable 26-character `[a-v0-9]` ID (`base64.b32hexencode(sha256(f"{tenant_id}:{effective_key}"))[:26]`) before entering `execute_connector_call(..., idempotent=True)` and reuses it as both `"id"` and `conferenceData.createRequest.requestId`. On HTTP `409`, `GoogleCalendarService.create_event` performs a `GET` for that `event_id` and returns the existing event.
- **Optional Meet Links & Tenant Timezones (`P3-16`):** `CalendarEvent.add_meet_link` defaults to `True`; when `False`, `conferenceData`, `conferenceDataVersion=1`, and default `"Google Meet"` location are omitted. `CalendarSchedulingService.resolve_tenant_timezone` resolves `onboarding_state.structure_config["timezone"]` validated with `zoneinfo.ZoneInfo` (`tzdata`), falling back to `"Asia/Karachi"`. `update_event` and `cancel_event` accept and URL-encode `calendar_id`.

### 4. Per-Tenant `FakeRegistry` & Adapter Parity

- `app/integrations/factory.py` replaces process-wide fake singletons with `FakeRegistry` keyed by `UUID(str(tenant_id))` and fails closed with `ValueError` when `tenant_id` is missing in fake mode.
- All four fake adapters (`FakeGmailService`, `FakeCalendarService`, `FakeDriveService`, `FakeSheetsService`) share `FakeFaultController` and enforce identical validation (`sheet_safety`, `_http` ID/range/MIME/timezone validators) and fault-classification parity against `Google*Service` on `httpx.MockTransport`.

## Consequences

- Eliminates duplicate email/row/event writes during transient outages, timeouts, and Temporal retries.
- Prevents transient Google quota throttling from permanently blacklisting valid recipient addresses.
- Guarantees multi-tenant test isolation in fake mode and deterministic parity with production Google adapters.
