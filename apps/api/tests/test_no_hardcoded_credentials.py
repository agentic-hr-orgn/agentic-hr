"""
Repository credential & secret literal scanner (P0-01).
Ensures zero hardcoded database passwords or legacy secret literals exist across
migrations, scripts, workflows, Docker Compose, Makefile, config, and tests.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

_PASSWORD_SQL_RE = re.compile(r"PASSWORD\s+'[^']+'", re.IGNORECASE)
_DB_URL_CREDS_RE = re.compile(r"://([^/\s:@'\"]+):([^@\s'\"]+)@")
_PG_PW_LITERAL_RE = re.compile(r"POSTGRES_PASSWORD\s*[:=]\s*postgres\b", re.IGNORECASE)
_LEGACY_ROLE_SECRETS: tuple[str, ...] = tuple(
    f"{role}_secret" for role in ("agentic_hr_app", "agentic_hr_migrator")
)

_ALLOWLISTED_CI_PG_LINE = "POSTGRES_PASSWORD: postgres"


def _is_placeholder_password(raw_pw: str) -> bool:
    return (raw_pw.startswith("${") and raw_pw.endswith("}")) or (
        raw_pw.startswith("<") and raw_pw.endswith(">")
    )


def scan_text_for_credentials(rel_path: str, content: str) -> list[str]:
    """Scans a file's text and returns human-readable violation descriptions."""
    violations: list[str] = []
    allowlisted_ci_hits = 0

    for lineno, line in enumerate(content.splitlines(), start=1):
        if _PASSWORD_SQL_RE.search(line):
            violations.append(f"{rel_path}:{lineno}: SQL literal password found")

        for match in _DB_URL_CREDS_RE.finditer(line):
            raw_pw = match.group(2)
            if not _is_placeholder_password(raw_pw):
                violations.append(f"{rel_path}:{lineno}: DB URL contains literal password")

        for legacy in _LEGACY_ROLE_SECRETS:
            if legacy in line:
                violations.append(f"{rel_path}:{lineno}: legacy role secret literal present")

        if _PG_PW_LITERAL_RE.search(line):
            if rel_path == ".github/workflows/ci.yml" and line.strip() == _ALLOWLISTED_CI_PG_LINE:
                allowlisted_ci_hits += 1
                if allowlisted_ci_hits > 1:
                    violations.append(
                        f"{rel_path}:{lineno}: duplicate allowlisted CI POSTGRES_PASSWORD line"
                    )
            else:
                violations.append(f"{rel_path}:{lineno}: literal POSTGRES_PASSWORD=postgres found")

    return violations


def _target_files() -> list[Path]:
    patterns = (
        "apps/api/alembic/versions/*.py",
        "scripts/*.sql",
        "scripts/*.ps1",
        "scripts/*.py",
        "apps/api/scripts/*.py",
        ".github/workflows/*.yml",
    )
    files: list[Path] = []
    for pattern in patterns:
        files.extend(sorted(REPO_ROOT.glob(pattern)))
    for fixed in (
        ".env.example",
        "docker-compose.yml",
        "Makefile",
        "apps/api/app/core/config.py",
        "apps/api/tests/test_database_rls.py",
    ):
        files.append(REPO_ROOT / fixed)
    return files


def test_no_hardcoded_credentials_in_repository() -> None:
    all_violations: list[str] = []
    scanned = _target_files()
    assert len(scanned) > 10

    for file_path in scanned:
        assert file_path.exists(), f"Expected target file missing: {file_path}"
        rel = file_path.relative_to(REPO_ROOT).as_posix()
        all_violations.extend(scan_text_for_credentials(rel, file_path.read_text(encoding="utf-8")))

    assert not all_violations, "Hardcoded credential violations:\n" + "\n".join(all_violations)


def test_scanner_negative_self_test_catches_planted_credentials() -> None:
    planted_sql = "ALTER ROLE agentic_hr_app WITH LOGIN " + "PASSWORD '" + "hunter2';"
    sql_hits = scan_text_for_credentials("synthetic/sql.sql", planted_sql)
    assert len(sql_hits) == 1
    assert "SQL literal password" in sql_hits[0]

    planted_url = "DATABASE_URL=postgresql+asyncpg://app:" + "plainsecret123" + "@db:5432/hr"
    url_hits = scan_text_for_credentials("synthetic/.env", planted_url)
    assert len(url_hits) == 1
    assert "literal password" in url_hits[0]
