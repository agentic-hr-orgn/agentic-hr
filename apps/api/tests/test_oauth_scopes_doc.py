"""
OAuth Scopes Documentation Parity Guard Tests (P3-08).

Verifies `docs/oauth-scopes.md` allowed and prohibited Google Workspace scopes
match `ALLOWED_GOOGLE_SCOPES_MAP` and `PROHIBITED_SCOPES` in
`apps/api/app/services/connector_service.py`.
"""

from __future__ import annotations

from pathlib import Path

from app.services.connector_service import ALLOWED_GOOGLE_SCOPES_MAP, PROHIBITED_SCOPES

REPO_ROOT = Path(__file__).resolve().parents[3]
OAUTH_DOC_PATH = REPO_ROOT / "docs" / "oauth-scopes.md"


def _parse_oauth_table_scopes(markdown: str) -> set[str]:
    """Extracts short Google OAuth scope names from the Markdown permission table."""
    allowed: set[str] = set()
    for line in markdown.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or stripped.startswith("|---"):
            continue
        cols = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cols) < 2 or cols[0].lower() == "service":
            continue
        scope_cell = cols[1]
        for token in scope_cell.replace("(", " ").replace(")", " ").split():
            if "." in token and not token.startswith("http"):
                allowed.add(token.strip("`.,"))
    return allowed


def test_oauth_scopes_doc_matches_connector_service_constants() -> None:
    content = OAUTH_DOC_PATH.read_text(encoding="utf-8")
    doc_allowed = _parse_oauth_table_scopes(content)

    code_allowed_short = {
        scope for scope in ALLOWED_GOOGLE_SCOPES_MAP if not scope.startswith("https://")
    }
    code_prohibited_short = {
        scope for scope in PROHIBITED_SCOPES if not scope.startswith("https://")
    }

    assert doc_allowed == code_allowed_short, (
        f"Mismatch between docs/oauth-scopes.md table ({sorted(doc_allowed)}) "
        f"and ALLOWED_GOOGLE_SCOPES_MAP ({sorted(code_allowed_short)})"
    )

    # No prohibited scope may appear in the allowed permission table
    assert doc_allowed.isdisjoint(code_prohibited_short)

    # Key prohibited Gmail inbox-read scopes must remain explicitly documented
    for required_prohibited in ("gmail.readonly", "gmail.modify"):
        assert required_prohibited in code_prohibited_short
        assert required_prohibited in content.lower()
        assert "not use" in content.lower() or "restricted" in content.lower()


def test_oauth_table_parser_rejects_prohibited_scope_leak() -> None:
    tampered = (
        "| Service | Permission / Scope | Purpose |\n"
        "|---|---|---|\n"
        "| Gmail | gmail.readonly | Bad scope |\n"
    )
    parsed = _parse_oauth_table_scopes(tampered)
    code_prohibited_short = {
        scope for scope in PROHIBITED_SCOPES if not scope.startswith("https://")
    }
    assert not parsed.isdisjoint(code_prohibited_short)
