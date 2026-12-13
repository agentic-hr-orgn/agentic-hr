"""
Paired Regression & Adversarial Tests for Bounded Single-Open OCR Session (P3-25).
"""

from __future__ import annotations

import logging
import math
import subprocess
import sys
import types
from unittest.mock import patch

import pytest

from app.services.policy_parser import LayeredPolicyParser, ParseLimitsConfig
from tests.fixtures.stage5_policies.builder import _build_synthetic_pdf


def test_01_ocr_opens_pdf_once_enforces_pixel_cap_and_handles_timeouts_and_budgets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies with deterministic fake `pypdfium2` & `pytesseract` modules:
    - `PdfDocument` is opened ONCE for N low-confidence pages and closed on exit.
    - Render scale caps rendered pixel count (`width * height <= OCR_MAX_PIXELS`).
    - Page timeout marks `ocr_timeout` while subsequent pages still execute within budget.
    - Document budget exhaustion stops remaining OCR cleanly with `ocr_budget_exhausted`.
    - `WARNING` logs contain page number + exception class name ONLY (zero OCR text).
    """
    pdf_bytes = _build_synthetic_pdf(
        [
            ["X"],
            ["Y"],
            ["Z"],
        ]
    )

    state = {
        "open_count": 0,
        "close_count": 0,
        "rendered_dims": [],
        "timeouts_passed": [],
        "clock_now": 0.0,
    }

    class FakeBitmap:
        def __init__(self, width_px: int, height_px: int) -> None:
            self._w = width_px
            self._h = height_px

        def to_pil(self) -> object:
            return {"w": self._w, "h": self._h}

    class FakePage:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def get_size(self) -> tuple[float, float]:
            return (5000.0, 5000.0)

        def render(self, *, scale: float = 1.0) -> FakeBitmap:
            w_px = math.ceil(5000.0 * scale)
            h_px = math.ceil(5000.0 * scale)
            state["rendered_dims"].append((self._idx, scale, w_px, h_px, w_px * h_px))
            return FakeBitmap(w_px, h_px)

    class FakePdfDocument:
        def __init__(self, raw: bytes) -> None:
            state["open_count"] += 1

        def __getitem__(self, idx: int) -> FakePage:
            return FakePage(idx)

        def close(self) -> None:
            state["close_count"] += 1

    fake_pdfium = types.ModuleType("pypdfium2")
    fake_pdfium.PdfDocument = FakePdfDocument

    secret_ocr_text = "CONFIDENTIAL_OCR_BODY_MUST_NOT_BE_LOGGED_12345"

    def fake_image_to_string(image: object, *, lang: str, timeout: float) -> str:
        state["timeouts_passed"].append(timeout)
        call_num = len(state["timeouts_passed"])
        if call_num == 1:
            state["clock_now"] += 2.0
            raise subprocess.TimeoutExpired(cmd="tesseract", timeout=timeout)
        if call_num == 2:
            state["clock_now"] += 9.0
            return f"{secret_ocr_text} valid recovered policy clause text on page two."
        return secret_ocr_text

    fake_tess = types.ModuleType("pytesseract")
    fake_tess.image_to_string = fake_image_to_string

    def fake_clock() -> float:
        return float(state["clock_now"])

    limits = ParseLimitsConfig(
        enable_local_ocr=True,
        ocr_languages="urd+eng",
        ocr_max_pixels=4_000_000,
        ocr_page_timeout_seconds=5,
        ocr_document_budget_seconds=10,
    )

    with (
        caplog.at_level(logging.WARNING, logger="agentic_hr.services.policy_parser"),
        patch("app.services.policy_parser.time.monotonic", side_effect=fake_clock),
        patch.dict(sys.modules, {"pypdfium2": fake_pdfium, "pytesseract": fake_tess}),
    ):
        parsed = LayeredPolicyParser(limits=limits).parse(
            pdf_bytes,
            file_name="scanned_3p.pdf",
            mime_type="application/pdf",
        )

    assert state["open_count"] == 1
    assert state["close_count"] == 1
    assert len(state["rendered_dims"]) == 2
    for _idx, _scale, _w, _h, pixels in state["rendered_dims"]:
        assert pixels <= 4_000_000

    assert state["timeouts_passed"] == [5.0, 5.0]

    # Page 1 timed out -> stays needs_ocr with ocr_timeout telemetry
    p1 = parsed.pages[0]
    assert p1.needs_ocr is True
    assert p1.ocr_applied is False
    assert p1.metadata_json.get("ocr_error") == {
        "reason": "ocr_timeout",
        "error_class": "TimeoutExpired",
    }
    assert "ocr_timeout" in p1.metadata_json.get("quality_reasons", [])

    # Page 2 still ran and recovered text
    p2 = parsed.pages[1]
    assert p2.ocr_applied is True
    assert p2.needs_ocr is False

    # Page 3 hit document budget (11s elapsed >= 10s budget) -> ocr_budget_exhausted
    p3 = parsed.pages[2]
    assert p3.needs_ocr is True
    assert p3.ocr_applied is False
    assert p3.metadata_json.get("ocr_error") == {
        "reason": "ocr_budget_exhausted",
        "error_class": None,
    }
    assert "ocr_budget_exhausted" in p3.metadata_json.get("quality_reasons", [])

    # Warning logs contain page numbers and exception class name ONLY (zero OCR text)
    warning_messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "page=1" in warning_messages
    assert "TimeoutExpired" in warning_messages
    assert "page=3" in warning_messages
    assert secret_ocr_text not in warning_messages
