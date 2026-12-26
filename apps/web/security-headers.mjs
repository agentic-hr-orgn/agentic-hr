const CLERK_KEY_PATTERN = /^pk_(?:test|live)_([A-Za-z0-9+/=_-]+)$/;
const HOSTNAME_PATTERN =
  /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;

const ALLOWED_CSP_MODES = new Set(["report-only", "enforce", "off"]);

/**
 * Extracts the Clerk frontend API origin (https://<host>) from a Clerk publishable key.
 * Gracefully returns null for missing, blank, placeholder, or malformed keys.
 * @param {string | null | undefined} publishableKey
 * @returns {string | null}
 */
export function extractClerkFrontendHost(publishableKey) {
  if (typeof publishableKey !== "string") {
    return null;
  }
  const trimmed = publishableKey.trim();
  if (!trimmed) {
    return null;
  }
  const match = CLERK_KEY_PATTERN.exec(trimmed);
  if (!match) {
    return null;
  }
  const rawBase64 = match[1].replace(/-/g, "+").replace(/_/g, "/");
  const paddedBase64 = rawBase64.padEnd(Math.ceil(rawBase64.length / 4) * 4, "=");

  let decoded = "";
  try {
    decoded = Buffer.from(paddedBase64, "base64").toString("utf8");
  } catch {
    return null;
  }

  const host = decoded.replace(/\$$/, "").trim().toLowerCase();
  if (!host || host.length > 253 || !HOSTNAME_PATTERN.test(host)) {
    return null;
  }

  try {
    const parsed = new URL(`https://${host}`);
    if (parsed.hostname.toLowerCase() !== host) {
      return null;
    }
    return parsed.origin;
  } catch {
    return null;
  }
}

/**
 * Derives the deterministic Clerk Account Portal origin (https://<slug>.accounts.dev)
 * from a dev Clerk Frontend API origin (https://<slug>.clerk.accounts.dev).
 * Returns null for custom production domains or invalid origins (zero wildcards).
 * @param {string | null | undefined} clerkFrontendOrigin
 * @returns {string | null}
 */
export function extractClerkAccountsPortalHost(clerkFrontendOrigin) {
  if (typeof clerkFrontendOrigin !== "string" || !clerkFrontendOrigin.trim()) {
    return null;
  }
  try {
    const parsed = new URL(clerkFrontendOrigin.trim());
    if (parsed.protocol !== "https:") {
      return null;
    }
    const hostname = parsed.hostname.toLowerCase();
    const suffix = ".clerk.accounts.dev";
    if (!hostname.endsWith(suffix)) {
      return null;
    }
    const slug = hostname.slice(0, -suffix.length);
    if (!slug || slug.includes(".")) {
      return null;
    }
    const portalHost = `${slug}.accounts.dev`;
    if (!HOSTNAME_PATTERN.test(portalHost)) {
      return null;
    }
    return new URL(`https://${portalHost}`).origin;
  } catch {
    return null;
  }
}

/**
 * Extracts a safe http/https origin from an API URL without throwing.
 * @param {string | null | undefined} apiUrl
 * @returns {string | null}
 */
function extractHttpOrigin(apiUrl) {
  if (typeof apiUrl !== "string" || !apiUrl.trim()) {
    return null;
  }
  try {
    const parsed = new URL(apiUrl.trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return parsed.origin;
  } catch {
    return null;
  }
}

/**
 * Builds the Content-Security-Policy directive string.
 * @param {{
 *   isProduction?: boolean;
 *   apiUrl?: string | null;
 *   clerkPublishableKey?: string | null;
 *   mode?: string | null;
 * }} [options]
 * @returns {string}
 */
export function buildCsp({
  isProduction = false,
  apiUrl = undefined,
  clerkPublishableKey = undefined,
  mode = "report-only",
} = {}) {
  const normalizedMode = (mode ?? "report-only").trim().toLowerCase();
  if (!ALLOWED_CSP_MODES.has(normalizedMode)) {
    throw new Error(
      `Invalid CSP_MODE "${normalizedMode}" -- expected "report-only", "enforce", or "off".`
    );
  }
  if (normalizedMode === "off") {
    if (isProduction) {
      throw new Error("Unsafe CSP config -- CSP_MODE=off is forbidden when NODE_ENV=production.");
    }
    return "";
  }

  const clerkHost = extractClerkFrontendHost(clerkPublishableKey);
  const clerkAccountsPortalHost = extractClerkAccountsPortalHost(clerkHost);
  const apiOrigin = extractHttpOrigin(apiUrl);

  const scriptSrc = ["'self'", "'unsafe-inline'"];
  if (!isProduction) {
    scriptSrc.push("'unsafe-eval'");
  }
  if (clerkHost) {
    scriptSrc.push(clerkHost);
  }
  scriptSrc.push("https://challenges.cloudflare.com", "https://cdn.protect.clerk.com");

  const connectSrc = ["'self'"];
  if (apiOrigin) {
    connectSrc.push(apiOrigin);
  }
  if (clerkHost) {
    connectSrc.push(clerkHost);
  }
  if (clerkAccountsPortalHost) {
    connectSrc.push(clerkAccountsPortalHost);
  }
  connectSrc.push("https://clerk-telemetry.com");

  const directives = [
    "default-src 'self'",
    `script-src ${scriptSrc.join(" ")}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https://img.clerk.com",
    "font-src 'self' data:",
    `connect-src ${connectSrc.join(" ")}`,
    "frame-src https://challenges.cloudflare.com",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ];

  // W3C CSP3: upgrade-insecure-requests is ignored/warned inside Content-Security-Policy-Report-Only
  if (isProduction && normalizedMode === "enforce") {
    directives.push("upgrade-insecure-requests");
  }

  directives.push("report-uri /api/csp-report");
  return directives.join("; ");
}

/**
 * Builds the full HTTP security header list for Next.js responses.
 * @param {{
 *   isProduction?: boolean;
 *   apiUrl?: string | null;
 *   clerkPublishableKey?: string | null;
 *   mode?: string | null;
 * }} [options]
 * @returns {Array<{ key: string; value: string }>}
 */
export function buildSecurityHeaders({
  isProduction = false,
  apiUrl = undefined,
  clerkPublishableKey = undefined,
  mode = undefined,
} = {}) {
  // Keep report-only as default in both development and NODE_ENV=production until
  // Clerk Bot Protection stops probing random per-load nonce subdomains
  // (https://1-<nonce>-p.client.protect.clerk.com/<instance>/probe), which cannot
  // be allowlisted under the zero-wildcard CSP policy. Explicit CSP_MODE always wins.
  const effectiveMode = (
    mode?.trim() ||
    process.env.CSP_MODE?.trim() ||
    "report-only"
  ).toLowerCase();

  const headers = [
    { key: "X-Frame-Options", value: "DENY" },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
    ...(isProduction
      ? [
          {
            key: "Strict-Transport-Security",
            value: "max-age=63072000; includeSubDomains; preload",
          },
        ]
      : []),
  ];

  const csp = buildCsp({
    isProduction,
    apiUrl,
    clerkPublishableKey,
    mode: effectiveMode,
  });

  if (csp) {
    headers.push({
      key:
        effectiveMode === "enforce"
          ? "Content-Security-Policy"
          : "Content-Security-Policy-Report-Only",
      value: csp,
    });
  }

  return headers;
}
