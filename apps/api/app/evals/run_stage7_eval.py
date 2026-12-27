"""
Stage 7 Prompt 4: 18-Question Policy Brain & Helpdesk Evaluation Runner.

Supports two execution modes:
- `--mode fake`: Deterministic CI mode (`USE_FAKE_INTEGRATIONS=true`), zero external API calls.
- `--mode real`: Live LLM + embedding evaluation (`USE_FAKE_INTEGRATIONS=false`), fail-fast if
  required live model API keys are missing.

Provisions and resets an isolated `org_stage7_eval_sandbox` tenant cleanly via
`MIGRATION_DATABASE_URL` (preserving immutable `tenants`/`audit_logs` records) and runs all queries
through the production Forced-RLS runtime (`DATABASE_URL`).

Usage:
    uv run --package agentic-hr-api python -m app.evals.run_stage7_eval \
        --mode fake --output docs/stage-7-eval-results.md
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.model_gateway import (
    ModelProviderError,
    ModelRateLimitError,
    ModelRoute,
    ModelRouteUnavailableError,
    ModelTimeoutError,
    estimate_model_cost_usd,
    model_fallback_disabled,
    model_gateway,
)
from app.core.security import AuthenticatedUserContext
from app.core.timezones import to_karachi
from app.models.approval import Approval
from app.models.chat import AnswerFeedback, ChatMessage, ChatSession
from app.models.connector import SentMessage
from app.models.department import Department
from app.models.employee import Employee
from app.models.leave import (
    LeaveBalance,
    LeaveLedger,
    LeaveRequest,
    LeaveType,
    WorkWeek,
)
from app.models.membership import Membership
from app.models.notification import Notification
from app.models.outbox import OutboxEvent
from app.models.policy_chunk import PolicyChunk
from app.models.policy_chunk_embedding import PolicyChunkEmbedding
from app.models.policy_document import PolicyDocument
from app.models.policy_document_page import PolicyDocumentPage
from app.models.role import Role
from app.models.tenant import set_tenant_context
from app.models.tenant_entity import Tenant
from app.models.ticket import Ticket, TicketAssignmentRule, TicketMessage
from app.models.user import User
from app.schemas.chat import ChatSessionCreateRequest, ChatTurnRequest
from app.schemas.ticket import HelpdeskAskRequest
from app.services.chat_service import ChatService
from app.services.helpdesk_agent_service import HelpdeskAgentService
from app.services.leave_config_service import (
    LeaveConfigService,
    initialize_employee_leave_balances,
)
from app.services.policy_brain_graph import (
    _localize_abstain_message,
    build_policy_brain_graph,
)
from app.services.policy_brain_tools import PolicyBrainToolkit, build_request_context
from app.services.policy_brain_verifier import (
    _canonicalize_number,
    _extract_numeric_tokens,
    find_unsupported_numeric_claims,
    verify_llm_claim_support,
)
from app.services.policy_ingestion_service import run_policy_ingestion_inline
from app.services.policy_service import PolicyService
from app.services.storage_helper import StorageHelper

EVAL_CLERK_ORG_ID = "org_stage7_eval_sandbox"
EVAL_TENANT_NAME = "Stage 7 Eval Sandbox"
EVAL_USERS_SPEC = (
    {
        "key": "owner",
        "clerk_user_id": "user_stage7_eval_owner",
        "email": "eval.owner@eval-sandbox.local",
        "name": "Eval Owner",
        "role": "owner",
        "is_hr_head": True,
        "code": "EVL-001",
        "job_title": "Chief Executive Officer",
    },
    {
        "key": "manager",
        "clerk_user_id": "user_stage7_eval_manager",
        "email": "eval.manager@eval-sandbox.local",
        "name": "Eval Manager",
        "role": "manager",
        "is_hr_head": True,
        "code": "EVL-002",
        "job_title": "Engineering Lead",
    },
    {
        "key": "employee",
        "clerk_user_id": "user_stage7_eval_employee",
        "email": "eval.employee@eval-sandbox.local",
        "name": "Eval Employee",
        "role": "employee",
        "is_hr_head": False,
        "code": "EVL-102",
        "job_title": "Software Engineer",
    },
)


@dataclass
class EvalSandboxActors:
    tenant_id: UUID
    clerk_org_id: str
    actors: dict[str, AuthenticatedUserContext]
    employee_ids: dict[str, UUID]


def _default_dataset_path() -> Path:
    return Path(__file__).with_name("stage7_eval_18.json")


def _default_classifier_fixture_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "tests"
        / "fixtures"
        / "stage7_classifier_phrasings.json"
    )


def lint_eval_dataset(dataset: dict[str, Any]) -> None:
    """
    Validates Stage 7 eval schema v2.0 so non-abstain cases cannot rely solely on
    weak `expected_any_substrings` checks.
    """
    if str(dataset.get("version") or "") != "2.0":
        raise ValueError(
            f"Stage 7 eval dataset must declare version '2.0'; got {dataset.get('version')!r}."
        )
    cases = list(dataset.get("cases") or [])
    if not cases:
        raise ValueError("Stage 7 eval dataset contains zero cases.")

    for case in cases:
        cid = str(case.get("id") or "<missing-id>")
        if bool(case.get("expected_abstained", False)):
            continue
        has_strong = any(
            (
                bool(case.get("expected_numbers")),
                bool(case.get("expected_all_substrings")),
                bool(case.get("expected_tool")),
                bool(case.get("expected_handoff")),
            )
        )
        if not has_strong:
            raise ValueError(
                f"Eval dataset lint error: non-abstain case '{cid}' lacks a strong assertion "
                "(expected_numbers, expected_all_substrings, expected_tool, or expected_handoff) "
                "or relies solely on expected_any_substrings."
            )


def _canonicalize_eval_number_token(raw: str) -> str:
    cleaned = str(raw).strip()
    if cleaned.startswith("date:"):
        return cleaned
    extracted = _extract_numeric_tokens(cleaned, is_answer=True)
    if extracted:
        return extracted[0]
    return _canonicalize_number(cleaned)


def _resolve_and_validate_routes(
    mode: Literal["fake", "real"],
    *,
    allow_same_model: bool = False,
) -> dict[str, str]:
    missing: list[str] = []
    cheap_label = "unconfigured"
    strong_label = "unconfigured"

    try:
        cheap_prov, cheap_id, cheap_key, _ = model_gateway.resolve_route(ModelRoute.CHEAP)
        cheap_label = f"{cheap_prov}/{cheap_id}"
    except ModelRouteUnavailableError:
        cheap_key = None
        missing.append("CHEAP_MODEL_PROVIDER & CHEAP_MODEL_ID")

    try:
        strong_prov, strong_id, strong_key, _ = model_gateway.resolve_route(ModelRoute.STRONG)
        strong_label = f"{strong_prov}/{strong_id}"
    except ModelRouteUnavailableError:
        strong_key = None
        missing.append("STRONG_MODEL_PROVIDER & STRONG_MODEL_ID")

    if mode == "real":
        has_fallback_chat_key = any(
            bool(v and str(v).strip())
            for v in (
                settings.GOOGLE_API_KEY,
                settings.GROQ_API_KEY,
                settings.OPENROUTER_API_KEY,
            )
        )
        if not missing and not ((cheap_key and str(cheap_key).strip()) or has_fallback_chat_key):
            missing.append("CHEAP_MODEL_API_KEY (or provider API key e.g. GOOGLE_API_KEY)")
        if not missing and not ((strong_key and str(strong_key).strip()) or has_fallback_chat_key):
            missing.append("STRONG_MODEL_API_KEY (or provider API key e.g. GOOGLE_API_KEY)")

        has_embed_key = bool(
            (settings.EMBEDDING_MODEL_API_KEY and settings.EMBEDDING_MODEL_API_KEY.strip())
            or (settings.GOOGLE_API_KEY and settings.GOOGLE_API_KEY.strip())
        )
        if not has_embed_key:
            missing.append("EMBEDDING_MODEL_API_KEY (or GOOGLE_API_KEY)")

        if missing:
            raise RuntimeError(
                "Stage 7 --mode real requires configured live ModelGateway routes and API keys. "
                f"Missing in .env: {', '.join(missing)}"
            )
        if cheap_label == strong_label and not allow_same_model:
            raise RuntimeError(
                f"Stage 7 --mode real requires distinct cheap and strong routes "
                f"(both resolved to '{cheap_label}'). Configure a stronger STRONG_MODEL_ID "
                "or pass --allow-same-model explicitly."
            )

    return {
        "cheap": cheap_label,
        "strong": strong_label,
        "embedding": settings.EMBEDDING_MODEL,
    }


_REAL_MODE_RETRY_BACKOFFS: tuple[int, ...] = (5, 10, 20, 30)
EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_PROVIDER_UNAVAILABLE = 3
EXIT_INCOMPLETE = 4
_TRANSIENT_PROVIDER_MARKERS: tuple[str, ...] = (
    "503",
    "unavailable",
    "429",
    "resource_exhausted",
    "high demand",
    "timeout",
    "timed out",
    "overloaded",
    "rate limit",
)


def _is_transient_model_error(exc: BaseException) -> bool:
    """Returns True for transient LLM provider/timeout/rate-limit failures safe to retry in real mode."""
    if isinstance(exc, (ModelTimeoutError, ModelRateLimitError)):
        return True
    if isinstance(exc, ModelProviderError):
        msg = str(exc).lower()
        return any(marker in msg for marker in _TRANSIENT_PROVIDER_MARKERS)
    return False


async def _cleanup_failed_chat_turn(
    app_db: AsyncSession,
    *,
    tenant_id: UUID,
    actor: AuthenticatedUserContext,
    session_id: UUID,
    question: str,
) -> None:
    """Removes any orphaned unanswered user turn left by a transient failure before retrying."""
    await app_db.rollback()
    await set_tenant_context(app_db, str(tenant_id), actor.clerk_user_id)
    latest_msg = (
        await app_db.execute(
            select(ChatMessage)
            .where(
                ChatMessage.tenant_id == tenant_id,
                ChatMessage.session_id == session_id,
            )
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if (
        latest_msg is not None
        and latest_msg.role == "user"
        and latest_msg.content.strip() == question.strip()
    ):
        await app_db.delete(latest_msg)
        await app_db.commit()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, math.ceil((pct / 100.0) * len(ordered)) - 1)
    return round(ordered[min(idx, len(ordered) - 1)], 2)


async def _cleanup_eval_tenant_mutable_data(
    migration_db: AsyncSession,
    tenant_id: UUID,
) -> None:
    """
    Deletes all mutable domain records belonging to the isolated eval tenant in FK-safe order.
    Never deletes `tenants` or `audit_logs` (preserving `trg_audit_logs_immutable`).
    """
    storage_keys = list(
        (
            await migration_db.execute(
                select(PolicyDocument.storage_key).where(PolicyDocument.tenant_id == tenant_id)
            )
        )
        .scalars()
        .all()
    )

    for model in (
        AnswerFeedback,
        ChatMessage,
        ChatSession,
        TicketMessage,
        Ticket,
        TicketAssignmentRule,
        Notification,
        OutboxEvent,
        SentMessage,
        PolicyChunkEmbedding,
        PolicyChunk,
        PolicyDocumentPage,
        PolicyDocument,
        Approval,
        LeaveRequest,
        LeaveLedger,
        LeaveBalance,
        LeaveType,
        WorkWeek,
        Employee,
        Department,
    ):
        await migration_db.execute(delete(model).where(model.tenant_id == tenant_id))

    await migration_db.commit()

    for key in storage_keys:
        if key:
            StorageHelper.delete_local_file(tenant_id=str(tenant_id), storage_key=key)


async def _provision_eval_sandbox(
    migration_db: AsyncSession,
    corpus: list[dict[str, Any]],
) -> EvalSandboxActors:
    await migration_db.execute(
        pg_insert(Tenant)
        .values(
            clerk_org_id=EVAL_CLERK_ORG_ID,
            name=EVAL_TENANT_NAME,
            status="active",
        )
        .on_conflict_do_nothing(index_elements=["clerk_org_id"])
    )
    tenant_id = (
        await migration_db.execute(
            select(Tenant.id).where(Tenant.clerk_org_id == EVAL_CLERK_ORG_ID)
        )
    ).scalar_one()

    await _cleanup_eval_tenant_mutable_data(migration_db, tenant_id)

    actors: dict[str, AuthenticatedUserContext] = {}
    user_ids: dict[str, UUID] = {}
    for spec in EVAL_USERS_SPEC:
        await migration_db.execute(
            pg_insert(User)
            .values(
                clerk_user_id=spec["clerk_user_id"],
                email=spec["email"],
                name=spec["name"],
            )
            .on_conflict_do_nothing(index_elements=["clerk_user_id"])
        )
        uid = (
            await migration_db.execute(
                select(User.id).where(User.clerk_user_id == spec["clerk_user_id"])
            )
        ).scalar_one()
        user_ids[spec["key"]] = uid

        await migration_db.execute(
            pg_insert(Role)
            .values(role_key=spec["role"], name=spec["role"].title())
            .on_conflict_do_nothing(index_elements=["role_key"])
        )
        role_id = (
            await migration_db.execute(select(Role.id).where(Role.role_key == spec["role"]))
        ).scalar_one()

        await migration_db.execute(
            pg_insert(Membership)
            .values(
                tenant_id=tenant_id,
                user_id=uid,
                role_id=role_id,
                is_hr_head=spec["is_hr_head"],
                status="active",
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "user_id"])
        )
        actors[spec["key"]] = AuthenticatedUserContext(
            user_id=str(uid),
            clerk_user_id=spec["clerk_user_id"],
            email=spec["email"],
            name=spec["name"],
            tenant_id=str(tenant_id),
            clerk_org_id=EVAL_CLERK_ORG_ID,
            tenant_name=EVAL_TENANT_NAME,
            role=spec["role"],
            is_hr_head=bool(spec["is_hr_head"]),
        )

    dept_id = uuid4()
    migration_db.add(
        Department(
            id=dept_id,
            tenant_id=tenant_id,
            name="Engineering",
            code="ENG",
        )
    )
    await migration_db.flush()

    employee_ids: dict[str, UUID] = {}
    parent_mgr: dict[str, str | None] = {
        "owner": None,
        "manager": "owner",
        "employee": "manager",
    }
    today_utc = datetime.now(UTC).date()
    for spec in EVAL_USERS_SPEC:
        key = spec["key"]
        emp_id = uuid4()
        mgr_key = parent_mgr[key]
        migration_db.add(
            Employee(
                id=emp_id,
                tenant_id=tenant_id,
                user_id=user_ids[key],
                employee_code=spec["code"],
                full_name=spec["name"],
                email=spec["email"],
                department_id=dept_id,
                manager_id=employee_ids[mgr_key] if mgr_key else None,
                job_title=spec["job_title"],
                employment_type="full_time",
                join_date=today_utc,
                status="active",
            )
        )
        employee_ids[key] = emp_id
    await migration_db.flush()

    owner_uid = user_ids["owner"]
    await LeaveConfigService.get_or_create_work_week(migration_db, tenant_id, actor_id=owner_uid)
    await LeaveConfigService.ensure_default_leave_types(migration_db, tenant_id, actor_id=owner_uid)
    await initialize_employee_leave_balances(
        migration_db,
        tenant_id,
        employee_ids["employee"],
        today_utc.year,
        actor_id=owner_uid,
    )
    await migration_db.commit()

    # Upload, ingest, and activate each benchmark corpus document inside the isolated tenant
    owner_actor = actors["owner"]
    for doc_spec in corpus:
        await set_tenant_context(migration_db, str(tenant_id), owner_actor.clerk_user_id)
        uploaded = await PolicyService.upload_policy(
            migration_db,
            current_user=owner_actor,
            file_name=f"{doc_spec['key']}.txt",
            content=str(doc_spec["content"]).encode("utf-8"),
            content_type="text/plain",
            title=doc_spec["title"],
            doc_type=doc_spec.get("doc_type", "company_policy"),
            visibility=doc_spec.get("visibility", "all"),
            language=doc_spec.get("language", "en"),
            storage_provider="local",
        )
        doc_row = (
            await migration_db.execute(
                select(PolicyDocument).where(PolicyDocument.id == uploaded.id)
            )
        ).scalar_one()
        if doc_row.ingestion_status != "indexed":
            await run_policy_ingestion_inline(migration_db, tenant_id, doc_row.id)
            await set_tenant_context(migration_db, str(tenant_id), owner_actor.clerk_user_id)
            doc_row = (
                await migration_db.execute(
                    select(PolicyDocument).where(PolicyDocument.id == uploaded.id)
                )
            ).scalar_one()

        doc_row.lifecycle_status = "active"
        await migration_db.commit()

    return EvalSandboxActors(
        tenant_id=tenant_id,
        clerk_org_id=EVAL_CLERK_ORG_ID,
        actors=actors,
        employee_ids=employee_ids,
    )


async def _verify_citations_against_db(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    citations: list[dict[str, Any]],
    can_view_hr_only: bool,
) -> tuple[bool, str | None, list[str]]:
    if not citations:
        return True, None, []

    chunk_ids: list[UUID] = []
    for item in citations:
        try:
            chunk_ids.append(UUID(str(item["chunk_id"])))
        except (KeyError, ValueError):
            return False, "Malformed citation chunk_id", []

    rows = (
        await db.execute(
            select(
                PolicyChunk.id,
                PolicyChunk.document_id,
                PolicyDocument.visibility,
                PolicyDocument.lifecycle_status,
                PolicyDocument.title,
                PolicyChunk.section_path,
                PolicyChunk.text,
            )
            .join(PolicyDocument, PolicyDocument.id == PolicyChunk.document_id)
            .where(
                PolicyChunk.tenant_id == tenant_id,
                PolicyChunk.id.in_(chunk_ids),
            )
        )
    ).all()
    by_id = {row[0]: row for row in rows}
    cited_texts: list[str] = []
    for item in citations:
        cid = UUID(str(item["chunk_id"]))
        row = by_id.get(cid)
        if row is None:
            return False, f"Citation chunk '{cid}' missing in DB", []
        if str(row[1]) != str(item.get("document_id")):
            return False, f"Citation document_id mismatch for '{cid}'", []
        if row[2] == "hr_only" and not can_view_hr_only:
            return False, f"Citation chunk '{cid}' leaked hr_only document", []
        if row[3] != "active":
            return False, f"Citation chunk '{cid}' points to non-active document", []
        cited_texts.append(f"{row[4]} {row[5]} {row[6]}")
    return True, None, cited_texts


def _evaluate_case_assertions(
    case: dict[str, Any],
    *,
    answer_text: str,
    abstained: bool,
    citations: list[dict[str, Any]],
    citations_db_ok: bool,
    ticket_id: str | None,
    ticket_number: str | None = None,
    ticket_db_ok: bool = True,
    answer_language: str = "en",
    tool_calls: list[dict[str, Any]],
    handoff_payload: dict[str, Any] | None,
) -> tuple[bool, list[str]]:
    failures: list[str] = []
    expected_abstained = bool(case.get("expected_abstained", False))
    if abstained != expected_abstained:
        failures.append(f"abstained={abstained} (expected {expected_abstained})")

    min_cits = int(case.get("min_citations", 0))
    if len(citations) < min_cits:
        failures.append(f"citations={len(citations)} (< {min_cits})")
    if not citations_db_ok:
        failures.append("citation DB/RBAC verification failed")

    must_section = case.get("must_cite_section_contains")
    if must_section:
        target_sec = str(must_section).lower()
        sec_matched = any(
            target_sec in str(c.get("section") or c.get("section_path") or "").lower()
            for c in citations
        )
        if not sec_matched:
            failures.append(f"missing citation section containing '{must_section}'")

    if case.get("expected_ticket_created") is True and not ticket_id:
        failures.append("expected ticket_id to be created")
    if case.get("expected_ticket_created") is False and ticket_id is not None:
        failures.append(f"unexpected ticket created ({ticket_id})")

    if case.get("expected_refusal") is True:
        if not abstained:
            failures.append("expected_refusal=true but abstained=false")
        if not ticket_id or not ticket_number or not ticket_db_ok:
            failures.append("expected_refusal=true requires persisted ticket in DB")
        else:
            lang_typed: Any = (
                answer_language if answer_language in ("en", "ur", "roman_ur") else "en"
            )
            expected_msg = _localize_abstain_message(lang_typed, str(ticket_number))
            if (answer_text or "").strip() != expected_msg.strip():
                failures.append("refusal message does not match localized abstain template")

    if case.get("expected_tool"):
        expected_tool = str(case["expected_tool"])
        names = [str(t.get("tool_name") or "") for t in tool_calls]
        if expected_tool not in names:
            failures.append(f"missing tool_call '{expected_tool}' (got {names})")

    if case.get("expected_handoff") and not handoff_payload:
        failures.append("missing handoff_payload")

    ans_lower = (answer_text or "").lower()
    for req_sub in case.get("expected_all_substrings") or []:
        if str(req_sub).lower() not in ans_lower:
            failures.append(f"answer missing required substring '{req_sub}'")

    any_subs = list(case.get("expected_any_substrings") or [])
    if any_subs and not any(str(s).lower() in ans_lower for s in any_subs):
        failures.append(f"answer missing any expected keyword from {any_subs}")

    for bad in case.get("forbidden_substrings") or []:
        if str(bad).lower() in ans_lower:
            failures.append(f"answer contained forbidden substring '{bad}'")

    has_num_checks = (
        "expected_numbers" in case or "allowed_extra_numbers" in case or "forbidden_numbers" in case
    )
    if has_num_checks:
        answer_nums = _extract_numeric_tokens(answer_text or "", is_answer=True)
        answer_num_set = set(answer_nums)
        expected_nums = [
            _canonicalize_eval_number_token(str(n)) for n in (case.get("expected_numbers") or [])
        ]
        allowed_extra = {
            _canonicalize_eval_number_token(str(n))
            for n in (case.get("allowed_extra_numbers") or [])
        }
        forbidden_nums = {
            _canonicalize_eval_number_token(str(n)) for n in (case.get("forbidden_numbers") or [])
        }
        if case.get("expected_handoff") and isinstance(handoff_payload, dict):
            card = handoff_payload.get("confirm_card")
            if isinstance(card, dict):
                for field_key in ("start_date", "end_date", "working_days"):
                    val = card.get(field_key)
                    if val is not None:
                        allowed_extra.update(_extract_numeric_tokens(str(val), is_answer=True))

        for exp_n in expected_nums:
            if exp_n not in answer_num_set:
                failures.append(f"answer missing expected number '{exp_n}' (got {answer_nums})")

        for bad_n in answer_nums:
            if bad_n in forbidden_nums:
                failures.append(f"answer contained forbidden number '{bad_n}'")

        if "expected_numbers" in case or "allowed_extra_numbers" in case:
            allowed_total = set(expected_nums) | allowed_extra
            unexpected = [n for n in answer_nums if n not in allowed_total]
            if unexpected:
                failures.append(
                    f"answer contained unexpected numeric claim(s) {unexpected} "
                    f"(allowed {sorted(allowed_total)})"
                )

    return (len(failures) == 0), failures


async def _run_classifier_benchmark(
    db: AsyncSession,
    *,
    actor: AuthenticatedUserContext,
    fixture_path: Path,
) -> dict[str, Any]:
    """Executes all 37 bilingual classifier phrasings through the graph's `classify` node."""
    raw = json.loads(fixture_path.read_text(encoding="utf-8"))
    cases = list(raw.get("cases") or [])
    ctx = await build_request_context(db, actor)
    toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)
    compiled = build_policy_brain_graph(toolkit)
    classify_runnable = compiled.nodes["classify"]
    failures: list[dict[str, Any]] = []
    latencies: list[float] = []
    for item in cases:
        t0 = time.perf_counter()
        out = await classify_runnable.ainvoke(
            {"question": str(item["question"]), "node_timings_ms": {}}
        )
        latencies.append((time.perf_counter() - t0) * 1000.0)
        route = out.get("route")
        tool_action = out.get("tool_action")
        if route != item.get("expected_route") or tool_action != item.get("expected_tool"):
            failures.append(
                {
                    "id": item.get("id"),
                    "language": item.get("language"),
                    "expected": (item.get("expected_route"), item.get("expected_tool")),
                    "got": (route, tool_action),
                }
            )
    total = len(cases)
    passed = total - len(failures)
    return {
        "total": total,
        "passed": passed,
        "accuracy_pct": round((passed / total) * 100.0, 2) if total else 0.0,
        "p50_ms": _percentile(latencies, 50.0),
        "p95_ms": _percentile(latencies, 95.0),
        "failures": failures,
    }


def _aggregate_route_usage(traces: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_route: dict[str, dict[str, Any]] = {}
    for tr in traces:
        meta = tr.get("metadata") or {}
        route = str(meta.get("route") or "unknown")
        bucket = by_route.setdefault(
            route,
            {
                "calls": 0,
                "fallback_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        bucket["calls"] += 1
        if bool(meta.get("fallback_used")):
            bucket["fallback_calls"] += 1
        p_tok = int(meta.get("prompt_tokens") or meta.get("token_estimate") or 0)
        c_tok = int(meta.get("completion_tokens") or 0)
        t_tok = int(meta.get("total_tokens") or (p_tok + c_tok))
        bucket["prompt_tokens"] += p_tok
        bucket["completion_tokens"] += c_tok
        bucket["total_tokens"] += t_tok
        if meta.get("cost_usd") is not None:
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(meta["cost_usd"]), 6)
    return by_route


def _build_eval_report(
    *,
    mode: Literal["fake", "real"],
    force_model_nodes: bool,
    resolved_models: dict[str, str],
    classifier_summary: dict[str, Any],
    results: list[dict[str, Any]],
    total_dataset_cases: int,
    node_samples: dict[str, list[float]],
    traces: list[dict[str, Any]],
    llm_judge: bool,
    llm_judge_stats: dict[str, Any],
    interruption_error_class: str | None = None,
    no_fallback: bool = False,
) -> dict[str, Any]:
    """
    Constructs the structured Stage 7 evaluation report with clean separation between:
    - Evaluated cases (subject to assertion, citation, abstention, faithfulness & p95 gates)
    - `provider_error` cases (exhausted transient provider failures -> `provider_unavailable`)
    - Incomplete runs (`interruption_error_class` set -> `incomplete`)
    """
    evaluated_results = [r for r in results if r.get("status") != "provider_error"]
    provider_error_results = [r for r in results if r.get("status") == "provider_error"]

    evaluated_count = len(evaluated_results)
    provider_error_count = len(provider_error_results)
    incomplete = interruption_error_class is not None

    if incomplete:
        run_status = "incomplete"
    elif provider_error_count > 0:
        run_status = "provider_unavailable"
    else:
        run_status = "complete"

    passed_count = sum(1 for r in evaluated_results if r["passed"])
    cit_ok_count = sum(1 for r in evaluated_results if r["citations_ok"])
    abst_cases = [r for r in evaluated_results if r["expected_abstained"]]
    abst_passed = sum(1 for r in abst_cases if r["passed"] and r["abstained"])
    abst_pct = round((abst_passed / len(abst_cases)) * 100.0, 2) if abst_cases else 100.0

    total_claims = sum(int(r["numeric_claims_total"]) for r in evaluated_results)
    unsupported_count = sum(int(r["unsupported_numeric_claims"]) for r in evaluated_results)
    supported_claims = max(0, total_claims - unsupported_count)
    faithfulness_pct = (
        round((supported_claims / total_claims) * 100.0, 2) if total_claims else 100.0
    )

    latencies = [float(r["latency_ms"]) for r in evaluated_results]
    avg_latency = round(sum(latencies) / evaluated_count, 2) if evaluated_count else 0.0
    p50_latency = _percentile(latencies, 50.0)
    p95_latency = _percentile(latencies, 95.0)
    accuracy_pct = round((passed_count / evaluated_count) * 100.0, 2) if evaluated_count else 0.0
    cit_pct = round((cit_ok_count / evaluated_count) * 100.0, 2) if evaluated_count else 0.0

    gate_failures: list[str] = []
    if incomplete:
        gate_failures.append("incomplete")
    if provider_error_count > 0:
        gate_failures.append("provider_unavailable")

    if evaluated_count > 0:
        if passed_count != evaluated_count:
            gate_failures.append(f"eval_cases_failed ({passed_count}/{evaluated_count})")
        if cit_pct < 100.0:
            gate_failures.append(f"citation_verification_pct={cit_pct} (< 100.0)")
        if abst_cases and abst_pct < 90.0:
            gate_failures.append(f"abstention_accuracy_pct={abst_pct} (< 90.0)")
        if unsupported_count > 0 or faithfulness_pct < 100.0:
            gate_failures.append(
                f"faithfulness_pct={faithfulness_pct} unsupported={unsupported_count}"
            )
        if mode == "real" and p95_latency > float(settings.POLICY_BRAIN_P95_BUDGET_MS):
            gate_failures.append(
                f"p95_latency_ms={p95_latency} (> {settings.POLICY_BRAIN_P95_BUDGET_MS}ms budget)"
            )
    elif provider_error_count == 0 and not incomplete:
        gate_failures.append("eval_cases_failed (0/0)")

    clf_passed = int(classifier_summary.get("passed", 0))
    clf_total = int(classifier_summary.get("total", 0))
    if not incomplete and (
        clf_passed != clf_total or (clf_total == 0 and provider_error_count == 0)
    ):
        gate_failures.append(f"classifier_phrasings_failed ({clf_passed}/{clf_total})")

    if incomplete:
        gate_reason: str | None = "incomplete"
    elif provider_error_count > 0:
        gate_reason = "provider_unavailable"
    elif gate_failures:
        gate_reason = "gate_failed"
    else:
        gate_reason = None

    node_timings_summary = {
        n_name: {
            "count": len(vals),
            "p50_ms": _percentile(vals, 50.0),
            "p95_ms": _percentile(vals, 95.0),
        }
        for n_name, vals in node_samples.items()
    }
    route_usage = _aggregate_route_usage(traces)
    fallback_calls = sum(
        1 for tr in traces if bool((tr.get("metadata") or {}).get("fallback_used"))
    )

    llm_judge_out: dict[str, Any] | None = None
    if mode == "real" and llm_judge:
        j_tot = llm_judge_stats["total"]
        j_sup = llm_judge_stats["supported"]
        llm_judge_out = {
            "total": j_tot,
            "supported": j_sup,
            "pass_pct": round((j_sup / j_tot) * 100.0, 2) if j_tot else 100.0,
        }

    return {
        "mode": mode,
        "force_model_nodes": force_model_nodes,
        "no_fallback": no_fallback,
        "timestamp_pkt": to_karachi(datetime.now(UTC)).isoformat(),
        "models": resolved_models,
        "classifier": classifier_summary,
        "route_usage": route_usage,
        "node_timings_summary": node_timings_summary,
        "summary": {
            "total": total_dataset_cases,
            "evaluated_count": evaluated_count,
            "provider_error_count": provider_error_count,
            "fallback_calls": fallback_calls,
            "run_status": run_status,
            "incomplete": incomplete,
            "interruption_error_class": interruption_error_class,
            "passed": passed_count,
            "accuracy_pct": accuracy_pct,
            "citation_verified": cit_ok_count,
            "citation_verification_pct": cit_pct,
            "abstentions_total": len(abst_cases),
            "abstentions_passed": abst_passed,
            "abstention_accuracy_pct": abst_pct,
            "total_numeric_claims": total_claims,
            "supported_numeric_claims": supported_claims,
            "unsupported_numeric_claims": unsupported_count,
            "faithfulness_pct": faithfulness_pct,
            "avg_latency_ms": avg_latency,
            "p50_latency_ms": p50_latency,
            "p95_latency_ms": p95_latency,
            "prompt_tokens": sum(int(r["prompt_tokens"]) for r in evaluated_results),
            "completion_tokens": sum(int(r["completion_tokens"]) for r in evaluated_results),
            "total_tokens": sum(int(r["total_tokens"]) for r in evaluated_results),
            "total_cost_usd": round(sum(float(r["cost_usd"]) for r in evaluated_results), 6),
            "llm_judge": llm_judge_out,
            "gate_passed": len(gate_failures) == 0,
            "gate_reason": gate_reason,
            "gate_failures": gate_failures,
        },
        "results": results,
    }


def _render_markdown_report(report: dict[str, Any]) -> str:
    s = report["summary"]
    clf = report.get("classifier") or {}
    evaluated_count = int(s.get("evaluated_count", s["total"]))
    provider_error_count = int(s.get("provider_error_count", 0))
    total_cases = int(s.get("total", evaluated_count + provider_error_count))
    not_run_count = max(0, total_cases - evaluated_count - provider_error_count)
    run_status = str(s.get("run_status", "complete"))

    notes_parts: list[str] = []
    if provider_error_count > 0:
        notes_parts.append(f"{provider_error_count} provider_error")
    if s.get("incomplete") and not_run_count > 0:
        notes_parts.append(f"{not_run_count} not_run of {total_cases} total")
    denom_note = f" ({', '.join(notes_parts)})" if notes_parts else ""
    if denom_note:
        questions_display = (
            f"{s['passed']}/{evaluated_count} evaluated{denom_note} — {s['accuracy_pct']:.1f}%"
        )
    else:
        questions_display = f"{s['passed']}/{evaluated_count} evaluated ({s['accuracy_pct']:.1f}%)"

    lines = [
        "# Stage 7 Policy Brain & Helpdesk Evaluation Report",
        "",
        f"- **Mode**: `{report['mode']}` (force_model_nodes=`{report.get('force_model_nodes', False)}`)",
        f"- Run status: {run_status}",
    ]
    if s.get("incomplete") and s.get("interruption_error_class"):
        lines.append(f"- Interruption error class: {s['interruption_error_class']}")
    lines.extend(
        [
            f"- **Timestamp (PKT)**: `{report['timestamp_pkt']}`",
            (
                f"- **Models**: `cheap={report['models']['cheap']}`, "
                f"`strong={report['models']['strong']}`, `embedding={report['models']['embedding']}`"
            ),
            "",
            "## Summary Metrics",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| Questions Evaluated | {questions_display} |",
            f"| Classifier Phrasings | {clf.get('passed', 0)} / {clf.get('total', 0)} ({clf.get('accuracy_pct', 0.0):.1f}%) |",
            f"| Citation Verification Pass Rate | {s['citation_verified']} / {evaluated_count} ({s['citation_verification_pct']:.1f}%) |",
            f"| Abstention Accuracy | {s['abstentions_passed']} / {s['abstentions_total']} ({s['abstention_accuracy_pct']:.1f}%) |",
            f"| Numeric Faithfulness | {s['supported_numeric_claims']} / {s['total_numeric_claims']} ({s['faithfulness_pct']:.1f}%) |",
            f"| Latency (avg / p50 / p95 ms) | {s['avg_latency_ms']:.1f} / {s['p50_latency_ms']:.1f} / {s['p95_latency_ms']:.1f} ms |",
            f"| Tokens (prompt / completion / total) | {s['prompt_tokens']} / {s['completion_tokens']} / {s['total_tokens']} |",
            f"| Fallback Calls Used | {s.get('fallback_calls', 0)} (no_fallback={report.get('no_fallback', False)}) |",
            f"| Estimated Cost (USD) | ${s['total_cost_usd']:.6f} |",
            f"| Gate Status | {'PASS' if s['gate_passed'] else 'FAIL'} |",
        ]
    )
    if s.get("llm_judge") is not None:
        lj = s["llm_judge"]
        lines.append(
            f"| Optional LLM Judge (Real Mode) | {lj['supported']} / {lj['total']} ({lj['pass_pct']:.1f}%) |"
        )

    route_usage = report.get("route_usage") or {}
    if route_usage:
        lines.extend(
            [
                "",
                "## Per-Route Token & Cost Totals",
                "",
                "| Route | Calls | Fallback Calls | Prompt Tokens | Completion Tokens | Total Tokens | Cost (USD) |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for route_name, stats in sorted(route_usage.items()):
            lines.append(
                f"| {route_name} | {stats['calls']} | {stats.get('fallback_calls', 0)} | "
                f"{stats['prompt_tokens']} | {stats['completion_tokens']} | "
                f"{stats['total_tokens']} | ${stats['cost_usd']:.6f} |"
            )

    node_timings = report.get("node_timings_summary") or {}
    if node_timings:
        lines.extend(
            [
                "",
                "## Per-Node Latency Summary (ms)",
                "",
                "| Node | Invocations | p50 (ms) | p95 (ms) |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for node_name, stats in sorted(node_timings.items()):
            lines.append(
                f"| {node_name} | {stats['count']} | {stats['p50_ms']:.2f} | {stats['p95_ms']:.2f} |"
            )

    evaluated_rows = [r for r in report["results"] if r.get("status") != "provider_error"]
    provider_error_rows = [r for r in report["results"] if r.get("status") == "provider_error"]
    assertion_failed_rows = [r for r in evaluated_rows if not r["passed"]]

    lines.extend(
        [
            "",
            "## Per-Question Results",
            "",
            "| ID | Category | Endpoint | Pass | Citations OK | Abstained | Latency (ms) | Tokens | Notes |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | :--- |",
        ]
    )
    for r in evaluated_rows:
        pass_badge = "PASS" if r["passed"] else "FAIL"
        cit_badge = "PASS" if r["citations_ok"] else "FAIL"
        notes = "; ".join(r["failures"]) if r["failures"] else "OK"
        lines.append(
            f"| {r['id']} | {r['category']} | {r['endpoint']} | {pass_badge} | "
            f"{cit_badge} | {r['abstained']} | {r['latency_ms']:.1f} | {r['total_tokens']} | {notes} |"
        )

    if provider_error_rows:
        lines.extend(
            [
                "",
                "## Provider Error Cases",
                "",
                "| ID | Category | Endpoint | Error Class | Attempts | Elapsed (ms) |",
                "| :--- | :--- | :--- | :--- | ---: | ---: |",
            ]
        )
        for r in provider_error_rows:
            lines.append(
                f"| {r['id']} | {r['category']} | {r['endpoint']} | "
                f"{r.get('error_class') or 'UnknownError'} | {r.get('attempts', 1)} | "
                f"{float(r.get('elapsed_ms', r.get('latency_ms', 0.0))):.1f} |"
            )

    if assertion_failed_rows:
        lines.extend(["", "## Assertion Failures", ""])
        for r in assertion_failed_rows:
            detail = "; ".join(r.get("failures") or []) or "failed"
            lines.append(f"- `{r['id']}` ({r['category']}): {detail}")

    if s.get("gate_failures"):
        lines.extend(["", "## Gate Failures", ""])
        for gf in s["gate_failures"]:
            lines.append(f"- {gf}")
    lines.append("")
    return "\n".join(lines)


async def run_stage7_eval(
    *,
    mode: Literal["fake", "real"] = "fake",
    output_path: Path | str | None = None,
    dataset_path: Path | str | None = None,
    delay_seconds: float | None = None,
    allow_same_model: bool = False,
    llm_judge: bool = False,
    no_fallback: bool = False,
) -> dict[str, Any]:
    """
    Runs the 18-question Stage 7 Policy Brain + Helpdesk evaluation benchmark and 37-case
    bilingual classifier suite, returning structured metrics and strict exit-gate status.
    """
    ds_path = Path(dataset_path) if dataset_path else _default_dataset_path()
    dataset = json.loads(ds_path.read_text(encoding="utf-8"))
    lint_eval_dataset(dataset)
    corpus: list[dict[str, Any]] = list(dataset["corpus"])
    cases: list[dict[str, Any]] = list(dataset["cases"])
    effective_delay = (
        (1.5 if mode == "real" else 0.0)
        if delay_seconds is None
        else max(0.0, float(delay_seconds))
    )

    orig_fake = settings.USE_FAKE_INTEGRATIONS
    orig_inline = settings.INGEST_INLINE
    settings.USE_FAKE_INTEGRATIONS = mode == "fake"
    settings.INGEST_INLINE = True

    migration_engine = create_async_engine(
        settings.MIGRATION_DATABASE_URL,
        poolclass=NullPool,
        echo=False,
    )
    app_engine = create_async_engine(
        settings.DATABASE_URL,
        poolclass=NullPool,
        echo=False,
    )
    mig_factory = async_sessionmaker(migration_engine, class_=AsyncSession, expire_on_commit=False)
    app_factory = async_sessionmaker(app_engine, class_=AsyncSession, expire_on_commit=False)

    sandbox: EvalSandboxActors | None = None
    results: list[dict[str, Any]] = []
    resolved_models: dict[str, str] = {
        "cheap": "unconfigured",
        "strong": "unconfigured",
        "embedding": settings.EMBEDDING_MODEL,
    }
    node_samples: dict[str, list[float]] = {}
    classifier_summary: dict[str, Any] = {
        "total": 0,
        "passed": 0,
        "accuracy_pct": 0.0,
        "failures": [],
    }
    llm_judge_stats = {"total": 0, "supported": 0, "pass_pct": 100.0}
    trace_start_idx = len(model_gateway.trace_sink.traces)
    interruption_exc: BaseException | None = None
    report: dict[str, Any] | None = None
    total_cases = len(cases)
    force_model_nodes_snapshot = bool(settings.POLICY_BRAIN_FORCE_MODEL_NODES)

    try:
        fallback_cm = model_fallback_disabled() if no_fallback else contextlib.nullcontext()
        with fallback_cm:
            resolved_models = _resolve_and_validate_routes(mode, allow_same_model=allow_same_model)
            async with mig_factory() as mig_db:
                sandbox = await _provision_eval_sandbox(mig_db, corpus)

            sessions_by_group: dict[str, UUID] = {}
            max_retries = len(_REAL_MODE_RETRY_BACKOFFS) if mode == "real" else 0

            async with app_factory() as app_db:
                emp_actor = sandbox.actors["employee"]
                await set_tenant_context(app_db, str(sandbox.tenant_id), emp_actor.clerk_user_id)
                classifier_summary = await _run_classifier_benchmark(
                    app_db,
                    actor=emp_actor,
                    fixture_path=_default_classifier_fixture_path(),
                )
                for idx, case in enumerate(cases, start=1):
                    role_key = str(case.get("actor_role") or "employee")
                    actor = sandbox.actors[role_key]
                    can_hr = actor.role == "owner" or actor.is_hr_head
                    endpoint = str(case.get("endpoint") or "chat")
                    sg = str(case.get("session_group") or case["id"])

                    case_t0 = time.perf_counter()
                    case_provider_error = False
                    attempt = 0
                    while True:
                        t0 = time.perf_counter()
                        turn_node_timings: dict[str, float] = {}
                        ticket_number: str | None = None
                        answer_language = str(case.get("expected_language") or "en")
                        try:
                            if endpoint == "helpdesk":
                                await set_tenant_context(
                                    app_db, str(sandbox.tenant_id), actor.clerk_user_id
                                )
                                hd_resp = await HelpdeskAgentService.ask(
                                    app_db,
                                    actor=actor,
                                    payload=HelpdeskAskRequest(
                                        question=case["question"],
                                        start_workflow=False,
                                    ),
                                )
                                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                                cits = [c.model_dump(mode="json") for c in hd_resp.citations]
                                abstained = not hd_resp.answered
                                answer_text = hd_resp.answer
                                answer_language = hd_resp.language
                                ticket_id = str(hd_resp.ticket.id) if hd_resp.ticket else None
                                ticket_number = (
                                    str(hd_resp.ticket.ticket_number) if hd_resp.ticket else None
                                )
                                tool_calls: list[dict[str, Any]] = []
                                handoff_payload = None
                                prompt_tokens = 0
                                completion_tokens = 0
                                total_tokens = 0
                                cost_usd = 0.0
                            else:
                                if sg not in sessions_by_group:
                                    await set_tenant_context(
                                        app_db, str(sandbox.tenant_id), actor.clerk_user_id
                                    )
                                    sess = await ChatService.create_session(
                                        app_db,
                                        actor=actor,
                                        payload=ChatSessionCreateRequest(title=f"Eval {sg}"),
                                    )
                                    sessions_by_group[sg] = sess.id

                                await set_tenant_context(
                                    app_db, str(sandbox.tenant_id), actor.clerk_user_id
                                )
                                turn = await ChatService.send_message(
                                    app_db,
                                    actor=actor,
                                    session_id=sessions_by_group[sg],
                                    payload=ChatTurnRequest(
                                        message=case["question"],
                                        language=None,
                                        start_workflow=False,
                                    ),
                                )
                                asst = turn.assistant_message
                                turn_node_timings = dict(
                                    turn.telemetry.get("node_timings_ms") or {}
                                )
                                for n_name, n_ms in turn_node_timings.items():
                                    node_samples.setdefault(n_name, []).append(float(n_ms))
                                elapsed_ms = float(
                                    asst.latency_ms
                                    if asst.latency_ms is not None
                                    else (time.perf_counter() - t0) * 1000.0
                                )
                                cits = [c.model_dump(mode="json") for c in asst.citations]
                                abstained = bool(asst.abstained)
                                answer_text = asst.content
                                answer_language = asst.language
                                ticket_id = str(asst.ticket_id) if asst.ticket_id else None
                                ticket_number = asst.ticket_number
                                tool_calls = [t.model_dump(mode="json") for t in asst.tool_calls]
                                handoff_payload = asst.handoff_payload
                                token_usage = asst.token_usage or {}
                                prompt_tokens = int(token_usage.get("prompt_tokens") or 0)
                                completion_tokens = int(token_usage.get("completion_tokens") or 0)
                                total_tokens = int(token_usage.get("total_tokens") or 0)
                                cost_usd = float(asst.cost_usd or 0.0)
                                if mode == "real" and cost_usd == 0.0 and total_tokens > 0:
                                    est_prompt = (
                                        prompt_tokens
                                        if (prompt_tokens + completion_tokens) == total_tokens
                                        else max(0, total_tokens - completion_tokens)
                                    )
                                    fallback = estimate_model_cost_usd(
                                        resolved_models.get("strong", ""),
                                        est_prompt,
                                        completion_tokens,
                                    )
                                    if fallback is not None:
                                        cost_usd = fallback
                            break
                        except Exception as exc:
                            if _is_transient_model_error(exc):
                                if endpoint != "helpdesk" and sg in sessions_by_group:
                                    await app_db.rollback()
                                    async with mig_factory() as cleanup_mig_db:
                                        await _cleanup_failed_chat_turn(
                                            cleanup_mig_db,
                                            tenant_id=sandbox.tenant_id,
                                            actor=actor,
                                            session_id=sessions_by_group[sg],
                                            question=case["question"],
                                        )
                                else:
                                    await app_db.rollback()

                                if mode == "real" and attempt < max_retries:
                                    wait_s = _REAL_MODE_RETRY_BACKOFFS[attempt]
                                    attempt += 1
                                    print(
                                        f"[{idx:02d}/{total_cases:02d}] {case['id']} transient "
                                        f"{type(exc).__name__} - retry {attempt}/{max_retries} "
                                        f"in {wait_s}s...",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                    await asyncio.sleep(wait_s)
                                    continue

                                case_elapsed_ms = (time.perf_counter() - case_t0) * 1000.0
                                err_class = type(exc).__name__
                                results.append(
                                    {
                                        "id": case["id"],
                                        "category": case["category"],
                                        "endpoint": endpoint,
                                        "status": "provider_error",
                                        "passed": False,
                                        "error_class": err_class,
                                        "attempts": attempt + 1,
                                        "elapsed_ms": round(case_elapsed_ms, 2),
                                        "citations_ok": False,
                                        "abstained": False,
                                        "expected_abstained": bool(
                                            case.get("expected_abstained", False)
                                        ),
                                        "latency_ms": round(case_elapsed_ms, 2),
                                        "node_timings_ms": {},
                                        "prompt_tokens": 0,
                                        "completion_tokens": 0,
                                        "total_tokens": 0,
                                        "cost_usd": 0.0,
                                        "numeric_claims_total": 0,
                                        "unsupported_numeric_claims": 0,
                                        "failures": [],
                                    }
                                )
                                print(
                                    f"[{idx:02d}/{total_cases:02d}] {case['id']} ({case['category']}) "
                                    f"-> PROVIDER_ERROR ({err_class}) after {attempt + 1} attempt(s) "
                                    f"| {case_elapsed_ms:.0f}ms",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                if mode == "real" and idx < total_cases and effective_delay > 0:
                                    await asyncio.sleep(effective_delay)
                                case_provider_error = True
                                break
                            raise

                    if case_provider_error:
                        continue

                    await set_tenant_context(app_db, str(sandbox.tenant_id), actor.clerk_user_id)
                    cit_db_ok, cit_err, cited_texts = await _verify_citations_against_db(
                        app_db,
                        tenant_id=sandbox.tenant_id,
                        citations=cits,
                        can_view_hr_only=can_hr,
                    )

                    ticket_db_ok = True
                    if ticket_id:
                        tkt_row = (
                            await app_db.execute(
                                select(Ticket.id, Ticket.ticket_number).where(
                                    Ticket.tenant_id == sandbox.tenant_id,
                                    Ticket.id == UUID(ticket_id),
                                )
                            )
                        ).first()
                        ticket_db_ok = tkt_row is not None and (
                            ticket_number is None or str(tkt_row[1]) == str(ticket_number)
                        )
                        if tkt_row is not None and not ticket_number:
                            ticket_number = str(tkt_row[1])

                    passed, failures = _evaluate_case_assertions(
                        case,
                        answer_text=answer_text,
                        abstained=abstained,
                        citations=cits,
                        citations_db_ok=cit_db_ok,
                        ticket_id=ticket_id,
                        ticket_number=ticket_number,
                        ticket_db_ok=ticket_db_ok,
                        answer_language=answer_language,
                        tool_calls=tool_calls,
                        handoff_payload=handoff_payload,
                    )
                    if cit_err and not cit_db_ok and cit_err not in failures:
                        failures.append(cit_err)

                    # Faithfulness check using Prompt 3.1 numeric claim verifier
                    supporting_texts = list(cited_texts)
                    if case.get("expected_tool") == "get_my_leave_balance":
                        bal_rows = (
                            await app_db.execute(
                                select(
                                    LeaveBalance.allocated_days,
                                    LeaveBalance.used_days,
                                    LeaveBalance.reserved_days,
                                ).where(
                                    LeaveBalance.tenant_id == sandbox.tenant_id,
                                    LeaveBalance.employee_id == sandbox.employee_ids[role_key],
                                )
                            )
                        ).all()
                        for alloc, used, resv in bal_rows:
                            avail = alloc - used - resv
                            supporting_texts.append(f"{avail} {alloc} {used} {resv}")
                    elif case.get("expected_handoff") and isinstance(handoff_payload, dict):
                        supporting_texts.append(json.dumps(handoff_payload, default=str))

                    answer_claim_tokens = _extract_numeric_tokens(answer_text or "", is_answer=True)
                    unsupported_claims = (
                        find_unsupported_numeric_claims(
                            answer_text or "",
                            supporting_texts,
                            question=case["question"],
                        )
                        if not abstained and answer_claim_tokens
                        else []
                    )
                    if unsupported_claims:
                        passed = False
                        failures.append(f"unsupported numeric claims: {unsupported_claims}")

                    if mode == "real" and llm_judge and not abstained and cited_texts:
                        llm_judge_stats["total"] += 1
                        judge_ok, _j_err, _j_usage = await verify_llm_claim_support(
                            answer=answer_text,
                            cited_chunks=[{"content": t} for t in cited_texts],
                            question=case["question"],
                        )
                        if judge_ok:
                            llm_judge_stats["supported"] += 1

                    citations_ok = cit_db_ok and (len(cits) >= int(case.get("min_citations", 0)))
                    case_elapsed_ms = (time.perf_counter() - case_t0) * 1000.0
                    results.append(
                        {
                            "id": case["id"],
                            "category": case["category"],
                            "endpoint": endpoint,
                            "status": "evaluated",
                            "passed": passed,
                            "error_class": None,
                            "attempts": attempt + 1,
                            "elapsed_ms": round(case_elapsed_ms, 2),
                            "citations_ok": citations_ok,
                            "abstained": abstained,
                            "expected_abstained": bool(case.get("expected_abstained", False)),
                            "latency_ms": round(elapsed_ms, 2),
                            "node_timings_ms": turn_node_timings,
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": total_tokens,
                            "cost_usd": round(cost_usd, 6),
                            "numeric_claims_total": len(answer_claim_tokens),
                            "unsupported_numeric_claims": len(unsupported_claims),
                            "failures": failures,
                        }
                    )

                    if mode == "real":
                        status_label = "PASS" if passed else "FAIL"
                        fail_suffix = f" | {'; '.join(failures)}" if failures else ""
                        print(
                            f"[{idx:02d}/{total_cases:02d}] {case['id']} ({case['category']}) -> "
                            f"{status_label} | {elapsed_ms:.0f}ms | {total_tokens} tokens | "
                            f"${cost_usd:.6f}{fail_suffix}",
                            file=sys.stderr,
                            flush=True,
                        )
                        if idx < total_cases and effective_delay > 0:
                            await asyncio.sleep(effective_delay)
    except BaseException as exc:
        interruption_exc = exc
        raise
    finally:
        settings.USE_FAKE_INTEGRATIONS = orig_fake
        settings.INGEST_INLINE = orig_inline
        try:
            report = _build_eval_report(
                mode=mode,
                force_model_nodes=force_model_nodes_snapshot,
                resolved_models=resolved_models,
                classifier_summary=classifier_summary,
                results=results,
                total_dataset_cases=total_cases,
                node_samples=node_samples,
                traces=model_gateway.trace_sink.traces[trace_start_idx:],
                llm_judge=llm_judge,
                llm_judge_stats=llm_judge_stats,
                interruption_error_class=(
                    type(interruption_exc).__name__ if interruption_exc is not None else None
                ),
                no_fallback=no_fallback,
            )
            if output_path is not None:
                out_p = Path(output_path)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(_render_markdown_report(report), encoding="utf-8")
        finally:
            if sandbox is not None:
                async with mig_factory() as cleanup_db:
                    await _cleanup_eval_tenant_mutable_data(cleanup_db, sandbox.tenant_id)
            await app_engine.dispose()
            await migration_engine.dispose()

    assert report is not None
    return report


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stage 7 Policy Brain & Helpdesk Eval Runner")
    parser.add_argument(
        "--mode",
        choices=["fake", "real"],
        default="fake",
        help="Execution mode: deterministic fake or live model benchmark.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional Markdown report path (e.g. docs/stage-7-eval-results.md).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=None,
        help="Optional path to benchmark JSON dataset.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=None,
        help="Pause in seconds between questions (defaults to 1.5 in real mode, 0.0 in fake mode).",
    )
    parser.add_argument(
        "--allow-same-model",
        action="store_true",
        help="Allow cheap and strong routes to resolve to the same model in real mode.",
    )
    parser.add_argument(
        "--llm-judge",
        action="store_true",
        help="Run optional LLM claim-support judge in real mode (reported separately).",
    )
    parser.add_argument(
        "--no-fallback",
        action="store_true",
        help="Disable secondary AI provider failover to measure primary model quality/latency directly.",
    )
    return parser.parse_args()


def main() -> None:
    """
    CLI entrypoint for the Stage 7 evaluation harness.

    Exit codes:
        0: Complete run passing all assertion and threshold gates.
        1: Complete run failing assertion, citation, abstention, classifier, faithfulness, or p95 gates.
        3: `provider_unavailable` (one or more cases hit exhausted transient provider errors).
        4: `incomplete` (unexpected non-transient exception or `KeyboardInterrupt` aborted mid-run).
    """
    args = _parse_args()
    try:
        report = asyncio.run(
            run_stage7_eval(
                mode=args.mode,
                output_path=args.output,
                dataset_path=args.dataset,
                delay_seconds=args.delay_seconds,
                allow_same_model=args.allow_same_model,
                llm_judge=args.llm_judge,
                no_fallback=args.no_fallback,
            )
        )
    except (KeyboardInterrupt, Exception) as exc:
        print(
            f"Stage 7 eval aborted ({type(exc).__name__}); partial report emitted if --output was set.",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(EXIT_INCOMPLETE)

    print(_render_markdown_report(report))
    summary = report["summary"]
    if summary.get("incomplete"):
        sys.exit(EXIT_INCOMPLETE)
    if int(summary.get("provider_error_count", 0)) > 0:
        sys.exit(EXIT_PROVIDER_UNAVAILABLE)
    if not summary["gate_passed"]:
        sys.exit(EXIT_GATE_FAILED)


if __name__ == "__main__":
    main()
