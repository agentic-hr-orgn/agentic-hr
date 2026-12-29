"""
Paired Regression & Adversarial Tests for Bounded Policy Parsing & Subprocess Isolation (P2-13).
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
import pytest
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import policy_parse_runner
from app.services.policy_parser import (
    LayeredPolicyParser,
    ParsedPolicyDocument,
    ParseLimitsConfig,
    PolicyParseError,
)
from tests.fixtures.stage5_policies.builder import _build_synthetic_pdf


def _build_valid_docx_bytes(paragraphs: list[str], *, page_breaks: bool = False) -> bytes:
    buf = io.BytesIO()
    doc = docx.Document()
    for idx, text in enumerate(paragraphs):
        if idx > 0 and page_breaks:
            doc.add_page_break()
        doc.add_paragraph(text)
    doc.save(buf)
    return buf.getvalue()


def _build_docx_with_bomb_entry(uncompressed_mb: int = 200) -> bytes:
    base_bytes = _build_valid_docx_bytes(["Valid policy header line."])
    base_buf = io.BytesIO(base_bytes)
    out_buf = io.BytesIO()
    one_mb_zeros = b"\x00" * (1024 * 1024)
    with (
        zipfile.ZipFile(base_buf, "r") as src,
        zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst,
    ):
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        with dst.open("word/bomb.bin", "w") as handle:
            for _ in range(uncompressed_mb):
                handle.write(one_mb_zeros)
    return out_buf.getvalue()


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_01_docx_zip_bomb_rejected_before_python_docx_opens() -> None:
    """200 MB compressed DOCX bomb is rejected by ZIP pre-flight before docx.Document is called."""
    bomb_bytes = _build_docx_with_bomb_entry(200)
    assert len(bomb_bytes) < 1024 * 1024

    with (
        patch.object(docx, "Document", side_effect=AssertionError("docx.Document must not open")),
        pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: docx_max_uncompressed_mb"),
    ):
        LayeredPolicyParser().parse(
            bomb_bytes,
            file_name="zip_bomb.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )


def test_02_docx_zip_entry_count_ratio_encrypted_and_corrupt_guards() -> None:
    """Tests ZIP entry limit, 64 KB floor + ratio cap, encrypted flag, and corrupt archive."""
    base_bytes = _build_valid_docx_bytes(["Section 1: Policy text."])

    # 1. Entry count > limit
    many_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(base_bytes), "r") as src,
        zipfile.ZipFile(many_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        for i in range(10):
            dst.writestr(f"customXml/extra_item_{i}.xml", "<x/>")

    with pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: docx_max_entries"):
        LayeredPolicyParser(limits=ParseLimitsConfig(docx_max_entries=5)).parse(
            many_buf.getvalue(),
            file_name="many_entries.docx",
        )

    # 2. Compression ratio > limit on > 64 KB entry (while tiny < 64 KB entry is exempt)
    ratio_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(base_bytes), "r") as src,
        zipfile.ZipFile(ratio_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst,
    ):
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("word/tiny_pad.xml", b"A" * 8000)
        dst.writestr("word/big_pad.xml", b"A" * (200 * 1024))

    with pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: docx_max_ratio"):
        LayeredPolicyParser(limits=ParseLimitsConfig(docx_max_ratio=50)).parse(
            ratio_buf.getvalue(),
            file_name="high_ratio.docx",
        )

    # Tiny < 64 KB entry (~8 KB, >200:1 ratio) passes at the exact same docx_max_ratio=50
    tiny_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(base_bytes), "r") as src,
        zipfile.ZipFile(tiny_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst,
    ):
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("word/tiny_pad.xml", b"A" * 8000)

    parsed_tiny = LayeredPolicyParser(limits=ParseLimitsConfig(docx_max_ratio=50)).parse(
        tiny_buf.getvalue(),
        file_name="tiny_ratio.docx",
    )
    assert parsed_tiny.page_count == 1

    # 3. Encrypted ZIP entry flag bit 0x1 (set flag_bits in central directory header PK\x01\x02+8)
    raw_enc = bytearray(base_bytes)
    cd_idx = raw_enc.find(b"PK\x01\x02")
    assert cd_idx != -1
    flags_val = int.from_bytes(raw_enc[cd_idx + 8 : cd_idx + 10], "little") | 0x1
    raw_enc[cd_idx + 8 : cd_idx + 10] = flags_val.to_bytes(2, "little")

    with pytest.raises(PolicyParseError, match=r"PARSE_ENCRYPTED_ZIP"):
        LayeredPolicyParser().parse(bytes(raw_enc), file_name="encrypted.docx")

    # 4. Corrupt ZIP archive
    with pytest.raises(PolicyParseError, match=r"PARSE_CORRUPT_ZIP"):
        LayeredPolicyParser().parse(b"PK\x03\x04corrupt_not_a_zip", file_name="corrupt.docx")


def test_03_page_char_and_encrypted_pdf_limits_and_exact_boundary_success() -> None:
    """Enforces 300-page PDF cap, 2M-char TXT cap, password PDF rejection, and exact boundaries."""
    # 400-page PDF > default 300
    pdf_400 = _build_synthetic_pdf(
        [[f"Policy Page {i}: Standard entitlement rule."] for i in range(1, 401)]
    )
    with pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: max_pages"):
        LayeredPolicyParser().parse(pdf_400, file_name="400.pdf", mime_type="application/pdf")

    # 5,000,000-char TXT > default 2,000,000
    txt_5m = ("Clause 1.1: Employee annual leave policy statement.\n" * 100_000)[:5_000_000].encode(
        "utf-8"
    )
    with pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: max_extracted_chars"):
        LayeredPolicyParser().parse(txt_5m, file_name="5m.txt", mime_type="text/plain")

    # DOCX page break cap
    docx_4 = _build_valid_docx_bytes(
        ["Page one", "Page two", "Page three", "Page four"],
        page_breaks=True,
    )
    with pytest.raises(PolicyParseError, match=r"PARSE_LIMIT_EXCEEDED: max_pages"):
        LayeredPolicyParser(limits=ParseLimitsConfig(max_pages=3)).parse(
            docx_4,
            file_name="4pages.docx",
        )

    # Exact-at-limit DOCX (3 pages <= 3) succeeds
    docx_3 = _build_valid_docx_bytes(
        ["Page one text", "Page two text", "Page three text"],
        page_breaks=True,
    )
    parsed_docx_3 = LayeredPolicyParser(limits=ParseLimitsConfig(max_pages=3)).parse(
        docx_3,
        file_name="3pages.docx",
    )
    assert parsed_docx_3.page_count == 3

    # Exact-at-limit TXT char cap succeeds
    exact_txt = "A" * 120
    parsed_txt_exact = LayeredPolicyParser(
        limits=ParseLimitsConfig(max_pages=1, max_extracted_chars=120)
    ).parse(exact_txt.encode("utf-8"), file_name="exact.txt", mime_type="text/plain")
    assert parsed_txt_exact.page_count == 1

    # Exact-at-limit PDF succeeds
    pdf_3 = _build_synthetic_pdf([[f"Page {i} annual policy rule."] for i in range(1, 4)])
    parsed_pdf_3 = LayeredPolicyParser(limits=ParseLimitsConfig(max_pages=3)).parse(
        pdf_3,
        file_name="3pages.pdf",
        mime_type="application/pdf",
    )
    assert parsed_pdf_3.page_count == 3

    # Password-protected PDF raises PARSE_PDF_ENCRYPTED
    import pdfplumber

    with (
        patch.object(pdfplumber, "open", side_effect=PDFPasswordIncorrect("Incorrect password")),
        pytest.raises(PolicyParseError, match=r"PARSE_PDF_ENCRYPTED"),
    ):
        LayeredPolicyParser().parse(b"%PDF-1.4\n%%EOF", file_name="locked.pdf")


@pytest.mark.asyncio
async def test_04_subprocess_timeout_kills_worker_and_cleans_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sleeping worker is killed on timeout (`PARSE_TIMEOUT`), child PID exits, and temp file is removed."""
    monkeypatch.setattr(settings, "POLICY_PARSE_ISOLATION", "subprocess")
    monkeypatch.setattr(settings, "POLICY_PARSE_TIMEOUT_SECONDS", 1)

    pid_file = tmp_path / "worker.pid"
    created_temp_paths: list[str] = []
    orig_write = policy_parse_runner._write_temp_bytes

    def spy_write(content: bytes) -> str:
        p = orig_write(content)
        created_temp_paths.append(p)
        return p

    script = (
        "import pathlib, os, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(30)"
    )

    orig_exec = asyncio.create_subprocess_exec

    async def spawn_sleeper(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if "app.services.policy_parse_worker" in args:
            return await orig_exec(
                sys.executable,
                "-c",
                script,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        return await orig_exec(*args, **kwargs)

    with (
        patch.object(policy_parse_runner, "_write_temp_bytes", side_effect=spy_write),
        patch.object(asyncio, "create_subprocess_exec", side_effect=spawn_sleeper),
        pytest.raises(PolicyParseError, match=r"PARSE_TIMEOUT"),
    ):
        await policy_parse_runner.parse_policy_bytes_isolated(
            b"Sample policy text",
            file_name="sleep.txt",
            mime_type="text/plain",
        )

    assert len(created_temp_paths) == 1
    assert not Path(created_temp_paths[0]).exists()

    if pid_file.exists():
        worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
        await asyncio.sleep(0.2)
        assert not _is_pid_alive(worker_pid)


@pytest.mark.asyncio
async def test_05_subprocess_crash_stdout_cap_temp_cleanup_and_loop_responsiveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies crash mapping, stdout 64 MB cap, lossless JSON round-trip, and non-blocking event loop."""
    monkeypatch.setattr(settings, "POLICY_PARSE_ISOLATION", "subprocess")
    monkeypatch.setattr(settings, "POLICY_PARSE_TIMEOUT_SECONDS", 30)

    created_temp_paths: list[str] = []
    orig_write = policy_parse_runner._write_temp_bytes

    def spy_write(content: bytes) -> str:
        p = orig_write(content)
        created_temp_paths.append(p)
        return p

    # 1. Lossless JSON round-trip & event-loop responsiveness ticker during real subprocess parse
    pdf_bytes = _build_synthetic_pdf(
        [
            [
                "Acme Tech Solutions HR Policy",
                "1.1 Annual leave entitlement is 20 days per calendar year.",
            ],
            [
                "Acme Tech Solutions HR Policy",
                "2.1 Sick leave entitlement is 10 days with medical certificate.",
            ],
            [
                "Acme Tech Solutions HR Policy",
                "3.1 Employees must submit leave requests 3 days in advance.",
            ],
        ]
    )
    in_process_pdf = LayeredPolicyParser().parse(
        pdf_bytes,
        file_name="policy.pdf",
        mime_type="application/pdf",
    )

    ticks = 0
    stop_ticker = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop_ticker.is_set():
            ticks += 1
            await asyncio.sleep(0.02)

    ticker_task = asyncio.create_task(ticker())
    try:
        with patch.object(policy_parse_runner, "_write_temp_bytes", side_effect=spy_write):
            isolated_pdf = await policy_parse_runner.parse_policy_bytes_isolated(
                pdf_bytes,
                file_name="policy.pdf",
                mime_type="application/pdf",
            )
    finally:
        stop_ticker.set()
        await ticker_task

    assert ticks >= 2, "Asyncio event loop did not tick while subprocess parsed PDF"
    assert isolated_pdf == in_process_pdf
    assert (
        ParsedPolicyDocument.from_json_dict(json.loads(json.dumps(isolated_pdf.to_json_dict())))
        == in_process_pdf
    )
    assert len(created_temp_paths) == 1
    assert not Path(created_temp_paths[0]).exists()

    # Bilingual Urdu + English DOCX lossless JSON round-trip via real subprocess worker
    bilingual_docx = _build_valid_docx_bytes(
        [
            "Section 1: Leave Policy",
            "سالانہ چھٹی ۲۰ دن اور بیماری کی چھٹی ۱۰ دن ہے۔",
        ],
        page_breaks=True,
    )
    in_process_docx = LayeredPolicyParser().parse(
        bilingual_docx,
        file_name="bilingual.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    isolated_docx = await policy_parse_runner.parse_policy_bytes_isolated(
        bilingual_docx,
        file_name="bilingual.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    assert isolated_docx == in_process_docx

    orig_exec = asyncio.create_subprocess_exec

    # 2. Subprocess non-zero crash -> PARSE_WORKER_FAILED
    async def spawn_crasher(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if "app.services.policy_parse_worker" in args:
            return await orig_exec(
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('segfault simulation'); sys.exit(139)",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        return await orig_exec(*args, **kwargs)

    with (
        patch.object(asyncio, "create_subprocess_exec", side_effect=spawn_crasher),
        pytest.raises(PolicyParseError, match=r"PARSE_WORKER_FAILED: exit_code=139"),
    ):
        await policy_parse_runner.parse_policy_bytes_isolated(
            b"Sample policy text",
            file_name="crash.txt",
            mime_type="text/plain",
        )

    # 3. Worker stdout exceeding cap -> PARSE_WORKER_FAILED: worker_stdout_exceeded_64mb
    async def spawn_flooder(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if "app.services.policy_parse_worker" in args:
            return await orig_exec(
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'x' * 4096); sys.stdout.buffer.flush()",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        return await orig_exec(*args, **kwargs)

    with (
        patch.object(policy_parse_runner, "_MAX_STDOUT_BYTES", 1024),
        patch.object(policy_parse_runner, "_READ_CHUNK_BYTES", 512),
        patch.object(asyncio, "create_subprocess_exec", side_effect=spawn_flooder),
        pytest.raises(PolicyParseError, match=r"PARSE_WORKER_FAILED: worker_stdout_exceeded_64mb"),
    ):
        await policy_parse_runner.parse_policy_bytes_isolated(
            b"Sample policy text",
            file_name="flood.txt",
            mime_type="text/plain",
        )


def test_06_staging_and_production_reject_inline_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings validator fails closed if POLICY_PARSE_ISOLATION='inline' outside dev/test."""
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("POLICY_PARSE_ISOLATION", raising=False)
    base_kwargs = {
        "USE_FAKE_INTEGRATIONS": False,
        "DEBUG": False,
        "DEV_CLERK_ORG_FALLBACK": False,
        "AUTH_EMAIL_LINKING_ENABLED": False,
        "DATABASE_URL": "postgresql+asyncpg://agentic_hr_app:StrongAppPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
        "MIGRATION_DATABASE_URL": "postgresql+asyncpg://agentic_hr_migrator:StrongMigPass_9876543210_Secure@db.prod.local:5432/agentic_hr",
        "CLERK_ISSUER": "https://clerk.example.com",
        "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
        "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
        "SECRET_KEY": "prod-secret-key-at-least-32-bytes-long-verified",
        "FIELD_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        "RATE_LIMIT_FAIL_OPEN": False,
        "STORAGE_BACKEND": "s3",
        "STORAGE_BUCKET": "agentic-hr-prod-vault",
        "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms-key",
        "POLICY_PARSE_ISOLATION": "inline",
        "FRONTEND_BASE_URL": "https://app.example.com",
    }
    for env_name in ("staging", "production"):
        with pytest.raises(ValidationError, match=r"POLICY_PARSE_ISOLATION"):
            Settings(_env_file=None, ENVIRONMENT=env_name, **base_kwargs)
