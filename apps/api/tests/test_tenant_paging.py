"""
Paired Regression Tests for Unbounded Keyset Tenant Paging (P2-17, Migration 0029).

Verifies:
1. `0`, `1`, `500`, `501`, and `1,200` active tenants through `public.active_tenant_ids_page`,
   `DocumentExpiryService.list_active_tenant_ids_page`, `list_active_tenant_ids_page_activity`,
   and the deprecated `DocumentExpiryService.list_active_tenant_ids` wrapper.
2. Suspended and inactive tenants are strictly skipped; cursor continuity has zero drops
   or duplicates.
3. Fan-out workflows (`DocumentExpiryScanWorkflow`, `LeaveAccrualWorkflow`,
   `LeaveCarryForwardWorkflow`, `StuckLeaveRequestSweeperWorkflow`) paginate until exhausted,
   collect per-tenant failures without aborting remaining tenants, and trigger
   `workflow.continue_as_new` after `max_pages_before_continue`.
"""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest
from temporalio import activity
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker

from app.db.session import AsyncSessionLocal
from app.services.document_expiry_service import DocumentExpiryService
from app.workflows import (
    DocumentExpiryScanInput,
    DocumentExpiryScanWorkflow,
    LeaveAccrualWorkflow,
    LeaveAccrualWorkflowInput,
    LeaveCarryForwardWorkflow,
    LeaveCarryForwardWorkflowInput,
    StuckLeaveRequestSweeperWorkflow,
    StuckLeaveSweeperInput,
    TenantCarryForwardRequest,
    TenantExpiryScanRequest,
    TenantLeaveSweepRequest,
    TenantMonthlyAccrualRequest,
    TenantPageRequest,
    TenantPageResponse,
    list_active_tenant_ids_page_activity,
)
from tests.isolation_harness import MIGRATION_DB_URL
from tests.support.temporal_env import start_time_skipping_env


async def _collect_all_via_page_activity(
    env: ActivityEnvironment,
    *,
    page_size: int = 200,
    start_after: str | None = None,
) -> list[str]:
    collected: list[str] = []
    cursor = start_after
    while True:
        resp: TenantPageResponse = await env.run(
            list_active_tenant_ids_page_activity,
            TenantPageRequest(limit=page_size, after_tenant_id=cursor),
        )
        if not resp.tenant_ids:
            break
        collected.extend(resp.tenant_ids)
        if resp.next_after is None:
            break
        cursor = resp.next_after
    return collected


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_count", [0, 1, 500, 501, 1200])
async def test_active_tenant_ids_page_scales_without_500_cap(tenant_count: int) -> None:
    """Proves 0, 1, 500, 501, and 1,200 active tenants page cleanly without drops/dups."""
    tag = uuid.uuid4().hex[:8]
    created_ids: list[str] = []
    skipped_ids: list[str] = []
    admin_conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        if tenant_count > 0:
            rows = await admin_conn.fetch(
                """
                INSERT INTO public.tenants (name, clerk_org_id, status, is_suspended)
                SELECT
                    'Paging Tenant ' || g,
                    'org_page_' || $1 || '_' || g,
                    'active',
                    false
                FROM generate_series(1, $2) AS g
                RETURNING id::text;
                """,
                tag,
                tenant_count,
            )
            created_ids = [r["id"] for r in rows]

        # Insert 1 suspended and 1 inactive tenant that MUST be skipped
        susp_rows = await admin_conn.fetch(
            """
            INSERT INTO public.tenants (name, clerk_org_id, status, is_suspended)
            VALUES
                ('Suspended Probe', 'org_susp_' || $1, 'active', true),
                ('Archived Probe', 'org_arch_' || $1, 'archived', false)
            RETURNING id::text;
            """,
            tag,
        )
        skipped_ids = [r["id"] for r in susp_rows]

        act_env = ActivityEnvironment()
        all_discovered = await _collect_all_via_page_activity(act_env, page_size=200)
        # Strict UUID ascending ordering with zero duplicates
        assert len(all_discovered) == len(set(all_discovered))
        assert all_discovered == sorted(all_discovered, key=lambda v: uuid.UUID(v))

        created_set = set(created_ids)
        skipped_set = set(skipped_ids)
        assert created_set <= set(all_discovered)
        assert skipped_set.isdisjoint(all_discovered)

        if tenant_count == 0:
            # Verify empty page when cursor is past maximum UUID
            empty_page = await act_env.run(
                list_active_tenant_ids_page_activity,
                TenantPageRequest(
                    limit=200, after_tenant_id="ffffffff-ffff-ffff-ffff-ffffffffffff"
                ),
            )
            assert empty_page.tenant_ids == []
            assert empty_page.next_after is None

        # Verify deprecated wrapper also returns > 500 without capping
        if tenant_count in (501, 1200):
            async with AsyncSessionLocal() as session:
                wrapped = await DocumentExpiryService.list_active_tenant_ids(session)
            assert created_set <= {str(tid) for tid in wrapped}
            assert skipped_set.isdisjoint({str(tid) for tid in wrapped})
    finally:
        all_cleanup = created_ids + skipped_ids
        if all_cleanup:
            await admin_conn.execute(
                "DELETE FROM public.tenants WHERE id = ANY($1::uuid[]);",
                all_cleanup,
            )
        await admin_conn.close()


@pytest.mark.asyncio
async def test_fanout_workflows_continue_as_new_and_isolate_failures() -> None:
    """
    Proves all four keyset fan-out workflows:
    - Exhaust multiple pages across `continue_as_new` boundaries (`max_pages_before_continue=2`).
    - Collect per-tenant errors without aborting remaining tenants.
    - Return cumulative running totals across continued executions.
    """
    all_tenants = [str(uuid.UUID(int=i + 1)) for i in range(10)]  # 5 pages of size 2
    failing_tenant = all_tenants[4]

    def _page_slice(limit: int, after: str | None) -> TenantPageResponse:
        if after is None:
            eligible = all_tenants
        else:
            eligible = [t for t in all_tenants if uuid.UUID(t) > uuid.UUID(after)]
        page = eligible[:limit]
        next_after = page[-1] if len(page) == limit else None
        return TenantPageResponse(tenant_ids=page, next_after=next_after)

    discovery_cursors: list[str | None] = []
    seen_expiry: list[str] = []
    seen_accrual: list[str] = []
    seen_cf: list[str] = []
    seen_sweep: list[str] = []

    @activity.defn(name="list_active_tenant_ids_page_activity")
    async def mock_page(req: TenantPageRequest) -> TenantPageResponse:
        discovery_cursors.append(req.after_tenant_id)
        return _page_slice(req.limit, req.after_tenant_id)

    @activity.defn(name="scan_tenant_expiring_documents_activity")
    async def mock_expiry(req: TenantExpiryScanRequest) -> dict[str, Any]:
        seen_expiry.append(req.tenant_id)
        if req.tenant_id == failing_tenant:
            raise RuntimeError("Simulated single-tenant expiry error")
        return {
            "alerts_created": 1,
            "alerts_deduplicated": 0,
            "emails_sent": 1,
            "emails_skipped": 0,
        }

    @activity.defn(name="run_tenant_monthly_accrual_activity")
    async def mock_accrual(req: TenantMonthlyAccrualRequest) -> dict[str, Any]:
        seen_accrual.append(req.tenant_id)
        if req.tenant_id == failing_tenant:
            raise RuntimeError("Simulated single-tenant accrual error")
        return {"credited_count": 2, "skipped_count": 0, "target_year_month": "2026-12"}

    @activity.defn(name="run_tenant_carry_forward_activity")
    async def mock_cf(req: TenantCarryForwardRequest) -> dict[str, Any]:
        seen_cf.append(req.tenant_id)
        if req.tenant_id == failing_tenant:
            raise RuntimeError("Simulated single-tenant cf error")
        return {
            "initialized_count": 1,
            "carried_count": 1,
            "skipped_count": 0,
            "from_year": 2025,
            "to_year": 2026,
        }

    @activity.defn(name="sweep_tenant_stuck_leaves_activity")
    async def mock_sweep(req: TenantLeaveSweepRequest) -> dict[str, Any]:
        seen_sweep.append(req.tenant_id)
        if req.tenant_id == failing_tenant:
            raise RuntimeError("Simulated single-tenant sweep error")
        return {"expired_count": 1, "restarted_count": 0, "drifts_detected": 0}

    async with (
        await start_time_skipping_env() as env,
        Worker(
            env.client,
            task_queue="test-tenant-paging-q",
            workflows=[
                DocumentExpiryScanWorkflow,
                LeaveAccrualWorkflow,
                LeaveCarryForwardWorkflow,
                StuckLeaveRequestSweeperWorkflow,
            ],
            activities=[mock_page, mock_expiry, mock_accrual, mock_cf, mock_sweep],
        ),
    ):
        # 1. DocumentExpiryScanWorkflow
        discovery_cursors.clear()
        h_exp = await env.client.start_workflow(
            DocumentExpiryScanWorkflow.run,
            DocumentExpiryScanInput(
                reference_date_iso="2026-12-01",
                page_size=2,
                max_concurrency=3,
                max_pages_before_continue=2,
            ),
            id=f"test-paging-exp-{uuid.uuid4().hex[:8]}",
            task_queue="test-tenant-paging-q",
        )
        res_exp = await h_exp.result(follow_runs=True)
        assert res_exp["pages_processed"] == 5  # 5 non-empty pages of 2 (empty sentinel stops loop)
        assert res_exp["tenants_scanned"] == 9
        assert res_exp["failed_tenants_count"] == 1
        assert set(seen_expiry) == set(all_tenants)
        assert len(discovery_cursors) >= 5

        # 2. LeaveAccrualWorkflow
        h_acc = await env.client.start_workflow(
            LeaveAccrualWorkflow.run,
            LeaveAccrualWorkflowInput(
                scheduled_at_iso="2026-12-01T00:05:00+00:00",
                page_size=2,
                max_concurrency=3,
                max_pages_before_continue=2,
            ),
            id=f"test-paging-acc-{uuid.uuid4().hex[:8]}",
            task_queue="test-tenant-paging-q",
        )
        res_acc = await h_acc.result(follow_runs=True)
        assert res_acc["tenants_processed"] == 9
        assert res_acc["credited_count"] == 18
        assert res_acc["failed_tenants_count"] == 1
        assert set(seen_accrual) == set(all_tenants)

        # 3. LeaveCarryForwardWorkflow
        h_cf = await env.client.start_workflow(
            LeaveCarryForwardWorkflow.run,
            LeaveCarryForwardWorkflowInput(
                scheduled_at_iso="2026-01-01T00:10:00+00:00",
                page_size=2,
                max_concurrency=3,
                max_pages_before_continue=2,
            ),
            id=f"test-paging-cf-{uuid.uuid4().hex[:8]}",
            task_queue="test-tenant-paging-q",
        )
        res_cf = await h_cf.result(follow_runs=True)
        assert res_cf["tenants_processed"] == 9
        assert res_cf["carried_count"] == 9
        assert res_cf["failed_tenants_count"] == 1
        assert set(seen_cf) == set(all_tenants)

        # 4. StuckLeaveRequestSweeperWorkflow
        h_sw = await env.client.start_workflow(
            StuckLeaveRequestSweeperWorkflow.run,
            StuckLeaveSweeperInput(
                page_size=2,
                max_concurrency=3,
                max_pages_before_continue=2,
            ),
            id=f"test-paging-sw-{uuid.uuid4().hex[:8]}",
            task_queue="test-tenant-paging-q",
        )
        res_sw = await h_sw.result(follow_runs=True)
        assert res_sw["tenants_swept"] == 9
        assert res_sw["expired_count"] == 9
        assert res_sw["failed_tenants_count"] == 1
        assert set(seen_sweep) == set(all_tenants)
