"""
Server-Bound MCP Execution Context & PostgreSQL RLS Integration.
Ensures that all MCP tool executions obtain authoritative identity and tenancy
from server-managed state rather than trusting raw LLM arguments.
"""

from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.mcp.exceptions import (
    MCPContextMissingError,
    MCPInvalidArgumentError,
    MCPTenantSuspendedError,
)
from app.models.tenant import set_tenant_context
from app.models.tenant_entity import Tenant

ALLOWED_MCP_ROLES: frozenset[str] = frozenset({"owner", "manager", "employee"})


class MCPExecutionContext(BaseModel):
    """
    Authoritative server-side execution context for Model Context Protocol tools.
    Bound per-request or per-agent-turn; cannot be forged by LLM prompt arguments.
    """

    model_config = ConfigDict(frozen=True)

    tenant_id: UUID
    user_id: UUID
    role: Literal["owner", "manager", "employee"] = "employee"
    is_hr_head: bool = False
    is_payroll_admin: bool = False
    untrusted_context: bool = False  # Rule 6: True when processing external CVs, emails, etc.
    credential_id: UUID | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    def __init__(self, **data: Any) -> None:
        if "role" in data:
            raw_role = data["role"]
            if type(raw_role) is not str or raw_role not in ALLOWED_MCP_ROLES:
                raise MCPInvalidArgumentError(
                    f"Invalid MCPExecutionContext role {raw_role!r} -- "
                    f"expected one of: {', '.join(sorted(ALLOWED_MCP_ROLES))}."
                )
        super().__init__(**data)


current_mcp_context: ContextVar[MCPExecutionContext | None] = ContextVar(
    "current_mcp_context", default=None
)


@contextmanager
def mcp_execution_context(ctx: MCPExecutionContext) -> Iterator[MCPExecutionContext]:
    """
    Synchronous context manager setting the active server-bound MCPExecutionContext.
    Restores previous context upon exit.
    """
    token: Token[MCPExecutionContext | None] = current_mcp_context.set(ctx)
    try:
        yield ctx
    finally:
        current_mcp_context.reset(token)


def get_current_mcp_context() -> MCPExecutionContext:
    """
    Retrieves the active server-bound MCP execution context.
    Raises MCPContextMissingError if no context is bound.
    """
    ctx = current_mcp_context.get()
    if ctx is None:
        raise MCPContextMissingError(
            "MCP tool invoked without an active server-bound MCPExecutionContext. "
            "Execution rejected to prevent unauthenticated or cross-tenant access."
        )
    return ctx


@asynccontextmanager
async def get_mcp_session(
    ctx: MCPExecutionContext | None = None,
) -> AsyncGenerator[AsyncSession, None]:
    """
    Async context manager yielding an AsyncSession with tenant RLS context pre-set.
    Commits on clean exit and on ConnectorAuthExpiredError (to persist 401 circuit-breaker
    trips, audit logs, and idempotency failure markers), rolls back on all other exceptions.
    """
    from app.services.connector_service import ConnectorAuthExpiredError

    effective_ctx = ctx or get_current_mcp_context()
    async with AsyncSessionLocal() as session:
        await set_tenant_context(
            session,
            str(effective_ctx.tenant_id),
            str(effective_ctx.user_id),
        )
        tenant_row = (
            await session.execute(
                select(Tenant.is_suspended, Tenant.status).where(
                    Tenant.id == effective_ctx.tenant_id
                )
            )
        ).one_or_none()
        if (
            tenant_row is None
            or bool(tenant_row.is_suspended)
            or str(tenant_row.status).strip().lower() == "suspended"
        ):
            await session.rollback()
            raise MCPTenantSuspendedError(
                f"Tenant '{effective_ctx.tenant_id}' is suspended or inactive -- "
                "MCP tool execution blocked."
            )
        try:
            yield session
            await session.commit()
        except ConnectorAuthExpiredError:
            # Persist 401/invalid_grant circuit-breaker trip (needs_reconnect, jobs_paused=True),
            # audit log, and idempotency failure marker before surfacing the auth error.
            await session.commit()
            raise
        except Exception:
            await session.rollback()
            raise
