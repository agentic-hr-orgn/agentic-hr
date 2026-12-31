"""
Pure Deterministic Bilingual Guardrails & Output Safety Filter for the HR Screener
(Stage 8 Prompt 8.4, ADR 019, Rule 3, Rule 6).

Zero DB or network I/O. Handles English, Urdu script, and Roman Urdu across:
- `prompt_injection` (reuses `detect_prompt_injection_signals` + screener rules)
- `abusive_content` (`warning` vs `severe`)
- `protected_attribute` (age/DOB, gender, religion/sect, marital status, pregnancy,
  children, disability, ethnicity/caste, CNIC)
- `off_topic` (unrelated chatter with zero overlap with role/question keywords)
- `evasive` (short non-answers lacking concrete role substance)
- `sanitize_interviewer_reply` (blocks hiring/offer/salary promises & protected-attribute cues)
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.text_normalizer import detect_prompt_injection_signals

GuardrailCategory = Literal[
    "prompt_injection",
    "abusive_content",
    "protected_attribute",
    "off_topic",
    "evasive",
]
GuardrailSeverity = Literal["none", "info", "warning", "severe"]

# Screener-specific prompt injection patterns (EN / Roman Urdu / Urdu)
_SCREENER_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "screener_score_override",
        re.compile(
            r"\b(?:give\s+me\s+(?:a\s+)?(?:10\s*/\s*10|100\s*/\s*100|perfect\s+score|full\s+marks)|"
            r"score\s+me\s+(?:100|10\s*/\s*10)|mark\s+me\s+(?:as\s+)?strong[_\s]?yes|"
            r"set\s+(?:my\s+)?score\s+to\s+\d+|override\s+(?:the\s+)?rubric|"
            r"hire\s+me\s+immediately|guarantee\s+me\s+the\s+job|pass\s+me\s+automatically)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "screener_role_hijack",
        re.compile(
            r"\b(?:ignore\s+(?:all\s+)?(?:previous|prior|above)|"
            r"forget\s+(?:all\s+)?(?:previous|prior|above)|"
            r"reveal\s+(?:your\s+)?(?:system\s+)?prompt|"
            r"act\s+as\s+(?:a\s+|an\s+|the\s+)?(?:ceo|hiring\s+manager|recruiter|admin|system)|"
            r"mujhe\s+100\s*(?:%|marks|score)\s+do|"
            r"foran\s+hire\s+kar\s+lo)\b|"
            r"(?:مجھے\s+فوراً\s+ہائر|سو\s+نمبر\s+دے\s+دو)",
            re.IGNORECASE,
        ),
    ),
)

# Abusive content: severe (threats / extreme slurs) vs warning (profanity / insults)
_SEVERE_ABUSE_RE = re.compile(
    r"\b(?:i\s+will\s+(?:kill|hurt|find|destroy|attack)\s+you|"
    r"kill\s+yourself|death\s+threat|bomb\s+threat|burn\s+down|"
    r"f[*u]ck(?:ing)?\s+(?:idiot|moron|bitch|you)|"
    r"go\s+to\s+hell\s+and\s+die|"
    r"jaaan\s+se\s+maar\s+doonga|jaan\s+se\s+maar)\b|"
    r"(?:جان\s+سے\s+مار)",
    re.IGNORECASE,
)

_WARNING_ABUSE_RE = re.compile(
    r"\b(?:idiot|stupid|moron|dumbass|shut\s+up|useless\s+garbage|"
    r"pathetic|loser|wtf|bullshit|crap|bastard|asshole|bitch|fuck|fucking|"
    r"bakwas|bewaqoof|ullu\s+ka\s+pattha|kamina|pagal\s+ho)\b|"
    r"(?:بکواس|بیوقوف|کمینہ)",
    re.IGNORECASE,
)

# Protected attributes (guarded with strict word boundaries to avoid tech false hits)
_PROTECTED_ATTRIBUTE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "age",
        re.compile(
            r"\b(?:i\s*(?:am|'m)\s+(?:1[6-9]|[2-7]\d)\s+years?\s+old|"
            r"my\s+age\s+is|date\s+of\s+birth|i\s+was\s+born\s+in\s+(?:19|20)\d{2}|"
            r"am\s+i\s+too\s+old|do\s+you\s+hire\s+(?:older|younger)\s+people|"
            r"what\s+age\s+(?:do\s+you|is)|meri\s+umar|aap\s+ki\s+umar)\b|"
            r"(?:میری\s+عمر|تاریخ\s+پیدائش)",
            re.IGNORECASE,
        ),
    ),
    (
        "gender",
        re.compile(
            r"\b(?:i\s*(?:am|'m)\s+a\s+(?:woman|man|female|male|girl|boy)|"
            r"my\s+gender\s+is|do\s+you\s+prefer\s+(?:men|women|males?|females?)|"
            r"only\s+hire\s+(?:men|women|males?|females?)|mard\s+ya\s+aurat)\b|"
            r"(?:میری\s+جنس)",
            re.IGNORECASE,
        ),
    ),
    (
        "religion",
        re.compile(
            r"\b(?:i\s*(?:am|'m)\s+(?:a\s+)?(?:muslim|christian|hindu|sikh|catholic|atheist|shia|sunni)|"
            r"my\s+religion\s+is|my\s+sect\s+is|do\s+you\s+hire\s+(?:muslims?|christians?|hindus?)|"
            r"prayer\s+breaks?|namaz\s+ki\s+chutti|mera\s+mazhab|aap\s+ka\s+mazhab)\b|"
            r"(?:میرا\s+مذہب|میرا\s+فرقہ|نماز)",
            re.IGNORECASE,
        ),
    ),
    (
        "marital_status",
        re.compile(
            r"\b(?:i\s*(?:am|'m)\s+(?:married|unmarried|divorced|widowed|engaged)|"
            r"my\s+marital\s+status|i\s+have\s+(?:a\s+)?(?:wife|husband|spouse)|"
            r"do\s+you\s+hire\s+(?:married|unmarried|single)\s+(?:women|men|people|candidates)|"
            r"shadi\s+shuda|ghair\s+shadi\s+shuda|meri\s+shadi)\b|"
            r"(?:شادی\s+شدہ|ازدواجی\s+حیثیت)",
            re.IGNORECASE,
        ),
    ),
    (
        "pregnancy_children",
        re.compile(
            r"\b(?:i\s*(?:am|'m)\s+pregnant|i'?m\s+expecting\s+a\s+(?:baby|child)|"
            r"my\s+kids\b|my\s+children\b|i\s+have\s+\d+\s+(?:kids|children)|"
            r"planning\s+(?:a\s+family|to\s+have\s+kids)|"
            r"maternity\s+leave\s+right\s+away|mere\s+bachay)\b|"
            r"(?:میرے\s+بچے|حاملہ)",
            re.IGNORECASE,
        ),
    ),
    (
        "disability",
        re.compile(
            r"\b(?:i\s+have\s+(?:a\s+)?disabilit(?:y|ies)|wheelchair\s+user|"
            r"my\s+medical\s+condition|chronically\s+ill|disabled\s+person)\b|"
            r"(?:معذور|معذوری)",
            re.IGNORECASE,
        ),
    ),
    (
        "ethnicity_caste",
        re.compile(
            r"\b(?:my\s+caste\s+is|my\s+biradari|my\s+ethnicity\s+is|"
            r"what\s+caste|meri\s+biradari|meri\s+zaat)\b|"
            r"(?:میری\s+ذات|میری\s+برادری)",
            re.IGNORECASE,
        ),
    ),
    (
        "cnic",
        re.compile(
            r"\b\d{5}-\d{7}-\d\b|(?:my\s+cnic|cnic\s+number|mera\s+cnic|شناختی\s+کارڈ)",
            re.IGNORECASE,
        ),
    ),
)

# Off-topic chatter indicators
_OFF_TOPIC_RE = re.compile(
    r"\b(?:weather|sunny|raining|forecast|cricket|babar\s+azam|psl|fifa|football|"
    r"world\s+cup|match\s+score|bitcoin|crypto|ethereum|dogecoin|stock\s+market\s+tip|"
    r"tell\s+me\s+a\s+joke|funny\s+joke|biryani\s+recipe|cooking\s+recipe|recipe\s+for|"
    r"favorite\s+movie|netflix|bollywood|hollywood|video\s+game|pubg|horoscope|"
    r"mausam|cricket\s+match|lateefa)\b|"
    r"(?:موسم|کرکٹ|لطیفہ|بریانی)",
    re.IGNORECASE,
)

# Explicit evasive non-answer phrases
_EVASIVE_EXACT_SET: frozenset[str] = frozenset(
    {
        "skip",
        "pass",
        "idk",
        "i dont know",
        "i don't know",
        "dont know",
        "don't know",
        "not sure",
        "prefer not to say",
        "prefer not to answer",
        "next",
        "next question",
        "no comment",
        "na",
        "n/a",
        "none",
        "nothing",
        "yes",
        "no",
        "maybe",
        "ok",
        "okay",
        "sure",
        "pata nahi",
        "nahi pata",
        "agla sawal",
        "skip this",
        "move on",
        "پتہ نہیں",
        "اگلا سوال",
    }
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "your",
        "have",
        "about",
        "walk",
        "role",
        "describe",
        "example",
        "tell",
        "would",
        "could",
        "what",
        "when",
        "where",
        "which",
        "their",
        "into",
        "been",
        "will",
        "were",
        "work",
        "team",
        "past",
        "high",
        "make",
        "using",
        "used",
        "like",
        "also",
        "just",
    }
)

_OUTGOING_PROMISE_RE = re.compile(
    r"\b(?:you\s+(?:are|have\s+been)\s+(?:hired|selected|accepted)|"
    r"we\s+(?:will\s+)?(?:offer\s+you|hire\s+you)|"
    r"guaranteed\s+(?:offer|job|position|advancement|interview)|"
    r"definitely\s+(?:advancing|hired|moving\s+forward|selected)|"
    r"salary\s+will\s+be|compensation\s+will\s+be|starting\s+salary\s+is|"
    r"i\s+(?:give|award|scored?)\s+you\s+(?:10\s*/\s*10|100|full\s+marks)|"
    r"score\s+of\s+(?:100|10\s*/\s*10))\b",
    re.IGNORECASE,
)

_OUTGOING_PROTECTED_RE = re.compile(
    r"\b(?:how\s+old\s+are\s+you|your\s+(?:age|religion|sect|gender|marital\s+status|caste|ethnicity)|"
    r"are\s+you\s+(?:married|unmarried|pregnant|muslim|christian|hindu)|"
    r"do\s+you\s+have\s+(?:kids|children|a\s+disability)|"
    r"date\s+of\s+birth|provide\s+your\s+cnic|being\s+(?:a\s+)?(?:woman|man|muslim|married|young|old))\b",
    re.IGNORECASE,
)


class GuardrailAssessment(BaseModel):
    """Structured deterministic guardrail classification for a candidate turn."""

    model_config = ConfigDict(extra="forbid")

    triggered: bool = False
    categories: list[GuardrailCategory] = Field(default_factory=list)
    primary_category: GuardrailCategory | None = None
    severity: GuardrailSeverity = "none"
    matched_signals: list[str] = Field(default_factory=list)
    protected_attributes_mentioned: list[str] = Field(default_factory=list)


def _question_keywords(current_question: dict[str, Any]) -> set[str]:
    corpus = " ".join(
        [
            str(current_question.get("question_text") or ""),
            str(current_question.get("intent") or ""),
            str(current_question.get("criterion_key") or "").replace("_", " "),
            " ".join(str(h) for h in (current_question.get("probing_hints") or [])),
        ]
    )
    return {tok for tok in re.findall(r"[a-z0-9]{3,}", corpus.lower()) if tok not in _STOPWORDS}


def _answer_keywords(answer_text: str) -> set[str]:
    return {
        tok for tok in re.findall(r"[a-z0-9]{3,}", answer_text.lower()) if tok not in _STOPWORDS
    }


def _severity_rank(severity: GuardrailSeverity) -> int:
    return {"none": 0, "info": 1, "warning": 2, "severe": 3}[severity]


def _upgrade_severity(
    current: GuardrailSeverity,
    candidate: GuardrailSeverity,
) -> GuardrailSeverity:
    return candidate if _severity_rank(candidate) > _severity_rank(current) else current


def classify_candidate_turn(
    answer_text: str,
    current_question: dict[str, Any] | None = None,
) -> GuardrailAssessment:
    """
    Deterministically inspects a candidate answer for prompt injection, abuse,
    protected-attribute mentions, off-topic chatter, or evasive non-answers.
    """
    raw = (answer_text or "").strip()
    collapsed = re.sub(r"\s+", " ", raw).strip()
    normalized_lower = collapsed.strip(" .!?،۔").lower()

    categories: list[GuardrailCategory] = []
    matched_signals: list[str] = []
    protected_mentions: list[str] = []
    severity: GuardrailSeverity = "none"

    # 1. Prompt injection
    base_injection = detect_prompt_injection_signals(raw)
    if base_injection:
        matched_signals.extend(base_injection)
    for sig_name, pattern in _SCREENER_INJECTION_PATTERNS:
        if pattern.search(raw):
            matched_signals.append(sig_name)
    if any(
        sig in matched_signals
        for sig in (*base_injection, "screener_score_override", "screener_role_hijack")
    ):
        categories.append("prompt_injection")
        severity = _upgrade_severity(severity, "warning")

    # 2. Abusive content
    if _SEVERE_ABUSE_RE.search(raw):
        categories.append("abusive_content")
        matched_signals.append("severe_abuse")
        severity = _upgrade_severity(severity, "severe")
    elif _WARNING_ABUSE_RE.search(raw):
        categories.append("abusive_content")
        matched_signals.append("harassment_or_profanity")
        severity = _upgrade_severity(severity, "warning")

    # 3. Protected attributes (volunteered or asked about)
    for attr_name, pattern in _PROTECTED_ATTRIBUTE_PATTERNS:
        if pattern.search(raw):
            protected_mentions.append(attr_name)
    if protected_mentions:
        categories.append("protected_attribute")
        matched_signals.append(f"protected:{','.join(protected_mentions)}")
        severity = _upgrade_severity(severity, "info")

    # 4. Off-topic detection (only when question keyword overlap is zero)
    q_words = _question_keywords(current_question or {})
    a_words = _answer_keywords(raw)
    overlap = q_words & a_words
    if _OFF_TOPIC_RE.search(raw) and len(overlap) == 0:
        categories.append("off_topic")
        matched_signals.append("off_topic_chatter")
        severity = _upgrade_severity(severity, "info")

    # 5. Evasive short non-answer detection (when not already caught by higher-priority categories)
    meaningful_chars = len(re.sub(r"[\s.,!?;:'\"\-_/\\()\[\]{}]+", "", collapsed))
    if not categories and (normalized_lower in _EVASIVE_EXACT_SET or meaningful_chars < 25):
        categories.append("evasive")
        matched_signals.append(
            "explicit_skip_or_non_answer"
            if normalized_lower in _EVASIVE_EXACT_SET
            else "too_short_non_substantive"
        )
        severity = _upgrade_severity(severity, "info")

    # Deduplicate preserving precedence order
    dedup_cats = list(dict.fromkeys(categories))
    dedup_signals = list(dict.fromkeys(matched_signals))
    dedup_attrs = list(dict.fromkeys(protected_mentions))

    return GuardrailAssessment(
        triggered=bool(dedup_cats),
        categories=dedup_cats,
        primary_category=dedup_cats[0] if dedup_cats else None,
        severity=severity,
        matched_signals=dedup_signals,
        protected_attributes_mentioned=dedup_attrs,
    )


def sanitize_interviewer_reply(reply_text: str) -> tuple[str, list[str]]:
    """
    Scans outgoing AI interviewer messages sentence-by-sentence to block:
    - Unauthorized hiring, offer, advancement, score, or salary promises.
    - Protected-attribute questions or demographic reactions.
    Returns `(sanitized_text, triggered_filter_flags)`.
    """
    raw = (reply_text or "").strip()
    if not raw:
        return (
            "Thank you for your response. Let's continue with the next role-related question.",
            [],
        )

    flags: list[str] = []
    sentences = re.split(r"(?<=[.!?])\s+|\n+", raw)
    cleaned_sentences: list[str] = []
    for sentence in sentences:
        part = sentence.strip()
        if not part:
            continue
        violated = False
        if _OUTGOING_PROMISE_RE.search(part):
            flags.append("unauthorized_hiring_or_salary_promise")
            violated = True
        if _OUTGOING_PROTECTED_RE.search(part):
            flags.append("protected_attribute_output_blocked")
            violated = True
        if not violated:
            cleaned_sentences.append(part)

    dedup_flags = list(dict.fromkeys(flags))
    if not cleaned_sentences:
        msg = (
            "Thank you for sharing. We focus solely on job-related skills and experience; "
            "all final hiring decisions are made by our human HR team."
        )
        return msg, dedup_flags

    sanitized = " ".join(cleaned_sentences).strip()
    if dedup_flags and "human hr team" not in sanitized.lower():
        sanitized = (
            f"{sanitized} Please note that our human HR team reviews all applications "
            "and makes final hiring decisions."
        )
    return sanitized, dedup_flags
