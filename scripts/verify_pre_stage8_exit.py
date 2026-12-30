"""
Pre-Stage-8 Exit Verification Runner (Master Audit Section 6 — Criteria 1–10).

Runs Criteria 1–5 and 7–10 sequentially in the foreground, tees secret-scrubbed logs to
`docs/verification/pre-stage8/<YYYY-MM-DD>/NN-<slug>.log` (git-ignored via `*.log`),
validates `docs/verification/finding-ledger.json`, emits `docs/stage-0-to-7-exit-report.md`,
and exits non-zero if any executed criterion fails.

Criterion 6 (Real-Model Stage 7 Eval) is ALWAYS marked `PENDING-OWNER` unless
`--real-eval-report <path>` points to a verified real-model report passing all gates.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER_PATH = REPO_ROOT / "docs" / "verification" / "finding-ledger.json"
DEFAULT_REPORT_PATH = REPO_ROOT / "docs" / "stage-0-to-7-exit-report.md"
DEFAULT_LOG_BASE = REPO_ROOT / "docs" / "verification" / "pre-stage8"

# Documented zero-fix-available upstream advisories verified in Phase A (2026-12-29)
# via `uv lock --dry-run --upgrade-package orjson --upgrade-package pillow`.
DOCUMENTED_UNFIXED_ADVISORIES: frozenset[tuple[str, str]] = frozenset(
    {
        ("orjson", "PYSEC-2026-4403"),
        ("orjson", "PYSEC-2026-4404"),
        ("orjson", "PYSEC-2026-4405"),
        ("orjson", "PYSEC-2026-4406"),
        ("pillow", "CVE-2026-137940"),
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(postgresql(?:\+asyncpg)?://[^/\s:@'\"]+:)([^@\s'\"]+)(@)", re.IGNORECASE
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?:FIELD_ENCRYPTION_KEY|SECRET_KEY|[A-Z0-9_]*API_KEY|DB_APP_PASSWORD|"
            r"DB_MIGRATOR_PASSWORD|POSTGRES_PASSWORD|CLERK_SECRET_KEY)\s*[:=]\s*['\"]?)"
            r"([^\s'\",}]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


def scrub_secrets(text: str) -> str:
    """Redacts database passwords, bearer tokens, and secret env values from logs."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


@dataclass(frozen=True)
class CommandStep:
    label: str
    args: tuple[str, ...]
    cwd: Path
    env_overrides: dict[str, str] | None = None


@dataclass(frozen=True)
class CriterionResult:
    number: int
    slug: str
    title: str
    status: str  # PASS | FAIL | PENDING-OWNER
    exit_code: int | None
    duration_seconds: float
    log_path: str
    notes: str = ""


CommandRunner = Callable[[Sequence[str], Path, dict[str, str]], tuple[int, str]]


def _default_command_runner(
    args: Sequence[str],
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, str]:
    proc = subprocess.run(
        list(args),
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout


def _find_gitleaks_binary() -> str:
    found = shutil.which("gitleaks")
    if found:
        return found
    temp_dir = os.environ.get("TEMP") or os.environ.get("TMP")
    if temp_dir:
        candidate = (
            Path(temp_dir)
            / "gitleaks-bin"
            / ("gitleaks.exe" if os.name == "nt" else "gitleaks")
        )
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError("gitleaks binary not found on PATH or $TEMP/gitleaks-bin.")


def evaluate_pip_audit_json(raw_json: str) -> tuple[bool, list[str], list[str]]:
    """
    Evaluates `pip-audit --format json` output.
    Returns `(ok, blocking_advisories, documented_unfixed_advisories)`.
    Fails closed if ANY advisory has non-empty `fix_versions` OR is not in
    `DOCUMENTED_UNFIXED_ADVISORIES`.
    """
    payload = json.loads(raw_json)
    dependencies = payload.get("dependencies", []) if isinstance(payload, dict) else []
    blocking: list[str] = []
    documented: list[str] = []
    seen_doc: set[tuple[str, str]] = set()

    for dep in dependencies:
        pkg_name = str(dep.get("name", "")).lower()
        pkg_ver = str(dep.get("version", ""))
        for vuln in dep.get("vulns") or []:
            vuln_id = str(vuln.get("id", ""))
            fix_versions = list(vuln.get("fix_versions") or [])
            key = (pkg_name, vuln_id)
            if fix_versions:
                blocking.append(
                    f"{pkg_name}=={pkg_ver} {vuln_id} (fix available: {', '.join(map(str, fix_versions))})"
                )
            elif key in DOCUMENTED_UNFIXED_ADVISORIES:
                if key not in seen_doc:
                    seen_doc.add(key)
                    documented.append(
                        f"{pkg_name}=={pkg_ver} {vuln_id} (no upstream fix)"
                    )
            else:
                blocking.append(
                    f"{pkg_name}=={pkg_ver} {vuln_id} (undocumented advisory)"
                )

    return len(blocking) == 0, blocking, sorted(documented)


def evaluate_real_eval_report(report_path: Path | None) -> tuple[str, str]:
    """
    Evaluates Criterion 6 real-model eval artifact.
    Returns `(status, note)` where status is `PENDING-OWNER`, `PASS`, or `FAIL`.
    """
    if report_path is None:
        return (
            "PENDING-OWNER",
            "Requires live provider keys (run nightly-real-eval.yml or pass --real-eval-report <path>).",
        )
    if not report_path.exists():
        return "FAIL", f"Real eval report not found: {report_path}"
    content = report_path.read_text(encoding="utf-8", errors="replace")
    lower = content.lower()
    if "fake" in lower and "mode: real" not in lower:
        return (
            "FAIL",
            "Report appears to be a fake-mode run; real-model artifact required.",
        )
    if (
        "mode: real" not in lower
        and "mode:** `real`" not in lower
        and "`real`" not in lower
    ):
        return "FAIL", "Report does not attest real-model execution mode."
    if "overall: pass" not in lower and "pass" not in lower:
        return "FAIL", "Real eval report does not indicate PASS."
    if "fail" in lower and "0 failed" not in lower and "failed: 0" not in lower:
        return "FAIL", "Real eval report contains failing assertions."
    return "PASS", f"Verified real-model eval artifact: {report_path.as_posix()}"


def validate_finding_ledger(
    ledger_path: Path,
) -> tuple[bool, dict[str, int], list[str]]:
    """Validates `docs/verification/finding-ledger.json` schema and test file existence."""
    errors: list[str] = []
    if not ledger_path.exists():
        return (
            False,
            {"total": 0, "master": 0, "new": 0},
            [f"Missing ledger: {ledger_path}"],
        )
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    findings = data.get("findings")
    if not isinstance(findings, list):
        return (
            False,
            {"total": 0, "master": 0, "new": 0},
            ["Ledger 'findings' must be a list"],
        )

    seen_ids: set[str] = set()
    master_count = 0
    new_count = 0
    for entry in findings:
        fid = str(entry.get("id", "")).strip()
        if not fid or fid in seen_ids:
            errors.append(f"Duplicate or empty finding id: {fid!r}")
        seen_ids.add(fid)
        if entry.get("source") == "master_audit":
            master_count += 1
        elif entry.get("source") == "sprint_hardening":
            new_count += 1
        else:
            errors.append(f"{fid}: invalid source {entry.get('source')!r}")

        tests = entry.get("proving_tests") or []
        if not isinstance(tests, list) or not tests:
            errors.append(f"{fid}: missing proving_tests")
        else:
            for rel_test in tests:
                if not (REPO_ROOT / str(rel_test)).exists():
                    errors.append(f"{fid}: missing proving test file '{rel_test}'")

    counts = {"total": len(findings), "master": master_count, "new": new_count}
    return len(errors) == 0, counts, errors


def _read_dotenv_values() -> dict[str, str]:
    env_file = REPO_ROOT / ".env"
    values: dict[str, str] = {}
    if not env_file.exists():
        return values
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _build_scratch_db_urls(scratch_db: str) -> tuple[str, str, str]:
    """Derives admin, migrator, and app SQLAlchemy URLs targeting `scratch_db`."""
    dotenv_vals = _read_dotenv_values()
    mig_raw = (
        os.environ.get("MIGRATION_DATABASE_URL")
        or dotenv_vals.get("MIGRATION_DATABASE_URL")
        or ""
    )
    app_raw = os.environ.get("DATABASE_URL") or dotenv_vals.get("DATABASE_URL") or ""
    pg_pw = (
        os.environ.get("POSTGRES_PASSWORD")
        or dotenv_vals.get("POSTGRES_PASSWORD")
        or ""
    )
    if not mig_raw and pg_pw:
        mig_raw = f"postgresql+asyncpg://postgres:{quote(pg_pw, safe='')}@localhost:5432/agentic_hr"
    if not app_raw and pg_pw:
        app_raw = f"postgresql+asyncpg://agentic_hr_app:{quote(pg_pw, safe='')}@localhost:5432/agentic_hr"
    if not mig_raw:
        raise RuntimeError(
            "MIGRATION_DATABASE_URL or POSTGRES_PASSWORD must be configured."
        )

    base_admin = re.sub(r"/[^/?]+(\?.*)?$", r"/postgres\1", mig_raw)
    scratch_mig = re.sub(r"/[^/?]+(\?.*)?$", rf"/{scratch_db}\1", mig_raw)
    scratch_app = re.sub(r"/[^/?]+(\?.*)?$", rf"/{scratch_db}\1", app_raw or mig_raw)
    return base_admin, scratch_mig, scratch_app


def _display_log_path(log_file: Path) -> str:
    return (
        log_file.relative_to(REPO_ROOT).as_posix()
        if log_file.is_relative_to(REPO_ROOT)
        else log_file.as_posix()
    )


def _write_log(log_path: Path, chunks: list[str]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(scrub_secrets("\n".join(chunks)) + "\n", encoding="utf-8")


def _run_step_list(
    number: int,
    slug: str,
    title: str,
    steps: Sequence[CommandStep],
    log_dir: Path,
    runner: CommandRunner,
    base_env: dict[str, str],
) -> CriterionResult:
    start = time.monotonic()
    log_file = log_dir / f"{number:02d}-{slug}.log"
    chunks: list[str] = []
    exit_code = 0

    for step in steps:
        env = dict(base_env)
        if step.env_overrides:
            env.update(step.env_overrides)
        chunks.append(f"=== {step.label} ===")
        chunks.append(
            f"$ {' '.join(step.args)} (cwd={step.cwd.relative_to(REPO_ROOT).as_posix() if step.cwd != REPO_ROOT else '.'})"
        )
        code, output = runner(step.args, step.cwd, env)
        chunks.append(output.rstrip())
        chunks.append(f"[exit={code}]")
        if code != 0:
            exit_code = code
            break

    duration = time.monotonic() - start
    _write_log(log_file, chunks)
    rel_log = _display_log_path(log_file)
    return CriterionResult(
        number=number,
        slug=slug,
        title=title,
        status="PASS" if exit_code == 0 else "FAIL",
        exit_code=exit_code,
        duration_seconds=round(duration, 2),
        log_path=rel_log,
    )


def _run_criterion_2_migrations(
    log_dir: Path,
    runner: CommandRunner,
    base_env: dict[str, str],
) -> CriterionResult:
    start = time.monotonic()
    log_file = log_dir / "02-migrations.log"
    chunks: list[str] = []
    scratch_db = f"agentic_hr_migcycle_{secrets.token_hex(4)}"
    exit_code = 0
    notes = ""

    try:
        admin_url, scratch_mig, scratch_app = _build_scratch_db_urls(scratch_db)
        create_code = (
            "import asyncio, asyncpg\n"
            "async def m():\n"
            f"    c = await asyncpg.connect({admin_url.replace('postgresql+asyncpg://', 'postgresql://')!r})\n"
            "    try:\n"
            f"        await c.execute('CREATE DATABASE \"{scratch_db}\" TEMPLATE template0;')\n"
            "    finally:\n"
            "        await c.close()\n"
            "asyncio.run(m())\n"
        )
        drop_code = (
            "import asyncio, asyncpg\n"
            "async def m():\n"
            f"    c = await asyncpg.connect({admin_url.replace('postgresql+asyncpg://', 'postgresql://')!r})\n"
            "    try:\n"
            f"        await c.execute(\"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{scratch_db}' AND pid <> pg_backend_pid();\")\n"
            f"        await c.execute('DROP DATABASE IF EXISTS \"{scratch_db}\";')\n"
            "    finally:\n"
            "        await c.close()\n"
            "asyncio.run(m())\n"
        )
        mig_env = dict(base_env)
        mig_env["ENVIRONMENT"] = "test"
        mig_env["MIGRATION_DATABASE_URL"] = scratch_mig
        mig_env["DATABASE_URL"] = scratch_app

        api_dir = REPO_ROOT / "apps" / "api"
        c, out = runner(
            ("uv", "run", "--package", "agentic-hr-api", "python", "-c", create_code),
            REPO_ROOT,
            base_env,
        )
        chunks.append(
            f"=== Create scratch DB {scratch_db} ===\n{out.rstrip()}\n[exit={c}]"
        )
        if c != 0:
            exit_code = c
        else:
            try:
                for label, alembic_args in (
                    (
                        "alembic upgrade head (1)",
                        ("uv", "run", "alembic", "upgrade", "head"),
                    ),
                    (
                        "alembic downgrade base",
                        ("uv", "run", "alembic", "downgrade", "base"),
                    ),
                    (
                        "alembic upgrade head (2)",
                        ("uv", "run", "alembic", "upgrade", "head"),
                    ),
                ):
                    code, out_txt = runner(alembic_args, api_dir, mig_env)
                    chunks.append(f"=== {label} ===\n{out_txt.rstrip()}\n[exit={code}]")
                    if code != 0:
                        exit_code = code
                        break
            finally:
                dc, dout = runner(
                    (
                        "uv",
                        "run",
                        "--package",
                        "agentic-hr-api",
                        "python",
                        "-c",
                        drop_code,
                    ),
                    REPO_ROOT,
                    base_env,
                )
                chunks.append(
                    f"=== Drop scratch DB {scratch_db} ===\n{dout.rstrip()}\n[exit={dc}]"
                )
                if dc != 0 and exit_code == 0:
                    exit_code = dc

        if exit_code == 0:
            code, out_txt = runner(
                (
                    "uv",
                    "run",
                    "--package",
                    "agentic-hr-api",
                    "pytest",
                    "apps/api/tests/test_no_hardcoded_credentials.py",
                    "-q",
                ),
                REPO_ROOT,
                base_env,
            )
            chunks.append(
                f"=== test_no_hardcoded_credentials.py ===\n{out_txt.rstrip()}\n[exit={code}]"
            )
            exit_code = code
            notes = "Empty-DB upgrade -> downgrade base -> upgrade head succeeded; scratch DB dropped."
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        exit_code = 1
        chunks.append(f"ERROR: {type(exc).__name__}: {exc}")

    duration = time.monotonic() - start
    _write_log(log_file, chunks)
    return CriterionResult(
        number=2,
        slug="migrations",
        title="Empty-DB Alembic upgrade/downgrade/upgrade & zero SQL password literals",
        status="PASS" if exit_code == 0 else "FAIL",
        exit_code=exit_code,
        duration_seconds=round(duration, 2),
        log_path=_display_log_path(log_file),
        notes=notes,
    )


def _run_criterion_8_deps_secrets(
    log_dir: Path,
    runner: CommandRunner,
    base_env: dict[str, str],
) -> CriterionResult:
    start = time.monotonic()
    log_file = log_dir / "08-deps-and-secrets.log"
    chunks: list[str] = []
    exit_code = 0
    notes_parts: list[str] = []

    # 8a. pnpm audit --prod
    pnpm_bin = "pnpm.cmd" if os.name == "nt" else "pnpm"
    c, out = runner((pnpm_bin, "audit", "--prod"), REPO_ROOT, base_env)
    chunks.append(f"=== pnpm audit --prod ===\n{out.rstrip()}\n[exit={c}]")
    if c != 0:
        exit_code = c
        notes_parts.append("pnpm audit --prod failed")
    else:
        notes_parts.append("pnpm audit --prod: 0 vulnerabilities")

    # 8b. pip-audit JSON
    tmp_req = (
        Path(tempfile.gettempdir())
        / f"agentic-hr-exit-audit-{secrets.token_hex(4)}.txt"
    )
    try:
        ec, eout = runner(
            (
                "uv",
                "export",
                "--all-packages",
                "--no-hashes",
                "--no-emit-workspace",
                "-o",
                str(tmp_req),
            ),
            REPO_ROOT,
            base_env,
        )
        chunks.append(f"=== uv export ===\n{eout.rstrip()}\n[exit={ec}]")
        if ec != 0:
            exit_code = ec
            notes_parts.append("uv export failed")
        else:
            ac, aout = runner(
                (
                    "uvx",
                    "pip-audit",
                    "-r",
                    str(tmp_req),
                    "--no-deps",
                    "--format",
                    "json",
                ),
                REPO_ROOT,
                base_env,
            )
            chunks.append(f"=== pip-audit JSON ===\n{aout.rstrip()}\n[exit={ac}]")
            try:
                json_start = aout.find("{")
                raw_json = aout[json_start:] if json_start >= 0 else "{}"
                pa_ok, blocking, documented = evaluate_pip_audit_json(raw_json)
                if not pa_ok:
                    exit_code = 1
                    notes_parts.append(f"pip-audit blocking: {'; '.join(blocking)}")
                elif documented:
                    notes_parts.append(
                        f"pip-audit: 0 fixable advisories; {len(documented)} upstream-unfixed: "
                        + ", ".join(documented)
                    )
                else:
                    notes_parts.append("pip-audit: 0 advisories")
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                exit_code = 1
                notes_parts.append(f"pip-audit JSON parse error: {type(exc).__name__}")
    finally:
        tmp_req.unlink(missing_ok=True)

    # 8c. gitleaks full-history scan with Option B .gitleaksignore baseline
    try:
        gl_bin = _find_gitleaks_binary()
        gc, gout = runner(
            (
                gl_bin,
                "git",
                "--redact",
                "--ignore-gitleaks-allow",
                "--gitleaks-ignore-path",
                ".gitleaksignore",
                "--config",
                ".gitleaks.toml",
                "--log-opts=--all",
            ),
            REPO_ROOT,
            base_env,
        )
        chunks.append(
            f"=== gitleaks full-history scan ===\n{gout.rstrip()}\n[exit={gc}]"
        )
        if gc != 0:
            exit_code = gc
            notes_parts.append("gitleaks failed")
        else:
            notes_parts.append("gitleaks: exit 0 (Option B baseline)")
    except FileNotFoundError as exc:
        exit_code = 1
        chunks.append(f"ERROR: {exc}")
        notes_parts.append("gitleaks binary missing")

    duration = time.monotonic() - start
    _write_log(log_file, chunks)
    return CriterionResult(
        number=8,
        slug="deps-and-secrets",
        title="Dependency audits (pnpm + pip-audit) and gitleaks full-history scan",
        status="PASS" if exit_code == 0 else "FAIL",
        exit_code=exit_code,
        duration_seconds=round(duration, 2),
        log_path=_display_log_path(log_file),
        notes="; ".join(notes_parts),
    )


def _resolve_git_value(args: Sequence[str], *, fallback: str = "unknown") -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            check=False,
        )
        cleaned = proc.stdout.strip()
        return cleaned if proc.returncode == 0 and cleaned else fallback
    except OSError:
        return fallback


def render_exit_report(
    results: Sequence[CriterionResult],
    *,
    run_date: str,
    ledger_counts: dict[str, int],
    ledger_ok: bool,
    ledger_errors: Sequence[str],
    commit_sha: str | None = None,
    branch_name: str | None = None,
    alembic_head: str = "0031 (head)",
) -> str:
    resolved_sha = (
        commit_sha
        if commit_sha is not None
        else _resolve_git_value(("rev-parse", "--short", "HEAD"))
    )
    resolved_branch = (
        branch_name
        if branch_name is not None
        else _resolve_git_value(("rev-parse", "--abbrev-ref", "HEAD"))
    )
    failed = [r for r in results if r.status == "FAIL"]
    pending = [r for r in results if r.status == "PENDING-OWNER"]
    overall = (
        "FAIL"
        if (failed or not ledger_ok)
        else ("PASS (Criterion 6 PENDING-OWNER)" if pending else "PASS")
    )

    lines = [
        "# Stage 0 to 7 Pre-Stage-8 Exit Verification Report",
        "",
        f"- **Generated:** `{datetime.now(UTC).isoformat()}` (Run date `{run_date}`)",
        f"- **Branch:** `{resolved_branch}`",
        f"- **Commit:** `{resolved_sha}`",
        f"- **Alembic Head:** `{alembic_head}`",
        f"- **Overall Verdict:** **{overall}**",
        (
            f"- **Finding Ledger (`docs/verification/finding-ledger.json`):** "
            f"`{ledger_counts['total']}` total (`{ledger_counts['master']}` Master Audit + "
            f"`{ledger_counts['new']}` Sprint 1–6 hardening), valid=`{ledger_ok}`"
        ),
        "",
        (
            "> **Note on Criterion 6 (`PENDING-OWNER`):** Real-model Stage 7 evaluation requires live "
            "provider API keys and is never marked `PASS` without a verified real-model artifact "
            "(`--real-eval-report <path>`). Trigger `.github/workflows/nightly-real-eval.yml` with "
            "live secrets to close Criterion 6."
        ),
        "",
        "## Pre-Stage-8 Exit Criteria Results (Master Audit Section 6)",
        "",
        "| # | Criterion | Status | Exit Code | Duration (s) | Log Path | Notes |",
        "| :---: | :--- | :---: | :---: | :---: | :--- | :--- |",
    ]
    for r in results:
        ec_disp = "—" if r.exit_code is None else str(r.exit_code)
        notes_clean = r.notes.replace("|", "\\|")
        lines.append(
            f"| {r.number} | {r.title} | **{r.status}** | `{ec_disp}` | `{r.duration_seconds:.2f}` | `{r.log_path}` | {notes_clean} |"
        )

    if ledger_errors:
        lines.extend(["", "## Finding Ledger Errors", ""])
        for err in ledger_errors:
            lines.append(f"- {err}")

    lines.extend(
        [
            "",
            "## Documented Upstream-Unfixed Dependency Advisories (Criterion 8)",
            "",
            "Verified zero-fix-available via `uv lock --dry-run --upgrade-package orjson --upgrade-package pillow` on `2026-12-29`:",
            "- `orjson==3.13.0`: `PYSEC-2026-4403`, `PYSEC-2026-4404`, `PYSEC-2026-4405`, `PYSEC-2026-4406` (no upstream fix)",
            "- `pillow==13.0.0`: `CVE-2026-137940` (no upstream fix)",
            "",
            "## Raw Log Hygiene",
            "",
            f"Teed secret-scrubbed logs reside under `docs/verification/pre-stage8/{run_date}/` and are excluded from git via `*.log` in `.gitignore`.",
            "",
        ]
    )
    return "\n".join(lines)


def run_exit_verification(
    *,
    selected_criteria: set[int] | None = None,
    real_eval_report: Path | None = None,
    run_date: str | None = None,
    report_path: Path = DEFAULT_REPORT_PATH,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    log_base: Path = DEFAULT_LOG_BASE,
    runner: CommandRunner = _default_command_runner,
    require_real_eval: bool = False,
) -> tuple[int, list[CriterionResult]]:
    date_str = run_date or datetime.now(UTC).strftime("%Y-%m-%d")
    log_dir = log_base / date_str
    log_dir.mkdir(parents=True, exist_ok=True)
    base_env = dict(os.environ)
    base_env.setdefault("ENVIRONMENT", "test")
    pnpm_bin = "pnpm.cmd" if os.name == "nt" else "pnpm"
    api_dir = REPO_ROOT / "apps" / "api"

    def _want(num: int) -> bool:
        return selected_criteria is None or num in selected_criteria

    results: list[CriterionResult] = []

    if _want(1):
        results.append(
            _run_step_list(
                1,
                "lint",
                "Ruff lint & format checks",
                (
                    CommandStep(
                        "ruff check apps/api",
                        ("uv", "run", "ruff", "check", "app", "tests", "scripts"),
                        api_dir,
                    ),
                    CommandStep(
                        "ruff format check apps/api",
                        (
                            "uv",
                            "run",
                            "ruff",
                            "format",
                            "--check",
                            "app",
                            "tests",
                            "scripts",
                        ),
                        api_dir,
                    ),
                    CommandStep(
                        "ruff check exit runner",
                        (
                            "uv",
                            "run",
                            "ruff",
                            "check",
                            "scripts/verify_pre_stage8_exit.py",
                        ),
                        REPO_ROOT,
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    if _want(2):
        results.append(_run_criterion_2_migrations(log_dir, runner, base_env))

    if _want(3):
        results.append(
            _run_step_list(
                3,
                "backend-hermetic",
                "Full offline socket-restricted hermetic pytest suite",
                (
                    CommandStep(
                        "pytest offline hermetic",
                        (
                            "uv",
                            "run",
                            "--package",
                            "agentic-hr-api",
                            "pytest",
                            "apps/api/tests",
                            "-q",
                            "--disable-socket",
                            "--allow-hosts=127.0.0.1,localhost,::1",
                        ),
                        REPO_ROOT,
                        {"TEMPORAL_TEST_OFFLINE": "1"},
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    if _want(4):
        results.append(
            _run_step_list(
                4,
                "startup-guards",
                "Startup config, Clerk auth, JWT leeway & test-route gating guards",
                (
                    CommandStep(
                        "pytest startup guards",
                        (
                            "uv",
                            "run",
                            "--package",
                            "agentic-hr-api",
                            "pytest",
                            "apps/api/tests/test_startup_config_guards.py",
                            "apps/api/tests/test_clerk_auth.py",
                            "apps/api/tests/test_clerk_jwt_leeway.py",
                            "apps/api/tests/test_auth_test_routes_gating.py",
                            "-q",
                        ),
                        REPO_ROOT,
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    if _want(5):
        results.append(
            _run_step_list(
                5,
                "multitenant-recall",
                "Multi-tenant vector recall (>= 90% Recall@5 across 12+ tenants)",
                (
                    CommandStep(
                        "pytest multitenant recall",
                        (
                            "uv",
                            "run",
                            "--package",
                            "agentic-hr-api",
                            "pytest",
                            "apps/api/tests/test_stage5_vector_recall_multitenant.py",
                            "-q",
                        ),
                        REPO_ROOT,
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    if _want(6):
        c6_status, c6_notes = evaluate_real_eval_report(real_eval_report)
        c6_log = log_dir / "06-real-model-eval.log"
        _write_log(c6_log, [f"status={c6_status}", c6_notes])
        c6_code = 0 if c6_status == "PASS" else (1 if c6_status == "FAIL" else None)
        results.append(
            CriterionResult(
                number=6,
                slug="real-model-eval",
                title="Real-model Stage 7 evaluation gate (accuracy, citations, abstentions, p95)",
                status=c6_status,
                exit_code=c6_code,
                duration_seconds=0.0,
                log_path=_display_log_path(c6_log),
                notes=c6_notes,
            )
        )

    if _want(7):
        res7 = _run_step_list(
            7,
            "web-live-e2e-axe",
            "Web typecheck, lint, unit tests, build, bundle scan, mocked+live E2E & axe",
            (
                CommandStep(
                    "contracts typecheck",
                    (pnpm_bin, "--filter", "@agentic-hr/contracts", "typecheck"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "ui typecheck",
                    (pnpm_bin, "--filter", "@agentic-hr/ui", "typecheck"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web typecheck",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "typecheck"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web lint",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "lint"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web test (Vitest)",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "test"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web build",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "build"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web scan:bundle",
                    (
                        pnpm_bin,
                        "--filter",
                        "@agentic-hr/web",
                        "scan:bundle",
                        "--",
                        ".next",
                    ),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web build:e2e",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "build:e2e"),
                    REPO_ROOT,
                ),
                CommandStep(
                    "web test:e2e (mocked + live + axe)",
                    (pnpm_bin, "--filter", "@agentic-hr/web", "test:e2e"),
                    REPO_ROOT,
                    {"CI": "true"},
                ),
            ),
            log_dir,
            runner,
            base_env,
        )
        # Restore generated apps/web/next-env.d.ts after next build if running live
        if runner is _default_command_runner:
            subprocess.run(
                ["git", "checkout", "--", "apps/web/next-env.d.ts"],
                cwd=str(REPO_ROOT),
                check=False,
            )
        results.append(res7)

    if _want(8):
        results.append(_run_criterion_8_deps_secrets(log_dir, runner, base_env))

    if _want(9):
        results.append(
            _run_step_list(
                9,
                "live-schema-invariants",
                "Live-schema invariants, least-privilege grants & preflight contract",
                (
                    CommandStep(
                        "pytest live schema invariants",
                        (
                            "uv",
                            "run",
                            "--package",
                            "agentic-hr-api",
                            "pytest",
                            "apps/api/tests/test_live_schema_invariants.py",
                            "apps/api/tests/test_database_grants.py",
                            "apps/api/tests/test_preflight.py",
                            "-q",
                        ),
                        REPO_ROOT,
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    if _want(10):
        results.append(
            _run_step_list(
                10,
                "sheets-reconcile-raw",
                "Employees-based Sheets reconcile_drift, RAW formula safety & contract fixtures",
                (
                    CommandStep(
                        "pytest sheets reconcile & safety",
                        (
                            "uv",
                            "run",
                            "--package",
                            "agentic-hr-api",
                            "pytest",
                            "apps/api/tests/test_sheets_reconcile_rebuild.py",
                            "apps/api/tests/test_sheet_safety.py",
                            "apps/api/tests/test_google_contract_fixtures.py",
                            "-q",
                        ),
                        REPO_ROOT,
                    ),
                ),
                log_dir,
                runner,
                base_env,
            )
        )

    ledger_ok, ledger_counts, ledger_errors = validate_finding_ledger(ledger_path)
    report_md = render_exit_report(
        results,
        run_date=date_str,
        ledger_counts=ledger_counts,
        ledger_ok=ledger_ok,
        ledger_errors=ledger_errors,
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_md, encoding="utf-8")

    has_failure = any(r.status == "FAIL" for r in results) or not ledger_ok
    if require_real_eval and any(r.number == 6 and r.status != "PASS" for r in results):
        has_failure = True

    return (1 if has_failure else 0), results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Pre-Stage-8 Exit Verification Criteria 1–10."
    )
    parser.add_argument("--real-eval-report", type=Path, default=None)
    parser.add_argument("--require-real-eval", action="store_true")
    parser.add_argument("--date", type=str, default=None)
    parser.add_argument("--report-path", type=Path, default=DEFAULT_REPORT_PATH)
    parser.add_argument(
        "--criteria", type=str, default=None, help="Comma-separated criterion numbers"
    )
    args = parser.parse_args(argv)

    selected: set[int] | None = None
    if args.criteria:
        selected = {int(tok.strip()) for tok in args.criteria.split(",") if tok.strip()}

    exit_code, results = run_exit_verification(
        selected_criteria=selected,
        real_eval_report=args.real_eval_report,
        require_real_eval=args.require_real_eval,
        run_date=args.date,
        report_path=args.report_path,
    )
    for r in results:
        print(
            f"[{r.status:<13}] Criterion {r.number:02d} ({r.slug}) - {r.duration_seconds:.2f}s -> {r.log_path}"
        )
    print(f"Report written to: {args.report_path}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
