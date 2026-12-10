"""
Tenant-Scoped, Idempotent SHA-256 Storage Checksum Backfill Script (P2-31 / Migration 0025).

Reads legacy `employee_documents` and `policy_documents` rows with `content_sha256 IS NULL`
and `storage_provider IN ('local', 's3', 'gcs')`, computes plaintext SHA-256 digests in
memory (streaming local unencrypted files in 64KB chunks; never writing bytes to logs or
temporary files), and persists `content_sha256` under Forced PostgreSQL RLS.

Usage:
    uv run --package agentic-hr-api python apps/api/scripts/backfill_storage_checksums.py --tenant-id <UUID>
    uv run --package agentic-hr-api python apps/api/scripts/backfill_storage_checksums.py --all-tenants --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Allow direct execution from repository root or apps/api
_API_ROOT = Path(__file__).resolve().parents[1]
if str(_API_ROOT) not in sys.path:
    sys.path.insert(0, str(_API_ROOT))

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.employee_document import EmployeeDocument
from app.models.policy_document import PolicyDocument
from app.models.tenant import set_tenant_context
from app.services.storage_helper import StorageHelper

logger = logging.getLogger("agentic_hr.scripts.backfill_storage_checksums")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

BACKFILLABLE_PROVIDERS = ("local", "s3", "gcs")
_HASH_CHUNK_BYTES = 64 * 1024


def _stream_hash_local_file(file_path: Path) -> str:
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError("Local file not found at resolved path for key.")
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


async def _compute_row_sha256(
    *,
    tenant_id: UUID,
    document_id: UUID,
    storage_provider: str,
    storage_key: str,
    storage_encryption: str,
    entity_type: str,
) -> str:
    is_encrypted = storage_encryption == "app_aes256gcm"
    if storage_provider == "local" and not is_encrypted:
        local_path = StorageHelper._resolve_local_path(tenant_id, storage_key)
        return await asyncio.to_thread(_stream_hash_local_file, local_path)

    plaintext = await StorageHelper.read_file(
        tenant_id=tenant_id,
        storage_provider=storage_provider,
        storage_key=storage_key,
        expected_sha256=None,
        encrypted=is_encrypted,
        document_id=document_id,
        encryption_entity_type=entity_type,
    )
    return hashlib.sha256(plaintext).hexdigest()


async def backfill_tenant_checksums(
    session: AsyncSession,
    *,
    tenant_id: UUID | str,
    dry_run: bool = False,
    batch_size: int = 100,
) -> dict[str, int]:
    """
    Idempotently computes and stores `content_sha256` for all unhashed `employee_documents`
    and `policy_documents` belonging to `tenant_id`.
    """
    t_id = UUID(str(tenant_id))
    await set_tenant_context(session, str(t_id))

    stats = {
        "scanned": 0,
        "updated": 0,
        "skipped_missing": 0,
        "failed": 0,
    }

    for model_cls, entity_type in (
        (EmployeeDocument, "employee_document"),
        (PolicyDocument, "policy_document"),
    ):
        last_id: UUID | None = None
        while True:
            stmt = (
                select(model_cls)
                .where(
                    model_cls.tenant_id == t_id,
                    model_cls.content_sha256.is_(None),
                    model_cls.storage_provider.in_(BACKFILLABLE_PROVIDERS),
                )
                .order_by(model_cls.id.asc())
                .limit(batch_size)
            )
            if last_id is not None:
                stmt = stmt.where(model_cls.id > last_id)

            rows = (await session.execute(stmt)).scalars().all()
            if not rows:
                break

            for row in rows:
                last_id = row.id
                stats["scanned"] += 1
                try:
                    digest = await _compute_row_sha256(
                        tenant_id=t_id,
                        document_id=row.id,
                        storage_provider=row.storage_provider,
                        storage_key=row.storage_key,
                        storage_encryption=row.storage_encryption,
                        entity_type=entity_type,
                    )
                    if not dry_run:
                        row.content_sha256 = digest
                    stats["updated"] += 1
                    logger.info(
                        "Backfill checksum computed: tenant_id=%s entity_type=%s document_id=%s "
                        "storage_provider=%s dry_run=%s",
                        str(t_id),
                        entity_type,
                        str(row.id),
                        row.storage_provider,
                        dry_run,
                    )
                except FileNotFoundError:
                    stats["skipped_missing"] += 1
                    logger.warning(
                        "Backfill skipped missing object: tenant_id=%s entity_type=%s "
                        "document_id=%s storage_provider=%s storage_key=%s",
                        str(t_id),
                        entity_type,
                        str(row.id),
                        row.storage_provider,
                        row.storage_key,
                    )
                except Exception as exc:
                    stats["failed"] += 1
                    logger.error(
                        "Backfill failed: tenant_id=%s entity_type=%s document_id=%s "
                        "storage_provider=%s error=%s",
                        str(t_id),
                        entity_type,
                        str(row.id),
                        row.storage_provider,
                        type(exc).__name__,
                    )

            if not dry_run:
                await session.commit()
                await set_tenant_context(session, str(t_id))

            # In dry-run mode rows remain content_sha256 IS NULL, so advance with keyset last_id;
            # when rows are updated, re-querying still advances past last_id cleanly.
            if len(rows) < batch_size:
                break

    return stats


async def _list_all_tenant_ids() -> list[UUID]:
    db_url = settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL
    temp_engine = create_async_engine(db_url, echo=False)
    factory = async_sessionmaker(bind=temp_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as admin_session:
            res = await admin_session.execute(text("SELECT id FROM public.tenants ORDER BY id ASC"))
            return [UUID(str(row[0])) for row in res.fetchall()]
    finally:
        await temp_engine.dispose()


async def _run_cli(args: argparse.Namespace) -> int:
    if args.tenant_id:
        tenant_ids = [UUID(args.tenant_id)]
    elif args.all_tenants:
        tenant_ids = await _list_all_tenant_ids()
    else:
        raise ValueError("Provide either --tenant-id <UUID> or --all-tenants.")

    total = {"scanned": 0, "updated": 0, "skipped_missing": 0, "failed": 0}
    async with AsyncSessionLocal() as session:
        for t_id in tenant_ids:
            stats = await backfill_tenant_checksums(
                session,
                tenant_id=t_id,
                dry_run=args.dry_run,
                batch_size=args.batch_size,
            )
            for k in total:
                total[k] += stats[k]

    logger.info(
        "Storage checksum backfill finished: tenants=%d scanned=%d updated=%d skipped_missing=%d failed=%d dry_run=%s",
        len(tenant_ids),
        total["scanned"],
        total["updated"],
        total["skipped_missing"],
        total["failed"],
        args.dry_run,
    )
    return 1 if total["failed"] > 0 else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill missing content_sha256 digests on employee_documents and policy_documents."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--tenant-id", help="Target single tenant UUID.")
    group.add_argument("--all-tenants", action="store_true", help="Iterate all tenants.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Compute checksums without writing DB updates."
    )
    parser.add_argument("--batch-size", type=int, default=100, help="Batch size per query.")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
