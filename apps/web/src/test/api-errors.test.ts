import { describe, expect, it } from "vitest";
import { describeApiError, extractApiErrorCode, formatApiErrorMessage } from "@/lib/api-errors";
import { ApiHttpError, ApiOfflineError, ApiTimeoutError } from "@/lib/api-request";

const ALL_PHASE_A_CODES = [
  "MAKER_CHECKER_VIOLATION",
  "NOT_A_DIRECT_REPORT",
  "CNIC_DOCUMENT_RESTRICTED",
  "FIELD_EDIT_FORBIDDEN",
  "PII_EDIT_FORBIDDEN",
  "USER_LINK_FORBIDDEN",
  "USER_NOT_IN_TENANT",
  "USER_ALREADY_LINKED",
  "NO_SPREADSHEET_REGISTERED",
  "SPREADSHEET_NOT_REGISTERED",
  "STORAGE_INTEGRITY_FAILURE",
  "PARSE_LIMIT_EXCEEDED",
  "PARSE_TIMEOUT",
  "ATTENDANCE_MONTH_LOCKED",
  "BALANCE_NOT_INITIALIZED",
  "CROSS_YEAR_REQUEST_NOT_SUPPORTED",
  "AMBIGUOUS_IDENTITY",
  "ZERO_ALLOWANCE_NOT_CONFIRMED",
  "AUTH_NOT_CONFIGURED",
  "CONNECTOR_READ_ONLY",
  "CONNECTOR_AUTH_EXPIRED",
  "CONNECTOR_RATE_LIMITED",
  "CONNECTOR_UNAVAILABLE",
] as const;

describe("P2-43: api-errors unified backend error-code mapper", () => {
  it("maps every Phase A backend error code to a user-facing title, message, and action", () => {
    for (const code of ALL_PHASE_A_CODES) {
      const desc = describeApiError(code);
      expect(desc.code, `Missing code mapping for ${code}`).toBe(code);
      expect(desc.title.length, `Empty title for ${code}`).toBeGreaterThan(3);
      expect(desc.message.length, `Empty message for ${code}`).toBeGreaterThan(10);
      expect(desc.action, `Missing action guidance for ${code}`).toBeTruthy();
      expect((desc.action ?? "").length).toBeGreaterThan(10);
    }
  });

  it("parses both unified { error: { code, message } } and FastAPI { detail: 'CODE: ...' } envelopes", () => {
    const unified = new ApiHttpError(
      403,
      "FORBIDDEN",
      "MAKER_CHECKER_VIOLATION: Requesters cannot decide their own approvals.",
      {
        error: {
          code: "FORBIDDEN",
          message: "MAKER_CHECKER_VIOLATION: Requesters cannot decide their own approvals.",
        },
      }
    );
    expect(extractApiErrorCode(unified)).toBe("MAKER_CHECKER_VIOLATION");
    const descUnified = describeApiError(unified);
    expect(descUnified.title).toMatch(/Maker-Checker/i);
    expect(descUnified.action).toMatch(/Settings → Security/i);

    const detailBody = {
      detail: "CNIC_DOCUMENT_RESTRICTED: Managers are not permitted to access CNIC documents.",
    };
    expect(extractApiErrorCode(detailBody)).toBe("CNIC_DOCUMENT_RESTRICTED");
    expect(describeApiError(detailBody).action).toMatch(/contract, certificate, or other/i);

    const validationList = {
      detail: [
        {
          msg: "Value error, ZERO_ALLOWANCE_NOT_CONFIRMED: Paid leave types with 0 require confirm_zero_allowance=true.",
        },
      ],
    };
    expect(extractApiErrorCode(validationList)).toBe("ZERO_ALLOWANCE_NOT_CONFIRMED");
    expect(describeApiError(validationList).action).toMatch(/confirmation box/i);
  });

  it("extracts nested LEAVE_POLICY_BLOCKED reasons and locked month for ATTENDANCE_MONTH_LOCKED", () => {
    const serializedLeaveErr = new ApiHttpError(
      409,
      "CONFLICT",
      "{'code': 'LEAVE_POLICY_BLOCKED', 'message': 'Leave balance not initialized', 'reasons': [{'code': 'BALANCE_NOT_INITIALIZED'}]}"
    );
    expect(extractApiErrorCode(serializedLeaveErr)).toBe("BALANCE_NOT_INITIALIZED");
    expect(describeApiError(serializedLeaveErr).message).toMatch(/not been initialized/i);

    const structuredCrossYear = {
      detail: {
        code: "LEAVE_POLICY_BLOCKED",
        message: "Blocked",
        reasons: [{ code: "CROSS_YEAR_REQUEST_NOT_SUPPORTED", message: "Cross year" }],
      },
    };
    expect(extractApiErrorCode(structuredCrossYear)).toBe("CROSS_YEAR_REQUEST_NOT_SUPPORTED");
    expect(describeApiError(structuredCrossYear).action).toMatch(/two separate leave requests/i);

    const lockedMonthErr = new ApiHttpError(
      409,
      "ATTENDANCE_MONTH_LOCKED",
      "ATTENDANCE_MONTH_LOCKED: Attendance for '2026-11' is locked for payroll."
    );
    const descLocked = describeApiError(lockedMonthErr);
    expect(descLocked.code).toBe("ATTENDANCE_MONTH_LOCKED");
    expect(descLocked.message).toContain("2026-11");
    expect(descLocked.action).toMatch(/attendance\.post_lock_edit/i);
  });

  it("falls back safely for unknown codes, handles offline/timeout errors, and strips stack traces", () => {
    const leakyErr = new ApiHttpError(
      500,
      "CUSTOM_UNKNOWN_CODE",
      'Something broke safely\nTraceback (most recent call last):\n  File "/app/secret/main.py", line 42, in run\nRuntimeError: db_pass'
    );
    const desc = describeApiError(leakyErr);
    expect(desc.code).toBe("CUSTOM_UNKNOWN_CODE");
    expect(desc.message).toContain("Something broke safely");
    expect(desc.message).toContain("CUSTOM_UNKNOWN_CODE");
    expect(desc.message).not.toMatch(/Traceback|\/app\/secret|line 42/i);

    const offlineDesc = describeApiError(new ApiOfflineError("OFFLINE: backend down"));
    expect(offlineDesc.code).toBe("OFFLINE");
    expect(offlineDesc.title).toBe("Can't Reach the Server");

    const timeoutDesc = describeApiError(new ApiTimeoutError(10_000));
    expect(timeoutDesc.code).toBe("REQUEST_TIMEOUT");
    expect(formatApiErrorMessage(timeoutDesc.code)).toBeTruthy();

    const fallbackDesc = describeApiError(null, "Custom fallback text.");
    expect(fallbackDesc.message).toBe("Custom fallback text.");
  });
});
