"""
Offline-Hermetic Temporal Test Server Helper Guard Tests (P2-05).

Verifies:
1. Source & AST scan fails if any test file outside ``tests/support/temporal_env.py``
   calls ``WorkflowEnvironment.start_time_skipping`` or ``WorkflowEnvironment.start_local``.
2. ``TEMPORAL_TEST_OFFLINE=1`` with an empty cache dir raises
   ``TemporalTestServerUnavailable`` mentioning the exact prefetch command and performs
   zero download/network calls.
3. Zero-byte corrupt cached binaries are purged and rejected offline.
4. Valid cached binaries and ``TEMPORAL_TEST_SERVER_PATH`` overrides pass
   ``test_server_existing_path`` directly without downloading.
5. Concurrent ``start_time_skipping_env()`` calls safely share the cached binary.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from temporalio.testing import WorkflowEnvironment

from tests.support import temporal_env
from tests.support.temporal_env import (
    TemporalTestServerUnavailable,
    expected_test_server_filename,
    start_time_skipping_env,
)

TESTS_DIR = Path(__file__).resolve().parent
HELPER_FILE = (TESTS_DIR / "support" / "temporal_env.py").resolve()


def _find_direct_workflow_env_starts(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("start_time_skipping", "start_local")
        ):
            owner = node.func.value
            if isinstance(owner, ast.Name) and owner.id == "WorkflowEnvironment":
                hits.append(
                    f"{path.relative_to(TESTS_DIR).as_posix()}:{node.lineno}: "
                    f"direct WorkflowEnvironment.{node.func.attr}()"
                )
    return hits


def test_01_no_direct_workflow_environment_start_calls_in_tests() -> None:
    """Every Temporal test must route through tests.support.temporal_env."""
    violations: list[str] = []
    for py_file in sorted(TESTS_DIR.rglob("*.py")):
        if py_file.resolve() == HELPER_FILE:
            continue
        violations.extend(_find_direct_workflow_env_starts(py_file))

    assert not violations, (
        "Direct WorkflowEnvironment start calls found outside tests/support/temporal_env.py:\n"
        + "\n".join(violations)
    )


@pytest.mark.asyncio
async def test_02_offline_empty_cache_raises_with_prefetch_command_and_no_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline cache miss fails immediately with zero calls to WorkflowEnvironment."""
    monkeypatch.setenv("TEMPORAL_TEST_OFFLINE", "1")
    monkeypatch.setenv("TEMPORAL_TEST_SERVER_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("TEMPORAL_TEST_SERVER_PATH", raising=False)

    with patch.object(
        WorkflowEnvironment, "start_time_skipping", new_callable=AsyncMock
    ) as mock_start:
        with pytest.raises(
            TemporalTestServerUnavailable,
            match="prefetch_temporal_test_server.py",
        ):
            await start_time_skipping_env()
        mock_start.assert_not_called()


@pytest.mark.asyncio
async def test_03_corrupt_zero_byte_cache_entry_is_purged_and_rejected_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-byte cached binary is treated as corrupt, removed, and rejected offline."""
    corrupt = tmp_path / expected_test_server_filename()
    corrupt.write_bytes(b"")

    monkeypatch.setenv("TEMPORAL_TEST_OFFLINE", "1")
    monkeypatch.setenv("TEMPORAL_TEST_SERVER_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("TEMPORAL_TEST_SERVER_PATH", raising=False)

    with patch.object(
        WorkflowEnvironment, "start_time_skipping", new_callable=AsyncMock
    ) as mock_start:
        with pytest.raises(TemporalTestServerUnavailable):
            await start_time_skipping_env()
        mock_start.assert_not_called()

    assert not corrupt.exists()


@pytest.mark.asyncio
async def test_04_cached_binary_and_env_override_pass_existing_path_without_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both cache hit and TEMPORAL_TEST_SERVER_PATH pass test_server_existing_path directly."""
    cached_bin = tmp_path / expected_test_server_filename()
    cached_bin.write_bytes(b"stub-binary")

    override_dir = tmp_path / "override"
    override_dir.mkdir()
    override_bin = override_dir / "custom-test-server"
    override_bin.write_bytes(b"custom-stub-binary")

    monkeypatch.setenv("TEMPORAL_TEST_OFFLINE", "1")
    monkeypatch.setenv("TEMPORAL_TEST_SERVER_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("TEMPORAL_TEST_SERVER_PATH", raising=False)

    mock_env = object()
    with patch.object(
        WorkflowEnvironment, "start_time_skipping", new_callable=AsyncMock, return_value=mock_env
    ) as mock_start:
        out1 = await start_time_skipping_env()
        assert out1 is mock_env
        assert mock_start.await_args is not None
        assert mock_start.await_args.kwargs["test_server_existing_path"] == str(cached_bin)
        assert "download_dest_dir" not in mock_start.await_args.kwargs

        monkeypatch.setenv("TEMPORAL_TEST_SERVER_PATH", str(override_bin))
        out2 = await start_time_skipping_env()
        assert out2 is mock_env
        assert mock_start.await_args is not None
        assert mock_start.await_args.kwargs["test_server_existing_path"] == str(override_bin)


@pytest.mark.asyncio
async def test_05_concurrent_start_time_skipping_env_reuses_cache_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent offline helper calls reuse the prefetched binary safely."""
    monkeypatch.setenv("TEMPORAL_TEST_OFFLINE", "1")
    binary = await temporal_env.ensure_cached_test_server()
    assert binary.is_file() and binary.stat().st_size > 0

    env1, env2 = await asyncio.gather(
        start_time_skipping_env(),
        start_time_skipping_env(),
    )
    try:
        assert env1.client.namespace
        assert env2.client.namespace
    finally:
        await asyncio.gather(env1.shutdown(), env2.shutdown())
