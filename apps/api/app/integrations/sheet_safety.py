"""
Google Sheets formula-injection neutralization and lossless round-trip module (P1-07).
All GoogleSheetsService and FakeSheetsService writes enforce valueInputOption=RAW
and pass through sanitize_rows; reads pass through unsanitize_rows.
"""

import re
from typing import Any

FORMULA_TRIGGERS: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
_ESCAPE_NEXT: tuple[str, ...] = FORMULA_TRIGGERS + ("'",)
MAX_SHEET_CELL_CHARS: int = 5000

# Strip NUL and non-printable ASCII control chars while preserving \t, \r, \n.
_STRIP_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Strip leading whitespace EXCEPT \t and \r (which are themselves formula triggers).
_NON_TRIGGER_WS_RE = re.compile(r"^[^\S\t\r]+")


def _lstrip_non_trigger_ws(text: str) -> str:
    return _NON_TRIGGER_WS_RE.sub("", text)


def sanitize_cell(value: Any) -> Any:
    """
    Neutralizes formula-injection triggers in string cells by prepending a single `'`.
    Also escapes strings already starting with `'` followed by a trigger or `'` so
    `unsanitize_cell(sanitize_cell(x)) == x` holds losslessly for all clean strings <= 5000 chars.
    """
    if value is None or isinstance(value, bool | int | float):
        return value
    if not isinstance(value, str):
        return value

    cleaned = _STRIP_CONTROL_RE.sub("", value)[:MAX_SHEET_CELL_CHARS]
    if _lstrip_non_trigger_ws(cleaned).startswith(FORMULA_TRIGGERS):
        return f"'{cleaned}"
    if cleaned.startswith("'") and _lstrip_non_trigger_ws(cleaned[1:]).startswith(_ESCAPE_NEXT):
        return f"'{cleaned}"
    return cleaned


def unsanitize_cell(value: Any) -> Any:
    """
    Reverses `sanitize_cell` escaping for strings whose leading `'` guards a formula trigger
    or another `'`. Leaves ordinary apostrophe strings such as `'O'Brien` untouched.
    """
    if (
        isinstance(value, str)
        and value.startswith("'")
        and _lstrip_non_trigger_ws(value[1:]).startswith(_ESCAPE_NEXT)
    ):
        return value[1:]
    return value


def sanitize_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Applies `sanitize_cell` across a 2D list of Google Sheets rows."""
    return [[sanitize_cell(cell) for cell in row] for row in rows]


def unsanitize_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Applies `unsanitize_cell` across a 2D list of Google Sheets rows."""
    return [[unsanitize_cell(cell) for cell in row] for row in rows]
