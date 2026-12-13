"""
Concurrency-Bounded Subprocess Policy Parse Runner (P2-13).

Executes `LayeredPolicyParser` inside a killable, resource-bounded subprocess
(`python -m app.services.policy_parse_worker`) with:
- Per-event-loop `asyncio.Semaphore(settings.POLICY_PARSE_MAX_CONCURRENCY)`
- Private temporary input file (`0o600` on POSIX), always deleted in `finally`
- POSIX `os.setsid()` + `RLIMIT_AS` / `RLIMIT_CPU` isolation (`preexec_fn`)
- Windows `taskkill /F /T /PID` process-tree cleanup on timeout
- Concurrent bounded `stdout` (64 MB) + `stderr` (64 KB) pipe reads (zero deadlocks)
- Lossless `ParsedPolicyDocument` JSON deserialization
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import signal
import sys
import tempfile
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.policy_parser import (
    LayeredPolicyParser,
    ParsedPolicyDocument,
    ParseLimitsConfig,
    PolicyParseError,
)

_API_ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger("agentic_hr.services.policy_parse_runner")
_MAX_STDOUT_BYTES = 64 * 1024 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_ERROR_CHARS = 300

_LOOP_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


class _StdoutLimitExceededError(Exception):
    """Raised internally when worker stdout exceeds 64 MB."""


def _get_loop_semaphore(concurrency: int) -> asyncio.Semaphore:
    limit = max(1, int(concurrency))
    loop = asyncio.get_running_loop()
    entry = _LOOP_SEMAPHORES.get(loop)
    if entry is None or entry[0] != limit:
        sem = asyncio.Semaphore(limit)
        _LOOP_SEMAPHORES[loop] = (limit, sem)
        return sem
    return entry[1]


def _sanitize_error_text(raw: str, *, max_len: int = _MAX_ERROR_CHARS) -> str:
    cleaned = "".join(ch if (32 <= ord(ch) < 127) else " " for ch in raw)
    collapsed = " ".join(cleaned.split())
    return collapsed[:max_len]


def _build_posix_preexec(max_memory_mb: int, timeout_seconds: int) -> Callable[[], None]:
    mem_bytes = max(64, int(max_memory_mb)) * 1024 * 1024
    cpu_seconds = max(5, int(timeout_seconds) + 5)

    def _apply_limits() -> None:
        os.setsid()
        resource = importlib.import_module("resource")
        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))

    return _apply_limits


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
    *,
    raise_on_exceed: bool,
) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            if raise_on_exceed:
                raise _StdoutLimitExceededError()
            keep = max(0, max_bytes - (total - len(chunk)))
            if keep:
                chunks.append(chunk[:keep])
            # Drain remaining stderr without retaining bytes to prevent pipe backpressure deadlock
            while await stream.read(_READ_CHUNK_BYTES):
                pass
            break
        chunks.append(chunk)
    return b"".join(chunks)


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    elif os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except (OSError, TimeoutError):
            pass

    try:
        proc.kill()
    except ProcessLookupError:
        pass

    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except TimeoutError:
        pass


def _write_temp_bytes(content: bytes) -> str:
    fd, temp_path = tempfile.mkstemp(prefix="policy_parse_", suffix=".bin")
    try:
        if os.name == "posix":
            os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return temp_path


def _unlink_quietly(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


async def parse_policy_bytes_isolated(
    content: bytes,
    *,
    file_name: str,
    mime_type: str | None = None,
    limits: ParseLimitsConfig | None = None,
) -> ParsedPolicyDocument:
    """
    Parses raw policy bytes under concurrency bounds and configurable isolation:
    - `'inline'` (dev/test only): offloads `LayeredPolicyParser.parse` via `asyncio.to_thread`.
    - `'subprocess'` (default & mandatory in staging/prod): spawns killable child worker.
    """
    eff_limits = limits or ParseLimitsConfig.from_settings(settings)
    semaphore = _get_loop_semaphore(settings.POLICY_PARSE_MAX_CONCURRENCY)

    async with semaphore:
        if settings.POLICY_PARSE_ISOLATION == "inline":
            parser = LayeredPolicyParser(limits=eff_limits)
            return await asyncio.to_thread(
                parser.parse,
                content,
                file_name=file_name,
                mime_type=mime_type,
                limits=eff_limits,
            )

        temp_path: str | None = None
        proc: asyncio.subprocess.Process | None = None
        try:
            temp_path = await asyncio.to_thread(_write_temp_bytes, content)
            limits_json = json.dumps(eff_limits.to_json_dict())
            env = {
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            spawn_kwargs: dict[str, Any] = {
                "cwd": str(_API_ROOT),
                "env": env,
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if os.name == "posix":
                spawn_kwargs["preexec_fn"] = _build_posix_preexec(
                    eff_limits.parse_max_memory_mb,
                    eff_limits.parse_timeout_seconds,
                )

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "app.services.policy_parse_worker",
                "--input-path",
                temp_path,
                "--file-name",
                file_name,
                "--mime-type",
                mime_type or "",
                "--limits-json",
                limits_json,
                **spawn_kwargs,
            )

            try:
                stdout_bytes, stderr_bytes, _rc = await asyncio.wait_for(
                    asyncio.gather(
                        _read_stream_bounded(
                            proc.stdout,
                            _MAX_STDOUT_BYTES,
                            raise_on_exceed=True,
                        ),
                        _read_stream_bounded(
                            proc.stderr,
                            _MAX_STDERR_BYTES,
                            raise_on_exceed=False,
                        ),
                        proc.wait(),
                    ),
                    timeout=float(eff_limits.parse_timeout_seconds),
                )
            except _StdoutLimitExceededError as exc:
                await _kill_process_tree(proc)
                raise PolicyParseError("PARSE_WORKER_FAILED: worker_stdout_exceeded_64mb") from exc
            except TimeoutError as exc:
                await _kill_process_tree(proc)
                raise PolicyParseError(
                    "PARSE_TIMEOUT: Policy parsing exceeded configured timeout."
                ) from exc
            except asyncio.CancelledError:
                await _kill_process_tree(proc)
                raise

            if proc.returncode == 2:
                try:
                    err_payload = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
                    if (
                        isinstance(err_payload, dict)
                        and err_payload.get("error_type") == "PolicyParseError"
                    ):
                        msg = _sanitize_error_text(str(err_payload.get("message") or ""))
                        raise PolicyParseError(msg or "PARSE_FAILED")
                except PolicyParseError:
                    raise
                except Exception as exc:
                    logger.debug(
                        "Failed to parse worker exit-2 error envelope: %s",
                        type(exc).__name__,
                    )

            if proc.returncode != 0:
                stderr_hint = _sanitize_error_text(
                    stderr_bytes.decode("utf-8", errors="replace"),
                    max_len=180,
                )
                suffix = f" -- {stderr_hint}" if stderr_hint else ""
                raise PolicyParseError(
                    _sanitize_error_text(
                        f"PARSE_WORKER_FAILED: exit_code={proc.returncode}{suffix}"
                    )
                )

            try:
                payload = json.loads(stdout_bytes.decode("utf-8"))
            except Exception as exc:
                raise PolicyParseError("PARSE_WORKER_FAILED: invalid_worker_json") from exc

            if not isinstance(payload, dict) or not payload.get("ok"):
                raise PolicyParseError("PARSE_WORKER_FAILED: malformed_worker_envelope")

            doc_data = payload.get("document")
            if not isinstance(doc_data, dict):
                raise PolicyParseError("PARSE_WORKER_FAILED: missing_document_payload")

            return ParsedPolicyDocument.from_json_dict(doc_data)
        finally:
            if proc is not None and proc.returncode is None:
                await _kill_process_tree(proc)
            await asyncio.to_thread(_unlink_quietly, temp_path)
