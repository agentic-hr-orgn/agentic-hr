"""
Paired Regression & Adversarial Tests for P3-31:
Resilient Stage 7 Eval Report Emission, Provider-Error Isolation, Zero Message-Text Leaks,
`finally`-Guaranteed Partial Reporting on Interruption, and CLI Exit-Code Contract (0/1/3/4).

Runs completely offline (zero external network calls) against real local PostgreSQL Forced RLS
by patching `model_gateway.structured_output` and `_REAL_MODE_RETRY_BACKOFFS`.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.core.config import settings
from app.core.fake_model import fake_model_provider
from app.core.model_gateway import (
    ModelProviderError,
    ModelResponse,
    ModelRoute,
    ModelTimeoutError,
    TokenUsage,
    model_gateway,
)
from app.evals import run_stage7_eval as eval_mod
from app.evals.run_stage7_eval import run_stage7_eval
from app.services.chat_service import ChatService
from app.services.helpdesk_agent_service import HelpdeskAgentService

Q02_TEXT = "When is a registered medical certificate required for sick leave?"
Q04_TEXT = "How much monthly remote work internet and ergonomics stipend is provided?"
Q05_TEXT = "How many weeks of paid maternity leave are female employees entitled to?"
Q09_TEXT = "How many days of it can be carried forward to next year?"


@pytest_asyncio.fixture(autouse=True)
async def _reset_fake_provider() -> AsyncIterator[None]:
    fake_model_provider.reset()
    yield
    fake_model_provider.reset()


def _configure_real_mode_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configures distinct synthetic cheap/strong routes for offline `--mode real` testing."""
    monkeypatch.setattr(settings, "CHEAP_MODEL_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "CHEAP_MODEL_ID", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "STRONG_MODEL_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "STRONG_MODEL_ID", "gemini-3.8-flash")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "synthetic-test-key")
    monkeypatch.setattr(settings, "POLICY_BRAIN_FORCE_MODEL_NODES", True)
    monkeypatch.setattr(eval_mod, "_REAL_MODE_RETRY_BACKOFFS", (0, 0))


def _patch_real_mode_offline_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_case_question: str | None = None,
    fail_all_strong: bool = False,
    exc_factory: Callable[[], BaseException] | None = None,
) -> dict[str, int]:
    """
    Intercepts `model_gateway.structured_output` so `--mode real` executes completely offline:
    - Matching calls raise `exc_factory()` (incrementing `attempts["failed"]`).
    - All other calls temporarily switch `USE_FAKE_INTEGRATIONS=True` to use `FakeModelProvider`.
    """
    _configure_real_mode_routes(monkeypatch)
    orig_structured_output = model_gateway.structured_output
    counts = {"failed": 0, "delegated": 0}

    async def _intercept(
        schema: Any,
        prompt: str,
        route: str | ModelRoute = ModelRoute.CHEAP,
        system_instruction: str | None = None,
    ) -> Any:
        route_val = route.value if isinstance(route, ModelRoute) else str(route)
        should_fail = exc_factory is not None and (
            (fail_all_strong and route_val == ModelRoute.STRONG.value)
            or (
                fail_case_question is not None
                and route_val == ModelRoute.STRONG.value
                and fail_case_question in prompt
            )
        )
        if should_fail and exc_factory is not None:
            counts["failed"] += 1
            raise exc_factory()

        counts["delegated"] += 1
        if getattr(schema, "__name__", "") == "_HelpdeskSynthesisDraft":
            chunk_ids = re.findall(r"chunk_id=([0-9a-fA-F-]{36})", prompt)
            lead_content = re.search(
                r"content=(.*?)(?:\n</untrusted_helpdesk_kb_chunk_|\Z)",
                prompt,
                re.DOTALL,
            )
            answer_text = (
                lead_content.group(1).strip()
                if lead_content is not None
                else "See IT Self-Service & Corporate VPN Reset Guide at https://portal.acme.local."
            )
            draft = schema(
                answerable=True,
                answer=answer_text,
                cited_chunk_ids=chunk_ids[:3],
            )
            return ModelResponse(
                content=draft,
                usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                route=route_val,
                model_id="gemini-3.8-flash",
                provider="fake",
                latency_ms=1.0,
                cost_usd=0.0,
            )

        prev_fake = settings.USE_FAKE_INTEGRATIONS
        settings.USE_FAKE_INTEGRATIONS = True
        try:
            return await orig_structured_output(
                schema=schema,
                prompt=prompt,
                route=route,
                system_instruction=system_instruction,
            )
        finally:
            settings.USE_FAKE_INTEGRATIONS = prev_fake

    monkeypatch.setattr(model_gateway, "structured_output", _intercept)
    return counts


def _invoke_main_cli(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> int:
    monkeypatch.setattr(sys, "argv", ["run_stage7_eval", *argv])
    try:
        eval_mod.main()
        return 0
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1


def test_01_exhausted_model_timeout_isolates_case_cleans_session_and_exits_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Exhausted `ModelTimeoutError` on q09 (shares `sg_annual` session_group with q01):
    - Retries all `_REAL_MODE_RETRY_BACKOFFS` (3 total attempts).
    - Runs `_cleanup_failed_chat_turn` cleanly for the chat endpoint.
    - Records q09 as `status="provider_error"`, `error_class="ModelTimeoutError"` (no message text).
    - Evaluates all 17 remaining cases cleanly (`17/17 evaluated (1 provider_error)`).
    - Fails gate with `"provider_unavailable"` (NOT spurious `eval_cases_failed`).
    - Writes `--output` Markdown report and exits `3` with zero canary leak.
    """
    canary = "TIMEOUT_CANARY_SECRET"
    counts = _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q09_TEXT,
        exc_factory=lambda: ModelTimeoutError(canary),
    )
    cleanup_calls = {"count": 0}
    orig_cleanup = eval_mod._cleanup_failed_chat_turn

    async def _spy_cleanup(*args: Any, **kwargs: Any) -> None:
        cleanup_calls["count"] += 1
        await orig_cleanup(*args, **kwargs)

    monkeypatch.setattr(eval_mod, "_cleanup_failed_chat_turn", _spy_cleanup)

    out_file = tmp_path / "timeout-report.md"
    exit_code = _invoke_main_cli(
        monkeypatch,
        ["--mode", "real", "--delay-seconds", "0", "--output", str(out_file)],
    )
    captured = capsys.readouterr()

    assert exit_code == 3
    assert counts["failed"] == 3
    assert cleanup_calls["count"] == 3
    assert out_file.exists()

    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: provider_unavailable" in report_md
    assert "17/17 evaluated (1 provider_error)" in report_md
    assert "Provider Error Cases" in report_md
    assert "ModelTimeoutError" in report_md
    assert canary not in report_md
    assert canary not in captured.out
    assert canary not in captured.err


@pytest.mark.asyncio
async def test_02_exhausted_provider_503_records_class_only_and_summary_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Exhausted `ModelProviderError("503 CANARY_SECRET_DETAIL")` on q02:
    - Structured report marks q02 as `provider_error`, `passed=False`, `error_class="ModelProviderError"`.
    - `evaluated_count == 17`, `provider_error_count == 1`, `accuracy_pct == 100.0`.
    - `gate_failures == ["provider_unavailable"]`, zero spurious assertion failures.
    - `"CANARY_SECRET_DETAIL"` strictly absent from report dict and Markdown file.
    """
    canary = "CANARY_SECRET_DETAIL"
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q02_TEXT,
        exc_factory=lambda: ModelProviderError(f"503 {canary}"),
    )
    out_file = tmp_path / "provider-503-report.md"
    report = await run_stage7_eval(mode="real", delay_seconds=0.0, output_path=out_file)

    summary = report["summary"]
    assert summary["run_status"] == "provider_unavailable"
    assert summary["incomplete"] is False
    assert summary["interruption_error_class"] is None
    assert summary["total"] == 18
    assert summary["evaluated_count"] == 17
    assert summary["provider_error_count"] == 1
    assert summary["passed"] == 17
    assert summary["accuracy_pct"] == 100.0
    assert summary["gate_passed"] is False
    assert summary["gate_reason"] == "provider_unavailable"
    assert summary["gate_failures"] == ["provider_unavailable"]

    q02_row = next(r for r in report["results"] if r["id"] == "q02")
    assert q02_row["status"] == "provider_error"
    assert q02_row["passed"] is False
    assert q02_row["error_class"] == "ModelProviderError"
    assert q02_row["attempts"] == 3
    assert q02_row["elapsed_ms"] >= 0.0
    assert canary not in json.dumps(report)

    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: provider_unavailable" in report_md
    assert "ModelProviderError" in report_md
    assert canary not in report_md


def test_03_full_provider_outage_zero_evaluated_no_divide_by_zero_exits_3(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Full provider outage across all 18 cases (`evaluated_count == 0`, `provider_error_count == 18`):
    - Zero `ZeroDivisionError`.
    - Fails cleanly with `provider_unavailable` (exit `3`), no spurious `eval_cases_failed`.
    - Writes Markdown report with `0/0 evaluated (18 provider_error)` and zero canary text.
    """
    canary = "OUTAGE_CANARY_SECRET"
    _configure_real_mode_routes(monkeypatch)

    async def _raise_chat(*args: Any, **kwargs: Any) -> Any:
        raise ModelProviderError(f"503 {canary}")

    async def _raise_helpdesk(*args: Any, **kwargs: Any) -> Any:
        raise ModelProviderError(f"503 {canary}")

    monkeypatch.setattr(ChatService, "send_message", _raise_chat)
    monkeypatch.setattr(HelpdeskAgentService, "ask", _raise_helpdesk)

    out_file = tmp_path / "full-outage.md"
    exit_code = _invoke_main_cli(
        monkeypatch,
        ["--mode", "real", "--delay-seconds", "0", "--output", str(out_file)],
    )
    captured = capsys.readouterr()

    assert exit_code == 3
    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: provider_unavailable" in report_md
    assert "0/0 evaluated (18 provider_error)" in report_md
    assert "- provider_unavailable" in report_md
    assert "eval_cases_failed" not in report_md
    assert "citation_verification_pct" not in report_md
    assert canary not in report_md
    assert canary not in captured.out
    assert canary not in captured.err


@pytest.mark.asyncio
async def test_04_unexpected_runtime_error_mid_run_writes_partial_report_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Unexpected non-transient `RuntimeError("INTERNAL_CANARY")` on q05:
    - Writes partial Markdown report with `incomplete` status, `RuntimeError` class name,
      and completed cases (`q01`..`q04`).
    - Strictly omits `"INTERNAL_CANARY"` from report.
    - Re-raises the original `RuntimeError` (never swallows it).
    """
    canary = "INTERNAL_CANARY"
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q05_TEXT,
        exc_factory=lambda: RuntimeError(canary),
    )
    out_file = tmp_path / "partial-runtime-error.md"
    with pytest.raises(RuntimeError, match=canary):
        await run_stage7_eval(mode="real", delay_seconds=0.0, output_path=out_file)

    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: incomplete" in report_md
    assert "RuntimeError" in report_md
    for completed_id in ("q01", "q02", "q03", "q04"):
        assert f"| {completed_id} |" in report_md
    assert canary not in report_md


def test_05_main_exits_4_on_unexpected_runtime_error_without_leaking_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`main()` writes the partial report, logs exception class name only, and exits `4`."""
    canary = "MAIN_INTERNAL_CANARY"
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q05_TEXT,
        exc_factory=lambda: RuntimeError(canary),
    )
    out_file = tmp_path / "main-incomplete.md"
    exit_code = _invoke_main_cli(
        monkeypatch,
        ["--mode", "real", "--delay-seconds", "0", "--output", str(out_file)],
    )
    captured = capsys.readouterr()

    assert exit_code == 4
    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: incomplete" in report_md
    assert "RuntimeError" in report_md
    assert canary not in report_md
    assert canary not in captured.out
    assert canary not in captured.err
    assert "RuntimeError" in captured.err


@pytest.mark.asyncio
async def test_06_early_interruption_during_setup_avoids_unbound_local(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Interruption before the case loop (during `_run_classifier_benchmark`):
    - Never hits `UnboundLocalError` in `finally:`.
    - Emits partial Markdown report with `Run status: incomplete` and `RuntimeError`.
    - Re-raises the original exception without leaking its message.
    """
    canary = "SETUP_CANARY_SECRET"

    async def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(canary)

    monkeypatch.setattr(eval_mod, "_run_classifier_benchmark", _boom)
    out_file = tmp_path / "early-incomplete.md"
    with pytest.raises(RuntimeError, match=canary):
        await run_stage7_eval(mode="fake", output_path=out_file)

    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: incomplete" in report_md
    assert "RuntimeError" in report_md
    assert "0/0 evaluated" in report_md
    assert canary not in report_md


def test_07_keyboard_interrupt_mid_run_writes_partial_report_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`KeyboardInterrupt` mid-run writes partial report with `incomplete` status and re-raises."""
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q04_TEXT,
        exc_factory=KeyboardInterrupt,
    )
    out_file = tmp_path / "ki-partial.md"
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(run_stage7_eval(mode="real", delay_seconds=0.0, output_path=out_file))

    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: incomplete" in report_md
    # When raised inside a LangGraph child asyncio.Task, Python 3.13 cancels the outer coroutine
    # with CancelledError before asyncio.run re-raises KeyboardInterrupt to the caller.
    assert (
        "- Interruption error class: KeyboardInterrupt" in report_md
        or "- Interruption error class: CancelledError" in report_md
    )
    assert "| q01 |" in report_md


def test_08_keyboard_interrupt_via_main_exits_4(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`main()` handles `KeyboardInterrupt` cleanly after partial report write and exits `4`."""
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q04_TEXT,
        exc_factory=KeyboardInterrupt,
    )
    out_file = tmp_path / "ki-main.md"
    exit_code = _invoke_main_cli(
        monkeypatch,
        ["--mode", "real", "--delay-seconds", "0", "--output", str(out_file)],
    )
    assert exit_code == 4
    assert out_file.exists()
    report_md = out_file.read_text(encoding="utf-8")
    assert "Run status: incomplete" in report_md
    assert (
        "- Interruption error class: KeyboardInterrupt" in report_md
        or "- Interruption error class: CancelledError" in report_md
    )


@pytest.mark.asyncio
async def test_09_output_unset_writes_no_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When `--output` is unset (`output_path=None`), zero report files are written."""
    monkeypatch.chdir(tmp_path)
    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q02_TEXT,
        exc_factory=lambda: ModelTimeoutError("NO_FILE_CANARY"),
    )
    await run_stage7_eval(mode="real", delay_seconds=0.0, output_path=None)
    assert list(tmp_path.iterdir()) == []

    _patch_real_mode_offline_gateway(
        monkeypatch,
        fail_case_question=Q02_TEXT,
        exc_factory=lambda: RuntimeError("NO_FILE_RUNTIME_CANARY"),
    )
    with pytest.raises(RuntimeError, match="NO_FILE_RUNTIME_CANARY"):
        await run_stage7_eval(mode="real", delay_seconds=0.0, output_path=None)
    assert list(tmp_path.iterdir()) == []


def test_10_complete_pass_exits_0_and_assertion_failure_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Normal fake-mode pass exits `0` (18/18 + 37/37); assertion failure exits `1`."""
    ok_file = tmp_path / "pass.md"
    ok_code = _invoke_main_cli(monkeypatch, ["--mode", "fake", "--output", str(ok_file)])
    assert ok_code == 0
    ok_md = ok_file.read_text(encoding="utf-8")
    assert "Run status: complete" in ok_md
    assert "18/18 evaluated (100.0%)" in ok_md
    assert "37 / 37 (100.0%)" in ok_md

    orig_eval_assertions = eval_mod._evaluate_case_assertions

    def _fail_q01(case: dict[str, Any], **kwargs: Any) -> tuple[bool, list[str]]:
        if case.get("id") == "q01":
            return False, ["synthetic assertion mismatch"]
        return orig_eval_assertions(case, **kwargs)

    monkeypatch.setattr(eval_mod, "_evaluate_case_assertions", _fail_q01)
    fail_file = tmp_path / "assert-fail.md"
    fail_code = _invoke_main_cli(monkeypatch, ["--mode", "fake", "--output", str(fail_file)])
    assert fail_code == 1
    fail_md = fail_file.read_text(encoding="utf-8")
    assert "Run status: complete" in fail_md
    assert "17/18 evaluated" in fail_md
    assert "Assertion Failures" in fail_md
