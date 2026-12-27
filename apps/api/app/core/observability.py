"""
AI Observability, Recursive Privacy Mask, Node Timing & pgvector Capability Probe
for Agentic HR Core (Sprint 3.4: P2-38, P2-11, P1-02; ADR 014).

Design invariants:
- Uses ONLY verified `langfuse==5.2.0` OpenTelemetry APIs (`start_as_current_observation`,
  `propagate_attributes`, `langfuse.langchain.CallbackHandler`, `flush`, `shutdown`).
- Zero top-level `langfuse` / `opentelemetry` imports: when tracing is disabled, request
  handling imports nothing from `langfuse`.
- Fail-safe privacy boundary (`redact_for_langfuse`): never raises, drops all raw prompts,
  answers, chunk text, emails, and non-allowlisted fields before trace/span emission.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

from sqlalchemy import text

from app.core.config import settings

if TYPE_CHECKING:
    from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult

logger = logging.getLogger("agentic_hr.observability")

_StateT = TypeVar("_StateT", bound=Mapping[str, Any])

REDACTED_VALUE = "[REDACTED]"
PRE_08_EXACT_SCAN_FLOOR = 50_000

ALLOWLISTED_LANGFUSE_KEYS: frozenset[str] = frozenset(
    {
        "route",
        "node",
        "topic_tag",
        "language",
        "model_tier",
        "status",
        "tool_name",
        "reformulate_count",
        "regen_count",
        "abstained",
        "verification_error_code",
        "retrieved_count",
        "relevant_count",
        "latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost_usd",
        "provider",
        "model_id",
        "retry_count",
        "search_mode",
        "vector_shortfall",
        "fallback_used",
        "primary_error_class",
    }
)

_SAFE_STATUS_CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_TRACE_METADATA_PREFIXES: tuple[str, ...] = (
    "langfuse.trace.metadata.",
    "langfuse.observation.metadata.",
)
_EXPLICIT_OTEL_DROP_ATTRS: frozenset[str] = frozenset(
    {
        "exception.message",
        "exception.stacktrace",
        "gen_ai.prompt",
        "gen_ai.completion",
    }
)

_client_lock = threading.Lock()
_active_langfuse_client: Any = None
_active_langfuse_public_key: str | None = None

_pgvector_lock = threading.Lock()
_pgvector_caps: PgVectorCapabilities | None = None


@dataclass(frozen=True)
class PgVectorCapabilities:
    """Cached pgvector extension capability metadata."""

    extversion: str | None
    parsed_version: tuple[int, int] | None
    supports_iterative_scan: bool

    def effective_exact_limit(self, configured_limit: int) -> int:
        base = max(0, int(configured_limit))
        if self.supports_iterative_scan:
            return base
        return max(base, PRE_08_EXACT_SCAN_FLOOR)


def parse_pgvector_version(extversion: str | None) -> tuple[int, int] | None:
    """Parses `extversion` (e.g. '0.8.0' or '0.7.4') into `(major, minor)`."""
    if not extversion or not isinstance(extversion, str):
        return None
    match = re.match(r"^\s*(\d+)\.(\d+)", extversion)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


class _AsyncExecutable(Protocol):
    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any: ...


async def probe_pgvector_version(db: _AsyncExecutable) -> PgVectorCapabilities:
    """Queries PostgreSQL for installed `vector` extension version and caches capabilities."""
    global _pgvector_caps
    raw_version: str | None = None
    try:
        res = await db.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        val = res.scalar()
        raw_version = str(val) if val is not None else None
    except Exception as exc:
        logger.warning("pgvector version probe failed (%s); assuming < 0.8.", type(exc).__name__)
        raw_version = None

    parsed = parse_pgvector_version(raw_version)
    supports_iter = parsed is not None and parsed >= (0, 8)
    caps = PgVectorCapabilities(
        extversion=raw_version,
        parsed_version=parsed,
        supports_iterative_scan=supports_iter,
    )
    with _pgvector_lock:
        _pgvector_caps = caps

    if supports_iter:
        logger.info("pgvector %s detected; hnsw.iterative_scan enabled.", raw_version)
    else:
        logger.warning(
            "pgvector version %s < 0.8.0 (or undetected); disabling hnsw.iterative_scan and "
            "raising exact-scan threshold to %d rows.",
            raw_version or "unknown",
            PRE_08_EXACT_SCAN_FLOOR,
        )
    return caps


async def probe_pgvector_on_startup() -> PgVectorCapabilities | None:
    """Non-fatal FastAPI lifespan startup probe for pgvector capabilities."""
    try:
        from app.db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            return await probe_pgvector_version(session)
    except Exception as exc:
        logger.warning("Startup pgvector capability check skipped (%s).", type(exc).__name__)
        return None


async def get_pgvector_capabilities(db: _AsyncExecutable) -> PgVectorCapabilities:
    """Returns cached pgvector capabilities, probing once via `db` if uninitialized."""
    with _pgvector_lock:
        cached = _pgvector_caps
    if cached is not None:
        return cached
    return await probe_pgvector_version(db)


def reset_pgvector_capabilities_for_tests() -> None:
    """Clears cached pgvector capabilities for deterministic unit tests."""
    global _pgvector_caps
    with _pgvector_lock:
        _pgvector_caps = None


def _is_safe_allowlisted_scalar(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= 128 and "@" not in value and "\n" not in value and "\r" not in value
    return False


def redact_for_langfuse(data: Any = None, **_kwargs: Any) -> Any:
    """
    Non-raising recursive privacy mask compatible with Langfuse 5.x `MaskFunction`
    (`mask(data=...)`) as well as direct positional calls.

    - Bare strings -> `"[REDACTED]"`
    - Dicts -> retain ONLY `ALLOWLISTED_LANGFUSE_KEYS` with safe scalar values; replace all other
      keys' values with `"[REDACTED]"`
    - Lists/tuples/sets -> `{"count": len(data)}`
    - Non-primitive objects -> `"[REDACTED]"`
    """
    try:
        if data is None or isinstance(data, (bool, int)):
            return data
        if isinstance(data, float):
            return data if math.isfinite(data) else REDACTED_VALUE
        if isinstance(data, str):
            return REDACTED_VALUE
        if isinstance(data, (list, tuple, set, frozenset)):
            return {"count": len(data)}
        if isinstance(data, Mapping):
            masked: dict[str, Any] = {}
            for raw_key, raw_val in data.items():
                key = str(raw_key)
                if key in ALLOWLISTED_LANGFUSE_KEYS and _is_safe_allowlisted_scalar(raw_val):
                    masked[key] = raw_val
                else:
                    masked[key] = REDACTED_VALUE
            return masked
        return REDACTED_VALUE
    except Exception:
        return REDACTED_VALUE


def _mask_otel_spans(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult | None:
    """
    Export-stage OpenTelemetry span scrubber ensuring zero raw prose, emails, or
    exception payloads leak via OTel span attributes or propagated metadata.
    """
    import json

    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches: dict[Any, OtelSpanPatch] = {}
    for identifier, span in params.spans.items():
        set_attrs: dict[str, str | bool | int | float] = {}
        delete_attrs: list[str] = []

        for key, value in span.attributes.items():
            if key in _EXPLICIT_OTEL_DROP_ATTRS:
                delete_attrs.append(key)
                continue

            if key == "langfuse.observation.status_message" and isinstance(value, str):
                if not _SAFE_STATUS_CLASS_RE.match(value):
                    set_attrs[key] = REDACTED_VALUE
                continue

            if key.startswith(_TRACE_METADATA_PREFIXES):
                meta_key = (
                    key.removeprefix("langfuse.trace.metadata.")
                    if key.startswith("langfuse.trace.metadata.")
                    else key.removeprefix("langfuse.observation.metadata.")
                )
                if meta_key == "tenant_id":
                    if isinstance(value, str):
                        try:
                            decoded = json.loads(value)
                        except json.JSONDecodeError:
                            decoded = value
                        if not _is_safe_allowlisted_scalar(decoded):
                            set_attrs[key] = json.dumps(REDACTED_VALUE)
                    continue
                if meta_key not in ALLOWLISTED_LANGFUSE_KEYS:
                    set_attrs[key] = json.dumps(REDACTED_VALUE)
                    continue
                if isinstance(value, str):
                    try:
                        decoded = json.loads(value)
                    except json.JSONDecodeError:
                        decoded = value
                    if not _is_safe_allowlisted_scalar(decoded):
                        set_attrs[key] = json.dumps(REDACTED_VALUE)

        if set_attrs or delete_attrs:
            patches[identifier] = OtelSpanPatch(
                set_attributes=set_attrs,
                delete_attributes=tuple(delete_attrs),
            )

    if not patches:
        return None
    return MaskOtelSpansResult(span_patches=patches)


def is_langfuse_enabled() -> bool:
    """Returns True strictly when live Langfuse tracing is configured and allowed."""
    return (
        bool(settings.LANGFUSE_TRACING_ENABLED)
        and not bool(settings.USE_FAKE_INTEGRATIONS)
        and bool(settings.LANGFUSE_PUBLIC_KEY and settings.LANGFUSE_PUBLIC_KEY.strip())
        and bool(settings.LANGFUSE_SECRET_KEY and settings.LANGFUSE_SECRET_KEY.strip())
    )


def build_langfuse_client(
    *,
    span_exporter: Any | None = None,
    sample_rate: float | None = None,
    public_key: str | None = None,
    secret_key: str | None = None,
    base_url: str | None = None,
    force_enable: bool = False,
) -> Any | None:
    """
    Lazily builds and caches a Langfuse 5.2.0 client when enabled (or when a test
    `span_exporter` / `force_enable` is explicitly supplied).

    Returns `None` and performs ZERO `langfuse` imports when disabled.
    """
    global _active_langfuse_client, _active_langfuse_public_key

    test_mode = span_exporter is not None or force_enable
    if not test_mode and not is_langfuse_enabled():
        return None

    pub = (public_key or settings.LANGFUSE_PUBLIC_KEY or "").strip()
    sec = (secret_key or settings.LANGFUSE_SECRET_KEY or "").strip()
    url = (base_url or settings.LANGFUSE_BASE_URL or "https://us.cloud.langfuse.com").strip()
    if not pub or not sec:
        return None

    effective_rate = float(settings.LANGFUSE_SAMPLE_RATE if sample_rate is None else sample_rate)
    effective_rate = max(0.0, min(1.0, effective_rate))

    try:
        from langfuse import Langfuse
        from langfuse._client.attributes import LangfuseOtelSpanAttributes
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

        resource = Resource.create(
            {
                LangfuseOtelSpanAttributes.ENVIRONMENT: settings.ENVIRONMENT,
            }
        )
        sampler = TraceIdRatioBased(effective_rate) if effective_rate < 1.0 else None
        provider = (
            TracerProvider(resource=resource, sampler=sampler)
            if sampler is not None
            else TracerProvider(resource=resource)
        )

        client = Langfuse(
            public_key=pub,
            secret_key=sec,
            base_url=url,
            environment=settings.ENVIRONMENT,
            sample_rate=effective_rate,
            mask=redact_for_langfuse,
            mask_otel_spans=_mask_otel_spans,
            tracer_provider=provider,
            span_exporter=span_exporter,
        )
    except Exception as exc:
        logger.warning("Langfuse client initialization failed (%s).", type(exc).__name__)
        return None

    with _client_lock:
        _active_langfuse_client = client
        _active_langfuse_public_key = pub
    return client


def get_active_langfuse_client() -> Any | None:
    """Returns the active Langfuse client if enabled/initialized, else None."""
    with _client_lock:
        cached = _active_langfuse_client
    if cached is not None:
        return cached
    if not is_langfuse_enabled():
        return None
    return build_langfuse_client()


def get_active_langfuse_public_key() -> str | None:
    """Returns the active Langfuse public key associated with the active client."""
    with _client_lock:
        return _active_langfuse_public_key


def set_active_langfuse_client_for_tests(
    client: Any | None, *, public_key: str | None = None
) -> None:
    """Test helper to bind or clear the active Langfuse client cleanly."""
    global _active_langfuse_client, _active_langfuse_public_key
    with _client_lock:
        _active_langfuse_client = client
        _active_langfuse_public_key = public_key


def flush_and_shutdown_observability(timeout_seconds: float = 5.0) -> None:
    """
    Flushes and shuts down any active Langfuse 5.x client within a strict timeout.
    Never raises or delays shutdown when Langfuse is unreachable.
    """
    global _active_langfuse_client, _active_langfuse_public_key
    with _client_lock:
        client = _active_langfuse_client
        _active_langfuse_client = None
        _active_langfuse_public_key = None

    if client is None:
        return

    def _shutdown_worker() -> None:
        try:
            client.flush()
        except Exception as exc:
            logger.warning("Langfuse flush failed (%s).", type(exc).__name__)
        try:
            client.shutdown()
        except Exception as exc:
            logger.warning("Langfuse shutdown failed (%s).", type(exc).__name__)
        try:
            from langfuse._client.resource_manager import LangfuseResourceManager

            LangfuseResourceManager.reset()
        except Exception as exc:
            logger.debug("LangfuseResourceManager reset skipped (%s).", type(exc).__name__)

    thread = threading.Thread(
        target=_shutdown_worker,
        name="langfuse-shutdown",
        daemon=True,
    )
    thread.start()
    thread.join(timeout=max(0.1, float(timeout_seconds)))
    if thread.is_alive():
        logger.warning(
            "Langfuse shutdown exceeded %.1fs timeout; continuing shutdown.",
            float(timeout_seconds),
        )


def reset_observability_for_tests(timeout_seconds: float = 2.0) -> None:
    """Flushes and resets observability state cleanly between tests."""
    flush_and_shutdown_observability(timeout_seconds=timeout_seconds)
    try:
        import sys

        if "langfuse" in sys.modules:
            from langfuse._client.resource_manager import LangfuseResourceManager

            LangfuseResourceManager.reset()
    except Exception as exc:
        logger.debug("Langfuse test reset skipped (%s).", type(exc).__name__)


class GatewayObservationHandle:
    """Records sanitized usage, cost, and error telemetry onto an active observation."""

    def __init__(self, observation: Any | None) -> None:
        self._obs = observation

    def record_success(
        self,
        *,
        model: str,
        usage_details: dict[str, int],
        cost_usd: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._obs is None:
            return
        try:
            cost_details = {"total": float(cost_usd)} if cost_usd is not None else None
            self._obs.update(
                model=model,
                output=REDACTED_VALUE,
                usage_details=usage_details,
                cost_details=cost_details,
                metadata=redact_for_langfuse(metadata or {}),
            )
        except Exception as exc:
            logger.warning("Langfuse observation update failed (%s).", type(exc).__name__)

    def record_error(
        self,
        *,
        model: str,
        exc: BaseException,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._obs is None:
            return
        try:
            self._obs.update(
                model=model,
                level="ERROR",
                status_message=type(exc).__name__,
                metadata=redact_for_langfuse(metadata or {}),
            )
        except Exception as sdk_exc:
            logger.warning("Langfuse error observation failed (%s).", type(sdk_exc).__name__)


@contextmanager
def observe_gateway_call(
    *,
    name: str,
    as_type: Literal["generation", "embedding"],
    model: str,
    metadata: dict[str, Any] | None = None,
) -> Iterator[GatewayObservationHandle]:
    """
    Wraps a `ModelGateway` call in a Langfuse 5.2.0 `start_as_current_observation` span.
    Fast zero-import no-op when Langfuse tracing is disabled.
    """
    client = get_active_langfuse_client()
    if client is None:
        yield GatewayObservationHandle(None)
        return

    safe_meta = redact_for_langfuse(metadata or {})
    ctx_cm: Any = None
    obs: Any = None
    try:
        ctx_cm = client.start_as_current_observation(
            name=name,
            as_type=as_type,
            model=model,
            input=REDACTED_VALUE,
            metadata=safe_meta,
        )
        obs = ctx_cm.__enter__()
    except Exception as exc:
        logger.warning("Langfuse observation start failed (%s).", type(exc).__name__)
        yield GatewayObservationHandle(None)
        return

    handle = GatewayObservationHandle(obs)
    try:
        yield handle
    except BaseException as exc:
        handle.record_error(model=model, exc=exc, metadata=safe_meta)
        try:
            # Exit cleanly without passing `exc` so OTel does not attach raw exception strings.
            ctx_cm.__exit__(None, None, None)
        except Exception as sdk_exc:
            logger.warning("Langfuse observation exit failed (%s).", type(sdk_exc).__name__)
        raise
    else:
        try:
            ctx_cm.__exit__(None, None, None)
        except Exception as sdk_exc:
            logger.warning("Langfuse observation exit failed (%s).", type(sdk_exc).__name__)


@asynccontextmanager
async def langfuse_turn_context(
    *,
    tenant_id: str,
    user_id: str,
    session_id: str | None,
    metadata: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    Provides LangGraph `RunnableConfig` bound to `langfuse.langchain.CallbackHandler`
    inside `propagate_attributes(...)` when Langfuse is active; yields `{}` when disabled.
    """
    client = get_active_langfuse_client()
    if client is None:
        yield {}
        return

    pub_key = get_active_langfuse_public_key() or (settings.LANGFUSE_PUBLIC_KEY or "").strip()
    safe_meta = redact_for_langfuse(metadata or {})
    try:
        from langfuse import propagate_attributes
        from langfuse.langchain import CallbackHandler

        handler = CallbackHandler(public_key=pub_key or None)
        prop_cm = propagate_attributes(
            user_id=str(user_id),
            session_id=str(session_id or "ephemeral"),
            tags=["policy_brain", settings.ENVIRONMENT],
            metadata={"tenant_id": str(tenant_id)},
        )
        prop_cm.__enter__()
    except Exception as exc:
        logger.warning("Langfuse turn context setup failed (%s).", type(exc).__name__)
        yield {}
        return

    config: dict[str, Any] = {
        "callbacks": [handler],
        "run_name": "policy_brain_turn",
        "metadata": safe_meta,
    }
    try:
        yield config
    finally:
        try:
            prop_cm.__exit__(None, None, None)
        except Exception as exc:
            logger.warning("Langfuse propagate_attributes exit failed (%s).", type(exc).__name__)


def timed_node(
    name: str,
    fn: Callable[[_StateT], Awaitable[dict[str, Any]]],
) -> Callable[[_StateT], Awaitable[dict[str, Any]]]:
    """Wraps an async LangGraph node to record elapsed wall time in `node_timings_ms`."""

    async def _wrapped(state: _StateT) -> dict[str, Any]:
        t0 = time.monotonic()
        result = await fn(state)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        existing_timings = state.get("node_timings_ms")
        timings: dict[str, float] = (
            dict(existing_timings) if isinstance(existing_timings, Mapping) else {}
        )
        timings[name] = round(float(timings.get(name, 0.0)) + elapsed_ms, 2)
        updated = dict(result)
        updated["node_timings_ms"] = timings
        return updated

    _wrapped.__name__ = getattr(fn, "__name__", name)
    return _wrapped
