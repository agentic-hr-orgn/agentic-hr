"""
Paired Regression & Adversarial Tests for P2-38:
Langfuse 5.2.0 OpenTelemetry Tracing, Recursive Privacy Mask, Graph Callbacks & Resilience.
"""

from __future__ import annotations

import logging
import math
import sys
import time
from collections.abc import AsyncIterator, Sequence
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.config import settings
from app.core.dev_identities import DEFAULT_EMPLOYEE_EMAIL
from app.core.fake_model import fake_model_provider
from app.core.model_gateway import ModelProviderError, ModelRoute, model_gateway
from app.core.observability import (
    ALLOWLISTED_LANGFUSE_KEYS,
    REDACTED_VALUE,
    build_langfuse_client,
    flush_and_shutdown_observability,
    get_active_langfuse_client,
    observe_gateway_call,
    redact_for_langfuse,
    reset_observability_for_tests,
)
from app.core.security import AuthenticatedUserContext
from app.db.session import AsyncSessionLocal
from app.models.policy_document import PolicyDocument
from app.models.tenant import set_tenant_context
from app.services.policy_brain_graph import run_policy_brain_turn
from app.services.policy_brain_tools import PolicyBrainToolkit, build_request_context
from app.services.policy_ingestion_service import run_policy_ingestion_inline
from app.services.policy_service import PolicyService
from app.services.storage_helper import StorageHelper
from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_observability_between_tests() -> AsyncIterator[None]:
    reset_observability_for_tests()
    fake_model_provider.reset()
    yield
    reset_observability_for_tests()
    fake_model_provider.reset()


def _collect_span_text(span: ReadableSpan) -> str:
    parts: list[str] = [span.name or ""]
    if span.attributes:
        for k, v in span.attributes.items():
            parts.append(f"{k}={v}")
    if span.status and span.status.description:
        parts.append(span.status.description)
    for ev in span.events:
        parts.append(ev.name or "")
        if ev.attributes:
            for k, v in ev.attributes.items():
                parts.append(f"{k}={v}")
    return "\n".join(parts)


def test_01_failing_before_langfuse_5_2_lacks_trace_method() -> None:
    """Phase A Proof (b): `langfuse==5.2.0` has no `Langfuse.trace()` method."""
    from langfuse import Langfuse

    assert hasattr(Langfuse, "trace") is False
    assert hasattr(Langfuse, "start_as_current_observation") is True


@pytest.mark.asyncio
async def test_02_disabled_mode_imports_zero_langfuse_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Langfuse is disabled, request-time gateway calls import zero `langfuse` modules."""
    monkeypatch.setattr(settings, "LANGFUSE_TRACING_ENABLED", False)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", True)

    saved_modules = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "langfuse" or name.startswith("langfuse.")
    }
    for name in saved_modules:
        sys.modules.pop(name, None)

    try:
        assert get_active_langfuse_client() is None
        with observe_gateway_call(
            name="model_gateway.generate",
            as_type="generation",
            model="fake/cheap",
            metadata={"route": "cheap"},
        ):
            await model_gateway.generate("Disabled mode prompt", route=ModelRoute.CHEAP)
        imported_langfuse = [
            name for name in sys.modules if name == "langfuse" or name.startswith("langfuse.")
        ]
        assert imported_langfuse == [], (
            f"Unexpected langfuse imports when disabled: {imported_langfuse}"
        )
    finally:
        sys.modules.update(saved_modules)


def test_03_redact_for_langfuse_allowlist_and_never_raises() -> None:
    """`redact_for_langfuse` strictly keeps allowlisted safe scalars and never raises."""

    class _ExplodingRepr:
        def __repr__(self) -> str:
            raise RuntimeError("boom repr")

        def __str__(self) -> str:
            raise RuntimeError("boom str")

    assert redact_for_langfuse("raw secret prompt") == REDACTED_VALUE
    assert redact_for_langfuse(["a", "b", "c"]) == {"count": 3}
    assert redact_for_langfuse(data=_ExplodingRepr()) == REDACTED_VALUE
    assert redact_for_langfuse(math.nan) == REDACTED_VALUE
    assert redact_for_langfuse(True) is True
    assert redact_for_langfuse(42) == 42

    payload = {
        "route": "strong",
        "node": "answer",
        "latency_ms": 12.5,
        "total_tokens": 180,
        "question": "CANARY_QUESTION",
        "answer": "CANARY_ANSWER",
        "email": DEFAULT_EMPLOYEE_EMAIL,
        "nested": {"secret": "value"},
    }
    masked = redact_for_langfuse(data=payload)
    assert masked["route"] == "strong"
    assert masked["node"] == "answer"
    assert masked["latency_ms"] == 12.5
    assert masked["total_tokens"] == 180
    assert masked["question"] == REDACTED_VALUE
    assert masked["answer"] == REDACTED_VALUE
    assert masked["email"] == REDACTED_VALUE
    assert masked["nested"] == REDACTED_VALUE

    # Unsafe value even under an allowlisted key (e.g. email or oversized string) is redacted
    unsafe_allowlisted = redact_for_langfuse(
        {
            "route": f"user:{DEFAULT_EMPLOYEE_EMAIL}",
            "topic_tag": "x" * 200,
            "status": "line1\nline2",
        }
    )
    assert unsafe_allowlisted["route"] == REDACTED_VALUE
    assert unsafe_allowlisted["topic_tag"] == REDACTED_VALUE
    assert unsafe_allowlisted["status"] == REDACTED_VALUE
    assert len(ALLOWLISTED_LANGFUSE_KEYS) == 23


@pytest.mark.asyncio
async def test_04_full_turn_and_gateway_spans_zero_canary_leakage(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Injects OpenTelemetry `InMemorySpanExporter`, runs a full Policy Brain turn with
    `POLICY_BRAIN_FORCE_MODEL_NODES=True` + embedding call, and verifies:
    - Graph node spans + gateway generation & embedding spans are exported with usage/latency.
    - Canary strings (question, answer, chunk text, email) appear in ZERO span fields.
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
    emp_actor_with_canary_email = AuthenticatedUserContext(
        user_id=globex.employee.user_id,
        clerk_user_id=globex.employee.clerk_user_id,
        email=DEFAULT_EMPLOYEE_EMAIL,
        name="Globex Employee",
        tenant_id=globex.tenant_id,
        clerk_org_id=globex.clerk_org_id,
        tenant_name=globex.name,
        role="employee",
        is_hr_head=False,
        is_payroll_admin=False,
        permissions=["employee"],
    )

    canary_question = "CANARY_QUESTION_ANNUAL_LEAVE_ZYX987"
    canary_chunk = (
        "CANARY_CHUNK_SALARY_777000_PKR Full-time employees receive 20 paid annual leave days."
    )
    canary_email = DEFAULT_EMPLOYEE_EMAIL

    exporter = InMemorySpanExporter()
    client = build_langfuse_client(
        span_exporter=exporter,
        public_key="pk-lf-test-04",
        secret_key="sk-lf-test-04",
        sample_rate=1.0,
        force_enable=True,
    )
    assert client is not None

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
                file_name="canary_leave_policy.txt",
                content=(
                    b"Section 1: Annual Leave Entitlement.\n"
                    + canary_chunk.encode()
                    + b"\nAdditional rule CANARY_QUESTION_ANNUAL_LEAVE_ZYX987 coverage."
                ),
                content_type="text/plain",
                title="Canary Annual Leave Policy",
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

            await set_tenant_context(
                db, str(globex.tenant_id), emp_actor_with_canary_email.clerk_user_id
            )
            ctx = await build_request_context(db, emp_actor_with_canary_email)
            toolkit = PolicyBrainToolkit(db, ctx, start_ticket_workflow=False)
            res = await run_policy_brain_turn(
                toolkit,
                question=f"How many annual leave days {canary_question}?",
                session_id=str(uuid4()),
            )

        client.flush()
        spans = exporter.get_finished_spans()
        span_names = [s.name for s in spans]

        assert "policy_brain_turn" in span_names
        for expected_node in (
            "classify",
            "rewrite",
            "retrieve",
            "grade",
            "answer",
            "verify",
            "respond",
        ):
            assert expected_node in span_names, (
                f"Missing graph node span '{expected_node}': {span_names}"
            )
        assert any("model_gateway." in n for n in span_names)
        assert any(n == "model_gateway.embed_texts" for n in span_names)

        # Verify zero canary leaks across ALL span attributes, status, and events
        answer_text = str((res.get("final_answer") or {}).get("answer") or "")
        for s in spans:
            blob = _collect_span_text(s)
            for canary in (
                canary_question,
                canary_chunk,
                "777000",
                canary_email,
                "According to published company policy",
            ):
                assert canary not in blob, f"Canary '{canary}' leaked in span {s.name}: {blob}"
            if answer_text:
                assert answer_text not in blob
    finally:
        reset_observability_for_tests()
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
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
async def test_05_sample_rate_zero_and_failing_slow_exporter_resilience(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies:
    - `sample_rate=0.0` exports 0 spans.
    - Failing or slow SpanExporter never raises or stalls requests, and shutdown is bounded.
    """
    exporter_zero = InMemorySpanExporter()
    client_zero = build_langfuse_client(
        span_exporter=exporter_zero,
        public_key="pk-lf-zero",
        secret_key="sk-lf-zero",
        sample_rate=0.0,
        force_enable=True,
    )
    assert client_zero is not None
    await model_gateway.generate("Sample rate zero test", route=ModelRoute.CHEAP)
    client_zero.flush()
    assert len(exporter_zero.get_finished_spans()) == 0
    reset_observability_for_tests()

    class _SlowFailingExporter(SpanExporter):
        def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
            _ = spans
            time.sleep(1.5)
            raise RuntimeError("Simulated unreachable Langfuse collector")

        def shutdown(self) -> None:
            time.sleep(1.5)

    client_bad = build_langfuse_client(
        span_exporter=_SlowFailingExporter(),
        public_key="pk-lf-bad",
        secret_key="sk-lf-bad",
        sample_rate=1.0,
        force_enable=True,
    )
    assert client_bad is not None
    resp = await model_gateway.generate("Resilience test prompt", route=ModelRoute.CHEAP)
    assert resp.content

    t0 = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="agentic_hr.observability"):
        flush_and_shutdown_observability(timeout_seconds=0.2)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.2, f"Shutdown should be bounded cleanly, took {elapsed:.2f}s"


@pytest.mark.asyncio
async def test_06_gateway_error_records_error_level_with_class_name_only() -> None:
    """On provider failure, gateway span records ERROR level and exception class name only."""
    exporter = InMemorySpanExporter()
    client = build_langfuse_client(
        span_exporter=exporter,
        public_key="pk-lf-err",
        secret_key="sk-lf-err",
        sample_rate=1.0,
        force_enable=True,
    )
    assert client is not None

    fake_model_provider.set_permanent_error_countdown(1)
    with pytest.raises(ModelProviderError):
        await model_gateway.generate("Trigger error span CANARY_ERR_PROMPT", route=ModelRoute.CHEAP)

    client.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) >= 1
    err_span = spans[-1]
    attrs = dict(err_span.attributes or {})
    assert attrs.get("langfuse.observation.level") == "ERROR"
    assert attrs.get("langfuse.observation.status_message") == "ModelProviderError"
    blob = _collect_span_text(err_span)
    assert "CANARY_ERR_PROMPT" not in blob
    assert "Invalid model parameters" not in blob
