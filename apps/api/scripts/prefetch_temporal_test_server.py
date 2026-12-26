"""
Prefetch & Verify Cached Temporal Test Server Binary for Offline Testing (P2-05).

Downloads (or reuses) the Temporal time-skipping test server binary into
``TEMPORAL_TEST_SERVER_CACHE_DIR`` (default ``<repo>/.cache/temporal-test-server``),
verifies executable presence and non-zero size, runs a fast offline smoke start/shutdown
with ``TEMPORAL_TEST_OFFLINE=1``, and prints binary path, size, and ``temporalio`` version.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parent.parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))


async def _prefetch_and_smoke_test() -> Path:
    from tests.support.temporal_env import (
        ensure_cached_test_server,
        start_time_skipping_env,
    )

    binary_path = await ensure_cached_test_server(allow_download=True)
    if not binary_path.is_file() or binary_path.stat().st_size <= 0:
        raise RuntimeError(f"Cached Temporal binary is missing or empty: {binary_path}")

    prev_offline = os.environ.get("TEMPORAL_TEST_OFFLINE")
    os.environ["TEMPORAL_TEST_OFFLINE"] = "1"
    try:
        env = await start_time_skipping_env()
        async with env:
            _ = env.client.namespace
    finally:
        if prev_offline is None:
            os.environ.pop("TEMPORAL_TEST_OFFLINE", None)
        else:
            os.environ["TEMPORAL_TEST_OFFLINE"] = prev_offline

    return binary_path


def main() -> int:
    import temporalio

    try:
        binary_path = asyncio.run(_prefetch_and_smoke_test())
    except Exception as exc:
        print(f"ERROR: Temporal test server prefetch failed: {exc}", file=sys.stderr)
        return 1

    size_bytes = binary_path.stat().st_size
    print(
        f"Temporal test server ready for offline tests:\n"
        f"  path: {binary_path}\n"
        f"  size_bytes: {size_bytes}\n"
        f"  temporalio_version: {temporalio.__version__}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
