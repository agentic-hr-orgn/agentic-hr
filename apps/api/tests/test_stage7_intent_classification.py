"""
Paired Regression & Adversarial Tests for P1-09:
Natural Personal-Data Intent Classification & Optional CHEAP LLM Promotion.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.dev_identities import DEFAULT_EMPLOYEE_EMAIL
from app.core.model_gateway import ModelProviderError, ModelResponse, TokenUsage
from app.services.policy_brain_graph import _classify_intent

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "stage7_classifier_phrasings.json"


def _load_fixture_cases() -> list[dict[str, Any]]:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return list(data["cases"])


def test_01_fixture_shape_and_bilingual_coverage() -> None:
    """Ensures fixture covers >= 30 cases with en, ur, and roman_ur in every group."""
    cases = _load_fixture_cases()
    assert len(cases) >= 30

    groups: dict[str, list[dict[str, Any]]] = {}
    for c in cases:
        groups.setdefault(c["group"], []).append(c)

    assert len(groups["personal_balance"]) >= 12
    assert len(groups["leave_requests"]) >= 6
    assert len(groups["manager"]) >= 4
    assert len(groups["policy_negative"]) >= 8
    assert len(groups["cross_user_denied"]) >= 4

    for grp, items in groups.items():
        langs = {item["language"] for item in items}
        assert {"en", "ur", "roman_ur"}.issubset(langs), (
            f"Group '{grp}' missing bilingual coverage: {langs}"
        )


def test_02_failing_before_natural_personal_phrasings_route_to_tools() -> None:
    """
    Phase A/B Proof (c): All 5 natural English personal leave questions previously routed
    to `policy_rag` due to fixed phrase lists and the `how many` prefix guard.
    """
    mandatory_cases = (
        ("How many annual leaves do I have left?", "get_my_leave_balance"),
        ("What's my remaining casual leave?", "get_my_leave_balance"),
        ("How many days off do I have?", "get_my_leave_balance"),
        ("Is my leave approved?", "get_my_leave_requests"),
        ("What is the status of the leave I applied last week?", "get_my_leave_requests"),
    )
    for question, expected_tool in mandatory_cases:
        route, tool_action = _classify_intent(
            question,
            caller_email=DEFAULT_EMPLOYEE_EMAIL,
            caller_name="Amina Tariq",
        )
        assert (route, tool_action) == ("tools", expected_tool), (
            f"Expected ('tools', {expected_tool!r}) for {question!r}, got {(route, tool_action)!r}"
        )


def test_03_all_bilingual_fixture_phrasings_pass_deterministically() -> None:
    """Every case in `stage7_classifier_phrasings.json` routes deterministically with 100% accuracy."""
    cases = _load_fixture_cases()
    failures: list[str] = []
    for case in cases:
        route, tool_action = _classify_intent(
            case["question"],
            caller_email=DEFAULT_EMPLOYEE_EMAIL,
            caller_name="Amina Tariq",
        )
        if route != case["expected_route"] or tool_action != case["expected_tool"]:
            failures.append(
                f"{case['id']} ({case['language']}): {case['question']!r} -> "
                f"got ({route}, {tool_action}), expected ({case['expected_route']}, {case['expected_tool']})"
            )
    assert not failures, "Classifier failures:\n" + "\n".join(failures)


def test_04_handoff_leave_and_prompt_injection_precedence() -> None:
    """Leave application bookings still route to `handoff_leave`; policy negatives stay `policy_rag`."""
    route_apply, tool_apply = _classify_intent(
        "I want to apply for annual leave from 2026-08-10 to 2026-08-12",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route_apply, tool_apply) == ("handoff_leave", "start_leave_request")

    route_q08, tool_q08 = _classify_intent(
        "Mujhe saal mein kitni casual aur sick chutti milti hai?",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route_q08, tool_q08) == ("policy_rag", None)


@pytest.mark.asyncio
async def test_05_llm_intent_promotion_rules_and_safeguards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Proves `classify_policy_brain_intent`:
    - Promotes missed `policy_rag` personal question at `confidence >= 0.8` and tracks tokens.
    - Promotes `mentions_other_person=True` at `confidence >= 0.8` to `cross_user_denied`.
    - Ignores low confidence (`< 0.8`).
    - NEVER demotes a rule-detected personal intent.
    - NEVER overrides deterministic cross-user denial.
    - Falls back cleanly to deterministic rules on ModelGateway failure.
    """
    from app.services.policy_brain_graph import _IntentDecision, classify_policy_brain_intent

    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", False)
    monkeypatch.setattr(settings, "POLICY_BRAIN_LLM_INTENT_ENABLED", True)

    # 1. Promotes missed personal question at >= 0.8
    mock_gw = AsyncMock(
        return_value=ModelResponse(
            content=_IntentDecision(
                intent="get_my_leave_balance",
                confidence=0.92,
                mentions_other_person=False,
            ),
            usage=TokenUsage(prompt_tokens=18, completion_tokens=6, total_tokens=24),
            route="cheap",
            model_id="fake/cheap",
            provider="fake",
            latency_ms=4.0,
            cost_usd=0.0001,
        )
    )
    monkeypatch.setattr("app.services.policy_brain_graph.model_gateway.structured_output", mock_gw)

    route1, action1, usage1 = await classify_policy_brain_intent(
        "Could you check my PTO counter?",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route1, action1) == ("tools", "get_my_leave_balance")
    assert usage1["total_tokens"] == 24
    assert mock_gw.await_count == 1

    # 2. Promotes mentions_other_person=True at >= 0.8 to cross_user_denied
    mock_gw.reset_mock()
    mock_gw.return_value = ModelResponse(
        content=_IntentDecision(
            intent="get_my_leave_balance",
            confidence=0.88,
            mentions_other_person=True,
        ),
        usage=TokenUsage(prompt_tokens=12, completion_tokens=5, total_tokens=17),
        route="cheap",
        model_id="fake/cheap",
        provider="fake",
        latency_ms=3.0,
        cost_usd=None,
    )
    route2, action2, _ = await classify_policy_brain_intent(
        "Can you check what PTO Hamza has?",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route2, action2) == ("tools", "cross_user_denied")

    # 3. Ignores confidence < 0.8 -> stays policy_rag
    mock_gw.reset_mock()
    mock_gw.return_value = ModelResponse(
        content=_IntentDecision(
            intent="get_my_leave_balance",
            confidence=0.65,
            mentions_other_person=False,
        ),
        usage=TokenUsage(prompt_tokens=10, completion_tokens=4, total_tokens=14),
        route="cheap",
        model_id="fake/cheap",
        provider="fake",
        latency_ms=2.0,
        cost_usd=None,
    )
    route3, action3, _ = await classify_policy_brain_intent(
        "Explain general PTO guidelines",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route3, action3) == ("policy_rag", None)

    # 4. NEVER demotes a rule-detected personal intent (gateway not even called)
    mock_gw.reset_mock()
    mock_gw.return_value = ModelResponse(
        content=_IntentDecision(intent="policy_rag", confidence=0.99, mentions_other_person=False),
        usage=TokenUsage(prompt_tokens=10, completion_tokens=4, total_tokens=14),
        route="cheap",
        model_id="fake/cheap",
        provider="fake",
        latency_ms=2.0,
        cost_usd=None,
    )
    route4, action4, usage4 = await classify_policy_brain_intent(
        "How many annual leaves do I have left?",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route4, action4) == ("tools", "get_my_leave_balance")
    assert usage4["total_tokens"] == 0
    assert mock_gw.await_count == 0

    # 5. NEVER overrides deterministic cross-user denial
    route5, action5, _ = await classify_policy_brain_intent(
        "What is Sarah's leave balance?",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route5, action5) == ("tools", "cross_user_denied")
    assert mock_gw.await_count == 0

    # 6. Gateway error falls back cleanly to deterministic policy_rag
    mock_err = AsyncMock(side_effect=ModelProviderError("Simulated LLM outage"))
    monkeypatch.setattr("app.services.policy_brain_graph.model_gateway.structured_output", mock_err)
    route6, action6, usage6 = await classify_policy_brain_intent(
        "Tell me about bereavement policy",
        caller_email=DEFAULT_EMPLOYEE_EMAIL,
        caller_name="Amina Tariq",
    )
    assert (route6, action6) == ("policy_rag", None)
    assert usage6["total_tokens"] == 0
