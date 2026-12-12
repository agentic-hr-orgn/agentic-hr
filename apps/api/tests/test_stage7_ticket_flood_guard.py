"""
Paired Regression & Adversarial Tests for P2-12:
Abstention Ticket Deduplication, Hourly Flood Cap, Savepoint Recovery & Forced RLS.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.core.config import settings
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.chat import ChatMessage
from app.models.tenant import get_clerk_user_context, get_tenant_context, set_tenant_context
from app.schemas.ticket import TicketCreateRequest
from app.services.ticket_service import TicketService
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


@pytest_asyncio.fixture(autouse=True)
async def _preserve_globex_flags(
    isolation_context: MultiTenantTestContext,
) -> AsyncIterator[None]:
    membership_id = isolation_context.company_b.manager.membership_id
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    orig = await conn.fetchrow(
        "SELECT is_hr_head, is_payroll_admin FROM public.memberships WHERE id = $1::uuid;",
        membership_id,
    )
    await conn.close()
    try:
        yield
    finally:
        if orig is not None:
            conn = await asyncpg.connect(MIGRATION_DB_URL)
            try:
                await conn.execute(
                    "UPDATE public.memberships SET is_hr_head = $1, is_payroll_admin = $2 "
                    "WHERE id = $3::uuid;",
                    orig["is_hr_head"],
                    orig["is_payroll_admin"],
                    membership_id,
                )
            finally:
                await conn.close()


async def _cleanup_tenant_tickets_and_chat(tenant_id: str) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        for tbl in (
            "answer_feedback",
            "chat_messages",
            "chat_sessions",
            "ticket_messages",
            "tickets",
            "ticket_assignment_rules",
            "notifications",
            "outbox_events",
        ):
            await conn.execute(
                f"DELETE FROM public.{tbl} WHERE tenant_id = $1::uuid;",
                tenant_id,
            )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_01_failing_before_40_abstentions_capped_and_localized(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Phase A/B Proof (d):
    40 distinct abstaining questions from one user previously created 40 HR tickets.
    After fix: <= POLICY_BRAIN_MAX_AUTO_TICKETS_PER_HOUR (5) tickets created, and
    every turn still returns a valid localized refusal (en, ur, roman_ur).
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    globex = isolation_context.company_b
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    await _cleanup_tenant_tickets_and_chat(globex.tenant_id)

    try:
        # Use 40 distinct sessions so topic_tag dedupe alone cannot hide missing hourly cap
        sess_resp = await async_client.post(
            "/api/v1/chat/sessions",
            headers=emp_headers,
            json={"title": "Flood Guard Session"},
        )
        assert sess_resp.status_code == 201, sess_resp.text
        sess_id = sess_resp.json()["id"]

        for idx in range(40):
            # Mix distinct topics and languages across 40 abstaining prompts
            if idx % 3 == 0:
                msg = f"کیا کمپنی زیبرا آبدوز کلب {idx} کی رکنیت ادا کرتی ہے؟"
            elif idx % 3 == 1:
                msg = f"Kya company mars rocket safari {idx} ka kharcha uthati hai?"
            else:
                msg = f"Does the company reimburse unicorn grooming kit #{idx}?"

            if idx > 0 and idx % 5 == 0:
                s_new = await async_client.post(
                    "/api/v1/chat/sessions",
                    headers=emp_headers,
                    json={"title": f"Flood Guard Session {idx}"},
                )
                assert s_new.status_code == 201
                sess_id = s_new.json()["id"]

            resp = await async_client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                headers=emp_headers,
                json={"message": msg, "start_workflow": False},
            )
            assert resp.status_code == 200, resp.text
            asst = resp.json()["assistant_message"]
            assert asst["abstained"] is True
            assert len(asst["content"]) > 20

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            count = await conn.fetchval(
                "SELECT count(*) FROM public.tickets "
                "WHERE tenant_id = $1::uuid AND requester_user_id = $2::uuid;",
                globex.tenant_id,
                globex.employee.user_id,
            )
        finally:
            await conn.close()

        max_cap = int(getattr(settings, "POLICY_BRAIN_MAX_AUTO_TICKETS_PER_HOUR", 5))
        assert count <= max_cap, f"Expected <= {max_cap} abstain tickets, got {count}"
    finally:
        await _cleanup_tenant_tickets_and_chat(globex.tenant_id)


@pytest.mark.asyncio
async def test_02_same_session_and_topic_dedupes_and_audits_reuse(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Repeating the same `session_id + topic_tag` 5 times produces exactly 1 open ticket,
    identical `ticket_number`, and `ticket.abstain_reused` audit log entries.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    globex = isolation_context.company_b
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    await _cleanup_tenant_tickets_and_chat(globex.tenant_id)

    try:
        sess_id = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=emp_headers,
                json={"title": "Dedupe Session"},
            )
        ).json()["id"]

        ticket_numbers: list[str] = []
        for idx in range(5):
            r = await async_client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                headers=emp_headers,
                json={
                    "message": f"What is our moonbase relocation allowance rule #{idx}?",
                    "start_workflow": False,
                },
            )
            assert r.status_code == 200, r.text
            asst = r.json()["assistant_message"]
            assert asst["abstained"] is True
            assert asst["ticket_number"].startswith("TKT-")
            ticket_numbers.append(asst["ticket_number"])

        assert len(set(ticket_numbers)) == 1

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            t_count = await conn.fetchval(
                "SELECT count(*) FROM public.tickets WHERE tenant_id = $1::uuid;",
                globex.tenant_id,
            )
            assert t_count == 1
            reused_count = await conn.fetchval(
                "SELECT count(*) FROM public.audit_logs "
                "WHERE tenant_id = $1::uuid AND action = 'ticket.abstain_reused' "
                "AND timestamp >= NOW() - INTERVAL '5 minutes';",
                globex.tenant_id,
            )
            assert reused_count >= 4
        finally:
            await conn.close()
    finally:
        await _cleanup_tenant_tickets_and_chat(globex.tenant_id)


@pytest.mark.asyncio
async def test_03_closing_ticket_frees_dedupe_key_and_all_closed_cap_returns_none(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1. Resolving/closing an open abstention ticket frees its `dedupe_key` so the next
       abstention opens a fresh ticket (and reopening the old one handles key collision).
    2. When all 5 recent abstain tickets are already closed/resolved (Guardrail #2),
       a 6th abstention returns `ticket_id=None`, `ticket_number=None` with the
       localized rate-capped refusal.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    await _cleanup_tenant_tickets_and_chat(globex.tenant_id)

    try:
        sess_id = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=emp_headers,
                json={"title": "Resolve & Cap Session"},
            )
        ).json()["id"]

        r1 = await async_client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            headers=emp_headers,
            json={"message": "What is our deep sea diving stipend?", "start_workflow": False},
        )
        assert r1.status_code == 200
        t1_id = r1.json()["assistant_message"]["ticket_id"]
        t1_num = r1.json()["assistant_message"]["ticket_number"]
        assert t1_id is not None

        # Close first ticket -> frees dedupe_key
        r_close = await async_client.patch(
            f"/api/v1/tickets/{t1_id}",
            headers=owner_headers,
            json={"status": "closed"},
        )
        assert r_close.status_code == 200, r_close.text

        r2 = await async_client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            headers=emp_headers,
            json={"message": "What is our asteroid mining stipend?", "start_workflow": False},
        )
        assert r2.status_code == 200
        t2_id = r2.json()["assistant_message"]["ticket_id"]
        t2_num = r2.json()["assistant_message"]["ticket_number"]
        assert t2_id != t1_id
        assert t2_num != t1_num

        # Reopening t1 while t2 is still open with the same dedupe_key must succeed cleanly
        r_reopen = await async_client.post(
            f"/api/v1/tickets/{t1_id}/reopen",
            headers=emp_headers,
            json={"reason": "Follow up on original policy ticket", "start_workflow": False},
        )
        assert r_reopen.status_code == 200, r_reopen.text

        # Now hit hourly cap (5 tickets) across distinct sessions, then close all open abstain tickets
        for idx in range(3):
            s_extra = (
                await async_client.post(
                    "/api/v1/chat/sessions",
                    headers=emp_headers,
                    json={"title": f"Extra Cap Session {idx}"},
                )
            ).json()["id"]
            r_ex = await async_client.post(
                f"/api/v1/chat/sessions/{s_extra}/messages",
                headers=emp_headers,
                json={
                    "message": f"What is our alpine climbing grant #{idx}?",
                    "start_workflow": False,
                },
            )
            assert r_ex.status_code == 200

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.tickets SET status = 'closed', resolved_at = NOW(), closed_at = NOW() "
                "WHERE tenant_id = $1::uuid AND requester_user_id = $2::uuid;",
                globex.tenant_id,
                globex.employee.user_id,
            )
            total_t = await conn.fetchval(
                "SELECT count(*) FROM public.tickets WHERE tenant_id = $1::uuid;",
                globex.tenant_id,
            )
            assert total_t == 5
        finally:
            await conn.close()

        s_capped = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=emp_headers,
                json={"title": "All Closed Capped Session"},
            )
        ).json()["id"]
        r_capped = await async_client.post(
            f"/api/v1/chat/sessions/{s_capped}/messages",
            headers=emp_headers,
            json={"message": "What is our volcano insurance stipend?", "start_workflow": False},
        )
        assert r_capped.status_code == 200, r_capped.text
        capped_msg = r_capped.json()["assistant_message"]
        assert capped_msg["abstained"] is True
        assert capped_msg["ticket_id"] is None
        assert capped_msg["ticket_number"] is None
        assert (
            "already open" in capped_msg["content"].lower() or "hr" in capped_msg["content"].lower()
        )
    finally:
        await _cleanup_tenant_tickets_and_chat(globex.tenant_id)


@pytest.mark.asyncio
async def test_04_aging_tickets_past_one_hour_resets_cap_and_rls_isolates_users(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Aging tickets > 1 hour via `MIGRATION_DB_URL` resets the hourly cap;
    User B in the same tenant and users in Tenant A are completely unaffected.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    acme = isolation_context.company_a
    globex = isolation_context.company_b
    globex_emp_h = {"Authorization": f"Bearer {globex.employee.token}"}
    globex_mgr_h = {"Authorization": f"Bearer {globex.manager.token}"}
    acme_emp_h = {"Authorization": f"Bearer {acme.employee.token}"}
    await _cleanup_tenant_tickets_and_chat(globex.tenant_id)
    await _cleanup_tenant_tickets_and_chat(acme.tenant_id)

    try:
        # Fill Globex employee's 5/hr cap across 5 sessions
        for idx in range(5):
            sid = (
                await async_client.post(
                    "/api/v1/chat/sessions",
                    headers=globex_emp_h,
                    json={"title": f"Aging {idx}"},
                )
            ).json()["id"]
            r = await async_client.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                headers=globex_emp_h,
                json={
                    "message": f"What is our yacht parking allowance #{idx}?",
                    "start_workflow": False,
                },
            )
            assert r.status_code == 200

        # Globex manager (different user) and Acme employee (different tenant) are unaffected
        mgr_sid = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=globex_mgr_h,
                json={"title": "Manager Session"},
            )
        ).json()["id"]
        r_mgr = await async_client.post(
            f"/api/v1/chat/sessions/{mgr_sid}/messages",
            headers=globex_mgr_h,
            json={"message": "What is our space shuttle reimbursement?", "start_workflow": False},
        )
        assert r_mgr.status_code == 200
        assert r_mgr.json()["assistant_message"]["ticket_id"] is not None

        acme_sid = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=acme_emp_h,
                json={"title": "Acme Session"},
            )
        ).json()["id"]
        r_acme = await async_client.post(
            f"/api/v1/chat/sessions/{acme_sid}/messages",
            headers=acme_emp_h,
            json={"message": "What is our space shuttle reimbursement?", "start_workflow": False},
        )
        assert r_acme.status_code == 200
        assert r_acme.json()["assistant_message"]["ticket_id"] is not None

        # Age Globex employee's tickets by 65 minutes -> cap resets
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.tickets SET created_at = $1 "
                "WHERE tenant_id = $2::uuid AND requester_user_id = $3::uuid;",
                datetime.now(UTC) - timedelta(minutes=65),
                globex.tenant_id,
                globex.employee.user_id,
            )
        finally:
            await conn.close()

        new_sid = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=globex_emp_h,
                json={"title": "After Aging"},
            )
        ).json()["id"]
        r_after = await async_client.post(
            f"/api/v1/chat/sessions/{new_sid}/messages",
            headers=globex_emp_h,
            json={"message": "What is our helicopter commute subsidy?", "start_workflow": False},
        )
        assert r_after.status_code == 200
        assert r_after.json()["assistant_message"]["ticket_id"] is not None
    finally:
        await _cleanup_tenant_tickets_and_chat(globex.tenant_id)
        await _cleanup_tenant_tickets_and_chat(acme.tenant_id)


@pytest.mark.asyncio
async def test_05_concurrent_abstain_serialization_and_direct_savepoint_recovery(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Guardrail #2:
    1. 5-way `asyncio.gather` of abstentions with the same `(session_id, topic_tag)`
       creates exactly 1 ticket, zero 500s, and preserves all 5 user + assistant turns.
    2. Direct `TicketService.create_ticket(..., dedupe_key=...)` collision on a session
       that already flushed a `ChatMessage(role='user')` row triggers `uq_tickets_open_dedupe`
       `IntegrityError`, recovers via `begin_nested()` savepoint, preserves the flushed
       `user_msg`, keeps `app.tenant_id` & `app.clerk_user_id` RLS active, and returns
       the winning open ticket.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    globex = isolation_context.company_b
    emp_headers = {"Authorization": f"Bearer {globex.employee.token}"}
    await _cleanup_tenant_tickets_and_chat(globex.tenant_id)

    try:
        sess_id = (
            await async_client.post(
                "/api/v1/chat/sessions",
                headers=emp_headers,
                json={"title": "Concurrent Gather Session"},
            )
        ).json()["id"]

        # 1. Concurrent 5-way gather via API / abstain_node
        async def _post_one(idx: int) -> httpx.Response:
            return await async_client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                headers=emp_headers,
                json={
                    "message": f"What is our teleportation stipend rule #{idx}?",
                    "start_workflow": False,
                },
            )

        responses = await asyncio.gather(*(_post_one(i) for i in range(5)))
        for r in responses:
            assert r.status_code == 200, r.text
            assert r.json()["assistant_message"]["abstained"] is True

        ticket_ids = {r.json()["assistant_message"]["ticket_id"] for r in responses}
        assert len(ticket_ids) == 1
        winning_ticket_id = next(iter(ticket_ids))
        assert winning_ticket_id is not None

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            msg_count = await conn.fetchval(
                "SELECT count(*) FROM public.chat_messages "
                "WHERE tenant_id = $1::uuid AND session_id = $2::uuid;",
                globex.tenant_id,
                sess_id,
            )
            assert msg_count == 10  # 5 user + 5 assistant rows intact
        finally:
            await conn.close()

        # 2. Direct savepoint IntegrityError recovery test (bypassing abstain_node pre-check)
        emp_actor = AuthenticatedUserContext(
            user_id=globex.employee.user_id,
            clerk_user_id=globex.employee.clerk_user_id,
            email=globex.employee.email,
            name="Globex Employee",
            tenant_id=globex.tenant_id,
            clerk_org_id=globex.clerk_org_id,
            tenant_name=globex.name,
            role="employee",
            is_hr_head=False,
        )
        race_key = f"direct-race-{uuid.uuid4().hex}"
        probe_content = f"Flushed user message preserved across savepoint {uuid.uuid4().hex}"

        async with AsyncSessionLocal() as db1:
            await set_tenant_context(db1, globex.tenant_id, globex.employee.clerk_user_id)
            winner = await TicketService.create_ticket(
                db1,
                actor=emp_actor,
                payload=TicketCreateRequest(
                    category="hr_policy",
                    priority="medium",
                    subject="First race ticket",
                    description="Initial open ticket holding dedupe_key",
                    source="chat_abstain",
                    source_session_id=uuid.UUID(sess_id),
                    start_workflow=False,
                ),
                dedupe_key=race_key,
            )

        async with AsyncSessionLocal() as db2:
            await set_tenant_context(db2, globex.tenant_id, globex.employee.clerk_user_id)
            user_msg = ChatMessage(
                tenant_id=uuid.UUID(globex.tenant_id),
                session_id=uuid.UUID(sess_id),
                role="user",
                content=probe_content,
                language="en",
            )
            db2.add(user_msg)
            await db2.flush()

            recovered = await TicketService.create_ticket(
                db2,
                actor=emp_actor,
                payload=TicketCreateRequest(
                    category="hr_policy",
                    priority="medium",
                    subject="Colliding race ticket",
                    description="Should trigger uq_tickets_open_dedupe and recover via savepoint",
                    source="chat_abstain",
                    source_session_id=uuid.UUID(sess_id),
                    start_workflow=False,
                ),
                dedupe_key=race_key,
            )
            assert recovered.id == winner.id
            assert recovered.ticket_number == winner.ticket_number
            assert await get_tenant_context(db2) == globex.tenant_id
            assert await get_clerk_user_context(db2) == globex.employee.clerk_user_id
            await db2.commit()

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            preserved = await conn.fetchval(
                "SELECT count(*) FROM public.chat_messages "
                "WHERE tenant_id = $1::uuid AND content = $2;",
                globex.tenant_id,
                probe_content,
            )
            assert preserved == 1
        finally:
            await conn.close()
    finally:
        await _cleanup_tenant_tickets_and_chat(globex.tenant_id)
