"""
RLS-Enforced, Keyset-Paged Batched KEK Re-Wrap CLI (P2-50).

Re-wraps envelope-encrypted DEKs across all active tenants (or a single `--tenant-id`)
running strictly as the least-privilege application role (`DATABASE_URL`, Forced RLS active):
- `public.employees`: `cnic_encrypted`, `bank_account_encrypted`
- `public.connector_credentials`: `encrypted_access_token`, `encrypted_refresh_token`
- Opt-in `--include-documents`: `public.employee_documents` object wire bytes where
  `storage_encryption IN ('app_aes256gcm', 'app_envelope')`

Security & Operational Guarantees:
- Dry-run is the default; mutation requires explicit `--apply`.
- Uses optimistic `WHERE col = :old_serialized` updates on DB columns so concurrent writes are never clobbered.
- Uses generation-matched overwrites (`if_generation_match=int(meta.version_id)`) on GCS.
- Writes one `encryption.rewrap_batch` audit row per applied batch containing integer counts only.
- `--report` prints counts per table and per `wrapping_key_id` only — never plaintext, ciphertext, DEKs, or KEKs.
- Exits non-zero immediately on any decryption, AAD, or SHA-256 verification failure.

Usage:
    uv run --package agentic-hr-api python apps/api/scripts/rewrap_encrypted_fields.py --dry-run --report
    uv run --package agentic-hr-api python apps/api/scripts/rewrap_encrypted_fields.py --apply --batch-size 200 --include-documents --report
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_API_ROOT = Path(__file__).resolve().parents[1]
if str(_API_ROOT) not in sys.path:
    sys.path.insert(0, str(_API_ROOT))

from app.core.config import settings
from app.core.encryption import (
    EncryptedFieldPayload,
    EncryptionContext,
    FieldEncryptionError,
    KeyProvider,
    LocalKeyProvider,
    decrypt_bytes,
    rewrap_bytes,
    rewrap_payload,
    validate_key_id,
)
from app.models.connector import ConnectorCredential
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.tenant import commit_and_reset_tenant, set_tenant_context
from app.services.audit_service import write_audit
from app.services.object_storage import (
    GcsObjectStorage,
    ObjectStorageProvider,
    get_object_storage,
)

logger = logging.getLogger("agentic_hr.scripts.rewrap_encrypted_fields")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

_OBJECT_PROVIDERS = ("local", "s3", "gcs", "memory")
_ENCRYPTED_DOC_MODES = ("app_aes256gcm", "app_envelope")
_TENANT_PAGE_SIZE = 200


@dataclass
class TableRewrapStats:
    scanned_rows: int = 0
    rewrapped_rows: int = 0
    rewrapped_fields: int = 0
    already_current_fields: int = 0
    skipped_from_key_filter: int = 0
    skipped_concurrent: int = 0
    verification_failures: int = 0
    batches_applied: int = 0
    key_id_counts_before: Counter[str] = field(default_factory=Counter)
    key_id_counts_after: Counter[str] = field(default_factory=Counter)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned_rows": self.scanned_rows,
            "rewrapped_rows": self.rewrapped_rows,
            "rewrapped_fields": self.rewrapped_fields,
            "already_current_fields": self.already_current_fields,
            "skipped_from_key_filter": self.skipped_from_key_filter,
            "skipped_concurrent": self.skipped_concurrent,
            "verification_failures": self.verification_failures,
            "batches_applied": self.batches_applied,
            "key_ids_before": dict(sorted(self.key_id_counts_before.items())),
            "key_ids_after": dict(sorted(self.key_id_counts_after.items())),
        }


@dataclass(frozen=True)
class _ColumnSpec:
    attr_name: str
    field_name: str


@dataclass(frozen=True)
class _TableSpec:
    table_name: str
    model_cls: type[Employee | ConnectorCredential]
    entity_type: str
    columns: tuple[_ColumnSpec, ...]


_DB_TABLE_SPECS: tuple[_TableSpec, ...] = (
    _TableSpec(
        table_name="employees",
        model_cls=Employee,
        entity_type="employee",
        columns=(
            _ColumnSpec(attr_name="cnic_encrypted", field_name="cnic"),
            _ColumnSpec(attr_name="bank_account_encrypted", field_name="bank_account"),
        ),
    ),
    _TableSpec(
        table_name="connector_credentials",
        model_cls=ConnectorCredential,
        entity_type="connector_credential",
        columns=(
            _ColumnSpec(attr_name="encrypted_access_token", field_name="access_token"),
            _ColumnSpec(attr_name="encrypted_refresh_token", field_name="refresh_token"),
        ),
    ),
)


async def _iter_active_tenant_ids(
    session: AsyncSession,
    *,
    only_tenant_id: UUID | None = None,
) -> list[UUID]:
    if only_tenant_id is not None:
        return [only_tenant_id]

    tenant_ids: list[UUID] = []
    after_id: UUID | None = None
    while True:
        rows = (
            await session.execute(
                text("SELECT tenant_id FROM public.active_tenant_ids_page(:p_limit, :p_after)"),
                {"p_limit": _TENANT_PAGE_SIZE, "p_after": after_id},
            )
        ).fetchall()
        if not rows:
            break
        for row in rows:
            tid = UUID(str(row[0]))
            tenant_ids.append(tid)
            after_id = tid
        if len(rows) < _TENANT_PAGE_SIZE:
            break
    return tenant_ids


def _inspect_wrapping_key_id(serialized: str) -> str:
    payload = EncryptedFieldPayload.deserialize(serialized)
    return payload.wrapping_key_id


async def _rewrap_db_table_for_tenant(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    spec: _TableSpec,
    provider: KeyProvider,
    target_key_id: str,
    apply_changes: bool,
    batch_size: int,
    from_key_id: str | None,
    remaining_row_budget: int | None,
    stats: TableRewrapStats,
) -> int:
    """Re-wraps one DB table for a single tenant. Returns rows consumed against `--max-rows`."""
    await set_tenant_context(session, str(tenant_id))
    model = spec.model_cls
    last_id: UUID | None = None
    consumed = 0

    while True:
        if remaining_row_budget is not None and consumed >= remaining_row_budget:
            break

        effective_limit = batch_size
        if remaining_row_budget is not None:
            effective_limit = min(batch_size, remaining_row_budget - consumed)

        stmt = (
            select(model)
            .where(model.tenant_id == tenant_id)
            .order_by(model.id.asc())
            .limit(effective_limit)
        )
        if last_id is not None:
            stmt = stmt.where(model.id > last_id)

        rows = (await session.execute(stmt)).scalars().all()
        if not rows:
            break

        batch_rewrapped_rows = 0
        batch_rewrapped_fields = 0
        batch_already_current = 0
        batch_skipped_concurrent = 0
        now_utc = datetime.now(UTC)

        for row in rows:
            last_id = row.id
            consumed += 1
            stats.scanned_rows += 1
            row_changed = False

            for col_spec in spec.columns:
                raw_val = getattr(row, col_spec.attr_name)
                if not raw_val:
                    continue

                try:
                    current_key_id = _inspect_wrapping_key_id(raw_val)
                except FieldEncryptionError as exc:
                    stats.verification_failures += 1
                    logger.error(
                        "Re-wrap envelope parse failed: table=%s tenant_id=%s record_id=%s field=%s error=%s",
                        spec.table_name,
                        str(tenant_id),
                        str(row.id),
                        col_spec.field_name,
                        type(exc).__name__,
                    )
                    await session.rollback()
                    return consumed

                stats.key_id_counts_before[current_key_id] += 1

                if from_key_id is not None and current_key_id != from_key_id:
                    stats.skipped_from_key_filter += 1
                    stats.key_id_counts_after[current_key_id] += 1
                    continue

                ctx = EncryptionContext(
                    tenant_id=str(tenant_id),
                    entity_type=spec.entity_type,
                    record_id=str(row.id),
                    field_name=col_spec.field_name,
                )
                try:
                    new_val = rewrap_payload(
                        raw_val,
                        ctx,
                        target_key_id=target_key_id,
                        key_provider=provider,
                    )
                except FieldEncryptionError as exc:
                    stats.verification_failures += 1
                    logger.error(
                        "Re-wrap verification failed: table=%s tenant_id=%s record_id=%s field=%s error=%s",
                        spec.table_name,
                        str(tenant_id),
                        str(row.id),
                        col_spec.field_name,
                        type(exc).__name__,
                    )
                    await session.rollback()
                    return consumed

                if new_val == raw_val:
                    stats.already_current_fields += 1
                    batch_already_current += 1
                    stats.key_id_counts_after[current_key_id] += 1
                    continue

                if apply_changes:
                    col_attr = getattr(model, col_spec.attr_name)
                    upd = (
                        update(model)
                        .where(
                            model.id == row.id,
                            model.tenant_id == tenant_id,
                            col_attr == raw_val,
                        )
                        .values({col_spec.attr_name: new_val, "updated_at": now_utc})
                    )
                    res = await session.execute(upd)
                    if res.rowcount != 1:
                        stats.skipped_concurrent += 1
                        batch_skipped_concurrent += 1
                        stats.key_id_counts_after[current_key_id] += 1
                        continue

                row_changed = True
                stats.rewrapped_fields += 1
                batch_rewrapped_fields += 1
                stats.key_id_counts_after[target_key_id] += 1

            if row_changed:
                stats.rewrapped_rows += 1
                batch_rewrapped_rows += 1

        if apply_changes and batch_rewrapped_fields > 0:
            await write_audit(
                session,
                action="encryption.rewrap_batch",
                target_type=spec.table_name,
                target_id=None,
                details={
                    "table": spec.table_name,
                    "target_key_id": target_key_id,
                    "from_key_id": from_key_id,
                    "scanned_rows": len(rows),
                    "rewrapped_rows": batch_rewrapped_rows,
                    "rewrapped_fields": batch_rewrapped_fields,
                    "already_current_fields": batch_already_current,
                    "skipped_concurrent": batch_skipped_concurrent,
                },
                tenant_id=tenant_id,
            )
            await commit_and_reset_tenant(session, tenant_id)
            stats.batches_applied += 1
        elif apply_changes:
            await session.rollback()
            await set_tenant_context(session, str(tenant_id))

        if len(rows) < effective_limit:
            break

    return consumed


async def _rewrap_documents_for_tenant(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: KeyProvider,
    target_key_id: str,
    apply_changes: bool,
    batch_size: int,
    from_key_id: str | None,
    remaining_row_budget: int | None,
    stats: TableRewrapStats,
    storage_override: ObjectStorageProvider | None = None,
) -> int:
    """Re-wraps app-layer encrypted `employee_documents` object wire bytes."""
    await set_tenant_context(session, str(tenant_id))
    last_id: UUID | None = None
    consumed = 0

    while True:
        if remaining_row_budget is not None and consumed >= remaining_row_budget:
            break

        effective_limit = batch_size
        if remaining_row_budget is not None:
            effective_limit = min(batch_size, remaining_row_budget - consumed)

        stmt = (
            select(EmployeeDocument)
            .where(
                EmployeeDocument.tenant_id == tenant_id,
                EmployeeDocument.storage_encryption.in_(_ENCRYPTED_DOC_MODES),
                EmployeeDocument.storage_provider.in_(_OBJECT_PROVIDERS),
            )
            .order_by(EmployeeDocument.id.asc())
            .limit(effective_limit)
        )
        if last_id is not None:
            stmt = stmt.where(EmployeeDocument.id > last_id)

        rows = (await session.execute(stmt)).scalars().all()
        if not rows:
            break

        batch_rewrapped_rows = 0
        batch_already_current = 0

        for doc in rows:
            last_id = doc.id
            consumed += 1
            stats.scanned_rows += 1
            storage = storage_override or get_object_storage(doc.storage_provider)
            ctx = EncryptionContext(
                tenant_id=str(tenant_id),
                entity_type="employee_document",
                record_id=doc.storage_key,
                field_name="content",
            )

            try:
                wire_bytes = await storage.get(doc.storage_key, tenant_id=str(tenant_id))
                current_key_id = _inspect_wrapping_key_id(wire_bytes.decode("utf-8"))
            except (FieldEncryptionError, FileNotFoundError, UnicodeDecodeError, ValueError) as exc:
                stats.verification_failures += 1
                logger.error(
                    "Document re-wrap fetch/parse failed: tenant_id=%s document_id=%s error=%s",
                    str(tenant_id),
                    str(doc.id),
                    type(exc).__name__,
                )
                await session.rollback()
                return consumed

            stats.key_id_counts_before[current_key_id] += 1

            if from_key_id is not None and current_key_id != from_key_id:
                stats.skipped_from_key_filter += 1
                stats.key_id_counts_after[current_key_id] += 1
                continue

            try:
                if doc.content_sha256:
                    plaintext = decrypt_bytes(wire_bytes, ctx, key_provider=provider)
                    actual_sha = hashlib.sha256(plaintext).hexdigest()
                    if not hmac.compare_digest(actual_sha, doc.content_sha256.strip().lower()):
                        raise ValueError("Document plaintext SHA-256 mismatch before re-wrap.")
                new_wire = rewrap_bytes(
                    wire_bytes,
                    ctx,
                    target_key_id=target_key_id,
                    key_provider=provider,
                )
            except (FieldEncryptionError, ValueError) as exc:
                stats.verification_failures += 1
                logger.error(
                    "Document re-wrap verification failed: tenant_id=%s document_id=%s error=%s",
                    str(tenant_id),
                    str(doc.id),
                    type(exc).__name__,
                )
                await session.rollback()
                return consumed

            if new_wire == wire_bytes:
                stats.already_current_fields += 1
                batch_already_current += 1
                stats.key_id_counts_after[current_key_id] += 1
                continue

            if apply_changes:
                new_wire_sha = hashlib.sha256(new_wire).hexdigest()
                try:
                    if isinstance(storage, GcsObjectStorage):
                        meta = await storage.head(doc.storage_key, tenant_id=str(tenant_id))
                        gen = int(meta.version_id) if meta.version_id is not None else None
                        await storage.put(
                            doc.storage_key,
                            new_wire,
                            "application/octet-stream",
                            new_wire_sha,
                            tenant_id=str(tenant_id),
                            if_generation_match=gen,
                        )
                    else:
                        await storage.put(
                            doc.storage_key,
                            new_wire,
                            "application/octet-stream",
                            new_wire_sha,
                            tenant_id=str(tenant_id),
                        )
                except Exception as exc:
                    stats.verification_failures += 1
                    logger.error(
                        "Document re-wrap write failed: tenant_id=%s document_id=%s error=%s",
                        str(tenant_id),
                        str(doc.id),
                        type(exc).__name__,
                    )
                    await session.rollback()
                    return consumed

            stats.rewrapped_rows += 1
            stats.rewrapped_fields += 1
            batch_rewrapped_rows += 1
            stats.key_id_counts_after[target_key_id] += 1

        if apply_changes and batch_rewrapped_rows > 0:
            await write_audit(
                session,
                action="encryption.rewrap_batch",
                target_type="employee_documents",
                target_id=None,
                details={
                    "table": "employee_documents",
                    "target_key_id": target_key_id,
                    "from_key_id": from_key_id,
                    "scanned_rows": len(rows),
                    "rewrapped_rows": batch_rewrapped_rows,
                    "rewrapped_fields": batch_rewrapped_rows,
                    "already_current_fields": batch_already_current,
                    "skipped_concurrent": 0,
                },
                tenant_id=tenant_id,
            )
            await commit_and_reset_tenant(session, tenant_id)
            stats.batches_applied += 1
        elif apply_changes:
            await session.rollback()
            await set_tenant_context(session, str(tenant_id))

        if len(rows) < effective_limit:
            break

    return consumed


async def run_rewrap(
    *,
    apply_changes: bool = False,
    batch_size: int = 200,
    from_key_id: str | None = None,
    max_rows: int | None = None,
    include_documents: bool = False,
    tenant_id: UUID | None = None,
    key_provider: KeyProvider | None = None,
    target_key_id: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    storage_override: ObjectStorageProvider | None = None,
) -> dict[str, Any]:
    """Executes the batched KEK re-wrap across active tenants and returns a secret-free report."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1.")
    if max_rows is not None and max_rows < 1:
        raise ValueError("max_rows must be >= 1 when specified.")
    if from_key_id is not None:
        from_key_id = validate_key_id(from_key_id, setting_name="from_key_id")

    provider = key_provider or LocalKeyProvider()
    if target_key_id is not None:
        resolved_target = validate_key_id(target_key_id, setting_name="target_key_id")
    else:
        active_id = getattr(provider, "active_key_id", None)
        if not isinstance(active_id, str) or not active_id:
            raise ValueError("target_key_id must be specified for providers without active_key_id.")
        resolved_target = validate_key_id(active_id, setting_name="FIELD_ENCRYPTION_KEY_ID")

    owns_engine = session_factory is None
    engine = None
    if session_factory is None:
        engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool, echo=False)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    table_stats: dict[str, TableRewrapStats] = {
        spec.table_name: TableRewrapStats() for spec in _DB_TABLE_SPECS
    }
    if include_documents:
        table_stats["employee_documents"] = TableRewrapStats()

    total_consumed = 0
    tenants_processed = 0
    try:
        async with session_factory() as discovery_session:
            tenant_ids = await _iter_active_tenant_ids(discovery_session, only_tenant_id=tenant_id)

        for tid in tenant_ids:
            if max_rows is not None and total_consumed >= max_rows:
                break
            tenants_processed += 1

            async with session_factory() as session:
                for spec in _DB_TABLE_SPECS:
                    remaining = (max_rows - total_consumed) if max_rows is not None else None
                    if remaining is not None and remaining <= 0:
                        break
                    stats = table_stats[spec.table_name]
                    consumed = await _rewrap_db_table_for_tenant(
                        session,
                        tenant_id=tid,
                        spec=spec,
                        provider=provider,
                        target_key_id=resolved_target,
                        apply_changes=apply_changes,
                        batch_size=batch_size,
                        from_key_id=from_key_id,
                        remaining_row_budget=remaining,
                        stats=stats,
                    )
                    total_consumed += consumed
                    if stats.verification_failures > 0:
                        break

                if (
                    include_documents
                    and all(s.verification_failures == 0 for s in table_stats.values())
                    and (max_rows is None or total_consumed < max_rows)
                ):
                    remaining = (max_rows - total_consumed) if max_rows is not None else None
                    doc_stats = table_stats["employee_documents"]
                    consumed = await _rewrap_documents_for_tenant(
                        session,
                        tenant_id=tid,
                        provider=provider,
                        target_key_id=resolved_target,
                        apply_changes=apply_changes,
                        batch_size=batch_size,
                        from_key_id=from_key_id,
                        remaining_row_budget=remaining,
                        stats=doc_stats,
                        storage_override=storage_override,
                    )
                    total_consumed += consumed

            if any(s.verification_failures > 0 for s in table_stats.values()):
                break
    finally:
        if owns_engine and engine is not None:
            await engine.dispose()

    total_failures = sum(s.verification_failures for s in table_stats.values())
    return {
        "mode": "apply" if apply_changes else "dry_run",
        "target_key_id": resolved_target,
        "from_key_id": from_key_id,
        "include_documents": include_documents,
        "tenants_processed": tenants_processed,
        "total_verification_failures": total_failures,
        "ok": total_failures == 0,
        "tables": {name: stats.to_dict() for name, stats in table_stats.items()},
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="RLS-enforced batched KEK re-wrap utility for encrypted HR fields and documents."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify envelopes and report key distribution without mutating data (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply DEK re-wrapping changes and write encryption.rewrap_batch audit rows.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=200,
        help="Maximum rows processed per keyset page / batch (default: 200).",
    )
    parser.add_argument(
        "--from-key-id",
        type=str,
        default=None,
        help="Only re-wrap envelopes currently wrapped by this specific historical key ID.",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="Optional cap on total rows scanned in this run (for staged rollouts / resume).",
    )
    parser.add_argument(
        "--include-documents",
        action="store_true",
        help="Also re-wrap app-layer encrypted employee_documents object wire bytes.",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Print a secret-free JSON summary report per table and per wrapping_key_id.",
    )
    parser.add_argument(
        "--tenant-id",
        type=str,
        default=None,
        help="Optional single tenant UUID to process.",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    tenant_uuid = UUID(args.tenant_id) if args.tenant_id else None
    report = asyncio.run(
        run_rewrap(
            apply_changes=bool(args.apply),
            batch_size=int(args.batch_size),
            from_key_id=args.from_key_id,
            max_rows=args.max_rows,
            include_documents=bool(args.include_documents),
            tenant_id=tenant_uuid,
        )
    )
    if args.report:
        print(json.dumps(report, indent=2, sort_keys=True))
    if not report["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
