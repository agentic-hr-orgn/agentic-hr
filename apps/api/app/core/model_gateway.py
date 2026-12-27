"""
Central Model Gateway for Agentic HR Core.
Complies with ADR 003 (Model Routing & Privacy Boundary), ADR 006, and Stage 2 Phase 11 specifications.

Provides:
1. Dynamic model selection across three routes (cheap, strong, private).
2. Strict fail-closed boundary for private route on real sensitive HR data.
3. Structured output with exactly one repair attempt on the original approved route.
4. Bounded retries (maximum 3 total provider attempts: 1 initial + up to 2 retries) for transient errors only.
5. Immediate failure on permanent upstream errors without retries.
6. Unknown model cost representation strictly as None (JSON null), never falsely reported as 0.0.
7. Privacy-preserving usage-only tracing with InMemoryTraceSink for offline safe execution.
"""

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ValidationError

# Configure LiteLLM for offline, low-overhead operation
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

from app.core.config import settings
from app.core.fake_model import fake_model_provider, l2_normalize
from app.core.observability import observe_gateway_call
from app.core.untrusted import wrap_untrusted_text

EmbeddingTaskType = Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]
DEFAULT_STAGE5_EMBEDDING_MODEL = "gemini-embedding-001"
PRIVATE_EMBEDDING_MODEL_ID = "bge-m3"

# Per-1M-token (input, output) USD fallback pricing for newer Gemini 3+ models when LiteLLM lacks cost map entries
_FALLBACK_MODEL_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-3.8-flash": (0.30, 2.50),
}


def estimate_model_cost_usd(
    model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float | None:
    """Returns fallback estimated USD cost for known Gemini 3+ models, or None when unknown."""
    bare_id = model_id.strip().rsplit("/", 1)[-1].lower()
    rates = _FALLBACK_MODEL_PRICING_PER_1M_USD.get(bare_id)
    if rates is None:
        return None
    in_rate, out_rate = rates
    total = (max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1_000_000.0
    return round(total, 8)


logger = logging.getLogger("agentic_hr.model_gateway")

T = TypeVar("T", bound=BaseModel)


# -------------------------------------------------------------------------
# Routes & Exceptions
# -------------------------------------------------------------------------
class ModelRoute(str, Enum):
    """Authoritative model routing tiers for Agentic HR Core (ADR 003 & ADR 007)."""

    CHEAP = "cheap"
    STRONG = "strong"
    REASONING = "reasoning"
    PRIVATE = "private"


class ModelGatewayError(Exception):
    """Base exception for all Model Gateway operations."""


class ModelRouteUnavailableError(ModelGatewayError):
    """Raised when a requested route is unconfigured or unavailable."""


class ModelRateLimitError(ModelGatewayError):
    """Raised when upstream rate limits (HTTP 429) persist after all retries."""


class ModelTimeoutError(ModelGatewayError):
    """Raised when a model request exceeds configured connection/execution timeout."""


class ModelValidationError(ModelGatewayError):
    """Raised when model output fails Pydantic schema validation after the repair attempt."""

    def __init__(
        self,
        message: str,
        original_output: str | None = None,
        repaired_output: str | None = None,
    ) -> None:
        super().__init__(message)
        self.original_output = original_output
        self.repaired_output = repaired_output


class ModelProviderError(ModelGatewayError):
    """Raised when the upstream model provider returns a fatal or unrecoverable error."""

    def __init__(self, message: str, *, is_transient: bool = False) -> None:
        super().__init__(message)
        self.is_transient = bool(is_transient)


_fallback_enabled_ctx: ContextVar[bool] = ContextVar(
    "model_gateway_fallback_enabled",
    default=True,
)


@contextmanager
def model_fallback_disabled() -> Iterator[None]:
    """Disables secondary-provider failover within the active context (e.g., `--no-fallback` evals)."""
    token = _fallback_enabled_ctx.set(False)
    try:
        yield
    finally:
        _fallback_enabled_ctx.reset(token)


_NON_TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "400",
    "401",
    "403",
    "404",
    "unauthorized",
    "forbidden",
    "authentication",
    "invalid api key",
    "invalid_api_key",
    "permission denied",
    "safety",
    "content_filter",
    "content policy",
    "refusal",
    "blocked",
)

_RATE_LIMIT_ERROR_MARKERS: tuple[str, ...] = (
    "429",
    "rate limit",
    "resourceexhausted",
    "resource_exhausted",
    "fakeraatelimit",
)

_TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "500",
    "502",
    "503",
    "504",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "overloaded",
    "temporarily unavailable",
    "connection",
    "connecterror",
    "readtimeout",
    "remoteprotocolerror",
)


def _classify_provider_error(exc: BaseException) -> tuple[bool, bool]:
    """
    Classifies an upstream exception into `(is_rate_limit, is_transient)`.

    Non-transient auth/config/refusal errors (400/401/403/404, safety refusals, schema
    exhaustion, route unavailability) always return `(False, False)`.
    """
    if isinstance(exc, (ModelRouteUnavailableError, ModelValidationError)):
        return False, False
    if isinstance(exc, ModelRateLimitError):
        return True, True
    if isinstance(exc, (TimeoutError, ModelTimeoutError)):
        return False, True

    err_str = str(exc).lower()
    if any(marker in err_str for marker in _NON_TRANSIENT_ERROR_MARKERS):
        return False, False
    if any(marker in err_str for marker in _RATE_LIMIT_ERROR_MARKERS):
        return True, True
    if isinstance(exc, ModelProviderError):
        return False, bool(exc.is_transient) or any(
            marker in err_str for marker in _TRANSIENT_ERROR_MARKERS
        )
    if any(marker in err_str for marker in _TRANSIENT_ERROR_MARKERS):
        return False, True
    return False, False


def _is_failover_eligible_error(exc: BaseException) -> bool:
    """Returns True strictly when an exhausted primary error qualifies for secondary failover."""
    if isinstance(exc, (ModelRouteUnavailableError, ModelValidationError, ValueError, KeyError)):
        return False
    if isinstance(exc, (ModelRateLimitError, ModelTimeoutError)):
        return True
    _, is_transient = _classify_provider_error(exc)
    return is_transient


def _annotate_fallback_failure(
    primary_exc: BaseException,
    *,
    fallback_exc: BaseException,
    fallback_provider: str,
    fallback_model_id: str,
    circuit_open: bool = False,
) -> None:
    """Attaches sanitized scalar fallback-failure metadata onto the raised primary error."""
    primary_exc.fallback_attempted = True
    primary_exc.fallback_error_class = type(fallback_exc).__name__
    primary_exc.fallback_provider = fallback_provider
    primary_exc.fallback_model_id = fallback_model_id
    if circuit_open:
        primary_exc.primary_circuit_open = True


class _TierCircuitBreaker:
    """Async-safe per-tier primary circuit breaker supporting single half-open probe."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self.consecutive_failures: int = 0
        self.opened_until: float | None = None
        self.half_open_probe_in_flight: bool = False
        self.last_error_cls: type[ModelGatewayError] = ModelProviderError

    def state(self) -> Literal["closed", "open", "half_open"]:
        if self.opened_until is None:
            return "closed"
        if self._clock() < self.opened_until:
            return "open"
        return "half_open"

    async def acquire_primary(self) -> tuple[bool, bool]:
        """Returns `(should_try_primary, is_half_open_probe)`."""
        async with self._lock:
            if self.opened_until is None:
                return True, False
            if self._clock() < self.opened_until:
                return False, False
            if self.half_open_probe_in_flight:
                return False, False
            self.half_open_probe_in_flight = True
            return True, True

    async def record_success(self) -> None:
        async with self._lock:
            self.consecutive_failures = 0
            self.opened_until = None
            self.half_open_probe_in_flight = False

    async def record_transient_failure(
        self,
        exc: BaseException,
        *,
        threshold: int,
        cooldown_seconds: float,
        was_half_open_probe: bool,
    ) -> None:
        async with self._lock:
            if isinstance(exc, ModelGatewayError):
                self.last_error_cls = type(exc)
            else:
                self.last_error_cls = ModelProviderError
            self.consecutive_failures += 1
            if was_half_open_probe or self.consecutive_failures >= max(1, int(threshold)):
                self.opened_until = self._clock() + max(1.0, float(cooldown_seconds))
            self.half_open_probe_in_flight = False

    async def release_probe_without_tripping(self) -> None:
        async with self._lock:
            self.half_open_probe_in_flight = False

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.opened_until = None
        self.half_open_probe_in_flight = False
        self.last_error_cls = ModelProviderError


# -------------------------------------------------------------------------
# Metadata & Response Dataclasses
# -------------------------------------------------------------------------
@dataclass(frozen=True)
class TokenUsage:
    """Token consumption metrics for a model interaction."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass
class ModelResponse(Generic[T]):
    """Unified, strongly-typed envelope for all model completions."""

    content: T | str
    usage: TokenUsage
    route: str
    model_id: str
    provider: str
    latency_ms: float
    cost_usd: float | None = None
    retry_count: int = 0
    repair_attempts: int = 0
    fallback_used: bool = False
    primary_error_class: str | None = None


@dataclass
class EmbeddingBatchResult:
    """Strongly-typed envelope for batched L2-normalized embedding responses (ADR 008)."""

    embeddings: list[list[float]]
    model: str
    dim: int
    task_type: EmbeddingTaskType
    batch_count: int
    token_estimate: int
    latency_ms: float
    provider: str = "gemini"
    retry_count: int = 0


# -------------------------------------------------------------------------
# Offline In-Memory Trace Sink
# -------------------------------------------------------------------------
class InMemoryTraceSink:
    """
    Offline in-memory trace sink.
    Captures usage-only trace dictionaries during testing and fake-mode operations
    without initializing background threads or external network calls.
    """

    def __init__(self) -> None:
        self.traces: list[dict[str, Any]] = []

    def trace(
        self,
        name: str,
        metadata: dict[str, Any],
        input: str,
        output: str,
    ) -> None:
        self.traces.append(
            {
                "name": name,
                "metadata": metadata,
                "input": input,
                "output": output,
            }
        )

    def clear(self) -> None:
        self.traces.clear()


# -------------------------------------------------------------------------
# Central Model Gateway Class
# -------------------------------------------------------------------------
class ModelGateway:
    """
    Provider-neutral AI gateway with route-based model dispatch,
    bounded retries, structured output repair, and privacy-preserving tracing.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.timeout = settings.MODEL_GATEWAY_TIMEOUT_SECONDS
        self.max_retries = (
            settings.MODEL_GATEWAY_MAX_RETRIES
        )  # Default 2 retries (3 attempts total)
        self.base_delay = settings.MODEL_GATEWAY_RETRY_BASE_DELAY
        self.trace_sink = InMemoryTraceSink()
        self._clock = clock
        self._circuits: dict[str, _TierCircuitBreaker] = {
            ModelRoute.CHEAP.value: _TierCircuitBreaker(clock=clock),
            ModelRoute.STRONG.value: _TierCircuitBreaker(clock=clock),
            ModelRoute.REASONING.value: _TierCircuitBreaker(clock=clock),
        }

    def set_clock(self, clock: Callable[[], float]) -> None:
        """Replaces the monotonic clock used by per-tier circuit breakers (for deterministic tests)."""
        self._clock = clock
        for breaker in self._circuits.values():
            breaker._clock = clock

    def reset_circuits(self) -> None:
        """Resets all per-tier primary circuit breakers back to the closed state."""
        for breaker in self._circuits.values():
            breaker.reset()

    def get_circuit_state(self, route: str | ModelRoute) -> Literal["closed", "open", "half_open"]:
        """Returns the current circuit-breaker state for a failover-eligible route tier."""
        route_str = str(route.value if isinstance(route, ModelRoute) else route).lower().strip()
        breaker = self._circuits.get(route_str)
        if breaker is None:
            return "closed"
        return breaker.state()

    def resolve_fallback_route(self, route: str | ModelRoute) -> tuple[str, str, str] | None:
        """
        Resolves the optional secondary fallback `(provider, model_id, api_key)` trio for a tier.
        `ModelRoute.PRIVATE` is unconditionally excluded from failover (ADR 007 & ADR 018).
        """
        route_str = str(route.value if isinstance(route, ModelRoute) else route).lower().strip()
        if route_str == ModelRoute.PRIVATE.value:
            return None

        trio_map: dict[str, tuple[str | None, str | None, str | None]] = {
            ModelRoute.CHEAP.value: (
                settings.CHEAP_FALLBACK_PROVIDER,
                settings.CHEAP_FALLBACK_MODEL_ID,
                settings.CHEAP_FALLBACK_API_KEY,
            ),
            ModelRoute.STRONG.value: (
                settings.STRONG_FALLBACK_PROVIDER,
                settings.STRONG_FALLBACK_MODEL_ID,
                settings.STRONG_FALLBACK_API_KEY,
            ),
            ModelRoute.REASONING.value: (
                settings.REASONING_FALLBACK_PROVIDER,
                settings.REASONING_FALLBACK_MODEL_ID,
                settings.REASONING_FALLBACK_API_KEY,
            ),
        }
        trio = trio_map.get(route_str)
        if trio is None:
            return None
        provider, model_id, api_key = trio
        if (
            provider
            and provider.strip()
            and model_id
            and model_id.strip()
            and api_key
            and api_key.strip()
        ):
            return provider.strip(), model_id.strip(), api_key.strip()
        return None

    def resolve_route(self, route: str | ModelRoute) -> tuple[str, str, str | None, str | None]:
        """
        Resolves provider, model ID, API key, and optional endpoint for a given route.
        Enforces strict fail-closed boundary for the 'private' route.
        """
        route_str = str(route.value if isinstance(route, ModelRoute) else route).lower().strip()

        if route_str == ModelRoute.CHEAP.value:
            if settings.USE_FAKE_INTEGRATIONS:
                provider = settings.CHEAP_MODEL_PROVIDER or "fake"
                model_id = settings.CHEAP_MODEL_ID or "fake-cheap-model"
            else:
                if not settings.CHEAP_MODEL_PROVIDER or not settings.CHEAP_MODEL_ID:
                    raise ModelRouteUnavailableError(
                        "Cheap model route is not configured in environment "
                        "(CHEAP_MODEL_PROVIDER or CHEAP_MODEL_ID missing)."
                    )
                provider = settings.CHEAP_MODEL_PROVIDER
                model_id = settings.CHEAP_MODEL_ID
            api_key = settings.CHEAP_MODEL_API_KEY
            endpoint = None

        elif route_str == ModelRoute.STRONG.value:
            if settings.USE_FAKE_INTEGRATIONS:
                provider = settings.STRONG_MODEL_PROVIDER or "fake"
                model_id = settings.STRONG_MODEL_ID or "fake-strong-model"
            else:
                if not settings.STRONG_MODEL_PROVIDER or not settings.STRONG_MODEL_ID:
                    raise ModelRouteUnavailableError(
                        "Strong model route is not configured in environment "
                        "(STRONG_MODEL_PROVIDER or STRONG_MODEL_ID missing)."
                    )
                provider = settings.STRONG_MODEL_PROVIDER
                model_id = settings.STRONG_MODEL_ID
            api_key = settings.STRONG_MODEL_API_KEY
            endpoint = None

        elif route_str == ModelRoute.REASONING.value:
            if settings.USE_FAKE_INTEGRATIONS:
                provider = settings.REASONING_MODEL_PROVIDER or "fake"
                model_id = settings.REASONING_MODEL_ID or "fake-reasoning-model"
            else:
                if not settings.REASONING_MODEL_PROVIDER or not settings.REASONING_MODEL_ID:
                    raise ModelRouteUnavailableError(
                        "Reasoning model route is not configured in environment "
                        "(REASONING_MODEL_PROVIDER or REASONING_MODEL_ID missing)."
                    )
                provider = settings.REASONING_MODEL_PROVIDER
                model_id = settings.REASONING_MODEL_ID
            api_key = settings.REASONING_MODEL_API_KEY
            endpoint = None

        elif route_str == ModelRoute.PRIVATE.value:
            # Genuinely Fail-Closed Privacy Boundary (ADR 003 & ADR 007):
            # Requires approved PRIVATE_MODEL_PROVIDER, PRIVATE_MODEL_ID, and PRIVATE_MODEL_ENDPOINT
            if (
                not settings.PRIVATE_MODEL_PROVIDER
                or not settings.PRIVATE_MODEL_ID
                or not settings.PRIVATE_MODEL_ENDPOINT
            ):
                raise ModelRouteUnavailableError(
                    "Private model route is not configured or unavailable. "
                    "Requires approved PRIVATE_MODEL_PROVIDER, PRIVATE_MODEL_ID, and PRIVATE_MODEL_ENDPOINT. "
                    "Real sensitive HR data cannot be routed to external public or free-tier APIs."
                )
            provider = settings.PRIVATE_MODEL_PROVIDER
            model_id = settings.PRIVATE_MODEL_ID
            api_key = settings.PRIVATE_MODEL_API_KEY
            endpoint = settings.PRIVATE_MODEL_ENDPOINT

        else:
            raise ValueError(
                f"Unknown model route: '{route}'. Allowed routes: 'cheap', 'strong', 'reasoning', 'private'."
            )

        return provider, model_id, api_key, endpoint

    @staticmethod
    def resolve_embedding_model(model: str | None = None) -> str:
        """
        Resolves the authoritative Stage 5 embedding model identifier (ADR 008).
        Normalizes legacy Stage 1 `.env` placeholder `'gemini-embedding-2'` to
        `'gemini-embedding-001'` while preserving explicit custom overrides (e.g. `'bge-m3'`).
        """
        candidate = (model or settings.EMBEDDING_MODEL or "").strip()
        if not candidate or candidate == "gemini-embedding-2":
            return DEFAULT_STAGE5_EMBEDDING_MODEL
        return candidate

    async def embed_texts(
        self,
        texts: list[str],
        *,
        task_type: EmbeddingTaskType,
        tenant_id: str,
        model: str | None = None,
        dim: int = 768,
        route: str | ModelRoute | None = None,
    ) -> EmbeddingBatchResult:
        """
        Generates L2-normalized embeddings for `texts` in batches of `EMBEDDING_BATCH_SIZE`:
        - Supports `RETRIEVAL_DOCUMENT` (chunk indexing) and `RETRIEVAL_QUERY` (search).
        - Reserves a fail-closed `'private'` (`bge-m3`) route stub for on-prem VPC deployments.
        - Routes to deterministic bilingual fake embedder when `USE_FAKE_INTEGRATIONS=True`
          or `ENVIRONMENT == 'test'`.
        - Calls Gemini `batchEmbedContents` (`outputDimensionality=dim`) in live mode.
        - Applies mandatory `l2_normalize()` and records usage-only telemetry.
        """
        if task_type not in ("RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"):
            raise ValueError(
                f"Invalid embedding task_type '{task_type}'. "
                "Expected 'RETRIEVAL_DOCUMENT' or 'RETRIEVAL_QUERY'."
            )
        if dim <= 0:
            raise ValueError(f"Embedding dimension must be positive, got {dim}.")

        route_str = (
            str(route.value if isinstance(route, ModelRoute) else route).lower().strip()
            if route is not None
            else ""
        )
        resolved_model = self.resolve_embedding_model(model)

        # Reserved fail-closed "private" route stub (bge-m3 on-prem VPC endpoint, ADR 007 & ADR 008)
        if route_str == ModelRoute.PRIVATE.value or resolved_model == PRIVATE_EMBEDDING_MODEL_ID:
            if not settings.PRIVATE_MODEL_ENDPOINT:
                raise ModelRouteUnavailableError(
                    "Private embedding route ('bge-m3') is not configured or unavailable. "
                    "Requires PRIVATE_MODEL_ENDPOINT; never falls back to public Gemini APIs."
                )
            resolved_model = PRIVATE_EMBEDDING_MODEL_ID
            provider = settings.PRIVATE_MODEL_PROVIDER or "private"
        else:
            provider = (
                "fake"
                if (
                    settings.USE_FAKE_INTEGRATIONS or settings.ENVIRONMENT.strip().lower() == "test"
                )
                else "gemini"
            )

        if not texts:
            return EmbeddingBatchResult(
                embeddings=[],
                model=resolved_model,
                dim=dim,
                task_type=task_type,
                batch_count=0,
                token_estimate=0,
                latency_ms=0.0,
                provider=provider,
                retry_count=0,
            )

        batch_size = max(1, int(settings.EMBEDDING_BATCH_SIZE or 32))
        batches = [texts[i : i + batch_size] for i in range(0, len(texts), batch_size)]

        all_embeddings: list[list[float]] = []
        total_retries = 0
        start_time = time.perf_counter()

        with observe_gateway_call(
            name="model_gateway.embed_texts",
            as_type="embedding",
            model=resolved_model,
            metadata={
                "route": route_str or "embedding",
                "model_id": resolved_model,
                "provider": provider,
            },
        ) as obs:
            for batch in batches:
                batch_vecs, retries = await self._embed_batch_with_retries(
                    batch=batch,
                    task_type=task_type,
                    model=resolved_model,
                    dim=dim,
                    provider=provider,
                )
                total_retries += retries
                for raw_vec in batch_vecs:
                    if len(raw_vec) != dim:
                        raise ModelProviderError(
                            f"Embedding dimension mismatch: expected {dim}, got {len(raw_vec)}."
                        )
                    norm_vec = l2_normalize(raw_vec)
                    all_embeddings.append(norm_vec)

            latency_ms = (time.perf_counter() - start_time) * 1000.0
            token_estimate = sum(max(1, len(t.split()) * 2) for t in texts)
            obs.record_success(
                model=resolved_model,
                usage_details={"input": token_estimate, "output": 0, "total": token_estimate},
                metadata={
                    "route": route_str or "embedding",
                    "model_id": resolved_model,
                    "provider": provider,
                    "latency_ms": round(latency_ms, 2),
                    "retry_count": total_retries,
                    "status": "success",
                },
            )

        # Record privacy-preserving usage-only telemetry (zero raw text logged)
        self.trace_sink.trace(
            name="model_gateway_embed",
            metadata={
                "route": route_str or "embedding",
                "model_id": resolved_model,
                "provider": provider,
                "dim": dim,
                "task_type": task_type,
                "batch_count": len(batches),
                "text_count": len(texts),
                "token_estimate": token_estimate,
                "tenant_id": str(tenant_id),
                "latency_ms": latency_ms,
                "retry_count": total_retries,
                "privacy_mode": "usage_only_redacted",
            },
            input="[REDACTED_PRIVACY_BOUNDARY: Usage-only tracing mode active]",
            output="[REDACTED_PRIVACY_BOUNDARY: Usage-only tracing mode active]",
        )

        return EmbeddingBatchResult(
            embeddings=all_embeddings,
            model=resolved_model,
            dim=dim,
            task_type=task_type,
            batch_count=len(batches),
            token_estimate=token_estimate,
            latency_ms=latency_ms,
            provider=provider,
            retry_count=total_retries,
        )

    async def _embed_batch_with_retries(
        self,
        *,
        batch: list[str],
        task_type: EmbeddingTaskType,
        model: str,
        dim: int,
        provider: str,
    ) -> tuple[list[list[float]], int]:
        """Executes a single embedding batch with bounded retries for transient errors."""
        attempts = 0
        max_attempts = 1 + self.max_retries
        use_fake = (
            settings.USE_FAKE_INTEGRATIONS
            or settings.ENVIRONMENT.strip().lower() == "test"
            or provider == "fake"
        )

        while attempts < max_attempts:
            attempts += 1
            try:
                if use_fake:
                    vecs = await fake_model_provider.embed_texts(
                        batch,
                        task_type=task_type,
                        model=model,
                        dim=dim,
                    )
                    return vecs, attempts - 1

                import httpx

                api_key = settings.EMBEDDING_MODEL_API_KEY or settings.GOOGLE_API_KEY
                if not api_key:
                    raise ModelRouteUnavailableError(
                        "Embedding API key is not configured "
                        "(EMBEDDING_MODEL_API_KEY or GOOGLE_API_KEY missing)."
                    )

                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:batchEmbedContents"
                )
                payload = {
                    "requests": [
                        {
                            "model": f"models/{model}",
                            "content": {"parts": [{"text": t}]},
                            "taskType": task_type,
                            "outputDimensionality": dim,
                        }
                        for t in batch
                    ]
                }
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.post(
                        url,
                        params={"key": api_key},
                        json=payload,
                    )
                if resp.status_code == 429:
                    raise ModelRateLimitError(f"Gemini embedding rate limit 429: {resp.text}")
                if resp.status_code >= 500:
                    raise RuntimeError(f"Service unavailable ({resp.status_code}): {resp.text}")
                if resp.status_code >= 400:
                    raise ModelProviderError(
                        f"Gemini embedding error ({resp.status_code}): {resp.text}"
                    )
                body = resp.json()
                raw_embeddings = [
                    [float(v) for v in item.get("values", [])]
                    for item in body.get("embeddings", [])
                ]
                if len(raw_embeddings) != len(batch):
                    raise ModelProviderError(
                        f"Expected {len(batch)} embeddings from provider, got {len(raw_embeddings)}."
                    )
                return raw_embeddings, attempts - 1

            except TimeoutError as exc:
                if attempts >= max_attempts:
                    raise ModelTimeoutError(
                        f"Embedding request timed out after {attempts} attempts."
                    ) from exc
            except ModelRouteUnavailableError:
                raise
            except Exception as exc:
                err_str = str(exc).lower()
                is_rate_limit = (
                    isinstance(exc, ModelRateLimitError)
                    or "429" in err_str
                    or "rate limit" in err_str
                )
                is_transient = (
                    is_rate_limit
                    or "503" in err_str
                    or "service unavailable" in err_str
                    or "connection" in err_str
                )
                if not is_transient:
                    if isinstance(exc, ModelProviderError):
                        raise
                    raise ModelProviderError(
                        f"Non-transient embedding provider error: {exc}"
                    ) from exc
                if attempts >= max_attempts:
                    if is_rate_limit:
                        raise ModelRateLimitError(
                            f"Embedding rate limit exceeded after {attempts} attempts: {exc}"
                        ) from exc
                    raise ModelProviderError(
                        f"Transient embedding error persisted after {attempts} attempts: {exc}"
                    ) from exc

            jitter = random.uniform(0.001, 0.005)
            backoff_delay = (self.base_delay * (2 ** (attempts - 1))) + jitter
            await asyncio.sleep(backoff_delay)

        raise ModelGatewayError("Embedding batch failed after maximum retry attempts.")

    async def generate(
        self,
        prompt: str,
        route: str | ModelRoute = ModelRoute.CHEAP,
        system_instruction: str | None = None,
        temperature: float = 0.2,
        allow_fallback: bool = True,
    ) -> ModelResponse[str]:
        """Executes a plain-text model generation with bounded retries and optional failover."""
        route_name = str(route.value if isinstance(route, ModelRoute) else route).lower().strip()
        provider, model_id, api_key, endpoint = self.resolve_route(route)
        full_prompt = (
            f"System: {system_instruction}\nUser: {prompt}" if system_instruction else prompt
        )
        can_fallback = (
            allow_fallback
            and _fallback_enabled_ctx.get()
            and route_name != ModelRoute.PRIVATE.value
        )
        fallback_trio = self.resolve_fallback_route(route_name) if can_fallback else None
        breaker = self._circuits.get(route_name) if fallback_trio is not None else None

        actual_provider = provider
        actual_model_id = model_id
        fallback_used = False
        primary_error_class: str | None = None
        primary_failure_exc: BaseException | None = None

        with observe_gateway_call(
            name="model_gateway.generate",
            as_type="generation",
            model=model_id,
            metadata={
                "route": route_name,
                "model_id": model_id,
                "provider": provider,
                "fallback_used": False,
            },
        ) as obs:
            try_primary = True
            is_half_open_probe = False
            if breaker is not None:
                try_primary, is_half_open_probe = await breaker.acquire_primary()

            result_tuple: tuple[str, TokenUsage, float, float | None, int] | None = None
            if try_primary:
                try:
                    result_tuple = await self._execute_with_retries(
                        prompt=full_prompt,
                        route=route_name,
                        provider=provider,
                        model_id=model_id,
                        api_key=api_key,
                        endpoint=endpoint,
                        temperature=temperature,
                        system_instruction=system_instruction,
                        user_prompt=prompt if system_instruction else None,
                        max_retries_override=0 if is_half_open_probe else None,
                    )
                    if breaker is not None:
                        await breaker.record_success()
                except Exception as primary_exc:
                    if fallback_trio is None or not _is_failover_eligible_error(primary_exc):
                        if breaker is not None and is_half_open_probe:
                            await breaker.release_probe_without_tripping()
                        raise
                    assert breaker is not None
                    await breaker.record_transient_failure(
                        primary_exc,
                        threshold=settings.MODEL_PRIMARY_CIRCUIT_THRESHOLD,
                        cooldown_seconds=settings.MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS,
                        was_half_open_probe=is_half_open_probe,
                    )
                    primary_error_class = type(primary_exc).__name__
                    primary_failure_exc = primary_exc
            else:
                primary_error_class = "CircuitOpen"

            if result_tuple is None:
                assert fallback_trio is not None
                fb_provider, fb_model_id, fb_api_key = fallback_trio
                try:
                    result_tuple = await self._execute_with_retries(
                        prompt=full_prompt,
                        route=route_name,
                        provider=fb_provider,
                        model_id=fb_model_id,
                        api_key=fb_api_key,
                        endpoint=None,
                        temperature=temperature,
                        system_instruction=system_instruction,
                        user_prompt=prompt if system_instruction else None,
                        max_retries_override=settings.MODEL_FALLBACK_MAX_RETRIES,
                    )
                except Exception as fb_exc:
                    if primary_failure_exc is not None:
                        _annotate_fallback_failure(
                            primary_failure_exc,
                            fallback_exc=fb_exc,
                            fallback_provider=fb_provider,
                            fallback_model_id=fb_model_id,
                        )
                        raise primary_failure_exc from fb_exc
                    assert breaker is not None
                    err_cls = breaker.last_error_cls
                    circuit_err = (
                        err_cls(
                            "Primary circuit open and fallback provider failed.",
                            is_transient=True,
                        )
                        if err_cls is ModelProviderError
                        else err_cls("Primary circuit open and fallback provider failed.")
                    )
                    _annotate_fallback_failure(
                        circuit_err,
                        fallback_exc=fb_exc,
                        fallback_provider=fb_provider,
                        fallback_model_id=fb_model_id,
                        circuit_open=True,
                    )
                    raise circuit_err from fb_exc

                actual_provider = fb_provider
                actual_model_id = fb_model_id
                fallback_used = True

            content, usage, latency_ms, cost_usd, retries = result_tuple
            obs_meta: dict[str, Any] = {
                "route": route_name,
                "model_id": actual_model_id,
                "provider": actual_provider,
                "latency_ms": round(latency_ms, 2),
                "retry_count": retries,
                "status": "success",
                "fallback_used": fallback_used,
            }
            if primary_error_class is not None:
                obs_meta["primary_error_class"] = primary_error_class
            obs.record_success(
                model=actual_model_id,
                usage_details={
                    "input": usage.prompt_tokens,
                    "output": usage.completion_tokens,
                    "total": usage.total_tokens,
                },
                cost_usd=cost_usd,
                metadata=obs_meta,
            )

        self._record_trace(
            route=route_name,
            model_id=actual_model_id,
            provider=actual_provider,
            usage=usage,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            status="success",
            retry_count=retries,
            fallback_used=fallback_used,
            primary_error_class=primary_error_class,
        )

        return ModelResponse(
            content=content,
            usage=usage,
            route=route_name,
            model_id=actual_model_id,
            provider=actual_provider,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            retry_count=retries,
            repair_attempts=0,
            fallback_used=fallback_used,
            primary_error_class=primary_error_class,
        )

    async def _run_structured_output_on_provider(
        self,
        *,
        schema: type[T],
        prompt: str,
        sys_prompt: str,
        structured_prompt: str,
        schema_json: str,
        route_name: str,
        provider: str,
        model_id: str,
        api_key: str | None,
        endpoint: str | None,
        max_retries_override: int | None = None,
    ) -> tuple[T, TokenUsage, float, float | None, int, int, str]:
        """Executes structured output + at most 1 repair attempt against one provider."""
        raw_output, usage, latency_ms, cost_usd, retries = await self._execute_with_retries(
            prompt=structured_prompt,
            route=route_name,
            provider=provider,
            model_id=model_id,
            api_key=api_key,
            endpoint=endpoint,
            schema=schema,
            system_instruction=sys_prompt,
            user_prompt=f"INPUT:\n{prompt}",
            max_retries_override=max_retries_override,
        )

        try:
            validated = schema.model_validate_json(self._extract_json_snippet(raw_output))
            return validated, usage, latency_ms, cost_usd, retries, 0, "success"
        except (ValidationError, json.JSONDecodeError, ValueError) as initial_err:
            validation_error_str = str(initial_err)
            logger.warning(
                f"Initial structured output validation failed ({initial_err}). Initiating single repair attempt."
            )

        wrapped_raw_output = wrap_untrusted_text(raw_output, label="document")
        repair_sys_instruction = (
            f"REPAIR ATTEMPT: Your previous JSON response failed validation against the required schema.\n\n"
            f"VALIDATION ERROR:\n{validation_error_str}\n\n"
            f"REQUIRED JSON SCHEMA:\n{schema_json}\n\n"
            f"CORRECTION INSTRUCTION: Correct all issues and return ONLY a valid JSON object matching the schema."
        )
        repair_prompt = (
            f"REPAIR ATTEMPT: Your previous JSON response failed validation against the required schema.\n\n"
            f"VALIDATION ERROR:\n{validation_error_str}\n\n"
            f"PREVIOUS INVALID OUTPUT:\n{wrapped_raw_output}\n\n"
            f"REQUIRED JSON SCHEMA:\n{schema_json}\n\n"
            f"CORRECTION INSTRUCTION: Correct all issues and return ONLY a valid JSON object matching the schema."
        )

        (
            repaired_output,
            rep_usage,
            rep_latency,
            rep_cost,
            rep_retries,
        ) = await self._execute_with_retries(
            prompt=repair_prompt,
            route=route_name,
            provider=provider,
            model_id=model_id,
            api_key=api_key,
            endpoint=endpoint,
            schema=schema,
            system_instruction=repair_sys_instruction,
            user_prompt=f"PREVIOUS INVALID OUTPUT:\n{wrapped_raw_output}",
            max_retries_override=max_retries_override,
        )

        total_usage = TokenUsage(
            prompt_tokens=usage.prompt_tokens + rep_usage.prompt_tokens,
            completion_tokens=usage.completion_tokens + rep_usage.completion_tokens,
            total_tokens=usage.total_tokens + rep_usage.total_tokens,
        )
        total_latency = latency_ms + rep_latency

        if cost_usd is not None and rep_cost is not None:
            total_cost: float | None = cost_usd + rep_cost
        elif cost_usd is not None:
            total_cost = cost_usd
        elif rep_cost is not None:
            total_cost = rep_cost
        else:
            total_cost = None

        try:
            repaired_validated = schema.model_validate_json(
                self._extract_json_snippet(repaired_output)
            )
            return (
                repaired_validated,
                total_usage,
                total_latency,
                total_cost,
                retries + rep_retries,
                1,
                "repaired_success",
            )
        except (ValidationError, json.JSONDecodeError, ValueError) as repair_err:
            logger.error(
                f"Structured output repair failed ({repair_err}). Failing closed with ModelValidationError."
            )
            self._record_trace(
                route=route_name,
                model_id=model_id,
                provider=provider,
                usage=total_usage,
                latency_ms=total_latency,
                cost_usd=total_cost,
                status="repair_failed",
                retry_count=retries + rep_retries,
            )
            raise ModelValidationError(
                f"Model output failed validation after repair cycle: {repair_err}",
                original_output=raw_output,
                repaired_output=repaired_output,
            ) from repair_err

    async def structured_output(
        self,
        schema: type[T],
        prompt: str,
        route: str | ModelRoute = ModelRoute.CHEAP,
        system_instruction: str | None = None,
        allow_fallback: bool = True,
    ) -> ModelResponse[T]:
        """
        Executes structured generation enforcing Pydantic schema validation.
        Conducts exactly ONE repair attempt per approved provider and supports
        transient-only failover to an approved secondary tier provider (ADR 018).
        """
        route_name = str(route.value if isinstance(route, ModelRoute) else route).lower().strip()
        provider, model_id, api_key, endpoint = self.resolve_route(route)

        schema_json = json.dumps(schema.model_json_schema(), indent=2)
        sys_prompt = (
            f"{system_instruction or 'You are an objective structured data extractor.'}\n\n"
            f"REQUIRED JSON SCHEMA:\n{schema_json}\n\n"
            f"CRITICAL INSTRUCTION: Return ONLY a valid JSON object strictly conforming to the schema above. "
            f"Do not include markdown fences, comments, or extra text."
        )
        structured_prompt = f"{sys_prompt}\n\nINPUT:\n{prompt}"

        can_fallback = (
            allow_fallback
            and _fallback_enabled_ctx.get()
            and route_name != ModelRoute.PRIVATE.value
        )
        fallback_trio = self.resolve_fallback_route(route_name) if can_fallback else None
        breaker = self._circuits.get(route_name) if fallback_trio is not None else None

        actual_provider = provider
        actual_model_id = model_id
        fallback_used = False
        primary_error_class: str | None = None
        primary_failure_exc: BaseException | None = None

        with observe_gateway_call(
            name="model_gateway.structured_output",
            as_type="generation",
            model=model_id,
            metadata={
                "route": route_name,
                "model_id": model_id,
                "provider": provider,
                "fallback_used": False,
            },
        ) as obs:
            try_primary = True
            is_half_open_probe = False
            if breaker is not None:
                try_primary, is_half_open_probe = await breaker.acquire_primary()

            outcome: tuple[T, TokenUsage, float, float | None, int, int, str] | None = None
            if try_primary:
                try:
                    outcome = await self._run_structured_output_on_provider(
                        schema=schema,
                        prompt=prompt,
                        sys_prompt=sys_prompt,
                        structured_prompt=structured_prompt,
                        schema_json=schema_json,
                        route_name=route_name,
                        provider=provider,
                        model_id=model_id,
                        api_key=api_key,
                        endpoint=endpoint,
                        max_retries_override=0 if is_half_open_probe else None,
                    )
                    if breaker is not None:
                        await breaker.record_success()
                except Exception as primary_exc:
                    if fallback_trio is None or not _is_failover_eligible_error(primary_exc):
                        if breaker is not None and is_half_open_probe:
                            await breaker.release_probe_without_tripping()
                        raise
                    assert breaker is not None
                    await breaker.record_transient_failure(
                        primary_exc,
                        threshold=settings.MODEL_PRIMARY_CIRCUIT_THRESHOLD,
                        cooldown_seconds=settings.MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS,
                        was_half_open_probe=is_half_open_probe,
                    )
                    primary_error_class = type(primary_exc).__name__
                    primary_failure_exc = primary_exc
            else:
                primary_error_class = "CircuitOpen"

            if outcome is None:
                assert fallback_trio is not None
                fb_provider, fb_model_id, fb_api_key = fallback_trio
                try:
                    outcome = await self._run_structured_output_on_provider(
                        schema=schema,
                        prompt=prompt,
                        sys_prompt=sys_prompt,
                        structured_prompt=structured_prompt,
                        schema_json=schema_json,
                        route_name=route_name,
                        provider=fb_provider,
                        model_id=fb_model_id,
                        api_key=fb_api_key,
                        endpoint=None,
                        max_retries_override=settings.MODEL_FALLBACK_MAX_RETRIES,
                    )
                except Exception as fb_exc:
                    if primary_failure_exc is not None:
                        _annotate_fallback_failure(
                            primary_failure_exc,
                            fallback_exc=fb_exc,
                            fallback_provider=fb_provider,
                            fallback_model_id=fb_model_id,
                        )
                        raise primary_failure_exc from fb_exc
                    assert breaker is not None
                    err_cls = breaker.last_error_cls
                    circuit_err = (
                        err_cls(
                            "Primary circuit open and fallback provider failed.",
                            is_transient=True,
                        )
                        if err_cls is ModelProviderError
                        else err_cls("Primary circuit open and fallback provider failed.")
                    )
                    _annotate_fallback_failure(
                        circuit_err,
                        fallback_exc=fb_exc,
                        fallback_provider=fb_provider,
                        fallback_model_id=fb_model_id,
                        circuit_open=True,
                    )
                    raise circuit_err from fb_exc

                actual_provider = fb_provider
                actual_model_id = fb_model_id
                fallback_used = True

            (
                validated_content,
                total_usage,
                total_latency,
                total_cost,
                total_retries,
                repair_attempts,
                status_label,
            ) = outcome

            obs_meta: dict[str, Any] = {
                "route": route_name,
                "model_id": actual_model_id,
                "provider": actual_provider,
                "latency_ms": round(total_latency, 2),
                "retry_count": total_retries,
                "status": status_label,
                "fallback_used": fallback_used,
            }
            if primary_error_class is not None:
                obs_meta["primary_error_class"] = primary_error_class
            obs.record_success(
                model=actual_model_id,
                usage_details={
                    "input": total_usage.prompt_tokens,
                    "output": total_usage.completion_tokens,
                    "total": total_usage.total_tokens,
                },
                cost_usd=total_cost,
                metadata=obs_meta,
            )
            self._record_trace(
                route=route_name,
                model_id=actual_model_id,
                provider=actual_provider,
                usage=total_usage,
                latency_ms=total_latency,
                cost_usd=total_cost,
                status=status_label,
                retry_count=total_retries,
                fallback_used=fallback_used,
                primary_error_class=primary_error_class,
            )
            return ModelResponse(
                content=validated_content,
                usage=total_usage,
                route=route_name,
                model_id=actual_model_id,
                provider=actual_provider,
                latency_ms=total_latency,
                cost_usd=total_cost,
                retry_count=total_retries,
                repair_attempts=repair_attempts,
                fallback_used=fallback_used,
                primary_error_class=primary_error_class,
            )

    async def _execute_with_retries(
        self,
        prompt: str,
        route: str,
        provider: str,
        model_id: str,
        api_key: str | None = None,
        endpoint: str | None = None,
        temperature: float = 0.2,
        schema: type[BaseModel] | None = None,
        system_instruction: str | None = None,
        user_prompt: str | None = None,
        max_retries_override: int | None = None,
    ) -> tuple[str, TokenUsage, float, float | None, int]:
        """
        Executes the low-level provider call with bounded exponential retries.
        - Maximum 3 total provider attempts (1 initial attempt + up to 2 retries by default).
        - Retries apply strictly to transient errors (HTTP 429, 5xx, connection timeouts).
        - Non-transient errors (HTTP 400, 401, 403, 404, safety refusals) fail immediately on attempt 1.
        - Unknown model costs are represented strictly as None.
        """
        attempts = 0
        effective_max_retries = (
            self.max_retries if max_retries_override is None else max(0, int(max_retries_override))
        )
        max_attempts = 1 + effective_max_retries
        last_error = None

        while attempts < max_attempts:
            attempts += 1
            start_time = time.perf_counter()

            try:
                if settings.USE_FAKE_INTEGRATIONS or provider == "fake":
                    # Execute via Deterministic Fake Provider (offline safe)
                    raw_text, p_tok, c_tok = await fake_model_provider.generate(
                        prompt=prompt,
                        route=route,
                        model_id=model_id,
                        timeout_seconds=self.timeout,
                        schema=schema,
                    )
                    cost: float | None = None
                else:
                    # Execute via LiteLLM with strict system/user role separation
                    import litellm

                    litellm.telemetry = False

                    litellm_model = f"{provider}/{model_id}" if "/" not in model_id else model_id
                    if system_instruction and user_prompt is not None:
                        messages = [
                            {"role": "system", "content": system_instruction},
                            {"role": "user", "content": user_prompt},
                        ]
                    else:
                        messages = [{"role": "user", "content": prompt}]

                    litellm.drop_params = True
                    response = await asyncio.wait_for(
                        litellm.acompletion(
                            model=litellm_model,
                            messages=messages,
                            api_key=api_key,
                            api_base=endpoint,
                            temperature=temperature,
                            drop_params=True,
                        ),
                        timeout=self.timeout,
                    )
                    raw_text = response.choices[0].message.content
                    p_tok = response.usage.prompt_tokens
                    c_tok = response.usage.completion_tokens
                    cost = getattr(response, "_response_cost", None)
                    if cost is None:
                        cost = estimate_model_cost_usd(model_id, p_tok, c_tok)

                latency_ms = (time.perf_counter() - start_time) * 1000.0
                usage = TokenUsage(
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=p_tok + c_tok,
                )
                return raw_text, usage, latency_ms, cost, attempts - 1

            except TimeoutError as exc:
                last_error = exc
                logger.warning(f"Model request timeout (attempt {attempts}/{max_attempts}): {exc}")
                if attempts >= max_attempts:
                    raise ModelTimeoutError(
                        f"Model request timed out after {attempts} attempts ({self.timeout}s limit)."
                    ) from exc

            except Exception as exc:
                is_rate_limit, is_transient = _classify_provider_error(exc)

                if not is_transient:
                    # Non-transient permanent error (400, 401, 403, 404, safety refusal, bad argument)
                    # Fail immediately without retrying
                    logger.error(
                        f"Non-transient model error on attempt {attempts}: {exc}. Failing immediately."
                    )
                    raise ModelProviderError(
                        f"Non-transient model provider error: {exc}",
                        is_transient=False,
                    ) from exc

                # Transient error handling
                last_error = exc
                if is_rate_limit:
                    logger.warning(
                        f"Model rate limit exceeded (attempt {attempts}/{max_attempts}): {exc}"
                    )
                    if attempts >= max_attempts:
                        raise ModelRateLimitError(
                            f"Rate limit exceeded after {attempts} attempts: {exc}"
                        ) from exc
                else:
                    logger.warning(
                        f"Transient provider error (attempt {attempts}/{max_attempts}): {exc}"
                    )
                    if attempts >= max_attempts:
                        raise ModelProviderError(
                            f"Transient provider error persisted after {attempts} attempts: {exc}",
                            is_transient=True,
                        ) from exc

            # Bounded backoff with jitter before retry
            jitter = random.uniform(0.001, 0.005)
            backoff_delay = (self.base_delay * (2 ** (attempts - 1))) + jitter
            await asyncio.sleep(backoff_delay)

        raise ModelGatewayError(f"Request failed after {attempts} attempts: {last_error}")

    def _extract_json_snippet(self, text: str) -> str:
        """Extracts JSON block from potential markdown code fences."""
        s = text.strip()
        if s.startswith("```json"):
            s = s[7:]
        elif s.startswith("```"):
            s = s[3:]
        s = s.removesuffix("```")
        return s.strip()

    def _record_trace(
        self,
        route: str,
        model_id: str,
        provider: str,
        usage: TokenUsage,
        latency_ms: float,
        cost_usd: float | None,
        status: str,
        retry_count: int,
        fallback_used: bool = False,
        primary_error_class: str | None = None,
    ) -> None:
        """
        Records privacy-preserving usage-only trace in InMemoryTraceSink and Langfuse.
        Strictly redacts prompts, candidate CVs, salaries, and outputs.
        """
        metadata: dict[str, Any] = {
            "route": route,
            "model_id": model_id,
            "provider": provider,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "latency_ms": latency_ms,
            "cost_usd": cost_usd,
            "status": status,
            "retry_count": retry_count,
            "fallback_used": fallback_used,
            "privacy_mode": "usage_only_redacted",
        }
        if primary_error_class is not None:
            metadata["primary_error_class"] = primary_error_class
        redacted_msg = "[REDACTED_PRIVACY_BOUNDARY: Usage-only tracing mode active]"

        # Always record in local in-memory trace sink (live OTel/Langfuse spans are handled by observe_gateway_call)
        self.trace_sink.trace(
            name="model_gateway_call",
            metadata=metadata,
            input=redacted_msg,
            output=redacted_msg,
        )


# Global Model Gateway singleton instance
model_gateway = ModelGateway()
