"""
Live-Schema Security Invariant Verification Suite (Pre-Stage-8 Criterion 9).

Proves:
- Positive live check: all 8 Criterion 9 invariants pass with zero violations against the
  migrated PostgreSQL schema (`0030 (head)`).
- Negative adversarial checks (inside rolled-back admin transactions): each invariant rule
  deterministically catches a planted violation (unforced tenant table, write policy without
  WITH CHECK, non-security_invoker view, TRUNCATE grant, append-only UPDATE/DELETE grant,
  disabled attendance month-lock trigger, SECURITY DEFINER without pinned search_path, and
  privileged role attribute).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.schema_invariants import (
    APP_ROLE_NAME,
    ATTENDANCE_LOCK_TRIGGER_NAME,
    check_all_schema_invariants,
    check_app_role_attributes,
    check_append_only_table_grants,
    check_attendance_lock_trigger,
    check_forced_rls,
    check_no_truncate_grants,
    check_security_definer_search_path,
    check_security_invoker_views,
    check_write_policies_with_check,
)


def _migrator_sqlalchemy_url() -> str:
    raw = settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL
    if raw.startswith("postgresql://"):
        return raw.replace("postgresql://", "postgresql+asyncpg://", 1)
    return raw


@pytest.mark.asyncio
async def test_live_schema_satisfies_all_criterion9_invariants() -> None:
    engine = create_async_engine(_migrator_sqlalchemy_url(), poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as conn:
            report = await check_all_schema_invariants(conn, role_name=APP_ROLE_NAME)
            assert report.ok is True, f"Live schema invariant violations: {report.all_violations}"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_negative_catches_unforced_tenant_table_and_policy_without_with_check() -> None:
    suffix = uuid.uuid4().hex[:10]
    tbl_name = f"_inv_probe_{suffix}"
    pol_name = f"_inv_bad_upd_{suffix}"
    engine = create_async_engine(_migrator_sqlalchemy_url(), poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.execute(
                    text(f"CREATE TABLE public.{tbl_name} (id uuid PRIMARY KEY, tenant_id uuid);")
                )
                unforced = await check_forced_rls(conn)
                assert any(v.object_name == f"public.{tbl_name}" for v in unforced)

                # Enable & force RLS, then add UPDATE policy missing WITH CHECK
                await conn.execute(
                    text(f"ALTER TABLE public.{tbl_name} ENABLE ROW LEVEL SECURITY;")
                )
                await conn.execute(text(f"ALTER TABLE public.{tbl_name} FORCE ROW LEVEL SECURITY;"))
                await conn.execute(
                    text(
                        f"CREATE POLICY {pol_name} ON public.{tbl_name} "
                        "FOR UPDATE USING (tenant_id IS NOT NULL);"
                    )
                )
                missing_wc = await check_write_policies_with_check(conn)
                assert any(v.object_name == f"public.{tbl_name}.{pol_name}" for v in missing_wc)
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_negative_catches_insecure_view_and_truncate_grant() -> None:
    suffix = uuid.uuid4().hex[:10]
    view_name = f"_inv_view_{suffix}"
    tbl_name = f"_inv_trunc_{suffix}"
    engine = create_async_engine(_migrator_sqlalchemy_url(), poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.execute(text(f"CREATE VIEW public.{view_name} AS SELECT 1 AS ok;"))
                insecure_views = await check_security_invoker_views(conn)
                assert any(v.object_name == f"public.{view_name}" for v in insecure_views)

                await conn.execute(text(f"CREATE TABLE public.{tbl_name} (id uuid PRIMARY KEY);"))
                await conn.execute(
                    text(f"GRANT TRUNCATE ON TABLE public.{tbl_name} TO {APP_ROLE_NAME};")
                )
                trunc_hits = await check_no_truncate_grants(conn, role_name=APP_ROLE_NAME)
                assert any(v.object_name == f"public.{tbl_name}" for v in trunc_hits)
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_negative_catches_append_only_grant_and_disabled_trigger_and_secdef() -> None:
    suffix = uuid.uuid4().hex[:10]
    fn_name = f"_inv_secdef_{suffix}"
    engine = create_async_engine(_migrator_sqlalchemy_url(), poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.execute(
                    text(f"GRANT UPDATE (action) ON TABLE public.audit_logs TO {APP_ROLE_NAME};")
                )
                await conn.execute(
                    text(
                        f"GRANT UPDATE (content) ON TABLE public.chat_messages TO {APP_ROLE_NAME};"
                    )
                )
                await conn.execute(
                    text(f"GRANT DELETE ON TABLE public.leave_ledger TO {APP_ROLE_NAME};")
                )
                ao_hits = await check_append_only_table_grants(conn, role_name=APP_ROLE_NAME)
                objects = {v.object_name for v in ao_hits}
                assert "public.audit_logs.action" in objects
                assert "public.chat_messages.content" in objects
                assert "public.leave_ledger" in objects

                await conn.execute(
                    text(
                        f"ALTER TABLE public.attendance DISABLE TRIGGER {ATTENDANCE_LOCK_TRIGGER_NAME};"
                    )
                )
                trg_hits = await check_attendance_lock_trigger(conn)
                assert trg_hits and "not enabled" in trg_hits[0].detail

                await conn.execute(
                    text(
                        f"CREATE FUNCTION public.{fn_name}() RETURNS integer "
                        "LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$;"
                    )
                )
                sd_hits = await check_security_definer_search_path(conn)
                assert any(v.object_name == f"public.{fn_name}" for v in sd_hits)

                # Superuser role check fails closed
                role_hits = await check_app_role_attributes(conn, role_name="postgres")
                assert any("NOSUPERUSER" in v.detail for v in role_hits)
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()
