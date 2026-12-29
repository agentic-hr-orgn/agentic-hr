"""
Paired Regression & Adversarial Tests for AI Secondary-Provider Failover & Privacy Gate (P2-56 / ADR 018).

Proves:
- Scripted 503/429/timeout/connection failures fail over on `generate` and `structured_output`.
- Non-transient errors (`401`/`403`, safety refusal, `ModelValidationError`, `ModelRouteUnavailableError`)
  NEVER fail over and never trip the circuit breaker.
- `ModelRoute.PRIVATE` and `embed_texts` are unconditionally excluded from failover.
- Per-tier async circuit breaker transitions `closed -> open -> half_open (single probe) -> closed / re-open`.
- Dual primary + fallback failure re-raises primary error class annotated with fallback metadata.
- Staging/production require `MODEL_FALLBACK_DATA_PROCESSING_ACK=true` whenever any fallback trio is set.
- Langfuse `InMemorySpanExporter` records `fallback_used` and `primary_error_class` with zero canary leaks.
- `model_fallback_disabled()` / `run_stage7_eval --no-fallback` disables failover and reports fallback count.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel, ValidationError

from app.core.config import Settings, settings
from app.core.fake_model import fake_model_provider
from app.core.model_gateway import (
    ModelGateway,
    ModelProviderError,
    ModelRateLimitError,
    ModelRoute,
    ModelRouteUnavailableError,
    ModelTimeoutError,
    ModelValidationError,
    model_fallback_disabled,
    model_gateway,
)
from app.core.observability import (
    ALLOWLISTED_LANGFUSE_KEYS,
    build_langfuse_client,
    redact_for_langfuse,
    reset_observability_for_tests,
)
from app.evals import run_stage7_eval as eval_mod

_STRONG_APP_PW = "StrongAppPass_9876543210_Secure"
_STRONG_MIG_PW = "StrongMigPass_9876543210_Secure"
_KEK_B64 = __import__("base64").b64encode(secrets.token_bytes(32)).decode("ascii")

_VALID_PROD_KWARGS: dict[str, object] = {
    "ENVIRONMENT": "production",
    "USE_FAKE_INTEGRATIONS": False,
    "DEBUG": False,
    "DEV_CLERK_ORG_FALLBACK": False,
    "AUTH_EMAIL_LINKING_ENABLED": False,
    "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{_STRONG_APP_PW}@db.prod.local:5432/agentic_hr",
    "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{_STRONG_MIG_PW}@db.prod.local:5432/agentic_hr",
    "CLERK_ISSUER": "https://clerk.example.com",
    "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
    "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
    "SECRET_KEY": "prod-secret-key-at-least-32-bytes-long-verified",
    "FIELD_ENCRYPTION_KEY": _KEK_B64,
    "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
    "RATE_LIMIT_FAIL_OPEN": False,
    "STORAGE_BACKEND": "s3",
    "STORAGE_BUCKET": "agentic-hr-prod-vault",
    "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
    "STRONG_MODEL_PROVIDER": "gemini",
    "STRONG_MODEL_ID": "gemini-3.8-flash",
    "FRONTEND_BASE_URL": "https://app.example.com",
}


class _BoolOutput(BaseModel):
    ok: bool


@pytest.fixture(autouse=True)
def _reset_gateway_and_circuits() -> Iterator[None]:
    """Guarantees zero circuit-breaker or fake-provider leakage under `--random-order`."""
    model_gateway.reset_circuits()
    fake_model_provider.reset()
    reset_observability_for_tests()
    yield
    model_gateway.reset_circuits()
    fake_model_provider.reset()
    reset_observability_for_tests()


def _configure_strong_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STRONG_MODEL_PROVIDER", "fake")
    monkeypatch.setattr(settings, "STRONG_MODEL_ID", "primary-strong-model")
    monkeypatch.setattr(settings, "STRONG_FALLBACK_PROVIDER", "fake")
    monkeypatch.setattr(settings, "STRONG_FALLBACK_MODEL_ID", "secondary-strong-model")
    monkeypatch.setattr(settings, "STRONG_FALLBACK_API_KEY", "synthetic-fb-key")
    monkeypatch.setattr(settings, "MODEL_FALLBACK_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "MODEL_PRIMARY_CIRCUIT_THRESHOLD", 2)
    monkeypatch.setattr(settings, "MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS", 30.0)


@pytest.mark.asyncio
async def test_01_structured_output_and_generate_failover_on_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix for (d): exhausted primary 503 fails over cleanly to configured secondary provider."""
    _configure_strong_fallback(monkeypatch)
    gw = ModelGateway()
    gw.max_retries = 1
    gw.base_delay = 0.001
    calls: list[str] = []

    async def _scripted_generate(
        *,
        prompt: str,
        route: str,
        model_id: str,
        timeout_seconds: float,
        schema: type[BaseModel] | None = None,
    ) -> tuple[str, int, int]:
        _ = (prompt, route, timeout_seconds)
        calls.append(model_id)
        if model_id == "primary-strong-model":
            raise RuntimeError("503 Service Unavailable")
        return (json.dumps({"ok": True}) if schema else "secondary-ok", 10, 5)

    monkeypatch.setattr(fake_model_provider, "generate", _scripted_generate)

    resp_struct = await gw.structured_output(_BoolOutput, "Check failover", route=ModelRoute.STRONG)
    assert resp_struct.content.ok is True
    assert resp_struct.fallback_used is True
    assert resp_struct.primary_error_class == "ModelProviderError"
    assert resp_struct.model_id == "secondary-strong-model"
    assert calls == ["primary-strong-model", "primary-strong-model", "secondary-strong-model"]

    calls.clear()
    resp_gen = await gw.generate("Check plain failover", route=ModelRoute.STRONG)
    assert resp_gen.content == "secondary-ok"
    assert resp_gen.fallback_used is True
    assert resp_gen.model_id == "secondary-strong-model"
    assert calls == ["primary-strong-model", "primary-strong-model", "secondary-strong-model"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_msg",
    [
        "401 Unauthorized: invalid api key",
        "403 Forbidden: permission denied",
        "Blocked by safety content_filter policy",
    ],
)
async def test_02_non_transient_errors_never_fail_over(
    monkeypatch: pytest.MonkeyPatch,
    error_msg: str,
) -> None:
    _configure_strong_fallback(monkeypatch)
    gw = ModelGateway()
    gw.max_retries = 2
    gw.base_delay = 0.001
    calls: list[str] = []

    async def _fail(**kwargs: Any) -> tuple[str, int, int]:
        calls.append(str(kwargs["model_id"]))
        raise RuntimeError(error_msg)

    monkeypatch.setattr(fake_model_provider, "generate", _fail)

    with pytest.raises(ModelProviderError):
        await gw.generate("Test permanent error", route=ModelRoute.STRONG)
    assert calls == ["primary-strong-model"]
    assert gw.get_circuit_state(ModelRoute.STRONG) == "closed"


@pytest.mark.asyncio
async def test_03_schema_repair_exhaustion_never_fails_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_strong_fallback(monkeypatch)
    gw = ModelGateway()
    gw.max_retries = 1
    gw.base_delay = 0.001
    calls: list[str] = []

    async def _bad_json(**kwargs: Any) -> tuple[str, int, int]:
        calls.append(str(kwargs["model_id"]))
        return ("not-valid-json", 5, 5)

    monkeypatch.setattr(fake_model_provider, "generate", _bad_json)

    with pytest.raises(ModelValidationError):
        await gw.structured_output(_BoolOutput, "Bad schema", route=ModelRoute.STRONG)
    assert calls == ["primary-strong-model", "primary-strong-model"]
    assert gw.get_circuit_state(ModelRoute.STRONG) == "closed"


@pytest.mark.asyncio
async def test_04_private_route_and_embeddings_never_fail_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_strong_fallback(monkeypatch)
    gw = ModelGateway()
    gw.max_retries = 0
    gw.base_delay = 0.001

    assert gw.resolve_fallback_route(ModelRoute.PRIVATE) is None

    monkeypatch.setattr(settings, "PRIVATE_MODEL_PROVIDER", "")
    monkeypatch.setattr(settings, "PRIVATE_MODEL_ID", "")
    monkeypatch.setattr(settings, "PRIVATE_MODEL_ENDPOINT", "")
    with pytest.raises(ModelRouteUnavailableError):
        await gw.generate("Sensitive PII", route=ModelRoute.PRIVATE)

    monkeypatch.setattr(settings, "PRIVATE_MODEL_PROVIDER", "fake")
    monkeypatch.setattr(settings, "PRIVATE_MODEL_ID", "vpc-private-model")
    monkeypatch.setattr(settings, "PRIVATE_MODEL_ENDPOINT", "http://vpc.internal/v1")
    calls: list[str] = []

    async def _priv_503(**kwargs: Any) -> tuple[str, int, int]:
        calls.append(str(kwargs["model_id"]))
        raise RuntimeError("503 Service Unavailable")

    monkeypatch.setattr(fake_model_provider, "generate", _priv_503)
    with pytest.raises(ModelProviderError):
        await gw.generate("Sensitive PII", route=ModelRoute.PRIVATE)
    assert calls == ["vpc-private-model"]

    # Embeddings remain strictly single-provider (private fails closed when unconfigured)
    monkeypatch.setattr(settings, "PRIVATE_MODEL_ENDPOINT", "")
    with pytest.raises(ModelRouteUnavailableError):
        await gw.embed_texts(
            ["hello"],
            task_type="RETRIEVAL_QUERY",
            tenant_id="00000000-0000-0000-0000-000000000001",
            route=ModelRoute.PRIVATE,
        )


@pytest.mark.asyncio
async def test_05_circuit_breaker_open_half_open_recovery_and_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_strong_fallback(monkeypatch)
    now = {"t": 100.0}
    gw = ModelGateway(clock=lambda: now["t"])
    gw.max_retries = 0
    gw.base_delay = 0.001

    primary_mode = {"fail": True}
    calls: list[str] = []

    async def _scripted(**kwargs: Any) -> tuple[str, int, int]:
        mid = str(kwargs["model_id"])
        calls.append(mid)
        if mid == "primary-strong-model" and primary_mode["fail"]:
            raise ModelRateLimitError("429 rate limit")
        return (f"from:{mid}", 4, 2)

    monkeypatch.setattr(fake_model_provider, "generate", _scripted)

    # 2 consecutive transient failures open the circuit (threshold=2)
    r1 = await gw.generate("p1", route=ModelRoute.STRONG)
    assert r1.fallback_used is True and r1.primary_error_class == "ModelRateLimitError"
    assert gw.get_circuit_state(ModelRoute.STRONG) == "closed"

    r2 = await gw.generate("p2", route=ModelRoute.STRONG)
    assert r2.fallback_used is True
    assert gw.get_circuit_state(ModelRoute.STRONG) == "open"

    # While open, primary is bypassed completely
    calls.clear()
    r3 = await gw.generate("p3", route=ModelRoute.STRONG)
    assert r3.fallback_used is True
    assert r3.primary_error_class == "CircuitOpen"
    assert calls == ["secondary-strong-model"]

    # After cooldown, single half-open probe fails -> re-opens immediately
    now["t"] += 31.0
    assert gw.get_circuit_state(ModelRoute.STRONG) == "half_open"
    calls.clear()
    r4 = await gw.generate("p4", route=ModelRoute.STRONG)
    assert r4.fallback_used is True
    assert r4.primary_error_class == "ModelRateLimitError"
    assert calls == ["primary-strong-model", "secondary-strong-model"]
    assert gw.get_circuit_state(ModelRoute.STRONG) == "open"

    # After another cooldown, primary recovers -> circuit closes
    now["t"] += 31.0
    primary_mode["fail"] = False
    calls.clear()
    r5 = await gw.generate("p5", route=ModelRoute.STRONG)
    assert r5.fallback_used is False
    assert r5.primary_error_class is None
    assert r5.model_id == "primary-strong-model"
    assert gw.get_circuit_state(ModelRoute.STRONG) == "closed"


@pytest.mark.asyncio
async def test_06_dual_failure_preserves_primary_error_with_fallback_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_strong_fallback(monkeypatch)
    gw = ModelGateway()
    gw.max_retries = 0
    gw.base_delay = 0.001

    async def _both_fail(**kwargs: Any) -> tuple[str, int, int]:
        if kwargs["model_id"] == "primary-strong-model":
            raise TimeoutError("primary timed out")
        raise RuntimeError("503 secondary unavailable")

    monkeypatch.setattr(fake_model_provider, "generate", _both_fail)

    with pytest.raises(ModelTimeoutError) as exc_info:
        await gw.generate("dual fail", route=ModelRoute.STRONG)

    err = exc_info.value
    assert err.fallback_attempted is True
    assert err.fallback_error_class == "ModelProviderError"
    assert err.fallback_model_id == "secondary-strong-model"


def test_07_settings_fallback_trio_distinctness_and_dpa_ack_guards() -> None:
    # Partial trio rejected
    with pytest.raises(ValidationError, match="must all be set together"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "STRONG_FALLBACK_PROVIDER": "anthropic",
            },
        )

    # Identical primary & fallback rejected
    with pytest.raises(ValidationError, match="must differ from primary route"):
        Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "STRONG_FALLBACK_PROVIDER": "gemini",
                "STRONG_FALLBACK_MODEL_ID": "gemini-3.8-flash",
                "STRONG_FALLBACK_API_KEY": "synthetic-key",
                "MODEL_FALLBACK_DATA_PROCESSING_ACK": True,
            },
        )

    # Staging/production require MODEL_FALLBACK_DATA_PROCESSING_ACK=true when fallback configured
    for env_name in ("staging", "production"):
        with pytest.raises(ValidationError, match="MODEL_FALLBACK_DATA_PROCESSING_ACK"):
            Settings(
                _env_file=None,
                **{
                    **_VALID_PROD_KWARGS,
                    "ENVIRONMENT": env_name,
                    "STRONG_FALLBACK_PROVIDER": "anthropic",
                    "STRONG_FALLBACK_MODEL_ID": "claude-sonnet-5-5",
                    "STRONG_FALLBACK_API_KEY": "synthetic-key",
                    "MODEL_FALLBACK_DATA_PROCESSING_ACK": False,
                },
            )

        ok_cfg = Settings(
            _env_file=None,
            **{
                **_VALID_PROD_KWARGS,
                "ENVIRONMENT": env_name,
                "STRONG_FALLBACK_PROVIDER": "anthropic",
                "STRONG_FALLBACK_MODEL_ID": "claude-sonnet-5-5",
                "STRONG_FALLBACK_API_KEY": "synthetic-key",
                "MODEL_FALLBACK_DATA_PROCESSING_ACK": True,
            },
        )
        assert ok_cfg.MODEL_FALLBACK_DATA_PROCESSING_ACK is True


@pytest.mark.asyncio
async def test_08_langfuse_privacy_canary_and_no_fallback_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "fallback_used" in ALLOWLISTED_LANGFUSE_KEYS
    assert "primary_error_class" in ALLOWLISTED_LANGFUSE_KEYS
    masked = redact_for_langfuse(
        {
            "fallback_used": True,
            "primary_error_class": "ModelProviderError",
            "secret_prompt": "CANARY_SECRET_PROMPT_XYZ",
        }
    )
    assert masked["fallback_used"] is True
    assert masked["primary_error_class"] == "ModelProviderError"
    assert masked["secret_prompt"] == "[REDACTED]"

    _configure_strong_fallback(monkeypatch)
    exporter = InMemorySpanExporter()
    client = build_langfuse_client(
        span_exporter=exporter,
        public_key="pk-lf-fb-test",
        secret_key="sk-lf-fb-test",
        sample_rate=1.0,
        force_enable=True,
    )
    assert client is not None

    gw = ModelGateway()
    gw.max_retries = 0
    gw.base_delay = 0.001

    async def _primary_down(**kwargs: Any) -> tuple[str, int, int]:
        if kwargs["model_id"] == "primary-strong-model":
            raise RuntimeError("503 Service Unavailable CANARY_ERR_TEXT")
        return ("CANARY_FALLBACK_ANSWER", 8, 4)

    monkeypatch.setattr(fake_model_provider, "generate", _primary_down)

    resp = await gw.generate("CANARY_USER_PROMPT_999", route=ModelRoute.STRONG)
    assert resp.fallback_used is True

    client.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) >= 1
    blob = str(dict(spans[-1].attributes or {}))
    assert "CANARY_USER_PROMPT_999" not in blob
    assert "CANARY_FALLBACK_ANSWER" not in blob
    assert "CANARY_ERR_TEXT" not in blob

    # `--no-fallback` context disables failover strictly
    with model_fallback_disabled(), pytest.raises(ModelProviderError):
        await gw.generate("Primary only", route=ModelRoute.STRONG)

    # Confirm eval report tracks fallback_calls cleanly
    report = eval_mod._build_eval_report(
        mode="real",
        force_model_nodes=False,
        resolved_models={"cheap": "a", "strong": "b", "embedding": "c"},
        classifier_summary={"total": 1, "passed": 1, "accuracy_pct": 100.0, "failures": []},
        results=[],
        total_dataset_cases=0,
        node_samples={},
        traces=[{"metadata": {"route": "strong", "fallback_used": True, "total_tokens": 12}}],
        llm_judge=False,
        llm_judge_stats={"total": 0, "supported": 0, "pass_pct": 100.0},
        no_fallback=True,
    )
    assert report["summary"]["fallback_calls"] == 1
    assert report["no_fallback"] is True
    md = eval_mod._render_markdown_report(report)
    assert "Fallback Calls Used" in md
