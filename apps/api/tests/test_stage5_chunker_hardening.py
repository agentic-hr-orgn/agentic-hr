"""
Paired Regression & Adversarial Hardening Tests for Sprint 3 Prompt 3.2:
- P1-08: Numbered list preservation, ALL-CAPS label preservation, styled DOCX/PDF headings,
  Urdu numbered clauses, standalone numbered headings, no-text-loss multiset invariant, CHUNKER_VERSION=2.
- P2-18: Hard word/character splitting with Unicode combining-mark/joiner backoff, oversized
  2-row table splitting, overlap budget guard, ChunkSizeError, assert_chunks_within_budget,
  and estimate_embedding_input_tokens.
"""

from __future__ import annotations

import json
import unicodedata
from collections import Counter
from pathlib import Path

import pytest

from app.services import policy_chunker
from app.services.policy_chunker import (
    PolicyChunkDraft,
    chunk_policy_document,
    estimate_token_count,
)
from app.services.policy_parser import (
    LayeredPolicyParser,
    ParsedPolicyDocument,
    ParsedPolicyPage,
)
from app.services.text_normalizer import normalize_bilingual_text
from tests.fixtures.stage5_policies.builder import (
    CORPUS_DIR,
    CORPUS_SPECS,
    IT_USAGE_PAGE_2_REPAIRED_TEXT,
    build_custom_docx_bytes,
    build_styled_pdf_bytes,
)

STAGE7_CORPUS_PATH = (
    Path(__file__).resolve().parent.parent / "app" / "evals" / "stage7_eval_18.json"
)


def _doc_from_pages(
    pages_text: list[str],
    *,
    file_name: str = "policy.txt",
    language: str = "en",
) -> ParsedPolicyDocument:
    pages = [
        ParsedPolicyPage(
            page_number=idx,
            raw_text=txt,
            cleaned_text=normalize_bilingual_text(txt),
            language=language,  # type: ignore[arg-type]
            quality_score=1.0,
            needs_ocr=False,
            ocr_applied=False,
            extraction_status="ok",
        )
        for idx, txt in enumerate(pages_text, start=1)
    ]
    return ParsedPolicyDocument(
        file_name=file_name,
        mime_type="text/plain",
        page_count=len(pages),
        pages=pages,
    )


def _norm_non_heading_lines(
    lines: list[str], heading_lines: set[str] | None = None
) -> Counter[str]:
    counts: Counter[str] = Counter()
    for raw in lines:
        norm = " ".join(normalize_bilingual_text(raw).split())
        if not norm:
            continue
        if heading_lines and norm in heading_lines:
            continue
        counts[norm] += 1
    return counts


# ==============================================================================
# P1-08: Numbered Lists vs. Standalone Headings, Nested Lists & Urdu Clauses
# ==============================================================================
def test_p1_08_a_numbered_list_items_preserved_and_not_mislabeled() -> None:
    """
    Phase A (a): Numbered list items must stay verbatim in chunk text and NEVER become
    section headings or be dropped from indexed output.
    """
    page_text = (
        "1. Annual leave\n2. Sick leave\n3. Casual leave\nEmployees may take up to 5 days per type."
    )
    chunks = chunk_policy_document(_doc_from_pages([page_text]), document_title="Leave Policy")

    assert len(chunks) >= 1
    assert all(ch.section_path == "Leave Policy" for ch in chunks)
    combined = "\n".join(ch.text for ch in chunks)
    for expected in (
        "1. Annual leave",
        "2. Sick leave",
        "3. Casual leave",
        "Employees may take up to 5 days per type.",
    ):
        assert expected in combined

    # Blank lines between numbered list items must still be treated as a list run
    spaced_list = (
        "1. Annual leave\n\n"
        "2. Sick leave\n\n"
        "3. Casual leave\n\n"
        "Employees may take up to 5 days per type."
    )
    spaced_chunks = chunk_policy_document(
        _doc_from_pages([spaced_list]),
        document_title="Leave Policy",
    )
    assert all(ch.section_path == "Leave Policy" for ch in spaced_chunks)
    spaced_combined = "\n".join(ch.text for ch in spaced_chunks)
    assert "1. Annual leave" in spaced_combined
    assert "2. Sick leave" in spaced_combined
    assert "3. Casual leave" in spaced_combined

    # Long (>8 words) / period-terminated numbered item adjacent to short item keeps list intact
    mixed_len_list = (
        "1. Confirmed full-time employees receive twenty paid annual leave days every calendar year.\n"
        "2. Sick leave\n"
        "3. Casual leave"
    )
    mixed_chunks = chunk_policy_document(
        _doc_from_pages([mixed_len_list]),
        document_title="Leave Policy",
    )
    assert all(ch.section_path == "Leave Policy" for ch in mixed_chunks)
    mixed_combined = "\n".join(ch.text for ch in mixed_chunks)
    assert "1. Confirmed full-time employees" in mixed_combined
    assert "2. Sick leave" in mixed_combined
    assert "3. Casual leave" in mixed_combined


def test_p1_08_nested_lists_urdu_clauses_and_standalone_numbered_headings() -> None:
    """
    Verifies nested lists (`1.`, `1.1`, `(a)`), Urdu numbered clauses (`دفعہ ۲۰`, `۱۔`),
    standalone numbered heading `2. Leave Types`, and `1. Purpose` followed by `1.1 ...`.
    """
    # 1. Nested list + standalone heading + 1. Purpose followed by 1.1
    text = (
        "1. Purpose\n"
        "1.1 This policy defines employee leave entitlements.\n"
        "1.2 Department heads track balances monthly.\n"
        "(a) Submit requests via the HR portal.\n"
        "(b) Attach supporting certificates when needed.\n\n"
        "This introductory paragraph applies across all teams.\n\n"
        "2. Leave Types\n\n"
        "Confirmed staff receive paid annual, sick, and casual leave."
    )
    chunks = chunk_policy_document(_doc_from_pages([text]), document_title="Leave Policy")
    paths = [ch.section_path for ch in chunks]
    assert "Leave Policy > 1. Purpose" in paths
    assert "Leave Policy > 2. Leave Types" in paths
    combined = "\n".join(ch.text for ch in chunks)
    for snippet in (
        "1.1 This policy defines employee leave entitlements.",
        "1.2 Department heads track balances monthly.",
        "(a) Submit requests via the HR portal.",
        "(b) Attach supporting certificates when needed.",
        "Confirmed staff receive paid annual, sick, and casual leave.",
    ):
        assert snippet in combined

    # 2. Urdu numbered clauses & Urdu list items
    urdu_text = (
        "## سالانہ چھٹی کے اصول\n"
        "دفعہ ۲۰: تمام ملازمین کو ہر سال بیس دن کی سالانہ چھٹی ملتی ہے۔\n"
        "۱۔ سالانہ چھٹی\n"
        "۲۔ طبی چھٹی\n"
        "یہ تمام سہولیات مستقل عملے کے لیے ہیں۔"
    )
    urdu_chunks = chunk_policy_document(
        _doc_from_pages([urdu_text], language="ur"),
        document_title="Urdu Leave Policy",
    )
    assert len(urdu_chunks) >= 1
    assert all(ch.section_path == "Urdu Leave Policy > سالانہ چھٹی کے اصول" for ch in urdu_chunks)
    urdu_combined = "\n".join(ch.text for ch in urdu_chunks)
    assert "دفعہ ۲۰:" in urdu_combined
    assert "۱۔ سالانہ چھٹی" in urdu_combined
    assert "۲۔ طبی چھٹی" in urdu_combined
    assert sum(ch.metadata_json["clause_count"] for ch in urdu_chunks) >= 3


# ==============================================================================
# P1-08: Unstyled ALL-CAPS Labels Preserved Verbatim
# ==============================================================================
def test_p1_08_b_all_caps_labels_preserved_and_never_pop_parents() -> None:
    """
    Phase A (b): Unstyled ALL-CAPS lines (`IMPORTANT`, `NOTE`, `WARNING`, `ELIGIBILITY`,
    `EXCLUSIONS`) never alter `section_path`, never pop parent headings, never `.title()`-case,
    and remain verbatim in chunk text.
    """
    # Exact Phase A (b) reproduction
    doc_b = _doc_from_pages(
        ["## 1. Leave Rules\nIMPORTANT\nEmployees must submit requests 5 days early."]
    )
    chunks_b = chunk_policy_document(doc_b, document_title="HR Handbook")
    assert len(chunks_b) == 1
    assert chunks_b[0].section_path == "HR Handbook > 1. Leave Rules"
    assert "Important" not in chunks_b[0].section_path
    assert "IMPORTANT" in chunks_b[0].text
    assert "Employees must submit requests 5 days early." in chunks_b[0].text

    # All 5 canonical labels, consecutive labels, page-start, page-end, and table cells
    page1 = (
        "NOTE\n"
        "WARNING\n"
        "Policy applies from day one.\n\n"
        "# Policy\n"
        "## 2. Benefits\n"
        "ELIGIBILITY\n\n"
        "1.1 Full-time permanent staff qualify after probation.\n"
        "EXCLUSIONS\n"
        "Contractors and temporary interns are excluded.\n\n"
        "| Label | Detail |\n"
        "| --- | --- |\n"
        "| NOTE | Paid in PKR |\n"
        "IMPORTANT"
    )
    chunks = chunk_policy_document(_doc_from_pages([page1]), document_title="Benefits Guide")
    all_paths = {ch.section_path for ch in chunks}
    for bad in ("Note", "Warning", "Eligibility", "Exclusions", "Important"):
        assert all(bad not in p for p in all_paths), f"Unexpected title-cased path: {all_paths}"

    combined = "\n".join(ch.text for ch in chunks)
    for label in ("NOTE", "WARNING", "ELIGIBILITY", "EXCLUSIONS", "IMPORTANT"):
        assert label in combined
    assert "NOTE\nWARNING\nPolicy applies from day one." in combined
    assert "ELIGIBILITY\n1.1 Full-time permanent staff qualify after probation." in combined
    assert "| NOTE | Paid in PKR |" in combined


# ==============================================================================
# P1-08: Styled Headings in Real DOCX & PDF Files + Empty/Scanned PDF Handling
# ==============================================================================
def test_p1_08_styled_headings_real_docx_and_pdf_and_scanned_page() -> None:
    """
    Verifies real DOCX Heading styles and multi-font PDF styled headings populate
    `metadata_json["styled_headings"]` and drive `section_path`, while unstyled PDF
    numbered lists produce zero false headings and empty/scanned pages produce `[]`.
    """
    parser = LayeredPolicyParser()

    # 1. Real DOCX with Heading 1, Heading 2, ALL-CAPS label, and numbered list
    docx_bytes = build_custom_docx_bytes(
        [
            ("h1", "Leave Framework"),
            ("h2", "Entitlement Categories"),
            ("p", "IMPORTANT"),
            ("p", "1. Annual leave"),
            ("p", "2. Sick leave"),
            ("p", "3. Casual leave"),
            ("p", "Employees may take up to 5 days per type."),
        ]
    )
    parsed_docx = parser.parse(
        docx_bytes,
        file_name="styled_leave.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    assert parsed_docx.pages[0].metadata_json["styled_headings"] == [
        {"text": "Leave Framework", "level": 1},
        {"text": "Entitlement Categories", "level": 2},
    ]
    docx_chunks = chunk_policy_document(parsed_docx, document_title="HR Handbook")
    assert all(
        ch.section_path == "HR Handbook > Leave Framework > Entitlement Categories"
        for ch in docx_chunks
    )
    docx_text = "\n".join(ch.text for ch in docx_chunks)
    for item in ("IMPORTANT", "1. Annual leave", "2. Sick leave", "3. Casual leave"):
        assert item in docx_text

    # 2. Real multi-font PDF with styled headings (18pt Bold H1, 14pt Bold H2, 10pt Bold H3)
    #    plus 10pt regular body & unstyled numbered list + empty scanned page 2
    pdf_bytes = build_styled_pdf_bytes(
        [
            [
                ("1. Leave Policy", 18.0, True),
                ("1.1 Core Entitlements", 14.0, True),
                ("Policy Overview", 10.0, True),
                ("Full-time staff receive paid time off each calendar year.", 10.0, False),
                ("1. Annual leave", 10.0, False),
                ("2. Sick leave", 10.0, False),
                ("3. Casual leave", 10.0, False),
                ("IMPORTANT", 10.0, False),
                ("Carry-forward requests expire on December 31 each year.", 10.0, False),
            ],
            [],
        ]
    )
    parsed_pdf = parser.parse(pdf_bytes, file_name="styled.pdf", mime_type="application/pdf")
    assert parsed_pdf.pages[0].metadata_json["styled_headings"] == [
        {"text": "1. Leave Policy", "level": 1},
        {"text": "1.1 Core Entitlements", "level": 2},
        {"text": "Policy Overview", "level": 3},
    ]
    assert parsed_pdf.pages[1].metadata_json["styled_headings"] == []
    # cleaned_text must remain raw extracted lines (not prefixed with '#')
    assert not parsed_pdf.pages[0].cleaned_text.startswith("#")

    pdf_chunks = chunk_policy_document(parsed_pdf, document_title="Acme Policy")
    assert all(
        ch.section_path == "Acme Policy > 1. Leave Policy > 1.1 Core Entitlements > Policy Overview"
        for ch in pdf_chunks
    )
    pdf_text = "\n".join(ch.text for ch in pdf_chunks)
    for expected in ("1. Annual leave", "2. Sick leave", "3. Casual leave", "IMPORTANT"):
        assert expected in pdf_text

    # 3. Unstyled PDF numbered list (all 10pt regular) -> zero styled headings, zero false headings
    unstyled_pdf = build_styled_pdf_bytes(
        [
            [
                ("1. Annual leave", 10.0, False),
                ("2. Sick leave", 10.0, False),
                ("3. Casual leave", 10.0, False),
                ("Employees may take up to 5 days per type.", 10.0, False),
            ]
        ]
    )
    parsed_unstyled = parser.parse(
        unstyled_pdf,
        file_name="unstyled_list.pdf",
        mime_type="application/pdf",
    )
    assert parsed_unstyled.pages[0].metadata_json["styled_headings"] == []
    unstyled_chunks = chunk_policy_document(parsed_unstyled, document_title="Leave Policy")
    assert all(ch.section_path == "Leave Policy" for ch in unstyled_chunks)
    unstyled_text = "\n".join(ch.text for ch in unstyled_chunks)
    assert "1. Annual leave" in unstyled_text
    assert "2. Sick leave" in unstyled_text
    assert "3. Casual leave" in unstyled_text


# ==============================================================================
# P1-08: No-Text-Loss Multiset Line Invariant Across Fixtures & Gold Corpus
# ==============================================================================
def test_p1_08_no_text_loss_multiset_invariant_all_fixtures_and_gold_corpus() -> None:
    """
    Proves zero non-heading source text is ever dropped across:
    - All 7 Stage 5 binary fixtures (plus repaired IT Usage page 2)
    - All 8 Stage 7 gold-set corpus documents
    - Adversarial list + ALL-CAPS label documents
    """
    parser = LayeredPolicyParser()

    def _check_doc(parsed_doc: ParsedPolicyDocument, title: str) -> None:
        chunks = chunk_policy_document(parsed_doc, document_title=title)
        assert all(ch.metadata_json.get("chunker_version") == 2 for ch in chunks)

        source_lines: list[str] = []
        heading_texts: set[str] = set()
        for page in parsed_doc.pages:
            for sh in page.metadata_json.get("styled_headings", []):
                heading_texts.add(" ".join(normalize_bilingual_text(str(sh["text"])).split()))
            for ln in page.cleaned_text.split("\n"):
                s = ln.strip()
                if not s:
                    continue
                if s.startswith("#") or s.lower().startswith(("section ", "باب ")):
                    heading_texts.add(" ".join(normalize_bilingual_text(s).split()))
                else:
                    source_lines.append(s)

        chunk_lines = [ln for ch in chunks for ln in ch.text.split("\n")]
        src_counts = _norm_non_heading_lines(source_lines, heading_texts)
        out_counts = _norm_non_heading_lines(chunk_lines)
        for line, cnt in src_counts.items():
            assert out_counts[line] >= cnt, f"Dropped line {line!r} in {title}"

    for spec in CORPUS_SPECS:
        raw = (CORPUS_DIR / spec.file_name).read_bytes()
        parsed = parser.parse(raw, file_name=spec.file_name, mime_type=spec.mime_type)
        _check_doc(parsed, spec.title)
        if spec.key == "it_usage":
            parsed.pages[1].cleaned_text = normalize_bilingual_text(IT_USAGE_PAGE_2_REPAIRED_TEXT)
            parsed.pages[1].needs_ocr = False
            parsed.pages[1].extraction_status = "ok"
            _check_doc(parsed, spec.title)

    stage7 = json.loads(STAGE7_CORPUS_PATH.read_text(encoding="utf-8"))
    for doc_spec in stage7["corpus"]:
        parsed = parser.parse(
            str(doc_spec["content"]).encode("utf-8"),
            file_name=f"{doc_spec['key']}.txt",
            mime_type="text/plain",
        )
        _check_doc(parsed, str(doc_spec["title"]))

    adversarial = _doc_from_pages(
        ["IMPORTANT\n1. First\n2. Second\n3. Third\nNOTE\nFinal obligation sentence."]
    )
    _check_doc(adversarial, "Adversarial Policy")


# ==============================================================================
# P2-18: Hard Word/Char Split, Combining-Mark Backoff, Huge 2-Row Tables, Budget
# ==============================================================================
def test_p2_18_c_oversized_unbroken_ascii_urdu_and_url_hard_split() -> None:
    """
    Phase A (c): 25,000-char unbroken ASCII, 25,000-char unbroken Urdu with combining marks
    & joiners, and 100,000-char single URL all split strictly <= `max_tokens` (600) with
    zero chunks starting on combining marks or joiners and zero text loss.
    """
    # 1a. 25,000-char space-separated unbroken paragraph (no sentence punctuation)
    words_25k = ("policy " * 3572).strip()[:25000]
    chunks_words = chunk_policy_document(
        _doc_from_pages([words_25k]),
        document_title="Leave Policy",
        max_tokens=600,
    )
    assert len(chunks_words) > 1
    assert all(ch.token_count <= 600 for ch in chunks_words)
    assert all(estimate_token_count(ch.text) <= 600 for ch in chunks_words)

    # 1b. 25,000-char single unbroken ASCII token (zero whitespace)
    solid_25k = "A" * 25000
    solid_pieces = policy_chunker._hard_split_by_words(solid_25k, max_tokens=600)
    assert "".join(part for piece in solid_pieces for part in piece.split()) == solid_25k
    chunks_solid = chunk_policy_document(
        _doc_from_pages([solid_25k]),
        document_title="Leave Policy",
        max_tokens=600,
    )
    assert len(chunks_solid) > 1
    assert all(ch.token_count <= 600 for ch in chunks_solid)
    assert "".join(part for ch in chunks_solid for part in ch.text.split()) == solid_25k

    # 2. 25,000-char unbroken Urdu + combining marks + zero-width joiners
    combining_sample = "ب\u064eا\u0650ت\u0651\u200dپ\u0650ی\u200cن"
    urdu_long = (combining_sample * 2500)[:25000]
    # Also test direct _hard_split_by_words with Latin combining mark sequences (`e\u0301`)
    latin_combining = ("e\u0301x" * 4000)[:12000]
    for raw_input in (urdu_long, latin_combining):
        pieces = policy_chunker._hard_split_by_words(raw_input, max_tokens=600)
        assert len(pieces) > 1
        assert "".join(part for piece in pieces for part in piece.split()) == raw_input
        for piece in pieces:
            assert estimate_token_count(piece) <= 600
            first_ch = piece[0]
            assert unicodedata.category(first_ch) not in ("Mn", "Mc", "Me")
            assert first_ch not in ("\u200c", "\u200d")

    urdu_chunks = chunk_policy_document(
        _doc_from_pages([urdu_long], language="ur"),
        document_title="Urdu Policy",
        max_tokens=600,
    )
    assert len(urdu_chunks) > 1
    for ch in urdu_chunks:
        assert ch.token_count <= 600
        assert unicodedata.category(ch.text[0]) not in ("Mn", "Mc", "Me")

    # 3. 100,000-char single URL (high punctuation density)
    url_100k = "https://acme-tech.example/policies/download?" + ("k=v&" * 24989)
    assert len(url_100k) >= 100000
    url_pieces = policy_chunker._hard_split_by_words(url_100k, max_tokens=600)
    assert "".join(part for piece in url_pieces for part in piece.split()) == url_100k
    url_chunks = chunk_policy_document(
        _doc_from_pages([url_100k]),
        document_title="IT Policy",
        max_tokens=600,
    )
    assert len(url_chunks) > 10
    assert all(ch.token_count <= 600 for ch in url_chunks)
    assert "".join(part for ch in url_chunks for part in ch.text.split()) == url_100k


def test_p2_18_d_oversized_two_row_table_and_oversized_header_fallback() -> None:
    """
    Phase A (d): 2-row Markdown table with one huge row splits across multiple chunks
    repeating header lines, all <= `max_tokens`, both directly and via real DOCX parsing.
    """
    huge_desc = " ".join(f"entitlement{i}" for i in range(900))
    table_md = f"| Rule | Description |\n| --- | --- |\n| Annual | {huge_desc} |"
    chunks = chunk_policy_document(
        _doc_from_pages([table_md]),
        document_title="Leave Policy",
        max_tokens=600,
    )
    assert len(chunks) >= 2
    for ch in chunks:
        assert ch.token_count <= 600
        assert ch.metadata_json["contains_table"] is True
        assert "| Rule | Description |" in ch.text
        assert "| --- | --- |" in ch.text

    # Real DOCX 2-row table
    docx_bytes = build_custom_docx_bytes(
        [
            ("h1", "Entitlement Schedule"),
            ("table", [["Rule", "Description"], ["Annual", huge_desc]]),
        ]
    )
    parsed_docx = LayeredPolicyParser().parse(
        docx_bytes,
        file_name="huge_table.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    docx_chunks = chunk_policy_document(parsed_docx, document_title="Leave Policy", max_tokens=600)
    assert len(docx_chunks) >= 2
    assert all(ch.token_count <= 600 for ch in docx_chunks)
    assert all(ch.section_path == "Leave Policy > Entitlement Schedule" for ch in docx_chunks)

    # Oversized header table degrades cleanly via word/char fallback without exceeding max_tokens
    huge_header = " ".join(f"Col{i}" for i in range(650))
    oversized_hdr_table = f"| {huge_header} | B |\n| --- | --- |\n| val1 | val2 |"
    hdr_chunks = chunk_policy_document(
        _doc_from_pages([oversized_hdr_table]),
        document_title="Leave Policy",
        max_tokens=600,
    )
    assert len(hdr_chunks) >= 2
    assert all(ch.token_count <= 600 for ch in hdr_chunks)


def test_p2_18_exact_boundary_overlap_guard_budget_error_version_and_determinism() -> None:
    """
    Verifies:
    - Exact-boundary clause (`token_count == max_tokens`) + sibling clause never overflows
      `max_tokens` when sibling overlap is computed.
    - `assert_chunks_within_budget` raises `ChunkSizeError` on an oversized draft.
    - Every draft carries `metadata_json["chunker_version"] == CHUNKER_VERSION == 2`.
    - `estimate_embedding_input_tokens(draft)` matches `section_path + text` token count.
    - Repeated runs are 100% deterministic.
    """
    # Construct a clause whose normalized token_count is exactly 600
    boundary_words = ["policy"] * 300
    boundary_clause = "1.1 " + " ".join(boundary_words) + "."
    while estimate_token_count(boundary_clause) < 600:
        boundary_words.append("rule")
        boundary_clause = "1.1 " + " ".join(boundary_words) + "."
    while estimate_token_count(boundary_clause) > 600:
        boundary_words.pop()
        boundary_clause = "1.1 " + " ".join(boundary_words) + "."
    assert estimate_token_count(boundary_clause) == 600

    sibling_clause = (
        "1.2 Confirmed staff must submit planned requests 5 days in advance. "
        "Managers review requests within 48 hours."
    )
    doc = _doc_from_pages([f"{boundary_clause}\n\n{sibling_clause}"])
    chunks = chunk_policy_document(doc, document_title="Leave Policy", max_tokens=600)
    assert len(chunks) == 2
    assert chunks[0].token_count == 600
    assert chunks[1].token_count <= 600

    # Budget guard raises ChunkSizeError on artificially oversized draft
    oversized_draft = PolicyChunkDraft(
        chunk_index=3,
        section_path="Leave Policy",
        page_start=1,
        page_end=1,
        page_range="1",
        text=("word " * 700).strip(),
        normalized_text=("word " * 700).strip(),
        content_hash="0" * 64,
        token_count=700,
        language="en",
        has_injection_flag=False,
        metadata_json={"chunker_version": 2},
    )
    with pytest.raises(policy_chunker.ChunkSizeError, match=r"Chunk 3.*700 > 600"):
        policy_chunker.assert_chunks_within_budget([oversized_draft], max_tokens=600)
    assert issubclass(policy_chunker.ChunkSizeError, ValueError)

    # Version stamp, embedding input estimator, and determinism
    assert policy_chunker.CHUNKER_VERSION == 2
    for ch in chunks:
        assert ch.metadata_json["chunker_version"] == 2
        expected_emb_tokens = estimate_token_count(f"{ch.section_path}\n{ch.text}")
        assert policy_chunker.estimate_embedding_input_tokens(ch) == expected_emb_tokens

    chunks_repeat = chunk_policy_document(doc, document_title="Leave Policy", max_tokens=600)
    assert [c.content_hash for c in chunks] == [c.content_hash for c in chunks_repeat]
