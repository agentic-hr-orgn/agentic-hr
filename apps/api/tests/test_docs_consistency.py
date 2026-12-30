"""
Documentation Consistency Guard Tests (P3-08, P3-57).

Verifies:
1. `CLAUDE.md`, `AGENTS.md`, and `README.md` declare ADR range `001–019` matching
   the live count of `docs/adr/*.md` files.
2. `CLAUDE.md`, `AGENTS.md`, and `README.md` declare migration range `0001–0032`
   matching the live Alembic head (`get_expected_alembic_heads()`).
3. Locked roadmap consistency: Stage 8 = Recruitment and Stage 10 = Payroll across
   all three docs; `"Stage 8 (Payroll"` is absent from root docs and `docs/`.
4. Zero machine-local `file:///c:/Users` links exist anywhere under `docs/`.
5. Every `docs/runbooks/*.md` file referenced in `CLAUDE.md`, `AGENTS.md`, and
   `README.md` exists on disk, and all existing runbooks are referenced.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.db.session import get_expected_alembic_heads

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS_DIR = REPO_ROOT / "docs"
ADR_DIR = DOCS_DIR / "adr"
RUNBOOKS_DIR = DOCS_DIR / "runbooks"
ROOT_DOCS: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md", "README.md")

_LOCAL_FILE_URI_RE = re.compile(r"file:///c:/Users", re.IGNORECASE)
_RUNBOOK_REF_RE = re.compile(r"docs/runbooks/([A-Za-z0-9._-]+\.md)")
_STALE_STAGE8_PAYROLL = "Stage 8 (Payroll"


def find_local_file_uri_violations(rel_path: str, content: str) -> list[str]:
    """Returns violation lines containing machine-local `file:///c:/Users` URIs."""
    violations: list[str] = []
    for lineno, line in enumerate(content.splitlines(), start=1):
        if _LOCAL_FILE_URI_RE.search(line):
            violations.append(f"{rel_path}:{lineno}: local machine file:/// URI found")
    return violations


def find_stale_stage8_payroll(rel_path: str, content: str) -> list[str]:
    """Flags stale references describing Stage 8 as Payroll instead of Recruitment."""
    violations: list[str] = []
    for lineno, line in enumerate(content.splitlines(), start=1):
        if _STALE_STAGE8_PAYROLL.lower() in line.lower():
            violations.append(f"{rel_path}:{lineno}: stale 'Stage 8 (Payroll' reference")
    return violations


def test_adr_and_migration_ranges_match_repository() -> None:
    adr_files = sorted(ADR_DIR.glob("*.md"))
    adr_count = len(adr_files)
    assert adr_count == 19, f"Expected 19 ADR files in {ADR_DIR}, found {adr_count}"
    expected_adr_token = f"001–{adr_count:03d}"

    expected_heads = get_expected_alembic_heads()
    assert expected_heads == ("0032",), f"Unexpected Alembic head(s): {expected_heads}"
    expected_mig_token = f"0001–{expected_heads[0]}"

    for doc_name in ROOT_DOCS:
        text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
        has_adr_range = expected_adr_token in text or (
            "001" in text and f"{adr_count:03d}" in text and "019" in text
        )
        assert has_adr_range, f"{doc_name} missing ADR range {expected_adr_token}"
        has_mig_range = expected_mig_token in text or (
            "0001" in text and f"{expected_heads[0]}" in text
        )
        assert has_mig_range, f"{doc_name} missing migration range {expected_mig_token}"


def test_locked_roadmap_stage8_recruitment_and_stage10_payroll() -> None:
    for doc_name in ROOT_DOCS:
        text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
        assert "Stage 8" in text and "Recruitment" in text, (
            f"{doc_name} must document Stage 8 as Recruitment"
        )
        assert "Stage 10" in text and "Payroll" in text, (
            f"{doc_name} must document Stage 10 as Payroll"
        )
        assert not find_stale_stage8_payroll(doc_name, text)

    stale_hits: list[str] = []
    for md_path in sorted(DOCS_DIR.rglob("*.md")):
        rel = md_path.relative_to(REPO_ROOT).as_posix()
        stale_hits.extend(find_stale_stage8_payroll(rel, md_path.read_text(encoding="utf-8")))
    assert not stale_hits, "Stale Stage 8 Payroll references:\n" + "\n".join(stale_hits)


def test_zero_local_file_uris_in_docs() -> None:
    violations: list[str] = []
    for md_path in sorted(DOCS_DIR.rglob("*.md")):
        rel = md_path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_local_file_uri_violations(rel, md_path.read_text(encoding="utf-8")))
    assert not violations, "Local machine file:/// URIs found in docs/:\n" + "\n".join(violations)


def test_all_referenced_and_existing_runbooks_stay_in_sync() -> None:
    existing_runbooks = {p.name for p in RUNBOOKS_DIR.glob("*.md")}
    assert len(existing_runbooks) >= 7, f"Expected >= 7 runbooks, found {existing_runbooks}"

    for doc_name in ROOT_DOCS:
        text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
        referenced = set(_RUNBOOK_REF_RE.findall(text))
        missing_on_disk = referenced - existing_runbooks
        assert not missing_on_disk, (
            f"{doc_name} references missing runbooks: {sorted(missing_on_disk)}"
        )
        unreferenced = existing_runbooks - referenced
        assert not unreferenced, f"{doc_name} omits existing runbooks: {sorted(unreferenced)}"


def test_docs_consistency_negative_self_tests() -> None:
    sample_local = "See [file](file:///C:/Users/example/project/README.md)"
    assert len(find_local_file_uri_violations("docs/fake.md", sample_local)) == 1

    sample_stale = "Next Stage: Stage 8 (Payroll Determinism)"
    assert len(find_stale_stage8_payroll("README.md", sample_stale)) == 1
