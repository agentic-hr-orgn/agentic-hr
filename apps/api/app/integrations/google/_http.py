"""
Shared Google Workspace HTTP response classification, Retry-After parsing,
and URL path / Drive query / Sheets A1 range encoding helpers (P1-06, P2-20, P2-22).
"""

import json
import math
import re
import urllib.parse
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.core.timezones import validate_iana_timezone as _core_validate_iana_timezone
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorInvalidArgumentError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
    ConnectorTimeoutError,
)

MAX_ERROR_JSON_BYTES = 65_536
MAX_RETRY_AFTER_SECONDS = 3600

_CONTROL_CHAR_EXCERPT_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_WHITESPACE_COLLAPSE_RE = re.compile(r"\s+")

_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9._%+@-]{1,254}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,1024}$")
_A1_CELL_REF_RE = re.compile(
    r"^[A-Za-z]{1,3}(?:[1-9][0-9]{0,6}(?::[A-Za-z]{1,3}(?:[1-9][0-9]{0,6})?)?|:[A-Za-z]{1,3})$"
)

_TRANSIENT_RATE_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "sharingRateLimitExceeded",
    }
)
_QUOTA_EXHAUSTED_REASONS = frozenset(
    {
        "dailyLimitExceeded",
        "quotaExceeded",
    }
)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def sanitize_error_excerpt(resp: httpx.Response, *, max_chars: int = 300) -> str:
    """
    Produces a bounded, control-character-free excerpt of an error response body.
    Never reads or logs large binary file contents.
    """
    raw_bytes = resp.content[:2048]
    if not raw_bytes:
        return ""
    decoded = raw_bytes.decode("utf-8", errors="replace")
    cleaned = _CONTROL_CHAR_EXCERPT_RE.sub(" ", decoded)
    cleaned = _WHITESPACE_COLLAPSE_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - 3]}..."


def parse_retry_after(header: str | None) -> int:
    """
    Parses an HTTP Retry-After header (integer delta-seconds or RFC 7231 HTTP-date).
    Clamps result to [1, 3600] and falls back to 1 on missing, past, negative, or invalid input.
    """
    if header is None or not isinstance(header, str):
        return 1
    raw = header.strip()
    if not raw:
        return 1

    try:
        seconds = int(raw)
        return max(1, min(MAX_RETRY_AFTER_SECONDS, seconds))
    except ValueError:
        pass

    try:
        target_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return 1

    if target_dt is None:
        return 1

    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=UTC)
    else:
        target_dt = target_dt.astimezone(UTC)

    delta_seconds = math.ceil((target_dt - datetime.now(UTC)).total_seconds())
    if delta_seconds <= 0:
        return 1
    return max(1, min(MAX_RETRY_AFTER_SECONDS, delta_seconds))


def _try_parse_small_json_dict(resp: httpx.Response) -> dict[str, object] | None:
    if len(resp.content) > MAX_ERROR_JSON_BYTES or not resp.content:
        return None
    try:
        parsed = json.loads(resp.content)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_403_reasons(error_obj: dict[str, object]) -> set[str]:
    reasons: set[str] = set()
    errors_list = error_obj.get("errors")
    if isinstance(errors_list, list):
        for entry in errors_list:
            if isinstance(entry, dict):
                reason = entry.get("reason")
                if isinstance(reason, str) and reason.strip():
                    reasons.add(reason.strip())
    return reasons


def classify_google_response(
    resp: httpx.Response,
    *,
    service: str,
    action: str,
    not_found_exc: type[Exception] | None = None,
    permanent_exc: type[Exception] | None = None,
) -> None:
    """
    Classifies a Google API httpx.Response deterministically by HTTP status code and
    structured JSON error payload.

    Invariants:
    - 2xx responses return immediately without reading resp.text or resp.content.
    - 401 always raises ConnectorAuthExpiredError.
    - 400 raises ConnectorAuthExpiredError ONLY when small JSON has error=='invalid_grant'
      or error_description starting with 'invalid_grant'.
    - 429 and 403 rate/quota errors raise ConnectorRateLimitError with parsed Retry-After.
    - 5xx raises ConnectorServiceUnavailableError.
    """
    status_code = resp.status_code
    if 200 <= status_code < 300:
        return

    excerpt = sanitize_error_excerpt(resp)
    detail_suffix = f" -- {excerpt}" if excerpt else ""

    if status_code == 401:
        raise ConnectorAuthExpiredError(
            f"Google {service} API 401 Unauthorized during {action}{detail_suffix}"
        )

    if status_code == 400:
        data = _try_parse_small_json_dict(resp)
        if data is not None:
            err_val = data.get("error")
            desc_val = data.get("error_description")
            is_invalid_grant_err = (
                isinstance(err_val, str) and err_val.strip().lower() == "invalid_grant"
            )
            is_invalid_grant_desc = isinstance(
                desc_val, str
            ) and desc_val.strip().lower().startswith("invalid_grant")
            if is_invalid_grant_err or is_invalid_grant_desc:
                raise ConnectorAuthExpiredError(
                    f"Google {service} API 400 invalid_grant during {action}{detail_suffix}"
                )

    if status_code == 429:
        retry_after = parse_retry_after(resp.headers.get("Retry-After"))
        raise ConnectorRateLimitError(
            f"Google {service} API 429 Rate Limited during {action}{detail_suffix}",
            retry_after=retry_after,
            quota_exhausted=False,
        )

    if status_code == 403:
        data = _try_parse_small_json_dict(resp)
        if data is not None and isinstance(data.get("error"), dict):
            err_obj = data["error"]
            reasons = _extract_403_reasons(err_obj)
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if reasons & _QUOTA_EXHAUSTED_REASONS:
                raise ConnectorRateLimitError(
                    f"Google {service} API 403 Quota Exhausted during {action}{detail_suffix}",
                    retry_after=retry_after,
                    quota_exhausted=True,
                )
            if reasons & _TRANSIENT_RATE_REASONS:
                raise ConnectorRateLimitError(
                    f"Google {service} API 403 Rate Limited during {action}{detail_suffix}",
                    retry_after=retry_after,
                    quota_exhausted=False,
                )
            err_status = err_obj.get("status")
            if isinstance(err_status, str) and err_status.strip().upper() == "RESOURCE_EXHAUSTED":
                raise ConnectorRateLimitError(
                    f"Google {service} API 403 Rate Limited during {action}{detail_suffix}",
                    retry_after=retry_after,
                    quota_exhausted=False,
                )

        exc_cls = permanent_exc or ConnectorError
        raise exc_cls(f"Google {service} API 403 Forbidden during {action}{detail_suffix}")

    if 500 <= status_code < 600:
        raise ConnectorServiceUnavailableError(
            f"Google {service} API {status_code} Service Unavailable during {action}{detail_suffix}",
            request_sent=True,
        )

    if status_code == 404:
        exc_cls = not_found_exc or permanent_exc or ConnectorError
        raise exc_cls(f"Google {service} API 404 Not Found during {action}{detail_suffix}")

    exc_cls = permanent_exc or ConnectorError
    raise exc_cls(f"Google {service} API error ({status_code}) during {action}{detail_suffix}")


def escape_drive_query_literal(value: str, *, field_name: str = "query_literal") -> str:
    """
    Escapes a string literal for Google Drive `q` expressions (`name = '...'`).
    Rejects control characters and escapes backslashes before single quotes.
    """
    if not isinstance(value, str):
        raise ConnectorInvalidArgumentError(f"Invalid {field_name} -- expected string.")
    if not value or _has_control_chars(value):
        raise ConnectorInvalidArgumentError(
            f"Invalid {field_name} -- empty values and control characters are forbidden."
        )
    return value.replace("\\", "\\\\").replace("'", "\\'")


def validate_drive_id(value: str, *, field_name: str = "file_id") -> str:
    """Validates a Google Drive file or folder ID against strict safe character bounds."""
    if not isinstance(value, str) or not _DRIVE_ID_RE.fullmatch(value):
        raise ConnectorInvalidArgumentError(
            f"Invalid {field_name} -- must be 1..128 characters matching [A-Za-z0-9_-]."
        )
    return value


def validate_spreadsheet_id(value: str) -> str:
    """Validates a Google Spreadsheet ID against strict safe character bounds."""
    if not isinstance(value, str) or not _SPREADSHEET_ID_RE.fullmatch(value):
        raise ConnectorInvalidArgumentError(
            "Invalid spreadsheet_id -- must be 1..128 characters matching [A-Za-z0-9_-]."
        )
    return value


def validate_calendar_id(value: str) -> str:
    """Validates a Google Calendar ID (`primary` or email-like identifier without path traversal)."""
    if not isinstance(value, str) or not value:
        raise ConnectorInvalidArgumentError("Invalid calendar_id -- must be a non-empty string.")
    if value == "primary":
        return value
    if (
        value in (".", "..")
        or ".." in value
        or value.startswith(".")
        or value.endswith(".")
        or not _CALENDAR_ID_RE.fullmatch(value)
    ):
        raise ConnectorInvalidArgumentError(
            "Invalid calendar_id -- must be 'primary' or a valid calendar identifier."
        )
    return value


def validate_event_id(value: str) -> str:
    """Validates a Google Calendar event ID against strict safe character bounds."""
    if not isinstance(value, str) or not _EVENT_ID_RE.fullmatch(value):
        raise ConnectorInvalidArgumentError(
            "Invalid event_id -- must be 1..1024 characters matching [A-Za-z0-9_-]."
        )
    return value


def quote_path_segment(value: str) -> str:
    """URL-encodes a single URL path segment after rejecting traversal and control chars."""
    if not isinstance(value, str) or not value or value in (".", "..") or _has_control_chars(value):
        raise ConnectorInvalidArgumentError("Invalid path segment -- traversal or control chars.")
    return urllib.parse.quote(value, safe="")


def a1_range(sheet_name: str, cells: str) -> str:
    """
    Constructs a properly single-quoted Sheets A1 notation range, doubling embedded
    apostrophes in the tab name (e.g. `Karim's Tab` -> `'Karim''s Tab'!A1:F`).
    """
    if not isinstance(sheet_name, str) or not sheet_name.strip():
        raise ConnectorInvalidArgumentError("Invalid sheet_name -- must be a non-empty string.")
    if len(sheet_name) > 100 or _has_control_chars(sheet_name):
        raise ConnectorInvalidArgumentError(
            "Invalid sheet_name -- must be <= 100 chars with no control characters."
        )
    if not isinstance(cells, str) or not _A1_CELL_REF_RE.fullmatch(cells.strip()):
        raise ConnectorInvalidArgumentError(
            "Invalid cells -- expected A1 notation (e.g. 'A1:F' or 'A1:F10')."
        )
    escaped_tab = sheet_name.replace("'", "''")
    return f"'{escaped_tab}'!{cells.strip().upper()}"


def quote_range_for_path(range_name: str) -> str:
    """
    Validates and URL-encodes a Sheets A1 range for safe interpolation into
    `/v4/spreadsheets/{id}/values/{range}` URL paths.
    """
    if not isinstance(range_name, str):
        raise ConnectorInvalidArgumentError("Invalid range_name -- expected string.")
    if _has_control_chars(range_name):
        raise ConnectorInvalidArgumentError(
            "Invalid range_name -- control characters are forbidden."
        )
    cleaned = range_name.strip()
    if not cleaned:
        raise ConnectorInvalidArgumentError("Invalid range_name -- must be non-empty.")
    if ".." in cleaned or "?" in cleaned or "#" in cleaned or "\\" in cleaned:
        raise ConnectorInvalidArgumentError(
            "Invalid range_name -- traversal, query, fragment, and backslash chars are forbidden."
        )

    if "!" in cleaned:
        sheet_part, cell_part = cleaned.rsplit("!", 1)
        if not sheet_part or not cell_part:
            raise ConnectorInvalidArgumentError(
                "Invalid range_name -- both tab and cell range are required around '!'."
            )
        if not _A1_CELL_REF_RE.fullmatch(cell_part):
            raise ConnectorInvalidArgumentError(
                "Invalid range_name -- malformed A1 cell range after '!'."
            )
        _validate_sheet_part(sheet_part)
    else:
        if not _A1_CELL_REF_RE.fullmatch(cleaned):
            _validate_sheet_part(cleaned)

    return urllib.parse.quote(cleaned, safe="!:")


def _validate_sheet_part(sheet_part: str) -> None:
    if sheet_part.startswith("'") or sheet_part.endswith("'"):
        if not (len(sheet_part) >= 3 and sheet_part.startswith("'") and sheet_part.endswith("'")):
            raise ConnectorInvalidArgumentError(
                "Invalid range_name -- unbalanced single quotes in sheet name."
            )
        inner = sheet_part[1:-1]
        if "'" in inner.replace("''", ""):
            raise ConnectorInvalidArgumentError(
                "Invalid range_name -- unescaped apostrophe in quoted sheet name."
            )
    elif "/" in sheet_part:
        raise ConnectorInvalidArgumentError(
            "Invalid range_name -- unquoted '/' is forbidden in sheet range."
        )


def _sanitize_exc_detail(exc: Exception) -> str:
    cleaned = _CONTROL_CHAR_EXCERPT_RE.sub(" ", str(exc))
    cleaned = _WHITESPACE_COLLAPSE_RE.sub(" ", cleaned).strip()
    return cleaned[:240]


async def execute_google_http(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    action: str,
    **kwargs: Any,
) -> httpx.Response:
    """
    Executes a single HTTPX request and maps transport/timeout errors into
    explicit pre-send (`request_sent=False`) vs post-send (`request_sent=True`) exceptions.
    """
    try:
        return await client.request(method, url, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        detail = _sanitize_exc_detail(exc)
        raise ConnectorServiceUnavailableError(
            f"Google {service} API pre-send transport error during {action} -- {detail}",
            request_sent=False,
        ) from exc
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError) as exc:
        detail = _sanitize_exc_detail(exc)
        raise ConnectorTimeoutError(
            f"Google {service} API timeout/protocol error during {action} -- {detail}",
            request_sent=True,
        ) from exc
    except httpx.RequestError as exc:
        detail = _sanitize_exc_detail(exc)
        raise ConnectorTimeoutError(
            f"Google {service} API transport error during {action} -- {detail}",
            request_sent=True,
        ) from exc


def validate_iana_timezone(value: str) -> str:
    """Validates an IANA timezone name via zoneinfo.ZoneInfo."""
    try:
        return _core_validate_iana_timezone(value)
    except (TypeError, ValueError) as exc:
        raise ConnectorInvalidArgumentError(str(exc)) from exc
