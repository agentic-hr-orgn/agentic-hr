"""
Zero-Downtime Stale Policy Document Re-Index CLI (P2-40).

Discovers `indexed` and `needs_review` policy documents whose chunks were produced by an older
chunker version (`chunker_version != CHUNKER_VERSION`) or exceed `DEFAULT_MAX_TOKENS`, and
re-indexes them atomically via `PolicyIngestionService.reindex_document_atomic` without taking
active policies offline.

Usage:
    uv run --package agentic-hr-api python apps/api/scripts/reindex_policy_documents.py --tenant-id <UUID> --dry-run
    uv run --package agentic-hr-api python apps/api/scripts/reindex_policy_documents.py --all-tenants --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Allow direct execution from repository root or apps/api
_API_ROOT = Path(__file__).resolve().parents[1]
if str(_API_ROOT) not in sys.path:
    sys.path.insert(0, str(_API_ROOT))

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.tenant import set_tenant_context
from app.services.policy_ingestion_service import (
    PolicyDocumentNotFoundError,
    PolicyIngestionService,
    ReindexConflictError,
    compute_reindex_advisory_lock_key,
)

logger = logging.getLogger("agentic_hr.scripts.reindex_policy_documents")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

_TENANT_PAGE_SIZE = 100


async def iter_all_tenant_ids_keyset(batch_size: int = _TENANT_PAGE_SIZE) -> list[UUID]:
    """Keyset-paginates `public.tenants` using `MIGRATION_DATABASE_URL` without OFFSET drift."""
    db_url = settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL
    temp_engine = create_async_engine(db_url, echo=False)
    factory = async_sessionmaker(bind=temp_engine, class_=AsyncSession, expire_on_commit=False)
    tenant_ids: list[UUID] = []
    last_id: UUID | None = None
    try:
        async with factory() as admin_session:
            while True:
                if last_id is None:
                    res = await admin_session.execute(
                        text("SELECT id FROM public.tenants ORDER BY id ASC LIMIT :lim"),
                        {"lim": batch_size},
                    )
                else:
                    res = await admin_session.execute(
                        text(
                            "SELECT id FROM public.tenants "
                            "WHERE id > :last_id ORDER BY id ASC LIMIT :lim"
                        ),
                        {"last_id": last_id, "lim": batch_size},
                    )
                rows = [UUID(str(row[0])) for row in res.fetchall()]
                if not rows:
                    break
                tenant_ids.extend(rows)
                last_id = rows[-1]
                if len(rows) < batch_size:
                    break
        return tenant_ids
    finally:
        await temp_engine.dispose()


async def reindex_tenant_stale_documents(
    *,
    tenant_id: UUID | str,
    dry_run: bool = False,
    remaining_limit: int | None = None,
) -> dict[str, int]:
    """
    Finds stale policy documents for `tenant_id` under Forced RLS and either reports
    candidates (`dry_run=True`) or executes `reindex_document_atomic` per document.
    Logs and returns IDs and integer counts only (never document text or titles).
    """
    t_id = UUID(str(tenant_id))
    stats = {
        "stale_found": 0,
        "reindexed": 0,
        "would_reindex": 0,
        "skipped_contended": 0,
        "failed": 0,
    }

    async with AsyncSessionLocal() as session:
        stale_ids = await PolicyIngestionService.find_stale_documents(session, t_id)
        await session.rollback()

    if remaining_limit is not None:
        stale_ids = stale_ids[: max(0, remaining_limit)]

    stats["stale_found"] = len(stale_ids)

    for doc_id in stale_ids:
        if dry_run:
            lock_key = compute_reindex_advisory_lock_key(t_id, doc_id)
            async with AsyncSessionLocal() as probe_session:
                await set_tenant_context(probe_session, str(t_id))
                lock_acquired = bool(
                    (
                        await probe_session.execute(
                            text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
                            {"lock_key": lock_key},
                        )
                    ).scalar()
                )
                await probe_session.rollback()
            if not lock_acquired:
                stats["skipped_contended"] += 1
                logger.info(
                    "Dry-run skipped contended document: tenant_id=%s document_id=%s",
                    str(t_id),
                    str(doc_id),
                )
                continue
            stats["would_reindex"] += 1
            logger.info(
                "Dry-run stale candidate: tenant_id=%s document_id=%s",
                str(t_id),
                str(doc_id),
            )
            continue

        try:
            res = await PolicyIngestionService.reindex_document_atomic(t_id, doc_id)
            stats["reindexed"] += 1
            logger.info(
                "Reindexed document: tenant_id=%s document_id=%s old_chunks=%d new_chunks=%d "
                "reused=%d newly_embedded=%d",
                str(t_id),
                str(doc_id),
                int(res["old_chunk_count"]),
                int(res["new_chunk_count"]),
                int(res["reused_from_cache"]),
                int(res["newly_embedded"]),
            )
        except ReindexConflictError:
            stats["skipped_contended"] += 1
            logger.warning(
                "Skipped contended/concurrent document: tenant_id=%s document_id=%s",
                str(t_id),
                str(doc_id),
            )
        except PolicyDocumentNotFoundError:
            stats["skipped_contended"] += 1
            logger.warning(
                "Skipped missing document: tenant_id=%s document_id=%s",
                str(t_id),
                str(doc_id),
            )
        except Exception as exc:
            stats["failed"] += 1
            logger.error(
                "Reindex failed: tenant_id=%s document_id=%s error_class=%s",
                str(t_id),
                str(doc_id),
                type(exc).__name__,
            )

    return stats


async def _run_cli(args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit < 0:
        raise ValueError("--limit must be >= 0.")

    if args.tenant_id:
        tenant_ids = [UUID(args.tenant_id)]
    elif args.all_tenants:
        tenant_ids = await iter_all_tenant_ids_keyset()
    else:
        raise ValueError("Provide either --tenant-id <UUID> or --all-tenants.")

    totals = {
        "tenants_scanned": 0,
        "stale_found": 0,
        "reindexed": 0,
        "would_reindex": 0,
        "skipped_contended": 0,
        "failed": 0,
    }
    remaining = args.limit

    for t_id in tenant_ids:
        if remaining is not None and remaining <= 0:
            break
        totals["tenants_scanned"] += 1
        t_stats = await reindex_tenant_stale_documents(
            tenant_id=t_id,
            dry_run=args.dry_run,
            remaining_limit=remaining,
        )
        for key in ("stale_found", "reindexed", "would_reindex", "skipped_contended", "failed"):
            totals[key] += t_stats[key]
        if remaining is not None:
            remaining -= t_stats["stale_found"]

    logger.info(
        "Policy reindex summary: tenants_scanned=%d stale_found=%d reindexed=%d "
        "would_reindex=%d skipped_contended=%d failed=%d dry_run=%s",
        totals["tenants_scanned"],
        totals["stale_found"],
        totals["reindexed"],
        totals["would_reindex"],
        totals["skipped_contended"],
        totals["failed"],
        args.dry_run,
    )
    return 1 if totals["failed"] > 0 else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Atomically re-index stale policy documents without search downtime."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--tenant-id", help="Target single tenant UUID.")
    group.add_argument("--all-tenants", action="store_true", help="Iterate all tenants.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report stale policy document IDs without modifying the database.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of stale policy documents to process across this run.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
