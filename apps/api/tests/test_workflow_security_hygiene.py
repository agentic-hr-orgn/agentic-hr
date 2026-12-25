"""
GitHub Actions Workflow Security & Supply-Chain Hygiene Tests (P3-32).

Proves:
1. Every `.github/workflows/*.yml` / `*.yaml` file parses cleanly with `yaml.safe_load`.
2. Every `uses:` entry pins to a full 40-character lowercase hex commit SHA with a
   trailing `# vX.Y.Z` version comment (zero floating `@vN`, `@main`, or unannotated SHAs).
3. Every workflow declares workflow-level least-privilege `permissions` (`read` / `none` only).
4. Every job across all workflows defines an explicit integer `timeout-minutes` budget.
5. `nightly-real-eval.yml`'s upload step enforces `if: always()` and `if-no-files-found: error`.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

_PINNED_USES_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}$")
_RAW_USES_LINE_RE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*"
    r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}"
    r"\s+#\s+v\d+\.\d+\.\d+\s*$"
)
_ALLOWED_PERMISSION_VALUES = {"read", "none"}


def validate_workflow_security_hygiene(rel_path: str, content: str) -> list[str]:
    """Validates a single GitHub Actions workflow YAML file and returns violations."""
    violations: list[str] = []

    try:
        parsed = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        return [f"{rel_path}: invalid YAML ({type(exc).__name__})"]

    if not isinstance(parsed, dict):
        return [f"{rel_path}: workflow root must be a YAML mapping"]

    perms = parsed.get("permissions")
    if perms is None:
        violations.append(f"{rel_path}: missing workflow-level permissions block")
    elif isinstance(perms, str):
        if perms not in ("read-all",):
            violations.append(f"{rel_path}: disallowed string permissions value '{perms}'")
    elif isinstance(perms, dict):
        for scope, level in perms.items():
            if level not in _ALLOWED_PERMISSION_VALUES:
                violations.append(
                    f"{rel_path}: permission '{scope}: {level}' must be least-privilege (read/none)"
                )
    else:
        violations.append(f"{rel_path}: invalid permissions declaration type")

    jobs = parsed.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        violations.append(f"{rel_path}: workflow must define at least one job")
    else:
        for job_id, job_def in jobs.items():
            if not isinstance(job_def, dict):
                violations.append(f"{rel_path}: job '{job_id}' must be a mapping")
                continue

            timeout = job_def.get("timeout-minutes")
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, int)
                or not (1 <= timeout <= 120)
            ):
                violations.append(
                    f"{rel_path}: job '{job_id}' missing valid integer timeout-minutes (1..120)"
                )

            job_uses = job_def.get("uses")
            if isinstance(job_uses, str) and not _PINNED_USES_RE.match(job_uses.strip()):
                violations.append(f"{rel_path}: job '{job_id}' uses unpinned ref '{job_uses}'")

            steps = job_def.get("steps") or []
            if isinstance(steps, list):
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    step_uses = step.get("uses")
                    if isinstance(step_uses, str) and not _PINNED_USES_RE.match(step_uses.strip()):
                        violations.append(
                            f"{rel_path}: job '{job_id}' step '{step.get('name', '?')}' "
                            f"uses unpinned ref '{step_uses}'"
                        )

    for lineno, line in enumerate(content.splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        if stripped.startswith(("uses:", "- uses:")) and not _RAW_USES_LINE_RE.match(line):
            violations.append(
                f"{rel_path}:{lineno}: uses line must pin 40-hex SHA with trailing '# vX.Y.Z'"
            )

    if rel_path.endswith("nightly-real-eval.yml"):
        upload_found = False
        if isinstance(jobs, dict):
            for job_def in jobs.values():
                if not isinstance(job_def, dict):
                    continue
                for step in job_def.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    step_uses = str(step.get("uses") or "")
                    if step_uses.startswith("actions/upload-artifact@"):
                        upload_found = True
                        if str(step.get("if") or "").strip() != "always()":
                            violations.append(
                                f"{rel_path}: upload-artifact step must set `if: always()`"
                            )
                        step_with = step.get("with") or {}
                        if (
                            not isinstance(step_with, dict)
                            or step_with.get("if-no-files-found") != "error"
                        ):
                            violations.append(
                                f"{rel_path}: upload-artifact step must set "
                                "`if-no-files-found: error`"
                            )
        if not upload_found:
            violations.append(f"{rel_path}: missing actions/upload-artifact step")

    return violations


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml"))
    return files


def test_all_workflows_satisfy_sha_pin_and_security_hygiene() -> None:
    files = _workflow_files()
    assert len(files) >= 2, f"Expected >= 2 workflow files in {WORKFLOWS_DIR}"

    all_violations: list[str] = []
    for wf_path in files:
        rel = wf_path.relative_to(REPO_ROOT).as_posix()
        all_violations.extend(
            validate_workflow_security_hygiene(rel, wf_path.read_text(encoding="utf-8"))
        )

    assert not all_violations, "Workflow security hygiene violations:\n" + "\n".join(all_violations)


def test_workflow_validator_negative_self_test_catches_violations() -> None:
    bad_workflow = """
name: Bad Workflow
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0
"""
    hits = validate_workflow_security_hygiene(
        ".github/workflows/nightly-real-eval.yml", bad_workflow
    )
    joined = "\n".join(hits)
    assert "missing workflow-level permissions block" in joined
    assert "missing valid integer timeout-minutes" in joined
    assert "unpinned ref 'actions/checkout@v4'" in joined
    assert "trailing '# vX.Y.Z'" in joined
    assert "missing actions/upload-artifact step" in joined

    bad_upload = """
name: Bad Upload
on: workflow_dispatch
permissions:
  contents: read
jobs:
  eval:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - name: Upload
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: report
          path: eval-real.md
"""
    upload_hits = "\n".join(
        validate_workflow_security_hygiene(".github/workflows/nightly-real-eval.yml", bad_upload)
    )
    assert "if: always()" in upload_hits
    assert "if-no-files-found: error" in upload_hits

    bad_perm = """
name: Bad Write Perm
on: push
permissions:
  contents: write
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
"""
    perm_hits: list[str] = validate_workflow_security_hygiene(".github/workflows/ci.yml", bad_perm)
    assert any("least-privilege" in v for v in perm_hits)
