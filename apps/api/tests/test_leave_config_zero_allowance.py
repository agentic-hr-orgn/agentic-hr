"""
P3-26 regression suite: confirmed zero-allowance semantics for paid leave types.

Verifies:
- POST paid 0 without confirmation -> 422 ZERO_ALLOWANCE_NOT_CONFIRMED
- POST paid 0 with confirm_zero_allowance=true -> 201
- POST unpaid 0 without confirmation -> 201 (unlimited unpaid leave stays unrestricted)
- Partial PATCH omitting is_paid setting allowance to 0 on a paid type -> 422
- Partial PATCH omitting is_paid setting allowance to 0 with confirmation -> 200
- Partial PATCH flipping is_paid=true on an existing unpaid 0-allowance type without confirmation -> 422
- Partial PATCH flipping is_paid=true with confirmation -> 200
- Unrelated PATCH (e.g. renaming) on an existing paid 0-allowance type -> 200 without re-confirmation
- PATCH setting allowance to 0 on an unpaid type -> 200 without confirmation
"""

import uuid
from decimal import Decimal

import asyncpg
import httpx
import pytest

from tests.isolation_harness import MIGRATION_DB_URL, MultiTenantTestContext


async def _delete_leave_types_by_codes(tenant_id: str, codes: list[str]) -> None:
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            "DELETE FROM public.leave_types WHERE tenant_id = $1::uuid AND code = ANY($2::text[]);",
            tenant_id,
            codes,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_post_paid_zero_allowance_requires_confirmation(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """POST paid 0-allowance requires confirm_zero_allowance=true; unpaid 0 remains allowed."""
    globex = isolation_context.company_b
    headers = {"Authorization": f"Bearer {globex.owner.token}"}
    unconfirmed_code = f"zpaid-no-{uuid.uuid4().hex[:6]}"
    confirmed_code = f"zpaid-ok-{uuid.uuid4().hex[:6]}"
    unpaid_code = f"zunpaid-{uuid.uuid4().hex[:6]}"

    try:
        r_reject = await async_client.post(
            "/api/v1/leave/config/types",
            headers=headers,
            json={
                "code": unconfirmed_code,
                "name": "Zero Paid Unconfirmed",
                "annual_allowance_days": "0.00",
                "is_paid": True,
            },
        )
        assert r_reject.status_code == 422, r_reject.text
        assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in r_reject.text

        r_confirmed = await async_client.post(
            "/api/v1/leave/config/types",
            headers=headers,
            json={
                "code": confirmed_code,
                "name": "Zero Paid Confirmed",
                "annual_allowance_days": "0.00",
                "is_paid": True,
                "confirm_zero_allowance": True,
            },
        )
        assert r_confirmed.status_code == 201, r_confirmed.text
        assert Decimal(str(r_confirmed.json()["annual_allowance_days"])) == Decimal("0.00")
        assert r_confirmed.json()["is_paid"] is True

        r_unpaid = await async_client.post(
            "/api/v1/leave/config/types",
            headers=headers,
            json={
                "code": unpaid_code,
                "name": "Unlimited Unpaid Custom",
                "annual_allowance_days": "0.00",
                "is_paid": False,
            },
        )
        assert r_unpaid.status_code == 201, r_unpaid.text
        assert r_unpaid.json()["is_paid"] is False
    finally:
        await _delete_leave_types_by_codes(
            globex.tenant_id, [unconfirmed_code, confirmed_code, unpaid_code]
        )


@pytest.mark.asyncio
async def test_patch_partial_paid_zero_allowance_checks_db_row(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    """Partial PATCH validates effective (is_paid, annual_allowance_days) against loaded DB row."""
    globex = isolation_context.company_b
    headers = {"Authorization": f"Bearer {globex.owner.token}"}
    paid_code = f"ppaid-{uuid.uuid4().hex[:6]}"
    unpaid_code = f"punpaid-{uuid.uuid4().hex[:6]}"

    try:
        paid_resp = await async_client.post(
            "/api/v1/leave/config/types",
            headers=headers,
            json={
                "code": paid_code,
                "name": "Paid Standard",
                "annual_allowance_days": "5.00",
                "is_paid": True,
            },
        )
        assert paid_resp.status_code == 201, paid_resp.text
        paid_id = paid_resp.json()["id"]

        # Partial PATCH omitting is_paid -> sets allowance to 0 on paid row -> 422
        r_partial_reject = await async_client.patch(
            f"/api/v1/leave/config/types/{paid_id}",
            headers=headers,
            json={"annual_allowance_days": "0.00"},
        )
        assert r_partial_reject.status_code == 422, r_partial_reject.text
        assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in r_partial_reject.text

        # Same partial PATCH with confirm_zero_allowance=true -> 200
        r_partial_ok = await async_client.patch(
            f"/api/v1/leave/config/types/{paid_id}",
            headers=headers,
            json={"annual_allowance_days": "0.00", "confirm_zero_allowance": True},
        )
        assert r_partial_ok.status_code == 200, r_partial_ok.text
        assert Decimal(str(r_partial_ok.json()["annual_allowance_days"])) == Decimal("0.00")

        # Unrelated PATCH (rename) on existing paid 0-allowance row -> 200 without re-confirmation
        r_rename = await async_client.patch(
            f"/api/v1/leave/config/types/{paid_id}",
            headers=headers,
            json={"name": "Paid Zero Renamed"},
        )
        assert r_rename.status_code == 200, r_rename.text
        assert r_rename.json()["name"] == "Paid Zero Renamed"

        # Create capped unpaid row, lower to 0 -> 200 without confirmation
        unpaid_resp = await async_client.post(
            "/api/v1/leave/config/types",
            headers=headers,
            json={
                "code": unpaid_code,
                "name": "Capped Unpaid",
                "annual_allowance_days": "3.00",
                "is_paid": False,
            },
        )
        assert unpaid_resp.status_code == 201, unpaid_resp.text
        unpaid_id = unpaid_resp.json()["id"]

        r_unpaid_zero = await async_client.patch(
            f"/api/v1/leave/config/types/{unpaid_id}",
            headers=headers,
            json={"annual_allowance_days": "0.00"},
        )
        assert r_unpaid_zero.status_code == 200, r_unpaid_zero.text

        # Flip unpaid 0-allowance row to is_paid=true without confirmation -> 422
        r_flip_reject = await async_client.patch(
            f"/api/v1/leave/config/types/{unpaid_id}",
            headers=headers,
            json={"is_paid": True},
        )
        assert r_flip_reject.status_code == 422, r_flip_reject.text
        assert "ZERO_ALLOWANCE_NOT_CONFIRMED" in r_flip_reject.text

        # Flip with confirm_zero_allowance=true -> 200
        r_flip_ok = await async_client.patch(
            f"/api/v1/leave/config/types/{unpaid_id}",
            headers=headers,
            json={"is_paid": True, "confirm_zero_allowance": True},
        )
        assert r_flip_ok.status_code == 200, r_flip_ok.text
        assert r_flip_ok.json()["is_paid"] is True
    finally:
        await _delete_leave_types_by_codes(globex.tenant_id, [paid_code, unpaid_code])
