"""
Unit Tests for Pre-Stage-8 Finding Ledger & Exit Verification Runner.

Proves:
1. `docs/verification/finding-ledger.json` contains all 70 Master Audit IDs plus
   all 42 Sprint 1–6 new IDs (`P3-52`–`P3-57` included), zero duplicates, and every
   `proving_tests` entry exists on disk.
2. Criterion 6 renders `PENDING-OWNER` when no `--real-eval-report` is given, rejects
   missing/fake reports, and accepts a valid passing real-model artifact.
3. Secret scrubber redacts PostgreSQL credentials, bearer tokens, and secret env vars.
4. `evaluate_pip_audit_json` accepts documented zero-fix advisories and fails closed on
   any fixable or undocumented advisory.
5. `run_exit_verification` returns exit code `1` when any executed criterion fails.
"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

exit_mod = importlib.import_module("scripts.verify_pre_stage8_exit")

LEDGER_PATH = REPO_ROOT / "docs" / "verification" / "finding-ledger.json"


def test_finding_ledger_complete_and_every_proving_test_exists() -> None:
    ok, counts, errors = exit_mod.validate_finding_ledger(LEDGER_PATH)
    assert ok is True, f"Ledger errors: {errors}"
    assert counts["master"] == 70
    assert counts["new"] == 42
    assert counts["total"] == 112

    data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    ids = {entry["id"] for entry in data["findings"]}

    expected_master = (
        {"P0-01"}
        | {f"P1-{i:02d}" for i in range(1, 11)}
        | {f"P2-{i:02d}" for i in range(1, 33)}
        | {f"P3-{i:02d}" for i in range(1, 28)}
    )
    assert expected_master.issubset(ids), f"Missing master IDs: {expected_master - ids}"

    expected_new_tail = {
        "P1-11",
        "P1-12",
        "P2-55",
        "P2-56",
        "P3-50",
        "P3-51",
        "P3-52",
        "P3-53",
        "P3-54",
        "P3-55",
        "P3-56",
        "P3-57",
    }
    assert expected_new_tail.issubset(ids), f"Missing new IDs: {expected_new_tail - ids}"


def test_criterion6_pending_owner_and_rejects_fake_or_missing(tmp_path: Path) -> None:
    status_none, note_none = exit_mod.evaluate_real_eval_report(None)
    assert status_none == "PENDING-OWNER"
    assert "nightly-real-eval.yml" in note_none

    status_missing, _ = exit_mod.evaluate_real_eval_report(tmp_path / "does-not-exist.md")
    assert status_missing == "FAIL"

    fake_report = tmp_path / "fake.md"
    fake_report.write_text("Mode: fake\nOverall: PASS\n", encoding="utf-8")
    status_fake, _ = exit_mod.evaluate_real_eval_report(fake_report)
    assert status_fake == "FAIL"

    real_report = tmp_path / "real.md"
    real_report.write_text("Mode: real\n0 failed\nOverall: PASS\n", encoding="utf-8")
    status_real, _ = exit_mod.evaluate_real_eval_report(real_report)
    assert status_real == "PASS"


def test_secret_scrubber_masks_dsn_bearer_and_env_keys() -> None:
    sample = (
        "url=postgresql+asyncpg://agentic_hr_app:SuperSecretPass123@db.internal:5432/hr\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef.12345\n"
        "FIELD_ENCRYPTION_KEY=dummyvalue1234567890\n"
    )
    scrubbed = exit_mod.scrub_secrets(sample)
    assert "SuperSecretPass123" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed
    assert "dummyvalue1234567890" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_pip_audit_evaluator_distinguishes_unfixed_vs_fixable_and_undocumented() -> None:
    unfixed_only = json.dumps(
        {
            "dependencies": [
                {
                    "name": "orjson",
                    "version": "3.13.0",
                    "vulns": [{"id": "PYSEC-2026-4403", "fix_versions": []}],
                },
                {
                    "name": "pillow",
                    "version": "13.0.0",
                    "vulns": [{"id": "CVE-2026-137940", "fix_versions": []}],
                },
            ]
        }
    )
    ok, blocking, documented = exit_mod.evaluate_pip_audit_json(unfixed_only)
    assert ok is True
    assert blocking == []
    assert len(documented) == 2

    fixable = json.dumps(
        {
            "dependencies": [
                {
                    "name": "orjson",
                    "version": "3.13.0",
                    "vulns": [{"id": "PYSEC-2026-4403", "fix_versions": ["3.13.1"]}],
                }
            ]
        }
    )
    ok_fix, blocking_fix, _ = exit_mod.evaluate_pip_audit_json(fixable)
    assert ok_fix is False
    assert any("3.13.1" in item for item in blocking_fix)

    undoc = json.dumps(
        {
            "dependencies": [
                {
                    "name": "requests",
                    "version": "2.34.2",
                    "vulns": [{"id": "CVE-2099-9999", "fix_versions": []}],
                }
            ]
        }
    )
    ok_undoc, blocking_undoc, _ = exit_mod.evaluate_pip_audit_json(undoc)
    assert ok_undoc is False
    assert any("undocumented" in item for item in blocking_undoc)


def test_exit_runner_returns_nonzero_on_failure_and_renders_pending_owner(tmp_path: Path) -> None:
    def _failing_runner(_args: Sequence[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str]:
        return 1, "simulated lint failure"

    report_out = tmp_path / "exit-report.md"
    code, results = exit_mod.run_exit_verification(
        selected_criteria={1, 6},
        run_date="2026-12-29",
        report_path=report_out,
        log_base=tmp_path / "logs",
        runner=_failing_runner,
    )
    assert code == 1
    statuses = {r.number: r.status for r in results}
    assert statuses == {1: "FAIL", 6: "PENDING-OWNER"}
    rendered = report_out.read_text(encoding="utf-8")
    assert "PENDING-OWNER" in rendered
    assert "**FAIL**" in rendered


def test_criterion7_runs_build_e2e_before_test_e2e(tmp_path: Path) -> None:
    recorded_cmds: list[tuple[str, ...]] = []

    def _recording_runner(args: Sequence[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str]:
        recorded_cmds.append(tuple(args))
        return 0, "ok"

    report_out = tmp_path / "c7-report.md"
    code, results = exit_mod.run_exit_verification(
        selected_criteria={7},
        run_date="2026-12-29",
        report_path=report_out,
        log_base=tmp_path / "logs",
        runner=_recording_runner,
    )
    assert code == 0
    assert len(results) == 1 and results[0].status == "PASS"

    build_e2e_idx = next(i for i, cmd in enumerate(recorded_cmds) if "build:e2e" in cmd)
    test_e2e_idx = next(i for i, cmd in enumerate(recorded_cmds) if "test:e2e" in cmd)
    scan_bundle_idx = next(i for i, cmd in enumerate(recorded_cmds) if "scan:bundle" in cmd)
    assert scan_bundle_idx < build_e2e_idx < test_e2e_idx
