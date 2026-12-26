"""
Reusable Ephemeral Tenant & Isolated User Factory for Agentic HR Core Tests (P2-04).

Creates fully isolated RFC 2606 ``.example`` tenants and users with deterministic
atomic teardown handling all three database immutability/month-lock triggers:
- ``trg_audit_logs_immutable`` on ``public.audit_logs``
- ``trg_leave_ledger_immutable`` on ``public.leave_ledger``
- ``trg_enforce_attendance_month_lock`` on ``public.attendance`` (+ ``public.attendance_month_locks``)
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from datetime import date

import asyncpg
import pytest_asyncio

from app.core.clerk import register_test_signing_key
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    UserTestProfile,
    _public_key,
    create_isolation_token,
)


@dataclass
class EphemeralTenant:
    """Represents a self-contained ephemeral tenant with roles, tokens, and cleanup."""

    tenant_id: str
    clerk_org_id: str
    name: str
    users: dict[str, UserTestProfile] = field(default_factory=dict)
    employee_ids: dict[str, str] = field(default_factory=dict)
    department_id: str | None = None
    _cleaned: bool = False

    def user_for_role(self, role_key: str) -> UserTestProfile:
        return self.users[role_key]

    @property
    def owner(self) -> UserTestProfile:
        return self.users["owner"]

    @property
    def manager(self) -> UserTestProfile:
        return self.users["manager"]

    @property
    def employee(self) -> UserTestProfile:
        return self.users["employee"]

    def token_for(self, role_key: str) -> str:
        return self.users[role_key].token

    def headers_for(self, role_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.users[role_key].token}"}

    async def cleanup(self) -> None:
        """Atomically deletes this tenant, its protected rows, and orphaned ephemeral users."""
        if self._cleaned:
            return
        self._cleaned = True
        user_ids = [uuid.UUID(prof.user_id) for prof in self.users.values()]
        tenant_uuid = uuid.UUID(self.tenant_id)
        await _cleanup_tenant_rows(tenant_uuid, user_ids)


@dataclass
class IsolatedUser:
    """Represents an isolated user with zero (or explicitly requested) tenant memberships."""

    user_id: str
    clerk_user_id: str
    email: str
    name: str
    membership_ids: list[str] = field(default_factory=list)
    _cleaned: bool = False

    def token_for_org(self, org_id: str | None, org_role: str = "member") -> str:
        register_test_signing_key(TEST_ISOLATION_KID, _public_key)
        return create_isolation_token(
            sub=self.clerk_user_id,
            org_id=org_id,
            org_role=org_role,
        )

    def headers_for_org(self, org_id: str | None, org_role: str = "member") -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token_for_org(org_id, org_role=org_role)}"}

    async def cleanup(self) -> None:
        """Deletes this user's memberships and user row cleanly."""
        if self._cleaned:
            return
        self._cleaned = True
        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM public.memberships WHERE user_id = $1::uuid;",
                    uuid.UUID(self.user_id),
                )
                await conn.execute(
                    "DELETE FROM public.users WHERE id = $1::uuid;",
                    uuid.UUID(self.user_id),
                )
        finally:
            await conn.close()


async def _cleanup_tenant_rows(tenant_uuid: uuid.UUID, user_ids: Sequence[uuid.UUID]) -> None:
    """
    Atomically cleans up protected child rows and deletes ``public.tenants`` row.
    Uses transactional ``ALTER TABLE ... DISABLE/ENABLE TRIGGER`` (never
    ``session_replication_role = 'replica'``) so ``ON DELETE CASCADE`` remains active
    and all three protective triggers are guaranteed re-enabled on commit or rollback.
    """
    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        async with conn.transaction():
            # 1. public.audit_logs (trg_audit_logs_immutable)
            await conn.execute(
                "ALTER TABLE public.audit_logs DISABLE TRIGGER trg_audit_logs_immutable;"
            )
            try:
                await conn.execute(
                    "DELETE FROM public.audit_logs WHERE tenant_id = $1::uuid;",
                    tenant_uuid,
                )
            finally:
                await conn.execute(
                    "ALTER TABLE public.audit_logs ENABLE TRIGGER trg_audit_logs_immutable;"
                )

            # 2. public.leave_ledger (trg_leave_ledger_immutable)
            await conn.execute(
                "ALTER TABLE public.leave_ledger DISABLE TRIGGER trg_leave_ledger_immutable;"
            )
            try:
                await conn.execute(
                    "DELETE FROM public.leave_ledger WHERE tenant_id = $1::uuid;",
                    tenant_uuid,
                )
            finally:
                await conn.execute(
                    "ALTER TABLE public.leave_ledger ENABLE TRIGGER trg_leave_ledger_immutable;"
                )

            # 3. public.attendance (trg_enforce_attendance_month_lock) + attendance_month_locks
            await conn.execute(
                "ALTER TABLE public.attendance DISABLE TRIGGER trg_enforce_attendance_month_lock;"
            )
            try:
                await conn.execute(
                    "DELETE FROM public.attendance WHERE tenant_id = $1::uuid;",
                    tenant_uuid,
                )
            finally:
                await conn.execute(
                    "ALTER TABLE public.attendance ENABLE TRIGGER trg_enforce_attendance_month_lock;"
                )

            await conn.execute(
                "DELETE FROM public.attendance_month_locks WHERE tenant_id = $1::uuid;",
                tenant_uuid,
            )

            # 4. Cascade-delete all remaining tenant-scoped rows
            await conn.execute(
                "DELETE FROM public.tenants WHERE id = $1::uuid;",
                tenant_uuid,
            )

            # 5. Remove ephemeral users only if they hold zero remaining memberships
            if user_ids:
                await conn.execute(
                    """
                    DELETE FROM public.users
                    WHERE id = ANY($1::uuid[])
                      AND NOT EXISTS (
                          SELECT 1 FROM public.memberships m WHERE m.user_id = public.users.id
                      );
                    """,
                    list(user_ids),
                )
    finally:
        await conn.close()


async def create_ephemeral_tenant(
    name_suffix: str | None = None,
    roles: Sequence[str] = ("owner", "manager", "employee"),
    with_employee_rows: bool = True,
) -> EphemeralTenant:
    """Creates an isolated tenant with users, memberships, JWTs, and optional employee rows."""
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    suffix = (name_suffix or uuid.uuid4().hex[:10]).lower().replace("-", "_")
    clerk_org_id = f"org_eph_{suffix}_{uuid.uuid4().hex[:6]}"
    tenant_name = f"Ephemeral Tenant {suffix}"

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        async with conn.transaction():
            tenant_id = await conn.fetchval(
                """
                INSERT INTO public.tenants (name, clerk_org_id, status)
                VALUES ($1, $2, 'active')
                RETURNING id;
                """,
                tenant_name,
                clerk_org_id,
            )

            role_rows = await conn.fetch("SELECT id, role_key FROM public.roles;")
            role_ids = {r["role_key"]: r["id"] for r in role_rows}

            users_by_role: dict[str, UserTestProfile] = {}
            employee_ids: dict[str, str] = {}
            dept_id_str: str | None = None

            if with_employee_rows:
                dept_id = await conn.fetchval(
                    """
                    INSERT INTO public.departments (tenant_id, name, code, description)
                    VALUES ($1::uuid, 'Core Ops', $2, 'Ephemeral factory department')
                    RETURNING id;
                    """,
                    tenant_id,
                    f"OPS{uuid.uuid4().hex[:4].upper()}",
                )
                dept_id_str = str(dept_id)

            for idx, role_key in enumerate(roles, start=1):
                if role_key not in role_ids:
                    raise ValueError(f"Unknown role_key '{role_key}' in create_ephemeral_tenant.")
                uid_tag = uuid.uuid4().hex[:8]
                clerk_user_id = f"eph_{role_key}_{suffix}_{uid_tag}"
                email = f"{role_key}.{uid_tag}@ephemeral-{suffix}.example"
                full_name = f"Ephemeral {role_key.title()} {suffix}"

                user_id = await conn.fetchval(
                    """
                    INSERT INTO public.users (email, clerk_user_id, name)
                    VALUES ($1, $2, $3)
                    RETURNING id;
                    """,
                    email,
                    clerk_user_id,
                    full_name,
                )

                is_hr_head = role_key == "owner"
                is_payroll_admin = role_key == "owner"
                mem_id = await conn.fetchval(
                    """
                    INSERT INTO public.memberships (
                        tenant_id, user_id, role_id, is_hr_head, is_payroll_admin, status
                    )
                    VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, 'active')
                    RETURNING id;
                    """,
                    tenant_id,
                    user_id,
                    role_ids[role_key],
                    is_hr_head,
                    is_payroll_admin,
                )

                token = create_isolation_token(
                    sub=clerk_user_id,
                    org_id=clerk_org_id,
                    org_role="admin" if role_key == "owner" else "member",
                )
                users_by_role[role_key] = UserTestProfile(
                    user_id=str(user_id),
                    clerk_user_id=clerk_user_id,
                    email=email,
                    membership_id=str(mem_id),
                    role_key=role_key,
                    is_hr_head=is_hr_head,
                    is_payroll_admin=is_payroll_admin,
                    token=token,
                )

                if with_employee_rows:
                    emp_id = await conn.fetchval(
                        """
                        INSERT INTO public.employees (
                            tenant_id, user_id, employee_code, full_name, email,
                            department_id, job_title, employment_type, join_date, status
                        )
                        VALUES (
                            $1::uuid, $2::uuid, $3, $4, $5,
                            $6::uuid, $7, 'full_time', $8, 'active'
                        )
                        RETURNING id;
                        """,
                        tenant_id,
                        user_id,
                        f"EPH-{idx:03d}-{uid_tag[:4].upper()}",
                        full_name,
                        email,
                        uuid.UUID(dept_id_str) if dept_id_str else None,
                        f"Test {role_key.title()}",
                        date(2025, 1, 1),
                    )
                    employee_ids[role_key] = str(emp_id)

        return EphemeralTenant(
            tenant_id=str(tenant_id),
            clerk_org_id=clerk_org_id,
            name=tenant_name,
            users=users_by_role,
            employee_ids=employee_ids,
            department_id=dept_id_str,
        )
    finally:
        await conn.close()


async def create_isolated_user(
    memberships: Sequence[tuple[str, str, bool, bool]] = (),
) -> IsolatedUser:
    """
    Creates an isolated RFC 2606 ``.example`` user with zero memberships by default.
    Optional ``memberships`` tuples: ``(tenant_id, role_key, is_hr_head, is_payroll_admin)``.
    """
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)
    tag = uuid.uuid4().hex[:10]
    clerk_user_id = f"eph_outsider_{tag}"
    email = f"outsider-{tag}@outsider.example"
    full_name = f"Isolated Outsider {tag}"

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        async with conn.transaction():
            user_id = await conn.fetchval(
                """
                INSERT INTO public.users (email, clerk_user_id, name)
                VALUES ($1, $2, $3)
                RETURNING id;
                """,
                email,
                clerk_user_id,
                full_name,
            )

            created_mems: list[str] = []
            if memberships:
                role_rows = await conn.fetch("SELECT id, role_key FROM public.roles;")
                role_ids = {r["role_key"]: r["id"] for r in role_rows}
                for tenant_id, role_key, is_hr_head, is_payroll_admin in memberships:
                    mem_id = await conn.fetchval(
                        """
                        INSERT INTO public.memberships (
                            tenant_id, user_id, role_id, is_hr_head, is_payroll_admin, status
                        )
                        VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, 'active')
                        RETURNING id;
                        """,
                        uuid.UUID(tenant_id),
                        user_id,
                        role_ids[role_key],
                        is_hr_head,
                        is_payroll_admin,
                    )
                    created_mems.append(str(mem_id))

        return IsolatedUser(
            user_id=str(user_id),
            clerk_user_id=clerk_user_id,
            email=email,
            name=full_name,
            membership_ids=created_mems,
        )
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def ephemeral_tenant() -> AsyncGenerator[EphemeralTenant, None]:
    """Pytest fixture providing an isolated ephemeral tenant cleaned up on teardown."""
    tenant = await create_ephemeral_tenant()
    try:
        yield tenant
    finally:
        await tenant.cleanup()


@pytest_asyncio.fixture
async def isolated_outsider() -> AsyncGenerator[IsolatedUser, None]:
    """Pytest fixture providing a zero-membership outsider user cleaned up on teardown."""
    outsider = await create_isolated_user(memberships=())
    try:
        yield outsider
    finally:
        await outsider.cleanup()
