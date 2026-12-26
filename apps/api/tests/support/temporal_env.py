"""
Offline-Hermetic Cached Temporal Test Server Helper for Agentic HR Core (P2-05).

Resolution order for ``start_time_skipping_env()`` (and ``start_dev_server_env()``):
1. Explicit binary override env var (``TEMPORAL_TEST_SERVER_PATH`` /
   ``TEMPORAL_DEV_SERVER_PATH``) -> ``test_server_existing_path`` /
   ``dev_server_existing_path``.
2. Valid non-empty binary in ``temporal_cache_dir()`` (``TEMPORAL_TEST_SERVER_CACHE_DIR``
   or ``<repo>/.cache/temporal-test-server``) -> passed as existing path so zero
   network/TTL requests execute.
3. Cache miss:
   - If ``TEMPORAL_TEST_OFFLINE`` is truthy (``1``, ``true``, ``yes``), immediately
     raises ``TemporalTestServerUnavailable`` with the exact prefetch command and
     performs ZERO network calls.
   - Otherwise downloads atomically via a per-PID staging directory into the cache
     directory, moves the verified binary into place, cleans up staging, and starts
     the environment strictly from the permanent cached path.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import temporalio
from temporalio.testing import WorkflowEnvironment

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent.parent
PREFETCH_COMMAND = (
    "uv run --package agentic-hr-api python apps/api/scripts/prefetch_temporal_test_server.py"
)

_TEST_SERVER_PREFIX = "temporal-test-server"
_DEV_SERVER_PREFIXES: tuple[str, ...] = ("temporal-cli-go", "temporal-sdk-python")
_CACHE_LOCK: asyncio.Lock | None = None
_CACHE_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


class TemporalTestServerUnavailable(RuntimeError):
    """Raised when no valid cached Temporal server binary is available offline."""


def _is_truthy(raw: str | None) -> bool:
    return bool(raw and raw.strip().lower() in ("1", "true", "yes"))


def _get_cache_lock() -> asyncio.Lock:
    """Returns an event-loop-scoped lock so concurrent coroutines never race downloads."""
    global _CACHE_LOCK, _CACHE_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _CACHE_LOCK is None or _CACHE_LOCK_LOOP is not loop:
        _CACHE_LOCK = asyncio.Lock()
        _CACHE_LOCK_LOOP = loop
    return _CACHE_LOCK


def temporal_cache_dir() -> Path:
    """Returns the configured or default git-ignored Temporal test server cache directory."""
    override = os.environ.get("TEMPORAL_TEST_SERVER_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return REPO_ROOT / ".cache" / "temporal-test-server"


def expected_test_server_filename(version: str | None = None) -> str:
    """Returns the OS-appropriate cached filename for the Temporal test server binary."""
    ver = version or temporalio.__version__
    ext = ".exe" if sys.platform == "win32" else ""
    return f"temporal-test-server-sdk-python-{ver}{ext}"


def expected_dev_server_filename(version: str | None = None) -> str:
    """Returns the OS-appropriate cached filename for the Temporal CLI dev server binary."""
    ver = version or temporalio.__version__
    ext = ".exe" if sys.platform == "win32" else ""
    return f"temporal-cli-go-sdk-python-{ver}{ext}"


def _ensure_executable(path: Path) -> None:
    if sys.platform == "win32":
        return
    try:
        mode = path.stat().st_mode
        if not (mode & stat.S_IXUSR):
            path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        return


def _is_valid_binary(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _remove_if_corrupt(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size == 0:
            path.unlink(missing_ok=True)
    except OSError:
        return


def _find_cached_binary(
    cache_dir: Path,
    *,
    preferred_name: str,
    prefixes: tuple[str, ...],
) -> Path | None:
    if not cache_dir.exists():
        return None

    preferred = cache_dir / preferred_name
    if _is_valid_binary(preferred):
        _ensure_executable(preferred)
        return preferred
    _remove_if_corrupt(preferred)

    for entry in sorted(cache_dir.iterdir()):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        if not any(entry.name.startswith(prefix) for prefix in prefixes):
            continue
        if _is_valid_binary(entry):
            _ensure_executable(entry)
            return entry
        _remove_if_corrupt(entry)

    return None


def _check_temp_seed_binary(prefixes: tuple[str, ...], expected_name: str) -> Path | None:
    """Checks the OS temp directory for a pre-existing valid Temporal binary."""
    temp_dir = Path(tempfile.gettempdir())
    preferred = temp_dir / expected_name
    if _is_valid_binary(preferred):
        return preferred
    for prefix in prefixes:
        for candidate in sorted(temp_dir.glob(f"{prefix}*")):
            if _is_valid_binary(candidate):
                return candidate
    return None


def _resolve_override_path(env_var: str) -> Path | None:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return None
    override = Path(raw)
    if not _is_valid_binary(override):
        raise TemporalTestServerUnavailable(
            f"{env_var} is set to '{override}', which does not exist or is empty (0 bytes). "
            f"Provide a valid executable or unset {env_var} and run: {PREFETCH_COMMAND}"
        )
    _ensure_executable(override)
    return override


def _atomic_install_binary(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.parent / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}-{dest.name}"
    try:
        shutil.copy2(source, tmp_dest)
        _ensure_executable(tmp_dest)
        if not _is_valid_binary(tmp_dest):
            raise TemporalTestServerUnavailable(
                f"Staged Temporal binary '{tmp_dest}' is missing or empty after copy."
            )
        try:
            os.replace(tmp_dest, dest)
        except PermissionError:
            # Windows: another process may already be executing a valid cached copy at `dest`.
            if _is_valid_binary(dest):
                tmp_dest.unlink(missing_ok=True)
                return dest
            raise
    finally:
        tmp_dest.unlink(missing_ok=True)

    _ensure_executable(dest)
    return dest


async def _download_binary_atomically(
    *,
    cache_dir: Path,
    preferred_name: str,
    prefixes: tuple[str, ...],
    is_dev_server: bool,
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    final_path = cache_dir / preferred_name

    # If the OS temp directory already holds a matching binary (e.g., from SDK cache),
    # copy it atomically into the project cache dir without any network download.
    if not is_dev_server:
        existing_temp = _check_temp_seed_binary(prefixes, preferred_name)
        if existing_temp is not None:
            return _atomic_install_binary(existing_temp, final_path)

    staging_dir = cache_dir / f".staging-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_env: WorkflowEnvironment | None = None
    try:
        if is_dev_server:
            bootstrap_env = await WorkflowEnvironment.start_local(
                download_dest_dir=str(staging_dir)
            )
        else:
            bootstrap_env = await WorkflowEnvironment.start_time_skipping(
                download_dest_dir=str(staging_dir)
            )
    finally:
        if bootstrap_env is not None:
            await bootstrap_env.shutdown()

    try:
        staged_bin = _find_cached_binary(
            staging_dir,
            preferred_name=preferred_name,
            prefixes=prefixes,
        )
        if staged_bin is None:
            raise TemporalTestServerUnavailable(
                f"Temporal download succeeded into '{staging_dir}', but no valid binary matching "
                f"{prefixes} was found."
            )
        target_name = staged_bin.name if staged_bin.name.startswith(prefixes) else preferred_name
        return _atomic_install_binary(staged_bin, cache_dir / target_name)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


async def ensure_cached_test_server(*, allow_download: bool | None = None) -> Path:
    """
    Resolves a valid local Temporal test server binary path, downloading atomically
    into ``temporal_cache_dir()`` only on cache miss when online mode is allowed.
    """
    override = _resolve_override_path("TEMPORAL_TEST_SERVER_PATH")
    if override is not None:
        return override

    cache_dir = temporal_cache_dir()
    preferred_name = expected_test_server_filename()
    cached = _find_cached_binary(
        cache_dir,
        preferred_name=preferred_name,
        prefixes=(_TEST_SERVER_PREFIX,),
    )
    if cached is not None:
        return cached

    offline = (
        _is_truthy(os.environ.get("TEMPORAL_TEST_OFFLINE"))
        if allow_download is None
        else (not allow_download)
    )
    if offline:
        raise TemporalTestServerUnavailable(
            f"Temporal test server binary not found in cache '{cache_dir}' and offline mode "
            f"(TEMPORAL_TEST_OFFLINE=1) prohibits downloads. Run:\n  {PREFETCH_COMMAND}"
        )

    async with _get_cache_lock():
        recheck = _find_cached_binary(
            cache_dir,
            preferred_name=preferred_name,
            prefixes=(_TEST_SERVER_PREFIX,),
        )
        if recheck is not None:
            return recheck
        return await _download_binary_atomically(
            cache_dir=cache_dir,
            preferred_name=preferred_name,
            prefixes=(_TEST_SERVER_PREFIX,),
            is_dev_server=False,
        )


async def ensure_cached_dev_server(*, allow_download: bool | None = None) -> Path:
    """
    Resolves a valid local Temporal CLI dev server binary path, downloading atomically
    into ``temporal_cache_dir()`` only on cache miss when online mode is allowed.
    """
    override = _resolve_override_path("TEMPORAL_DEV_SERVER_PATH")
    if override is not None:
        return override

    cache_dir = temporal_cache_dir()
    preferred_name = expected_dev_server_filename()
    cached = _find_cached_binary(
        cache_dir,
        preferred_name=preferred_name,
        prefixes=_DEV_SERVER_PREFIXES,
    )
    if cached is not None:
        return cached

    offline = (
        _is_truthy(os.environ.get("TEMPORAL_TEST_OFFLINE"))
        if allow_download is None
        else (not allow_download)
    )
    if offline:
        raise TemporalTestServerUnavailable(
            f"Temporal dev server binary not found in cache '{cache_dir}' and offline mode "
            f"(TEMPORAL_TEST_OFFLINE=1) prohibits downloads. Run:\n  {PREFETCH_COMMAND}"
        )

    async with _get_cache_lock():
        recheck = _find_cached_binary(
            cache_dir,
            preferred_name=preferred_name,
            prefixes=_DEV_SERVER_PREFIXES,
        )
        if recheck is not None:
            return recheck
        return await _download_binary_atomically(
            cache_dir=cache_dir,
            preferred_name=preferred_name,
            prefixes=_DEV_SERVER_PREFIXES,
            is_dev_server=True,
        )


async def start_time_skipping_env(**kwargs: Any) -> WorkflowEnvironment:
    """Starts a time-skipping Temporal ``WorkflowEnvironment`` using a cached local binary."""
    binary_path = await ensure_cached_test_server()
    call_kwargs = dict(kwargs)
    call_kwargs.pop("download_dest_dir", None)
    call_kwargs["test_server_existing_path"] = str(binary_path)
    return await WorkflowEnvironment.start_time_skipping(**call_kwargs)


async def start_dev_server_env(**kwargs: Any) -> WorkflowEnvironment:
    """Starts a local Temporal dev server ``WorkflowEnvironment`` using a cached local binary."""
    binary_path = await ensure_cached_dev_server()
    call_kwargs = dict(kwargs)
    call_kwargs.pop("download_dest_dir", None)
    call_kwargs["dev_server_existing_path"] = str(binary_path)
    return await WorkflowEnvironment.start_local(**call_kwargs)
