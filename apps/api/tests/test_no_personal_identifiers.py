"""
Repository Personal Identifier Scanner & Dev Identities Environment Guard Tests (P3-07).

Scans apps/api/, scripts/, docs/, AGENTS.md, CLAUDE.md, and .env.example with ZERO allowlist entries.
Explicitly excludes apps/web/ and packages/contracts/ (deferred to Sprint 5 P2-30).
"""

import os
import re
from pathlib import Path

import pytest

from app.core.config import settings
from app.core.dev_identities import (
    DEFAULT_OWNER_EMAIL,
    enforce_seed_email_env_guard,
    get_owner_email,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# Build forbidden patterns dynamically so this file never triggers itself or repo greps.
_FORBIDDEN_GMAIL_DOMAIN = "@" + "gmail.com"
_FORBIDDEN_TEST_PREFIX = "agentic.hr." + "test.ubaid"
_FORBIDDEN_RE = re.compile(
    re.escape(_FORBIDDEN_GMAIL_DOMAIN) + "|" + re.escape(_FORBIDDEN_TEST_PREFIX),
    re.IGNORECASE,
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        ".local_storage",
        "node_modules",
        ".git",
    }
)
_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".docx",
        ".xlsx",
        ".xls",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".pyc",
        ".pyo",
        ".whl",
        ".zip",
        ".tar",
        ".gz",
        ".bin",
        ".db",
        ".sqlite",
    }
)


def scan_text_for_personal_identifiers(rel_path: str, content: str) -> list[str]:
    """Scans text line-by-line for personal Gmail or test-account identifier leaks."""
    hits: list[str] = []
    for lineno, line in enumerate(content.splitlines(), start=1):
        match = _FORBIDDEN_RE.search(line)
        if match:
            hits.append(f"{rel_path}:{lineno}: matched '{match.group(0)}'")
    return hits


def _iter_scan_targets() -> list[Path]:
    """
    Collects all text files under apps/api/, scripts/, docs/, AGENTS.md, CLAUDE.md, and .env.example.
    Excludes apps/web/ and packages/contracts/ (Sprint 5 P2-30 handoff).
    """
    targets: list[Path] = []
    for single in ("AGENTS.md", "CLAUDE.md", ".env.example"):
        p = REPO_ROOT / single
        assert p.exists(), f"Missing expected repository file: {p}"
        targets.append(p)

    for folder_name in ("apps/api", "scripts", "docs"):
        root_dir = REPO_ROOT / folder_name
        assert root_dir.exists(), f"Missing expected directory: {root_dir}"
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
            for fname in sorted(filenames):
                file_path = Path(dirpath) / fname
                if file_path.suffix.lower() in _BINARY_EXTENSIONS:
                    continue
                targets.append(file_path)
    return targets


def test_no_personal_identifiers_in_backend_scripts_and_docs() -> None:
    """Zero-allowlist scan ensuring zero personal Gmail / test identifiers remain outside apps/web."""
    targets = _iter_scan_targets()
    assert len(targets) > 50

    violations: list[str] = []
    for file_path in targets:
        rel = file_path.relative_to(REPO_ROOT).as_posix()
        text = file_path.read_text(encoding="utf-8")
        violations.extend(scan_text_for_personal_identifiers(rel, text))

    assert not violations, "Personal identifier violations found:\n" + "\n".join(violations)


def test_scanner_negative_self_test_catches_planted_identifiers() -> None:
    """Proves the scanner catches planted personal Gmail and test-account literals."""
    planted_gmail = "contact=alice" + "@" + "GMAIL.COM"
    hits_gmail = scan_text_for_personal_identifiers("synthetic/sample.py", planted_gmail)
    assert len(hits_gmail) == 1

    planted_prefix = "email='agentic.hr." + "test.ubaid.owner'"
    hits_prefix = scan_text_for_personal_identifiers("synthetic/sample.md", planted_prefix)
    assert len(hits_prefix) == 1


def test_dev_identities_guard_and_clean_non_prod_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies dev_identities:
    1. Defaults to RFC 2606 .example domains in non-production.
    2. Allows clean guard evaluation in staging/production when SEED_*_EMAIL vars are unset.
    3. Raises RuntimeError immediately when any SEED_*_EMAIL override is set in staging/production.
    """
    monkeypatch.delenv("SEED_OWNER_EMAIL", raising=False)
    assert get_owner_email() == DEFAULT_OWNER_EMAIL
    assert get_owner_email().endswith(".example")

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    enforce_seed_email_env_guard()  # Must NOT crash when unset

    monkeypatch.setenv("SEED_OWNER_EMAIL", "custom-owner@acme-tech.example")
    with pytest.raises(RuntimeError, match="SEED_\\*_EMAIL overrides are strictly forbidden"):
        enforce_seed_email_env_guard()
    with pytest.raises(RuntimeError, match="SEED_\\*_EMAIL overrides are strictly forbidden"):
        get_owner_email()
