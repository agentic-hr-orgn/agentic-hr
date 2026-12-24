import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  MAX_APPROVAL_CHANGES_REASON_CHARS,
  MAX_APPROVAL_DECISION_REASON_CHARS,
  MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES,
  MAX_ATTENDANCE_NOTES_CHARS,
  MAX_CANDIDATE_NAME_CHARS,
  MAX_CANDIDATE_POSITION_CHARS,
  MAX_CHAT_MESSAGE_CHARS,
  MAX_DEPARTMENT_CODE_CHARS,
  MAX_DEPARTMENT_NAME_CHARS,
  MAX_EMPLOYEE_BANK_CHARS,
  MAX_EMPLOYEE_CNIC_CHARS,
  MAX_EMPLOYEE_EMAIL_CHARS,
  MAX_EMPLOYEE_JOB_TITLE_CHARS,
  MAX_EMPLOYEE_NAME_CHARS,
  MAX_EMPLOYEE_PHONE_CHARS,
  MAX_FEEDBACK_COMMENT_CHARS,
  MAX_HELPDESK_QUESTION_CHARS,
  MAX_HOLIDAY_NAME_CHARS,
  MAX_IMPORT_WORKBOOK_BYTES,
  MAX_LEAVE_APPROVAL_REASON_CHARS,
  MAX_LEAVE_DECISION_NOTE_CHARS,
  MAX_LEAVE_INTAKE_MESSAGE_CHARS,
  MAX_LEAVE_REASON_CHARS,
  MAX_LEAVE_TYPE_CODE_CHARS,
  MAX_LEAVE_TYPE_NAME_CHARS,
  MAX_PAYROLL_JUSTIFICATION_CHARS,
  MAX_POLICY_CHUNK_TEXT_CHARS,
  MAX_POLICY_EXCEPTION_DESC_CHARS,
  MAX_POLICY_EXCEPTION_IMPACT_CHARS,
  MAX_POLICY_EXCEPTION_NAME_CHARS,
  MAX_POLICY_PAGE_TEXT_CHARS,
  MAX_POLICY_SEARCH_QUERY_CHARS,
  MAX_POLICY_SECTION_PATH_CHARS,
  MAX_POST_LOCK_REASON_CHARS,
  MAX_TICKET_DESCRIPTION_CHARS,
  MAX_TICKET_MESSAGE_CHARS,
  MAX_TICKET_RATING_COMMENT_CHARS,
  MAX_TICKET_REOPEN_REASON_CHARS,
  MAX_TICKET_SUBJECT_CHARS,
  MAX_UPLOAD_DOCUMENT_BYTES,
  MIN_APPROVAL_CHANGES_REASON_CHARS,
  MIN_CANDIDATE_NAME_CHARS,
  MIN_CANDIDATE_POSITION_CHARS,
  MIN_HELPDESK_QUESTION_CHARS,
  MIN_LEAVE_APPROVAL_REASON_CHARS,
  MIN_LEAVE_REASON_CHARS,
  MIN_PAYROLL_JUSTIFICATION_CHARS,
  MIN_POLICY_EXCEPTION_DESC_CHARS,
  MIN_POLICY_EXCEPTION_IMPACT_CHARS,
  MIN_POLICY_EXCEPTION_NAME_CHARS,
  MIN_POLICY_SEARCH_QUERY_CHARS,
  MIN_POST_LOCK_REASON_CHARS,
  MIN_TICKET_DESCRIPTION_CHARS,
  MIN_TICKET_REOPEN_REASON_CHARS,
  MIN_TICKET_SUBJECT_CHARS,
} from "@/lib/limits";
import {
  ATTENDANCE_IMPORT_RULES,
  EMPLOYEE_DOCUMENT_RULES,
  EMPLOYEE_IMPORT_RULES,
  POLICY_UPLOAD_RULES,
} from "@/lib/upload-validation";

const REPO_ROOT = path.resolve(process.cwd(), "..", "..");

function readBackendFile(relPath: string): string {
  return fs.readFileSync(path.join(REPO_ROOT, relPath), "utf8");
}

function expectFieldBounds(
  source: string,
  fieldPattern: RegExp,
  expected: { min?: number; max?: number },
  label: string
) {
  const match = source.match(fieldPattern);
  expect(match, `Expected backend pattern for ${label} to match`).not.toBeNull();
  const clause = match?.[0] ?? "";
  if (expected.min !== undefined) {
    const minMatch = clause.match(/min_length\s*=\s*(\d+)/);
    expect(Number(minMatch?.[1]), `${label} min_length`).toBe(expected.min);
  }
  if (expected.max !== undefined) {
    const maxMatch = clause.match(/max_length\s*=\s*(\d+)/);
    expect(Number(maxMatch?.[1]), `${label} max_length`).toBe(expected.max);
  }
}

function expectByteConst(source: string, constName: string, expectedBytes: number) {
  const re = new RegExp(`${constName}\\s*=\\s*(\\d+)\\s*\\*\\s*1024\\s*\\*\\s*1024`);
  const match = source.match(re);
  expect(match, `Expected byte constant ${constName}`).not.toBeNull();
  const actual = Number(match?.[1]) * 1024 * 1024;
  expect(actual, constName).toBe(expectedBytes);
}

describe("Frontend/backend limits contract parity", () => {
  it("matches chat.py limits", () => {
    const chatPy = readBackendFile("apps/api/app/schemas/chat.py");
    expectFieldBounds(
      chatPy,
      /message:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_CHAT_MESSAGE_CHARS },
      "chat.message"
    );
    expectFieldBounds(
      chatPy,
      /comment:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_FEEDBACK_COMMENT_CHARS },
      "chat.comment"
    );
  });

  it("matches ticket.py limits", () => {
    const ticketPy = readBackendFile("apps/api/app/schemas/ticket.py");
    expectFieldBounds(
      ticketPy,
      /subject:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_TICKET_SUBJECT_CHARS, max: MAX_TICKET_SUBJECT_CHARS },
      "ticket.subject"
    );
    expectFieldBounds(
      ticketPy,
      /description:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_TICKET_DESCRIPTION_CHARS, max: MAX_TICKET_DESCRIPTION_CHARS },
      "ticket.description"
    );
    expectFieldBounds(
      ticketPy,
      /body:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_TICKET_MESSAGE_CHARS },
      "ticket.body"
    );
    expectFieldBounds(
      ticketPy,
      /satisfaction_comment:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_TICKET_RATING_COMMENT_CHARS },
      "ticket.satisfaction_comment"
    );
    expectFieldBounds(
      ticketPy,
      /reason:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_TICKET_REOPEN_REASON_CHARS, max: MAX_TICKET_REOPEN_REASON_CHARS },
      "ticket.reason"
    );
    expectFieldBounds(
      ticketPy,
      /question:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_HELPDESK_QUESTION_CHARS, max: MAX_HELPDESK_QUESTION_CHARS },
      "ticket.question"
    );
  });

  it("matches leave, leave_config, and attendance schema limits", () => {
    const leavePy = readBackendFile("apps/api/app/schemas/leave.py");
    expectFieldBounds(
      leavePy,
      /message:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_LEAVE_INTAKE_MESSAGE_CHARS },
      "leave.message"
    );
    expectFieldBounds(
      leavePy,
      /reason:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_LEAVE_REASON_CHARS, max: MAX_LEAVE_REASON_CHARS },
      "leave.reason"
    );
    expectFieldBounds(
      leavePy,
      /note:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_LEAVE_DECISION_NOTE_CHARS },
      "leave.note"
    );

    const leaveCfgPy = readBackendFile("apps/api/app/schemas/leave_config.py");
    expectFieldBounds(
      leaveCfgPy,
      /code:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_LEAVE_TYPE_CODE_CHARS },
      "leave_config.code"
    );
    expectFieldBounds(
      leaveCfgPy,
      /name:\s*str\s*=\s*Field\([^)]*max_length=120[^)]*\)/,
      { max: MAX_LEAVE_TYPE_NAME_CHARS },
      "leave_config.type_name"
    );
    expectFieldBounds(
      leaveCfgPy,
      /name:\s*str\s*=\s*Field\([^)]*max_length=200[^)]*\)/,
      { max: MAX_HOLIDAY_NAME_CHARS },
      "leave_config.holiday_name"
    );

    const attPy = readBackendFile("apps/api/app/schemas/attendance.py");
    expectFieldBounds(
      attPy,
      /notes:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_ATTENDANCE_NOTES_CHARS },
      "attendance.notes"
    );
    expectFieldBounds(
      attPy,
      /reason:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_POST_LOCK_REASON_CHARS, max: MAX_POST_LOCK_REASON_CHARS },
      "attendance.reason"
    );
  });

  it("matches approval.py, policy.py, policy_search.py, employee.py, and department.py limits", () => {
    const approvalPy = readBackendFile("apps/api/app/schemas/approval.py");
    expectFieldBounds(
      approvalPy,
      /candidate_name:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_CANDIDATE_NAME_CHARS, max: MAX_CANDIDATE_NAME_CHARS },
      "approval.candidate_name"
    );
    expectFieldBounds(
      approvalPy,
      /position:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_CANDIDATE_POSITION_CHARS, max: MAX_CANDIDATE_POSITION_CHARS },
      "approval.position"
    );
    expectFieldBounds(
      approvalPy,
      /justification:\s*str\s*=\s*Field\([^)]*max_length=500[^)]*\)/,
      { min: MIN_PAYROLL_JUSTIFICATION_CHARS, max: MAX_PAYROLL_JUSTIFICATION_CHARS },
      "approval.justification"
    );
    expectFieldBounds(
      approvalPy,
      /policy_name:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_POLICY_EXCEPTION_NAME_CHARS, max: MAX_POLICY_EXCEPTION_NAME_CHARS },
      "approval.policy_name"
    );
    expectFieldBounds(
      approvalPy,
      /exception_description:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_POLICY_EXCEPTION_DESC_CHARS, max: MAX_POLICY_EXCEPTION_DESC_CHARS },
      "approval.exception_description"
    );
    expectFieldBounds(
      approvalPy,
      /impact_assessment:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_POLICY_EXCEPTION_IMPACT_CHARS, max: MAX_POLICY_EXCEPTION_IMPACT_CHARS },
      "approval.impact_assessment"
    );
    expectFieldBounds(
      approvalPy,
      /reason:\s*str\s*=\s*Field\(\s*\.\.\.,\s*min_length=3,\s*max_length=500/,
      { min: MIN_LEAVE_APPROVAL_REASON_CHARS, max: MAX_LEAVE_APPROVAL_REASON_CHARS },
      "approval.leave_reason"
    );
    expectFieldBounds(
      approvalPy,
      /reason[\s\S]{0,120}max_length=500/,
      { max: MAX_APPROVAL_DECISION_REASON_CHARS },
      "approval.decision_reason"
    );
    expectFieldBounds(
      approvalPy,
      /min_length=3,\s*max_length=1000/,
      { min: MIN_APPROVAL_CHANGES_REASON_CHARS, max: MAX_APPROVAL_CHANGES_REASON_CHARS },
      "approval.changes_reason"
    );

    const policyPy = readBackendFile("apps/api/app/schemas/policy.py");
    expectFieldBounds(
      policyPy,
      /text:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_POLICY_CHUNK_TEXT_CHARS },
      "policy.text"
    );
    expectFieldBounds(
      policyPy,
      /section_path:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_POLICY_SECTION_PATH_CHARS },
      "policy.section_path"
    );
    expectFieldBounds(
      policyPy,
      /cleaned_text:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_POLICY_PAGE_TEXT_CHARS },
      "policy.cleaned_text"
    );

    const searchPy = readBackendFile("apps/api/app/schemas/policy_search.py");
    expectFieldBounds(
      searchPy,
      /query:\s*str\s*=\s*Field\([^)]*\)/,
      { min: MIN_POLICY_SEARCH_QUERY_CHARS, max: MAX_POLICY_SEARCH_QUERY_CHARS },
      "policy_search.query"
    );

    const empPy = readBackendFile("apps/api/app/schemas/employee.py");
    expectFieldBounds(
      empPy,
      /full_name:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_NAME_CHARS },
      "employee.full_name"
    );
    expectFieldBounds(
      empPy,
      /email:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_EMAIL_CHARS },
      "employee.email"
    );
    expectFieldBounds(
      empPy,
      /phone:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_PHONE_CHARS },
      "employee.phone"
    );
    expectFieldBounds(
      empPy,
      /job_title:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_JOB_TITLE_CHARS },
      "employee.job_title"
    );
    expectFieldBounds(
      empPy,
      /cnic:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_CNIC_CHARS },
      "employee.cnic"
    );
    expectFieldBounds(
      empPy,
      /bank_account:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_EMPLOYEE_BANK_CHARS },
      "employee.bank_account"
    );

    const deptPy = readBackendFile("apps/api/app/schemas/department.py");
    expectFieldBounds(
      deptPy,
      /name:\s*str\s*=\s*Field\([^)]*\)/,
      { max: MAX_DEPARTMENT_NAME_CHARS },
      "department.name"
    );
    expectFieldBounds(
      deptPy,
      /code:\s*str\s*\|\s*None\s*=\s*Field\([^)]*\)/,
      { max: MAX_DEPARTMENT_CODE_CHARS },
      "department.code"
    );
  });

  it("matches backend upload byte limits across all rule sets", () => {
    const storagePy = readBackendFile("apps/api/app/services/storage_helper.py");
    const empImportPy = readBackendFile("apps/api/app/services/employee_import_service.py");
    const attImportPy = readBackendFile("apps/api/app/services/attendance_service.py");

    expectByteConst(storagePy, "MAX_UPLOAD_SIZE_BYTES", MAX_UPLOAD_DOCUMENT_BYTES);
    expectByteConst(empImportPy, "MAX_IMPORT_FILE_BYTES", MAX_IMPORT_WORKBOOK_BYTES);
    expectByteConst(
      attImportPy,
      "MAX_ATTENDANCE_IMPORT_BYTES",
      MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES
    );

    expect(POLICY_UPLOAD_RULES.maxBytes).toBe(MAX_UPLOAD_DOCUMENT_BYTES);
    expect(EMPLOYEE_DOCUMENT_RULES.maxBytes).toBe(MAX_UPLOAD_DOCUMENT_BYTES);
    expect(EMPLOYEE_IMPORT_RULES.maxBytes).toBe(MAX_IMPORT_WORKBOOK_BYTES);
    expect(ATTENDANCE_IMPORT_RULES.maxBytes).toBe(MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES);
  });
});
