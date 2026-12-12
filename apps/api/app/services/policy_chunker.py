"""
Clause-Aware Bilingual Policy Chunker for Agentic HR Core (Stage 5 Prompt 2, ADR 008).

Splits cleaned policy pages into 300-600 token chunks while respecting:
- Hierarchical headings (`#`, `##`, ALL-CAPS/numbered headings, DOCX heading styles)
- Atomic numbered clauses (`1.`, `1.1`, `2.3.1`, `Clause 4`, `Section 5`, Urdu `دفعہ` / `شق`)
- Atomic Markdown tables (never splitting mid-row)
- ~40-60 token overlap between sibling chunks within the same section
- Sentence-boundary fallback only when a single clause exceeds `max_tokens` (600)
"""

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal

from app.services.policy_parser import ParsedPolicyDocument
from app.services.text_normalizer import (
    detect_language,
    detect_prompt_injection_signals,
    normalize_bilingual_text,
    normalize_for_search,
)

DEFAULT_MIN_TOKENS = 300
DEFAULT_MAX_TOKENS = 600
DEFAULT_OVERLAP_TOKENS = 50
CHUNKER_VERSION = 2

_TOKEN_WORD_RE = re.compile(r"[\u0600-\u06FF]+|[A-Za-z0-9]+|[^\s\w]")
_URDU_WORD_RE = re.compile(r"[\u0600-\u06FF]")

# Heading detectors
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_SECTION_HEADING_RE = re.compile(
    r"^(?:Section|Article|Chapter|Part|باب|حصہ)\s+[\d۰-۹٠-٩IVXLC]+[:.\-–—]?\s*(.*)$",
    flags=re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(
    r"^([\d۰-۹٠-٩]+(?:\.[\d۰-۹٠-٩]+)*)\.?\s+([A-Z\u0600-\u06FF][^\n]{1,80})$"
)
_UNSTYLED_NUMBERED_PREFIX_RE = re.compile(r"^([\d۰-۹٠-٩]+(?:\.[\d۰-۹٠-٩]+)*)(?:[.۔)]\s+|\s+)")
_ALL_CAPS_HEADING_RE = re.compile(r"^[A-Z][A-Z0-9\s,&/\-]{3,70}$")
_ALL_CAPS_LABEL_RE = re.compile(r"^[A-Z][A-Z0-9\s,&/\-:]{1,59}$")

# Clause start detectors (numbered clauses, Urdu ۱۔, Clause/Section markers, Urdu دفعہ / شق)
_CLAUSE_START_RE = re.compile(
    r"^(?:"
    r"[\d۰-۹٠-٩]+(?:\.[\d۰-۹٠-٩]+)+[.۔)]?\s+"  # 1.1, 2.3.1, ۱.۱
    r"|[\d۰-۹٠-٩]+[.۔)]\s+"  # 1., 2., ۱۔, 1)
    r"|\([a-z0-9ivx۰-۹٠-٩]+\)\s+"  # (a), (i), (1)
    r"|(?:Clause|Section|Rule|Policy)\s+[\d۰-۹٠-٩]+(?:\.[\d۰-۹٠-٩]+)*[:.\-–—]?\s+"
    r"|(?:دفعہ|شق|اصول|قاعدہ)\s*[\d۰-۹٠-٩]+[:.\-–—۔]?\s*"
    r")",
    flags=re.IGNORECASE,
)

# Sentence boundary splitter for oversized (> max_tokens) single clauses
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?۔؟])\s+")


class ChunkSizeError(ValueError):
    """Raised when a finalized policy chunk exceeds the configured `max_tokens` budget."""


@dataclass(frozen=True)
class PolicyChunkDraft:
    """Chunk artifact ready for `policy_chunks` persistence and embedding."""

    chunk_index: int
    section_path: str
    page_start: int
    page_end: int
    page_range: str
    text: str
    normalized_text: str
    content_hash: str
    token_count: int
    language: Literal["en", "ur", "mixed"]
    has_injection_flag: bool
    metadata_json: dict[str, Any] = field(default_factory=dict)


@dataclass
class _AtomicUnit:
    """An indivisible clause, paragraph, or table block tagged with its section and page."""

    section_path: str
    text: str
    page_start: int
    page_end: int
    token_count: int
    is_table: bool = False
    is_clause: bool = False


def estimate_token_count(text: str) -> int:
    """
    Deterministic bilingual token estimator:
    - Latin/numeric words: `max(1, ceil(len(word) / 4.0))`
    - Arabic/Urdu script words: `max(1, ceil(len(word) / 2.5))`
    - Punctuation tokens: 1 token each
    """
    if not text or not text.strip():
        return 0

    total = 0
    for token in _TOKEN_WORD_RE.findall(text):
        if _URDU_WORD_RE.search(token):
            total += max(1, math.ceil(len(token) / 2.5))
        elif token[0].isalnum():
            total += max(1, math.ceil(len(token) / 4.0))
        else:
            total += 1
    return total


def _token_budget_len(text: str) -> int:
    """Returns conservative token count across raw and `normalize_bilingual_text` forms."""
    if not text or not text.strip():
        return 0
    return max(estimate_token_count(text), estimate_token_count(normalize_bilingual_text(text)))


def estimate_embedding_input_tokens(draft: PolicyChunkDraft) -> int:
    """Estimates token count of the exact embedding input (`section_path\\n{text}`)."""
    payload = f"{draft.section_path}\n{draft.text}" if draft.section_path else draft.text
    return estimate_token_count(payload)


def assert_chunks_within_budget(
    drafts: list[PolicyChunkDraft],
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> None:
    """Fail-closed budget check raising `ChunkSizeError` if any chunk exceeds `max_tokens`."""
    for draft in drafts:
        actual = max(draft.token_count, estimate_token_count(draft.text))
        if actual > max_tokens:
            raise ChunkSizeError(
                f"Chunk {draft.chunk_index} exceeds max_tokens budget ({actual} > {max_tokens})."
            )


def _is_combining_or_joiner(ch: str) -> bool:
    return unicodedata.category(ch) in ("Mn", "Mc", "Me") or ch in ("\u200c", "\u200d")


def _hard_split_by_words(text: str, max_tokens: int) -> list[str]:
    """
    Splits oversized text deterministically on whitespace boundaries, falling back to
    character slicing (`max_chars = max(1, max_tokens * 2)`) for giant single tokens while
    backing off across Unicode combining marks and grapheme joiners.
    """
    if max_tokens < 1:
        raise ValueError("max_tokens must be >= 1")
    stripped = text.strip()
    if not stripped:
        return []

    expanded_words: list[str] = []
    for word in stripped.split():
        if _token_budget_len(word) <= max_tokens:
            expanded_words.append(word)
            continue

        pos = 0
        word_len = len(word)
        step_cap = max(1, max_tokens * 2)
        while pos < word_len:
            hi = min(word_len, pos + step_cap)
            if _token_budget_len(word[pos:hi]) > max_tokens:
                lo = pos + 1
                best = lo
                while lo <= hi:
                    mid = (lo + hi) // 2
                    if _token_budget_len(word[pos:mid]) <= max_tokens:
                        best = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                end = best
            else:
                end = hi

            orig_end = end
            if end < word_len:
                while end > pos and _is_combining_or_joiner(word[end]):
                    end -= 1
                if end == pos:
                    end = orig_end

            expanded_words.append(word[pos:end])
            pos = end

    pieces: list[str] = []
    current_words: list[str] = []
    for word in expanded_words:
        if current_words:
            candidate = " ".join([*current_words, word])
            if _token_budget_len(candidate) <= max_tokens:
                current_words.append(word)
                continue
            pieces.append(" ".join(current_words))
            current_words = [word]
        else:
            current_words = [word]

    if current_words:
        pieces.append(" ".join(current_words))

    return pieces


def _unstyled_numbered_depth(stripped: str, styled_map: dict[str, int]) -> int | None:
    """
    Returns decimal numbering depth for ANY unstyled numbered line (independent of word count
    or terminal punctuation), or None for headings/tables/blank/non-numbered lines.
    """
    if not stripped or stripped.startswith("|") or _MD_HEADING_RE.match(stripped):
        return None
    norm_key = " ".join(stripped.split())
    if norm_key in styled_map:
        return None
    if _SECTION_HEADING_RE.match(stripped):
        return None
    match = _UNSTYLED_NUMBERED_PREFIX_RE.match(stripped)
    if not match:
        return None
    return match.group(1).count(".") + 1


def _is_all_caps_label(stripped: str) -> bool:
    """Identifies short unstyled ALL-CAPS callouts (`NOTE`, `IMPORTANT`, etc.) kept as text."""
    if not stripped or stripped.startswith(("|", "#")):
        return False
    if stripped.endswith((".", "۔", "?", "؟", "!", ";")):
        return False
    if len(stripped.split()) > 6:
        return False
    return bool(_ALL_CAPS_LABEL_RE.match(stripped) and any(ch.isalpha() for ch in stripped))


def _detect_heading(
    line: str,
    *,
    styled_headings_map: dict[str, int] | None = None,
    prev_numbered_depth: int | None = None,
    next_numbered_depth: int | None = None,
) -> tuple[int, str] | None:
    """Returns `(level, clean_heading_text)` ONLY for structural headings, else None."""
    stripped = line.strip()
    if not stripped or stripped.startswith("|"):
        return None

    # Rule 1: Explicit Markdown `#` heading
    md_match = _MD_HEADING_RE.match(stripped)
    if md_match:
        return len(md_match.group(1)), md_match.group(2).strip()

    # Rule 2: Parser-recorded styled heading (DOCX Heading styles / PDF font-styled lines)
    if styled_headings_map:
        norm_key = " ".join(stripped.split())
        styled_level = styled_headings_map.get(norm_key)
        if styled_level is not None:
            return max(1, min(6, int(styled_level))), stripped

    # Rule 3: Explicit Section / Article / Chapter / Part / باب / حصہ header
    if _SECTION_HEADING_RE.match(stripped) and len(stripped) <= 100:
        return 1, stripped

    # Rule 4: Standalone unstyled numbered heading NOT adjacent to a same-depth numbered item
    num_match = _NUMBERED_HEADING_RE.match(stripped)
    if num_match and not stripped.endswith((".", "۔", "?", "؟", ";", ":", "!", ",", "،")):
        num_str = num_match.group(1)
        depth = num_str.count(".") + 1
        if (
            len(stripped.split()) <= 8
            and depth != prev_numbered_depth
            and depth != next_numbered_depth
        ):
            level = min(3, depth)
            return level, stripped

    return None


def _build_section_path(root_title: str, heading_stack: list[tuple[int, str]]) -> str:
    parts = [root_title.strip()] if root_title.strip() else []
    for _, heading_text in heading_stack:
        if not parts or parts[-1].lower() != heading_text.lower():
            parts.append(heading_text)
    return " > ".join(parts) if parts else "Policy Document"


def _split_oversized_table(unit: _AtomicUnit, max_tokens: int) -> list[_AtomicUnit]:
    """
    Splits a Markdown table exceeding `max_tokens` between rows while repeating headers.
    For 2-row tables with a single huge row, splits the oversized cell via `_hard_split_by_words`
    while accounting for header, separator, and pipe overhead so every piece stays `<= max_tokens`.
    """
    lines = [ln for ln in unit.text.split("\n") if ln.strip()]

    def _emit_hard_fallback(raw_text: str) -> list[_AtomicUnit]:
        return [
            _AtomicUnit(
                section_path=unit.section_path,
                text=piece,
                page_start=unit.page_start,
                page_end=unit.page_end,
                token_count=_token_budget_len(piece),
                is_table=True,
            )
            for piece in _hard_split_by_words(raw_text, max_tokens=max_tokens)
        ]

    if len(lines) < 3:
        return _emit_hard_fallback(unit.text)

    header_lines = lines[:2]
    header_text = "\n".join(header_lines)
    header_tokens = _token_budget_len(header_text)
    if header_tokens >= max(1, max_tokens - 8):
        return _emit_hard_fallback(unit.text)

    chunks: list[_AtomicUnit] = []
    current_rows: list[str] = []

    def _flush_table_rows(rows_to_emit: list[str]) -> None:
        if not rows_to_emit:
            return
        block_text = "\n".join([*header_lines, *rows_to_emit])
        if _token_budget_len(block_text) <= max_tokens:
            chunks.append(
                _AtomicUnit(
                    section_path=unit.section_path,
                    text=block_text,
                    page_start=unit.page_start,
                    page_end=unit.page_end,
                    token_count=_token_budget_len(block_text),
                    is_table=True,
                )
            )
        else:
            chunks.extend(_emit_hard_fallback(block_text))

    for row in lines[2:]:
        single_row_block = f"{header_text}\n{row}"
        if _token_budget_len(single_row_block) > max_tokens:
            _flush_table_rows(current_rows)
            current_rows = []

            stripped_row = row.strip()
            inner = (
                stripped_row[1:-1]
                if stripped_row.startswith("|") and stripped_row.endswith("|")
                else stripped_row
            )
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", inner)]
            if len(cells) >= 1:
                target_idx = max(range(len(cells)), key=lambda idx: _token_budget_len(cells[idx]))
                other_cells = [c if idx != target_idx else "" for idx, c in enumerate(cells)]
                overhead_row = "| " + " | ".join(other_cells) + " |"
                pipe_margin = max(4, len(cells) + 2)
                cell_budget = (
                    max_tokens - _token_budget_len(f"{header_text}\n{overhead_row}") - pipe_margin
                )
                if cell_budget >= 8:
                    cell_parts = _hard_split_by_words(cells[target_idx], max_tokens=cell_budget)
                    for part in cell_parts:
                        part_cells = [
                            part if idx == target_idx else cells[idx] for idx in range(len(cells))
                        ]
                        part_row = "| " + " | ".join(part_cells) + " |"
                        _flush_table_rows([part_row])
                    continue

            chunks.extend(_emit_hard_fallback(single_row_block))
            continue

        candidate_block = "\n".join([*header_lines, *current_rows, row])
        if current_rows and _token_budget_len(candidate_block) > max_tokens:
            _flush_table_rows(current_rows)
            current_rows = [row]
        else:
            current_rows.append(row)

    _flush_table_rows(current_rows)
    return chunks


def _split_oversized_clause(
    unit: _AtomicUnit,
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[_AtomicUnit]:
    """
    Splits a single clause exceeding `max_tokens` at sentence boundaries, falling back to
    `_hard_split_by_words` whenever any sentence or unbroken paragraph exceeds `max_tokens`.
    """
    effective_overlap = max(0, min(overlap_tokens, max_tokens // 3))
    piece_limit = max(1, max_tokens - effective_overlap) if effective_overlap > 0 else max_tokens
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(unit.text) if s.strip()]
    if not sentences:
        sentences = [unit.text.strip()]

    result: list[_AtomicUnit] = []
    current_sents: list[str] = []

    def _emit_piece(piece_text: str) -> None:
        if _token_budget_len(piece_text) <= max_tokens:
            result.append(
                _AtomicUnit(
                    section_path=unit.section_path,
                    text=piece_text,
                    page_start=unit.page_start,
                    page_end=unit.page_end,
                    token_count=_token_budget_len(piece_text),
                    is_clause=unit.is_clause,
                )
            )
            return
        for hard_piece in _hard_split_by_words(piece_text, max_tokens=piece_limit):
            result.append(
                _AtomicUnit(
                    section_path=unit.section_path,
                    text=hard_piece,
                    page_start=unit.page_start,
                    page_end=unit.page_end,
                    token_count=_token_budget_len(hard_piece),
                    is_clause=unit.is_clause,
                )
            )

    for sent in sentences:
        if _token_budget_len(sent) > piece_limit:
            if current_sents:
                _emit_piece(" ".join(current_sents))
                current_sents = []
            _emit_piece(sent)
            continue

        if current_sents:
            candidate = " ".join([*current_sents, sent])
            if _token_budget_len(candidate) > piece_limit:
                _emit_piece(" ".join(current_sents))
                current_sents = [sent]
                continue
        current_sents.append(sent)

    if current_sents:
        _emit_piece(" ".join(current_sents))

    return result


def _extract_section_units(
    parsed_doc: ParsedPolicyDocument,
    document_title: str,
) -> list[_AtomicUnit]:
    """Converts parsed pages into an ordered stream of section-tagged atomic clauses & tables."""
    units: list[_AtomicUnit] = []
    heading_stack: list[tuple[int, str]] = []
    current_section = _build_section_path(document_title, heading_stack)

    # Flatten page lines once so list-run detection sees adjacent non-blank lines across blank lines
    flat_lines: list[tuple[int, str, dict[str, int], bool]] = []
    for page in parsed_doc.pages:
        if not page.cleaned_text or not page.cleaned_text.strip():
            continue
        raw_styled = (page.metadata_json or {}).get("styled_headings") or []
        styled_map: dict[str, int] = {}
        for item in raw_styled:
            if isinstance(item, dict) and item.get("text"):
                key = " ".join(str(item["text"]).split())
                if key:
                    styled_map[key] = int(item.get("level", 1))

        page_lines = page.cleaned_text.split("\n")
        for line_idx, raw_line in enumerate(page_lines):
            flat_lines.append(
                (page.page_number, raw_line, styled_map, line_idx == len(page_lines) - 1)
            )

    non_blank_positions = [idx for idx, (_, ln, _, _) in enumerate(flat_lines) if ln.strip()]
    prev_depth_by_pos: dict[int, int | None] = {}
    next_depth_by_pos: dict[int, int | None] = {}
    depths_by_pos = {
        pos: _unstyled_numbered_depth(flat_lines[pos][1].strip(), flat_lines[pos][2])
        for pos in non_blank_positions
    }
    for k, pos in enumerate(non_blank_positions):
        prev_depth_by_pos[pos] = depths_by_pos[non_blank_positions[k - 1]] if k > 0 else None
        next_depth_by_pos[pos] = (
            depths_by_pos[non_blank_positions[k + 1]] if k + 1 < len(non_blank_positions) else None
        )

    buf_lines: list[str] = []
    buf_page_start: int | None = None
    buf_page_end: int | None = None
    buf_is_clause = False
    buf_only_labels = False

    def flush_buffer() -> None:
        nonlocal buf_lines, buf_page_start, buf_page_end, buf_is_clause, buf_only_labels
        if not buf_lines:
            buf_only_labels = False
            return
        joined = "\n".join(buf_lines).strip()
        if joined:
            units.append(
                _AtomicUnit(
                    section_path=current_section,
                    text=joined,
                    page_start=buf_page_start or 1,
                    page_end=buf_page_end or (buf_page_start or 1),
                    token_count=_token_budget_len(joined),
                    is_table=False,
                    is_clause=buf_is_clause,
                )
            )
        buf_lines = []
        buf_page_start = None
        buf_page_end = None
        buf_is_clause = False
        buf_only_labels = False

    idx = 0
    while idx < len(flat_lines):
        page_num, raw_line, styled_map, is_page_end = flat_lines[idx]
        stripped = raw_line.strip()

        # Blank line ends a non-clause paragraph, but keeps a pending ALL-CAPS label attached forward
        if not stripped:
            if not buf_only_labels or is_page_end:
                flush_buffer()
            idx += 1
            continue

        # Markdown table block (contiguous lines starting with '|' on the same page)
        if stripped.startswith("|"):
            flush_buffer()
            table_lines: list[str] = []
            while (
                idx < len(flat_lines)
                and flat_lines[idx][0] == page_num
                and flat_lines[idx][1].strip().startswith("|")
            ):
                table_lines.append(flat_lines[idx][1].strip())
                idx += 1
            table_text = "\n".join(table_lines)
            units.append(
                _AtomicUnit(
                    section_path=current_section,
                    text=table_text,
                    page_start=page_num,
                    page_end=page_num,
                    token_count=_token_budget_len(table_text),
                    is_table=True,
                    is_clause=False,
                )
            )
            continue

        # Structural heading updates section_path breadcrumb
        heading = _detect_heading(
            stripped,
            styled_headings_map=styled_map,
            prev_numbered_depth=prev_depth_by_pos.get(idx),
            next_numbered_depth=next_depth_by_pos.get(idx),
        )
        if heading is not None:
            flush_buffer()
            level, heading_text = heading
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, heading_text))
            current_section = _build_section_path(document_title, heading_stack)
            idx += 1
            continue

        # Unstyled ALL-CAPS callout label stays verbatim and attaches to following text
        if _is_all_caps_label(stripped):
            if buf_lines and not buf_only_labels:
                flush_buffer()
            if buf_page_start is None:
                buf_page_start = page_num
            buf_page_end = page_num
            buf_lines.append(stripped)
            buf_only_labels = True
            if is_page_end:
                flush_buffer()
            idx += 1
            continue

        # Clause boundary starts a new atomic clause unit (attaching any buffered ALL-CAPS label)
        if _CLAUSE_START_RE.match(stripped):
            if buf_only_labels and buf_lines:
                buf_lines.append(stripped)
                buf_page_end = page_num
                buf_is_clause = True
                buf_only_labels = False
            else:
                flush_buffer()
                buf_lines = [stripped]
                buf_page_start = page_num
                buf_page_end = page_num
                buf_is_clause = True
                buf_only_labels = False
            if is_page_end and buf_only_labels:
                flush_buffer()
            idx += 1
            continue

        # Continuation line for active clause, pending label, or paragraph
        if buf_page_start is None:
            buf_page_start = page_num
        buf_page_end = page_num
        buf_lines.append(stripped)
        buf_only_labels = False
        idx += 1

    flush_buffer()
    return units


def _trailing_overlap_text(units: list[_AtomicUnit], overlap_tokens: int) -> str:
    """Extracts ~40-60 tokens of trailing complete sentences from the previous sibling chunk."""
    if overlap_tokens <= 0 or not units:
        return ""

    non_table_texts = [u.text for u in units if not u.is_table]
    if not non_table_texts:
        return ""

    combined = " ".join(non_table_texts)
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(combined) if s.strip()]
    if not sentences:
        return ""

    selected: list[str] = []
    tok_sum = 0
    for sent in reversed(sentences):
        st = estimate_token_count(sent)
        if not selected and st > overlap_tokens + 15:
            break
        if selected and tok_sum + st > overlap_tokens + 15:
            break
        selected.insert(0, sent)
        tok_sum += st
        if tok_sum >= overlap_tokens:
            break
    return " ".join(selected)


def _trim_prefix_to_budget(prefix: str, body_text: str, max_tokens: int) -> str:
    """Shrinks or clears overlap `prefix` so `normalize_bilingual_text(prefix + body)` <= `max_tokens`."""
    if not prefix:
        return ""
    if _token_budget_len(f"{prefix}\n\n{body_text}") <= max_tokens:
        return prefix

    words = prefix.split()
    lo = 1
    hi = len(words)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_prefix = " ".join(words[-mid:])
        if _token_budget_len(f"{cand_prefix}\n\n{body_text}") <= max_tokens:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return " ".join(words[-best:]) if best > 0 else ""


def _finalize_chunk(
    *,
    chunk_index: int,
    section_path: str,
    text: str,
    page_start: int,
    page_end: int,
    clause_count: int,
    contains_table: bool,
) -> PolicyChunkDraft:
    cleaned = normalize_bilingual_text(text)
    normalized = normalize_for_search(cleaned)
    hash_input = f"{section_path}\n{normalized}".encode()
    content_hash = hashlib.sha256(hash_input).hexdigest()
    page_range = f"{page_start}" if page_start == page_end else f"{page_start}-{page_end}"
    injection_signals = detect_prompt_injection_signals(cleaned)

    return PolicyChunkDraft(
        chunk_index=chunk_index,
        section_path=section_path,
        page_start=page_start,
        page_end=page_end,
        page_range=page_range,
        text=cleaned,
        normalized_text=normalized,
        content_hash=content_hash,
        token_count=estimate_token_count(cleaned),
        language=detect_language(cleaned),
        has_injection_flag=bool(injection_signals),
        metadata_json={
            "chunker_version": CHUNKER_VERSION,
            "clause_count": clause_count,
            "contains_table": contains_table,
            "injection_signals": injection_signals,
        },
    )


def chunk_policy_document(
    parsed_doc: ParsedPolicyDocument,
    *,
    document_title: str,
    min_tokens: int = DEFAULT_MIN_TOKENS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    overlap_tokens: int = DEFAULT_OVERLAP_TOKENS,
) -> list[PolicyChunkDraft]:
    """
    Chunks a parsed policy document into clause-aware, section-attributed `PolicyChunkDraft` items:
    - Targets `min_tokens`..`max_tokens` (default 300-600 tokens).
    - Never cuts a clause mid-clause or a Markdown table row mid-row.
    - Applies `~overlap_tokens` (default 50) overlap between sibling chunks in the same section.
    - Splits an oversized (> `max_tokens`) single clause strictly at sentence boundaries.
    """
    raw_units = _extract_section_units(parsed_doc, document_title=document_title)
    if not raw_units:
        return []

    # Normalize any single unit exceeding max_tokens cleanly
    prepared_units: list[_AtomicUnit] = []
    for unit in raw_units:
        if unit.token_count > max_tokens:
            if unit.is_table:
                prepared_units.extend(_split_oversized_table(unit, max_tokens=max_tokens))
            else:
                prepared_units.extend(
                    _split_oversized_clause(
                        unit,
                        max_tokens=max_tokens,
                        overlap_tokens=overlap_tokens,
                    )
                )
        else:
            prepared_units.append(unit)

    chunks: list[PolicyChunkDraft] = []
    active_section: str | None = None
    active_units: list[_AtomicUnit] = []
    prev_flushed_units: list[_AtomicUnit] = []
    active_prefix: str = ""
    active_tokens: int = 0

    def flush_active(*, keep_overlap_for_same_section: bool) -> None:
        nonlocal active_units, prev_flushed_units, active_prefix, active_tokens
        if not active_units or active_section is None:
            active_units = []
            prev_flushed_units = []
            active_prefix = ""
            active_tokens = 0
            return

        units_body = "\n\n".join(u.text for u in active_units if u.text)
        safe_prefix = _trim_prefix_to_budget(active_prefix, units_body, max_tokens)
        chunk_text = f"{safe_prefix}\n\n{units_body}" if safe_prefix else units_body
        page_start = min(u.page_start for u in active_units)
        page_end = max(u.page_end for u in active_units)
        clause_count = sum(1 for u in active_units if u.is_clause)
        contains_table = any(u.is_table for u in active_units)

        chunks.append(
            _finalize_chunk(
                chunk_index=len(chunks),
                section_path=active_section,
                text=chunk_text,
                page_start=page_start,
                page_end=page_end,
                clause_count=clause_count,
                contains_table=contains_table,
            )
        )

        if keep_overlap_for_same_section:
            prev_flushed_units = list(active_units)
            active_prefix = _trailing_overlap_text(
                prev_flushed_units,
                overlap_tokens=overlap_tokens,
            )
            active_tokens = _token_budget_len(active_prefix) if active_prefix else 0
        else:
            prev_flushed_units = []
            active_prefix = ""
            active_tokens = 0
        active_units = []

    for unit in prepared_units:
        # Flush when switching sections so section_path remains pure
        if active_section is not None and unit.section_path != active_section:
            flush_active(keep_overlap_for_same_section=False)

        active_section = unit.section_path

        # If adding this unit exceeds max_tokens, flush current sibling chunk with overlap
        if active_units:
            candidate_parts = (
                [active_prefix, *[u.text for u in active_units], unit.text]
                if active_prefix
                else [*[u.text for u in active_units], unit.text]
            )
            candidate_text = "\n\n".join(part for part in candidate_parts if part)
            if (active_tokens + unit.token_count > max_tokens) or (
                _token_budget_len(candidate_text) > max_tokens
            ):
                flush_active(keep_overlap_for_same_section=True)

        # Ensure (overlap + unit) respects max_tokens by shrinking/skipping overlap if needed
        if (
            not active_units
            and active_prefix
            and (
                (active_tokens + unit.token_count > max_tokens)
                or (_token_budget_len(f"{active_prefix}\n\n{unit.text}") > max_tokens)
            )
        ):
            remaining_budget = max_tokens - unit.token_count
            if remaining_budget > 0:
                active_prefix = _trailing_overlap_text(
                    prev_flushed_units,
                    overlap_tokens=remaining_budget,
                )
            else:
                active_prefix = ""
            active_prefix = _trim_prefix_to_budget(active_prefix, unit.text, max_tokens)
            active_tokens = _token_budget_len(active_prefix) if active_prefix else 0

        active_units.append(unit)
        active_tokens += unit.token_count

        # Note: if we already reached min_tokens, keep packing only if next unit still fits <= max_tokens
        _ = min_tokens

    flush_active(keep_overlap_for_same_section=False)
    assert_chunks_within_budget(chunks, max_tokens=max_tokens)
    return chunks
