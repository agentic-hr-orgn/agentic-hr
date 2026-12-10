"""
Real Google Sheets Service Client for Agentic HR Core.
Complies with ADR 005 (Postgres is truth, Sheets is synced view) and ADR 006 (drive.file scope).
Communicates asynchronously via HTTPX with Google Sheets v4 and Drive v3 APIs.
"""

import logging
from typing import Any

import httpx

from app.integrations.base import SheetsService
from app.integrations.google._http import (
    a1_range,
    classify_google_response,
    escape_drive_query_literal,
    execute_google_http,
    quote_path_segment,
    quote_range_for_path,
    validate_spreadsheet_id,
)
from app.integrations.sheet_safety import sanitize_rows, unsanitize_rows
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorInvalidArgumentError,
)

logger = logging.getLogger("agentic_hr.google_sheets")


def _col_index_to_letter(col_count: int) -> str:
    """Converts a 1-based column count (e.g. 7 -> 'G') to A1 column letters."""
    if col_count < 1:
        raise ConnectorInvalidArgumentError("Column count must be >= 1.")
    letters: list[str] = []
    n = col_count
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


class GoogleSheetsService(SheetsService):
    """
    Real Google Sheets client operating under the least-privilege drive.file scope.
    Handles token authentication, cell formatting, batch value updates, and 401 expiration.
    """

    DRIVE_API_URL = "https://www.googleapis.com/drive/v3/files"
    SHEETS_API_URL = "https://sheets.googleapis.com/v4/spreadsheets"

    def __init__(
        self,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.transport = transport

    async def get_employee_directory(
        self, spreadsheet_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Reads rows from the synced view and formats as a dictionary list."""
        if not spreadsheet_id:
            raise ValueError("spreadsheet_id is required for real Google Sheets operations.")
        raw_rows = await self.read_range(spreadsheet_id, "Employees!A2:F")
        records: list[dict[str, Any]] = []
        for r in raw_rows:
            if not r:
                continue
            records.append(
                {
                    "employee_id": r[0] if len(r) > 0 else "",
                    "name": r[1] if len(r) > 1 else "",
                    "email": r[2] if len(r) > 2 else "",
                    "department": r[3] if len(r) > 3 else "",
                    "role": r[4] if len(r) > 4 else "",
                    "status": r[5] if len(r) > 5 else "Active",
                }
            )
        return records

    async def create_or_find_spreadsheet(self, title: str, access_token: str | None = None) -> str:
        """
        Locates an existing spreadsheet matching title under drive.file,
        or creates a new 3-tab spreadsheet ('Employees', 'Leave Tracker', 'Attendance').
        """
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        headers = {"Authorization": f"Bearer {access_token}"}

        # 1. Search in Drive
        escaped_title = escape_drive_query_literal(title, field_name="title")
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            query = (
                f"name = '{escaped_title}' and "
                "mimeType = 'application/vnd.google-apps.spreadsheet' and "
                "trashed = false"
            )
            resp = await execute_google_http(
                client,
                "GET",
                self.DRIVE_API_URL,
                service="Sheets",
                action="create_or_find_spreadsheet.find",
                headers=headers,
                params={"q": query, "fields": "files(id, name)"},
            )
            classify_google_response(
                resp, service="Sheets", action="create_or_find_spreadsheet.find"
            )

            files = resp.json().get("files", [])
            if files:
                return files[0]["id"]

            # 2. Not found -> Create new spreadsheet with standard tabs
            create_payload = {
                "properties": {"title": title},
                "sheets": [
                    {
                        "properties": {
                            "title": tab_title,
                            "gridProperties": {"frozenRowCount": 1},
                        }
                    }
                    for tab_title in ("Employees", "Leave Tracker", "Attendance")
                ],
            }
            create_resp = await execute_google_http(
                client,
                "POST",
                self.SHEETS_API_URL,
                service="Sheets",
                action="create_or_find_spreadsheet.create",
                headers=headers,
                json=create_payload,
            )
            classify_google_response(
                create_resp, service="Sheets", action="create_or_find_spreadsheet.create"
            )

            created_sheet = create_resp.json()
            spreadsheet_id = created_sheet["spreadsheetId"]

            # 3. Initialize default Employees header row for backwards compatibility
            header_rows = [
                ["Employee ID", "Name", "Email", "Department", "Role", "Status", "Sync Key"]
            ]
            await self.update_rows(spreadsheet_id, "Employees!A1:G1", header_rows, access_token)
            return spreadsheet_id

    async def read_range(
        self,
        spreadsheet_id: str,
        range_name: str,
        access_token: str | None = None,
    ) -> list[list[Any]]:
        """Reads rows from the specified range (single attempt; wrapper handles retries)."""
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        safe_id = quote_path_segment(validate_spreadsheet_id(spreadsheet_id))
        encoded_range = quote_range_for_path(range_name)
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{self.SHEETS_API_URL}/{safe_id}/values/{encoded_range}"

        raw_values = await self._execute_request(
            method="GET",
            url=url,
            headers=headers,
            parse_key="values",
        )
        return unsanitize_rows(raw_values)

    async def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        rows: list[list[Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Appends rows to the specified spreadsheet (single attempt; wrapper handles retries)."""
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        safe_id = quote_path_segment(validate_spreadsheet_id(spreadsheet_id))
        encoded_range = quote_range_for_path(range_name)
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{self.SHEETS_API_URL}/{safe_id}/values/{encoded_range}:append"
        params = {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
        payload = {"values": sanitize_rows(rows)}

        return await self._execute_request(
            method="POST",
            url=url,
            headers=headers,
            params=params,
            json=payload,
        )

    async def update_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        rows: list[list[Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Overwrites specific cells/ranges in the spreadsheet (single attempt; wrapper handles retries)."""
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        safe_id = quote_path_segment(validate_spreadsheet_id(spreadsheet_id))
        encoded_range = quote_range_for_path(range_name)
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{self.SHEETS_API_URL}/{safe_id}/values/{encoded_range}"
        params = {"valueInputOption": "RAW"}
        payload = {"values": sanitize_rows(rows)}

        return await self._execute_request(
            method="PUT",
            url=url,
            headers=headers,
            params=params,
            json=payload,
        )

    async def batch_update_values(
        self,
        spreadsheet_id: str,
        data: list[dict[str, Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """
        Writes multiple A1 ranges in one Google Sheets `values:batchUpdate` request
        with `valueInputOption=RAW` and formula sanitization applied to every range.
        """
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        clean_id = validate_spreadsheet_id(spreadsheet_id)
        if not data:
            return {
                "spreadsheetId": clean_id,
                "totalUpdatedRows": 0,
                "totalUpdatedColumns": 0,
                "totalUpdatedCells": 0,
                "responses": [],
            }

        sanitized_data: list[dict[str, Any]] = []
        for entry in data:
            range_str = entry.get("range")
            values = entry.get("values")
            if not isinstance(range_str, str) or not isinstance(values, list):
                raise ConnectorInvalidArgumentError(
                    "Each batch_update_values entry must provide 'range' (str) and 'values' (list)."
                )
            quote_range_for_path(range_str)
            sanitized_data.append(
                {
                    "range": range_str,
                    "values": sanitize_rows(values),
                }
            )

        safe_id = quote_path_segment(clean_id)
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{self.SHEETS_API_URL}/{safe_id}/values:batchUpdate"
        payload = {
            "valueInputOption": "RAW",
            "data": sanitized_data,
        }
        return await self._execute_request(
            method="POST",
            url=url,
            headers=headers,
            json=payload,
        )

    async def ensure_headers(
        self,
        spreadsheet_id: str,
        tab_headers: dict[str, list[str]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """
        Ensures each worksheet tab in `tab_headers` exists on `spreadsheet_id`
        (creating any missing tabs via `:batchUpdate` `addSheet`) and writes its
        header row into row 1 via `batch_update_values`.
        """
        if not access_token:
            raise ConnectorAuthExpiredError("Missing Google OAuth access token.")

        clean_id = validate_spreadsheet_id(spreadsheet_id)
        if not tab_headers:
            return {"spreadsheetId": clean_id, "tabs": []}

        safe_id = quote_path_segment(clean_id)
        headers = {"Authorization": f"Bearer {access_token}"}

        meta_resp = await self._execute_request(
            method="GET",
            url=f"{self.SHEETS_API_URL}/{safe_id}",
            headers=headers,
            params={"fields": "sheets.properties.title"},
        )
        existing_tabs = {
            s.get("properties", {}).get("title")
            for s in meta_resp.get("sheets", [])
            if isinstance(s, dict)
        }

        missing_tabs = [tab for tab in tab_headers if tab not in existing_tabs]
        if missing_tabs:
            add_requests = [
                {
                    "addSheet": {
                        "properties": {
                            "title": tab,
                            "gridProperties": {"frozenRowCount": 1},
                        }
                    }
                }
                for tab in missing_tabs
            ]
            await self._execute_request(
                method="POST",
                url=f"{self.SHEETS_API_URL}/{safe_id}:batchUpdate",
                headers=headers,
                json={"requests": add_requests},
            )

        header_data: list[dict[str, Any]] = []
        for tab, cols in tab_headers.items():
            if not cols:
                continue
            end_col = _col_index_to_letter(len(cols))
            header_data.append(
                {
                    "range": a1_range(tab, f"A1:{end_col}1"),
                    "values": [list(cols)],
                }
            )

        update_res = await self.batch_update_values(
            clean_id, header_data, access_token=access_token
        )
        return {
            "spreadsheetId": clean_id,
            "created_tabs": missing_tabs,
            "header_update": update_res,
        }

    async def _execute_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        parse_key: str | None = None,
    ) -> Any:
        """Executes a single HTTP request and classifies responses/timeouts without retrying."""
        if method not in ("GET", "POST", "PUT"):
            raise ValueError(f"Unsupported HTTP method: {method}")

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            resp = await execute_google_http(
                client,
                method,
                url,
                service="Sheets",
                action=f"{method} {url}",
                headers=headers,
                params=params,
                json=json,
            )
            classify_google_response(resp, service="Sheets", action=f"{method} {url}")
            data = resp.json()
            return data.get(parse_key, []) if parse_key else data
