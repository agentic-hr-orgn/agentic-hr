"""
Fake Google Sheets Service with per-tenant in-memory storage and deterministic fault injection.
Enforces ADR 005 (Postgres is truth, Sheets is synced view) & ADR 006.
"""

import re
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
    ConnectorRateLimitError,
    ConnectorServiceUnavailableError,
)


class FakeSheetsService(SheetsService):
    """
    Fake Google Sheets service maintaining a per-tenant in-memory grid for testing.
    Enforces ADR 005 (Postgres is truth, Sheets is synced view) & ADR 006.
    """

    DEFAULT_SPREADSHEET_ID = "fake_sheet_employee_directory"
    DEFAULT_SHEET_NAME = "Employees"
    HEADERS: ClassVar[list[str]] = [
        "Employee ID",
        "Name",
        "Email",
        "Department",
        "Role",
        "Status",
    ]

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
        self._initialize_default_sheet()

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

    def _initialize_default_sheet(self) -> None:
        initial_rows = [list(self.HEADERS)]
        for emp in self._synthetic_employees:
            initial_rows.append(
                [
                    emp["employee_id"],
                    emp["name"],
                    emp["email"],
                    emp["department"],
                    emp["role"],
                    emp["status"],
                ]
            )
        self._spreadsheets[self.DEFAULT_SPREADSHEET_ID] = {
            self.DEFAULT_SHEET_NAME: [list(r) for r in initial_rows]
        }

    def reset(self) -> None:
        """Resets the in-memory spreadsheets and flags to initial baseline."""
        self.simulate_401_on_next_call = False
        self.simulate_429_on_next_call = False
        self.simulate_503_on_next_call = False
        self._faults.reset()
        self._spreadsheets.clear()
        self._initialize_default_sheet()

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

        for s_id in self._spreadsheets:
            if s_id == self.DEFAULT_SPREADSHEET_ID:
                return s_id

        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", title.lower()).strip("_") or "sheet"
        new_id = f"fake_sheet_{slug}"[:128]
        if new_id not in self._spreadsheets:
            self._spreadsheets[new_id] = {self.DEFAULT_SHEET_NAME: [list(self.HEADERS)]}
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
        _, row_start, row_end = self._parse_range(range_name)

        if row_start is not None and row_start > 0:
            start_idx = row_start - 1
            end_idx = row_end if row_end is not None else len(sheet)
            return unsanitize_rows([list(r) for r in sheet[start_idx:end_idx]])

        return unsanitize_rows([list(r) for r in sheet])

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

        sanitized = sanitize_rows(rows)
        sheet = self._get_sheet(spreadsheet_id, range_name)
        _, row_start, _ = self._parse_range(range_name)

        start_idx = (row_start - 1) if (row_start is not None and row_start > 0) else 0
        for i, row in enumerate(sanitized):
            target_idx = start_idx + i
            if target_idx < len(sheet):
                sheet[target_idx] = list(row)
            else:
                sheet.append(list(row))

        return {
            "spreadsheetId": spreadsheet_id,
            "updatedRange": range_name,
            "updatedRows": len(sanitized),
            "updatedColumns": max(len(r) for r in sanitized) if sanitized else 0,
            "updatedCells": sum(len(r) for r in sanitized),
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
        sheet_name, _, _ = self._parse_range(range_name)
        if spreadsheet_id not in self._spreadsheets:
            self._spreadsheets[spreadsheet_id] = {sheet_name: [list(self.HEADERS)]}
        if sheet_name not in self._spreadsheets[spreadsheet_id]:
            self._spreadsheets[spreadsheet_id][sheet_name] = [list(self.HEADERS)]
        return self._spreadsheets[spreadsheet_id][sheet_name]

    def _parse_range(self, range_name: str) -> tuple[str, int | None, int | None]:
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

        row_start: int | None = None
        row_end: int | None = None

        if cell_part:
            if ":" in cell_part:
                start_cell, end_cell = cell_part.split(":", 1)
                start_digits = "".join(filter(str.isdigit, start_cell))
                end_digits = "".join(filter(str.isdigit, end_cell))
                if start_digits:
                    row_start = int(start_digits)
                if end_digits:
                    row_end = int(end_digits)
            else:
                digits = "".join(filter(str.isdigit, cell_part))
                if digits:
                    row_start = int(digits)
                    row_end = int(digits)

        return sheet_part, row_start, row_end
