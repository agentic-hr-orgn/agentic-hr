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
    code_test,
    connectors,
    cv_intake,
    departments,
    employees,
    employees_import,
    health,
    jobs,
    leave,
    leave_config,
    notifications,
    onboarding,
    policies,
    screener,
    tenant_settings,
    tenants,
)


def build_api_router() -> APIRouter:
    """Builds the V1 API router dynamically from current runtime settings."""
    router = APIRouter()

    # Mount health routes under /api/v1
    router.include_router(health.router)
    # Mount auth routes under /api/v1/auth
    router.include_router(auth.build_auth_router(), prefix="/auth", tags=["auth"])
    # Mount audit routes under /api/v1/audit
    router.include_router(audit.router, prefix="/audit", tags=["audit"])
    # Mount approval routes under /api/v1/approvals
    router.include_router(approvals.router, prefix="/approvals", tags=["approvals"])
    # Mount tenant administration routes under /api/v1/tenants
    router.include_router(tenants.router, prefix="/tenants", tags=["tenants"])
    # Mount tenant security settings routes under /api/v1/settings
    router.include_router(tenant_settings.router, prefix="/settings", tags=["settings"])
    # Mount connector routes under /api/v1/connectors
    router.include_router(connectors.router, prefix="/connectors", tags=["connectors"])
    # Stage 4: Onboarding Wizard, Departments, Policy Upload Stub & Excel Bulk Import routes
    # Note: /employees/import is mounted BEFORE any /employees/{employee_id} route in Prompt 4.
    router.include_router(onboarding.router, prefix="/onboarding", tags=["onboarding"])
    router.include_router(departments.router, prefix="/departments", tags=["departments"])
    router.include_router(policies.router, prefix="/policies", tags=["policies"])
    router.include_router(
        employees_import.router,
        prefix="/employees/import",
        tags=["employees-import"],
    )
    router.include_router(
        employees.router,
        prefix="/employees",
        tags=["employees"],
    )
    router.include_router(
        notifications.router,
        prefix="/notifications",
        tags=["notifications"],
    )
    router.include_router(
        leave_config.router,
        prefix="/leave/config",
        tags=["leave-config"],
    )
    router.include_router(
        leave.router,
        prefix="/leave",
        tags=["leave"],
    )
    router.include_router(
        attendance.router,
        prefix="/attendance",
        tags=["attendance"],
    )
    # Stage 7: Helpdesk Tickets, Assignment Rules & Read-Only Helpdesk Agent
    router.include_router(tickets.router)
    # Stage 7: Policy Brain LangGraph Chat, SSE Streaming & HR Policy Gaps
    router.include_router(chat.router)
    # Stage 8: Recruitment Jobs, Rubric Builder, Job Poster & Public Tracking Attribution
    router.include_router(jobs.router, prefix="/jobs", tags=["jobs"])
    router.include_router(jobs.portal_router, prefix="/portal/jobs", tags=["portal-jobs"])
    # Stage 8 Prompt 8.3: Bulk CV Intake, DocuVerify, Failure Queue & Merge Suggestions
    router.include_router(cv_intake.jobs_router, prefix="/jobs", tags=["cv-intake"])
    router.include_router(
        cv_intake.merge_router,
        prefix="/merge-suggestions",
        tags=["merge-suggestions"],
    )
    # Stage 8 Prompt 8.4: Enterprise HR Screener Agent & Zero-Trust Candidate Portal API
    router.include_router(screener.hr_router, prefix="/applications", tags=["screening"])
    router.include_router(
        screener.portal_router,
        prefix="/portal/screening",
        tags=["portal-screening"],
    )
    # Stage 8 Prompt 8.5: Enterprise Code Tester & Zero-Trust Code Portal API
    router.include_router(code_test.hr_router, prefix="/applications", tags=["code-tests"])
    router.include_router(code_test.catalog_router, prefix="/recruitment", tags=["code-tests"])
    router.include_router(
        code_test.portal_router,
        prefix="/portal/code-test",
        tags=["portal-code-test"],
    )

    return router


api_router = build_api_router()
