"""
Shared fault-injection and request-recording controller for per-tenant fake adapters (P3-20).
Provides deterministic parity with Google API error classification and httpx timeout mapping.
"""

from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.integrations.google._http import MAX_RETRY_AFTER_SECONDS
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
)

_TRANSIENT_403_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "sharingRateLimitExceeded",
    }
)
_QUOTA_403_REASONS = frozenset(
    {
        "dailyLimitExceeded",
        "quotaExceeded",
    }
)


@dataclass
class InjectedFault:
    kind: str
    retry_after: int = 1
    reason: str | None = None


class FakeFaultController:
    """Deterministic FIFO fault queue + request recorder shared by all 4 fake adapters."""

    def __init__(self, service_name: str) -> None:
        self.service_name = service_name
        self._queue: deque[InjectedFault] = deque()
        self.recorded_requests: list[dict[str, Any]] = []
        self.before_response_hook: Callable[[str], Awaitable[None]] | None = None

    def reset(self) -> None:
        self._queue.clear()
        self.recorded_requests.clear()
        self.before_response_hook = None

    def inject_fault(
        self,
        fault_kind: str,
        *,
        retry_after: int = 1,
        reason: str | None = None,
        count: int = 1,
    ) -> None:
        clamped_retry = max(1, min(MAX_RETRY_AFTER_SECONDS, int(retry_after)))
        for _ in range(max(1, int(count))):
            self._queue.append(
                InjectedFault(kind=fault_kind, retry_after=clamped_retry, reason=reason)
            )

    def record_request(self, action: str, **details: Any) -> None:
        self.recorded_requests.append({"service": self.service_name, "action": action, **details})

    async def run_before_response_hook(self, action: str) -> None:
        if self.before_response_hook is not None:
            await self.before_response_hook(action)

    def pop_content_invalid_grant(self) -> bool:
        return self.pop_kind("content_contains_invalid_grant")

    def pop_kind(self, fault_kind: str) -> bool:
        if self._queue and self._queue[0].kind == fault_kind:
            self._queue.popleft()
            return True
        return False

    def raise_if_injected(
        self,
        *,
        action: str,
        permanent_exc: type[Exception] = ConnectorError,
        not_found_exc: type[Exception] = ConnectorError,
    ) -> None:
        if not self._queue:
            return
        if self._queue[0].kind == "content_contains_invalid_grant":
            return

        fault = self._queue.popleft()
        kind = fault.kind

        if kind == "401":
            raise ConnectorAuthExpiredError(
                f"Google {self.service_name} API 401 Unauthorized during {action}"
            )
        if kind == "429":
            raise ConnectorRateLimitError(
                f"Google {self.service_name} API 429 Rate Limited during {action}",
                retry_after=fault.retry_after,
                quota_exhausted=False,
            )
        if kind == "503":
            raise ConnectorServiceUnavailableError(
                f"Google {self.service_name} API 503 Service Unavailable during {action}",
                request_sent=True,
            )
        if kind == "timeout_before_send":
            raise ConnectorServiceUnavailableError(
                f"Google {self.service_name} API pre-send transport error during {action}",
                request_sent=False,
            )
        if kind == "timeout_after_send":
            raise ConnectorTimeoutError(
                f"Google {self.service_name} API timeout/protocol error during {action}",
                request_sent=True,
            )
        if kind in ("403", "403_rate_limit", "403_quota"):
            reason = fault.reason
            if kind == "403_quota" or reason in _QUOTA_403_REASONS:
                raise ConnectorRateLimitError(
                    f"Google {self.service_name} API 403 Quota Exhausted during {action}",
                    retry_after=fault.retry_after,
                    quota_exhausted=True,
                )
            if kind == "403_rate_limit" or reason in _TRANSIENT_403_REASONS:
                raise ConnectorRateLimitError(
                    f"Google {self.service_name} API 403 Rate Limited during {action}",
                    retry_after=fault.retry_after,
                    quota_exhausted=False,
                )
            raise permanent_exc(f"Google {self.service_name} API 403 Forbidden during {action}")
        if kind in ("400", "permanent_400"):
            raise permanent_exc(f"Google {self.service_name} API error (400) during {action}")
        if kind == "404":
            raise not_found_exc(f"Google {self.service_name} API 404 Not Found during {action}")
        raise ValueError(f"Unsupported injected fault kind: {kind!r}")
