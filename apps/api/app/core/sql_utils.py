"""Shared SQL helper utilities."""

from __future__ import annotations


def escape_like(term: str, escape: str = "\\") -> str:
    """
    Escapes the escape character itself plus SQL LIKE/ILIKE wildcard characters
    (`%` and `_`) for safe literal substring matching with `ESCAPE '<escape>'`.
    """
    if len(escape) != 1:
        raise ValueError("escape character must be a single character.")
    return (
        term.replace(escape, escape + escape).replace("%", escape + "%").replace("_", escape + "_")
    )
