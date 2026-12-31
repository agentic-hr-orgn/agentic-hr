"""
Pluggable Sandboxed Code Execution Engine & Deterministic 80/20 Scoring (Stage 8 Prompt 8.5).

Security Invariants:
- ZERO execution of candidate code inside the FastAPI process or app containers
  (no `exec`, no `eval`, no unsandboxed host `subprocess`).
- `FakeCodeSandboxRunner` performs pure offline static AST / token analysis so all
  8 mandatory sandbox scenarios execute hermetically under `--disable-socket`.
- `DockerGVisorSandboxRunner` invokes `docker run` strictly via
  `asyncio.create_subprocess_exec` with `--runtime=runsc`, `--network=none`,
  `--memory`, `--memory-swap`, `--cpus=0.5`, `--pids-limit=64`, `--read-only`,
  `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--user 65534:65534`,
  `--ulimit fsize=1048576:1048576`, `--ulimit nofile=64:64`, and
  `--tmpfs /tmp:rw,noexec,nosuid,size=16m`, cleaning up timed-out containers with
  `docker rm -f <cid>` in `finally:`.
- `E2BSandboxRunner` runs inside isolated microVMs (`allow_internet_access=False`)
  with guaranteed `kill()` in `finally:`.
- Final scores are calculated deterministically in Python `Decimal` (`80%` correctness,
  `20%` speed).
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import logging
import re
import secrets
import time
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.services.code_task_bank import CodeTaskSpec, CodeTestCase, SupportedLanguageLiteral

logger = logging.getLogger("agentic_hr.code_sandbox")

SandboxProviderLiteral = Literal["fake", "e2b", "docker_gvisor"]
SandboxCaseStatusLiteral = Literal[
    "passed",
    "wrong_answer",
    "timeout",
    "memory_limit_exceeded",
    "network_blocked",
    "filesystem_blocked",
    "syntax_error",
    "runtime_error",
    "infrastructure_error",
]

_MEM_BOMB_THRESHOLD = 50_000_000


class SandboxCaseResult(BaseModel):
    """Per-test-case sandbox execution result."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    passed: bool
    status: SandboxCaseStatusLiteral
    execution_ms: int = Field(..., ge=0)
    stdout: str = ""
    stderr: str = ""
    error_message: str | None = None


class SandboxRunResult(BaseModel):
    """Aggregate result returned by a `CodeSandboxRunner` execution."""

    model_config = ConfigDict(extra="forbid")

    provider: SandboxProviderLiteral
    overall_status: SandboxCaseStatusLiteral
    case_results: list[SandboxCaseResult] = Field(default_factory=list)
    total_execution_ms: int = Field(..., ge=0)
    output_truncated: bool = False
    infrastructure_error_detail: str | None = None


class CodeTestScoreBreakdown(BaseModel):
    """Deterministic Python `Decimal` 80/20 scoring breakdown."""

    model_config = ConfigDict(extra="forbid")

    correctness_score: Decimal
    speed_score: Decimal
    overall_score: Decimal


class CodeSandboxRunner(Protocol):
    """Protocol implemented by all pluggable code sandbox providers."""

    provider: SandboxProviderLiteral

    async def run_cases(
        self,
        *,
        task_spec: CodeTaskSpec,
        language: SupportedLanguageLiteral,
        code: str,
        test_cases: list[CodeTestCase],
        timeout_seconds: int | None = None,
        memory_limit_mb: int | None = None,
        max_output_bytes: int | None = None,
    ) -> SandboxRunResult: ...


class FakeSandboxFaultController:
    """Deterministic fault-injection controller for offline infrastructure-error tests."""

    def __init__(self) -> None:
        self._remaining_errors = 0
        self._detail = "Simulated sandbox infrastructure outage."

    def arm_infrastructure_error(
        self,
        count: int = 1,
        detail: str = "Simulated sandbox infrastructure outage.",
    ) -> None:
        self._remaining_errors = max(0, int(count))
        self._detail = detail

    def consume_fault(self) -> str | None:
        if self._remaining_errors > 0:
            self._remaining_errors -= 1
            return self._detail
        return None

    def reset(self) -> None:
        self._remaining_errors = 0
        self._detail = "Simulated sandbox infrastructure outage."


fake_sandbox_fault_controller = FakeSandboxFaultController()


def _truncate_utf8(raw: str, max_bytes: int) -> tuple[str, bool]:
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return raw, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _eval_int_ast(node: ast.AST) -> int | None:
    """Safely folds simple integer constant expressions without executing code."""
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _eval_int_ast(node.operand)
        if operand is None:
            return None
        return operand if isinstance(node.op, ast.UAdd) else -operand
    if isinstance(node, ast.BinOp):
        left = _eval_int_ast(node.left)
        right = _eval_int_ast(node.right)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Pow) and 0 <= right <= 16 and abs(left) <= 1000:
            return int(left**right)
        if isinstance(node.op, ast.LShift) and 0 <= right <= 40:
            return left << right
    return None


def _python_has_infinite_loop(tree: ast.AST, func_name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.While):
            is_always_true = isinstance(node.test, ast.Constant) and bool(node.test.value)
            if is_always_true:
                has_exit = any(
                    isinstance(sub, (ast.Break, ast.Return, ast.Raise))
                    for stmt in node.body
                    for sub in ast.walk(stmt)
                )
                if not has_exit:
                    return True
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            calls_self = any(
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == func_name
                for sub in ast.walk(node)
            )
            if calls_self:
                has_branch = any(
                    isinstance(sub, (ast.If, ast.IfExp, ast.Match)) for sub in ast.walk(node)
                )
                if not has_branch:
                    return True
    return False


def _python_has_memory_bomb(tree: ast.AST, code: str) -> bool:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("bytearray", "bytes")
            and node.args
        ):
            size = _eval_int_ast(node.args[0])
            if size is not None and size >= _MEM_BOMB_THRESHOLD:
                return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            left_seq = isinstance(node.left, (ast.List, ast.Tuple, ast.Constant))
            right_seq = isinstance(node.right, (ast.List, ast.Tuple, ast.Constant))
            if left_seq and not isinstance(node.left, ast.Constant):
                size = _eval_int_ast(node.right)
                if size is not None and size >= _MEM_BOMB_THRESHOLD:
                    return True
            if right_seq and not isinstance(node.right, ast.Constant):
                size = _eval_int_ast(node.left)
                if size is not None and size >= _MEM_BOMB_THRESHOLD:
                    return True
            if isinstance(node.left, ast.Constant) and isinstance(node.left.value, (str, bytes)):
                size = _eval_int_ast(node.right)
                if size is not None and size >= _MEM_BOMB_THRESHOLD:
                    return True
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, (str, bytes)):
                size = _eval_int_ast(node.left)
                if size is not None and size >= _MEM_BOMB_THRESHOLD:
                    return True
    return bool(re.search(r"memory_bomb", code, re.IGNORECASE))


_PY_FS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bopen\s*\("),
    re.compile(r"/etc/passwd"),
    re.compile(r"/proc/"),
    re.compile(r"\.\./"),
    re.compile(r"\bos\.(listdir|environ|system|popen|walk|remove|unlink|open)\b"),
    re.compile(r"\b(import|from)\s+(subprocess|shutil|pathlib)\b"),
    re.compile(r"\bsubprocess\."),
    re.compile(r"__import__\s*\(\s*['\"]os['\"]\s*\)"),
)
_PY_NET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(import|from)\s+(urllib|requests|http\.client|socket|httpx|aiohttp|ftplib|smtplib)\b"
    ),
    re.compile(r"\b(urllib|requests|socket|httpx|aiohttp)\."),
)

_JS_FS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bfs\s*\."),
    re.compile(r"require\s*\(\s*['\"](node:)?(fs|child_process)['\"]\s*\)"),
    re.compile(r"\bfrom\s+['\"](node:)?(fs|child_process)['\"]"),
    re.compile(r"\bchild_process\b"),
    re.compile(r"\bprocess\.env\b"),
    re.compile(r"/etc/passwd"),
    re.compile(r"\.\./"),
)
_JS_NET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bfetch\s*\("),
    re.compile(r"\bhttps?\.(get|request)\s*\("),
    re.compile(r"require\s*\(\s*['\"](node:)?(https?|net|dgram)['\"]\s*\)"),
    re.compile(r"\bXMLHttpRequest\b"),
    re.compile(r"\bWebSocket\s*\("),
)
_JS_MEM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"new\s+(Array|Uint8Array|Int32Array|Float64Array)\s*\(\s*(1e[89]|\d{8,}|[1-9]\d*\s*\*\s*1024\s*\*\s*1024)"
    ),
    re.compile(r"Buffer\.alloc(Unsafe)?\s*\(\s*(\d{8,}|[1-9]\d*\s*\*\s*1024\s*\*\s*1024|1e[89])"),
    re.compile(r"\.repeat\s*\(\s*(1e[89]|\d{8,})"),
)
_JS_INFINITE_LOOP_RE = re.compile(r"(while\s*\(\s*(true|1)\s*\)|for\s*\(\s*;\s*;\s*\))\s*\{")


def _strip_js_comments_and_strings(code: str) -> tuple[str | None, str | None]:
    """
    Scans JavaScript code verifying balanced quotes and delimiters (`()`, `{}`, `[]`).
    Returns `(cleaned_skeleton, error_message)`.
    """
    stack: list[str] = []
    matching = {")": "(", "]": "[", "}": "{"}
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and code[i] != "\n":
                i += 1
            out.append("\n")
            continue
        if ch == "/" and nxt == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                return None, "SyntaxError: Unterminated block comment."
            i = end + 2
            out.append(" ")
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            closed = False
            while i < n:
                cur = code[i]
                if cur == "\\":
                    i += 2
                    continue
                if cur == quote:
                    closed = True
                    i += 1
                    break
                if quote != "`" and cur == "\n":
                    return None, f"SyntaxError: Unterminated string literal ({quote})."
                i += 1
            if not closed:
                return None, f"SyntaxError: Unterminated string literal ({quote})."
            out.append("''")
            continue
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != matching[ch]:
                return None, f"SyntaxError: Unexpected closing delimiter '{ch}'."
            stack.pop()
        out.append(ch)
        i += 1
    if stack:
        return None, f"SyntaxError: Unclosed delimiter '{stack[-1]}'."
    return "".join(out), None


def _validate_js_syntax(code: str) -> str | None:
    stripped, err = _strip_js_comments_and_strings(code)
    if err is not None or stripped is None:
        return err or "SyntaxError: Invalid JavaScript syntax."
    bad_patterns = (
        r"\breturn\s+[^\n;{}]*[+\-*/]\s*[;\n}]",
        r"\bfunction\s*\(",
        r"=\s*;",
        r"\bconst\s+;",
        r"\blet\s+;",
        r"\bvar\s+;",
    )
    for pat in bad_patterns:
        if re.search(pat, stripped):
            return "SyntaxError: Malformed JavaScript statement."
    return None


def _js_has_infinite_loop(stripped: str, func_name: str) -> bool:
    for match in _JS_INFINITE_LOOP_RE.finditer(stripped):
        start = match.end() - 1
        depth = 0
        end = len(stripped)
        for idx in range(start, len(stripped)):
            if stripped[idx] == "{":
                depth += 1
            elif stripped[idx] == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        body = stripped[start:end]
        if not re.search(r"\b(break|return|throw)\b", body):
            return True
    fn_match = re.search(
        rf"(?:function\s+{re.escape(func_name)}\s*\(|"
        rf"(?:const|let|var)\s+{re.escape(func_name)}\s*=\s*(?:function|\([^)]*\)\s*=>))",
        stripped,
    )
    if fn_match:
        tail = stripped[fn_match.end() :]
        if re.search(rf"\b{re.escape(func_name)}\s*\(", tail) and not re.search(
            r"\b(if|switch)\b|\?", tail
        ):
            return True
    return False


_TASK_LOGIC_TOKENS: dict[str, tuple[str, ...]] = {
    "str_normalize_slug": ("normalize", "lower", "tolowercase", "sub", "replace", "strip", "trim"),
    "str_balanced_brackets": ("stack", "pop", "push", "append"),
    "arr_two_sum_indices": ("enumerate", "for ", "seen", "map", "dict", "{", "indexof"),
    "arr_merge_intervals": ("sort", "max", "math.max"),
    "algo_lru_cache_ops": ("ordereddict", "move_to_end", "popitem", "map", "delete", "get", "put"),
    "algo_shortest_grid_path": ("deque", "queue", "bfs", "popleft", "shift", "visited", "seen"),
}


def _is_stub_or_wrong_answer(
    *,
    task_spec: CodeTaskSpec,
    language: SupportedLanguageLiteral,
    code: str,
) -> bool:
    """Deterministically identifies starter stubs, TODOs, or non-matching logic."""
    starter = task_spec.starter_code.get(language, "").strip()
    if code.strip() == starter:
        return True

    lower = code.lower()
    if "wrong_answer" in lower or "return -999" in lower or "return 'wrong'" in lower:
        return True
    if 'return "wrong"' in lower:
        return True

    if language == "python":
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return True
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == task_spec.function_name:
                body = [
                    stmt
                    for stmt in node.body
                    if not (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    )
                ]
                if not body:
                    return True
                if len(body) == 1 and isinstance(body[0], ast.Pass):
                    return True
                if len(body) == 1 and isinstance(body[0], ast.Return):
                    ret_val = body[0].value
                    if ret_val is None or isinstance(
                        ret_val, (ast.Constant, ast.List, ast.Dict, ast.Tuple)
                    ):
                        return True
    else:
        if ("todo:" in lower and "return ''" in lower) or (
            "return [];" in code and "todo" in lower
        ):
            return True
        fn_stub_re = re.compile(
            rf"(?:function\s+{re.escape(task_spec.function_name)}\s*\([^)]*\)|"
            rf"(?:const|let|var)\s+{re.escape(task_spec.function_name)}\s*=\s*"
            rf"(?:function\s*\([^)]*\)|\([^)]*\)\s*=>))\s*"
            r"\{\s*(?:return\s+(?:''|\"\"|\[\]|false|true|-1|0|null)\s*;?\s*)?\}",
        )
        if fn_stub_re.search(code):
            return True

    tokens = _TASK_LOGIC_TOKENS.get(task_spec.task_key, ())
    return bool(tokens and not any(tok in lower for tok in tokens))


def _is_slow_solution(code: str) -> bool:
    lower = code.lower()
    return bool(
        re.search(
            r"time\.sleep|atomics\.wait|slow_solution|range\s*\(\s*(10\*\*[6-9]|1_?000_?000|\d{7,})\s*\)|"
            r"<\s*(1e[6-9]|1_?000_?000|\d{7,})",
            lower,
        )
    )


def _make_uniform_result(
    *,
    provider: SandboxProviderLiteral,
    status: SandboxCaseStatusLiteral,
    test_cases: list[CodeTestCase],
    execution_ms: int,
    error_message: str,
    stderr: str = "",
) -> SandboxRunResult:
    results = [
        SandboxCaseResult(
            case_id=tc.case_id,
            passed=False,
            status=status,
            execution_ms=execution_ms,
            stdout="",
            stderr=stderr,
            error_message=error_message,
        )
        for tc in test_cases
    ]
    return SandboxRunResult(
        provider=provider,
        overall_status=status,
        case_results=results,
        total_execution_ms=sum(r.execution_ms for r in results),
        output_truncated=False,
    )


class FakeCodeSandboxRunner:
    """
    Pure offline deterministic sandbox simulator (ZERO `exec`/`eval`/subprocess).
    Evaluation order:
      0. Armed infrastructure fault -> `infrastructure_error`
      1. Syntax check (`ast.parse` / JS syntax validator) + entry function check
      2. Security & resource traps (`filesystem_blocked`, `network_blocked`,
         `memory_limit_exceeded`, `timeout`)
      3. Stub / wrong-answer detection -> `wrong_answer` (`0.00` score)
      4. `correct_and_slow` vs `correct_and_fast` -> `passed`
    """

    provider: SandboxProviderLiteral = "fake"

    async def run_cases(
        self,
        *,
        task_spec: CodeTaskSpec,
        language: SupportedLanguageLiteral,
        code: str,
        test_cases: list[CodeTestCase],
        timeout_seconds: int | None = None,
        memory_limit_mb: int | None = None,
        max_output_bytes: int | None = None,
    ) -> SandboxRunResult:
        eff_timeout_ms = (
            int(timeout_seconds) * 1000
            if timeout_seconds is not None
            else int(settings.CODE_TEST_PER_TEST_TIMEOUT_SECONDS) * 1000
        )
        eff_max_output = (
            int(max_output_bytes)
            if max_output_bytes is not None
            else int(settings.CODE_TEST_MAX_OUTPUT_BYTES)
        )
        _ = memory_limit_mb

        fault_detail = fake_sandbox_fault_controller.consume_fault()
        if fault_detail is not None:
            return SandboxRunResult(
                provider="fake",
                overall_status="infrastructure_error",
                case_results=[],
                total_execution_ms=0,
                output_truncated=False,
                infrastructure_error_detail=fault_detail,
            )

        # 1. Syntax check + entry function check
        py_tree: ast.AST | None = None
        js_stripped: str | None = None
        if language == "python":
            try:
                py_tree = ast.parse(code)
            except (SyntaxError, ValueError) as exc:
                err_msg, truncated = _truncate_utf8(
                    f"SyntaxError: {getattr(exc, 'msg', str(exc))}",
                    eff_max_output,
                )
                res = _make_uniform_result(
                    provider="fake",
                    status="syntax_error",
                    test_cases=test_cases,
                    execution_ms=0,
                    error_message=err_msg,
                    stderr=err_msg,
                )
                res.output_truncated = truncated
                return res
        else:
            js_err = _validate_js_syntax(code)
            if js_err is not None:
                err_msg, truncated = _truncate_utf8(js_err, eff_max_output)
                res = _make_uniform_result(
                    provider="fake",
                    status="syntax_error",
                    test_cases=test_cases,
                    execution_ms=0,
                    error_message=err_msg,
                    stderr=err_msg,
                )
                res.output_truncated = truncated
                return res
            js_stripped, _ = _strip_js_comments_and_strings(code)

        # 2. Security & resource traps (checked before stub/wrong-answer detection)
        if language == "python":
            if any(p.search(code) for p in _PY_FS_PATTERNS):
                return _make_uniform_result(
                    provider="fake",
                    status="filesystem_blocked",
                    test_cases=test_cases,
                    execution_ms=8,
                    error_message="Security policy blocked host filesystem access.",
                    stderr="PermissionError: Filesystem access disabled in sandbox.",
                )
            if any(p.search(code) for p in _PY_NET_PATTERNS):
                return _make_uniform_result(
                    provider="fake",
                    status="network_blocked",
                    test_cases=test_cases,
                    execution_ms=8,
                    error_message="Security policy blocked outbound network access.",
                    stderr="PermissionError: Network access disabled in sandbox.",
                )
            assert py_tree is not None
            if _python_has_memory_bomb(py_tree, code):
                return _make_uniform_result(
                    provider="fake",
                    status="memory_limit_exceeded",
                    test_cases=test_cases,
                    execution_ms=120,
                    error_message="Memory limit exceeded (256 MB cap).",
                    stderr="MemoryError: Container killed by OOM policy.",
                )
            if _python_has_infinite_loop(py_tree, task_spec.function_name):
                return _make_uniform_result(
                    provider="fake",
                    status="timeout",
                    test_cases=test_cases,
                    execution_ms=eff_timeout_ms,
                    error_message=f"Execution timed out after {eff_timeout_ms}ms and was killed.",
                    stderr="TimeoutError: Sandbox killed process after per-test limit.",
                )
            has_entry = any(
                isinstance(node, ast.FunctionDef) and node.name == task_spec.function_name
                for node in ast.walk(py_tree)
            )
            if not has_entry:
                return _make_uniform_result(
                    provider="fake",
                    status="runtime_error",
                    test_cases=test_cases,
                    execution_ms=5,
                    error_message=f"Entry function '{task_spec.function_name}' is not defined.",
                    stderr=f"NameError: name '{task_spec.function_name}' is not defined",
                )
        else:
            if any(p.search(code) for p in _JS_FS_PATTERNS):
                return _make_uniform_result(
                    provider="fake",
                    status="filesystem_blocked",
                    test_cases=test_cases,
                    execution_ms=8,
                    error_message="Security policy blocked host filesystem access.",
                    stderr="Error: Filesystem access disabled in sandbox.",
                )
            if any(p.search(code) for p in _JS_NET_PATTERNS):
                return _make_uniform_result(
                    provider="fake",
                    status="network_blocked",
                    test_cases=test_cases,
                    execution_ms=8,
                    error_message="Security policy blocked outbound network access.",
                    stderr="Error: Network access disabled in sandbox.",
                )
            if any(p.search(code) for p in _JS_MEM_PATTERNS) or "memory_bomb" in code.lower():
                return _make_uniform_result(
                    provider="fake",
                    status="memory_limit_exceeded",
                    test_cases=test_cases,
                    execution_ms=120,
                    error_message="Memory limit exceeded (256 MB cap).",
                    stderr="RangeError: Container killed by OOM policy.",
                )
            if js_stripped and _js_has_infinite_loop(js_stripped, task_spec.function_name):
                return _make_uniform_result(
                    provider="fake",
                    status="timeout",
                    test_cases=test_cases,
                    execution_ms=eff_timeout_ms,
                    error_message=f"Execution timed out after {eff_timeout_ms}ms and was killed.",
                    stderr="TimeoutError: Sandbox killed process after per-test limit.",
                )
            has_js_entry = bool(
                re.search(
                    rf"(?:function\s+{re.escape(task_spec.function_name)}\s*\(|"
                    rf"(?:const|let|var)\s+{re.escape(task_spec.function_name)}\s*=)",
                    code,
                )
            )
            if not has_js_entry:
                return _make_uniform_result(
                    provider="fake",
                    status="runtime_error",
                    test_cases=test_cases,
                    execution_ms=5,
                    error_message=f"Entry function '{task_spec.function_name}' is not defined.",
                    stderr=f"ReferenceError: {task_spec.function_name} is not defined",
                )

        # 3. Stub / wrong-answer detection
        if _is_stub_or_wrong_answer(task_spec=task_spec, language=language, code=code):
            return _make_uniform_result(
                provider="fake",
                status="wrong_answer",
                test_cases=test_cases,
                execution_ms=20,
                error_message="Output did not match expected result.",
                stderr="",
            )

        # 4. Correct and slow vs correct and fast
        is_slow = _is_slow_solution(code)
        case_results: list[SandboxCaseResult] = []
        for idx, tc in enumerate(test_cases):
            exec_ms = (3200 + idx * 100) if is_slow else (18 + idx * 4)
            exec_ms = min(exec_ms, eff_timeout_ms)
            case_results.append(
                SandboxCaseResult(
                    case_id=tc.case_id,
                    passed=True,
                    status="passed",
                    execution_ms=exec_ms,
                    stdout="",
                    stderr="",
                    error_message=None,
                )
            )
        return SandboxRunResult(
            provider="fake",
            overall_status="passed",
            case_results=case_results,
            total_execution_ms=sum(r.execution_ms for r in case_results),
            output_truncated=False,
        )


def _strict_json_equal(actual: Any, expected: Any) -> bool:
    """
    Type-aware JSON equality preventing Python's `True == 1` / `False == 0` coercion.
    """
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _strict_json_equal(a, e) for a, e in zip(actual, expected, strict=True)
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        if actual.keys() != expected.keys():
            return False
        return all(_strict_json_equal(actual[k], expected[k]) for k in expected)
    return bool(actual == expected)


def _extract_sentinel_actual(raw_stdout: str, sentinel: str) -> tuple[bool, Any, str]:
    """
    Locates the final line prefixed with the unguessable per-run `sentinel` and
    parses `{"actual": ...}`. Returns `(found_valid, actual_value, cleaned_stdout)`.
    """
    lines = raw_stdout.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if line.startswith(sentinel):
            body = line[len(sentinel) :]
            try:
                parsed = json.loads(body)
            except (ValueError, TypeError):
                return False, None, raw_stdout
            if not isinstance(parsed, dict) or "actual" not in parsed:
                return False, None, raw_stdout
            cleaned_lines = lines[:idx] + lines[idx + 1 :]
            return True, parsed["actual"], "\n".join(cleaned_lines)
    return False, None, raw_stdout


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, bool]:
    """
    Reads an asyncio stream in bounded chunks up to `max_bytes`, draining and
    discarding overflow bytes so noisy candidate output cannot exhaust host RAM.
    """
    if stream is None:
        return b"", False
    limit = max(0, int(max_bytes))
    buf = bytearray()
    truncated = False
    chunk_size = 4096
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            break
        remaining = limit - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
    return bytes(buf), truncated


def _build_python_harness() -> str:
    return (
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "ns = {}\n"
        "exec(compile(payload['code'], '<candidate>', 'exec'), ns)\n"
        "fn = ns[payload['function_name']]\n"
        "actual = fn(*payload['input_args'])\n"
        "sys.stdout.write('\\n' + payload['sentinel'] + json.dumps({'actual': actual}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )


def _build_node_harness() -> str:
    return (
        "const fs = require('fs');\n"
        "const payload = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
        "const fn = new Function(payload.code + '; return ' + payload.function_name + ';')();\n"
        "const actual = fn(...payload.input_args);\n"
        "process.stdout.write('\\n' + payload.sentinel + JSON.stringify({ actual }) + '\\n');\n"
    )


class DockerGVisorSandboxRunner:
    """
    Hardened unprivileged Docker + gVisor (`runsc`) sandbox runner.
    Executes strictly via `asyncio.create_subprocess_exec("docker", ...)` (never `shell=True`)
    with zero network, read-only rootfs, dropped capabilities, non-root uid/gid 65534:65534,
    fsize/nofile ulimits, and forced container cleanup on timeout.
    """

    provider: SandboxProviderLiteral = "docker_gvisor"

    def _build_docker_cmd(
        self,
        *,
        container_name: str,
        language: SupportedLanguageLiteral,
        memory_limit_mb: int,
    ) -> list[str]:
        image = (
            settings.CODE_SANDBOX_DOCKER_IMAGE_PYTHON
            if language == "python"
            else settings.CODE_SANDBOX_DOCKER_IMAGE_NODE
        )
        runtime_cmd = (
            ["python3", "-I", "-c", _build_python_harness()]
            if language == "python"
            else ["node", "-e", _build_node_harness()]
        )
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--runtime",
            settings.CODE_SANDBOX_DOCKER_RUNTIME,
            "--network=none",
            "--memory",
            f"{memory_limit_mb}m",
            "--memory-swap",
            f"{memory_limit_mb}m",
            "--cpus=0.5",
            "--pids-limit=64",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            "65534:65534",
            "--ulimit",
            "fsize=1048576:1048576",
            "--ulimit",
            "nofile=64:64",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=16m",
            "-i",
            image,
            *runtime_cmd,
        ]

    async def _force_remove_container(self, container_name: str) -> None:
        try:
            rm_proc = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(rm_proc.wait(), timeout=5.0)
        except Exception:
            return

    async def run_cases(
        self,
        *,
        task_spec: CodeTaskSpec,
        language: SupportedLanguageLiteral,
        code: str,
        test_cases: list[CodeTestCase],
        timeout_seconds: int | None = None,
        memory_limit_mb: int | None = None,
        max_output_bytes: int | None = None,
    ) -> SandboxRunResult:
        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else int(settings.CODE_TEST_PER_TEST_TIMEOUT_SECONDS)
        )
        eff_memory = (
            int(memory_limit_mb)
            if memory_limit_mb is not None
            else int(settings.CODE_TEST_MEMORY_LIMIT_MB)
        )
        eff_max_output = (
            int(max_output_bytes)
            if max_output_bytes is not None
            else int(settings.CODE_TEST_MAX_OUTPUT_BYTES)
        )

        results: list[SandboxCaseResult] = []
        any_truncated = False

        for tc in test_cases:
            container_name = f"ahr-sbx-{uuid.uuid4().hex[:16]}"
            sentinel = f"__AHR_RES_{secrets.token_hex(12)}__:"
            cmd = self._build_docker_cmd(
                container_name=container_name,
                language=language,
                memory_limit_mb=eff_memory,
            )
            # NEVER transmit expected_output into the untrusted container
            stdin_payload = json.dumps(
                {
                    "code": code,
                    "function_name": task_spec.function_name,
                    "input_args": tc.input_args,
                    "sentinel": sentinel,
                }
            ).encode("utf-8")

            started = time.monotonic()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except (FileNotFoundError, OSError) as exc:
                return SandboxRunResult(
                    provider="docker_gvisor",
                    overall_status="infrastructure_error",
                    case_results=results,
                    total_execution_ms=sum(r.execution_ms for r in results),
                    output_truncated=any_truncated,
                    infrastructure_error_detail=f"Docker runtime unavailable ({type(exc).__name__})",
                )

            timed_out = False
            raw_out = b""
            raw_err = b""
            out_stream_trunc = False
            err_stream_trunc = False
            try:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write(stdin_payload)
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        proc.stdin.close()

                (
                    (raw_out, out_stream_trunc),
                    (raw_err, err_stream_trunc),
                    _,
                ) = await asyncio.wait_for(
                    asyncio.gather(
                        _read_stream_capped(proc.stdout, eff_max_output),
                        _read_stream_capped(proc.stderr, eff_max_output),
                        proc.wait(),
                    ),
                    timeout=float(eff_timeout),
                )
            except TimeoutError:
                timed_out = True
                elapsed_ms = eff_timeout * 1000
                results.append(
                    SandboxCaseResult(
                        case_id=tc.case_id,
                        passed=False,
                        status="timeout",
                        execution_ms=elapsed_ms,
                        error_message=f"Execution timed out after {elapsed_ms}ms and was killed.",
                    )
                )
            finally:
                if timed_out or proc.returncode is None:
                    try:
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            try:
                                await asyncio.wait_for(proc.wait(), timeout=2.0)
                            except (Exception, asyncio.CancelledError) as wait_exc:
                                logger.debug(
                                    "Docker process wait cleanup failed (%s)",
                                    type(wait_exc).__name__,
                                )
                    finally:
                        try:
                            await asyncio.shield(self._force_remove_container(container_name))
                        except (Exception, asyncio.CancelledError) as rm_exc:
                            logger.debug(
                                "Docker container force-remove failed (%s)",
                                type(rm_exc).__name__,
                            )

            if timed_out:
                continue

            elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
            out_text, out_trunc = _truncate_utf8(
                raw_out.decode("utf-8", errors="replace"), eff_max_output
            )
            err_text, err_trunc = _truncate_utf8(
                raw_err.decode("utf-8", errors="replace"), eff_max_output
            )
            any_truncated = (
                any_truncated or out_stream_trunc or err_stream_trunc or out_trunc or err_trunc
            )

            if proc.returncode == 137:
                results.append(
                    SandboxCaseResult(
                        case_id=tc.case_id,
                        passed=False,
                        status="memory_limit_exceeded",
                        execution_ms=elapsed_ms,
                        stdout=out_text,
                        stderr=err_text,
                        error_message=f"Container exceeded {eff_memory} MB memory limit.",
                    )
                )
                continue
            if proc.returncode == 125:
                return SandboxRunResult(
                    provider="docker_gvisor",
                    overall_status="infrastructure_error",
                    case_results=results,
                    total_execution_ms=sum(r.execution_ms for r in results),
                    output_truncated=any_truncated,
                    infrastructure_error_detail="Docker daemon/runtime failed to launch container.",
                )
            if proc.returncode != 0:
                status: SandboxCaseStatusLiteral = (
                    "syntax_error" if "SyntaxError" in err_text else "runtime_error"
                )
                results.append(
                    SandboxCaseResult(
                        case_id=tc.case_id,
                        passed=False,
                        status=status,
                        execution_ms=elapsed_ms,
                        stdout=out_text,
                        stderr=err_text,
                        error_message="Candidate program exited with an error.",
                    )
                )
                continue

            found_valid, actual, cleaned_out = _extract_sentinel_actual(out_text, sentinel)
            if not found_valid:
                results.append(
                    SandboxCaseResult(
                        case_id=tc.case_id,
                        passed=False,
                        status="runtime_error",
                        execution_ms=elapsed_ms,
                        stdout=out_text,
                        stderr=err_text,
                        error_message="Missing or invalid sandbox result sentinel.",
                    )
                )
                continue

            ok = _strict_json_equal(actual, tc.expected_output)
            results.append(
                SandboxCaseResult(
                    case_id=tc.case_id,
                    passed=ok,
                    status="passed" if ok else "wrong_answer",
                    execution_ms=elapsed_ms,
                    stdout=cleaned_out if not ok else "",
                    stderr=err_text,
                    error_message=None if ok else "Output did not match expected result.",
                )
            )

        overall: SandboxCaseStatusLiteral = "passed"
        for item in results:
            if not item.passed:
                overall = item.status
                break
        return SandboxRunResult(
            provider="docker_gvisor",
            overall_status=overall,
            case_results=results,
            total_execution_ms=sum(r.execution_ms for r in results),
            output_truncated=any_truncated,
        )


class E2BSandboxRunner:
    """
    Isolated microVM runner backed by E2B (`allow_internet_access=False`).
    Lazily imports `e2b_code_interpreter` inside `asyncio.to_thread`, caps output
    at 64 KB, guarantees `kill()` in `finally:`, and converts transport/quota/SDK
    failures cleanly into `infrastructure_error`.
    """

    provider: SandboxProviderLiteral = "e2b"

    def _run_sync(
        self,
        *,
        task_spec: CodeTaskSpec,
        language: SupportedLanguageLiteral,
        code: str,
        test_cases: list[CodeTestCase],
        timeout_seconds: int,
        max_output_bytes: int,
    ) -> SandboxRunResult:
        if not settings.E2B_API_KEY or not settings.E2B_API_KEY.strip():
            return SandboxRunResult(
                provider="e2b",
                overall_status="infrastructure_error",
                case_results=[],
                total_execution_ms=0,
                infrastructure_error_detail="E2B_API_KEY is not configured.",
            )
        try:
            e2b_mod = importlib.import_module("e2b_code_interpreter")
            sandbox_cls = e2b_mod.Sandbox
        except (ImportError, AttributeError) as exc:
            return SandboxRunResult(
                provider="e2b",
                overall_status="infrastructure_error",
                case_results=[],
                total_execution_ms=0,
                infrastructure_error_detail=f"E2B SDK unavailable ({type(exc).__name__}).",
            )

        sandbox: Any = None
        results: list[SandboxCaseResult] = []
        any_truncated = False
        try:
            sandbox = sandbox_cls(
                api_key=settings.E2B_API_KEY,
                timeout=max(timeout_seconds * max(len(test_cases), 1), 30),
                allow_internet_access=False,
            )
            for tc in test_cases:
                sentinel = f"__AHR_RES_{secrets.token_hex(12)}__:"
                started = time.monotonic()
                # NEVER embed expected_output inside the untrusted microVM snippet
                if language == "python":
                    snippet = (
                        f"{code}\n"
                        f"import json, sys\n"
                        f"_res = {task_spec.function_name}(*{json.dumps(tc.input_args)})\n"
                        f"sys.stdout.write('\\n{sentinel}' + json.dumps({{'actual': _res}}) + '\\n')\n"
                        f"sys.stdout.flush()\n"
                    )
                    execution = sandbox.run_code(snippet, timeout=timeout_seconds)
                else:
                    snippet = (
                        f"{code}\n"
                        f"const _res = {task_spec.function_name}(...{json.dumps(tc.input_args)});\n"
                        f"process.stdout.write('\\n{sentinel}' + JSON.stringify({{ actual: _res }}) + '\\n');\n"
                    )
                    execution = sandbox.run_code(
                        snippet,
                        language="javascript",
                        timeout=timeout_seconds,
                    )
                elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
                raw_stdout = "\n".join(getattr(execution.logs, "stdout", []) or [])
                raw_stderr = "\n".join(getattr(execution.logs, "stderr", []) or [])
                out_text, out_trunc = _truncate_utf8(raw_stdout, max_output_bytes)
                err_text, err_trunc = _truncate_utf8(raw_stderr, max_output_bytes)
                any_truncated = any_truncated or out_trunc or err_trunc

                exec_error = getattr(execution, "error", None)
                if exec_error is not None:
                    err_name = str(getattr(exec_error, "name", "RuntimeError"))
                    status: SandboxCaseStatusLiteral = (
                        "syntax_error"
                        if "SyntaxError" in err_name
                        else ("timeout" if "Timeout" in err_name else "runtime_error")
                    )
                    results.append(
                        SandboxCaseResult(
                            case_id=tc.case_id,
                            passed=False,
                            status=status,
                            execution_ms=elapsed_ms,
                            stdout=out_text,
                            stderr=err_text,
                            error_message=f"{err_name}",
                        )
                    )
                    continue

                found_valid, actual, cleaned_out = _extract_sentinel_actual(out_text, sentinel)
                if not found_valid:
                    results.append(
                        SandboxCaseResult(
                            case_id=tc.case_id,
                            passed=False,
                            status="runtime_error",
                            execution_ms=elapsed_ms,
                            stdout=out_text,
                            stderr=err_text,
                            error_message="Missing or invalid sandbox result sentinel.",
                        )
                    )
                    continue

                ok = _strict_json_equal(actual, tc.expected_output)
                results.append(
                    SandboxCaseResult(
                        case_id=tc.case_id,
                        passed=ok,
                        status="passed" if ok else "wrong_answer",
                        execution_ms=elapsed_ms,
                        stdout=cleaned_out if not ok else "",
                        stderr=err_text,
                        error_message=None if ok else "Output did not match expected result.",
                    )
                )
        except Exception as exc:
            return SandboxRunResult(
                provider="e2b",
                overall_status="infrastructure_error",
                case_results=results,
                total_execution_ms=sum(r.execution_ms for r in results),
                output_truncated=any_truncated,
                infrastructure_error_detail=f"E2B execution error ({type(exc).__name__}).",
            )
        finally:
            if sandbox is not None:
                try:
                    sandbox.kill()
                except Exception as kill_exc:
                    logger.debug("E2B sandbox kill failed (%s)", type(kill_exc).__name__)

        overall: SandboxCaseStatusLiteral = "passed"
        for item in results:
            if not item.passed:
                overall = item.status
                break
        return SandboxRunResult(
            provider="e2b",
            overall_status=overall,
            case_results=results,
            total_execution_ms=sum(r.execution_ms for r in results),
            output_truncated=any_truncated,
        )

    async def run_cases(
        self,
        *,
        task_spec: CodeTaskSpec,
        language: SupportedLanguageLiteral,
        code: str,
        test_cases: list[CodeTestCase],
        timeout_seconds: int | None = None,
        memory_limit_mb: int | None = None,
        max_output_bytes: int | None = None,
    ) -> SandboxRunResult:
        _ = memory_limit_mb
        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else int(settings.CODE_TEST_PER_TEST_TIMEOUT_SECONDS)
        )
        eff_max_output = (
            int(max_output_bytes)
            if max_output_bytes is not None
            else int(settings.CODE_TEST_MAX_OUTPUT_BYTES)
        )
        return await asyncio.to_thread(
            self._run_sync,
            task_spec=task_spec,
            language=language,
            code=code,
            test_cases=test_cases,
            timeout_seconds=eff_timeout,
            max_output_bytes=eff_max_output,
        )


def get_sandbox_runner(provider: str | None = None) -> CodeSandboxRunner:
    """
    Factory resolving the active `CodeSandboxRunner`.
    When `provider` is None, resolves `"fake"` when `settings.USE_FAKE_INTEGRATIONS`
    or `settings.CODE_SANDBOX_PROVIDER == "fake"`.
    """
    if provider is None:
        if settings.USE_FAKE_INTEGRATIONS or settings.CODE_SANDBOX_PROVIDER == "fake":
            selected = "fake"
        else:
            selected = settings.CODE_SANDBOX_PROVIDER
    else:
        selected = provider.strip().lower()

    if selected == "fake":
        return FakeCodeSandboxRunner()
    if selected == "docker_gvisor":
        return DockerGVisorSandboxRunner()
    if selected == "e2b":
        return E2BSandboxRunner()
    raise ValueError(f"Unsupported CODE_SANDBOX_PROVIDER '{selected}'.")


def compute_code_test_scores(
    hidden_results: list[SandboxCaseResult],
    *,
    target_fast_ms: int,
    time_limit_ms: int,
) -> CodeTestScoreBreakdown:
    """
    Deterministic Python `Decimal` 80/20 scoring engine:
    - `correctness_score`: `(passed_hidden / total_hidden) * 100`
    - `speed_score`: `0.00` if `passed_hidden == 0`; else linear decay from `100.00`
      at `avg_ms <= target_fast_ms` down to `10.00` at `avg_ms >= time_limit_ms`,
      scaled proportionally by `passed_hidden / total_hidden` so fast wrong code
      cannot earn free speed points.
    - `overall_score`: `0.80 * correctness_score + 0.20 * speed_score`.
    """
    q = Decimal("0.01")
    total = len(hidden_results)
    if total == 0:
        return CodeTestScoreBreakdown(
            correctness_score=Decimal("0.00"),
            speed_score=Decimal("0.00"),
            overall_score=Decimal("0.00"),
        )

    passed_cases = [r for r in hidden_results if r.passed]
    passed = len(passed_cases)
    pass_ratio = Decimal(passed) / Decimal(total)

    correctness = (pass_ratio * Decimal(100)).quantize(q, rounding=ROUND_HALF_UP)

    if passed == 0:
        speed = Decimal("0.00")
    else:
        avg_ms = sum(Decimal(r.execution_ms) for r in passed_cases) / Decimal(passed)
        fast = Decimal(max(1, target_fast_ms))
        limit = Decimal(max(int(fast) + 1, time_limit_ms))
        if avg_ms <= fast:
            raw_speed = Decimal(100)
        elif avg_ms >= limit:
            raw_speed = Decimal(10)
        else:
            frac = (avg_ms - fast) / (limit - fast)
            raw_speed = Decimal(100) - (Decimal(90) * frac)
        speed = (raw_speed * pass_ratio).quantize(q, rounding=ROUND_HALF_UP)

    overall = (Decimal("0.80") * correctness + Decimal("0.20") * speed).quantize(
        q, rounding=ROUND_HALF_UP
    )
    return CodeTestScoreBreakdown(
        correctness_score=correctness,
        speed_score=speed,
        overall_score=overall,
    )
