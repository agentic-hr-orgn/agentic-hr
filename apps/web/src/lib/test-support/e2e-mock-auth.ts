/**
 * Test-only synthetic E2E mock bearer token builder.
 * Loaded strictly via dynamic import when NEXT_PUBLIC_E2E_MOCK_AUTH === "true"
 * so webpack dead-code-eliminates this module from production (.next) bundles.
 */

export const E2E_IDENTITY_COOKIE_NAME = "e2e_identity";

export interface E2eIdentityOverride {
  sub?: string;
  org?: string;
}

function isSafeTokenSegment(value: unknown): value is string {
  if (typeof value !== "string") {
    return false;
  }
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 160) {
    return false;
  }
  if (trimmed.includes(":") || /[\s\u0000-\u001f\u007f]/.test(trimmed)) {
    return false;
  }
  return true;
}

/**
 * Parses the optional browser `e2e_identity` cookie JSON (`{ sub, org }`).
 * Returns `null` when absent, malformed, or containing unsafe characters.
 */
export function parseE2eIdentityCookie(cookieString: string): E2eIdentityOverride | null {
  if (!cookieString) {
    return null;
  }
  const prefix = `${E2E_IDENTITY_COOKIE_NAME}=`;
  const parts = cookieString.split(";");
  let rawValue: string | null = null;
  for (const part of parts) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      rawValue = trimmed.slice(prefix.length);
      break;
    }
  }
  if (!rawValue) {
    return null;
  }

  let decoded = rawValue;
  try {
    decoded = decodeURIComponent(rawValue);
  } catch {
    return null;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(decoded);
  } catch {
    return null;
  }

  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return null;
  }

  const record = parsed as Record<string, unknown>;
  const sub = isSafeTokenSegment(record.sub) ? record.sub.trim() : undefined;
  const org = isSafeTokenSegment(record.org) ? record.org.trim() : undefined;
  if (!sub && !org) {
    return null;
  }
  return { sub, org };
}

export function getE2eMockBearer(): string {
  const cookieIdentity =
    typeof document !== "undefined" && typeof document.cookie === "string"
      ? parseE2eIdentityCookie(document.cookie)
      : null;

  const sub =
    cookieIdentity?.sub || process.env.NEXT_PUBLIC_E2E_MOCK_SUB?.trim() || "user_test_owner_01";
  const org =
    cookieIdentity?.org || process.env.NEXT_PUBLIC_E2E_MOCK_ORG?.trim() || "org_acme_tech_01";
  return `Bearer mock:${sub}:${org}`;
}

export const E2E_MOCK_BEARER: string = getE2eMockBearer();
