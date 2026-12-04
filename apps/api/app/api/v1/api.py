"""
API V1 router aggregator for Agentic HR Core.
"""

from fastapi import APIRouter

from app.api.v1 import chat, tickets
from app.api.v1.endpoints import (
    approvals,
    attendance,
    audit,
    auth,
    connectors,
    departments,
    employees,
    employees_import,
    health,
    leave,
    leave_config,
    notifications,
    onboarding,
    policies,
    tenant_settings,
    tenants,
    workflows,
)

api_router = APIRouter()

# Mount health routes under /api/v1
api_router.include_router(health.router)
# Mount workflow routes under /api/v1/workflows
api_router.include_router(workflows.router)
# Mount auth routes under /api/v1/auth
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
# Mount audit routes under /api/v1/audit
api_router.include_router(audit.router, prefix="/audit", tags=["audit"])
# Mount approval routes under /api/v1/approvals
api_router.include_router(approvals.router, prefix="/approvals", tags=["approvals"])
# Mount tenant administration routes under /api/v1/tenants
api_router.include_router(tenants.router, prefix="/tenants", tags=["tenants"])
# Mount tenant security settings routes under /api/v1/settings
api_router.include_router(tenant_settings.router, prefix="/settings", tags=["settings"])
# Mount connector routes under /api/v1/connectors
api_router.include_router(connectors.router, prefix="/connectors", tags=["connectors"])
# Stage 4: Onboarding Wizard, Departments, Policy Upload Stub & Excel Bulk Import routes
# Note: /employees/import is mounted BEFORE any /employees/{employee_id} route in Prompt 4.
api_router.include_router(onboarding.router, prefix="/onboarding", tags=["onboarding"])
api_router.include_router(departments.router, prefix="/departments", tags=["departments"])
api_router.include_router(policies.router, prefix="/policies", tags=["policies"])
api_router.include_router(
    employees_import.router,
    prefix="/employees/import",
    tags=["employees-import"],
)
api_router.include_router(
    employees.router,
    prefix="/employees",
    tags=["employees"],
)
api_router.include_router(
    notifications.router,
    prefix="/notifications",
    tags=["notifications"],
)
api_router.include_router(
    leave_config.router,
    prefix="/leave/config",
    tags=["leave-config"],
)
api_router.include_router(
    leave.router,
    prefix="/leave",
    tags=["leave"],
)
api_router.include_router(
    attendance.router,
    prefix="/attendance",
    tags=["attendance"],
)
# Stage 7: Helpdesk Tickets, Assignment Rules & Read-Only Helpdesk Agent
api_router.include_router(tickets.router)
# Stage 7: Policy Brain LangGraph Chat, SSE Streaming & HR Policy Gaps
api_router.include_router(chat.router)
