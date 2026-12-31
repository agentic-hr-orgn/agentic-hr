"""
Stage 8 Isolated CV Parser, Two-Column Layout Reconstructor, OCR Fallback
& Bilingual (English / Urdu) Text Normalizer (ADR 019).

Design invariants:
- PDF via `pdfplumber` (MIT), hard-capped at `CV_MAX_PAGES` (default 20).
- Two-column PDFs are reconstructed left-column then right-column when a clean
  mid-page vertical gutter exists.
- Embedded images/photos are strictly ignored (zero candidate photos saved).
- Low-text PDF pages (< 40 non-whitespace chars) and image CVs trigger OCR fallback.
- Raw Pakistani CNIC patterns are redacted before returning `ParsedCVDocument`.
"""

from __future__ import annotations

import base64
import importlib
import io
import logging
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.config import settings
from app.services.cv_security import (
    CV_DOCX_MAX_ENTRIES,
    CV_DOCX_MAX_RATIO,
    CV_DOCX_MAX_UNCOMPRESSED_BYTES,
    CVUploadValidationError,
    inspect_cv_docx_zip_archive,
)
from app.services.storage_helper import DOCX_MIME
from app.services.text_normalizer import (
    detect_language,
    detect_prompt_injection_signals,
    normalize_bilingual_text,
)

logger = logging.getLogger("agentic_hr.services.cv_parser")

CVLanguage = Literal["en", "ur", "mixed"]
CVFailureStage = Literal["parse", "ocr"]

CV_LOW_TEXT_CHAR_THRESHOLD = 40

_CNIC_HYPHENATED_RE = re.compile(r"\b\d{5}-\d{7}-\d\b")
_CNIC_LABELED_RE = re.compile(r"(?i)(?:cnic|nic|national\s+id(?:\s+number)?)[\s:#\-]*\b\d{13}\b")
_SYNTHETIC_OCR_MARKER_RE = re.compile(rb"AGENTIC_OCR_B64:([A-Za-z0-9+/=_-]+)")


class CVParseError(ValueError):
    """Structured parse or OCR error raised by `LayeredCVParser`."""

    def __init__(
        self,
        *,
        error_code: str,
        message: str,
        failure_stage: CVFailureStage = "parse",
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.failure_stage = failure_stage


@dataclass(frozen=True)
class CVParseLimitsConfig:
    """Serializable parser, OCR, and isolation bounds passed to subprocess workers."""

    max_pages: int = 20
    max_extracted_chars: int = 250_000
    parse_timeout_seconds: int = 45
    parse_max_memory_mb: int = 512
    low_text_char_threshold: int = CV_LOW_TEXT_CHAR_THRESHOLD
    enable_local_ocr: bool = False
    ocr_languages: str = "urd+eng"
    ocr_page_timeout_seconds: int = 30
    use_fake_integrations: bool = True

    @classmethod
    def from_settings(cls, cfg: Any = None) -> CVParseLimitsConfig:
        src = cfg if cfg is not None else settings
        return cls(
            max_pages=int(getattr(src, "CV_MAX_PAGES", 20)),
            max_extracted_chars=int(getattr(src, "CV_MAX_EXTRACTED_CHARS", 250_000)),
            parse_timeout_seconds=int(getattr(src, "CV_PARSE_TIMEOUT_SECONDS", 45)),
            parse_max_memory_mb=int(getattr(src, "CV_PARSE_MAX_MEMORY_MB", 512)),
            low_text_char_threshold=CV_LOW_TEXT_CHAR_THRESHOLD,
            enable_local_ocr=bool(getattr(src, "ENABLE_LOCAL_OCR", False)),
            ocr_languages=str(getattr(src, "OCR_LANGUAGES", "urd+eng")),
            ocr_page_timeout_seconds=int(getattr(src, "OCR_PAGE_TIMEOUT_SECONDS", 30)),
            use_fake_integrations=bool(getattr(src, "USE_FAKE_INTEGRATIONS", False)),
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "max_pages": self.max_pages,
            "max_extracted_chars": self.max_extracted_chars,
            "parse_timeout_seconds": self.parse_timeout_seconds,
            "parse_max_memory_mb": self.parse_max_memory_mb,
            "low_text_char_threshold": self.low_text_char_threshold,
            "enable_local_ocr": self.enable_local_ocr,
            "ocr_languages": self.ocr_languages,
            "ocr_page_timeout_seconds": self.ocr_page_timeout_seconds,
            "use_fake_integrations": self.use_fake_integrations,
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> CVParseLimitsConfig:
        return cls(
            max_pages=int(data["max_pages"]),
            max_extracted_chars=int(data["max_extracted_chars"]),
            parse_timeout_seconds=int(data["parse_timeout_seconds"]),
            parse_max_memory_mb=int(data["parse_max_memory_mb"]),
            low_text_char_threshold=int(
                data.get("low_text_char_threshold", CV_LOW_TEXT_CHAR_THRESHOLD)
            ),
            enable_local_ocr=bool(data.get("enable_local_ocr", False)),
            ocr_languages=str(data.get("ocr_languages", "urd+eng")),
            ocr_page_timeout_seconds=int(data.get("ocr_page_timeout_seconds", 30)),
            use_fake_integrations=bool(data.get("use_fake_integrations", False)),
        )


@dataclass(frozen=True)
class ParsedCVPage:
    """Normalized extracted text and OCR flag for a single CV page."""

    page_number: int
    text: str
    ocr_used: bool = False


@dataclass(frozen=True)
class ParsedCVDocument:
    """Structured output returned from isolated CV parsing prior to LLM extraction."""

    file_name: str
    mime_type: str
    page_count: int
    text: str
    pages: list[ParsedCVPage] = field(default_factory=list)
    cv_language: CVLanguage = "en"
    ocr_used: bool = False
    has_prompt_injection_warning: bool = False
    injection_signals: list[str] = field(default_factory=list)
    cnic_redacted: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "file_name": self.file_name,
            "mime_type": self.mime_type,
            "page_count": self.page_count,
            "text": self.text,
            "pages": [
                {"page_number": p.page_number, "text": p.text, "ocr_used": p.ocr_used}
                for p in self.pages
            ],
            "cv_language": self.cv_language,
            "ocr_used": self.ocr_used,
            "has_prompt_injection_warning": self.has_prompt_injection_warning,
            "injection_signals": list(self.injection_signals),
            "cnic_redacted": self.cnic_redacted,
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> ParsedCVDocument:
        raw_lang = str(data.get("cv_language") or "en")
        cv_lang: CVLanguage = "en"
        if raw_lang == "ur":
            cv_lang = "ur"
        elif raw_lang == "mixed":
            cv_lang = "mixed"
        pages = [
            ParsedCVPage(
                page_number=int(p["page_number"]),
                text=str(p["text"]),
                ocr_used=bool(p.get("ocr_used", False)),
            )
            for p in (data.get("pages") or [])
        ]
        return cls(
            file_name=str(data["file_name"]),
            mime_type=str(data["mime_type"]),
            page_count=int(data["page_count"]),
            text=str(data["text"]),
            pages=pages,
            cv_language=cv_lang,
            ocr_used=bool(data.get("ocr_used", False)),
            has_prompt_injection_warning=bool(data.get("has_prompt_injection_warning", False)),
            injection_signals=[str(s) for s in (data.get("injection_signals") or [])],
            cnic_redacted=bool(data.get("cnic_redacted", False)),
        )


def _redact_cnic_text(text: str) -> tuple[str, bool]:
    """Removes raw Pakistani CNIC numbers from extracted text before downstream processing."""
    redacted = False
    out = text
    if _CNIC_HYPHENATED_RE.search(out):
        out = _CNIC_HYPHENATED_RE.sub("", out)
        redacted = True
    if _CNIC_LABELED_RE.search(out):
        out = _CNIC_LABELED_RE.sub("", out)
        redacted = True
    return out, redacted


def _decode_synthetic_ocr_marker(raw_bytes: bytes) -> str | None:
    """
    Deterministic offline OCR hook for synthetic scanned fixtures in
    `USE_FAKE_INTEGRATIONS=true` mode. Reads `AGENTIC_OCR_B64:<b64>` metadata
    from PDF comments or PNG `tEXt` chunks.
    """
    # Check PNG tEXt chunks explicitly first
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        pos = 8
        total = len(raw_bytes)
        while pos + 8 <= total:
            length = struct.unpack("!I", raw_bytes[pos : pos + 4])[0]
            chunk_type = raw_bytes[pos + 4 : pos + 8]
            data_start = pos + 8
            data_end = data_start + length
            if data_end + 4 > total:
                break
            if chunk_type == b"tEXt":
                payload = raw_bytes[data_start:data_end]
                if payload.startswith(b"AGENTIC_OCR_B64\x00"):
                    b64_part = payload.split(b"\x00", 1)[1]
                    try:
                        return base64.b64decode(b64_part).decode("utf-8", errors="replace")
                    except Exception:
                        return None
            if chunk_type == b"IEND":
                break
            pos = data_end + 4

    match = _SYNTHETIC_OCR_MARKER_RE.search(raw_bytes)
    if not match:
        return None
    try:
        return base64.b64decode(match.group(1)).decode("utf-8", errors="replace")
    except Exception:
        return None


def _reconstruct_words_as_lines(words: list[dict[str, Any]]) -> str:
    """Groups extracted PDF word dicts into ordered reading lines."""
    if not words:
        return ""
    sorted_words = sorted(words, key=lambda w: (float(w.get("top", 0.0)), float(w.get("x0", 0.0))))
    lines: list[list[dict[str, Any]]] = []
    line_tops: list[float] = []
    for word in sorted_words:
        top = float(word.get("top", 0.0))
        if not lines or abs(top - line_tops[-1]) > 5.0:
            lines.append([word])
            line_tops.append(top)
        else:
            lines[-1].append(word)
    rendered: list[str] = []
    for line in lines:
        line_sorted = sorted(line, key=lambda w: float(w.get("x0", 0.0)))
        text_line = " ".join(str(w.get("text") or "").strip() for w in line_sorted).strip()
        if text_line:
            rendered.append(text_line)
    return "\n".join(rendered)


def _extract_pdf_page_text_column_aware(page: Any) -> str:
    """
    Extracts text from a PDF page with deterministic two-column detection.
    When words cleanly separate across a mid-page vertical gutter, left column
    is emitted before right column so sidebars never interleave line-by-line.
    """
    width = float(getattr(page, "width", 0.0) or 0.0)
    try:
        words = page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
    except Exception:
        words = []

    if width >= 300.0 and len(words) >= 8:
        gutter_left = width * 0.42
        gutter_right = width * 0.58
        mid_x = width * 0.50
        crossing = [
            w
            for w in words
            if float(w.get("x0", 0.0)) < gutter_right and float(w.get("x1", 0.0)) > gutter_left
        ]
        left_col = [w for w in words if float(w.get("x1", 0.0)) <= gutter_left]
        right_col = [w for w in words if float(w.get("x0", 0.0)) >= gutter_right]
        if (
            len(left_col) >= 3
            and len(right_col) >= 3
            and len(crossing) <= max(1, int(len(words) * 0.08))
        ):
            left_text = _reconstruct_words_as_lines(left_col)
            right_text = _reconstruct_words_as_lines(right_col)
            if left_text and right_text:
                return f"{left_text}\n\n{right_text}"

        # Secondary check for tight two-column layouts separated cleanly at mid_x
        left_tight = [w for w in words if float(w.get("x1", 0.0)) <= mid_x]
        right_tight = [w for w in words if float(w.get("x0", 0.0)) >= mid_x + 8.0]
        span_tight = [
            w
            for w in words
            if float(w.get("x0", 0.0)) < mid_x + 8.0 and float(w.get("x1", 0.0)) > mid_x
        ]
        if len(left_tight) >= 4 and len(right_tight) >= 4 and len(span_tight) == 0:
            left_text = _reconstruct_words_as_lines(left_tight)
            right_text = _reconstruct_words_as_lines(right_tight)
            if left_text and right_text:
                return f"{left_text}\n\n{right_text}"

    raw_text = page.extract_text() or ""
    return str(raw_text)


def _ocr_pdf_page(
    pdf_bytes: bytes,
    page_number: int,
    limits: CVParseLimitsConfig,
) -> str:
    """Runs optional local Tesseract OCR or deterministic offline fake-mode scan hook."""
    if limits.enable_local_ocr and not limits.use_fake_integrations:
        try:
            pdfium = importlib.import_module("pypdfium2")
            pytesseract = importlib.import_module("pytesseract")
            pdf_doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = pdf_doc[page_number - 1]
                bitmap = page.render(scale=2.0)
                pil_img = bitmap.to_pil()
                text = pytesseract.image_to_string(
                    pil_img,
                    lang=limits.ocr_languages,
                    timeout=float(limits.ocr_page_timeout_seconds),
                )
                return str(text or "")
            finally:
                pdf_doc.close()
        except Exception as exc:
            raise CVParseError(
                error_code="OCR_ENGINE_ERROR",
                message=f"OCR failed on PDF page {page_number} ({type(exc).__name__}).",
                failure_stage="ocr",
            ) from exc

    if limits.use_fake_integrations:
        decoded = _decode_synthetic_ocr_marker(pdf_bytes)
        if decoded and decoded.strip():
            return decoded

    return ""


def _ocr_image_bytes(
    image_bytes: bytes,
    limits: CVParseLimitsConfig,
) -> str:
    """Runs OCR on PNG/JPEG/WEBP CV uploads (Tesseract when enabled, fake hook in test/dev)."""
    if limits.enable_local_ocr and not limits.use_fake_integrations:
        try:
            pil_image_mod = importlib.import_module("PIL.Image")
            pytesseract = importlib.import_module("pytesseract")
            with pil_image_mod.open(io.BytesIO(image_bytes)) as img:
                text = pytesseract.image_to_string(
                    img,
                    lang=limits.ocr_languages,
                    timeout=float(limits.ocr_page_timeout_seconds),
                )
                return str(text or "")
        except Exception as exc:
            raise CVParseError(
                error_code="OCR_ENGINE_ERROR",
                message=f"Image OCR failed ({type(exc).__name__}).",
                failure_stage="ocr",
            ) from exc

    if limits.use_fake_integrations:
        decoded = _decode_synthetic_ocr_marker(image_bytes)
        if decoded and decoded.strip():
            return decoded

    raise CVParseError(
        error_code="OCR_UNREADABLE",
        message="Image CV could not be read via OCR.",
        failure_stage="ocr",
    )


def _format_docx_table(rows: list[list[str]]) -> str:
    cleaned_rows = [[re.sub(r"\s+", " ", cell or "").strip() for cell in row] for row in rows]
    non_empty = [r for r in cleaned_rows if any(c for c in r)]
    return "\n".join(" | ".join(c for c in r if c) for r in non_empty)


def _parse_docx_bytes(content: bytes, limits: CVParseLimitsConfig) -> list[ParsedCVPage]:
    try:
        inspect_cv_docx_zip_archive(
            content,
            max_entries=CV_DOCX_MAX_ENTRIES,
            max_uncompressed_bytes=CV_DOCX_MAX_UNCOMPRESSED_BYTES,
            max_ratio=CV_DOCX_MAX_RATIO,
        )
    except CVUploadValidationError as exc:
        raise CVParseError(
            error_code=exc.error_code,
            message=exc.message,
            failure_stage="parse",
        ) from exc

    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = docx.Document(io.BytesIO(content))
    except (zipfile.BadZipFile, zlib.error) as exc:
        raise CVParseError(
            error_code="CORRUPTED_ARCHIVE",
            message="Corrupted DOCX archive.",
            failure_stage="parse",
        ) from exc
    except Exception as exc:
        raise CVParseError(
            error_code="CORRUPTED_DOCX",
            message=f"Could not parse DOCX document ({type(exc).__name__}).",
            failure_stage="parse",
        ) from exc

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    blocks: list[str] = []
    total_chars = 0
    for child in document.element.body.iterchildren():
        if child.tag == f"{w_ns}p":
            para = Paragraph(child, document)
            txt = (para.text or "").strip()
            if txt:
                blocks.append(txt)
                total_chars += len(txt)
        elif child.tag == f"{w_ns}tbl":
            tbl = Table(child, document)
            rows = [[cell.text for cell in row.cells] for row in tbl.rows]
            formatted = _format_docx_table(rows)
            if formatted:
                blocks.append(formatted)
                total_chars += len(formatted)
        if total_chars > limits.max_extracted_chars:
            raise CVParseError(
                error_code="CHAR_LIMIT_EXCEEDED",
                message="Extracted DOCX text exceeds safety limit.",
                failure_stage="parse",
            )

    full_text = "\n\n".join(blocks)
    return [ParsedCVPage(page_number=1, text=full_text, ocr_used=False)]


def _parse_pdf_bytes(
    content: bytes, limits: CVParseLimitsConfig
) -> tuple[list[ParsedCVPage], bool]:
    pdfplumber = importlib.import_module("pdfplumber")
    try:
        pdf = pdfplumber.open(io.BytesIO(content))
    except Exception as exc:
        raise CVParseError(
            error_code="CORRUPTED_PDF",
            message=f"PDF file could not be opened or is corrupted ({type(exc).__name__}).",
            failure_stage="parse",
        ) from exc

    with pdf:
        page_count = len(pdf.pages)
        if page_count == 0:
            raise CVParseError(
                error_code="CORRUPTED_PDF",
                message="PDF file contains zero pages.",
                failure_stage="parse",
            )
        if page_count > limits.max_pages:
            raise CVParseError(
                error_code="PAGE_LIMIT_EXCEEDED",
                message=f"PDF has {page_count} pages, exceeding limit of {limits.max_pages}.",
                failure_stage="parse",
            )

        parsed_pages: list[ParsedCVPage] = []
        any_ocr = False
        total_chars = 0

        for idx, page in enumerate(pdf.pages, start=1):
            try:
                page_text = _extract_pdf_page_text_column_aware(page)
            except Exception as exc:
                raise CVParseError(
                    error_code="CORRUPTED_PDF",
                    message=f"Failed extracting text from PDF page {idx} ({type(exc).__name__}).",
                    failure_stage="parse",
                ) from exc

            non_ws_len = len(re.sub(r"\s+", "", page_text))
            page_ocr_used = False
            if non_ws_len < limits.low_text_char_threshold:
                ocr_text = _ocr_pdf_page(content, idx, limits)
                if ocr_text.strip():
                    page_text = ocr_text
                    page_ocr_used = True
                    any_ocr = True

            total_chars += len(page_text)
            if total_chars > limits.max_extracted_chars:
                raise CVParseError(
                    error_code="CHAR_LIMIT_EXCEEDED",
                    message="Extracted PDF text exceeds safety limit.",
                    failure_stage="parse",
                )
            parsed_pages.append(
                ParsedCVPage(page_number=idx, text=page_text, ocr_used=page_ocr_used)
            )

    return parsed_pages, any_ocr


class LayeredCVParser:
    """Permissive layered CV parser supporting PDF, DOCX, PNG, JPEG, and WEBP."""

    def __init__(self, limits: CVParseLimitsConfig | None = None) -> None:
        self._limits = limits or CVParseLimitsConfig.from_settings(settings)

    def parse(
        self,
        content: bytes,
        *,
        file_name: str,
        mime_type: str,
        limits: CVParseLimitsConfig | None = None,
    ) -> ParsedCVDocument:
        eff_limits = limits or self._limits
        norm_mime = (mime_type or "").split(";")[0].strip().lower()
        ocr_used = False

        if norm_mime == "application/pdf":
            pages, ocr_used = _parse_pdf_bytes(content, eff_limits)
        elif norm_mime == DOCX_MIME:
            pages = _parse_docx_bytes(content, eff_limits)
        elif norm_mime in ("image/png", "image/jpeg", "image/webp"):
            ocr_text = _ocr_image_bytes(content, eff_limits)
            pages = [ParsedCVPage(page_number=1, text=ocr_text, ocr_used=True)]
            ocr_used = True
        else:
            raise CVParseError(
                error_code="UNSUPPORTED_FILE_TYPE",
                message=f"Unsupported CV MIME type '{norm_mime}'.",
                failure_stage="parse",
            )

        redacted_any = False
        cleaned_pages: list[ParsedCVPage] = []
        for p in pages:
            redacted_txt, was_redacted = _redact_cnic_text(p.text)
            if was_redacted:
                redacted_any = True
            norm_txt = normalize_bilingual_text(redacted_txt)
            cleaned_pages.append(
                ParsedCVPage(page_number=p.page_number, text=norm_txt, ocr_used=p.ocr_used)
            )

        combined_raw = "\n\n".join(p.text for p in cleaned_pages if p.text.strip()).strip()
        if not combined_raw:
            raise CVParseError(
                error_code="EMPTY_EXTRACTED_TEXT",
                message="No readable text could be extracted from CV.",
                failure_stage="ocr" if ocr_used else "parse",
            )

        raw_lang = detect_language(combined_raw)
        cv_lang: CVLanguage = "en"
        if raw_lang == "ur":
            cv_lang = "ur"
        elif raw_lang == "mixed":
            cv_lang = "mixed"

        injection_signals = detect_prompt_injection_signals(combined_raw)
        return ParsedCVDocument(
            file_name=file_name,
            mime_type=norm_mime,
            page_count=len(cleaned_pages),
            text=combined_raw,
            pages=cleaned_pages,
            cv_language=cv_lang,
            ocr_used=ocr_used,
            has_prompt_injection_warning=bool(injection_signals),
            injection_signals=injection_signals,
            cnic_redacted=redacted_any,
        )
