import { ApiHttpError, ApiOfflineError, isTimeoutError } from "@/lib/api-request";

export interface ApiErrorDescriptor {
  code: string | null;
  title: string;
  message: string;
  action: string | null;
}

interface ErrorCatalogEntry {
  title: string;
  message: string;
  action: string;
}

const GENERIC_WRAPPER_CODES: ReadonlySet<string> = new Set([
  "BAD_REQUEST",
  "UNAUTHORIZED",
  "FORBIDDEN",
  "NOT_FOUND",
  "METHOD_NOT_ALLOWED",
  "CONFLICT",
  "VALIDATION_ERROR",
  "TOO_MANY_REQUESTS",
  "INTERNAL_SERVER_ERROR",
  "BAD_GATEWAY",
  "SERVICE_UNAVAILABLE",
  "GATEWAY_TIMEOUT",
  "LEAVE_POLICY_BLOCKED",
]);

const KNOWN_ERROR_CATALOG: Record<string, ErrorCatalogEntry> = {
  MAKER_CHECKER_VIOLATION: {
    title: "Self-Approval Blocked (Maker-Checker)",
    message:
      "You cannot decide an approval request you submitted while Maker-Checker governance is enabled.",
    action:
      "Ask another authorized approver to review this request, or (Organization Owner only) review Maker-Checker enforcement under Settings → Security.",
  },
  NOT_A_DIRECT_REPORT: {
    title: "Not a Direct Report",
    message:
      "Managers may only update allowed fields or access non-CNIC documents for employees who report directly to them.",
    action:
      "Verify the employee's reporting manager assignment, or ask an Owner or HR Head to perform this update.",
  },
  CNIC_DOCUMENT_RESTRICTED: {
    title: "CNIC Document Restricted",
    message:
      "Managers are not permitted to upload, view, or download national identity (CNIC) documents.",
    action:
      "Select an allowed document type (contract, certificate, or other), or ask an Owner, HR Head, or Payroll Admin to manage CNIC scans.",
  },
  FIELD_EDIT_FORBIDDEN: {
    title: "Field Edit Not Permitted",
    message:
      "One or more submitted fields are outside your role's allowed edit permissions (Managers: phone and job title on direct reports; Payroll Admin: CNIC and bank account).",
    action:
      "Modify only the fields permitted for your role, or ask an Owner or HR Head to edit core employment attributes.",
  },
  PII_EDIT_FORBIDDEN: {
    title: "Sensitive Field Edit Restricted",
    message:
      "Only an Owner, HR Head, or Payroll Admin may modify CNIC or bank account identifiers.",
    action: "Remove sensitive identifier edits or ask an authorized HR or Payroll administrator.",
  },
  USER_LINK_FORBIDDEN: {
    title: "Account Linking Restricted",
    message:
      "Only an Organization Owner or HR Head may assign or change an employee's linked platform user account.",
    action: "Ask an Organization Owner or HR Head to update the employee's user account link.",
  },
  USER_NOT_IN_TENANT: {
    title: "User Not in Organization",
    message: "The selected user account does not have an active membership in this organization.",
    action:
      "Invite the user to this workspace and confirm their membership is active before linking.",
  },
  USER_ALREADY_LINKED: {
    title: "User Already Linked",
    message:
      "This user account is already linked to another employee profile in this organization.",
    action:
      "Unlink the user from the existing employee record first or choose the intended account.",
  },
  NO_SPREADSHEET_REGISTERED: {
    title: "No Workspace Spreadsheet Provisioned",
    message:
      "This organization does not have an active Google Spreadsheet registered for synchronization yet.",
    action:
      "Open Settings → Platform & Connectors and click Provision spreadsheets as an Owner or HR Head.",
  },
  SPREADSHEET_NOT_REGISTERED: {
    title: "Spreadsheet Not Registered",
    message:
      "The specified spreadsheet ID is not registered as an active workspace spreadsheet for this organization.",
    action:
      "Use the registered workspace spreadsheet listed under Settings → Platform & Connectors, or provision workspace spreadsheets first.",
  },
  STORAGE_INTEGRITY_FAILURE: {
    title: "Document Integrity Check Failed",
    message:
      "The stored document failed cryptographic decryption or SHA-256 checksum verification.",
    action:
      "Re-upload a clean copy of the document from an authoritative source, or contact an administrator with the request ID.",
  },
  PARSE_LIMIT_EXCEEDED: {
    title: "Document Exceeds Parsing Limits",
    message:
      "The uploaded policy exceeded safe extraction limits (page count, extracted character count, or DOCX archive size/ratio).",
    action: "Split large handbooks into smaller documents within platform limits and upload again.",
  },
  PARSE_TIMEOUT: {
    title: "Policy Parsing Timed Out",
    message: "Document extraction exceeded the configured server parsing timeout.",
    action:
      "Click Re-ingest to retry, or split dense scanned PDFs into smaller files before uploading.",
  },
  ATTENDANCE_MONTH_LOCKED: {
    title: "Attendance Month Locked for Payroll",
    message: "Attendance for this month is locked for payroll and cannot be edited directly.",
    action:
      "Submit a Stage 2 Request Post-Lock Edit approval (attendance.post_lock_edit) for Owner or HR Head decision.",
  },
  BALANCE_NOT_INITIALIZED: {
    title: "Leave Balance Not Initialized",
    message:
      "The paid leave balance for this leave type has not been initialized for the requested calendar year.",
    action:
      "Ask an Owner or HR Head to initialize or configure leave balances for that calendar year in Settings → Leave & Attendance Rules.",
  },
  CROSS_YEAR_REQUEST_NOT_SUPPORTED: {
    title: "Cross-Year Leave Not Supported",
    message: "A single leave request cannot span across two calendar years.",
    action:
      "Submit two separate leave requests: one ending December 31 and another starting January 1.",
  },
  AMBIGUOUS_IDENTITY: {
    title: "Duplicate Account Identity Detected",
    message:
      "Multiple platform user accounts match your authenticated identity or verified email address.",
    action:
      "Contact your Organization Owner or platform administrator to resolve duplicate user records.",
  },
  ZERO_ALLOWANCE_NOT_CONFIRMED: {
    title: "Zero-Allowance Confirmation Required",
    message: "Paid leave types with 0 annual allowance days require explicit confirmation.",
    action:
      "Check the zero-allowance confirmation box if 0 paid days is intentional, or enter an allowance greater than 0.",
  },
  AUTH_NOT_CONFIGURED: {
    title: "Authentication Service Not Configured",
    message: "Clerk JWT verification is not configured on the backend API service.",
    action:
      "Ask a platform administrator to configure Clerk issuer and JWKS environment variables on the API service.",
  },
  CONNECTOR_READ_ONLY: {
    title: "Google Connector Is Read-Only",
    message:
      "Client-Enforced Read-Only Mode is active and blocks outbound writes or spreadsheet provisioning.",
    action:
      "Disable Read-Only Mode in Settings → Platform & Connectors before running this action.",
  },
  CONNECTOR_AUTH_EXPIRED: {
    title: "Google Connector Needs Reconnect",
    message:
      "Google OAuth authorization expired or was revoked (401 / invalid_grant), pausing outbound jobs.",
    action:
      "Click Reconnect OAuth in Settings → Platform & Connectors to re-authorize Google Workspace.",
  },
  CONNECTOR_RATE_LIMITED: {
    title: "Google Workspace Rate Limit",
    message: "Google Workspace temporarily throttled requests due to API quota limits.",
    action: "Wait briefly for the quota window to reset and retry the operation.",
  },
  CONNECTOR_UNAVAILABLE: {
    title: "Google Workspace Temporarily Unavailable",
    message: "The Google Workspace connector could not be reached right now.",
    action: "Wait a moment and retry the operation.",
  },
};

const CODE_PREFIX_RE = /\b([A-Z][A-Z0-9_]{3,})\s*:/;
const DICT_CODE_RE = /['"]code['"]\s*:\s*['"]([A-Z][A-Z0-9_]{3,})['"]/g;
const LOCKED_MONTH_RE = /\b(20\d{2}-(0[1-9]|1[0-2]))\b/;
const STACK_LINE_RE =
  /^\s*(Traceback \(most recent call last\)|File\s+".+",\s+line\s+\d+|at\s+[^\s]+\s+\(.+:\d+:\d+\)|at\s+.+:\d+:\d+|\^\s*$)/i;

function isGenericCode(code: string | null | undefined): boolean {
  if (!code) return true;
  const norm = code.trim().toUpperCase();
  return GENERIC_WRAPPER_CODES.has(norm) || /^HTTP_\d{3}$/.test(norm);
}

/**
 * Strips Python tracebacks, JS stack frames, and raw exception location lines so UI alerts
 * never leak internal file paths or stack traces.
 */
function sanitizeMessage(raw: string | null | undefined): string {
  if (!raw) return "";
  const lines = raw.split(/\r?\n/);
  const kept: string[] = [];
  for (const line of lines) {
    if (STACK_LINE_RE.test(line)) {
      break;
    }
    const trimmed = line.trim();
    if (trimmed) {
      kept.push(trimmed);
    }
  }
  const joined = kept.join(" ").replace(/\s+/g, " ").trim();
  // Guard against single-line inline JS/Python stack fragments
  const cutIdx = joined.search(
    /\s+(Traceback \(most recent call last\)|at\s+[^\s]+\s+\([^)]+:\d+:\d+\))/
  );
  const clean = cutIdx >= 0 ? joined.slice(0, cutIdx).trim() : joined;
  return clean.slice(0, 400);
}

function extractCodesFromText(text: string): string[] {
  const found: string[] = [];
  const prefixMatch = text.match(CODE_PREFIX_RE);
  if (prefixMatch?.[1]) {
    found.push(prefixMatch[1].toUpperCase());
  }
  DICT_CODE_RE.lastIndex = 0;
  let dictMatch: RegExpExecArray | null = DICT_CODE_RE.exec(text);
  while (dictMatch !== null) {
    if (dictMatch[1]) {
      found.push(dictMatch[1].toUpperCase());
    }
    dictMatch = DICT_CODE_RE.exec(text);
  }
  const normalized = text.trim().toUpperCase();
  if (/^[A-Z][A-Z0-9_]{3,}$/.test(normalized)) {
    found.push(normalized);
  }
  return found;
}

function pickBestCode(candidates: string[]): string | null {
  if (candidates.length === 0) return null;
  for (const candidate of candidates) {
    if (candidate in KNOWN_ERROR_CATALOG) {
      return candidate;
    }
  }
  for (const candidate of candidates) {
    if (!isGenericCode(candidate)) {
      return candidate;
    }
  }
  return candidates[0] ?? null;
}

function collectFromObject(
  obj: Record<string, unknown>,
  codes: string[],
  messages: string[]
): void {
  if (typeof obj.code === "string" && obj.code.trim()) {
    codes.push(obj.code.trim().toUpperCase());
  }
  if (typeof obj.message === "string" && obj.message.trim()) {
    messages.push(obj.message);
    codes.push(...extractCodesFromText(obj.message));
  }
  if (Array.isArray(obj.reasons)) {
    for (const reason of obj.reasons) {
      if (reason && typeof reason === "object") {
        collectFromObject(reason as Record<string, unknown>, codes, messages);
      }
    }
  }
  if (Array.isArray(obj.details)) {
    for (const item of obj.details) {
      if (typeof item === "string") {
        messages.push(item);
        codes.push(...extractCodesFromText(item));
      } else if (item && typeof item === "object") {
        collectFromObject(item as Record<string, unknown>, codes, messages);
      }
    }
  }
  if (obj.error && typeof obj.error === "object" && !Array.isArray(obj.error)) {
    collectFromObject(obj.error as Record<string, unknown>, codes, messages);
  }
  if (typeof obj.detail === "string" && obj.detail.trim()) {
    messages.push(obj.detail);
    codes.push(...extractCodesFromText(obj.detail));
  } else if (Array.isArray(obj.detail)) {
    for (const entry of obj.detail) {
      if (typeof entry === "string") {
        messages.push(entry);
        codes.push(...extractCodesFromText(entry));
      } else if (entry && typeof entry === "object") {
        const rec = entry as Record<string, unknown>;
        if (typeof rec.msg === "string") {
          messages.push(rec.msg);
          codes.push(...extractCodesFromText(rec.msg));
        }
        if (typeof rec.code === "string") {
          codes.push(rec.code.trim().toUpperCase());
        }
      }
    }
  } else if (obj.detail && typeof obj.detail === "object") {
    collectFromObject(obj.detail as Record<string, unknown>, codes, messages);
  }
}

function collectCandidates(input: unknown): { codes: string[]; rawMessage: string } {
  const codes: string[] = [];
  const messages: string[] = [];

  if (typeof input === "string") {
    messages.push(input);
    codes.push(...extractCodesFromText(input));
  } else if (input instanceof ApiHttpError) {
    if (input.code) codes.push(input.code.toUpperCase());
    if (input.message) {
      messages.push(input.message);
      codes.push(...extractCodesFromText(input.message));
    }
    if (input.body) {
      collectFromObject(input.body, codes, messages);
    }
  } else if (input instanceof Error) {
    if (input.message) {
      messages.push(input.message);
      codes.push(...extractCodesFromText(input.message));
    }
  } else if (input && typeof input === "object") {
    collectFromObject(input as Record<string, unknown>, codes, messages);
  }

  return { codes, rawMessage: messages.join(" ") };
}

/**
 * Extracts the most specific backend domain error code from an `ApiHttpError`,
 * raw `{ error: { code, message } }` / `{ detail: "CODE: ..." }` body, `Error`, or string.
 */
export function extractApiErrorCode(err: unknown): string | null {
  const { codes } = collectCandidates(err);
  return pickBestCode(codes);
}

/**
 * Maps any backend error code, `ApiHttpError`, offline/timeout error, or response body
 * into a safe, user-facing `{ code, title, message, action }` descriptor without leaking stack traces.
 */
export function describeApiError(
  codeOrErr: unknown,
  fallbackMessage = "The request could not be completed."
): ApiErrorDescriptor {
  if (isTimeoutError(codeOrErr)) {
    return {
      code: "REQUEST_TIMEOUT",
      title: "Request Timed Out",
      message: "The server took too long to respond.",
      action: "Verify the backend service is responsive and retry.",
    };
  }
  if (
    codeOrErr instanceof ApiOfflineError ||
    (codeOrErr instanceof Error && codeOrErr.message.startsWith("OFFLINE:"))
  ) {
    return {
      code: "OFFLINE",
      title: "Can't Reach the Server",
      message:
        sanitizeMessage(codeOrErr.message.replace(/^OFFLINE:\s*/i, "")) ||
        "The backend service is currently unreachable.",
      action: "Check your connection and retry once the server is back online.",
    };
  }

  const { codes, rawMessage } = collectCandidates(codeOrErr);
  const code = pickBestCode(codes);

  if (code && code in KNOWN_ERROR_CATALOG) {
    const entry = KNOWN_ERROR_CATALOG[code];
    let message = entry.message;

    if (code === "ATTENDANCE_MONTH_LOCKED") {
      const monthMatch = rawMessage.match(LOCKED_MONTH_RE);
      if (monthMatch?.[1]) {
        message = `Attendance for ${monthMatch[1]} is locked for payroll and cannot be edited directly.`;
      }
    }

    return {
      code,
      title: entry.title,
      message,
      action: entry.action,
    };
  }

  const cleanServerMsg = sanitizeMessage(rawMessage);
  const resolvedMessage = cleanServerMsg || fallbackMessage;

  return {
    code,
    title: code && !isGenericCode(code) ? `Error (${code})` : "Request Failed",
    message:
      code && !resolvedMessage.includes(code) && !isGenericCode(code)
        ? `${resolvedMessage} (${code})`
        : resolvedMessage,
    action: null,
  };
}

/**
 * Formats an `ApiErrorDescriptor` into a concise single-string message suitable for toasts
 * or compact inline alerts.
 */
export function formatApiErrorMessage(
  codeOrErr: unknown,
  fallbackMessage = "The request could not be completed."
): string {
  const desc = describeApiError(codeOrErr, fallbackMessage);
  return desc.action ? `${desc.message} ${desc.action}` : desc.message;
}
