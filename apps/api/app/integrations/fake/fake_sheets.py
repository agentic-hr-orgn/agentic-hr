"""
Fake Google Sheets Service with per-tenant in-memory storage and deterministic fault injection.
Enforces ADR 005 (Postgres is truth, Sheets is synced view) & ADR 006.
"""

import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from app.core.dev_identities import (
    get_employee_email,
    get_hm_email,
    get_owner_email,
    get_recruiter_email,
)
from app.integrations.base import SheetsService
from app.integrations.fake._faults import FakeFaultController
from app.integrations.google._http import (
    escape_drive_query_literal,
    quote_range_for_path,
    validate_spreadsheet_id,
)
from app.integrations.sheet_safety import sanitize_rows, unsanitize_rows
from app.services.connector_service import (
    ConnectorAuthExpiredError,
    ConnectorError,
    ConnectorInvalidArgumentError,
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
)


def _col_letters_to_index(letters: str) -> int:
    """Converts A1 column letters (e.g. 'A' -> 0, 'G' -> 6, 'AA' -> 26) to 0-based index."""
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _split_cell_ref(cell: str) -> tuple[int, int | None]:
    """Splits an A1 cell token such as 'G2' or 'F' into (col_idx_0_based, row_num_1_based | None)."""
    m = re.fullmatch(r"([A-Za-z]{1,3})([1-9][0-9]{0,6})?", cell.strip())
    if not m:
        raise ConnectorInvalidArgumentError(f"Invalid A1 cell reference {cell!r}.")
    col_idx = _col_letters_to_index(m.group(1))
    row_num = int(m.group(2)) if m.group(2) else None
    return col_idx, row_num


class FakeSheetsService(SheetsService):
    """
    Fake Google Sheets service maintaining a per-tenant in-memory grid for testing.
    Enforces ADR 005 (Postgres is truth, Sheets is synced view) & ADR 006.
    """

    DEFAULT_SHEET_NAME = "Employees"
    HEADERS: ClassVar[list[str]] = [
        "Employee ID",
        "Name",
        "Email",
        "Department",
        "Role",
        "Status",
        "Sync Key",
    ]
    DEFAULT_TAB_HEADERS: ClassVar[dict[str, list[str]]] = {
        "Employees": [
            "Employee ID",
            "Name",
            "Email",
            "Department",
            "Role",
            "Status",
            "Sync Key",
        ],
        "Leave Tracker": [
            "Leave Request ID",
            "Employee ID",
            "Employee Name",
            "Leave Type",
            "Dates",
            "Status",
            "Sync Key",
        ],
        "Attendance": [
            "Date / Period",
            "Employee ID",
            "Employee Name",
            "Status",
            "Source",
            "Locked",
            "Sync Key",
        ],
    }

    def __init__(self) -> None:
        self._faults = FakeFaultController("Sheets")
        self.simulate_401_on_next_call: bool = False
        self.simulate_429_on_next_call: bool = False
        self.simulate_503_on_next_call: bool = False
        self._synthetic_employees: list[dict[str, Any]] = [
            {
                "employee_id": "EMP-001",
                "name": "Ubaid Qureshi (Owner)",
                "email": get_owner_email(),
                "department": "Executive",
                "role": "Company Owner & Admin",
                "status": "Active",
            },
            {
                "employee_id": "EMP-002",
                "name": "Sarah Jenkins (Recruiter)",
                "email": get_recruiter_email(),
                "department": "HR",
                "role": "Talent Acquisition Lead",
                "status": "Active",
            },
            {
                "employee_id": "EMP-003",
                "name": "Tariq Mahmood (Hiring Manager)",
                "email": get_hm_email(),
                "department": "Engineering",
                "role": "VP of Engineering",
                "status": "Active",
            },
            {
                "employee_id": "EMP-004",
                "name": "Zainab Ali (Employee)",
                "email": get_employee_email(),
                "department": "Engineering",
                "role": "Senior Full-Stack Engineer",
                "status": "Active",
            },
            {
                "employee_id": "EMP-005",
                "name": "Bilal Ahmed",
                "email": "bilal.ahmed@acmetech.internal",
                "department": "Sales",
                "role": "Account Executive",
                "status": "Active",
            },
            {
                "employee_id": "EMP-006",
                "name": "Fatima Noor",
                "email": "fatima.noor@acmetech.internal",
                "department": "Operations",
                "role": "Operations Manager",
                "status": "Active",
            },
        ]
        self._spreadsheets: dict[str, dict[str, list[list[Any]]]] = {}
        self._titles: dict[str, str] = {}

    @property
    def recorded_requests(self) -> list[dict[str, Any]]:
        return self._faults.recorded_requests

    def set_before_response_hook(self, hook: Callable[[str], Awaitable[None]] | None) -> None:
        self._faults.before_response_hook = hook

    def inject_fault(
        self,
        fault_kind: str,
        *,
        retry_after: int = 1,
        reason: str | None = None,
        count: int = 1,
    ) -> None:
        self._faults.inject_fault(fault_kind, retry_after=retry_after, reason=reason, count=count)

    def reset(self) -> None:
        """Resets the in-memory spreadsheets, title index, and flags."""
        self.simulate_401_on_next_call = False
        self.simulate_429_on_next_call = False
        self.simulate_503_on_next_call = False
        self._faults.reset()
        self._spreadsheets.clear()
        self._titles.clear()

    def _check_fault_injection(self, action: str = "sheets_op") -> None:
        if self.simulate_401_on_next_call:
            self.simulate_401_on_next_call = False
            raise ConnectorAuthExpiredError("Simulated Google Sheets 401 Unauthorized")
        if self.simulate_429_on_next_call:
            self.simulate_429_on_next_call = False
            raise ConnectorRateLimitError(
                "Simulated Google Sheets 429 Too Many Requests", retry_after=1
            )
        if self.simulate_503_on_next_call:
            self.simulate_503_on_next_call = False
            raise ConnectorServiceUnavailableError(
                "Simulated Google Sheets 503 Service Unavailable",
                request_sent=True,
            )
        self._faults.raise_if_injected(
            action=action,
            permanent_exc=ConnectorError,
            not_found_exc=ConnectorError,
        )

    async def get_employee_directory(
        self, spreadsheet_id: str | None = None
    ) -> list[dict[str, Any]]:
        return list(self._synthetic_employees)

    async def create_or_find_spreadsheet(self, title: str, access_token: str | None = None) -> str:
        escape_drive_query_literal(title, field_name="title")
        self._faults.record_request("create_or_find_spreadsheet", title=title)
        await self._faults.run_before_response_hook("create_or_find_spreadsheet")
        self._check_fault_injection("create_or_find_spreadsheet")

        existing_id = self._titles.get(title)
        if existing_id and existing_id in self._spreadsheets:
            return existing_id

        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", title.lower()).strip("_") or "sheet"
        new_id = f"1Sheet_{slug}_{uuid.uuid4().hex[:10]}"[:64]
        self._titles[title] = new_id
        self._spreadsheets[new_id] = {
            tab: [list(hdrs)] for tab, hdrs in self.DEFAULT_TAB_HEADERS.items()
        }
        return new_id

    async def read_range(
        self,
        spreadsheet_id: str,
        range_name: str,
        access_token: str | None = None,
    ) -> list[list[Any]]:
        validate_spreadsheet_id(spreadsheet_id)
        quote_range_for_path(range_name)
        self._faults.record_request(
            "read_range", spreadsheet_id=spreadsheet_id, range_name=range_name
        )
        await self._faults.run_before_response_hook("read_range")
        self._check_fault_injection("read_range")

        if self._faults.pop_content_invalid_grant():
            return [["EMP-IG", "invalid_grant benign cell value"]]

        sheet = self._get_sheet(spreadsheet_id, range_name)
        _, col_start, row_start, col_end, row_end = self._parse_range_full(range_name)

        start_idx = (row_start - 1) if (row_start is not None and row_start > 0) else 0
        end_idx = row_end if row_end is not None else len(sheet)
        sliced_rows = sheet[start_idx:end_idx]

        if col_start is not None:
            projected: list[list[Any]] = []
            for row in sliced_rows:
                if col_end is not None:
                    projected.append(list(row[col_start : col_end + 1]))
                else:
                    projected.append(list(row[col_start:]))
            # Trim trailing completely empty rows just like Google Sheets Values.get
            while projected and not projected[-1]:
                projected.pop()
            return unsanitize_rows(projected)

        return unsanitize_rows([list(r) for r in sliced_rows])

    async def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        rows: list[list[Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        validate_spreadsheet_id(spreadsheet_id)
        quote_range_for_path(range_name)
        self._faults.record_request(
            "append_rows",
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            row_count=len(rows),
        )
        await self._faults.run_before_response_hook("append_rows")
        self._check_fault_injection("append_rows")

        sanitized = sanitize_rows(rows)
        sheet = self._get_sheet(spreadsheet_id, range_name)
        for row in sanitized:
            sheet.append(list(row))

        return {
            "spreadsheetId": spreadsheet_id,
            "updates": {
                "updatedRange": range_name,
                "updatedRows": len(sanitized),
                "updatedColumns": max(len(r) for r in sanitized) if sanitized else 0,
                "updatedCells": sum(len(r) for r in sanitized),
            },
        }

    def _apply_range_write(
        self, spreadsheet_id: str, range_name: str, rows: list[list[Any]]
    ) -> dict[str, int]:
        sanitized = sanitize_rows(rows)
        sheet = self._get_sheet(spreadsheet_id, range_name)
        _, col_start, row_start, _, _ = self._parse_range_full(range_name)

        start_row_idx = (row_start - 1) if (row_start is not None and row_start > 0) else 0
        start_col_idx = col_start if col_start is not None else 0

        for r_offset, row in enumerate(sanitized):
            target_idx = start_row_idx + r_offset
            while len(sheet) <= target_idx:
                sheet.append([])
            existing_row = sheet[target_idx]
            needed_len = start_col_idx + len(row)
            while len(existing_row) < needed_len:
                existing_row.append("")
            for c_offset, val in enumerate(row):
                existing_row[start_col_idx + c_offset] = val

        return {
            "updatedRows": len(sanitized),
            "updatedColumns": max(len(r) for r in sanitized) if sanitized else 0,
            "updatedCells": sum(len(r) for r in sanitized),
        }

    async def update_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        rows: list[list[Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        validate_spreadsheet_id(spreadsheet_id)
        quote_range_for_path(range_name)
        self._faults.record_request(
            "update_rows",
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            row_count=len(rows),
        )
        await self._faults.run_before_response_hook("update_rows")
        self._check_fault_injection("update_rows")

        stats = self._apply_range_write(spreadsheet_id, range_name, rows)
        return {
            "spreadsheetId": spreadsheet_id,
            "updatedRange": range_name,
            **stats,
        }

    async def batch_update_values(
        self,
        spreadsheet_id: str,
        data: list[dict[str, Any]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        validate_spreadsheet_id(spreadsheet_id)
        for entry in data:
            range_str = entry.get("range")
            values = entry.get("values")
            if not isinstance(range_str, str) or not isinstance(values, list):
                raise ConnectorInvalidArgumentError(
                    "Each batch_update_values entry must provide 'range' (str) and 'values' (list)."
                )
            quote_range_for_path(range_str)

        self._faults.record_request(
            "batch_update_values",
            spreadsheet_id=spreadsheet_id,
            range_count=len(data),
        )
        await self._faults.run_before_response_hook("batch_update_values")
        self._check_fault_injection("batch_update_values")

        total_rows = 0
        total_cols = 0
        total_cells = 0
        responses: list[dict[str, Any]] = []
        for entry in data:
            range_str = entry["range"]
            values = entry["values"]
            stats = self._apply_range_write(spreadsheet_id, range_str, values)
            total_rows += stats["updatedRows"]
            total_cols = max(total_cols, stats["updatedColumns"])
            total_cells += stats["updatedCells"]
            responses.append({"spreadsheetId": spreadsheet_id, "updatedRange": range_str, **stats})

        return {
            "spreadsheetId": spreadsheet_id,
            "totalUpdatedRows": total_rows,
            "totalUpdatedColumns": total_cols,
            "totalUpdatedCells": total_cells,
            "responses": responses,
        }

    async def ensure_headers(
        self,
        spreadsheet_id: str,
        tab_headers: dict[str, list[str]],
        access_token: str | None = None,
    ) -> dict[str, Any]:
        validate_spreadsheet_id(spreadsheet_id)
        self._faults.record_request(
            "ensure_headers",
            spreadsheet_id=spreadsheet_id,
            tabs=list(tab_headers.keys()),
        )
        await self._faults.run_before_response_hook("ensure_headers")
        self._check_fault_injection("ensure_headers")

        if spreadsheet_id not in self._spreadsheets:
            self._spreadsheets[spreadsheet_id] = {}
        book = self._spreadsheets[spreadsheet_id]
        created_tabs: list[str] = []
        for tab, cols in tab_headers.items():
            if tab not in book:
                created_tabs.append(tab)
                book[tab] = [list(cols)]
            elif not book[tab]:
                book[tab].append(list(cols))
            else:
                # Overwrite row 0 header cells cleanly without altering data rows >= 1
                book[tab][0] = list(cols)
        return {
            "spreadsheetId": spreadsheet_id,
            "created_tabs": created_tabs,
        }

    def inject_drift(
        self,
        spreadsheet_id: str,
        range_name: str,
        row_idx: int,
        col_idx: int,
        value: Any,
    ) -> None:
        """Simulates external unauthorized modification of a cell in Google Sheets."""
        sheet = self._get_sheet(spreadsheet_id, range_name)
        if 0 <= row_idx < len(sheet):
            row = sheet[row_idx]
            while len(row) <= col_idx:
                row.append("")
            row[col_idx] = value

    def _get_sheet(self, spreadsheet_id: str, range_name: str) -> list[list[Any]]:
        sheet_name, _, _, _, _ = self._parse_range_full(range_name)
        default_hdrs = self.DEFAULT_TAB_HEADERS.get(sheet_name, self.HEADERS)
        if spreadsheet_id not in self._spreadsheets:
            self._spreadsheets[spreadsheet_id] = {sheet_name: [list(default_hdrs)]}
        if sheet_name not in self._spreadsheets[spreadsheet_id]:
            self._spreadsheets[spreadsheet_id][sheet_name] = [list(default_hdrs)]
        return self._spreadsheets[spreadsheet_id][sheet_name]

    def _parse_range(self, range_name: str) -> tuple[str, int | None, int | None]:
        sheet_name, _, row_start, _, row_end = self._parse_range_full(range_name)
        return sheet_name, row_start, row_end

    def _parse_range_full(
        self, range_name: str
    ) -> tuple[str, int | None, int | None, int | None, int | None]:
        sheet_part = self.DEFAULT_SHEET_NAME
        cell_part: str | None = None
        cleaned = range_name.strip()

        if "!" in cleaned:
            raw_sheet, cell_part = cleaned.rsplit("!", 1)
            raw_sheet = raw_sheet.strip()
            if len(raw_sheet) >= 2 and raw_sheet.startswith("'") and raw_sheet.endswith("'"):
                sheet_part = raw_sheet[1:-1].replace("''", "'")
            else:
                sheet_part = raw_sheet
        elif re.fullmatch(
            r"[A-Za-z]{1,3}(?:[1-9][0-9]{0,6}(?::[A-Za-z]{1,3}(?:[1-9][0-9]{0,6})?)?|:[A-Za-z]{1,3})",
            cleaned,
        ):
            cell_part = cleaned
        else:
            if len(cleaned) >= 2 and cleaned.startswith("'") and cleaned.endswith("'"):
                sheet_part = cleaned[1:-1].replace("''", "'")
            else:
                sheet_part = cleaned

        col_start: int | None = None
        row_start: int | None = None
        col_end: int | None = None
        row_end: int | None = None

        if cell_part:
            if ":" in cell_part:
                start_cell, end_cell = cell_part.split(":", 1)
                col_start, row_start = _split_cell_ref(start_cell)
                col_end, row_end = _split_cell_ref(end_cell)
            else:
                col_start, row_start = _split_cell_ref(cell_part)
                col_end, row_end = col_start, row_start

        return sheet_part, col_start, row_start, col_end, row_end
