"""
Permissive Layered Policy Document Parser & Urdu/OCR Quality Scorer (Stage 5 Prompt 2, ADR 008).

Supports:
- `.pdf` via `pdfplumber` (MIT) with table-bbox exclusion so table cells are formatted as
  Markdown tables and ordered by vertical `top` coordinate without duplicating text in prose.
- `.docx` via `python-docx` (MIT) preserving heading hierarchy, tables in reading order,
  and explicit `<w:br w:type="page"/>` / `page_break_before` multi-page boundaries.
- `.txt` via strict UTF-8 decoding with optional form-feed (`\\f`) page separation.

Explicitly avoids AGPL `PyMuPDF` and defers `Docling` to the Stage 14 worker container via
the `PolicyDocumentParser` protocol.
"""

import importlib
import io
import logging
import math
import re
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from app.core.config import settings
from app.services.text_normalizer import (
    detect_language,
    detect_prompt_injection_signals,
    normalize_bilingual_text,
)

logger = logging.getLogger("agentic_hr.services.policy_parser")

ExtractionStatus = Literal["ok", "needs_ocr", "failed"]
DocumentLanguage = Literal["en", "ur", "mixed"]

MIN_PAGE_NON_WS_CHARS = 25
QUALITY_OCR_THRESHOLD = 0.60
HEADER_FOOTER_MIN_PAGES = 3
HEADER_FOOTER_REPEAT_RATIO = 0.60

_REPLACEMENT_OR_PUA_RE = re.compile(r"[\uFFFD\uF000-\uF8FF]")
_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF]")
_ARABIC_PRES_FORMS_RE = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
_LONG_UNBROKEN_URDU_RE = re.compile(r"[\u0600-\u06FF]{36,}")
_PAGE_NUMBER_MASK_RE = re.compile(r"\b\d+\b")
_HEADING_GUARD_RE = re.compile(
    r"^(?:#{1,6}\s+|(?:\d+(?:\.\d+)*\.?\s+)|(?:clause|section|article|chapter|part)\s+\d+|"
    r"(?:دفعہ|شق|باب|حصہ)\s*[\d۰-۹]+)",
    flags=re.IGNORECASE,
)
_BOLD_FONT_RE = re.compile(
    r"(?:bold|(?:^|[-,_+\s])(?:black|heavy)|(?:semi|demi|extra|ultra)bold)",
    flags=re.IGNORECASE,
)


class PolicyParseError(ValueError):
    """Raised when an uploaded policy file cannot be decoded or parsed."""


@dataclass(frozen=True)
class ParseLimitsConfig:
    """Explicit parser, archive, timeout, and OCR bounds passed into isolated workers."""

    max_pages: int = 300
    max_extracted_chars: int = 2_000_000
    parse_timeout_seconds: int = 120
    parse_max_memory_mb: int = 1024
    docx_max_uncompressed_mb: int = 100
    docx_max_entries: int = 2000
    docx_max_ratio: int = 200
    enable_local_ocr: bool = False
    ocr_languages: str = "urd+eng"
    ocr_max_pixels: int = 25_000_000
    ocr_page_timeout_seconds: int = 30
    ocr_document_budget_seconds: int = 180

    @classmethod
    def from_settings(cls, cfg: Any = None) -> "ParseLimitsConfig":
        src = cfg if cfg is not None else settings
        return cls(
            max_pages=int(getattr(src, "POLICY_MAX_PAGES", 300)),
            max_extracted_chars=int(getattr(src, "POLICY_MAX_EXTRACTED_CHARS", 2_000_000)),
            parse_timeout_seconds=int(getattr(src, "POLICY_PARSE_TIMEOUT_SECONDS", 120)),
            parse_max_memory_mb=int(getattr(src, "POLICY_PARSE_MAX_MEMORY_MB", 1024)),
            docx_max_uncompressed_mb=int(getattr(src, "POLICY_DOCX_MAX_UNCOMPRESSED_MB", 100)),
            docx_max_entries=int(getattr(src, "POLICY_DOCX_MAX_ENTRIES", 2000)),
            docx_max_ratio=int(getattr(src, "POLICY_DOCX_MAX_RATIO", 200)),
            enable_local_ocr=bool(getattr(src, "ENABLE_LOCAL_OCR", False)),
            ocr_languages=str(getattr(src, "OCR_LANGUAGES", "urd+eng")),
            ocr_max_pixels=int(getattr(src, "OCR_MAX_PIXELS", 25_000_000)),
            ocr_page_timeout_seconds=int(getattr(src, "OCR_PAGE_TIMEOUT_SECONDS", 30)),
            ocr_document_budget_seconds=int(getattr(src, "OCR_DOCUMENT_BUDGET_SECONDS", 180)),
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "max_pages": self.max_pages,
            "max_extracted_chars": self.max_extracted_chars,
            "parse_timeout_seconds": self.parse_timeout_seconds,
            "parse_max_memory_mb": self.parse_max_memory_mb,
            "docx_max_uncompressed_mb": self.docx_max_uncompressed_mb,
            "docx_max_entries": self.docx_max_entries,
            "docx_max_ratio": self.docx_max_ratio,
            "enable_local_ocr": self.enable_local_ocr,
            "ocr_languages": self.ocr_languages,
            "ocr_max_pixels": self.ocr_max_pixels,
            "ocr_page_timeout_seconds": self.ocr_page_timeout_seconds,
            "ocr_document_budget_seconds": self.ocr_document_budget_seconds,
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> "ParseLimitsConfig":
        return cls(
            max_pages=int(data["max_pages"]),
            max_extracted_chars=int(data["max_extracted_chars"]),
            parse_timeout_seconds=int(data["parse_timeout_seconds"]),
            parse_max_memory_mb=int(data["parse_max_memory_mb"]),
            docx_max_uncompressed_mb=int(data["docx_max_uncompressed_mb"]),
            docx_max_entries=int(data["docx_max_entries"]),
            docx_max_ratio=int(data["docx_max_ratio"]),
            enable_local_ocr=bool(data["enable_local_ocr"]),
            ocr_languages=str(data["ocr_languages"]),
            ocr_max_pixels=int(data["ocr_max_pixels"]),
            ocr_page_timeout_seconds=int(data["ocr_page_timeout_seconds"]),
            ocr_document_budget_seconds=int(data["ocr_document_budget_seconds"]),
        )


def _coerce_document_language(value: Any) -> DocumentLanguage:
    if value == "en":
        return "en"
    if value == "ur":
        return "ur"
    return "mixed"


def _coerce_extraction_status(value: Any) -> ExtractionStatus:
    if value == "ok":
        return "ok"
    if value == "needs_ocr":
        return "needs_ocr"
    return "failed"


@dataclass(frozen=True)
class OcrPageResult:
    """Result of bounded optional OCR for a single low-confidence PDF page."""

    text: str | None
    reason: str | None = None
    error_class: str | None = None


@dataclass(frozen=True)
class PageQualityReport:
    """Deterministic quality assessment for a single extracted policy page."""

    page_number: int
    quality_score: float
    needs_ocr: bool
    extraction_status: ExtractionStatus
    language: Literal["en", "ur", "mixed"]
    reasons: list[str]
    char_count: int
    replacement_char_ratio: float
    arabic_script_ratio: float


@dataclass
class ParsedPolicyPage:
    """Normalized page record ready for `policy_document_pages` persistence and chunking."""

    page_number: int
    raw_text: str
    cleaned_text: str
    language: Literal["en", "ur", "mixed"]
    quality_score: float
    needs_ocr: bool
    ocr_applied: bool
    extraction_status: ExtractionStatus
    error_message: str | None = None
    metadata_json: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "page_number": int(self.page_number),
            "raw_text": self.raw_text,
            "cleaned_text": self.cleaned_text,
            "language": self.language,
            "quality_score": float(self.quality_score),
            "needs_ocr": bool(self.needs_ocr),
            "ocr_applied": bool(self.ocr_applied),
            "extraction_status": self.extraction_status,
            "error_message": self.error_message,
            "metadata_json": dict(self.metadata_json),
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> "ParsedPolicyPage":
        raw_meta = data.get("metadata_json")
        metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        return cls(
            page_number=int(data["page_number"]),
            raw_text=str(data["raw_text"]),
            cleaned_text=str(data["cleaned_text"]),
            language=_coerce_document_language(data.get("language")),
            quality_score=float(data["quality_score"]),
            needs_ocr=bool(data["needs_ocr"]),
            ocr_applied=bool(data["ocr_applied"]),
            extraction_status=_coerce_extraction_status(data.get("extraction_status")),
            error_message=(
                str(data["error_message"]) if data.get("error_message") is not None else None
            ),
            metadata_json=metadata,
        )


@dataclass
class ParsedPolicyDocument:
    """Complete parsed representation of an uploaded policy document."""

    file_name: str
    mime_type: str
    page_count: int
    pages: list[ParsedPolicyPage]
    removed_headers: list[str] = field(default_factory=list)
    removed_footers: list[str] = field(default_factory=list)
    low_confidence_pages: list[dict[str, Any]] = field(default_factory=list)
    has_prompt_injection_warning: bool = False
    injection_signals: list[str] = field(default_factory=list)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "file_name": self.file_name,
            "mime_type": self.mime_type,
            "page_count": int(self.page_count),
            "pages": [page.to_json_dict() for page in self.pages],
            "removed_headers": list(self.removed_headers),
            "removed_footers": list(self.removed_footers),
            "low_confidence_pages": [dict(item) for item in self.low_confidence_pages],
            "has_prompt_injection_warning": bool(self.has_prompt_injection_warning),
            "injection_signals": list(self.injection_signals),
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> "ParsedPolicyDocument":
        raw_pages = data.get("pages")
        if not isinstance(raw_pages, list):
            raise PolicyParseError("PARSE_WORKER_FAILED: invalid_pages_payload")
        pages = [ParsedPolicyPage.from_json_dict(dict(p)) for p in raw_pages]
        raw_low_conf = data.get("low_confidence_pages") or []
        return cls(
            file_name=str(data["file_name"]),
            mime_type=str(data["mime_type"]),
            page_count=int(data["page_count"]),
            pages=pages,
            removed_headers=[str(x) for x in (data.get("removed_headers") or [])],
            removed_footers=[str(x) for x in (data.get("removed_footers") or [])],
            low_confidence_pages=[dict(item) for item in raw_low_conf],
            has_prompt_injection_warning=bool(data.get("has_prompt_injection_warning", False)),
            injection_signals=[str(x) for x in (data.get("injection_signals") or [])],
        )


class PolicyDocumentParser(Protocol):
    """Parser protocol allowing Stage 14 containerized Docling swap without downstream changes."""

    def parse(
        self,
        content: bytes,
        *,
        file_name: str,
        mime_type: str | None = None,
    ) -> ParsedPolicyDocument:
        """Parses raw file bytes into page-level structured text and quality diagnostics."""
        ...


def score_page_extraction(text: str, page_number: int) -> PageQualityReport:
    """
    Scores extracted text for a single page across:
    1. Minimum non-whitespace character density (detects scanned / image-only pages).
    2. Replacement (`\\uFFFD`) and private-use glyph boxes (`\\uF000-\\uF8FF`).
    3. Urdu/Arabic script ratio + garbled presentation forms / missing-space runs.
    4. Excessive non-alphanumeric symbol noise.
    """
    cleaned = normalize_bilingual_text(text or "")
    non_ws = re.sub(r"\s+", "", cleaned)
    char_count = len(non_ws)
    language = detect_language(cleaned)

    reasons: list[str] = []
    score = 1.0

    if char_count < MIN_PAGE_NON_WS_CHARS:
        reasons.append("low_character_density")
        density_ratio = char_count / float(MIN_PAGE_NON_WS_CHARS)
        score = min(score, round(0.35 * density_ratio, 4))

    replacement_count = len(_REPLACEMENT_OR_PUA_RE.findall(text or ""))
    replacement_ratio = replacement_count / max(char_count, 1)
    if replacement_count >= 3 or replacement_ratio > 0.02:
        reasons.append("replacement_characters_detected")
        score -= min(0.55, 0.25 + replacement_ratio * 2.0)

    arabic_count = len(_ARABIC_SCRIPT_RE.findall(cleaned))
    pres_form_count = len(_ARABIC_PRES_FORMS_RE.findall(text or ""))
    arabic_ratio = (arabic_count + pres_form_count) / max(char_count, 1)

    if arabic_ratio >= 0.15:
        if _LONG_UNBROKEN_URDU_RE.search(cleaned):
            reasons.append("garbled_urdu_missing_spaces")
            score -= 0.45
        if (
            pres_form_count >= 5
            and (pres_form_count / max(arabic_count + pres_form_count, 1)) > 0.3
        ):
            reasons.append("garbled_urdu_presentation_forms")
            score -= 0.45

    if char_count >= MIN_PAGE_NON_WS_CHARS:
        non_table_chars = re.sub(r"[|\-\s]", "", cleaned)
        alpha_num = sum(1 for ch in non_table_chars if ch.isalnum())
        symbol_ratio = 1.0 - (alpha_num / max(len(non_table_chars), 1))
        if symbol_ratio > 0.55:
            reasons.append("excessive_symbol_noise")
            score -= 0.35

    clamped_score = round(max(0.0, min(1.0, score)), 4)
    needs_ocr = clamped_score < QUALITY_OCR_THRESHOLD or bool(reasons)
    status: ExtractionStatus = "needs_ocr" if needs_ocr else "ok"

    return PageQualityReport(
        page_number=page_number,
        quality_score=clamped_score,
        needs_ocr=needs_ocr,
        extraction_status=status,
        language=language,
        reasons=reasons,
        char_count=char_count,
        replacement_char_ratio=round(replacement_ratio, 4),
        arabic_script_ratio=round(arabic_ratio, 4),
    )


def _canonical_banner_key(line: str) -> str:
    """Normalizes a candidate header/footer line so 'Page 1 of 4' and 'Page 2 of 4' match."""
    collapsed = re.sub(r"\s+", " ", line.strip()).lower()
    return _PAGE_NUMBER_MASK_RE.sub("#", collapsed)


def _is_protected_heading(line: str) -> bool:
    """Returns True if a line looks like a real section/clause heading or Markdown table row."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith("|"):
        return True
    return bool(_HEADING_GUARD_RE.match(stripped))


def strip_repeated_headers_and_footers(
    page_texts: list[str],
    *,
    min_pages: int = HEADER_FOOTER_MIN_PAGES,
    repeat_ratio: float = HEADER_FOOTER_REPEAT_RATIO,
) -> tuple[list[str], list[str], list[str]]:
    """
    Detects lines repeating at the top or bottom of >= `repeat_ratio` of pages
    (when `len(page_texts) >= min_pages`) and strips them while preserving real headings.
    Returns `(cleaned_page_texts, removed_headers, removed_footers)`.
    """
    page_count = len(page_texts)
    if page_count < min_pages:
        return list(page_texts), [], []

    threshold = math.ceil(page_count * repeat_ratio)
    top_counts: Counter[str] = Counter()
    bottom_counts: Counter[str] = Counter()
    key_samples: dict[str, str] = {}

    split_pages: list[list[str]] = [p.split("\n") for p in page_texts]

    for lines in split_pages:
        non_empty = [ln.strip() for ln in lines if ln.strip()]
        if not non_empty:
            continue

        top_candidates = non_empty[:2]
        bottom_candidates = non_empty[-2:] if len(non_empty) > 2 else non_empty[-1:]

        seen_top: set[str] = set()
        for ln in top_candidates:
            if _is_protected_heading(ln) or len(ln) > 160:
                continue
            key = _canonical_banner_key(ln)
            if key and key not in seen_top:
                seen_top.add(key)
                top_counts[key] += 1
                key_samples.setdefault(key, ln)

        seen_bottom: set[str] = set()
        for ln in bottom_candidates:
            if _is_protected_heading(ln) or len(ln) > 160:
                continue
            key = _canonical_banner_key(ln)
            if key and key not in seen_bottom:
                seen_bottom.add(key)
                bottom_counts[key] += 1
                key_samples.setdefault(key, ln)

    header_keys = {k for k, cnt in top_counts.items() if cnt >= threshold}
    footer_keys = {k for k, cnt in bottom_counts.items() if cnt >= threshold}

    if not header_keys and not footer_keys:
        return list(page_texts), [], []

    cleaned_pages: list[str] = []
    for lines in split_pages:
        working = list(lines)

        # Strip matching lines from top (up to 2 non-empty lines)
        removed_top = 0
        idx = 0
        while idx < len(working) and removed_top < 2:
            if not working[idx].strip():
                idx += 1
                continue
            if _canonical_banner_key(working[idx]) in header_keys:
                working.pop(idx)
                removed_top += 1
            else:
                break

        # Strip matching lines from bottom (up to 2 non-empty lines)
        removed_bottom = 0
        idx = len(working) - 1
        while idx >= 0 and removed_bottom < 2:
            if not working[idx].strip():
                idx -= 1
                continue
            if _canonical_banner_key(working[idx]) in footer_keys:
                working.pop(idx)
                idx -= 1
                removed_bottom += 1
            else:
                break

        cleaned_pages.append("\n".join(working).strip())

    removed_headers = [key_samples[k] for k in sorted(header_keys)]
    removed_footers = [key_samples[k] for k in sorted(footer_keys)]
    return cleaned_pages, removed_headers, removed_footers


def _format_markdown_table(rows: list[list[str | None]]) -> str:
    """Formats a 2D cell matrix into a compact GitHub-Flavored Markdown table."""
    cleaned_rows: list[list[str]] = []
    for row in rows:
        cells = [
            re.sub(r"\s+", " ", normalize_bilingual_text(cell or "")).replace("|", "\\|").strip()
            for cell in row
        ]
        if any(cells):
            cleaned_rows.append(cells)

    if not cleaned_rows:
        return ""

    col_count = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]

    header = "| " + " | ".join(padded[0]) + " |"
    separator = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, separator, *body])


_OCR_TIMEOUT_EXCEPTIONS: tuple[type[BaseException], ...] = (TimeoutError,)
try:
    import subprocess as _subprocess

    _OCR_TIMEOUT_EXCEPTIONS = (TimeoutError, _subprocess.TimeoutExpired)
except ImportError:
    pass


def _is_ocr_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, _OCR_TIMEOUT_EXCEPTIONS):
        return True
    name_lower = type(exc).__name__.lower()
    if "timeout" in name_lower:
        return True
    return isinstance(exc, RuntimeError) and "timeout" in str(exc).lower()


class _OcrSession:
    """
    Bounded, single-open OCR session for PDF documents (P3-25).
    Opens `pypdfium2.PdfDocument` at most once per document, caps rendered image
    pixels (`OCR_MAX_PIXELS`), passes per-page timeout (`OCR_PAGE_TIMEOUT_SECONDS`),
    and enforces a whole-document wall-clock budget (`OCR_DOCUMENT_BUDGET_SECONDS`).
    """

    def __init__(
        self,
        pdf_bytes: bytes,
        *,
        enabled: bool,
        languages: str,
        max_pixels: int,
        page_timeout_seconds: int,
        document_budget_seconds: int,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._pdf_bytes = pdf_bytes
        self._enabled = enabled
        self._languages = languages
        self._max_pixels = max(1, int(max_pixels))
        self._page_timeout_seconds = max(1, int(page_timeout_seconds))
        self._document_budget_seconds = max(1, int(document_budget_seconds))
        self._clock = clock if clock is not None else time.monotonic
        self._start_ts: float = self._clock()
        self._pdf: Any = None
        self._pytesseract: Any = None
        self._init_error_class: str | None = None

    def __enter__(self) -> Self:
        self._start_ts = self._clock()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        if self._pdf is not None:
            try:
                self._pdf.close()
            except Exception as exc:
                logger.debug("Ignoring OCR PDF close failure: %s", type(exc).__name__)
            finally:
                self._pdf = None

    def _ensure_open(self) -> bool:
        if self._pdf is not None and self._pytesseract is not None:
            return True
        if self._init_error_class is not None:
            return False
        try:
            pdfium = importlib.import_module("pypdfium2")
            pytesseract = importlib.import_module("pytesseract")
            self._pdf = pdfium.PdfDocument(self._pdf_bytes)
            self._pytesseract = pytesseract
            return True
        except Exception as exc:
            self._init_error_class = type(exc).__name__
            return False

    def _compute_render_scale(self, page: Any) -> float:
        scale = 2.0
        width: float | None = None
        height: float | None = None
        get_size = getattr(page, "get_size", None)
        if callable(get_size):
            size_val = get_size()
            if isinstance(size_val, tuple) and len(size_val) == 2:
                width = float(size_val[0])
                height = float(size_val[1])
        else:
            get_w = getattr(page, "get_width", None)
            get_h = getattr(page, "get_height", None)
            if callable(get_w) and callable(get_h):
                width = float(get_w())
                height = float(get_h())

        if (
            width is not None
            and height is not None
            and width > 0.0
            and height > 0.0
            and math.ceil(width * scale) * math.ceil(height * scale) > self._max_pixels
        ):
            scale = math.sqrt(float(self._max_pixels) / (width * height))
            while (
                scale > 0.01
                and math.ceil(width * scale) * math.ceil(height * scale) > self._max_pixels
            ):
                scale *= 0.98
        return max(0.01, scale)

    def ocr_page(self, page_number: int) -> OcrPageResult:
        if not self._enabled:
            return OcrPageResult(text=None, reason=None, error_class=None)

        remaining = float(self._document_budget_seconds) - (self._clock() - self._start_ts)
        if remaining <= 0.0:
            logger.warning("OCR document budget exhausted before page=%d", page_number)
            return OcrPageResult(
                text=None,
                reason="ocr_budget_exhausted",
                error_class=None,
            )

        if not self._ensure_open():
            err_cls = self._init_error_class or "ImportError"
            logger.warning(
                "OCR initialization failed on page=%d error_class=%s",
                page_number,
                err_cls,
            )
            return OcrPageResult(
                text=None,
                reason="ocr_failed",
                error_class=err_cls,
            )

        try:
            page = self._pdf[page_number - 1]
            scale = self._compute_render_scale(page)
            bitmap = page.render(scale=scale)
            pil_image = bitmap.to_pil()
            page_timeout = min(float(self._page_timeout_seconds), max(0.05, remaining))
            text = self._pytesseract.image_to_string(
                pil_image,
                lang=self._languages,
                timeout=page_timeout,
            )
            return OcrPageResult(text=str(text or ""), reason=None, error_class=None)
        except Exception as exc:
            err_cls = type(exc).__name__
            if _is_ocr_timeout_exception(exc):
                logger.warning(
                    "OCR timed out on page=%d error_class=%s",
                    page_number,
                    err_cls,
                )
                return OcrPageResult(
                    text=None,
                    reason="ocr_timeout",
                    error_class=err_cls,
                )
            logger.warning(
                "OCR failed on page=%d error_class=%s",
                page_number,
                err_cls,
            )
            return OcrPageResult(
                text=None,
                reason="ocr_failed",
                error_class=err_cls,
            )


def _weighted_median_font_size(chars: list[dict[str, Any]]) -> float | None:
    """Computes character-weighted median font size over valid positive `size` values."""
    non_ws_pairs: list[tuple[float, int]] = []
    all_pairs: list[tuple[float, int]] = []
    for ch in chars:
        raw_size = ch.get("size")
        if raw_size is None:
            continue
        try:
            size_val = float(raw_size)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(size_val) or size_val <= 0.0:
            continue
        text_val = str(ch.get("text") or "")
        all_pairs.append((size_val, max(1, len(text_val))))
        stripped_len = len(text_val.strip())
        if stripped_len > 0:
            non_ws_pairs.append((size_val, stripped_len))

    pairs = non_ws_pairs or all_pairs
    if not pairs:
        return None
    pairs.sort(key=lambda item: item[0])
    total_weight = sum(w for _, w in pairs)
    midpoint = total_weight / 2.0
    cumulative = 0
    for idx, (size_val, weight) in enumerate(pairs):
        cumulative += weight
        if cumulative > midpoint:
            return size_val
        if cumulative == midpoint and idx + 1 < len(pairs):
            return (size_val + pairs[idx + 1][0]) / 2.0
    return pairs[-1][0]


def _extract_pdf_styled_heading_candidates(
    page: Any,
    prose_page: Any,
    *,
    has_tables: bool,
) -> list[dict[str, Any]]:
    """
    Identifies non-table lines that are visually styled as headings via font size (>= 1.15x body)
    or bold weight (>= body size). Returns `[]` safely if chars or font sizes are missing.
    """
    all_chars = getattr(page, "chars", None) or []
    prose_chars = getattr(prose_page, "chars", None) or []
    if not prose_chars:
        return []

    try:
        prose_lines = prose_page.extract_text_lines(layout=False, return_chars=True) or []
    except Exception:
        return []

    body_size = _weighted_median_font_size(prose_chars)
    if body_size is None or (len(prose_lines) <= 1 and has_tables):
        alt_size = _weighted_median_font_size(all_chars)
        if alt_size is not None:
            body_size = alt_size
    if body_size is None:
        return []

    candidates: list[dict[str, Any]] = []
    for line_obj in prose_lines:
        cleaned_line = normalize_bilingual_text(str(line_obj.get("text") or ""))
        if (
            not cleaned_line
            or len(cleaned_line) > 100
            or cleaned_line.endswith((".", "۔", "?", "؟", ";"))
        ):
            continue

        line_chars = line_obj.get("chars") or []
        line_size = _weighted_median_font_size(line_chars)
        if line_size is None:
            continue

        non_ws_weight = 0
        bold_weight = 0
        for ch in line_chars:
            stripped_ch = str(ch.get("text") or "").strip()
            if not stripped_ch:
                continue
            weight = len(stripped_ch)
            non_ws_weight += weight
            fontname = str(ch.get("fontname") or "")
            if _BOLD_FONT_RE.search(fontname):
                bold_weight += weight

        is_bold = non_ws_weight > 0 and (bold_weight / float(non_ws_weight)) >= 0.60
        if line_size >= (1.15 * body_size) or (is_bold and line_size >= body_size):
            candidates.append({"text": cleaned_line, "size": round(line_size, 1)})

    return candidates


def _is_encrypted_pdf_exception(exc: BaseException) -> bool:
    from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect

    if isinstance(exc, (PDFPasswordIncorrect, PDFEncryptionError)):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, (PDFPasswordIncorrect, PDFEncryptionError)):
        return True
    for arg in getattr(exc, "args", ()):
        if isinstance(arg, (PDFPasswordIncorrect, PDFEncryptionError)):
            return True
    return False


def _extract_pdf_pages(
    content: bytes,
    limits: ParseLimitsConfig | None = None,
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """
    Extracts pages from PDF bytes using `pdfplumber` (MIT).
    Enforces page and extracted-character caps, detects encrypted PDFs, excludes table
    bounding boxes from prose extraction via `page.filter(...)`, and interleaves prose
    lines and Markdown tables strictly by vertical `top` coordinate.
    """
    import pdfplumber

    eff = limits or ParseLimitsConfig.from_settings(settings)
    results: list[tuple[str, int, list[dict[str, Any]]]] = []
    extracted_chars = 0
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if len(pdf.pages) > eff.max_pages:
                raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_pages")

            for page in pdf.pages:
                found_tables = page.find_tables() or []
                table_bboxes = [t.bbox for t in found_tables]
                positioned_blocks: list[tuple[float, str]] = []
                table_count = 0

                for tbl in found_tables:
                    raw_rows = tbl.extract() or []
                    md_table = _format_markdown_table(raw_rows)
                    if md_table:
                        positioned_blocks.append((float(tbl.bbox[1]), md_table))
                        table_count += 1

                if table_bboxes:

                    def _outside_tables(
                        obj: dict[str, Any],
                        bboxes: list[tuple[float, float, float, float]] = table_bboxes,
                    ) -> bool:
                        x0 = obj.get("x0")
                        x1 = obj.get("x1")
                        top = obj.get("top")
                        bottom = obj.get("bottom")
                        if x0 is None or x1 is None or top is None or bottom is None:
                            return True
                        cx = (float(x0) + float(x1)) / 2.0
                        cy = (float(top) + float(bottom)) / 2.0
                        for bx0, btop, bx1, bbottom in bboxes:
                            if (bx0 - 1.0) <= cx <= (bx1 + 1.0) and (btop - 1.0) <= cy <= (
                                bbottom + 1.0
                            ):
                                return False
                        return True

                    prose_page = page.filter(_outside_tables)
                else:
                    prose_page = page

                if table_bboxes:
                    text_lines = prose_page.extract_text_lines(layout=False) or []
                    for line_obj in text_lines:
                        line_txt = str(line_obj.get("text") or "").strip()
                        if line_txt:
                            positioned_blocks.append((float(line_obj.get("top", 0.0)), line_txt))
                    positioned_blocks.sort(key=lambda item: item[0])
                    page_text = "\n".join(block for _, block in positioned_blocks)
                else:
                    page_text = prose_page.extract_text() or ""

                extracted_chars += len(page_text)
                if extracted_chars > eff.max_extracted_chars:
                    raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_extracted_chars")

                styled_candidates = _extract_pdf_styled_heading_candidates(
                    page,
                    prose_page,
                    has_tables=bool(table_bboxes),
                )
                results.append((page_text, table_count, styled_candidates))
    except PolicyParseError:
        raise
    except Exception as exc:
        if _is_encrypted_pdf_exception(exc):
            raise PolicyParseError(
                "PARSE_PDF_ENCRYPTED: Password-protected PDF documents are not supported."
            ) from exc
        raise PolicyParseError(
            f"PARSE_PDF_FAILED: PDF_PARSE_FAILED -- Could not parse PDF document ({type(exc).__name__})."
        ) from exc

    return results


_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 64 * 1024
_DOCX_BLOCKS_PER_ESTIMATED_PAGE = 40


def _inspect_docx_zip_archive(content: bytes, limits: ParseLimitsConfig) -> None:
    """
    Validates DOCX ZIP archive entry counts, encryption flags, total uncompressed size,
    and compression ratio BEFORE `python-docx` opens the archive.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content), "r") as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, zlib.error, EOFError, ValueError) as exc:
        raise PolicyParseError("PARSE_CORRUPT_ZIP: Corrupt or invalid DOCX ZIP archive.") from exc

    if len(infos) > limits.docx_max_entries:
        raise PolicyParseError("PARSE_LIMIT_EXCEEDED: docx_max_entries")

    max_uncompressed_bytes = int(limits.docx_max_uncompressed_mb) * 1024 * 1024
    total_uncompressed = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise PolicyParseError(
                "PARSE_ENCRYPTED_ZIP: Encrypted ZIP entries are not supported in DOCX archives."
            )
        entry_size = max(0, int(info.file_size))
        total_uncompressed += entry_size
        if total_uncompressed > max_uncompressed_bytes:
            raise PolicyParseError("PARSE_LIMIT_EXCEEDED: docx_max_uncompressed_mb")
        if entry_size > _ZIP_RATIO_MIN_UNCOMPRESSED_BYTES:
            ratio = float(entry_size) / float(max(1, int(info.compress_size)))
            if ratio > float(limits.docx_max_ratio):
                raise PolicyParseError("PARSE_LIMIT_EXCEEDED: docx_max_ratio")


def _docx_paragraph_has_page_break(paragraph_elem: Any) -> bool:
    """Returns True if a DOCX paragraph XML element contains an explicit page break."""
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for br in paragraph_elem.iter(f"{w_ns}br"):
        if br.get(f"{w_ns}type") == "page":
            return True
    return False


def _extract_docx_pages(
    content: bytes,
    limits: ParseLimitsConfig | None = None,
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """
    Extracts `.docx` paragraphs and tables in exact document reading order using `python-docx`.
    Inspects the underlying ZIP archive before `python-docx` opens it, preserves Heading 1..6 /
    Title styles as Markdown headings, handles explicit page breaks, and enforces page + char caps.
    """
    eff = limits or ParseLimitsConfig.from_settings(settings)
    _inspect_docx_zip_archive(content, eff)

    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = docx.Document(io.BytesIO(content))
    except (zipfile.BadZipFile, zlib.error) as exc:
        raise PolicyParseError("PARSE_CORRUPT_ZIP: Corrupt or invalid DOCX ZIP archive.") from exc
    except Exception as exc:
        raise PolicyParseError(
            f"PARSE_DOCX_FAILED: DOCX_PARSE_FAILED -- Could not parse DOCX document ({type(exc).__name__})."
        ) from exc

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    pages_blocks: list[list[str]] = [[]]
    pages_table_counts: list[int] = [0]
    pages_styled_headings: list[list[dict[str, Any]]] = [[]]
    extracted_chars = 0
    non_empty_blocks = 0

    def _check_docx_limits() -> None:
        effective_pages = len(pages_blocks) if pages_blocks[-1] else max(1, len(pages_blocks) - 1)
        estimated_pages = max(1, math.ceil(non_empty_blocks / _DOCX_BLOCKS_PER_ESTIMATED_PAGE))
        if max(effective_pages, estimated_pages) > eff.max_pages:
            raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_pages")
        if extracted_chars > eff.max_extracted_chars:
            raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_extracted_chars")

    for child in document.element.body.iterchildren():
        if child.tag == f"{w_ns}p":
            para = Paragraph(child, document)
            if para.paragraph_format.page_break_before and pages_blocks[-1]:
                pages_blocks.append([])
                pages_table_counts.append(0)
                pages_styled_headings.append([])

            has_br = _docx_paragraph_has_page_break(child)
            raw_txt = (para.text or "").strip()
            if raw_txt:
                style_name = (para.style.name if para.style else "") or ""
                if style_name == "Title":
                    block_text = f"# {raw_txt}"
                    pages_blocks[-1].append(block_text)
                    cleaned_heading = normalize_bilingual_text(raw_txt)
                    if cleaned_heading:
                        pages_styled_headings[-1].append({"text": cleaned_heading, "level": 1})
                elif style_name.startswith("Heading "):
                    level_part = style_name.replace("Heading ", "").strip()
                    level = int(level_part) if level_part.isdigit() else 2
                    level = max(1, min(6, level))
                    block_text = f"{'#' * level} {raw_txt}"
                    pages_blocks[-1].append(block_text)
                    cleaned_heading = normalize_bilingual_text(raw_txt)
                    if cleaned_heading:
                        pages_styled_headings[-1].append({"text": cleaned_heading, "level": level})
                else:
                    block_text = raw_txt
                    pages_blocks[-1].append(block_text)

                non_empty_blocks += 1
                extracted_chars += len(block_text)
                _check_docx_limits()

            if has_br:
                pages_blocks.append([])
                pages_table_counts.append(0)
                pages_styled_headings.append([])

        elif child.tag == f"{w_ns}tbl":
            tbl = Table(child, document)
            rows = [[cell.text for cell in row.cells] for row in tbl.rows]
            md_tbl = _format_markdown_table(rows)
            if md_tbl:
                pages_blocks[-1].append(md_tbl)
                pages_table_counts[-1] += 1
                non_empty_blocks += 1
                extracted_chars += len(md_tbl)
                _check_docx_limits()

    # Remove trailing empty page created if document ended with a page break
    while len(pages_blocks) > 1 and not pages_blocks[-1]:
        pages_blocks.pop()
        pages_table_counts.pop()
        pages_styled_headings.pop()

    return [
        ("\n\n".join(blocks), tbl_cnt, styled)
        for blocks, tbl_cnt, styled in zip(
            pages_blocks,
            pages_table_counts,
            pages_styled_headings,
            strict=True,
        )
    ]


def _extract_txt_pages(
    content: bytes,
    limits: ParseLimitsConfig | None = None,
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """Extracts strict UTF-8 plain text (with BOM support) and enforces page + char caps."""
    eff = limits or ParseLimitsConfig.from_settings(settings)
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PolicyParseError(
            "PARSE_TXT_DECODE_FAILED: TXT_DECODE_FAILED -- Plain-text policy must be valid UTF-8."
        ) from exc

    raw_pages = decoded.split("\f") if "\f" in decoded else [decoded]
    if len(raw_pages) > eff.max_pages:
        raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_pages")

    extracted_chars = 0
    for page_text in raw_pages:
        extracted_chars += len(page_text)
        if extracted_chars > eff.max_extracted_chars:
            raise PolicyParseError("PARSE_LIMIT_EXCEEDED: max_extracted_chars")

    return [(page_text, 0, []) for page_text in raw_pages]


class LayeredPolicyParser:
    """
    Default Stage 5 implementation of `PolicyDocumentParser`:
    PDF (`pdfplumber`), DOCX (`python-docx`), and TXT (strict UTF-8) with repeated
    header/footer removal, Urdu/OCR quality scoring, bounded extraction, and injection flagging.
    """

    def __init__(self, limits: ParseLimitsConfig | None = None) -> None:
        self._limits = limits

    def parse(
        self,
        content: bytes,
        *,
        file_name: str,
        mime_type: str | None = None,
        limits: ParseLimitsConfig | None = None,
    ) -> ParsedPolicyDocument:
        eff_limits = limits or self._limits or ParseLimitsConfig.from_settings(settings)
        ext = Path(file_name or "").suffix.lower()
        clean_mime = (mime_type or "").split(";")[0].strip().lower()

        is_pdf = ext == ".pdf" or clean_mime == "application/pdf"
        is_docx = (
            ext == ".docx"
            or clean_mime
            == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        is_txt = ext == ".txt" or clean_mime == "text/plain"

        if is_pdf:
            resolved_mime = "application/pdf"
            raw_entries = _extract_pdf_pages(content, eff_limits)
        elif is_docx:
            resolved_mime = (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            )
            raw_entries = _extract_docx_pages(content, eff_limits)
        elif is_txt:
            resolved_mime = "text/plain"
            raw_entries = _extract_txt_pages(content, eff_limits)
        else:
            raise PolicyParseError(
                f"PARSE_UNSUPPORTED_FORMAT: UNSUPPORTED_POLICY_FORMAT -- "
                f"'{file_name}' ({mime_type}) is not supported. Allowed formats: .pdf, .docx, .txt."
            )

        raw_texts = [entry[0] for entry in raw_entries]
        table_counts = [entry[1] for entry in raw_entries]
        raw_styled_headings = [entry[2] for entry in raw_entries]

        normalized_pre_strip = [normalize_bilingual_text(t) for t in raw_texts]
        stripped_texts, removed_headers, removed_footers = strip_repeated_headers_and_footers(
            normalized_pre_strip
        )

        pages: list[ParsedPolicyPage] = []
        low_confidence_pages: list[dict[str, Any]] = []
        all_injection_signals: list[str] = []
        surviving_candidates_per_page: list[list[dict[str, Any]]] = []

        with _OcrSession(
            content,
            enabled=is_pdf and eff_limits.enable_local_ocr,
            languages=eff_limits.ocr_languages,
            max_pixels=eff_limits.ocr_max_pixels,
            page_timeout_seconds=eff_limits.ocr_page_timeout_seconds,
            document_budget_seconds=eff_limits.ocr_document_budget_seconds,
        ) as ocr_session:
            for idx, (raw_text, cleaned_text, table_count, raw_styled) in enumerate(
                zip(raw_texts, stripped_texts, table_counts, raw_styled_headings, strict=True),
                start=1,
            ):
                report = score_page_extraction(cleaned_text, page_number=idx)
                ocr_applied = False
                final_cleaned = cleaned_text
                ocr_error: dict[str, str | None] | None = None
                quality_reasons = list(report.reasons)

                if report.needs_ocr and is_pdf and eff_limits.enable_local_ocr:
                    ocr_res = ocr_session.ocr_page(idx)
                    if ocr_res.text:
                        ocr_cleaned = normalize_bilingual_text(ocr_res.text)
                        ocr_report = score_page_extraction(ocr_cleaned, page_number=idx)
                        if ocr_report.quality_score > report.quality_score:
                            final_cleaned = ocr_cleaned
                            report = ocr_report
                            quality_reasons = list(ocr_report.reasons)
                            ocr_applied = True
                    elif ocr_res.reason is not None:
                        ocr_error = {
                            "reason": ocr_res.reason,
                            "error_class": ocr_res.error_class,
                        }
                        if ocr_res.reason not in quality_reasons:
                            quality_reasons.append(ocr_res.reason)

                if ocr_applied:
                    surviving_styled: list[dict[str, Any]] = []
                else:
                    surviving_norm_lines: set[str] = set()
                    for ln in final_cleaned.split("\n"):
                        s_ln = ln.strip()
                        if not s_ln:
                            continue
                        surviving_norm_lines.add(" ".join(s_ln.split()))
                        no_hash = re.sub(r"^#+\s+", "", s_ln)
                        surviving_norm_lines.add(" ".join(no_hash.split()))
                    surviving_styled = [
                        item
                        for item in raw_styled
                        if " ".join(str(item.get("text") or "").split()) in surviving_norm_lines
                    ]
                surviving_candidates_per_page.append(surviving_styled)

                page_signals = detect_prompt_injection_signals(raw_text)
                for sig in detect_prompt_injection_signals(final_cleaned):
                    if sig not in page_signals:
                        page_signals.append(sig)
                for sig in page_signals:
                    if sig not in all_injection_signals:
                        all_injection_signals.append(sig)

                page_meta: dict[str, Any] = {
                    "table_count": table_count,
                    "char_count": report.char_count,
                    "quality_reasons": quality_reasons,
                    "replacement_char_ratio": report.replacement_char_ratio,
                    "arabic_script_ratio": report.arabic_script_ratio,
                    "injection_signals": page_signals,
                    "styled_headings": [],
                }
                if ocr_error is not None:
                    page_meta["ocr_error"] = ocr_error

                page_record = ParsedPolicyPage(
                    page_number=idx,
                    raw_text=raw_text,
                    cleaned_text=final_cleaned,
                    language=report.language,
                    quality_score=report.quality_score,
                    needs_ocr=report.needs_ocr,
                    ocr_applied=ocr_applied,
                    extraction_status=report.extraction_status,
                    error_message=(
                        f"Low extraction quality ({', '.join(quality_reasons)})"
                        if report.needs_ocr
                        else None
                    ),
                    metadata_json=page_meta,
                )
                pages.append(page_record)

                if report.needs_ocr:
                    low_confidence_pages.append(
                        {
                            "page_number": idx,
                            "quality_score": report.quality_score,
                            "reasons": quality_reasons,
                            "extraction_status": report.extraction_status,
                        }
                    )

        if is_pdf:
            distinct_sizes = sorted(
                {
                    float(item["size"])
                    for page_items in surviving_candidates_per_page
                    for item in page_items
                },
                reverse=True,
            )
            size_to_level = {sz: min(3, idx + 1) for idx, sz in enumerate(distinct_sizes)}
            for page_record, page_items in zip(pages, surviving_candidates_per_page, strict=True):
                page_record.metadata_json["styled_headings"] = [
                    {
                        "text": str(item["text"]),
                        "level": size_to_level[float(item["size"])],
                    }
                    for item in page_items
                ]
        else:
            for page_record, page_items in zip(pages, surviving_candidates_per_page, strict=True):
                page_record.metadata_json["styled_headings"] = [
                    {
                        "text": str(item["text"]),
                        "level": int(item["level"]),
                    }
                    for item in page_items
                ]

        return ParsedPolicyDocument(
            file_name=file_name,
            mime_type=resolved_mime,
            page_count=len(pages),
            pages=pages,
            removed_headers=removed_headers,
            removed_footers=removed_footers,
            low_confidence_pages=low_confidence_pages,
            has_prompt_injection_warning=bool(all_injection_signals),
            injection_signals=all_injection_signals,
        )
