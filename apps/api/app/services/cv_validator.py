"""
Deterministic Stage 8 DocuVerify Code Validators & Quick-Match Scorer (ADR 019).

Rule 3 ("LLM proposes, code decides"):
- Pakistani & international phone normalization to strict E.164.
- RFC-safe email normalization via `app.core.email_validation.normalize_single_email`.
- Employment date sanity checks & overlapping interval merging for experience years.
- Recursive CNIC / sensitive-ID stripping prior to DB persistence.
- Prompt-injection-immune deterministic `quick_match_score` (`0.00..100.00`).
- Deterministic `NEEDS_REVIEW` gating.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core.email_validation import normalize_single_email
from app.services.text_normalizer import to_ascii_digits

_CNIC_HYPHENATED_RE = re.compile(r"\b\d{5}-\d{7}-\d\b")
_CNIC_LABELED_RE = re.compile(r"(?i)(?:cnic|nic|national\s+id(?:\s+number)?)[\s:#\-]*\b\d{13}\b")
_CNIC_STANDALONE_PK_RE = re.compile(r"(?<!\d)[1-8]\d{12}(?!\d)")

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
_PK_MOBILE_LOCAL_RE = re.compile(r"^0(3\d{9})$")
_PK_LANDLINE_LOCAL_RE = re.compile(r"^0([24-9]\d{8,9})$")

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_YM_RE = re.compile(r"^(\d{4})[-/](\d{1,2})(?:[-/]\d{1,2})?$")
_MY_WORD_RE = re.compile(r"^([A-Za-z]{3,9})\s+(\d{4})$")
_YEAR_ONLY_RE = re.compile(r"^(\d{4})$")
_PRESENT_TOKENS: frozenset[str] = frozenset({"present", "current", "now", "ongoing", "today"})


def strip_cnic_and_pii_hygiene(value: Any) -> Any:
    """Recursively strips Pakistani CNIC patterns from strings, lists, and dicts."""
    if isinstance(value, str):
        cleaned = _CNIC_HYPHENATED_RE.sub("", value)
        cleaned = _CNIC_LABELED_RE.sub("", cleaned)
        cleaned = _CNIC_STANDALONE_PK_RE.sub("", cleaned)
        return re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    if isinstance(value, list):
        return [strip_cnic_and_pii_hygiene(item) for item in value]
    if isinstance(value, dict):
        return {k: strip_cnic_and_pii_hygiene(v) for k, v in value.items()}
    return value


def normalize_pk_phone(raw: str | None) -> tuple[str | None, list[str]]:
    """
    Normalizes Pakistani mobile/landline formats (`0300-1234567`, `0300 1234567`,
    `923001234567`, `00923001234567`, `+92 300 1234567`) to strict E.164 (`+923001234567`).
    Preserves valid non-PK E.164 numbers (`+1...`, `+44...`).
    """
    if raw is None:
        return None, []
    text = to_ascii_digits(str(raw)).strip()
    if not text:
        return None, []

    compact = _PHONE_CLEAN_RE.sub("", text)
    if compact.startswith("00"):
        compact = "+" + compact[2:]

    if compact.startswith("+"):
        digits = compact[1:]
        if digits.startswith("920") and len(digits) == 13:
            compact = "+92" + digits[3:]
        if _E164_RE.fullmatch(compact):
            if compact.startswith("+923") and len(compact) != 13:
                return None, ["invalid_phone"]
            return compact, []
        return None, ["invalid_phone"]

    if compact.startswith("92") and len(compact) == 12 and compact[2] == "3":
        return f"+{compact}", []
    if compact.startswith("92") and 11 <= len(compact) <= 12 and compact[2] != "0":
        return f"+{compact}", []
    if compact.startswith("9203") and len(compact) == 13:
        return f"+92{compact[3:]}", []

    mob_match = _PK_MOBILE_LOCAL_RE.fullmatch(compact)
    if mob_match:
        return f"+92{mob_match.group(1)}", []

    land_match = _PK_LANDLINE_LOCAL_RE.fullmatch(compact)
    if land_match:
        return f"+92{land_match.group(1)}", []

    return None, ["invalid_phone"]


def normalize_candidate_email(raw: str | None) -> tuple[str | None, str | None, list[str]]:
    """
    Validates and normalizes a candidate email address via `normalize_single_email`.
    Returns `(email, email_normalized, validation_flags)`.
    """
    if raw is None:
        return None, None, ["missing_email"]
    cleaned = str(raw).strip()
    if not cleaned:
        return None, None, ["missing_email"]
    try:
        normalized = normalize_single_email(cleaned, field_name="candidate_email")
        return normalized, normalized.lower(), []
    except (TypeError, ValueError):
        return None, None, ["invalid_email"]


def _parse_month_index(
    raw_date: str | None,
    *,
    is_end: bool,
    reference_date: date,
) -> int | None:
    if raw_date is None:
        return None
    cleaned = to_ascii_digits(str(raw_date)).strip().lower()
    if not cleaned:
        return None
    if cleaned in _PRESENT_TOKENS:
        return reference_date.year * 12 + (reference_date.month - 1)

    max_year = reference_date.year + 1

    ym = _YM_RE.fullmatch(cleaned)
    if ym:
        year, month = int(ym.group(1)), int(ym.group(2))
        if 1970 <= year <= max_year and 1 <= month <= 12:
            return year * 12 + (month - 1)
        return None

    mw = _MY_WORD_RE.fullmatch(cleaned)
    if mw:
        month_opt = _MONTH_NAMES.get(mw.group(1))
        year = int(mw.group(2))
        if month_opt is not None and 1970 <= year <= max_year:
            return year * 12 + (month_opt - 1)
        return None

    yr = _YEAR_ONLY_RE.fullmatch(cleaned)
    if yr:
        year = int(yr.group(1))
        if 1970 <= year <= max_year:
            return year * 12 + (11 if is_end else 0)
        return None

    return None


def validate_and_compute_experience_years(
    items: list[dict[str, Any]],
    *,
    reference_date: date | None = None,
) -> tuple[list[dict[str, Any]], Decimal, list[str]]:
    """
    Validates employment date ranges, caps current roles to `reference_date`,
    and merges overlapping `[start_month, end_month]` intervals so concurrent jobs
    are never double-counted. Uses `end_month - start_month` elapsed months
    (minimum 1 month when a valid role starts and ends in the same month).
    """
    ref = reference_date or date.today()
    ref_idx = ref.year * 12 + (ref.month - 1)
    flags: list[str] = []
    intervals: list[tuple[int, int]] = []
    normalized_items: list[dict[str, Any]] = []

    for item in items:
        title = str(strip_cnic_and_pii_hygiene(item.get("title") or ""))[:200]
        company = str(strip_cnic_and_pii_hygiene(item.get("company") or ""))[:200]
        summary = str(strip_cnic_and_pii_hygiene(item.get("summary") or ""))[:2000]
        raw_start = item.get("start_date")
        raw_end = item.get("end_date")
        is_current = bool(item.get("is_current", False))

        start_idx = _parse_month_index(
            str(raw_start) if raw_start is not None else None,
            is_end=False,
            reference_date=ref,
        )
        if is_current or (raw_end is not None and str(raw_end).strip().lower() in _PRESENT_TOKENS):
            end_idx: int | None = ref_idx
            is_current = True
        else:
            end_idx = _parse_month_index(
                str(raw_end) if raw_end is not None else None,
                is_end=True,
                reference_date=ref,
            )

        if raw_start and start_idx is None:
            flags.append("invalid_experience_start_date")
        if raw_end and not is_current and end_idx is None:
            flags.append("invalid_experience_end_date")

        if start_idx is not None and end_idx is not None:
            end_idx = min(end_idx, ref_idx)
            if start_idx > ref_idx:
                flags.append("future_experience_start_date")
            elif end_idx < start_idx:
                flags.append("reversed_experience_dates")
                start_idx, end_idx = end_idx, start_idx
            else:
                intervals.append((start_idx, end_idx))

        normalized_items.append(
            {
                "title": title,
                "company": company,
                "start_date": str(raw_start).strip() if raw_start else None,
                "end_date": "present"
                if is_current
                else (str(raw_end).strip() if raw_end else None),
                "is_current": is_current,
                "summary": summary,
            }
        )

    if not intervals:
        return normalized_items, Decimal("0.0"), sorted(set(flags))

    intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[int, int]] = [intervals[0]]
    for start_m, end_m in intervals[1:]:
        prev_start, prev_end = merged[-1]
        if start_m <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end_m))
        else:
            merged.append((start_m, end_m))

    total_months = sum(max(1, end_m - start_m) for start_m, end_m in merged)
    years = (Decimal(total_months) / Decimal(12)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return normalized_items, years, sorted(set(flags))


def _normalize_skill_token(skill: str) -> str:
    return re.sub(r"\s+", " ", skill.strip().lower())


def compute_quick_match_score(
    *,
    candidate_skills: list[str],
    total_experience_years: Decimal | float | None,
    required_skills: list[str],
    min_experience_years: Decimal | float = 0,
    max_experience_years: Decimal | float | None = None,
) -> Decimal:
    """
    Pure deterministic quick-match score in `[0.00, 100.00]`:
    - When `required_skills` is non-empty: 70% normalized skill overlap + 30% experience fit.
    - When `required_skills` is empty: 100% experience fit.
    Strictly immune to prompt-injection text inside CV prose.
    """
    exp_val = float(total_experience_years) if total_experience_years is not None else 0.0
    min_exp = max(0.0, float(min_experience_years or 0.0))
    max_exp = float(max_experience_years) if max_experience_years is not None else None

    if min_exp <= 0.0 and max_exp is None:
        exp_fit = 1.0
    elif exp_val < min_exp:
        exp_fit = max(0.0, min(1.0, exp_val / min_exp))
    elif max_exp is not None and exp_val > max_exp:
        over = exp_val - max_exp
        exp_fit = max(0.5, 1.0 - (over * 0.05))
    else:
        exp_fit = 1.0

    req_norm = {_normalize_skill_token(s) for s in required_skills if str(s).strip()}
    if not req_norm:
        raw_score = exp_fit * 100.0
    else:
        cand_norm = {_normalize_skill_token(s) for s in candidate_skills if str(s).strip()}
        matched = len(req_norm & cand_norm)
        skill_fit = matched / float(len(req_norm))
        raw_score = (0.70 * skill_fit + 0.30 * exp_fit) * 100.0

    clamped = max(0.0, min(100.0, raw_score))
    return Decimal(str(clamped)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def needs_human_review_check(
    *,
    full_name: str | None,
    email_normalized: str | None,
    phone_e164: str | None,
    field_confidence: dict[str, float],
    extraction_degraded: bool = False,
) -> tuple[bool, list[str]]:
    """
    Deterministically flags parsed CVs that require HR review (`NEEDS_REVIEW`):
    - Missing/placeholder candidate name
    - Missing/invalid email address
    - Extraction fell back to degraded salvage after LLM repair retry
    - Critical field confidence (`full_name` or `email`) below `0.5`
    """
    reasons: list[str] = []
    name_clean = (full_name or "").strip().lower()
    if not name_clean or name_clean in ("unknown", "unknown candidate", "n/a", "none"):
        reasons.append("missing_full_name")
    if not email_normalized:
        reasons.append("missing_email")
    if not email_normalized and not phone_e164:
        reasons.append("missing_all_contact_info")
    if extraction_degraded:
        reasons.append("extraction_degraded")

    for critical_field in ("full_name", "email"):
        conf = field_confidence.get(critical_field)
        if conf is not None and float(conf) < 0.5:
            reasons.append(f"low_confidence_{critical_field}")

    deduped = list(dict.fromkeys(reasons))
    return bool(deduped), deduped
