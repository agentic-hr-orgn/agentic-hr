import {
  MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES,
  MAX_IMPORT_WORKBOOK_BYTES,
  MAX_UPLOAD_DOCUMENT_BYTES,
} from "@/lib/limits";

export type UploadErrorCode = "EMPTY" | "TOO_LARGE" | "TYPE_NOT_ALLOWED";

export type UploadValidationResult =
  { ok: true } | { ok: false; code: UploadErrorCode; message: string };

export interface UploadRuleSet {
  label: string;
  maxBytes: number;
  allowedExtensions: Readonly<Record<string, readonly string[]>>;
}

const DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
const XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

const DANGEROUS_DOUBLE_EXTENSIONS = new Set([
  ".exe",
  ".bat",
  ".cmd",
  ".sh",
  ".ps1",
  ".js",
  ".mjs",
  ".cjs",
  ".msi",
  ".vbs",
  ".scr",
  ".php",
  ".html",
  ".htm",
  ".svg",
  ".jar",
  ".dll",
  ".com",
]);

export const POLICY_UPLOAD_RULES: UploadRuleSet = {
  label: "policy document",
  maxBytes: MAX_UPLOAD_DOCUMENT_BYTES,
  allowedExtensions: {
    ".pdf": ["application/pdf"],
    ".docx": [DOCX_MIME],
    ".txt": ["text/plain"],
  },
};

export const EMPLOYEE_DOCUMENT_RULES: UploadRuleSet = {
  label: "employee document",
  maxBytes: MAX_UPLOAD_DOCUMENT_BYTES,
  allowedExtensions: {
    ".pdf": ["application/pdf"],
    ".png": ["image/png"],
    ".jpg": ["image/jpeg"],
    ".jpeg": ["image/jpeg"],
    ".docx": [DOCX_MIME],
  },
};

export const EMPLOYEE_IMPORT_RULES: UploadRuleSet = {
  label: "employee import workbook",
  maxBytes: MAX_IMPORT_WORKBOOK_BYTES,
  allowedExtensions: {
    ".xlsx": [XLSX_MIME],
  },
};

export const ATTENDANCE_IMPORT_RULES: UploadRuleSet = {
  label: "attendance import workbook",
  maxBytes: MAX_ATTENDANCE_IMPORT_WORKBOOK_BYTES,
  allowedExtensions: {
    ".xlsx": [XLSX_MIME],
  },
};

export function buildAcceptAttribute(rules: UploadRuleSet): string {
  return Object.keys(rules.allowedExtensions).join(",");
}

export function formatAllowedExtensions(rules: UploadRuleSet): string {
  return Object.keys(rules.allowedExtensions)
    .map((ext) => ext.slice(1).toUpperCase())
    .join(", ");
}

function formatMb(bytes: number): string {
  const mb = bytes / (1024 * 1024);
  return Number.isInteger(mb) ? `${mb} MB` : `${mb.toFixed(1)} MB`;
}

function extractBaseName(fileName: string): string {
  const parts = fileName.split(/[\\/]/);
  return (parts[parts.length - 1] ?? fileName).trim();
}

/**
 * Validates a single file before any API upload mutation executes.
 * Guards empty files, byte limits, case-insensitive extensions, executable/spoofed double
 * extensions (e.g. `.pdf.exe`), and non-empty MIME mismatches (allowing empty Windows `file.type`).
 */
export function validateUploadFile(file: File, rules: UploadRuleSet): UploadValidationResult {
  if (file.size <= 0) {
    return {
      ok: false,
      code: "EMPTY",
      message: `Selected ${rules.label} is empty (0 bytes).`,
    };
  }

  const baseName = extractBaseName(file.name);
  const dotParts = baseName.toLowerCase().split(".").filter(Boolean);
  if (dotParts.length < 2) {
    return {
      ok: false,
      code: "TYPE_NOT_ALLOWED",
      message: `Unsupported file '${file.name}'. Allowed formats: ${formatAllowedExtensions(rules)}.`,
    };
  }

  const finalExt = `.${dotParts[dotParts.length - 1]}`;
  const allowedMimes = rules.allowedExtensions[finalExt];

  // Reject executable or dangerous extensions anywhere in the trailing extension chain
  const extensionParts = dotParts.slice(1).map((p) => `.${p}`);
  if (
    !allowedMimes ||
    (extensionParts.length > 1 &&
      extensionParts.some((ext) => DANGEROUS_DOUBLE_EXTENSIONS.has(ext)))
  ) {
    return {
      ok: false,
      code: "TYPE_NOT_ALLOWED",
      message: `Unsupported file format '${file.name}'. Allowed formats: ${formatAllowedExtensions(rules)}.`,
    };
  }

  // Validate non-empty MIME type against extension allowlist (permit empty string on Windows)
  const cleanMime = (file.type || "").split(";")[0].trim().toLowerCase();
  if (cleanMime && !allowedMimes.includes(cleanMime)) {
    return {
      ok: false,
      code: "TYPE_NOT_ALLOWED",
      message: `File MIME type '${cleanMime}' does not match allowed type for '${finalExt}'.`,
    };
  }

  if (file.size > rules.maxBytes) {
    return {
      ok: false,
      code: "TOO_LARGE",
      message: `Selected ${rules.label} exceeds the ${formatMb(rules.maxBytes)} limit.`,
    };
  }

  return { ok: true };
}
