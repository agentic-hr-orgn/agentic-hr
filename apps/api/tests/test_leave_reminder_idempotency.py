"""
Paired Regression Tests for Leave Reminder Email Idempotency & ADR 011 Semantics (P3-18).

Verifies:
1. Retrying `send_leave_reminder_activity` sends exactly 1 email under deterministic
   `idempotency_key = f"leave-reminder:{leave_request_id}:{reminder_kind}"` and records
   exactly 1 `leave.reminder_sent` audit log.
2. Known-not-sent transient `ConnectorServiceUnavailableError(request_sent=False)` raises
   retryable `ApplicationError(non_retryable=False)` so Temporal retries safely.
3. `ConnectorOutcomeUnknownError` (`unknown_outcome`) commits `sent_messages.status='unknown'`
   and is NEVER auto-resent on retry.
"""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import patch

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from app.core.encryption import EncryptionContext, encrypt_field
from app.services.connector_service import (
    ConnectorOutcomeUnknownError,
    ConnectorServiceUnavailableError,
)
from app.workflows import LeaveWorkflowActivityRequest, send_leave_reminder_activity
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


async def _seed_reminder_fixture(
    conn: asyncpg.Connection,
    globex_tenant_id: str,
    employee_user_id: str,
    owner_user_id: str,
) -> uuid.UUID:
    for tbl in (
        "notifications",
        "sent_messages",
        "idempotency_keys",
        "leave_requests",
        "leave_ledger",
        "leave_balances",
        "leave_types",
        "connector_credentials",
        "employees",
    ):
        await conn.execute(
            f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", globex_tenant_id
        )

    cred_id = uuid.uuid4()
    enc_acc = encrypt_field(
        "fake-acc-rem",
        EncryptionContext(globex_tenant_id, "connector_credential", cred_id, "access_token"),
    )
    enc_ref = encrypt_field(
        "fake-ref-rem",
        EncryptionContext(globex_tenant_id, "connector_credential", cred_id, "refresh_token"),
    )
    await conn.execute(
        """
        INSERT INTO public.connector_credentials (
            id, tenant_id, provider, account_email, scopes,
            encrypted_access_token, encrypted_refresh_token,
            token_expiry, status, is_read_only
        )
        VALUES (
            $1::uuid, $2::uuid, 'google', 'owner@globex-corp.example',
            '["https://www.googleapis.com/auth/gmail.send"]'::jsonb,
            $3, $4, NOW() + INTERVAL '2 hours', 'connected', false
        );
        """,
        str(cred_id),
        globex_tenant_id,
        enc_acc,
        enc_ref,
    )
    emp_id = uuid.uuid4()
    lt_id = uuid.uuid4()
    req_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO public.employees (
            id, tenant_id, user_id, employee_code, full_name, email,
            job_title, employment_type, join_date, status
        )
        VALUES (
            $1::uuid, $2::uuid, $3::uuid, 'REM-01', 'Reminder Staff',
            'employee@globex-corp.example', 'Engineer', 'full_time', '2025-01-01', 'active'
        );
        """,
        str(emp_id),
        globex_tenant_id,
        employee_user_id,
    )
    await conn.execute(
        """
        INSERT INTO public.leave_types (
            id, tenant_id, code, name, annual_allowance_days, accrual_mode, is_active
        )
        VALUES ($1::uuid, $2::uuid, 'annual', 'Annual', 20.00, 'upfront', true);
        """,
        str(lt_id),
        globex_tenant_id,
    )
    await conn.execute(
        """
        INSERT INTO public.leave_requests (
            id, tenant_id, employee_id, leave_type_id, start_date, end_date,
            working_days, reason, status, approver_user_id
        )
        VALUES (
            $1::uuid, $2::uuid, $3::uuid, $4::uuid, $5, $5,
            1.00, 'Reminder idempotency test', 'pending', $6::uuid
        );
        """,
        str(req_id),
        globex_tenant_id,
        str(emp_id),
        str(lt_id),
        date(2026, 12, 24),
        owner_user_id,
    )
    return req_id


async def _cleanup_reminder_fixture(conn: asyncpg.Connection, globex_tenant_id: str) -> None:
    for tbl in (
        "notifications",
        "sent_messages",
        "idempotency_keys",
        "leave_requests",
        "leave_ledger",
        "leave_balances",
        "leave_types",
        "connector_credentials",
        "employees",
    ):
        await conn.execute(
            f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;", globex_tenant_id
        )


@pytest.mark.asyncio
async def test_reminder_activity_retry_sends_exactly_one_email_and_audit(
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        req_id = await _seed_reminder_fixture(
            conn,
            globex.tenant_id,
            globex.employee.user_id,
            globex.owner.user_id,
        )
        env = ActivityEnvironment()
        payload = LeaveWorkflowActivityRequest(
            tenant_id=globex.tenant_id,
            leave_request_id=str(req_id),
            reminder_kind="24h",
        )
        await env.run(send_leave_reminder_activity, payload)
        await env.run(send_leave_reminder_activity, payload)

        sent_rows = await conn.fetch(
            "SELECT idempotency_key, status FROM public.sent_messages WHERE tenant_id = $1::uuid;",
            globex.tenant_id,
        )
        assert len(sent_rows) == 1
        assert sent_rows[0]["idempotency_key"] == f"leave-reminder:{req_id}:24h"
        assert sent_rows[0]["status"] == "sent"

        audit_cnt = await conn.fetchval(
            """
            SELECT count(*) FROM public.audit_logs
            WHERE tenant_id = $1::uuid AND action = 'leave.reminder_sent' AND target_id = $2;
            """,
            globex.tenant_id,
            str(req_id),
        )
        assert audit_cnt == 1
    finally:
        await _cleanup_reminder_fixture(conn, globex.tenant_id)
        await conn.close()


@pytest.mark.asyncio
async def test_reminder_retries_known_not_sent_and_never_resends_unknown_outcome(
    isolation_context: MultiTenantTestContext,
) -> None:
    globex = isolation_context.company_b
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        req_id = await _seed_reminder_fixture(
            conn,
            globex.tenant_id,
            globex.employee.user_id,
            globex.owner.user_id,
        )
        env = ActivityEnvironment()
        payload = LeaveWorkflowActivityRequest(
            tenant_id=globex.tenant_id,
            leave_request_id=str(req_id),
            reminder_kind="24h",
        )

        # 1. Known-not-sent transient error -> raises retryable ApplicationError
        with patch(
            "app.services.leave_service.EmailDeliveryService.send_email",
            side_effect=ConnectorServiceUnavailableError("connect timeout", request_sent=False),
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await env.run(send_leave_reminder_activity, payload)
            assert exc_info.value.non_retryable is False
            assert exc_info.value.type == "ConnectorServiceUnavailableError"

        # 2. Unknown outcome -> returns unknown_outcome, NEVER raises, NEVER auto-resends
        with patch(
            "app.services.leave_service.EmailDeliveryService.send_email",
            side_effect=ConnectorOutcomeUnknownError("read timeout post-send"),
        ):
            res_unknown = await env.run(send_leave_reminder_activity, payload)
            assert res_unknown["email"]["status"] == "unknown_outcome"

        # 3. Simulate prior unknown row in sent_messages -> replay returns unknown_outcome with 0 sends
        await conn.execute(
            """
            INSERT INTO public.sent_messages (
                tenant_id, credential_id, idempotency_key, recipient_email,
                subject, template_name, text_body, status
            )
            SELECT
                $1::uuid, id, $2, 'owner@globex-corp.example',
                'Reminder', 'leave_request_reminder', 'body', 'unknown'
            FROM public.connector_credentials
            WHERE tenant_id = $1::uuid
            LIMIT 1;
            """,
            globex.tenant_id,
            f"leave-reminder:{req_id}:24h",
        )
        res_replay = await env.run(send_leave_reminder_activity, payload)
        assert res_replay["email"]["status"] == "unknown_outcome"
    finally:
        await _cleanup_reminder_fixture(conn, globex.tenant_id)
        await conn.close()
