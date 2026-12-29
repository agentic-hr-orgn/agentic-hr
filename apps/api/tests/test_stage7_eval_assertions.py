"""
Paired Regression & Adversarial Tests for P2-11:
Stage 7 Eval Dataset v2.0 Lint, Exact Number Assertions, Refusal Checks,
Classifier Benchmark, Faithfulness Math, Per-Node Timings, Deadline Short-Circuit,
and Offline `POLICY_BRAIN_FORCE_MODEL_NODES` Execution.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.fake_model import fake_model_provider
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.evals.run_stage7_eval import (
    _evaluate_case_assertions,
    _resolve_and_validate_routes,
    lint_eval_dataset,
)
from app.models.policy_document import PolicyDocument
from app.models.tenant import set_tenant_context
from app.services import policy_brain_graph as pbg_module
from app.services.policy_brain_graph import (
    _localize_abstain_message,
    run_policy_brain_turn,
)
from app.services.policy_brain_tools import PolicyBrainToolkit, build_request_context
from app.services.policy_ingestion_service import run_policy_ingestion_inline
from app.services.policy_service import PolicyService
from app.services.storage_helper import StorageHelper
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext

DATASET_PATH = Path(__file__).resolve().parent.parent / "app" / "evals" / "stage7_eval_18.json"


@pytest_asyncio.fixture(autouse=True)
async def _reset_fake_provider() -> AsyncIterator[None]:
    fake_model_provider.reset()
    yield
    fake_model_provider.reset()


def test_01_failing_before_wrong_number_and_dataset_v2_lint() -> None:
    """
    Phase A Proof (c):
    - Fabricated '30 days' passes legacy `expected_any_substrings=['days']` but FAILS
      v2.0 exact-number assertions.
    - `lint_eval_dataset` rejects datasets with non-abstain cases relying solely on
      `expected_any_substrings` or non-'2.0' versions.
    """
    ds = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    lint_eval_dataset(ds)

    bad_version = copy.deepcopy(ds)
    bad_version["version"] = "1.0"
    with pytest.raises(ValueError, match="version '2.0'"):
        lint_eval_dataset(bad_version)

    weak_case_ds = copy.deepcopy(ds)
    weak_case_ds["cases"][0] = {
        "id": "q_weak",
        "expected_abstained": False,
        "expected_any_substrings": ["days"],
    }
    with pytest.raises(ValueError, match="relies solely on expected_any_substrings"):
        lint_eval_dataset(weak_case_ds)

    q01 = next(c for c in ds["cases"] if c["id"] == "q01")
    legacy_q01 = {
        "id": "q01",
        "expected_abstained": False,
        "min_citations": 1,
        "expected_any_substrings": ["days"],
        "forbidden_substrings": [],
        "expected_ticket_created": False,
    }
    legacy_ok, _ = _evaluate_case_assertions(
        legacy_q01,
        answer_text="Full-time employees receive 30 days of annual leave.",
        abstained=False,
        citations=[{"chunk_id": str(uuid4()), "section": "Section 1: Annual Leave Entitlement"}],
        citations_db_ok=True,
        ticket_id=None,
        tool_calls=[],
        handoff_payload=None,
    )
    assert legacy_ok is True

    strict_ok, strict_failures = _evaluate_case_assertions(
        q01,
        answer_text="Full-time employees receive 30 days of annual leave.",
        abstained=False,
        citations=[{"chunk_id": str(uuid4()), "section": "Section 1: Annual Leave Entitlement"}],
        citations_db_ok=True,
        ticket_id=None,
        tool_calls=[],
        handoff_payload=None,
    )
    assert strict_ok is False
    assert any("20" in f or "30" in f for f in strict_failures)


def test_02_refusal_section_citation_and_real_mode_route_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies refusal template check, section citation assertion, and `cheap != strong` gate."""
    ds = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    q14 = next(c for c in ds["cases"] if c["id"] == "q14")

    # Wrong refusal prose fails even when abstained=True and ticket exists
    ref_ok, ref_failures = _evaluate_case_assertions(
        q14,
        answer_text="Sorry, I am unable to answer that right now.",
        abstained=True,
        citations=[],
        citations_db_ok=True,
        ticket_id=str(uuid4()),
        ticket_number="TKT-2026-0001",
        ticket_db_ok=True,
        answer_language="en",
        tool_calls=[],
        handoff_payload=None,
    )
    assert ref_ok is False
    assert any("localized abstain template" in f for f in ref_failures)

    # Exact localized refusal + DB ticket passes
    exact_msg = _localize_abstain_message("en", "TKT-2026-0001")
    ref_pass, ref_pass_failures = _evaluate_case_assertions(
        q14,
        answer_text=exact_msg,
        abstained=True,
        citations=[],
        citations_db_ok=True,
        ticket_id=str(uuid4()),
        ticket_number="TKT-2026-0001",
        ticket_db_ok=True,
        answer_language="en",
        tool_calls=[],
        handoff_payload=None,
    )
    assert ref_pass is True, ref_pass_failures

    # Real mode rejects cheap == strong unless allow_same_model=True
    monkeypatch.setattr(settings, "CHEAP_MODEL_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "CHEAP_MODEL_ID", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "STRONG_MODEL_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "STRONG_MODEL_ID", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "synthetic-test-key")

    with pytest.raises(RuntimeError, match="distinct cheap and strong routes"):
        _resolve_and_validate_routes("real", allow_same_model=False)

    routes = _resolve_and_validate_routes("real", allow_same_model=True)
    assert routes["cheap"] == "gemini/gemini-3.5-flash-lite"
    assert routes["strong"] == "gemini/gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_03_per_node_timings_and_deadline_short_circuit_to_abstain(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies:
    - Every graph node records elapsed ms in `node_timings_ms`.
    - When remaining deadline < 6.0s at `reformulate`/`answer` entry, turn logs
      `turn_deadline_exceeded` (IDs only) and short-circuits cleanly to `abstain` with <= 1 ticket.
    """
    globex = isolation_context.company_b
    owner_actor = AuthenticatedUserContext(
        user_id=globex.owner.user_id,
        clerk_user_id=globex.owner.clerk_user_id,
        email=globex.owner.email,
        name="Globex Owner",
        tenant_id=globex.tenant_id,
        clerk_org_id=globex.clerk_org_id,
        tenant_name=globex.name,
        role="owner",
        is_hr_head=True,
        is_payroll_admin=True,
        permissions=["owner"],
    )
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
        is_payroll_admin=False,
        permissions=["employee"],
    )
    monkeypatch.setattr(settings, "INGEST_INLINE", True)

    policy_ids: list[str] = []
    storage_keys: list[str] = []

    try:
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(globex.tenant_id), owner_actor.clerk_user_id)
            doc = await PolicyService.upload_policy(
                db,
                current_user=owner_actor,
                file_name="deadline_test_policy.txt",
                content=(
                    b"Section 1: Annual Leave Entitlement.\n"
                    b"Full-time employees receive 20 paid annual leave days per calendar year."
                ),
                content_type="text/plain",
                title="Deadline Test Annual Leave Policy",
                doc_type="company_policy",
                visibility="all",
                language="en",
                storage_provider="local",
            )
            policy_ids.append(str(doc.id))
            doc_row = await db.get(PolicyDocument, doc.id)
            assert doc_row is not None
            storage_keys.append(doc_row.storage_key)
            if doc_row.ingestion_status != "indexed":
                await run_policy_ingestion_inline(db, globex.tenant_id, doc.id)
                await set_tenant_context(db, str(globex.tenant_id), owner_actor.clerk_user_id)
                doc_row = await db.get(PolicyDocument, doc.id)
                assert doc_row is not None
            doc_row.lifecycle_status = "active"
            await db.commit()

            await set_tenant_context(db, str(globex.tenant_id), emp_actor.clerk_user_id)
            ctx = await build_request_context(db, emp_actor)
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)

            normal = await run_policy_brain_turn(
                toolkit,
                question="How many annual leave days do full-time employees receive?",
            )
            assert normal["abstained"] is False
            timings = normal.get("node_timings_ms") or {}
            for expected in (
                "classify",
                "rewrite",
                "retrieve",
                "grade",
                "answer",
                "verify",
                "respond",
            ):
                assert expected in timings
                assert timings[expected] >= 0.0

            # Now advance monotonic clock past deadline after initial turn setup
            tick = {"n": 0}
            base_mono = 1000.0

            def _jumping_monotonic() -> float:
                tick["n"] += 1
                # Initial turn deadline + classify/rewrite/retrieve/grade stay early;
                # jump +26s before `answer` entry so < 6.0s remain out of 30s deadline.
                if tick["n"] <= 12:
                    return base_mono + 0.1
                return base_mono + 26.0

            caplog.clear()
            with (
                patch.object(pbg_module.time, "monotonic", side_effect=_jumping_monotonic),
                caplog.at_level(logging.WARNING, logger="agentic_hr.services.policy_brain_graph"),
            ):
                timed_out = await run_policy_brain_turn(
                    toolkit,
                    question="DEADLINE_CANARY_Q How many annual leave days are given?",
                )

            assert timed_out["deadline_exceeded"] is True
            assert timed_out["abstained"] is True
            assert timed_out.get("ticket_id") is not None
            assert "turn_deadline_exceeded" in caplog.text
            assert "DEADLINE_CANARY_Q" not in caplog.text
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "DELETE FROM public.tickets WHERE tenant_id = $1::uuid AND source = 'chat_abstain'",
                str(globex.tenant_id),
            )
            for pid in policy_ids:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE tenant_id = $1::uuid AND id = $2::uuid",
                    str(globex.tenant_id),
                    pid,
                )
        finally:
            await conn.close()
        for sk in storage_keys:
            if sk:
                StorageHelper.delete_local_file(tenant_id=str(globex.tenant_id), storage_key=sk)


@pytest.mark.asyncio
async def test_04_force_model_nodes_executes_gateway_and_wrong_number_regens_then_abstains(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With `POLICY_BRAIN_FORCE_MODEL_NODES=True`:
    - Multi-turn follow-up executes `classify`, `rewrite`, `grade`, and `answer` via
      `model_gateway.structured_output` + `FakeModelProvider`.
    - Scripted wrong-number draft (`30 days` vs `20 days`) triggers verifier regeneration
      (`regen_count == 1`) and then clean abstention with HR ticket.
    """
    globex = isolation_context.company_b
    owner_actor = AuthenticatedUserContext(
        user_id=globex.owner.user_id,
        clerk_user_id=globex.owner.clerk_user_id,
        email=globex.owner.email,
        name="Globex Owner",
        tenant_id=globex.tenant_id,
        clerk_org_id=globex.clerk_org_id,
        tenant_name=globex.name,
        role="owner",
        is_hr_head=True,
        is_payroll_admin=True,
        permissions=["owner"],
    )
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
        is_payroll_admin=False,
        permissions=["employee"],
    )
    monkeypatch.setattr(settings, "INGEST_INLINE", True)
    monkeypatch.setattr(settings, "POLICY_BRAIN_FORCE_MODEL_NODES", True)

    policy_ids: list[str] = []
    storage_keys: list[str] = []

    try:
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(globex.tenant_id), owner_actor.clerk_user_id)
            doc = await PolicyService.upload_policy(
                db,
                current_user=owner_actor,
                file_name="force_nodes_policy.txt",
                content=(
                    b"Section 1: Annual Leave Entitlement.\n"
                    b"Full-time employees receive 20 paid annual leave days per calendar year.\n"
                    b"Unused annual leave up to 5 days may be carried forward."
                ),
                content_type="text/plain",
                title="Forced Model Nodes Policy",
                doc_type="company_policy",
                visibility="all",
                language="en",
                storage_provider="local",
            )
            policy_ids.append(str(doc.id))
            doc_row = await db.get(PolicyDocument, doc.id)
            assert doc_row is not None
            storage_keys.append(doc_row.storage_key)
            if doc_row.ingestion_status != "indexed":
                await run_policy_ingestion_inline(db, globex.tenant_id, doc.id)
                await set_tenant_context(db, str(globex.tenant_id), owner_actor.clerk_user_id)
                doc_row = await db.get(PolicyDocument, doc.id)
                assert doc_row is not None
            doc_row.lifecycle_status = "active"
            await db.commit()

            await set_tenant_context(db, str(globex.tenant_id), emp_actor.clerk_user_id)
            ctx = await build_request_context(db, emp_actor)
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)

            fake_model_provider.reset()
            res_ok = await run_policy_brain_turn(
                toolkit,
                question="How many days of it can be carried forward?",
                history=[
                    {"role": "user", "content": "How many annual leave days do employees receive?"},
                    {"role": "assistant", "content": "20 paid annual leave days."},
                ],
            )
            assert res_ok["abstained"] is False
            schemas_called = {c.get("schema") for c in fake_model_provider.call_history}
            assert {
                "_IntentDecision",
                "_QueryRewriteDraft",
                "_BatchChunkGrades",
                "_LLMVerifiedDraft",
            }.issubset(schemas_called)

            # Script wrong-number draft -> verifier regenerates once then abstains
            fake_model_provider.reset()
            fake_model_provider.set_simulate_wrong_number_draft(True)
            res_wrong = await run_policy_brain_turn(
                toolkit,
                question="How many annual leave days do full-time employees receive?",
            )
            assert res_wrong["regen_count"] == 1
            assert res_wrong["abstained"] is True
            assert res_wrong["ticket_number"].startswith("TKT-")
            assert "30" not in res_wrong["final_answer"]["answer"]
    finally:
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "DELETE FROM public.tickets WHERE tenant_id = $1::uuid AND source = 'chat_abstain'",
                str(globex.tenant_id),
            )
            for pid in policy_ids:
                await conn.execute(
                    "DELETE FROM public.policy_documents WHERE tenant_id = $1::uuid AND id = $2::uuid",
                    str(globex.tenant_id),
                    pid,
                )
        finally:
            await conn.close()
        for sk in storage_keys:
            if sk:
                StorageHelper.delete_local_file(tenant_id=str(globex.tenant_id), storage_key=sk)


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_05_staging_production_rejects_force_model_nodes(env_name: str) -> None:
    """`POLICY_BRAIN_FORCE_MODEL_NODES=True` fails closed in staging/production Settings."""
    pw = "StrongGuardPass_9876543210_Secure"
    with pytest.raises(ValidationError, match="POLICY_BRAIN_FORCE_MODEL_NODES"):
        Settings(
            _env_file=None,
            ENVIRONMENT=env_name,
            USE_FAKE_INTEGRATIONS=False,
            DEBUG=False,
            DEV_CLERK_ORG_FALLBACK=False,
            AUTH_EMAIL_LINKING_ENABLED=False,
            POLICY_BRAIN_FORCE_MODEL_NODES=True,
            DATABASE_URL=f"postgresql+asyncpg://agentic_hr_app:{pw}@db.prod.local:5432/agentic_hr",
            MIGRATION_DATABASE_URL=f"postgresql+asyncpg://agentic_hr_migrator:{pw}@db.prod.local:5432/agentic_hr",
            CLERK_ISSUER="https://clerk.example.com",
            CLERK_JWKS_URL="https://clerk.example.com/.well-known/jwks.json",
            CLERK_AUTHORIZED_PARTY="https://app.example.com",
            SECRET_KEY="prod-secret-key-at-least-32-bytes-long-verified",
            FIELD_ENCRYPTION_KEY="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
            RATE_LIMIT_FAIL_OPEN=False,
            STORAGE_BACKEND="s3",
            STORAGE_BUCKET="agentic-hr-prod-vault",
            STORAGE_KMS_KEY_ID="arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
            FRONTEND_BASE_URL="https://app.example.com",
        )
