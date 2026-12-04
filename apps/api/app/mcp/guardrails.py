"""
Tool-Level Security Guardrails for FastMCP Servers.
Enforces:
1. Server-Bound Context Presence (no forged prompt arguments).
2. Rule 6 Untrusted-Data Policy (blocks mutating tools when untrusted_context=True).
3. Role-Based Access Control (RBAC: blocks mutating tools for employee role unless is_hr_head=True).
Note: Client-side Read-Only Mode (is_read_only=True) and per-tenant rate limits are enforced
deterministically inside execute_connector_call() on every downstream external operation.
"""

import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from app.core.untrusted import ToolAuthorizationError, enforce_untrusted_context_policy
from app.mcp.context import MCPExecutionContext, get_current_mcp_context
from app.mcp.exceptions import (
    MCPPermissionDeniedError,
    MCPUntrustedContextBlockedError,
)

logger = logging.getLogger("agentic_hr.mcp.guardrails")

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])

DEFAULT_PRIVILEGED_ROLES: tuple[str, ...] = ("owner", "manager")
DEFAULT_MUTATING_ALLOWED_ROLES: tuple[str, ...] = DEFAULT_PRIVILEGED_ROLES


def mcp_guardrail(
    tool_name: str,
    *,
    is_write: bool = False,
    allowed_roles: tuple[str, ...] = DEFAULT_PRIVILEGED_ROLES,
    require_privileged: bool = True,
) -> Callable[[F], F]:
    """
    Authoritative security guardrail decorator for FastMCP tools.
    Must be placed on every MCP tool function.
    """

    def decorator(func: F) -> F:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # 1. Server-Bound Execution Context
            ctx: MCPExecutionContext = get_current_mcp_context()

            # 2. Rule 6 Untrusted-Data Defense
            if ctx.untrusted_context:
                try:
                    enforce_untrusted_context_policy(
                        tool_name=tool_name,
                        is_untrusted_context=True,
                    )
                except ToolAuthorizationError as exc:
                    logger.warning(
                        "[MCP Untrusted Block] tenant_id=%s user_id=%s tool_name=%s",
                        ctx.tenant_id,
                        ctx.user_id,
                        tool_name,
                    )
                    raise MCPUntrustedContextBlockedError(str(exc)) from exc

            # 3. Role-Based Access Control (RBAC) across both read and write tools
            if is_write or require_privileged:
                is_authorized = (
                    (ctx.role in allowed_roles)
                    or bool(ctx.is_hr_head)
                    or bool(ctx.is_payroll_admin)
                )
                if not is_authorized:
                    logger.warning(
                        "[MCP RBAC Denied] tenant_id=%s user_id=%s tool_name=%s",
                        ctx.tenant_id,
                        ctx.user_id,
                        tool_name,
                    )
                    kind = "mutating" if is_write else "read"
                    raise MCPPermissionDeniedError(
                        f"Role '{ctx.role}' is not authorized to execute {kind} tool '{tool_name}' -- "
                        f"requires role in {allowed_roles}, is_hr_head=True, or is_payroll_admin=True."
                    )

            # 4. Proceed with guarded tool invocation
            return await func(*args, **kwargs)

        wrapper.__mcp_guardrail__ = {  # type: ignore[attr-defined]
            "tool": tool_name,
            "is_write": is_write,
            "require_privileged": require_privileged,
            "allowed_roles": allowed_roles,
        }
        return wrapper  # type: ignore[return-value]

    return decorator
