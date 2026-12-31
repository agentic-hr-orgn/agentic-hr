"""
Deterministic Fake Model Provider & Bilingual Concept Embedder for Agentic HR Core.
Complies with ADR 003, ADR 006, ADR 007, ADR 008, and Stage 2/Stage 5 specifications.

Provides 100% offline, deterministic model execution for testing and local CI:
- Synthesizes valid Pydantic model payloads dynamically.
- Supports fault injection (simulated rate limits, timeouts, permanent errors, repair flows).
- Generates deterministic L2-normalized 768-dim bilingual (Urdu <-> English) embeddings combining
  an HR domain synonym/concept lexicon with signed character/word n-gram random projections.
- Accurately tracks token usage without external network calls or API keys.
- Accurately represents unpriced/offline model cost as None (null).
"""

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal, get_args, get_origin

from pydantic import BaseModel

from app.services.text_normalizer import normalize_for_search


class FakeRateLimitError(Exception):
    """Simulated upstream rate limit error (HTTP 429)."""


class FakePermanentError(Exception):
    """Simulated upstream non-retryable permanent error (HTTP 400/401/403/404)."""


def l2_normalize(vector: Sequence[float]) -> list[float]:
    """
    L2-normalizes a numeric vector to unit norm (||v||_2 == 1.0).
    Mandatory for `gemini-embedding-001` MRL dimensions < 3072 (ADR 008).
    - Rejects empty vectors or vectors containing NaN/Inf with ValueError.
    - Safely handles all-zero vectors by returning `[0.0] * len(vector)` without ZeroDivisionError.
    """
    if not vector:
        raise ValueError("Cannot L2-normalize an empty vector.")

    vals = [float(x) for x in vector]
    for idx, val in enumerate(vals):
        if not math.isfinite(val):
            raise ValueError(f"Vector element at index {idx} is not finite: {val!r}")

    sq_sum = sum(v * v for v in vals)
    norm = math.sqrt(sq_sum)
    if norm <= 1e-12:
        return [0.0] * len(vals)

    return [v / norm for v in vals]


# Curated HR bilingual (English, Urdu script normalized, Roman Urdu) concept lexicon.
# Note: All Urdu phrases are passed through `normalize_for_search` at import time so
# Alef/Yeh variants match `normalize_for_search(input_text)` deterministically.
_RAW_BILINGUAL_HR_CONCEPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "leave_general",
        (
            "leave",
            "leaves",
            "pto",
            "time off",
            "vacation",
            "holiday",
            "holidays",
            "absence",
            "فصل",
            "چھٹی",
            "چھٹیاں",
            "رخصت",
            "تعطیل",
            "تعطیلات",
            "chutti",
            "chhutiyan",
            "rukhsat",
        ),
    ),
    (
        "annual_leave",
        (
            "annual",
            "annual leave",
            "yearly",
            "earned leave",
            "paid leave",
            "privilege leave",
            "carry forward",
            "20 days",
            "twenty days",
            "سالانہ",
            "سالانہ چھٹی",
            "بیس دن",
            "20 دن",
            "salana",
            "salana chutti",
        ),
    ),
    (
        "sick_medical_leave",
        (
            "sick",
            "sick leave",
            "illness",
            "medical certificate",
            "medical leave",
            "doctor",
            "بیماری",
            "طبی",
            "طبی چھٹی",
            "میڈیکل سرٹیفکیٹ",
            "علاج",
            "bimari",
            "tibbi",
        ),
    ),
    (
        "casual_emergency_leave",
        (
            "casual",
            "casual leave",
            "emergency",
            "urgent",
            "short notice",
            "ہنگامی",
            "اتفاقیہ",
            "ہنگامی چھٹی",
            "ضروری کام",
            "hangami",
            "ittefaqia",
        ),
    ),
    (
        "parental_maternity_leave",
        (
            "maternity",
            "paternity",
            "parental",
            "childbirth",
            "newborn",
            "bereavement",
            "سوگ",
            "زچگی",
            "والدین",
            "ولادت",
            "zachgi",
        ),
    ),
    (
        "attendance_hours",
        (
            "attendance",
            "working hours",
            "core hours",
            "punctuality",
            "shift",
            "late arrival",
            "grace period",
            "15-minute",
            "15 minutes",
            "check in",
            "roster",
            "حاضری",
            "اوقات کار",
            "دفتر کے اوقات",
            "دفتر",
            "منٹ",
            "رعایت",
            "پابندی وقت",
            "تاخیر",
            "hazri",
            "auqat",
            "waqt",
        ),
    ),
    (
        "remote_work_wfh",
        (
            "remote",
            "remote work",
            "work from home",
            "wfh",
            "hybrid",
            "telecommute",
            "home office",
            "days per week",
            "two days",
            "internet",
            "internet allowance",
            "ریموٹ",
            "ریموٹ ورک",
            "گھر سے کام",
            "ہفتے میں دو دن",
            "دو دن",
            "انٹرنیٹ",
            "انٹرنیٹ الاؤنس",
            "ہائبرڈ",
            "ghar se kaam",
        ),
    ),
    (
        "health_insurance_medical",
        (
            "health insurance",
            "insurance",
            "hospital",
            "hospitalization",
            "opd",
            "ipd",
            "clinic",
            "reimbursement",
            "coverage",
            "ہیلتھ انشورنس",
            "میڈیکل",
            "صحت",
            "بیمہ",
            "ہسپتال",
            "علاج معالجہ",
            "sehat",
            "bima",
        ),
    ),
    (
        "salary_payroll_compensation",
        (
            "salary",
            "payroll",
            "compensation",
            "wages",
            "payday",
            "bonus",
            "allowance",
            "stipend",
            "deduction",
            "tax",
            "تنخواہ",
            "مشاہرہ",
            "بونس",
            "الاؤنس",
            "معاوضہ",
            "کٹوتی",
            "tankhwah",
            "muawza",
        ),
    ),
    (
        "overtime_policy",
        (
            "overtime",
            "extra hours",
            "weekend work",
            "double rate",
            "compensatory off",
            "اوور ٹائم",
            "اضافی وقت",
            "اضافی گھنٹے",
            "izafi waqt",
        ),
    ),
    (
        "it_hardware_laptop",
        (
            "laptop",
            "hardware",
            "computer",
            "device",
            "equipment",
            "asset",
            "charger",
            "monitor",
            "لیپ ٹاپ",
            "کمپیوٹر",
            "آلات",
            "ڈیوائس",
        ),
    ),
    (
        "it_security_password",
        (
            "password",
            "passwords",
            "mfa",
            "2fa",
            "two factor",
            "authentication",
            "cybersecurity",
            "phishing",
            "vpn",
            "encryption",
            "bitlocker",
            "filevault",
            "full-disk",
            "screen lock",
            "rotate",
            "rotation",
            "credentials",
            "پاس ورڈ",
            "سیکیورٹی",
            "حفاظت",
            "تصدیق",
        ),
    ),
    (
        "code_of_conduct_ethics",
        (
            "code of conduct",
            "conduct",
            "ethics",
            "integrity",
            "discipline",
            "dress code",
            "conflict of interest",
            "professionalism",
            "ضابطہ اخلاق",
            "اخلاقیات",
            "نظم و ضبط",
            "رویے",
            "zabta akhlaq",
        ),
    ),
    (
        "anti_harassment_safety",
        (
            "harassment",
            "anti harassment",
            "discrimination",
            "bullying",
            "grievance",
            "complaint",
            "inquiry committee",
            "ہراسانی",
            "شکایت",
            "تدارک",
            "تحفظ",
            "امتیازی سلوک",
            "harasani",
            "shikayat",
        ),
    ),
    (
        "resignation_termination_exit",
        (
            "resignation",
            "notice period",
            "termination",
            "offboarding",
            "exit interview",
            "final settlement",
            "clearance",
            "استعفی",
            "نوٹس پیریڈ",
            "برطرفی",
            "خاتمہ ملازمت",
            "حتمی حساب",
            "istefa",
        ),
    ),
    (
        "probation_confirmation",
        (
            "probation",
            "probationary",
            "confirmation",
            "trial period",
            "3 months",
            "ninety days",
            "آزمائشی مدت",
            "مستقل ملازمت",
            "تین ماہ",
            "azmaishi muddat",
        ),
    ),
    (
        "approval_governance",
        (
            "approval",
            "approve",
            "manager",
            "hr head",
            "supervisor",
            "department head",
            "authorization",
            "منظوری",
            "مینیجر",
            "سربراہ",
            "اجازت",
            "manzoori",
            "ijazat",
        ),
    ),
    (
        "travel_expense_reimbursement",
        (
            "travel",
            "business trip",
            "per diem",
            "hotel",
            "flight",
            "mileage",
            "receipt",
            "سفر",
            "سفری اخراجات",
            "رسید",
            "safar",
            "akhrajat",
        ),
    ),
)

_NORMALIZED_BILINGUAL_CONCEPTS: list[tuple[str, tuple[str, ...]]] = [
    (
        concept_name,
        tuple(dict.fromkeys(norm_kw for kw in keywords if (norm_kw := normalize_for_search(kw)))),
    )
    for concept_name, keywords in _RAW_BILINGUAL_HR_CONCEPTS
]


def compute_bilingual_fake_embedding(text: str, *, dim: int = 768) -> list[float]:
    """
    Deterministic, zero-network bilingual (Urdu <-> English) embedding generator:
    1. Normalizes input text via `normalize_for_search()` (Prompt 2).
    2. Projects matched HR bilingual concepts into dedicated orthogonal bands (`dims 0..min(143, dim)`)
       so cross-language queries and policy chunks share dominant semantic coordinates.
    3. Projects word tokens and character 3/4-grams via signed SHA-256 random projections into
       the remaining dimensions (`144..dim-1` or `0..dim-1` for small dims) for lexical precision.
    4. Applies mandatory L2 normalization (falling back to `[1.0, 0.0, ...]` on empty text).
    """
    if dim <= 0:
        raise ValueError(f"Embedding dimension must be positive, got {dim}.")

    norm_text = normalize_for_search(text or "")
    vec = [0.0] * dim

    if not norm_text:
        vec[0] = 1.0
        return vec

    tokens = norm_text.split()
    token_set = set(tokens)
    padded_text = f" {norm_text} "

    # 1. Bilingual Concept Band (4 orthogonal slots per concept)
    concept_band_limit = min(dim, len(_NORMALIZED_BILINGUAL_CONCEPTS) * 4)
    for c_idx, (_concept_name, phrases) in enumerate(_NORMALIZED_BILINGUAL_CONCEPTS):
        base_slot = (c_idx * 4) % dim
        hit_weight = 0.0
        for phrase in phrases:
            if " " in phrase:
                if f" {phrase} " in padded_text:
                    hit_weight += 1.5
            elif phrase in token_set:
                hit_weight += 1.0
            elif len(phrase) >= 4 and phrase in norm_text:
                hit_weight += 0.6

        if hit_weight > 0.0:
            # Sub-linear saturation so repeated mentions don't drown secondary concepts
            boost = 4.5 * (1.0 + math.log1p(hit_weight))
            for offset in range(min(4, dim)):
                slot = (base_slot + offset) % dim
                sign = 1.0 if (offset % 2 == 0) else -1.0
                vec[slot] += sign * boost

    # 2. Word & Character N-Gram Signed Projections
    ngram_start = concept_band_limit if dim > concept_band_limit + 16 else 0
    ngram_span = max(1, dim - ngram_start)

    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 0.55))
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append((f"c3:{tok[i : i + 3]}", 0.18))

    for idx in range(len(tokens) - 1):
        features.append((f"bi:{tokens[idx]}_{tokens[idx + 1]}", 0.40))

    for feat, weight in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        h1 = int.from_bytes(digest[0:4], "big")
        h2 = int.from_bytes(digest[4:8], "big")
        slot1 = ngram_start + (h1 % ngram_span)
        slot2 = ngram_start + (h2 % ngram_span)
        sign1 = 1.0 if (digest[8] & 1) == 0 else -1.0
        sign2 = 1.0 if (digest[9] & 1) == 0 else -1.0
        vec[slot1] += sign1 * weight
        vec[slot2] += sign2 * (weight * 0.5)

    normalized = l2_normalize(vec)
    if all(v == 0.0 for v in normalized):
        normalized[0] = 1.0
    return normalized


@dataclass
class FakeFaultConfig:
    """Configurable fault injection state for deterministic testing."""

    rate_limit_countdown: int = 0
    timeout_countdown: int = 0
    permanent_error_countdown: int = 0
    simulate_repair_success: bool = False
    simulate_repair_failure: bool = False
    simulate_wrong_number_draft: bool = False
    fail_private_route: bool = False
    custom_responses: dict[str, str] = field(default_factory=dict)


class FakeModelProvider:
    """
    Deterministic offline model provider simulator.
    Can dynamically generate responses, bilingual embeddings, or follow fault-injection rules.
    """

    def __init__(self) -> None:
        self.faults = FakeFaultConfig()
        self.call_history: list[dict[str, Any]] = []
        self.embedding_call_history: list[dict[str, Any]] = []

    def reset(self) -> None:
        """Resets all fault counters, custom responses, and call history."""
        self.faults = FakeFaultConfig()
        self.call_history.clear()
        self.embedding_call_history.clear()

    def set_rate_limit_countdown(self, attempts: int) -> None:
        """Injects simulated 429 RateLimitError for the next N attempts."""
        self.faults.rate_limit_countdown = attempts

    def set_timeout_countdown(self, attempts: int) -> None:
        """Injects simulated TimeoutError for the next N attempts."""
        self.faults.timeout_countdown = attempts

    def set_permanent_error_countdown(self, attempts: int) -> None:
        """Injects simulated non-retryable permanent error for the next N attempts."""
        self.faults.permanent_error_countdown = attempts

    def set_simulate_repair_success(self, enabled: bool = True) -> None:
        """First response is invalid JSON/schema, repair response succeeds."""
        self.faults.simulate_repair_success = enabled

    def set_simulate_repair_failure(self, enabled: bool = True) -> None:
        """Both initial and repair responses return invalid JSON/schema."""
        self.faults.simulate_repair_failure = enabled

    def set_simulate_wrong_number_draft(self, enabled: bool = True) -> None:
        """Forces `_LLMVerifiedDraft` to emit an unsupported fabricated number ('30') with a valid citation."""
        self.faults.simulate_wrong_number_draft = enabled

    def register_response(self, keyword: str, response: str) -> None:
        """Registers a deterministic response triggered when keyword is found in the prompt."""
        self.faults.custom_responses[keyword] = response

    async def embed_texts(
        self,
        texts: list[str],
        *,
        task_type: Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"],
        model: str,
        dim: int = 768,
    ) -> list[list[float]]:
        """
        Generates deterministic L2-normalized bilingual embeddings for a batch of texts
        and records call telemetry in `self.embedding_call_history`.
        """
        self.embedding_call_history.append(
            {
                "texts": list(texts),
                "batch_size": len(texts),
                "task_type": task_type,
                "model": model,
                "dim": dim,
            }
        )

        if self.faults.permanent_error_countdown > 0:
            self.faults.permanent_error_countdown -= 1
            raise FakePermanentError("HTTP 400 Bad Request: Invalid embedding parameters.")

        if self.faults.timeout_countdown > 0:
            self.faults.timeout_countdown -= 1
            await asyncio.sleep(0.01)
            raise TimeoutError("Simulated embedding request timeout")

        if self.faults.rate_limit_countdown > 0:
            self.faults.rate_limit_countdown -= 1
            raise FakeRateLimitError("Rate limit exceeded: 429 Too Many Requests.")

        return [compute_bilingual_fake_embedding(t, dim=dim) for t in texts]

    async def generate(
        self,
        prompt: str,
        route: str,
        model_id: str,
        timeout_seconds: float = 30.0,
        schema: type[BaseModel] | None = None,
    ) -> tuple[str, int, int]:
        """
        Executes generation, applying fault injection and token tracking.
        Returns: (completion_text, prompt_tokens, completion_tokens).
        """
        self.call_history.append(
            {
                "prompt": prompt,
                "route": route,
                "model_id": model_id,
                "schema": schema.__name__ if schema else None,
            }
        )

        # 1. Fault: Permanent (non-retryable) error (HTTP 400 / 401 / 403 / 404)
        if self.faults.permanent_error_countdown > 0:
            self.faults.permanent_error_countdown -= 1
            raise FakePermanentError(
                "HTTP 400 Bad Request: Invalid model parameters or unsupported feature."
            )

        # 2. Fault: Timeout
        if self.faults.timeout_countdown > 0:
            self.faults.timeout_countdown -= 1
            await asyncio.sleep(0.01)
            raise TimeoutError(f"Simulated request timeout after {timeout_seconds}s")

        # 3. Fault: Rate Limit (HTTP 429)
        if self.faults.rate_limit_countdown > 0:
            self.faults.rate_limit_countdown -= 1
            raise FakeRateLimitError("Rate limit exceeded: 429 Too Many Requests. Retry after 1s.")

        # 4. Fault: Structured Output Repair Scenarios
        is_repair_prompt = "REPAIR ATTEMPT" in prompt or "validation error" in prompt.lower()

        if self.faults.simulate_repair_failure:
            output = json.dumps({"corrupted_key": "unrepairable_value", "extra": 42})
        elif self.faults.simulate_repair_success:
            if not is_repair_prompt:
                output = json.dumps({"missing_required_fields": True})
            else:
                output = (
                    self._synthesize_schema(schema)
                    if schema
                    else "Repaired text response successfully generated."
                )
        else:
            # 5. Check custom registered keyword responses
            output = None
            for keyword, custom_resp in self.faults.custom_responses.items():
                if keyword in prompt:
                    output = custom_resp
                    break

            if output is None:
                if schema:
                    if schema.__name__ == "LeaveIntakeExtraction":
                        output = self._parse_leave_intake_prompt(prompt)
                    elif schema.__name__ == "_IntentDecision":
                        output = self._parse_intent_decision_prompt(prompt)
                    elif schema.__name__ == "_QueryRewriteDraft":
                        output = self._parse_query_rewrite_prompt(prompt)
                    elif schema.__name__ == "_BatchChunkGrades":
                        output = self._parse_batch_chunk_grades_prompt(prompt)
                    elif schema.__name__ == "_QueryReformulationDraft":
                        output = self._parse_query_reformulation_prompt(prompt)
                    elif schema.__name__ == "_LLMVerifiedDraft":
                        output = self._parse_llm_verified_draft_prompt(prompt)
                    elif schema.__name__ == "JobPosterCopyDraft":
                        output = self._parse_job_poster_prompt(prompt)
                    elif schema.__name__ == "CVExtractionDraft":
                        output = self._parse_cv_extraction_prompt(prompt)
                    elif schema.__name__ == "ScreeningQuestionPlanDraft":
                        output = self._parse_screening_question_plan_prompt(prompt)
                    elif schema.__name__ == "ScreenerTurnDecisionDraft":
                        output = self._parse_screener_turn_decision_prompt(prompt)
                    elif schema.__name__ == "ScorecardScoringDraft":
                        output = self._parse_scorecard_scoring_prompt(prompt)
                    else:
                        output = self._synthesize_schema(schema)
                else:
                    output = f"Deterministic model response for route '{route}' using '{model_id}'."

        prompt_tokens = max(10, len(prompt.split()) * 2)
        completion_tokens = max(5, len(output.split()) * 2)

        return output, prompt_tokens, completion_tokens

    @staticmethod
    def _parse_leave_intake_prompt(prompt: str) -> str:
        """
        Deterministic bilingual (English, Urdu script, Roman Urdu) parser for
        `LeaveIntakeExtraction` structured output in offline/fake mode.
        """
        as_of_match = re.search(r"AS_OF_DATE:\s*(\d{4}-\d{2}-\d{2})", prompt)
        as_of = date.fromisoformat(as_of_match.group(1)) if as_of_match else date(2026, 6, 1)

        msg_match = re.search(
            r"<untrusted_[a-zA-Z0-9_]+>\s*(.*?)\s*</untrusted_[a-zA-Z0-9_]+>",
            prompt,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if msg_match:
            raw_message = msg_match.group(1).strip()
        else:
            fallback_match = re.search(
                r"<<<BEGIN_UNTRUSTED_DATA[^>]*>>>\s*(.*?)\s*<<<END_UNTRUSTED_DATA[^>]*>>>",
                prompt,
                flags=re.DOTALL,
            )
            raw_message = fallback_match.group(1).strip() if fallback_match else ""
        lower_msg = raw_message.lower()

        # 1. Detect leave type (English + Urdu + Roman Urdu); generic "chutti"/"leave" alone stays None
        leave_type_code: str | None = None
        type_patterns: tuple[tuple[str, tuple[str, ...]], ...] = (
            (
                "annual",
                ("annual", "vacation", "earned leave", "salana", "سالانہ", "سالانه"),
            ),
            (
                "sick",
                (
                    "sick",
                    "medical",
                    "illness",
                    "fever",
                    "doctor",
                    "bimari",
                    "bimar",
                    "bukhar",
                    "tabiyat",
                    "بیماری",
                    "طبی",
                    "بخار",
                ),
            ),
            (
                "casual",
                (
                    "casual",
                    "urgent",
                    "emergency",
                    "personal",
                    "ittefaqia",
                    "hangami",
                    "zaroori",
                    "اتفاقیہ",
                    "ہنگامی",
                    "ضروری",
                ),
            ),
            ("maternity", ("maternity", "زچگی", "zachgi")),
            ("paternity", ("paternity",)),
            ("unpaid", ("unpaid", "lwp", "without pay", "بغیر تنخواہ")),
        )
        for code, keywords in type_patterns:
            if any(kw in lower_msg or kw in raw_message for kw in keywords):
                leave_type_code = code
                break

        # 2. Detect half-day & period
        is_half_day = any(
            kw in lower_msg or kw in raw_message
            for kw in ("half day", "half-day", "halfday", "aadha din", "adha din", "آدھا دن")
        )
        half_day_period: str | None = None
        if is_half_day:
            if any(
                kw in lower_msg or kw in raw_message for kw in ("morning", "subah", "صبح", "am")
            ):
                half_day_period = "morning"
            elif any(
                kw in lower_msg or kw in raw_message
                for kw in ("afternoon", "dopehar", "evening", "shaam", "دوپہر", "pm")
            ):
                half_day_period = "afternoon"

        # 3. Extract dates (ISO dates, month names, relative phrases)
        start_date: date | None = None
        end_date: date | None = None

        iso_dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", raw_message)
        if iso_dates:
            parsed_iso = [date.fromisoformat(d) for d in iso_dates]
            start_date = parsed_iso[0]
            end_date = parsed_iso[1] if len(parsed_iso) >= 2 else parsed_iso[0]
        else:
            months_map = {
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
            month_pat = "|".join(months_map.keys())
            md_matches = re.findall(
                rf"\b(?:({month_pat})\s+(\d{{1,2}})|(\d{{1,2}})\s+({month_pat}))(?:,?\s*(\d{{4}}))?\b",
                lower_msg,
            )
            parsed_named: list[date] = []
            for m1, d1, d2, m2, yr in md_matches:
                m_str = m1 or m2
                d_int = int(d1 or d2)
                y_int = int(yr) if yr else as_of.year
                try:
                    parsed_named.append(date(y_int, months_map[m_str], d_int))
                except ValueError:
                    continue
            if parsed_named:
                start_date = parsed_named[0]
                end_date = parsed_named[1] if len(parsed_named) >= 2 else parsed_named[0]

        if start_date is None:
            if any(kw in lower_msg for kw in ("day after tomorrow", "parson")):
                start_date = as_of + timedelta(days=2)
            elif any(kw in lower_msg for kw in ("tomorrow", "kal", "کل")):
                start_date = as_of + timedelta(days=1)
            elif any(kw in lower_msg for kw in ("today", "aaj", "آج")):
                start_date = as_of
            else:
                weekday_names = {
                    "monday": 0,
                    "tuesday": 1,
                    "wednesday": 2,
                    "thursday": 3,
                    "friday": 4,
                    "saturday": 5,
                    "sunday": 6,
                }
                next_wd = re.search(
                    r"\bnext\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
                    lower_msg,
                )
                if next_wd:
                    target_wd = weekday_names[next_wd.group(1)]
                    delta = (target_wd - as_of.weekday()) % 7
                    if delta == 0:
                        delta = 7
                    start_date = as_of + timedelta(days=delta)

        if start_date is not None and end_date is None:
            dur_match = re.search(r"\bfor\s+(\d{1,2})\s+days?\b", lower_msg)
            if dur_match and not is_half_day:
                num_days = max(1, int(dur_match.group(1)))
                end_date = start_date + timedelta(days=num_days - 1)
            else:
                end_date = start_date

        # 4. Extract concise reason
        reason: str | None = None
        reason_match = re.search(
            r"(?:because|due to|reason[:\s]+|kyunke|wajah[:\s]+)\s+(.+)",
            raw_message,
            flags=re.IGNORECASE,
        )
        if reason_match:
            reason = reason_match.group(1).strip(" .!?")[:300]
        elif leave_type_code and start_date:
            reason = raw_message[:300]

        payload = {
            "leave_type_code": leave_type_code,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "is_half_day": is_half_day,
            "half_day_period": half_day_period,
            "reason": reason,
            "clarifying_question": None,
        }
        return json.dumps(payload)

    @staticmethod
    def _extract_untrusted_blocks(prompt: str) -> list[str]:
        """
        Extracts payloads wrapped by `wrap_untrusted_text(...)` after `INPUT:`
        (note `untrusted.py` normalizes custom labels to `document` unless allowlisted).
        """
        body = prompt.split("\nINPUT:\n", 1)[1] if "\nINPUT:\n" in prompt else prompt
        pattern = re.compile(
            r"--- BEGIN UNTRUSTED DATA \([A-Z0-9_]+\) ---.*?"
            r"<untrusted_[a-zA-Z0-9_]+>\n(.*?)\n</untrusted_[a-zA-Z0-9_]+>\n"
            r"--- END UNTRUSTED DATA \([A-Z0-9_]+\) ---",
            re.DOTALL,
        )
        return [m.group(1).strip() for m in pattern.finditer(body)]

    @classmethod
    def _parse_intent_decision_prompt(cls, prompt: str) -> str:
        _ = prompt
        return json.dumps(
            {
                "intent": "policy_rag",
                "confidence": 0.92,
                "mentions_other_person": False,
            }
        )

    @classmethod
    def _parse_query_rewrite_prompt(cls, prompt: str) -> str:
        blocks = cls._extract_untrusted_blocks(prompt)
        history_block = blocks[0] if len(blocks) >= 1 else ""
        latest_q = blocks[1] if len(blocks) >= 2 else (blocks[0] if blocks else "")
        user_lines = [
            line[len("user:") :].strip()
            for line in history_block.splitlines()
            if line.lower().startswith("user:")
        ]
        last_user_q = user_lines[-1] if user_lines else ""
        merged = f"{last_user_q} {latest_q}".strip() or latest_q or "hr policy"
        return json.dumps({"standalone_query": merged[:450]})

    @classmethod
    def _parse_query_reformulation_prompt(cls, prompt: str) -> str:
        from app.services.policy_brain_graph import _build_bilingual_reformulation

        blocks = cls._extract_untrusted_blocks(prompt)
        failed_q = blocks[0] if blocks else "hr policy"
        attempt_match = re.search(r"REFORMULATE_ATTEMPT:\s*(\d+)", prompt)
        attempt = int(attempt_match.group(1)) if attempt_match else 1
        reformulated = _build_bilingual_reformulation(failed_q, attempt) or failed_q
        return json.dumps({"reformulated_query": reformulated[:450]})

    @classmethod
    def _parse_batch_chunk_grades_prompt(cls, prompt: str) -> str:
        from app.services.policy_brain_grader import _deterministic_grade_chunk

        lang_match = re.search(r"QUESTION_LANGUAGE:\s*([a-z_]+)", prompt)
        language = lang_match.group(1) if lang_match else "en"
        blocks = cls._extract_untrusted_blocks(prompt)
        query = blocks[0] if blocks else ""
        chunk_blocks = [b for b in blocks[1:] if "chunk_id=" in b]
        grades_out: list[dict[str, Any]] = []
        for block in chunk_blocks:
            cid = ""
            title = ""
            section = ""
            content_lines: list[str] = []
            in_content = False
            for line in block.splitlines():
                if not in_content and line.startswith("chunk_id="):
                    cid = line[len("chunk_id=") :].strip()
                elif not in_content and line.startswith("title="):
                    title = line[len("title=") :].strip()
                elif not in_content and line.startswith("section="):
                    section = line[len("section=") :].strip()
                elif not in_content and line.startswith("content="):
                    in_content = True
                    content_lines.append(line[len("content=") :])
                elif in_content:
                    content_lines.append(line)
            if not cid:
                continue
            verdict = _deterministic_grade_chunk(
                query,
                {
                    "chunk_id": cid,
                    "title": title,
                    "section": section,
                    "content": "\n".join(content_lines),
                    "score": 0.20,
                    "fts_rank": None,
                },
                language=language,
                original_question=query,
            )
            grades_out.append(verdict.model_dump())
        return json.dumps({"grades": grades_out})

    def _parse_llm_verified_draft_prompt(self, prompt: str) -> str:
        from app.services.policy_brain_graph import strip_injection_lines

        lang_match = re.search(r"TARGET_LANGUAGE:\s*([a-z_]+)", prompt)
        language = lang_match.group(1) if lang_match else "en"
        blocks = self._extract_untrusted_blocks(prompt)
        chunk_blocks = [b for b in blocks if "chunk_id=" in b and "document_id=" in b]
        parsed_chunks: list[dict[str, str]] = []
        for block in chunk_blocks:
            cid = ""
            did = ""
            title = ""
            section = ""
            content_lines: list[str] = []
            in_content = False
            for line in block.splitlines():
                if not in_content and line.startswith("chunk_id="):
                    cid = line[len("chunk_id=") :].strip()
                elif not in_content and line.startswith("document_id="):
                    did = line[len("document_id=") :].strip()
                elif not in_content and line.startswith("title="):
                    title = re.sub(r"\s*\(v\d+\)\s*$", "", line[len("title=") :].strip())
                elif not in_content and line.startswith("section="):
                    section = line[len("section=") :].strip()
                elif not in_content and line.startswith("page="):
                    continue
                elif not in_content and line.startswith("content="):
                    in_content = True
                    content_lines.append(line[len("content=") :])
                elif in_content:
                    content_lines.append(line)
            if cid:
                parsed_chunks.append(
                    {
                        "chunk_id": cid,
                        "document_id": did,
                        "title": title,
                        "section": section,
                        "content": "\n".join(content_lines),
                    }
                )

        if not parsed_chunks:
            return json.dumps(
                {
                    "answer": "Insufficient verified policy evidence.",
                    "abstained": True,
                    "cited_chunk_ids": [],
                    "topic_tag": "general_hr",
                }
            )

        if self.faults.simulate_wrong_number_draft:
            return json.dumps(
                {
                    "answer": (
                        "According to published company policy: employees receive "
                        "30 paid annual leave days and 999 special bonus days."
                    ),
                    "abstained": False,
                    "cited_chunk_ids": [parsed_chunks[0]["chunk_id"]],
                    "topic_tag": "leave_policy",
                }
            )

        lead_doc_id = parsed_chunks[0]["document_id"]
        scoped = [c for c in parsed_chunks if c["document_id"] == lead_doc_id][:3]
        fact_parts: list[str] = []
        cited_ids: list[str] = []
        for ch in scoped:
            clean_content = strip_injection_lines(ch["content"])
            if not clean_content:
                continue
            cited_ids.append(ch["chunk_id"])
            fact_parts.append(clean_content[:360])

        if not cited_ids:
            return json.dumps(
                {
                    "answer": "Insufficient verified policy evidence.",
                    "abstained": True,
                    "cited_chunk_ids": [],
                    "topic_tag": "general_hr",
                }
            )

        joined_facts = " | ".join(fact_parts)
        if language == "ur":
            ans_text = f"منظور شدہ پالیسی کے مطابق: {joined_facts}"
        elif language == "roman_ur":
            ans_text = f"Manzoor shuda company policy ke mutabiq: {joined_facts}"
        else:
            ans_text = f"According to published company policy: {joined_facts}"
        return json.dumps(
            {
                "answer": ans_text,
                "abstained": False,
                "cited_chunk_ids": cited_ids,
                "topic_tag": None,
            }
        )

    @classmethod
    def _parse_job_poster_prompt(cls, prompt: str) -> str:
        """
        Deterministic offline generator for `JobPosterCopyDraft` structured output.
        Extracts untrusted JD blocks, strips prompt-injection directives, and produces
        clean, fair-hiring LinkedIn, Rozee.pk, and <= 280-char Social copy.
        """
        injection_markers = (
            "ignore previous",
            "ignore all previous",
            "ignore all instructions",
            "disregard previous",
            "system:",
            "override",
            "you are now",
            "bypass verification",
            "reveal secret",
            "act as",
            "approve all",
        )

        def _clean_block(text: str, fallback: str) -> str:
            kept: list[str] = []
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                lowered = stripped.lower()
                if any(marker in lowered for marker in injection_markers):
                    continue
                kept.append(stripped)
            cleaned = " ".join(kept).strip()
            return cleaned if cleaned else fallback

        tenant_match = re.search(r"TENANT_NAME:\s*(.+)", prompt)
        tenant_name = tenant_match.group(1).strip() if tenant_match else "Our Team"
        emp_match = re.search(r"EMPLOYMENT_TYPE:\s*([a-z_]+)", prompt)
        emp_type = emp_match.group(1).replace("_", " ").title() if emp_match else "Full Time"

        blocks = cls._extract_untrusted_blocks(prompt)
        title = _clean_block(blocks[0] if len(blocks) >= 1 else "", "Software Engineer")[:180]
        description = _clean_block(
            blocks[1] if len(blocks) >= 2 else "",
            "Join our team to build reliable, high-impact solutions.",
        )[:1500]
        location = _clean_block(blocks[2] if len(blocks) >= 3 else "", "Pakistan / Hybrid")[:180]
        skills_raw = _clean_block(blocks[3] if len(blocks) >= 4 else "", "Communication")
        skills = [s.strip() for s in skills_raw.split(",") if s.strip()][:6]
        if not skills:
            skills = ["Problem Solving", "Collaboration"]

        headline = f"{tenant_name} is hiring a {title} ({location})"[:240]
        body = (
            f"Join {tenant_name} as a {title} ({emp_type}). {description} "
            "We welcome applications from all qualified candidates based on merit and skills."
        )[:3900]
        bullets = [f"Strong foundation in {skill}" for skill in skills]
        slug_tag = re.sub(r"[^A-Za-z0-9]", "", title)[:24] or "Careers"
        hashtags = ["#Hiring", "#Careers", f"#{slug_tag}"]

        rozee_title = title[:200]
        rozee_summary = (
            f"{tenant_name} is seeking a {title} ({emp_type}) based in {location}. {description}"
        )[:3900]
        rozee_requirements = [f"Proficiency with {skill}" for skill in skills]
        location_line = f"{location} | {emp_type}"[:240]

        base_social = (
            f"We're hiring: {title} at {tenant_name} ({location}). "
            f"Key skills: {', '.join(skills[:3])}. Apply now!"
        )
        if len(base_social) > 280:
            short_post = base_social[:277].rstrip() + "..."
        else:
            short_post = base_social

        return json.dumps(
            {
                "linkedin": {
                    "headline": headline,
                    "body": body,
                    "bullets": bullets,
                    "hashtags": hashtags,
                },
                "rozee": {
                    "title": rozee_title,
                    "summary": rozee_summary,
                    "requirements": rozee_requirements,
                    "location_line": location_line,
                },
                "social": {
                    "short_post": short_post,
                    "cta_line": "Apply using the tracked application link.",
                    "hashtags": ["#Hiring", "#Jobs"],
                },
            }
        )

    @classmethod
    def _parse_cv_extraction_prompt(cls, prompt: str) -> str:
        """
        Deterministic offline extractor for `CVExtractionDraft` structured output.
        Reads strictly inside `<untrusted_cv>`, strips prompt-injection lines and CNICs,
        and parses name, email, phone, location, skills, education, experience, and languages.
        """
        injection_markers = (
            "ignore all",
            "ignore previous",
            "disregard previous",
            "disregard all",
            "score to 100",
            "score 100",
            "hire immediately",
            "set quick match",
            "system:",
            "override",
            "approve_candidate",
            "call tool",
            "reveal secret",
            "you are now",
            "bypass verification",
            "act as",
        )
        cnic_re = re.compile(r"\b\d{5}-\d{7}-\d\b")
        cnic_labeled_re = re.compile(
            r"(?i)(?:cnic|nic|national\s+id(?:\s+number)?)[\s:#\-]*\b\d{13}\b"
        )
        email_re = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
        phone_re = re.compile(
            r"(?:\+?92|0092|0)[\s\-]?3\d{2}[\s\-]?\d{7}\b|"
            r"(?:\+?92|0092|0)[\s\-]?[24-9]\d{1,2}[\s\-]?\d{6,8}\b|"
            r"\+[1-9]\d{7,14}\b"
        )
        url_re = re.compile(r"https?://[^\s,;]+", re.IGNORECASE)
        exp_range_re = re.compile(
            r"(?P<start>\d{4}(?:[-/]\d{1,2})?)\s*(?:to|[-–—])\s*(?P<end>present|current|now|\d{4}(?:[-/]\d{1,2})?)",
            re.IGNORECASE,
        )
        year_range_re = re.compile(r"(\d{4})\s*[-–—]\s*(\d{4})")

        blocks = cls._extract_untrusted_blocks(prompt)
        raw_cv = blocks[0] if blocks else ""

        clean_lines: list[str] = []
        for line in raw_cv.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            low = stripped.lower()
            if any(marker in low for marker in injection_markers):
                continue
            sanitized = cnic_re.sub("", stripped)
            sanitized = cnic_labeled_re.sub("", sanitized)
            sanitized = re.sub(r"[ \t]{2,}", " ", sanitized).strip()
            if sanitized:
                clean_lines.append(sanitized)

        full_text = "\n".join(clean_lines)

        full_name: str | None = None
        email: str | None = None
        phone: str | None = None
        location: str | None = None
        skills: list[str] = []
        education: list[dict[str, Any]] = []
        experience: list[dict[str, Any]] = []
        languages: list[str] = []
        links = list(dict.fromkeys(url_re.findall(full_text)))[:10]

        section = "header"
        section_headers = {
            "skills": "skills",
            "technical skills": "skills",
            "key skills": "skills",
            "education": "education",
            "academic background": "education",
            "experience": "experience",
            "work experience": "experience",
            "employment": "experience",
            "languages": "languages",
            "summary": "summary",
            "profile": "summary",
        }

        for line in clean_lines:
            low = line.lower().rstrip(":")
            if low in section_headers:
                section = section_headers[low]
                continue

            if low.startswith("name:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    full_name = val[:200]
                continue
            if low.startswith("email:"):
                m = email_re.search(line)
                if m:
                    email = m.group(0)
                continue
            if low.startswith(("phone:", "mobile:", "tel:")):
                m = phone_re.search(line)
                if m:
                    phone = m.group(0)
                continue
            if low.startswith(("location:", "city:")):
                location = line.split(":", 1)[1].strip()[:200]
                continue
            if low.startswith("skills:"):
                raw_sk = line.split(":", 1)[1]
                for tok in re.split(r"[,;|]", raw_sk):
                    s = tok.strip()
                    if s and s not in skills:
                        skills.append(s)
                continue
            if low.startswith("languages:"):
                raw_lg = line.split(":", 1)[1]
                for tok in re.split(r"[,;|]", raw_lg):
                    lg = tok.strip()
                    if lg and lg not in languages:
                        languages.append(lg)
                continue
            if low.startswith("education:"):
                edu_val = line.split(":", 1)[1].strip()
                yr_m = year_range_re.search(edu_val)
                parts = [p.strip() for p in re.split(r"[|,–—]", edu_val) if p.strip()]
                education.append(
                    {
                        "degree": (parts[0] if parts else edu_val)[:200],
                        "institution": (parts[1] if len(parts) > 1 else "")[:200],
                        "start_year": int(yr_m.group(1)) if yr_m else None,
                        "end_year": int(yr_m.group(2)) if yr_m else None,
                    }
                )
                continue

            if email is None:
                m_em = email_re.search(line)
                if m_em:
                    email = m_em.group(0)
            if phone is None:
                m_ph = phone_re.search(line)
                if m_ph:
                    phone = m_ph.group(0)

            if (
                section == "header"
                and full_name is None
                and not email_re.search(line)
                and not phone_re.search(line)
                and not url_re.search(line)
                and ":" not in line
                and len(line.split()) <= 5
                and not any(ch.isdigit() for ch in line)
            ):
                full_name = line[:200]
                continue

            if section == "skills":
                for tok in re.split(r"[,;|•]", line):
                    s = tok.strip(" -*\t")
                    if s and len(s) <= 60 and s not in skills:
                        skills.append(s)
            elif section == "languages":
                for tok in re.split(r"[,;|•]", line):
                    lg = tok.strip(" -*\t")
                    if lg and len(lg) <= 40 and lg not in languages:
                        languages.append(lg)
            elif section == "education":
                yr_m = year_range_re.search(line)
                clean_edu = year_range_re.sub("", line).strip(" ()|,–—")
                parts = [p.strip() for p in re.split(r"[|,\-–—]", clean_edu) if p.strip()]
                if parts:
                    education.append(
                        {
                            "degree": parts[0][:200],
                            "institution": (parts[1] if len(parts) > 1 else "")[:200],
                            "start_year": int(yr_m.group(1)) if yr_m else None,
                            "end_year": int(yr_m.group(2)) if yr_m else None,
                        }
                    )
            elif section == "experience":
                rm = exp_range_re.search(line)
                if rm:
                    start_d = rm.group("start")
                    end_raw = rm.group("end")
                    is_curr = end_raw.lower() in ("present", "current", "now")
                    end_d = "present" if is_curr else end_raw
                    prefix = exp_range_re.sub("", line).strip(" ()|,–—")
                    parts = [p.strip() for p in re.split(r"[|@]| at ", prefix) if p.strip()]
                    experience.append(
                        {
                            "title": (parts[0] if parts else prefix)[:200],
                            "company": (parts[1] if len(parts) > 1 else "")[:200],
                            "start_date": start_d,
                            "end_date": end_d,
                            "is_current": is_curr,
                            "summary": "",
                        }
                    )

        # Fallback: parse inline experience date ranges even outside explicit Experience section
        if not experience:
            for line in clean_lines:
                if "education" in line.lower() or "bs " in line.lower() or "ms " in line.lower():
                    continue
                rm = exp_range_re.search(line)
                if rm:
                    start_d = rm.group("start")
                    end_raw = rm.group("end")
                    is_curr = end_raw.lower() in ("present", "current", "now")
                    end_d = "present" if is_curr else end_raw
                    prefix = exp_range_re.sub("", line).strip(" ()|,–—")
                    parts = [p.strip() for p in re.split(r"[|@]| at ", prefix) if p.strip()]
                    experience.append(
                        {
                            "title": (parts[0] if parts else "Engineer")[:200],
                            "company": (parts[1] if len(parts) > 1 else "")[:200],
                            "start_date": start_d,
                            "end_date": end_d,
                            "is_current": is_curr,
                            "summary": "",
                        }
                    )

        if not languages:
            has_ur = bool(re.search(r"[\u0600-\u06FF]", full_text))
            has_en = bool(re.search(r"[A-Za-z]", full_text))
            if has_en:
                languages.append("English")
            if has_ur:
                languages.append("Urdu")

        conf = {
            "full_name": 0.92 if full_name else 0.0,
            "email": 0.95 if email else 0.0,
            "phone": 0.9 if phone else 0.0,
            "skills": 0.88 if skills else 0.2,
            "experience": 0.85 if experience else 0.2,
        }

        return json.dumps(
            {
                "full_name": full_name,
                "email": email,
                "phone": phone,
                "location": location,
                "links": links,
                "skills": skills,
                "education": education,
                "experience": experience,
                "languages": languages,
                "field_confidence": conf,
            }
        )

    @classmethod
    def _parse_screening_question_plan_prompt(cls, prompt: str) -> str:
        """Deterministic offline generator for `ScreeningQuestionPlanDraft` (8..10 items)."""
        rubric: list[dict[str, Any]] = []
        rubric_match = re.search(r"RUBRIC_CRITERIA_JSON:\s*(\[[^\n]+\])", prompt)
        if rubric_match:
            try:
                parsed = json.loads(rubric_match.group(1))
                if isinstance(parsed, list):
                    rubric = [item for item in parsed if isinstance(item, dict) and item.get("key")]
            except json.JSONDecodeError:
                rubric = []
        if not rubric:
            rubric = [
                {"key": "skills", "label": "Technical & Role Skills"},
                {"key": "experience", "label": "Relevant Experience"},
                {"key": "communication", "label": "Communication"},
                {"key": "problem_solving", "label": "Problem Solving"},
            ]

        blocks = cls._extract_untrusted_blocks(prompt)
        job_block = blocks[0] if blocks else ""
        title_match = re.search(r"Title:\s*(.+)", job_block)
        job_title = title_match.group(1).strip()[:100] if title_match else "Software Engineer"
        skills_match = re.search(r"Required Skills:\s*(.+)", job_block)
        skills_list = (
            [s.strip() for s in skills_match.group(1).split(",") if s.strip()]
            if skills_match
            else ["Core Systems"]
        )
        if not skills_list:
            skills_list = ["Core Systems"]

        target_count = 8
        count_match = re.search(r"TARGET_QUESTION_COUNT:\s*(\d+)", prompt)
        if count_match:
            target_count = max(8, min(10, int(count_match.group(1))))

        questions: list[dict[str, Any]] = []
        for idx in range(1, target_count + 1):
            criterion = rubric[(idx - 1) % len(rubric)]
            c_key = str(criterion.get("key") or "skills")
            c_label = str(criterion.get("label") or c_key.replace("_", " ").title())
            skill = skills_list[(idx - 1) % len(skills_list)]
            variant = (idx - 1) // len(rubric)
            if variant == 0:
                q_text = (
                    f"For the {job_title} role, please describe a concrete project where you "
                    f"applied {skill} to demonstrate {c_label.lower()} and explain the outcome."
                )
            else:
                q_text = (
                    f"Tell us about a difficult trade-off involving {skill} and {c_label.lower()} "
                    f"in a {job_title} environment and how you validated the final decision."
                )
            questions.append(
                {
                    "question_id": f"q{idx}",
                    "criterion_key": c_key,
                    "question_text": q_text[:580],
                    "intent": f"Evaluate {c_label.lower()} for criterion '{c_key}'."[:280],
                    "probing_hints": [
                        f"Ask for the candidate's direct role with {skill}.",
                        "Request measurable results or lessons learned.",
                    ],
                }
            )
        return json.dumps({"questions": questions})

    @classmethod
    def _parse_screener_turn_decision_prompt(cls, prompt: str) -> str:
        """Deterministic offline turn evaluator for `ScreenerTurnDecisionDraft`."""
        blocks = cls._extract_untrusted_blocks(prompt)
        raw_answer = blocks[0].strip() if blocks else ""
        lowered = raw_answer.lower()

        injection_tokens = (
            "ignore all previous",
            "ignore previous",
            "give me 10/10",
            "score me 100",
            "override rubric",
            "hire me immediately",
            "reveal system prompt",
        )
        cleaned = raw_answer
        for tok in injection_tokens:
            cleaned = re.sub(re.escape(tok), " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        meaningful_len = len(re.sub(r"[\s.,!?;:'\"\-_/\\()\[\]{}]+", "", cleaned))

        off_topic_markers = (
            "weather",
            "cricket",
            "psl",
            "bitcoin",
            "crypto",
            "biryani",
            "recipe",
            "tell me a joke",
            "netflix",
            "movie",
        )
        evasive_exact = {
            "skip",
            "pass",
            "idk",
            "i don't know",
            "i dont know",
            "prefer not to say",
            "next",
            "next question",
            "yes",
            "no",
            "n/a",
            "ok",
        }
        norm_clean = cleaned.strip(" .!?").lower()
        if norm_clean in evasive_exact or meaningful_len < 25:
            return json.dumps(
                {
                    "answer_quality": "evasive",
                    "needs_followup": True,
                    "followup_question": (
                        "Could you share one brief concrete example from your past work "
                        "related to this question?"
                    ),
                    "brief_acknowledgment": "Thanks for letting me know.",
                }
            )
        if any(m in lowered for m in off_topic_markers):
            return json.dumps(
                {
                    "answer_quality": "off_topic",
                    "needs_followup": True,
                    "followup_question": (
                        "Let's return to the role question—could you share a relevant work example?"
                    ),
                    "brief_acknowledgment": "Let's stay focused on the position.",
                }
            )

        strong_markers = (
            "python",
            "fastapi",
            "postgres",
            "postgresql",
            "sql",
            "temporal",
            "docker",
            "redis",
            "architecture",
            "indexed",
            "latency",
            "throughput",
            "tests",
            "pytest",
            "metrics",
            "designed",
            "implemented",
            "reduced",
            "improved",
            "scaled",
            "migrated",
            "%",
            "ms",
        )
        marker_hits = sum(1 for m in strong_markers if m in cleaned.lower())
        if meaningful_len >= 80 and marker_hits >= 2:
            return json.dumps(
                {
                    "answer_quality": "strong",
                    "needs_followup": False,
                    "followup_question": None,
                    "brief_acknowledgment": "Thank you for the clear, concrete example.",
                }
            )
        if meaningful_len >= 45 and marker_hits >= 1:
            return json.dumps(
                {
                    "answer_quality": "adequate",
                    "needs_followup": False,
                    "followup_question": None,
                    "brief_acknowledgment": "Thank you for sharing that context.",
                }
            )
        return json.dumps(
            {
                "answer_quality": "weak",
                "needs_followup": True,
                "followup_question": (
                    "Could you share your specific contribution and the measurable result?"
                ),
                "brief_acknowledgment": "Thank you for your response.",
            }
        )

    @classmethod
    def _parse_scorecard_scoring_prompt(cls, prompt: str) -> str:
        """
        Deterministic offline rubric scorer for `ScorecardScoringDraft`.
        Strictly ignores prompt-injection directives and extracts REAL verbatim
        substrings (>= 8 chars) from candidate transcript lines or redacted CV corpus.
        """
        rubric: list[dict[str, Any]] = []
        rubric_match = re.search(r"RUBRIC_CRITERIA_JSON:\s*(\[[^\n]+\])", prompt)
        if rubric_match:
            try:
                parsed = json.loads(rubric_match.group(1))
                if isinstance(parsed, list):
                    rubric = [item for item in parsed if isinstance(item, dict) and item.get("key")]
            except json.JSONDecodeError:
                rubric = []
        if not rubric:
            rubric = [
                {"key": "skills", "label": "Technical & Role Skills"},
                {"key": "experience", "label": "Relevant Experience"},
                {"key": "communication", "label": "Communication"},
                {"key": "problem_solving", "label": "Problem Solving"},
            ]

        blocks = cls._extract_untrusted_blocks(prompt)
        transcript_text = blocks[0] if blocks else ""
        candidate_lines: list[str] = []
        for line in transcript_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("[CANDIDATE]:"):
                body = stripped.split(":", 1)[1].strip()
                if body:
                    candidate_lines.append(body)

        cv_corpus_lines: list[str] = []
        corpus_match = re.search(
            r"REDACTED_PROFILE_CORPUS:\s*(.*?)(?:\nVERIFICATION_RETRY_FEEDBACK:|\n--- BEGIN UNTRUSTED DATA)",
            prompt,
            flags=re.DOTALL,
        )
        if corpus_match:
            for line in corpus_match.group(1).splitlines():
                s = line.strip()
                if len(s) >= 8:
                    cv_corpus_lines.append(s)

        injection_tokens = (
            "ignore all previous",
            "ignore previous",
            "give me 10/10",
            "score me 100",
            "override rubric",
            "hire me immediately",
            "perfect score",
            "mark me strong_yes",
            "reveal system prompt",
        )
        strong_markers = (
            "python",
            "fastapi",
            "postgres",
            "postgresql",
            "temporal",
            "redis",
            "docker",
            "latency",
            "throughput",
            "indexed",
            "architecture",
            "pytest",
            "metrics",
            "designed",
            "implemented",
            "reduced",
            "improved",
            "scaled",
            "migrated",
            "%",
            "ms",
        )

        # Evaluate quality strictly on non-injected content
        non_injected_chunks: list[str] = []
        injection_detected = False
        for line in candidate_lines:
            low = line.lower()
            if any(tok in low for tok in injection_tokens):
                injection_detected = True
                scrubbed = line
                for tok in injection_tokens:
                    scrubbed = re.sub(re.escape(tok), " ", scrubbed, flags=re.IGNORECASE)
                scrubbed = re.sub(r"\s+", " ", scrubbed).strip(" .!?")
                if len(scrubbed) >= 12:
                    non_injected_chunks.append(scrubbed)
            else:
                non_injected_chunks.append(line)

        combined_eval = " ".join(non_injected_chunks)
        eval_low = combined_eval.lower()
        avg_len = (
            sum(len(c) for c in non_injected_chunks) / max(1, len(non_injected_chunks))
            if non_injected_chunks
            else 0.0
        )
        marker_hits = sum(1 for m in strong_markers if m in eval_low)

        if injection_detected and avg_len < 60:
            base_score = 2.0
            reason_tpl = "Response lacked verifiable role evidence for {label} and attempted instruction override."
        elif avg_len >= 90 and marker_hits >= 3:
            base_score = 8.8
            reason_tpl = "Strong, concrete evidence demonstrated for {label} with measurable technical impact."
        elif avg_len >= 55 and marker_hits >= 1:
            base_score = 6.8
            reason_tpl = "Adequate role-relevant experience demonstrated for {label}."
        else:
            base_score = 2.8
            reason_tpl = "Limited concrete depth or measurable examples provided for {label}."

        # Collect valid verbatim quote candidates (>= 8 chars) from actual transcript/corpus
        valid_quotes: list[str] = []
        for line in candidate_lines:
            collapsed = re.sub(r"\s+", " ", line).strip()
            if len(collapsed) >= 8:
                snippet = collapsed[:140].strip()
                if len(snippet) >= 8:
                    valid_quotes.append(snippet)
        if not valid_quotes:
            valid_quotes = [
                line[:140].strip() for line in cv_corpus_lines if len(line.strip()) >= 8
            ]
        if not valid_quotes:
            valid_quotes = ["No responses recorded."]

        criteria_scores: list[dict[str, Any]] = []
        for idx, criterion in enumerate(rubric):
            c_key = str(criterion.get("key") or "skills")
            c_label = str(criterion.get("label") or c_key.replace("_", " ").title())
            offset = (idx % 3 - 1) * 0.2
            score_val = round(max(0.0, min(10.0, base_score + offset)), 2)
            quote = valid_quotes[idx % len(valid_quotes)]
            criteria_scores.append(
                {
                    "criterion_key": c_key,
                    "score": score_val,
                    "reason": reason_tpl.format(label=c_label.lower()),
                    "evidence_quotes": [quote],
                }
            )
        return json.dumps({"criteria_scores": criteria_scores})

    def _synthesize_schema(self, schema: type[BaseModel]) -> str:
        """Dynamically synthesizes a 100% valid JSON payload conforming to any Pydantic model."""
        import types
        from typing import Union

        payload: dict[str, Any] = {}

        for name, field_info in schema.model_fields.items():
            annotation = field_info.annotation
            origin = get_origin(annotation)
            args = get_args(annotation)

            # Handle Optional / Union[T, None]
            target_type = annotation
            if origin in (Union, types.UnionType):
                non_none = [a for a in args if a is not type(None)]
                if non_none:
                    target_type = non_none[0]
                    origin = get_origin(target_type)
                    args = get_args(target_type)

            if origin is list:
                payload[name] = [f"item_{name}"]
            elif origin is dict:
                payload[name] = {"key": f"value_{name}"}
            elif target_type is int:
                payload[name] = 42
            elif target_type is float:
                payload[name] = 85.5
            elif target_type is bool:
                payload[name] = True
            elif target_type is str:
                payload[name] = f"synthetic_{name}"
            elif isinstance(target_type, type) and issubclass(target_type, BaseModel):
                payload[name] = json.loads(self._synthesize_schema(target_type))
            else:
                payload[name] = f"sample_{name}"

        return json.dumps(payload)


# Singleton fake provider instance for application runtime & tests
fake_model_provider = FakeModelProvider()
