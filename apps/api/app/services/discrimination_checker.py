"""
Deterministic Discrimination-Wording Detector for Stage 8 Recruitment (ADR 019).

Pure, side-effect-free compliance scanner inspecting job descriptions and AI-generated
posting copy across the 4 mandatory protected categories:
- age
- gender
- religion
- marital_status

Uses bounded Equal Employment Opportunity (EEO) non-discrimination clause stripping so
standard EEO footers do not trigger false positives while adjacent discriminatory text
is still detected. Neutral academic/technical phrases (e.g., "bachelor's degree",
"age-old", "manage") never match due to strict word boundaries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

DiscriminationCategory = Literal["age", "gender", "religion", "marital_status"]
DiscriminationSeverity = Literal["warning", "high"]


class DiscriminationWarning(BaseModel):
    """Structured compliance warning emitted for potentially discriminatory job wording."""

    model_config = ConfigDict(extra="forbid")

    category: DiscriminationCategory
    field: str
    matched_phrase: str
    severity: DiscriminationSeverity
    suggestion: str


@dataclass(frozen=True)
class _DiscriminationRule:
    category: DiscriminationCategory
    pattern: re.Pattern[str]
    severity: DiscriminationSeverity
    suggestion: str


# Bounded EEO non-discrimination clause stripper: stops at clause/sentence boundaries
# (., !, ?, newline, ;) so discriminatory phrases placed after an EEO disclaimer remain visible.
_EEO_CLAUSE_RE = re.compile(
    r"(?:"
    r"equal\s+(?:employment\s+)?opportunity(?:\s+employer)?"
    r"|does\s+not\s+discriminate"
    r"|do\s+not\s+discriminate"
    r"|non[-\s]?discrimination(?:\s+policy)?"
    r"|without\s+regard\s+to"
    r"|regardless\s+of"
    r"|irrespective\s+of"
    r")[^.!?\n;]*?"
    r"(?:age|gender|sex|religion|sect|marital\s+status)"
    r"(?:[\s,;/]+(?:or|and|nor)?[\s,;/]*(?:"
    r"race|color|colour|creed|ethnicity|national\s+origin|disability|"
    r"veteran\s+status|sexual\s+orientation|gender\s+identity|"
    r"age|gender|sex|religion|sect|marital\s+status"
    r"))*",
    re.IGNORECASE,
)

_NON_AGE_UNITS = (
    r"(?!\s*(?:%|percent|ms|msecs?|millis?|mins?|minutes?|secs?|seconds?|"
    r"hrs?|hours?|days?|weeks?|months?|mb|gb|kb|tb|px|words?|chars?|characters?|"
    r"requests?|req|users?|items?|rows?|lines?|pages?|points?|steps?|years?\s+of\s+experience))"
)

_RULES: tuple[_DiscriminationRule, ...] = (
    # ---- Age ----
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bage\s*:?\s*\d{2}\s*(?:[-–—]|to)\s*\d{2}\b", re.IGNORECASE),
        severity="high",
        suggestion=(
            "Remove explicit age brackets; describe the required experience level or competencies."
        ),
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(
            rf"\b(?:under|below)\s+(?:the\s+age\s+of\s+)?(?:1[89]|[2-6]\d)\b{_NON_AGE_UNITS}",
            re.IGNORECASE,
        ),
        severity="high",
        suggestion=(
            "Remove upper age limits; state objective role requirements and years of experience."
        ),
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bmax(?:imum)?\s+age\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove maximum age restrictions and evaluate candidates on job-related skills.",
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bmin(?:imum)?\s+age\b", re.IGNORECASE),
        severity="warning",
        suggestion=(
            "Avoid minimum age phrasing unless required by statute; focus on role qualifications."
        ),
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\byoung\s+(?:and\s+|&\s+)?energetic\b", re.IGNORECASE),
        severity="warning",
        suggestion="Replace with neutral wording such as 'motivated and collaborative'.",
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bfresh\s+young\b", re.IGNORECASE),
        severity="warning",
        suggestion="Replace with 'entry-level candidate' or 'recent graduate' without age cues.",
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\brecent\s+graduates?\s+under\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove the age threshold and keep focus on graduation or skill readiness.",
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bnot\s+older\s+than\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove age-ceiling wording and state objective physical or technical needs.",
    ),
    _DiscriminationRule(
        category="age",
        pattern=re.compile(r"\bage\s+limit\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove age limits from job postings unless strictly mandated by law.",
    ),
    # ---- Gender ----
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bmales?\s+only\b|\bonly\s+males?\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove gender exclusivity and welcome all qualified applicants.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bfemales?\s+only\b|\bonly\s+females?\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove gender exclusivity and welcome all qualified applicants.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bmales?\s+preferred\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove gender preference; evaluate candidates solely on job-related criteria.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bfemales?\s+preferred\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove gender preference; evaluate candidates solely on job-related criteria.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bgentleman\s+required\b|\bgentlemen\s+required\b", re.IGNORECASE),
        severity="high",
        suggestion="Replace with gender-neutral phrasing such as 'qualified candidate required'.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\b(?:lady|female|male)\s+receptionist\b", re.IGNORECASE),
        severity="high",
        suggestion="Use the gender-neutral job title 'Receptionist' or 'Front Desk Associate'.",
    ),
    _DiscriminationRule(
        category="gender",
        pattern=re.compile(r"\bmust\s+be\s+(?:a\s+)?(?:male|female)\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove mandatory gender requirements and state bona fide job duties instead.",
    ),
    # ---- Religion ----
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bmuslims?\s+only\b|\bonly\s+muslims?\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious exclusivity so hiring stays fair and merit-based.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bmuslims?\s+preferred\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious preference; assess candidates strictly on qualifications.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bchristians?\s+only\b|\bonly\s+christians?\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious exclusivity so hiring stays fair and merit-based.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bchristians?\s+preferred\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious preference; assess candidates strictly on qualifications.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bnon[-\s]?muslims?\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove references to candidate religion or religious exclusions.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bsect\b", re.IGNORECASE),
        severity="warning",
        suggestion="Remove sectarian references and focus strictly on role responsibilities.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\breligion\s+required\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious requirements from job specifications.",
    ),
    _DiscriminationRule(
        category="religion",
        pattern=re.compile(r"\bislamic\s+background\s+required\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove religious background requirements unless strictly required by the role.",
    ),
    # ---- Marital Status ----
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bunmarried\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove marital status restrictions; hiring must be independent of family status.",
    ),
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bsingle\s+(?:female|male)\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove combined gender and marital status requirements.",
    ),
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bmarried\s+only\b|\bonly\s+married\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove marital status exclusivity and focus on schedule/travel requirements.",
    ),
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bmarital\s+status\b", re.IGNORECASE),
        severity="warning",
        suggestion="Avoid requesting or conditioning employment on marital status.",
    ),
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bbachelor\s+status\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove 'bachelor status'; state actual shift, relocation, or travel needs.",
    ),
    _DiscriminationRule(
        category="marital_status",
        pattern=re.compile(r"\bmust\s+be\s+(?:single|unmarried|married)\b", re.IGNORECASE),
        severity="high",
        suggestion="Remove mandatory marital status wording and describe objective role demands.",
    ),
)


def _strip_eeo_clauses(text: str) -> str:
    """Replaces bounded EEO non-discrimination clauses with whitespace to avoid false hits."""
    return _EEO_CLAUSE_RE.sub(" ", text)


def detect_discrimination_wording(
    fields: dict[str, str | None],
) -> list[DiscriminationWarning]:
    """
    Scans named text fields for potentially discriminatory wording across
    age, gender, religion, and marital_status.

    Returns deduplicated warnings sorted deterministically by
    `(field, category, matched_phrase.lower())`.
    """
    seen: set[tuple[str, DiscriminationCategory, str]] = set()
    warnings: list[DiscriminationWarning] = []

    for field_name, raw_value in fields.items():
        if not raw_value:
            continue
        cleaned = _strip_eeo_clauses(raw_value)
        for rule in _RULES:
            for match in rule.pattern.finditer(cleaned):
                matched_text = re.sub(r"\s+", " ", match.group(0)).strip()
                dedupe_key = (field_name, rule.category, matched_text.lower())
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                warnings.append(
                    DiscriminationWarning(
                        category=rule.category,
                        field=field_name,
                        matched_phrase=matched_text,
                        severity=rule.severity,
                        suggestion=rule.suggestion,
                    )
                )

    warnings.sort(key=lambda w: (w.field, w.category, w.matched_phrase.lower()))
    return warnings
