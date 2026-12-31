"""
Stage 8 CV Upload Security Boundary, Magic-Byte Verifier, OOXML Zip-Bomb Guard
& Pluggable MalwareScanner Interface (ADR 019).

Invariants:
- Only PDF, DOCX, PNG, JPEG, and WEBP CV uploads are permitted.
- Hard ceilings: 10 MB per file, 500 files per batch.
- Binary magic bytes are verified independently of Content-Type or filename extension.
- Zero network calls are executed when `USE_FAKE_INTEGRATIONS=true`.
- `ClamAVScanner` fails closed in staging/production if unconfigured or unreachable.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import struct
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from app.core.config import settings
from app.services.storage_helper import DOCX_MIME, sanitize_filename

MAX_CV_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB per file
MAX_CV_BATCH_FILES = 500

CV_DOCX_MAX_ENTRIES = 2000
CV_DOCX_MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB
CV_DOCX_MAX_RATIO = 200
_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 1 * 1024 * 1024

ALLOWED_CV_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        DOCX_MIME,
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)

_EXT_TO_MIME: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": DOCX_MIME,
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_MIME_ALIASES: dict[str, str] = {
    "application/pdf": "application/pdf",
    "application/x-pdf": "application/pdf",
    DOCX_MIME: DOCX_MIME,
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/webp": "image/webp",
}

# Standard harmless EICAR antivirus test signature (split to keep intent obvious)
EICAR_TEST_SIGNATURE: bytes = (
    b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
)


class CVUploadValidationError(ValueError):
    """Structured rejection error raised during CV file validation."""

    def __init__(
        self,
        *,
        error_code: str,
        message: str,
        mime_type: str | None = None,
        size_bytes: int | None = None,
        sha256_hex: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.mime_type = mime_type
        self.size_bytes = size_bytes
        self.sha256_hex = sha256_hex


@dataclass(frozen=True)
class ValidatedCVFile:
    """Validated CV upload metadata with canonical SHA-256 content hash."""

    filename: str
    safe_filename: str
    mime_type: str
    size_bytes: int
    sha256_hex: str


def _detect_magic_mime(content: bytes) -> str | None:
    """Deterministically identifies supported CV MIME types from binary magic bytes."""
    if not content:
        return None
    head = content[:32].lstrip(b"\xef\xbb\xbf")
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"PK\x03\x04"):
        return DOCX_MIME
    return None


def inspect_cv_docx_zip_archive(
    content: bytes,
    *,
    max_entries: int = CV_DOCX_MAX_ENTRIES,
    max_uncompressed_bytes: int = CV_DOCX_MAX_UNCOMPRESSED_BYTES,
    max_ratio: int = CV_DOCX_MAX_RATIO,
) -> None:
    """
    Validates OOXML DOCX archive structure and rejects encrypted entries,
    excessive entry counts, excessive uncompressed sizes, and zip bombs.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except Exception as exc:
        raise CVUploadValidationError(
            error_code="CORRUPTED_ARCHIVE",
            message="Uploaded DOCX archive is corrupted or unreadable.",
            mime_type=DOCX_MIME,
            size_bytes=len(content),
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise CVUploadValidationError(
                error_code="ZIP_BOMB_DETECTED",
                message=f"DOCX archive exceeds maximum allowed entry count ({max_entries}).",
                mime_type=DOCX_MIME,
                size_bytes=len(content),
            )

        names: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            if info.flag_bits & 0x1:
                raise CVUploadValidationError(
                    error_code="CORRUPTED_ARCHIVE",
                    message="Encrypted ZIP entries are not permitted inside DOCX uploads.",
                    mime_type=DOCX_MIME,
                    size_bytes=len(content),
                )
            names.add(info.filename)
            entry_size = max(0, int(info.file_size))
            total_uncompressed += entry_size
            if total_uncompressed > max_uncompressed_bytes:
                raise CVUploadValidationError(
                    error_code="ZIP_BOMB_DETECTED",
                    message="DOCX uncompressed size exceeds safety ceiling.",
                    mime_type=DOCX_MIME,
                    size_bytes=len(content),
                )
            if entry_size > _ZIP_RATIO_MIN_UNCOMPRESSED_BYTES:
                ratio = float(entry_size) / float(max(1, int(info.compress_size)))
                if ratio > float(max_ratio):
                    raise CVUploadValidationError(
                        error_code="ZIP_BOMB_DETECTED",
                        message="DOCX compression ratio exceeds zip-bomb safety ceiling.",
                        mime_type=DOCX_MIME,
                        size_bytes=len(content),
                    )

        if "[Content_Types].xml" not in names or not any(n.startswith("word/") for n in names):
            raise CVUploadValidationError(
                error_code="INVALID_MAGIC_BYTES",
                message="Archive is missing required DOCX OOXML structure ('[Content_Types].xml' and 'word/*').",
                mime_type=DOCX_MIME,
                size_bytes=len(content),
            )


def _resolve_expected_mime(filename: str, declared_mime: str | None) -> str | None:
    ext = Path(str(filename or "")).suffix.lower()
    ext_mime = _EXT_TO_MIME.get(ext)
    norm_declared: str | None = None
    if declared_mime:
        base_declared = declared_mime.split(";")[0].strip().lower()
        if base_declared and base_declared not in (
            "application/octet-stream",
            "binary/octet-stream",
        ):
            norm_declared = _MIME_ALIASES.get(base_declared)
            if norm_declared is None:
                return None

    if ext and ext_mime is None:
        return None
    if ext_mime and norm_declared and ext_mime != norm_declared:
        return None
    return ext_mime or norm_declared


def validate_cv_upload_bytes(
    content: bytes,
    filename: str,
    declared_mime: str | None,
    *,
    max_size_bytes: int = MAX_CV_FILE_SIZE_BYTES,
) -> ValidatedCVFile:
    """
    Validates uploaded CV bytes independent of Content-Type/extension:
    - Rejects empty files and files > 10 MB.
    - Rejects unsupported extensions or declared MIME types.
    - Verifies binary magic bytes (PDF, DOCX + zip-bomb guard, PNG, JPEG, WEBP).
    - Computes canonical SHA-256 hex digest.
    """
    display_name = Path(str(filename or "cv")).name.replace("\x00", "").strip() or "cv"
    size_bytes = len(content)
    if size_bytes == 0:
        raise CVUploadValidationError(
            error_code="EMPTY_FILE",
            message="Uploaded CV file is empty.",
            size_bytes=0,
        )

    sha256_hex = hashlib.sha256(content).hexdigest()
    if size_bytes > max_size_bytes:
        raise CVUploadValidationError(
            error_code="FILE_TOO_LARGE",
            message=f"Uploaded CV exceeds maximum allowed size of {max_size_bytes} bytes (10 MB).",
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
        )

    expected_mime = _resolve_expected_mime(display_name, declared_mime)
    if expected_mime is None or expected_mime not in ALLOWED_CV_MIME_TYPES:
        raise CVUploadValidationError(
            error_code="UNSUPPORTED_FILE_TYPE",
            message="Only PDF, DOCX, PNG, JPEG, and WEBP CV files are accepted.",
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
        )

    detected_mime = _detect_magic_mime(content)
    if detected_mime is None or detected_mime != expected_mime:
        raise CVUploadValidationError(
            error_code="INVALID_MAGIC_BYTES",
            message=(
                f"File signature does not match declared/extension type '{expected_mime}'. "
                "Spoofed or malformed files are rejected."
            ),
            mime_type=expected_mime,
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
        )

    if detected_mime == DOCX_MIME:
        try:
            inspect_cv_docx_zip_archive(content)
        except CVUploadValidationError as exc:
            raise CVUploadValidationError(
                error_code=exc.error_code,
                message=exc.message,
                mime_type=DOCX_MIME,
                size_bytes=size_bytes,
                sha256_hex=sha256_hex,
            ) from exc

    return ValidatedCVFile(
        filename=display_name[:255],
        safe_filename=sanitize_filename(display_name),
        mime_type=detected_mime,
        size_bytes=size_bytes,
        sha256_hex=sha256_hex,
    )


class MalwareScanResult(BaseModel):
    """Result returned by a pluggable `MalwareScanner` implementation."""

    model_config = ConfigDict(extra="forbid")

    clean: bool
    scanner: str
    threat_name: str | None = None
    detail: str | None = None


class MalwareScanner(ABC):
    """Abstract malware-scanning boundary executed prior to CV storage/parsing."""

    @abstractmethod
    async def scan(self, content: bytes, *, filename: str) -> MalwareScanResult:
        """Scans raw artifact bytes and returns a structured clean/infected verdict."""


class FakeMalwareScanner(MalwareScanner):
    """
    Deterministic offline scanner used in `USE_FAKE_INTEGRATIONS=true` or dev/test.
    Detects the standard harmless EICAR test signature without network calls.
    """

    async def scan(self, content: bytes, *, filename: str) -> MalwareScanResult:
        if EICAR_TEST_SIGNATURE in content:
            return MalwareScanResult(
                clean=False,
                scanner="fake",
                threat_name="EICAR-Test-Signature",
                detail=f"Detected harmless EICAR test string in '{sanitize_filename(filename)}'.",
            )
        return MalwareScanResult(clean=True, scanner="fake")


class ClamAVScanner(MalwareScanner):
    """
    ClamAV `clamd` TCP `zINSTREAM` adapter.
    Fails closed when unconfigured or unreachable outside fake mode, and never
    performs network calls when `settings.USE_FAKE_INTEGRATIONS=true`.
    """

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int = 3310,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._host = (host or "").strip() or None
        self._port = int(port)
        self._timeout_seconds = float(timeout_seconds)

    async def scan(self, content: bytes, *, filename: str) -> MalwareScanResult:
        if settings.USE_FAKE_INTEGRATIONS:
            return await FakeMalwareScanner().scan(content, filename=filename)

        if not self._host:
            return MalwareScanResult(
                clean=False,
                scanner="clamav",
                threat_name="SCANNER_UNAVAILABLE",
                detail="ClamAV host is not configured; failing closed.",
            )

        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port),
                timeout=self._timeout_seconds,
            )
            writer.write(b"zINSTREAM\x00")
            chunk_size = 64 * 1024
            for offset in range(0, len(content), chunk_size):
                chunk = content[offset : offset + chunk_size]
                writer.write(struct.pack("!I", len(chunk)))
                writer.write(chunk)
            writer.write(struct.pack("!I", 0))
            await asyncio.wait_for(writer.drain(), timeout=self._timeout_seconds)

            raw_reply = await asyncio.wait_for(reader.read(4096), timeout=self._timeout_seconds)
            reply = raw_reply.decode("utf-8", errors="replace").strip("\x00\r\n ")
            if reply.endswith("OK"):
                return MalwareScanResult(clean=True, scanner="clamav")
            if "FOUND" in reply:
                threat = (
                    reply.split("stream:", 1)[-1].replace("FOUND", "").strip() or "MalwareFound"
                )
                return MalwareScanResult(
                    clean=False,
                    scanner="clamav",
                    threat_name=threat[:120],
                    detail="ClamAV detected a threat signature in uploaded CV.",
                )
            return MalwareScanResult(
                clean=False,
                scanner="clamav",
                threat_name="SCANNER_ERROR",
                detail=f"Unexpected ClamAV response: {reply[:120]}",
            )
        except Exception as exc:
            return MalwareScanResult(
                clean=False,
                scanner="clamav",
                threat_name="SCANNER_UNAVAILABLE",
                detail=f"ClamAV scan failed closed ({type(exc).__name__}).",
            )
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except Exception as close_exc:
                    logging.getLogger("agentic_hr.services.cv_security").debug(
                        "ClamAV socket close failed (%s)", type(close_exc).__name__
                    )


def get_malware_scanner() -> MalwareScanner:
    """Returns the active configured `MalwareScanner` instance."""
    if settings.USE_FAKE_INTEGRATIONS or settings.MALWARE_SCANNER_BACKEND == "fake":
        return FakeMalwareScanner()
    return ClamAVScanner(
        host=settings.CLAMAV_HOST,
        port=settings.CLAMAV_PORT,
        timeout_seconds=settings.CLAMAV_TIMEOUT_SECONDS,
    )
