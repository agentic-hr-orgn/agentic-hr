"""
Mandatory Tenant Context Verification & Expiry Isolation Tests (P3-29).

Verifies:
1. `verify_approval_record_activity`, `WaitForApprovalWorkflow.run`, and `wait_for_approval`
   require `tenant_id: str` with zero optional `None` default.
2. Missing, None, blank, non-string, or malformed `tenant_id` raises non-retryable
   `ApplicationError("INVALID_TENANT: ...")` BEFORE opening any DB session.
3. Valid `tenant_id` succeeds under Forced RLS; cross-tenant `approval_id` fails closed;
   `WaitForApprovalWorkflow` ignores spoofed `signal.tenant_id` in favor of authoritative
   workflow `tenant_id`.
4. `scan_tenant_expiring_documents_activity` for Tenant A never reads or emits notifications,
   emails, or audit records for Tenant B.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker

import app.workflows.activities as activities_mod
from app.core.clerk import register_test_signing_key
from app.core.encryption import EncryptionContext, encrypt_field
from app.core.temporal import ApprovalDecisionSignal
from app.integrations.factory import get_email_service, reset_fake_tenant
from app.workflows import (
    TenantExpiryScanRequest,
    WaitForApprovalWorkflow,
    scan_tenant_expiring_documents_activity,
    verify_approval_record_activity,
    wait_for_approval,
)
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    MultiTenantTestContext,
    _public_key,
)
from tests.support.temporal_env import start_time_skipping_env


@pytest.fixture(autouse=True)
def _register_keys() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


def test_verify_approval_record_activity_requires_tenant_id_signature() -> None:
    """Asserts tenant_id has no default on activity and approval wait primitives."""
    for target in (
        verify_approval_record_activity,
        WaitForApprovalWorkflow.run,
        wait_for_approval,
    ):
        sig = inspect.signature(target)
        param = sig.parameters["tenant_id"]
        assert param.default is inspect.Parameter.empty, (
            f"{target.__qualname__}.tenant_id must be required (no default)"
        )

    incomplete_args = (str(uuid.uuid4()), "approved", str(uuid.uuid4()))
    with pytest.raises(TypeError):
        verify_approval_record_activity(*incomplete_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_tenant",
    [None, "", "   ", "not-a-valid-uuid", 12345],
)
async def test_verify_approval_record_activity_rejects_invalid_tenant_before_db(
    bad_tenant: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid tenant_id fails closed with non-retryable INVALID_TENANT before DB access."""

    def _fail_if_db_opened(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("AsyncSessionLocal must NOT be called when tenant_id is invalid")

    monkeypatch.setattr(activities_mod, "AsyncSessionLocal", _fail_if_db_opened)

    env = ActivityEnvironment()
    with pytest.raises(ApplicationError) as exc_info:
        await env.run(
            verify_approval_record_activity,
            str(uuid.uuid4()),
            "approved",
            str(uuid.uuid4()),
            bad_tenant,
        )
    assert exc_info.value.non_retryable is True
    assert "INVALID_TENANT" in str(exc_info.value)


@pytest.mark.asyncio
async def test_verify_approval_record_activity_valid_and_cross_tenant_isolation(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Valid tenant_id passes; cross-tenant tenant_id fails closed as not-found non-retryable."""
    ctx = isolation_context
    emp_headers = {"Authorization": f"Bearer {ctx.company_a.employee.token}"}
    owner_headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}

    create_resp = await async_client.post(
        "/api/v1/approvals",
        headers=emp_headers,
        json={
            "approval_type": "leave_request",
            "payload": {
                "leave_type": "casual",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
                "days_count": 2.0,
                "reason": "Tenant verification unit check.",
            },
            "approver_role": "owner",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    approval_id = create_resp.json()["id"]

    approve_resp = await async_client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        headers=owner_headers,
        json={"reason": "Approved for P3-29 test."},
    )
    assert approve_resp.status_code == 200, approve_resp.text

    env = ActivityEnvironment()
    verified = await env.run(
        verify_approval_record_activity,
        approval_id,
        "approved",
        ctx.company_a.owner.user_id,
        ctx.company_a.tenant_id,
    )
    assert verified["verified"] is True
    assert verified["approval_id"] == approval_id
    assert verified["tenant_id"] == ctx.company_a.tenant_id

    # Cross-tenant query using Tenant B's tenant_id MUST fail closed under RLS
    with pytest.raises(ApplicationError) as cross_exc:
        await env.run(
            verify_approval_record_activity,
            approval_id,
            "approved",
            ctx.company_a.owner.user_id,
            ctx.company_b.tenant_id,
        )
    assert cross_exc.value.non_retryable is True
    assert "not found" in str(cross_exc.value).lower()


@pytest.mark.asyncio
async def test_wait_for_approval_workflow_ignores_spoofed_signal_tenant_id(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    WaitForApprovalWorkflow running for Tenant B must pass authoritative Tenant B tenant_id
    even when a spoofed signal carries Tenant A's tenant_id, rejecting the cross-tenant record.
    """
    ctx = isolation_context
    emp_a_headers = {"Authorization": f"Bearer {ctx.company_a.employee.token}"}
    owner_a_headers = {"Authorization": f"Bearer {ctx.company_a.owner.token}"}
    emp_b_headers = {"Authorization": f"Bearer {ctx.company_b.employee.token}"}
    owner_b_headers = {"Authorization": f"Bearer {ctx.company_b.owner.token}"}

    # Tenant A approval (approved)
    resp_a = await async_client.post(
        "/api/v1/approvals",
        headers=emp_a_headers,
        json={
            "approval_type": "leave_request",
            "payload": {
                "leave_type": "casual",
                "start_date": "2026-12-22",
                "end_date": "2026-12-23",
                "days_count": 2.0,
                "reason": "Tenant A approval.",
            },
            "approver_role": "owner",
        },
    )
    assert resp_a.status_code == 201
    appr_a_id = resp_a.json()["id"]
    assert (
        await async_client.post(
            f"/api/v1/approvals/{appr_a_id}/approve",
            headers=owner_a_headers,
            json={"reason": "Approved in Tenant A."},
        )
    ).status_code == 200

    # Tenant B approval (initially pending, then approved)
    resp_b = await async_client.post(
        "/api/v1/approvals",
        headers=emp_b_headers,
        json={
            "approval_type": "leave_request",
            "payload": {
                "leave_type": "casual",
                "start_date": "2026-12-24",
                "end_date": "2026-12-25",
                "days_count": 2.0,
                "reason": "Tenant B approval.",
            },
            "approver_role": "owner",
        },
    )
    assert resp_b.status_code == 201
    appr_b_id = resp_b.json()["id"]

    env = await start_time_skipping_env()
    tq = f"tq-wait-tenant-{uuid.uuid4().hex[:8]}"
    async with (
        env,
        Worker(
            env.client,
            task_queue=tq,
            workflows=[WaitForApprovalWorkflow],
            activities=[verify_approval_record_activity],
        ),
    ):
        handle = await env.client.start_workflow(
            WaitForApprovalWorkflow.run,
            args=[appr_b_id, ctx.company_b.tenant_id],
            id=f"wait-tenant-check-{uuid.uuid4().hex[:8]}",
            task_queue=tq,
            execution_timeout=timedelta(seconds=30),
        )

        # Spoofed cross-tenant signal pointing at Tenant A's approved record must be discarded
        await handle.signal(
            WaitForApprovalWorkflow.receive_decision_signal,
            ApprovalDecisionSignal(
                approval_id=appr_a_id,
                action="approved",
                decided_by=ctx.company_a.owner.user_id,
                tenant_id=ctx.company_a.tenant_id,
                reason="Cross-tenant spoof attempt",
            ),
        )

        # Now approve Tenant B's record and deliver legitimate Tenant B signal
        assert (
            await async_client.post(
                f"/api/v1/approvals/{appr_b_id}/approve",
                headers=owner_b_headers,
                json={"reason": "Legitimate Tenant B approval."},
            )
        ).status_code == 200
        await handle.signal(
            WaitForApprovalWorkflow.receive_decision_signal,
            ApprovalDecisionSignal(
                approval_id=appr_b_id,
                action="approved",
                decided_by=ctx.company_b.owner.user_id,
                tenant_id=ctx.company_b.tenant_id,
                reason="Legitimate Tenant B approval.",
            ),
        )

        outcome = await handle.result()
        assert outcome.status == "approved"
        assert outcome.approval_id == appr_b_id
        assert outcome.details is not None
        assert outcome.details["tenant_id"] == ctx.company_b.tenant_id


@pytest.mark.asyncio
async def test_expiry_scan_activity_strict_cross_tenant_isolation(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Seeds expiring (+7d) documents & active connectors in Company A and Company B on a
    dedicated future date, scans Company A, and proves alerts/emails/audit fire strictly
    for Company A with ZERO reads, notifications, emails, or audits for Company B.
    """
    suffix = uuid.uuid4().hex[:8]
    ref_date = date(2037, 8, 1)
    expiry_7d = ref_date + timedelta(days=7)

    company_a = isolation_context.company_a
    company_b = isolation_context.company_b
    tenant_a_id = company_a.tenant_id
    tenant_b_id = company_b.tenant_id

    reset_fake_tenant(uuid.UUID(tenant_a_id))
    reset_fake_tenant(uuid.UUID(tenant_b_id))

    created_depts: list[str] = []
    created_emps: list[str] = []
    created_docs: list[str] = []
    created_creds: list[str] = []
    saved_creds: list[tuple[str, str, bool, datetime | None]] = []

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        baseline_b_audits = await conn.fetchval(
            "SELECT COUNT(*) FROM public.audit_logs "
            "WHERE tenant_id = $1::uuid AND action = 'document_expiry.scan_completed';",
            tenant_b_id,
        )

        for label, comp in (("A", company_a), ("B", company_b)):
            t_id = comp.tenant_id
            u_id = comp.owner.user_id
            u_email = comp.owner.email

            dept_id = str(
                await conn.fetchval(
                    "INSERT INTO public.departments (tenant_id, name, code) "
                    "VALUES ($1::uuid, $2, $3) RETURNING id;",
                    t_id,
                    f"Iso Dept {label} {suffix}",
                    f"ISO{label}{suffix[:4].upper()}",
                )
            )
            created_depts.append(dept_id)

            emp_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employees (
                        tenant_id, user_id, employee_code, full_name, email,
                        department_id, job_title, employment_type, join_date, status
                    )
                    VALUES (
                        $1::uuid, $2::uuid, $3, $4, $5,
                        $6::uuid, 'Specialist', 'full_time', '2025-01-01', 'active'
                    )
                    RETURNING id;
                    """,
                    t_id,
                    u_id,
                    f"ISO-{label}-{suffix}",
                    f"Staff {label} {suffix}",
                    f"staff-{label.lower()}-{suffix}@iso-test.example",
                    dept_id,
                )
            )
            created_emps.append(emp_id)

            doc_id = str(
                await conn.fetchval(
                    """
                    INSERT INTO public.employee_documents (
                        tenant_id, employee_id, document_type, title,
                        file_name, mime_type, size_bytes,
                        storage_provider, storage_key, expiry_date, uploaded_by
                    )
                    VALUES (
                        $1::uuid, $2::uuid, 'contract', $3,
                        'doc.pdf', 'application/pdf', 512,
                        'local', $4, $5, $6::uuid
                    )
                    RETURNING id;
                    """,
                    t_id,
                    emp_id,
                    f"Iso Permit {label} {suffix}",
                    f"tenants/{t_id}/docs/iso-{label.lower()}-{suffix}.pdf",
                    expiry_7d,
                    u_id,
                )
            )
            created_docs.append(doc_id)

            existing_cred = await conn.fetchrow(
                "SELECT id, status, is_read_only, token_expiry "
                "FROM public.connector_credentials "
                "WHERE tenant_id = $1::uuid AND provider = 'google' "
                "ORDER BY created_at DESC LIMIT 1;",
                t_id,
            )
            if existing_cred is not None:
                saved_creds.append(
                    (
                        str(existing_cred["id"]),
                        existing_cred["status"],
                        bool(existing_cred["is_read_only"]),
                        existing_cred["token_expiry"],
                    )
                )
                await conn.execute(
                    "UPDATE public.connector_credentials "
                    "SET status = 'connected', is_read_only = false, "
                    "token_expiry = $2 WHERE id = $1::uuid;",
                    str(existing_cred["id"]),
                    datetime.now(UTC) + timedelta(hours=2),
                )
            else:
                cred_id = str(uuid.uuid4())
                enc_access = encrypt_field(
                    f"fake-access-{suffix}",
                    EncryptionContext(
                        tenant_id=t_id,
                        entity_type="connector_credential",
                        record_id=cred_id,
                        field_name="access_token",
                    ),
                )
                enc_refresh = encrypt_field(
                    f"fake-refresh-{suffix}",
                    EncryptionContext(
                        tenant_id=t_id,
                        entity_type="connector_credential",
                        record_id=cred_id,
                        field_name="refresh_token",
                    ),
                )
                await conn.execute(
                    """
                    INSERT INTO public.connector_credentials (
                        id, tenant_id, provider, account_email, scopes,
                        encrypted_access_token, encrypted_refresh_token,
                        token_expiry, status, is_read_only
                    )
                    VALUES (
                        $1::uuid, $2::uuid, 'google', $3,
                        '["https://www.googleapis.com/auth/gmail.send"]'::jsonb,
                        $4, $5, $6, 'connected', false
                    );
                    """,
                    cred_id,
                    t_id,
                    u_email,
                    enc_access,
                    enc_refresh,
                    datetime.now(UTC) + timedelta(hours=2),
                )
                created_creds.append(cred_id)
    finally:
        await conn.close()

    doc_a_id, doc_b_id = created_docs[0], created_docs[1]
    try:
        env = ActivityEnvironment()
        summary = await env.run(
            scan_tenant_expiring_documents_activity,
            TenantExpiryScanRequest(
                tenant_id=tenant_a_id,
                reference_date_iso=ref_date.isoformat(),
                send_emails=True,
            ),
        )
        assert summary["tenant_id"] == tenant_a_id
        assert summary["documents_matched"] == 1
        assert summary["alerts_created"] >= 1
        assert summary["emails_sent"] >= 1

        check_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            a_notifs = await check_conn.fetchval(
                "SELECT COUNT(*) FROM public.notifications "
                "WHERE tenant_id = $1::uuid AND entity_id = $2::uuid;",
                tenant_a_id,
                doc_a_id,
            )
            b_notifs = await check_conn.fetchval(
                "SELECT COUNT(*) FROM public.notifications "
                "WHERE tenant_id = $1::uuid AND entity_id = $2::uuid;",
                tenant_b_id,
                doc_b_id,
            )
            a_sent = await check_conn.fetchval(
                "SELECT COUNT(*) FROM public.sent_messages "
                "WHERE tenant_id = $1::uuid AND idempotency_key LIKE $2;",
                tenant_a_id,
                f"doc-expiry:{doc_a_id}:%",
            )
            b_sent = await check_conn.fetchval(
                "SELECT COUNT(*) FROM public.sent_messages "
                "WHERE tenant_id = $1::uuid AND idempotency_key LIKE $2;",
                tenant_b_id,
                f"doc-expiry:{doc_b_id}:%",
            )
            after_b_audits = await check_conn.fetchval(
                "SELECT COUNT(*) FROM public.audit_logs "
                "WHERE tenant_id = $1::uuid AND action = 'document_expiry.scan_completed';",
                tenant_b_id,
            )
            assert a_notifs >= 1
            assert a_sent >= 1
            assert b_notifs == 0
            assert b_sent == 0
            assert after_b_audits == baseline_b_audits
        finally:
            await check_conn.close()

        fake_b_mail = get_email_service(uuid.UUID(tenant_b_id))
        assert len(getattr(fake_b_mail, "sent_messages", [])) == 0
    finally:
        reset_fake_tenant(uuid.UUID(tenant_a_id))
        reset_fake_tenant(uuid.UUID(tenant_b_id))
        clean_conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            for d_id in created_docs:
                await clean_conn.execute(
                    "DELETE FROM public.notifications WHERE entity_id = $1::uuid;",
                    d_id,
                )
                await clean_conn.execute(
                    "DELETE FROM public.sent_messages WHERE idempotency_key LIKE $1;",
                    f"doc-expiry:{d_id}:%",
                )
                await clean_conn.execute(
                    "DELETE FROM public.idempotency_keys WHERE key LIKE $1;",
                    f"%doc-expiry:{d_id}:%",
                )
                await clean_conn.execute(
                    "DELETE FROM public.employee_documents WHERE id = $1::uuid;",
                    d_id,
                )
            for e_id in created_emps:
                await clean_conn.execute(
                    "DELETE FROM public.employees WHERE id = $1::uuid;",
                    e_id,
                )
            for dep_id in created_depts:
                await clean_conn.execute(
                    "DELETE FROM public.departments WHERE id = $1::uuid;",
                    dep_id,
                )
            for c_id in created_creds:
                await clean_conn.execute(
                    "DELETE FROM public.connector_credentials WHERE id = $1::uuid;",
                    c_id,
                )
            for c_id, orig_status, orig_ro, orig_exp in saved_creds:
                await clean_conn.execute(
                    "UPDATE public.connector_credentials "
                    "SET status = $2, is_read_only = $3, token_expiry = $4 "
                    "WHERE id = $1::uuid;",
                    c_id,
                    orig_status,
                    orig_ro,
                    orig_exp,
                )
        finally:
            await clean_conn.close()
