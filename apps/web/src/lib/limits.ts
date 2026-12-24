/**
 * Authoritative client-side character (Unicode code point) and byte limits mirrored from
 * `apps/api/app/schemas/*` and `apps/api/app/services/*`.
 *
 * Verified programmatically against backend Python files by `src/test/limits-contract.test.ts`.
 */

/** Counts Unicode code points (matching Python / Pydantic `len()`). */
export function countCodePoints(value: string): number {
  return Array.from(value).length;
}

// Chat & Policy Brain (`apps/api/app/schemas/chat.py`)
export const MAX_CHAT_MESSAGE_CHARS = 4000;
export const MAX_FEEDBACK_COMMENT_CHARS = 2000;

// Helpdesk & Tickets (`apps/api/app/schemas/ticket.py`)
export const MAX_HELPDESK_QUESTION_CHARS = 2000;
export const MIN_HELPDESK_QUESTION_CHARS = 2;
export const MIN_TICKET_SUBJECT_CHARS = 3;
export const MAX_TICKET_SUBJECT_CHARS = 255;
export const MIN_TICKET_DESCRIPTION_CHARS = 3;
export const MAX_TICKET_DESCRIPTION_CHARS = 10000;
export const MAX_TICKET_MESSAGE_CHARS = 10000;
export const MIN_TICKET_REOPEN_REASON_CHARS = 3;
export const MAX_TICKET_REOPEN_REASON_CHARS = 2000;
export const MAX_TICKET_RATING_COMMENT_CHARS = 2000;

// Leave & Attendance (`apps/api/app/schemas/leave.py`, `attendance.py`, `leave_config.py`)
export const MAX_LEAVE_INTAKE_MESSAGE_CHARS = 2000;
export const MIN_LEAVE_REASON_CHARS = 2;
export const MAX_LEAVE_REASON_CHARS = 1000;
export const MAX_LEAVE_DECISION_NOTE_CHARS = 1000;
export const MAX_ATTENDANCE_NOTES_CHARS = 500;
export const MAX_LEAVE_TYPE_CODE_CHARS = 64;
export const MAX_LEAVE_TYPE_NAME_CHARS = 120;
export const MAX_HOLIDAY_NAME_CHARS = 200;

// Approvals (`apps/api/app/schemas/approval.py`)
export const MAX_APPROVAL_DECISION_REASON_CHARS = 500;
export const MIN_APPROVAL_CHANGES_REASON_CHARS = 3;
export const MAX_APPROVAL_CHANGES_REASON_CHARS = 1000;
export const MIN_POST_LOCK_REASON_CHARS = 3;
export const MAX_POST_LOCK_REASON_CHARS = 1000;
export const MIN_LEAVE_APPROVAL_REASON_CHARS = 3;
export const MAX_LEAVE_APPROVAL_REASON_CHARS = 500;
export const MIN_PAYROLL_JUSTIFICATION_CHARS = 5;
export const MAX_PAYROLL_JUSTIFICATION_CHARS = 500;
export const MIN_POLICY_EXCEPTION_NAME_CHARS = 3;
export const MAX_POLICY_EXCEPTION_NAME_CHARS = 100;
export const MIN_POLICY_EXCEPTION_DESC_CHARS = 10;
export const MAX_POLICY_EXCEPTION_DESC_CHARS = 1000;
export const MIN_POLICY_EXCEPTION_IMPACT_CHARS = 5;
export const MAX_POLICY_EXCEPTION_IMPACT_CHARS = 500;
export const MIN_CANDIDATE_NAME_CHARS = 2;
export const MAX_CANDIDATE_NAME_CHARS = 120;
export const MIN_CANDIDATE_POSITION_CHARS = 2;
export const MAX_CANDIDATE_POSITION_CHARS = 100;

// Policies & Search (`apps/api/app/schemas/policy.py`, `policy_search.py`)
export const MIN_POLICY_SEARCH_QUERY_CHARS = 2;
export const MAX_POLICY_SEARCH_QUERY_CHARS = 500;
export const MAX_POLICY_CHUNK_TEXT_CHARS = 20000;
export const MAX_POLICY_SECTION_PATH_CHARS = 500;
export const MAX_POLICY_PAGE_TEXT_CHARS = 100000;

// Employees & Departments (`apps/api/app/schemas/employee.py`, `department.py`)
export const MAX_EMPLOYEE_NAME_CHARS = 255;
export const MAX_EMPLOYEE_EMAIL_CHARS = 255;
export const MAX_EMPLOYEE_PHONE_CHARS = 64;
export const MAX_EMPLOYEE_JOB_TITLE_CHARS = 150;
export const MAX_EMPLOYEE_CNIC_CHARS = 64;
export const MAX_EMPLOYEE_BANK_CHARS = 128;
export const MAX_DEPARTMENT_NAME_CHARS = 120;
export const MAX_DEPARTMENT_CODE_CHARS = 32;

// File upload byte limits (`storage_helper.py`, `employee_import_service.py`, `attendance_service.py`)
export const MAX_UPLOAD_DOCUMENT_BYTES = 10 * 1024 * 1024;
export const MAX_IMPORT_WORKBOOK_BYTES = 5 * 1024 * 1024;
export const MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES = 5 * 1024 * 1024;
