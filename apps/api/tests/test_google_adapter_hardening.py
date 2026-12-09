"""
Sprint 2 Prompt 2.1: Google Adapter Hardening & Safety Regression Tests.
Covers:
- P1-06: HTTP 200 bodies containing `invalid_grant` never trip auth expiry; HTTP 401 and
         HTTP 400 JSON `invalid_grant` trip `ConnectorAuthExpiredError`; excerpts bounded <= 300 chars;
         DB-level proof that `connector_credentials` remains `connected` / `jobs_paused=False`.
- P2-20: Drive query literal escaping (`Karim's Traders`, `O\\'Brien`), ID & A1 range validation/encoding
         against traversal/query/fragment injection, and 4-hyphen non-UUID `DriveManagerService.download_file`.
- P2-22: Google 403 rate/quota reason mapping (`quota_exhausted`) and RFC 7231 `Retry-After` parsing.
- P3-17: Drive upload MIME normalization / header injection rejection and `list_files` pagination.
"""

import uuid
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.integrations.base import (
    CalendarEvent,
    CalendarEventUpdate,
    EmailMessage,
    GmailPermanentDeliveryError,
)
from app.integrations.google._http import (
    a1_range,
    classify_google_response,
    escape_drive_query_literal,
    parse_retry_after,
    quote_range_for_path,
)
from app.integrations.google.calendar_client import GoogleCalendarService
from app.integrations.google.drive_client import GoogleDriveService
from app.integrations.google.gmail_client import GoogleGmailService
from app.integrations.google.sheets_client import GoogleSheetsService
from app.models.connector import ConnectorCredential
from app.models.drive import DriveFileRecord
from app.models.tenant import set_tenant_context
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorInvalidArgumentError,
    ConnectorRateLimitError,
    ConnectorService,
    ConnectorServiceUnavailableError,
)
from app.services.drive_service import DriveManagerService
from tests.isolation_harness import MultiTenantTestContext

# ==============================================================================
# P1-06: HTTP 200 `invalid_grant` Content Isolation & Excerpt Bounding
# ==============================================================================


@pytest.mark.asyncio
async def test_p1_06_http_200_invalid_grant_never_trips_auth_across_all_adapters() -> None:
    """
    HTTP 200 responses containing `invalid_grant` in binary payloads, filenames,
    cell values, or calendar metadata must succeed without raising ConnectorAuthExpiredError.
    """

    # Drive: download, list, upload, ensure_tenant_folder
    def drive_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "upload/drive/v3/files" in url:
            return httpx.Response(
                200,
                json={
                    "id": "file_ig_upload",
                    "name": "invalid_grant_report.pdf",
                    "mimeType": "application/pdf",
                    "size": "42",
                },
            )
        if "/drive/v3/files/file_ig_1" in url:
            return httpx.Response(200, content=b"Policy memo discussing invalid_grant handling.")
        if req.method == "POST":
            return httpx.Response(200, json={"id": "fld_ig_new", "name": "invalid_grant"})
        return httpx.Response(
            200,
            json={
                "files": [
                    {
                        "id": "file_ig_1",
                        "name": "invalid_grant.pdf",
                        "mimeType": "application/pdf",
                        "size": "42",
                    }
                ]
            },
        )

    drive = GoogleDriveService(transport=httpx.MockTransport(drive_handler))
    assert (
        await drive.download_file("file_ig_1", access_token="tok")
        == b"Policy memo discussing invalid_grant handling."
    )
    listed = await drive.list_files(access_token="tok")
    assert len(listed) == 1 and listed[0].name == "invalid_grant.pdf"
    uploaded = await drive.upload_file(
        "invalid_grant_report.pdf", b"invalid_grant bytes", "application/pdf", access_token="tok"
    )
    assert uploaded.file_id == "file_ig_upload"
    assert await drive.ensure_tenant_folder("invalid_grant", access_token="tok") == "file_ig_1"

    # Sheets: read, append, update, create_or_find
    def sheets_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "drive/v3/files" in url:
            return httpx.Response(
                200, json={"files": [{"id": "sheet_ig_1", "name": "invalid_grant"}]}
            )
        if ":append" in url:
            return httpx.Response(
                200, json={"updates": {"updatedRows": 1}, "note": "invalid_grant"}
            )
        if req.method == "PUT":
            return httpx.Response(200, json={"updatedRows": 1, "note": "invalid_grant"})
        return httpx.Response(200, json={"values": [["EMP-1", "invalid_grant note"]]})

    sheets = GoogleSheetsService(transport=httpx.MockTransport(sheets_handler))
    assert (
        await sheets.create_or_find_spreadsheet("invalid_grant", access_token="tok") == "sheet_ig_1"
    )
    rows = await sheets.read_range("sheet_ig_1", "Employees!A1:B2", access_token="tok")
    assert rows == [["EMP-1", "invalid_grant note"]]
    app_res = await sheets.append_rows(
        "sheet_ig_1", "Employees!A1:B", [["EMP-2", "invalid_grant"]], access_token="tok"
    )
    assert app_res["note"] == "invalid_grant"
    upd_res = await sheets.update_rows(
        "sheet_ig_1", "Employees!A2:B2", [["EMP-2", "invalid_grant"]], access_token="tok"
    )
    assert upd_res["note"] == "invalid_grant"

    # Calendar: freebusy, create, update, cancel
    def cal_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "freeBusy" in url:
            return httpx.Response(
                200, json={"calendars": {"primary": {"busy": []}}, "note": "invalid_grant"}
            )
        if req.method == "DELETE":
            return httpx.Response(204, content=b"invalid_grant")
        return httpx.Response(
            200,
            json={"id": "evt_ig_1", "status": "confirmed", "description": "invalid_grant"},
        )

    cal = GoogleCalendarService(transport=httpx.MockTransport(cal_handler))
    t0 = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)
    fb = await cal.get_free_busy(["primary"], t0, t0 + timedelta(hours=1), access_token="tok")
    assert fb == {"primary": []}
    created = await cal.create_event(
        CalendarEvent(
            title="invalid_grant review", start_time=t0, end_time=t0 + timedelta(hours=1)
        ),
        access_token="tok",
    )
    assert created["event_id"] == "evt_ig_1"
    updated = await cal.update_event(
        "evt_ig_1", CalendarEventUpdate(title="invalid_grant updated"), access_token="tok"
    )
    assert updated["event_id"] == "evt_ig_1"
    assert await cal.cancel_event("evt_ig_1", access_token="tok") is True


@pytest.mark.asyncio
async def test_p1_06_auth_error_classification_and_excerpt_sanitization() -> None:
    """
    HTTP 401 and small JSON HTTP 400 with error=='invalid_grant' or error_description
    starting with 'invalid_grant' raise ConnectorAuthExpiredError.
    Plain-text 400/404/500 bodies containing 'invalid_grant' and Google dict errors do not.
    """
    # 401 always trips
    r401 = httpx.Response(401, json={"error": {"code": 401, "message": "Unauthenticated"}})
    with pytest.raises(ConnectorAuthExpiredError):
        classify_google_response(r401, service="Drive", action="test")

    # 400 structured OAuth invalid_grant trips
    r400_ig = httpx.Response(400, json={"error": "invalid_grant", "error_description": "Revoked"})
    with pytest.raises(ConnectorAuthExpiredError):
        classify_google_response(r400_ig, service="Drive", action="test")

    r400_desc = httpx.Response(
        400, json={"error": "unauthorized_client", "error_description": "invalid_grant: Expired"}
    )
    with pytest.raises(ConnectorAuthExpiredError):
        classify_google_response(r400_desc, service="Drive", action="test")

    # 400 Google REST dict error containing 'invalid_grant' in message must NOT AttributeError or trip auth
    r400_dict = httpx.Response(
        400, json={"error": {"code": 400, "message": "invalid_grant in user field"}}
    )
    with pytest.raises(ConnectorError) as exc_dict:
        classify_google_response(r400_dict, service="Drive", action="test")
    assert not isinstance(exc_dict.value, ConnectorAuthExpiredError)

    # 400 / 404 / 500 plain-text containing 'invalid_grant' must NOT trip auth
    with pytest.raises(ConnectorError) as exc_400_txt:
        classify_google_response(
            httpx.Response(400, text="bad input: invalid_grant"), service="Drive", action="test"
        )
    assert not isinstance(exc_400_txt.value, ConnectorAuthExpiredError)

    with pytest.raises(FileNotFoundError):
        classify_google_response(
            httpx.Response(404, text="missing invalid_grant"),
            service="Drive",
            action="test",
            not_found_exc=FileNotFoundError,
        )

    # Large binary/control-char error body must be stripped and bounded <= 300 excerpt chars
    noisy_body = ("A\x00\r\n\t" * 500).encode("utf-8")
    with pytest.raises(ConnectorServiceUnavailableError) as exc_500:
        classify_google_response(
            httpx.Response(500, content=noisy_body), service="Drive", action="download_file"
        )
    msg = str(exc_500.value)
    assert "\x00" not in msg and "\r" not in msg and "\n" not in msg
    assert len(msg) <= 380  # prefix + <=300 excerpt


@pytest.mark.asyncio
async def test_p1_06_db_level_drive_download_with_invalid_grant_keeps_credential_connected(
    isolation_context: MultiTenantTestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    DB-level P1-06 proof: with USE_FAKE_INTEGRATIONS=False and MockTransport-backed
    GoogleDriveService, downloading a file whose bytes contain `invalid_grant`
    leaves connector_credentials.status == 'connected' and jobs_paused == False.
    """
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)
    payload_bytes = b"%PDF-1.4\nNote: invalid_grant must not trip tenant circuit breaker\n"
    drive_file_id = f"drive_ig_{uuid.uuid4().hex[:10]}"

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        cred = await ConnectorService.store_credentials(
            session=session,
            tenant_id=t_id,
            provider="google",
            account_email=f"p106.{uuid.uuid4().hex[:6]}@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.p106_valid_token",
            refresh_token="1//p106_valid_refresh",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        record = DriveFileRecord(
            tenant_id=t_id,
            credential_id=cred.id,
            drive_file_id=drive_file_id,
            folder_id="fld_p106",
            name="policy_note.pdf",
            mime_type="application/pdf",
            size_bytes=len(payload_bytes),
        )
        session.add(record)
        await session.commit()
        cred_id = cred.id

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=payload_bytes))
    real_drive = GoogleDriveService(transport=transport)
    monkeypatch.setattr(settings, "USE_FAKE_INTEGRATIONS", False)
    monkeypatch.setattr(
        "app.services.drive_service.get_drive_service", lambda _tid=None: real_drive
    )

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        downloaded, rec = await DriveManagerService.download_file(
            session=session,
            tenant_id=t_id,
            file_id=drive_file_id,
            credential_id=cred_id,
            actor_id=actor_id,
        )
        await session.commit()
        assert downloaded == payload_bytes
        assert rec is not None and rec.drive_file_id == drive_file_id

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        fresh_cred = (
            await session.execute(
                select(ConnectorCredential).where(ConnectorCredential.id == cred_id)
            )
        ).scalar_one()
        assert fresh_cred.status == "connected"
        assert fresh_cred.jobs_paused is False


# ==============================================================================
# P2-22: 403 Rate/Quota Reason Mapping & Retry-After HTTP-Date Parsing
# ==============================================================================


@pytest.mark.asyncio
async def test_p2_22_403_reason_mapping_and_retry_after_parsing() -> None:
    """
    Verifies 403 rateLimitExceeded/userRateLimitExceeded/sharingRateLimitExceeded,
    quotaExceeded/dailyLimitExceeded (quota_exhausted=True), non-rate 403, and Retry-After parsing.
    """
    for reason in ("rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"):
        resp = httpx.Response(
            403,
            json={"error": {"code": 403, "errors": [{"reason": reason}]}},
            headers={"Retry-After": "12"},
        )
        with pytest.raises(ConnectorRateLimitError) as exc_rl:
            classify_google_response(resp, service="Drive", action="list_files")
        assert exc_rl.value.retry_after == 12
        assert exc_rl.value.quota_exhausted is False

    for reason in ("quotaExceeded", "dailyLimitExceeded"):
        resp = httpx.Response(
            403,
            json={"error": {"code": 403, "errors": [{"reason": reason}]}},
            headers={"Retry-After": "45"},
        )
        with pytest.raises(ConnectorRateLimitError) as exc_q:
            classify_google_response(resp, service="Sheets", action="append_rows")
        assert exc_q.value.retry_after == 45
        assert exc_q.value.quota_exhausted is True

    # Non-rate 403 -> GmailPermanentDeliveryError for Gmail, ConnectorError for others
    non_rate_403 = httpx.Response(
        403, json={"error": {"code": 403, "errors": [{"reason": "insufficientPermissions"}]}}
    )
    with pytest.raises(GmailPermanentDeliveryError):
        classify_google_response(
            non_rate_403,
            service="Gmail",
            action="send_email",
            permanent_exc=GmailPermanentDeliveryError,
        )
    with pytest.raises(ConnectorError) as exc_perm:
        classify_google_response(non_rate_403, service="Drive", action="download_file")
    assert not isinstance(exc_perm.value, ConnectorRateLimitError)

    # Retry-After parsing matrix
    assert parse_retry_after("120") == 120
    assert parse_retry_after("999999") == 3600
    assert parse_retry_after("-5") == 1
    assert parse_retry_after("not-a-date-or-int") == 1
    assert parse_retry_after(None) == 1

    past_http_date = format_datetime(datetime.now(UTC) - timedelta(minutes=5), usegmt=True)
    assert parse_retry_after(past_http_date) == 1

    future_http_date = format_datetime(datetime.now(UTC) + timedelta(seconds=75), usegmt=True)
    parsed_future = parse_retry_after(future_http_date)
    assert 70 <= parsed_future <= 80

    # End-to-end Gmail 429 with HTTP-date Retry-After never crashes int()
    gmail = GoogleGmailService(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                429, text="rate limit", headers={"Retry-After": future_http_date}
            )
        )
    )
    with pytest.raises(ConnectorRateLimitError) as exc_gmail_429:
        await gmail.send_email(
            EmailMessage(
                to_email="candidate1@globex-corp.example",
                subject="Interview",
                body_text="Hello",
            ),
            access_token="tok",
        )
    assert 70 <= exc_gmail_429.value.retry_after <= 80


# ==============================================================================
# P2-20 & P3-17: Query Escaping, Path/Range Validation, MIME Normalization, Pagination
# ==============================================================================


@pytest.mark.asyncio
async def test_p2_20_drive_query_escaping_and_path_validation() -> None:
    """
    Verifies Drive query literal escaping for apostrophes/backslashes and strict
    path/query/fragment rejection across Drive, Sheets, Calendar, and DriveManagerService.
    """
    assert escape_drive_query_literal("Karim's Traders") == "Karim\\'s Traders"
    assert escape_drive_query_literal("O\\'Brien") == "O\\\\\\'Brien"

    captured_queries: list[str] = []

    def drive_handler(req: httpx.Request) -> httpx.Response:
        if "q" in req.url.params:
            captured_queries.append(req.url.params["q"])
        return httpx.Response(200, json={"files": [{"id": "fld_karim", "name": "Karim's Traders"}]})

    drive = GoogleDriveService(transport=httpx.MockTransport(drive_handler))
    fid = await drive.ensure_tenant_folder("Karim's Traders", access_token="tok")
    assert fid == "fld_karim"
    assert "name = 'Karim\\'s Traders'" in captured_queries[0]

    # Traversal / query / fragment payloads rejected before any HTTP call
    bad_ids = ["../etc/passwd", "abc?alt=json", "abc#frag", "abc/def", ""]
    for bad in bad_ids:
        with pytest.raises(ConnectorInvalidArgumentError):
            await drive.download_file(bad, access_token="tok")

    sheets = GoogleSheetsService(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    )
    for bad in bad_ids:
        with pytest.raises(ConnectorInvalidArgumentError):
            await sheets.read_range(bad, "Employees!A1:F", access_token="tok")

    for bad_range in ["../secret", "Employees!A1:F?fields=x", "Employees!A1:F#frag", "Employees/x"]:
        with pytest.raises(ConnectorInvalidArgumentError):
            await sheets.read_range("sheet_123", bad_range, access_token="tok")

    # A1 range quoting & URL encoding
    assert a1_range("Karim's Tab", "a1:f") == "'Karim''s Tab'!A1:F"
    assert quote_range_for_path(a1_range("Karim's Tab", "A1:F")) == "%27Karim%27%27s%20Tab%27!A1:F"

    captured_urls: list[str] = []

    def sheets_url_capture(req: httpx.Request) -> httpx.Response:
        captured_urls.append(str(req.url))
        return httpx.Response(200, json={"values": [["EMP-1", "Karim"]]})

    sheets_cap = GoogleSheetsService(transport=httpx.MockTransport(sheets_url_capture))
    await sheets_cap.read_range("sheet_123", a1_range("Karim's Tab", "A1:F"), access_token="tok")
    assert captured_urls[0].endswith("/spreadsheets/sheet_123/values/%27Karim%27%27s%20Tab%27!A1:F")

    # Calendar ID and event ID validation + URL path encoding
    cal_urls: list[str] = []

    def cal_handler(req: httpx.Request) -> httpx.Response:
        cal_urls.append(str(req.url))
        return httpx.Response(200, json={"id": "evt_1", "status": "confirmed"})

    cal = GoogleCalendarService(transport=httpx.MockTransport(cal_handler))
    t0 = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)
    await cal.create_event(
        CalendarEvent(
            title="Meet",
            start_time=t0,
            end_time=t0 + timedelta(hours=1),
            calendar_id="team+hr@acme-tech.example",
        ),
        access_token="tok",
    )
    assert "/calendars/team%2Bhr%40acme-tech.example/events" in cal_urls[0]

    for bad_cal in ["../other", "cal?x=1", "cal#frag", "cal/sub", "bad..id@acme.example"]:
        with pytest.raises(ConnectorInvalidArgumentError):
            await cal.create_event(
                CalendarEvent(
                    title="Meet",
                    start_time=t0,
                    end_time=t0 + timedelta(hours=1),
                    calendar_id=bad_cal,
                ),
                access_token="tok",
            )
        with pytest.raises(ConnectorInvalidArgumentError):
            await cal.get_free_busy([bad_cal], t0, t0 + timedelta(hours=1), access_token="tok")

    for bad_evt in bad_ids:
        with pytest.raises(ConnectorInvalidArgumentError):
            await cal.cancel_event(bad_evt, access_token="tok")
        with pytest.raises(ConnectorInvalidArgumentError):
            await cal.update_event(bad_evt, CalendarEventUpdate(title="x"), access_token="tok")


@pytest.mark.asyncio
async def test_p2_20_drive_service_non_uuid_four_hyphen_id_returns_not_found(
    isolation_context: MultiTenantTestContext,
) -> None:
    """
    DriveManagerService.download_file must safely fall back to drive_file_id lookup
    when passed a malformed 4-hyphen non-UUID string (never crashing with ValueError/500).
    """
    ctx = isolation_context
    t_id = uuid.UUID(ctx.company_a.tenant_id)
    actor_id = uuid.UUID(ctx.company_a.owner.user_id)

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        await ConnectorService.store_credentials(
            session=session,
            tenant_id=t_id,
            provider="google",
            account_email=f"fourhyphen.{uuid.uuid4().hex[:6]}@acme-tech.example",
            scopes=["gmail.send", "drive.file", "calendar.events"],
            access_token="ya29.valid",
            refresh_token="1//valid",
            token_expiry=datetime.now(UTC) + timedelta(hours=2),
            actor_id=actor_id,
        )
        await session.commit()

    async with AsyncSessionLocal() as session:
        await set_tenant_context(session, t_id, actor_id)
        with pytest.raises(FileNotFoundError):
            await DriveManagerService.download_file(
                session=session,
                tenant_id=t_id,
                file_id="not-a-valid-uuid-string",
                actor_id=actor_id,
            )


@pytest.mark.asyncio
async def test_p3_17_drive_upload_mime_normalization_and_list_pagination() -> None:
    """
    Verifies Drive upload normalizes Content-Type to lowercase, rejects CR/LF/NUL in
    name/mime_type, and list_files follows nextPageToken across 3 pages capped at page_size.
    """
    captured_bodies: list[bytes] = []

    def upload_handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(req.content)
        return httpx.Response(
            200,
            json={
                "id": "file_norm_1",
                "name": "cv.pdf",
                "mimeType": "application/pdf",
                "size": "5",
            },
        )

    drive_up = GoogleDriveService(transport=httpx.MockTransport(upload_handler))
    uploaded = await drive_up.upload_file(
        name="cv.pdf",
        content=b"%PDF-",
        mime_type="  Application/PDF  ",
        access_token="tok",
    )
    assert uploaded.mime_type == "application/pdf"
    assert b"Content-Type: application/pdf\r\n\r\n" in captured_bodies[0]

    with pytest.raises(ConnectorInvalidArgumentError):
        await drive_up.upload_file(
            "bad\r\nname.pdf", b"%PDF", "application/pdf", access_token="tok"
        )
    with pytest.raises(ConnectorInvalidArgumentError):
        await drive_up.upload_file(
            "ok.pdf", b"%PDF", "application/pdf\r\nX-Inject: 1", access_token="tok"
        )

    # 3-page pagination capped at page_size=5 (2 + 2 + 2 available -> returns 5)
    page_calls: list[dict[str, str]] = []

    def list_handler(req: httpx.Request) -> httpx.Response:
        params = dict(req.url.params)
        page_calls.append(params)
        assert "nextPageToken" in params["fields"]
        token = params.get("pageToken")
        if token is None:
            return httpx.Response(
                200,
                json={
                    "nextPageToken": "p2",
                    "files": [
                        {"id": "f1", "name": "1.pdf", "mimeType": "application/pdf"},
                        {"id": "f2", "name": "2.pdf", "mimeType": "application/pdf"},
                    ],
                },
            )
        if token == "p2":
            return httpx.Response(
                200,
                json={
                    "nextPageToken": "p3",
                    "files": [
                        {"id": "f3", "name": "3.pdf", "mimeType": "application/pdf"},
                        {"id": "f4", "name": "4.pdf", "mimeType": "application/pdf"},
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "files": [
                    {"id": "f5", "name": "5.pdf", "mimeType": "application/pdf"},
                    {"id": "f6", "name": "6.pdf", "mimeType": "application/pdf"},
                ]
            },
        )

    drive_ls = GoogleDriveService(transport=httpx.MockTransport(list_handler))
    files = await drive_ls.list_files(page_size=5, access_token="tok")
    assert len(page_calls) == 3
    assert [f.file_id for f in files] == ["f1", "f2", "f3", "f4", "f5"]
