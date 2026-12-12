"""
Paired Regression & Adversarial Tests for P1-04 (Abstained Draft Routing)
and P1-05 (Numeric Claim Support Verifier & Optional LLM Support Check).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.core.config import settings
from app.core.model_gateway import ModelProviderError, ModelResponse, TokenUsage
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.schemas.chat import CitationItem, PolicyBrainAnswer
from app.services.policy_brain_graph import (
    run_policy_brain_turn,
    verify_policy_brain_answer,
)
from app.services.policy_brain_tools import PolicyBrainToolkit, build_request_context
from app.services.storage_helper import StorageHelper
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


async def _cleanup_globex(
    tenant_id: str,
    *,
    policy_ids: list[str] | None = None,
    approval_ids: list[str] | None = None,
    storage_keys: list[str] | None = None,
) -> None:
    for key in storage_keys or []:
        StorageHelper.delete_local_file(tenant_id=tenant_id, storage_key=key)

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
        if policy_ids:
            await conn.execute(
                "DELETE FROM public.policy_documents WHERE id = ANY($1::uuid[]);",
                policy_ids,
            )
        if approval_ids:
            await conn.execute(
                "DELETE FROM public.approvals WHERE id = ANY($1::uuid[]);",
                approval_ids,
            )
        await conn.execute(
            "DELETE FROM public.tenant_security_settings WHERE tenant_id = $1::uuid;",
            tenant_id,
        )
    finally:
        await conn.close()


async def _publish_policy(
    client: httpx.AsyncClient,
    *,
    owner_headers: dict[str, str],
    title: str,
    content: bytes,
    visibility: str = "all",
    language: str = "en",
) -> tuple[str, str, str]:
    r_up = await client.post(
        "/api/v1/policies",
        headers=owner_headers,
        data={
            "title": title,
            "doc_type": "company_policy",
            "visibility": visibility,
            "language": language,
        },
        files={"file": (f"{title.lower().replace(' ', '_')}.txt", content, "text/plain")},
    )
    assert r_up.status_code == 201, r_up.text
    doc = r_up.json()
    doc_id = doc["id"]
    storage_key = doc["storage_key"]

    r_mc = await client.put(
        "/api/v1/settings/security",
        headers=owner_headers,
        json={"maker_checker_enforced": False},
    )
    assert r_mc.status_code == 200, r_mc.text

    r_pub = await client.post(f"/api/v1/policies/{doc_id}/publish", headers=owner_headers)
    assert r_pub.status_code == 200, r_pub.text
    approval_id = r_pub.json()["approval_id"]

    r_app = await client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        headers=owner_headers,
        json={"reason": "Approved for Stage 7 verifier regression test"},
    )
    assert r_app.status_code == 200, r_app.text
    return doc_id, approval_id, storage_key


def _emp_ctx(globex: Any) -> AuthenticatedUserContext:
    return AuthenticatedUserContext(
        user_id=globex.employee.user_id,
        clerk_user_id=globex.employee.clerk_user_id,
        email=globex.employee.email,
        name="Globex Employee",
        tenant_id=globex.tenant_id,
        clerk_org_id=globex.clerk_org_id,
        tenant_name=globex.name,
        role="employee",
        is_hr_head=False,
        is_payroll_admin=False,
        permissions=["employee"],
    )


def _make_cit(chunk: dict) -> CitationItem:
    return CitationItem(
        chunk_id=uuid.UUID(str(chunk["chunk_id"])),
        document_id=uuid.UUID(str(chunk["document_id"])),
        title=str(chunk["title"]),
        version=int(chunk["version"]),
        section=str(chunk.get("section") or ""),
        page=chunk.get("page"),
        snippet=str(chunk.get("snippet") or chunk["title"]),
    )


@pytest.mark.asyncio
async def test_01_failing_before_abstained_400_char_draft_routes_to_abstain_with_ticket(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Phase A/B Proof (a):
    A draft with `abstained=True` and a 400-char uncited answer previously bypassed
    verification and leaked directly to `final_answer` with no HR ticket.
    After fix: routes directly to `abstain_node` (`regen_count == 0`), creates HR ticket,
    replaces text with localized refusal, and leaks zero draft text.
    """
    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    await _cleanup_globex(globex.tenant_id)
    policy_ids: list[str] = []
    approval_ids: list[str] = []
    storage_keys: list[str] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        doc_id, app_id, key = await _publish_policy(
            async_client,
            owner_headers=owner_headers,
            title=f"Annual Leave Policy {suffix}",
            content=(
                b"# Annual Leave Entitlement\n\n"
                b"Full-time employees receive 20 paid annual leave days per calendar year.\n"
            ),
        )
        policy_ids.append(doc_id)
        approval_ids.append(app_id)
        storage_keys.append(key)

        leaked_marker = "UNVERIFIED_400_CHAR_MODEL_GUESS_MARKER"
        uncited_400 = (
            f"{leaked_marker}: "
            + ("Employees might possibly receive 35 days depending on unwritten rules. " * 6)
        )[:410]
        assert len(uncited_400) >= 400

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
            ctx = await build_request_context(db, _emp_ctx(globex))
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)

            calls = 0

            async def _abstained_uncited_draft(_state: dict) -> PolicyBrainAnswer:
                nonlocal calls
                calls += 1
                return PolicyBrainAnswer(
                    answer=uncited_400,
                    language="en",
                    intent="policy_qa",
                    citations=[],
                    abstained=True,
                    topic_tag="leave_policy",
                )

            res = await run_policy_brain_turn(
                toolkit,
                question="How many annual leave days do full-time employees receive?",
                answer_synthesizer=_abstained_uncited_draft,
            )

            assert calls == 1, "MODEL_ABSTAINED must skip wasted regeneration"
            assert res["regen_count"] == 0
            assert res["abstained"] is True
            assert res["ticket_id"] is not None
            assert str(res["ticket_number"]).startswith("TKT-")
            assert leaked_marker not in res["final_answer"]["answer"]
            assert res["ticket_number"] in res["final_answer"]["answer"]
            assert res["final_answer"]["citations"] == []
    finally:
        await _cleanup_globex(
            globex.tenant_id,
            policy_ids=policy_ids,
            approval_ids=approval_ids,
            storage_keys=storage_keys,
        )


@pytest.mark.asyncio
async def test_02_failing_before_fabricated_numeric_claim_rejected_and_retried(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    Phase A/B Proof (b):
    A draft with a valid citation stating '30 days' over a chunk stating '20 days'
    previously passed verification. After fix: fails with UNSUPPORTED_NUMERIC_CLAIM,
    regenerates once with targeted note, passes when corrected to '20 days', and
    abstains with HR ticket if still unsupported.
    """
    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    await _cleanup_globex(globex.tenant_id)
    policy_ids: list[str] = []
    approval_ids: list[str] = []
    storage_keys: list[str] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        doc_id, app_id, key = await _publish_policy(
            async_client,
            owner_headers=owner_headers,
            title=f"Annual Leave Numeric {suffix}",
            content=(
                b"# Annual Leave Policy\n\n"
                b"Full-time employees receive 20 paid annual leave days per calendar year.\n"
            ),
        )
        policy_ids.append(doc_id)
        approval_ids.append(app_id)
        storage_keys.append(key)

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
            ctx = await build_request_context(db, _emp_ctx(globex))
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)

            # 1. Pure verifier rejects '30 days' over '20 days' chunk
            hits = await toolkit.search_policy("annual leave days", top_k=3)
            assert hits
            ch = hits[0]
            ok_bad, _, err_bad = verify_policy_brain_answer(
                draft=PolicyBrainAnswer(
                    answer="Full-time employees receive 30 days of annual leave.",
                    language="en",
                    intent="policy_qa",
                    citations=[_make_cit(ch)],
                    abstained=False,
                ),
                retrieved_visible_chunks={str(ch["chunk_id"]): ch},
                can_view_hr_only=False,
            )
            assert ok_bad is False, f"Expected numeric verification failure, got ok_bad={ok_bad}"
            from app.services.policy_brain_verifier import VerificationErrorCode

            assert err_bad and err_bad.startswith(
                f"{VerificationErrorCode.UNSUPPORTED_NUMERIC_CLAIM}:"
            )
            assert "30" in err_bad

            # 2. Graph regenerates once and recovers when draft 2 states '20 days'
            seen_errors: list[str | None] = []

            async def _bad_then_good(state: dict) -> PolicyBrainAnswer:
                seen_errors.append(state.get("verification_error"))
                chunk = state["relevant_chunks"][0]
                if len(seen_errors) == 1:
                    return PolicyBrainAnswer(
                        answer="Employees receive 30 days of annual leave.",
                        language="en",
                        intent="policy_qa",
                        citations=[_make_cit(chunk)],
                        abstained=False,
                    )
                return PolicyBrainAnswer(
                    answer="Employees receive 20 days of annual leave.",
                    language="en",
                    intent="policy_qa",
                    citations=[_make_cit(chunk)],
                    abstained=False,
                )

            res_ok = await run_policy_brain_turn(
                toolkit,
                question="How many annual leave days do full-time employees receive?",
                answer_synthesizer=_bad_then_good,
            )
            assert len(seen_errors) == 2
            assert seen_errors[1] and "30" in seen_errors[1]
            assert res_ok["regen_count"] == 1
            assert res_ok["abstained"] is False
            assert "20 days" in res_ok["final_answer"]["answer"]

            # 3. Repeated '30 days' after 1 regeneration routes to abstain with ticket
            async def _always_30(state: dict) -> PolicyBrainAnswer:
                chunk = state["relevant_chunks"][0]
                return PolicyBrainAnswer(
                    answer="Employees receive 30 days of annual leave.",
                    language="en",
                    intent="policy_qa",
                    citations=[_make_cit(chunk)],
                    abstained=False,
                )

            res_abs = await run_policy_brain_turn(
                toolkit,
                question="How many annual leave days do full-time employees receive?",
                answer_synthesizer=_always_30,
            )
            assert res_abs["regen_count"] == 1
            assert res_abs["abstained"] is True
            assert res_abs["ticket_number"].startswith("TKT-")
            assert "30 days" not in res_abs["final_answer"]["answer"]
    finally:
        await _cleanup_globex(
            globex.tenant_id,
            policy_ids=policy_ids,
            approval_ids=approval_ids,
            storage_keys=storage_keys,
        )


def test_03_abstained_with_citation_and_empty_answer_rejected() -> None:
    """Abstained draft WITH a valid citation fails with MODEL_ABSTAINED; whitespace fails with EMPTY_ANSWER."""
    from app.services.policy_brain_verifier import VerificationErrorCode

    cid = uuid.uuid4()
    did = uuid.uuid4()
    visible = {
        str(cid): {
            "chunk_id": str(cid),
            "document_id": str(did),
            "title": "Leave Policy",
            "version": 1,
            "section": "Section 1",
            "page": 1,
            "visibility": "all",
            "snippet": "Employees receive 20 paid annual leave days.",
            "content": "Employees receive 20 paid annual leave days.",
        }
    }
    cit = CitationItem(
        chunk_id=cid,
        document_id=did,
        title="Leave Policy",
        version=1,
        section="Section 1",
        page=1,
        snippet="Employees receive 20 paid annual leave days.",
    )

    ok_abs, _, err_abs = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="I am not sure, maybe 20 days.",
            language="en",
            intent="policy_qa",
            citations=[cit],
            abstained=True,
        ),
        retrieved_visible_chunks=visible,
        can_view_hr_only=False,
    )
    assert ok_abs is False
    assert err_abs and err_abs.startswith(f"{VerificationErrorCode.MODEL_ABSTAINED}:")

    ok_empty, _, err_empty = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="   \n\t  ",
            language="en",
            intent="policy_qa",
            citations=[cit],
            abstained=False,
        ),
        retrieved_visible_chunks=visible,
        can_view_hr_only=False,
    )
    assert ok_empty is False
    assert err_empty and err_empty.startswith(f"{VerificationErrorCode.EMPTY_ANSWER}:")


def test_04_numeric_verifier_matrix_and_uncited_chunk_isolation() -> None:
    """
    Tests Urdu digits, Roman Urdu, compound English words, 'one' pronoun exemptions,
    hyphenated modifiers/ranges, decimals, commas, percentages, dates, question-echoed
    numbers, section refs, citation markers, and uncited retrieved chunk exclusion.
    """
    from app.services.policy_brain_verifier import find_unsupported_numeric_claims
    from app.services.text_normalizer import to_ascii_digits

    assert to_ascii_digits("۲۰ دن اور ١٥ منٹ") == "20 دن اور 15 منٹ"

    # Urdu digits & Roman Urdu
    assert (
        find_unsupported_numeric_claims(
            "سالانہ ۲۰ دن کی چھٹی ملتی ہے۔", ["Employees receive 20 days."], ""
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "سالانہ ۳۰ دن کی چھٹی ملتی ہے۔", ["Employees receive 20 days."], ""
    ) == ["30"]
    assert (
        find_unsupported_numeric_claims(
            "Saal mein 20 din chutti milti hai.", ["Employees receive 20 days."], ""
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "Saal mein 30 din chutti milti hai.", ["Employees receive 20 days."], ""
    ) == ["30"]

    # Compound English words vs single words
    assert (
        find_unsupported_numeric_claims(
            "Employees receive twenty-one days.", ["Up to 21 days allowed."], ""
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "Employees receive twenty-one days.", ["Up to 20 days allowed."], ""
    ) == ["21"]

    # 'one' pronoun/idiom exemption vs unit noun
    assert (
        find_unsupported_numeric_claims(
            "No one is exempt; each one follows one of the rules and someone reviews any one request.",
            ["All employees must follow the attendance policy."],
            "",
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "Only one day is granted.", ["Employees get 2 days."], ""
    ) == ["1"]
    assert (
        find_unsupported_numeric_claims("Only one day is granted.", ["Employees get 1 day."], "")
        == []
    )

    # Hyphenated numeric modifiers & ranges (Guardrail #3) + code-identifier exclusion
    assert (
        find_unsupported_numeric_claims(
            "Requires a 30-day notice period.", ["30 days notice required."], ""
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "Requires a 90-day probation.", ["Probation is 30 days."], ""
    ) == ["90"]
    assert find_unsupported_numeric_claims("Approved in 5-10 days.", ["Takes 5 days."], "") == [
        "10"
    ]
    assert (
        find_unsupported_numeric_claims(
            "Approved in 5-10 days.", ["Takes 5 to 10 business days."], ""
        )
        == []
    )
    assert (
        find_unsupported_numeric_claims(
            "Check EMP-001 in Q1 under v2 for CONFIDENTIAL_EXEC_BONUS_99.",
            ["General employee guidance."],
            "",
        )
        == []
    )

    # Decimals & comma-formatted integers
    assert (
        find_unsupported_numeric_claims(
            "Receive 20.0 days and PKR 1,500 stipend.", ["Receive 20 days and PKR 1500."], ""
        )
        == []
    )

    # Percentages NEVER match bare numbers
    assert find_unsupported_numeric_claims(
        "Bonus is 20%.", ["Employees receive 20 days of leave."], ""
    ) == ["20%"]
    assert (
        find_unsupported_numeric_claims(
            "Bonus is 20%.", ["Bonus equals 20 percent of base pay."], ""
        )
        == []
    )
    assert (
        find_unsupported_numeric_claims("Bonus is twenty percent.", ["Bonus is 20% of pay."], "")
        == []
    )

    # Dates (ISO & named)
    assert (
        find_unsupported_numeric_claims(
            "Effective 2026-07-01 and July 1.", ["Policy effective 1 July 2026."], ""
        )
        == []
    )
    assert find_unsupported_numeric_claims(
        "Effective 2026-08-01.", ["Policy effective 2026-07-01."], ""
    ) == ["date:2026-08-01"]

    # Question-echoed numbers, section refs, markdown list indices & citation markers
    assert (
        find_unsupported_numeric_claims(
            "1. In 2026, under Section 3.2, staff get 20 days [1].\n(2) Carry forward is 5 days [2].",
            ["Section 3.2: Staff get 20 days and carry forward 5 days."],
            "What is the 2026 annual leave rule?",
        )
        == []
    )

    # Uncited retrieved chunk numbers MUST fail verification
    cited_id = uuid.uuid4()
    uncited_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    visible_chunks = {
        str(cited_id): {
            "chunk_id": str(cited_id),
            "document_id": str(doc_id),
            "title": "Leave Policy",
            "version": 1,
            "section": "Section 1",
            "page": 1,
            "visibility": "all",
            "snippet": "Employees receive 20 annual leave days.",
            "content": "Employees receive 20 annual leave days.",
        },
        str(uncited_id): {
            "chunk_id": str(uncited_id),
            "document_id": str(doc_id),
            "title": "Leave Policy",
            "version": 1,
            "section": "Section 2",
            "page": 2,
            "visibility": "all",
            "snippet": "Employees receive 30 days after 10 years.",
            "content": "Employees receive 30 days after 10 years.",
        },
    }
    ok_uncited, _, err_uncited = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="Employees receive 30 annual leave days.",
            language="en",
            intent="policy_qa",
            citations=[_make_cit(visible_chunks[str(cited_id)])],
            abstained=False,
        ),
        retrieved_visible_chunks=visible_chunks,
        can_view_hr_only=False,
        question="How many annual leave days do employees get?",
    )
    assert ok_uncited is False
    assert err_uncited and "30" in err_uncited


@pytest.mark.asyncio
async def test_05_optional_llm_support_check_short_circuit_and_fail_closed(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies POLICY_BRAIN_LLM_SUPPORT_CHECK_ENABLED:
    - False -> gateway not called.
    - True + deterministic failure -> short-circuited (gateway NOT called) per Guardrail #4.
    - True + deterministic pass + unsupported verdict -> fails closed (UNSUPPORTED_CLAIM_LLM) + tokens tracked.
    - True + deterministic pass + gateway error -> fails closed (UNSUPPORTED_CLAIM_LLM).
    """
    from app.services.policy_brain_verifier import VerificationErrorCode, _SupportVerdict

    globex = isolation_context.company_b
    owner_headers = {"Authorization": f"Bearer {globex.owner.token}"}
    await _cleanup_globex(globex.tenant_id)
    policy_ids: list[str] = []
    approval_ids: list[str] = []
    storage_keys: list[str] = []
    suffix = uuid.uuid4().hex[:6]

    try:
        doc_id, app_id, key = await _publish_policy(
            async_client,
            owner_headers=owner_headers,
            title=f"Probation Policy {suffix}",
            content=b"# Probation\n\nStandard probation duration is 90 days.\n",
        )
        policy_ids.append(doc_id)
        approval_ids.append(app_id)
        storage_keys.append(key)

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, globex.tenant_id, globex.employee.clerk_user_id)
            ctx = await build_request_context(db, _emp_ctx(globex))
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)

            async def _valid_90_days(state: dict) -> PolicyBrainAnswer:
                ch = state["relevant_chunks"][0]
                return PolicyBrainAnswer(
                    answer="Standard probation duration is 90 days.",
                    language="en",
                    intent="policy_qa",
                    citations=[_make_cit(ch)],
                    abstained=False,
                )

            # 1. Flag False -> gateway never called
            mock_gw = AsyncMock()
            monkeypatch.setattr(settings, "POLICY_BRAIN_LLM_SUPPORT_CHECK_ENABLED", False)
            monkeypatch.setattr(
                "app.services.policy_brain_verifier.model_gateway.structured_output",
                mock_gw,
            )
            res_off = await run_policy_brain_turn(
                toolkit,
                question="How long is the probation period?",
                answer_synthesizer=_valid_90_days,
            )
            assert res_off["abstained"] is False
            assert mock_gw.await_count == 0

            # 2. Flag True + deterministic numeric failure -> short-circuits (gateway NOT called)
            async def _bad_120_days(state: dict) -> PolicyBrainAnswer:
                ch = state["relevant_chunks"][0]
                return PolicyBrainAnswer(
                    answer="Standard probation duration is 120 days.",
                    language="en",
                    intent="policy_qa",
                    citations=[_make_cit(ch)],
                    abstained=False,
                )

            monkeypatch.setattr(settings, "POLICY_BRAIN_LLM_SUPPORT_CHECK_ENABLED", True)
            mock_gw.reset_mock()
            res_short = await run_policy_brain_turn(
                toolkit,
                question="How long is the probation period?",
                answer_synthesizer=_bad_120_days,
            )
            assert res_short["abstained"] is True
            assert mock_gw.await_count == 0

            # 3. Flag True + deterministic pass + LLM returns unsupported -> fails closed with tokens
            mock_fail = AsyncMock(
                return_value=ModelResponse(
                    content=_SupportVerdict(
                        supported=False,
                        unsupported_claims=["Probation automatically extends by executive order"],
                    ),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=8, total_tokens=28),
                    route="cheap",
                    model_id="fake/cheap",
                    provider="fake",
                    latency_ms=5.0,
                    cost_usd=0.0002,
                )
            )
            monkeypatch.setattr(
                "app.services.policy_brain_verifier.model_gateway.structured_output",
                mock_fail,
            )
            res_llm_fail = await run_policy_brain_turn(
                toolkit,
                question="How long is the probation period?",
                answer_synthesizer=_valid_90_days,
            )
            assert res_llm_fail["abstained"] is True
            assert mock_fail.await_count == 2
            assert res_llm_fail["total_tokens"] == 56
            assert VerificationErrorCode.UNSUPPORTED_CLAIM_LLM in str(
                res_llm_fail.get("verification_error") or ""
            )

            # 4. Flag True + gateway error -> fails closed
            mock_err = AsyncMock(side_effect=ModelProviderError("Upstream 503"))
            monkeypatch.setattr(
                "app.services.policy_brain_verifier.model_gateway.structured_output",
                mock_err,
            )
            res_err = await run_policy_brain_turn(
                toolkit,
                question="How long is the probation period?",
                answer_synthesizer=_valid_90_days,
            )
            assert res_err["abstained"] is True
            assert VerificationErrorCode.UNSUPPORTED_CLAIM_LLM in str(
                res_err.get("verification_error") or ""
            )
    finally:
        await _cleanup_globex(
            globex.tenant_id,
            policy_ids=policy_ids,
            approval_ids=approval_ids,
            storage_keys=storage_keys,
        )


def test_06_error_codes_for_forged_mismatch_and_visibility() -> None:
    """Preserves CITATION_NOT_RETRIEVED, DOCUMENT_MISMATCH, and VISIBILITY_VIOLATION codes."""
    from app.services.policy_brain_verifier import VerificationErrorCode

    cid = uuid.uuid4()
    did = uuid.uuid4()
    chunk = {
        "chunk_id": str(cid),
        "document_id": str(did),
        "title": "Exec Policy",
        "version": 1,
        "section": "Sec 1",
        "page": 1,
        "visibility": "all",
        "snippet": "Stipend is PKR 12,000.",
        "content": "Stipend is PKR 12,000.",
    }
    cit = _make_cit(chunk)

    ok1, _, err1 = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="Stipend is PKR 12,000.",
            citations=[cit.model_copy(update={"chunk_id": uuid.uuid4()})],
            abstained=False,
        ),
        retrieved_visible_chunks={str(cid): chunk},
        can_view_hr_only=False,
    )
    assert ok1 is False and err1 and err1.startswith(VerificationErrorCode.CITATION_NOT_RETRIEVED)

    ok2, _, err2 = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="Stipend is PKR 12,000.",
            citations=[cit.model_copy(update={"document_id": uuid.uuid4()})],
            abstained=False,
        ),
        retrieved_visible_chunks={str(cid): chunk},
        can_view_hr_only=False,
    )
    assert ok2 is False and err2 and err2.startswith(VerificationErrorCode.DOCUMENT_MISMATCH)

    ok3, _, err3 = verify_policy_brain_answer(
        draft=PolicyBrainAnswer(
            answer="Stipend is PKR 12,000.",
            citations=[cit],
            abstained=False,
        ),
        retrieved_visible_chunks={str(cid): {**chunk, "visibility": "hr_only"}},
        can_view_hr_only=False,
    )
    assert ok3 is False and err3 and err3.startswith(VerificationErrorCode.VISIBILITY_VIOLATION)
