import type { ConsoleMessage, Page, Request, Response } from "@playwright/test";
import { E2E_API_URL } from "./data";

export type UrlMatcher = string | RegExp;

interface ExpectedStatusEntry {
  matcher: UrlMatcher;
  status: number;
  hits: number;
}

interface CspViolationPayload {
  violatedDirective: string;
  effectiveDirective: string;
  blockedURI: string;
  sourceFile: string;
}

/**
 * Matches ONLY Clerk Bot Protection's random per-load nonce probe documented in
 * `apps/web/security-headers.mjs` (Prompt 6.2 zero-wildcard CSP note).
 * All first-party and all other third-party CSP violations MUST still fail.
 */
function isKnownClerkProtectProbeCsp(
  directive: string,
  blockedUri: string,
  sourceFile: string
): boolean {
  const dir = directive.trim().toLowerCase();
  if (!dir.startsWith("connect-src")) {
    return false;
  }
  const blockedMatches =
    /^https:\/\/[a-z0-9-]+\.client\.protect\.clerk\.com(?::\d+)?(?:\/ins_[A-Za-z0-9]+(?:\/c\/[^/]+)?\/probe)?(?:[/?#]|$)/i.test(
      blockedUri.trim()
    );
  const sourceMatches = /^https:\/\/cdn\.protect\.clerk\.com\/ins_[A-Za-z0-9]+\//i.test(
    sourceFile.trim()
  );
  return blockedMatches && sourceMatches;
}

function isKnownClerkProtectProbeReport(postData: string | null): boolean {
  if (!postData) {
    return false;
  }
  try {
    const parsed = JSON.parse(postData) as Record<string, unknown>;
    const report =
      parsed && typeof parsed["csp-report"] === "object" && parsed["csp-report"] !== null
        ? (parsed["csp-report"] as Record<string, unknown>)
        : parsed;
    const directive = String(report["effective-directive"] ?? report["violated-directive"] ?? "");
    const blockedUri = String(report["blocked-uri"] ?? "");
    const sourceFile = String(report["source-file"] ?? "");
    return isKnownClerkProtectProbeCsp(directive, blockedUri, sourceFile);
  } catch {
    return false;
  }
}

interface GuardState {
  pageErrors: string[];
  consoleErrors: string[];
  apiServerErrors: string[];
  unexpectedApiClientErrors: string[];
  failedRequests: string[];
  cspViolations: string[];
  expectedStatuses: ExpectedStatusEntry[];
  matchedConsoleStatuses: Set<number>;
  installed: boolean;
}

const guardRegistry = new WeakMap<Page, GuardState>();

function matchesUrl(url: string, matcher: UrlMatcher): boolean {
  return typeof matcher === "string" ? url.includes(matcher) : matcher.test(url);
}

function isApiUrl(url: string): boolean {
  return url.startsWith(E2E_API_URL) || url.includes("/api/");
}

function isBenignAbortFailure(request: Request): boolean {
  const errText = request.failure()?.errorText || "";
  return errText.includes("ERR_ABORTED") || errText.includes("NS_BINDING_ABORTED");
}

function getOrCreateState(page: Page): GuardState {
  let state = guardRegistry.get(page);
  if (!state) {
    state = {
      pageErrors: [],
      consoleErrors: [],
      apiServerErrors: [],
      unexpectedApiClientErrors: [],
      failedRequests: [],
      cspViolations: [],
      expectedStatuses: [],
      matchedConsoleStatuses: new Set<number>(),
      installed: false,
    };
    guardRegistry.set(page, state);
  }
  return state;
}

/**
 * Explicitly declares an expected 4xx HTTP status for a specific test assertion.
 * Every declared entry MUST be observed at least once before teardown.
 */
export function expectApiStatus(page: Page, matcher: UrlMatcher, status: number): void {
  if (status < 400 || status >= 500) {
    throw new Error(
      `expectApiStatus only permits explicit 4xx expectations (received HTTP ${status}).`
    );
  }
  const state = getOrCreateState(page);
  state.expectedStatuses.push({ matcher, status, hits: 0 });
}

function parseBrowserFailedResourceStatus(text: string): number | null {
  const match = /the server responded with a status of (\d{3})\b/i.exec(text);
  if (!match) {
    return null;
  }
  const parsed = Number(match[1]);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * Installs strict console, pageerror, API status, network failure, and CSP violation
 * monitoring on a Playwright Page. Safe to invoke multiple times on the same page.
 */
export async function installConsoleAndNetworkGuard(page: Page): Promise<void> {
  const state = getOrCreateState(page);
  if (state.installed) {
    return;
  }
  state.installed = true;

  await page.addInitScript(() => {
    const key = "__e2eCspViolations";
    const win = window as unknown as Record<string, unknown>;
    if (!Array.isArray(win[key])) {
      win[key] = [];
    }
    document.addEventListener("securitypolicyviolation", (event) => {
      const list = win[key];
      if (Array.isArray(list)) {
        list.push({
          violatedDirective: event.violatedDirective || "",
          effectiveDirective: event.effectiveDirective || "",
          blockedURI: event.blockedURI || "",
          sourceFile: event.sourceFile || "",
        });
      }
    });
  });

  page.on("pageerror", (error: Error) => {
    state.pageErrors.push(error.stack || error.message);
  });

  page.on("response", (response: Response) => {
    const url = response.url();
    const status = response.status();
    if (url.includes("/api/csp-report") && response.request().method() === "POST") {
      if (isKnownClerkProtectProbeReport(response.request().postData())) {
        return;
      }
      state.cspViolations.push(`POST ${url} emitted CSP report (HTTP ${status})`);
      return;
    }
    if (!isApiUrl(url)) {
      return;
    }
    if (status >= 500) {
      state.apiServerErrors.push(`${response.request().method()} ${url} -> HTTP ${status}`);
      return;
    }
    if (status >= 400) {
      const matched = state.expectedStatuses.find(
        (entry) => entry.status === status && matchesUrl(url, entry.matcher)
      );
      if (matched) {
        matched.hits += 1;
        state.matchedConsoleStatuses.add(status);
      } else {
        state.unexpectedApiClientErrors.push(
          `${response.request().method()} ${url} -> unexpected HTTP ${status}`
        );
      }
    }
  });

  page.on("requestfailed", (request: Request) => {
    const url = request.url();
    if (!isApiUrl(url) || isBenignAbortFailure(request)) {
      return;
    }
    state.failedRequests.push(
      `${request.method()} ${url} failed: ${request.failure()?.errorText || "unknown"}`
    );
  });

  page.on("console", (msg: ConsoleMessage) => {
    if (msg.type() !== "error") {
      return;
    }
    const text = msg.text();
    const resourceStatus = parseBrowserFailedResourceStatus(text);
    if (resourceStatus !== null && state.matchedConsoleStatuses.has(resourceStatus)) {
      return;
    }
    const loc = msg.location()?.url ? ` (${msg.location().url})` : "";
    state.consoleErrors.push(`${text}${loc}`);
  });
}

/**
 * Verifies zero unexpected errors, failed API requests, 5xx/undeclared 4xx responses,
 * CSP violations, and confirms every explicit expectApiStatus() declaration fired.
 */
export async function assertNoGuardViolations(page: Page, contextLabel = "page"): Promise<void> {
  const state = guardRegistry.get(page);
  if (!state) {
    return;
  }

  if (!page.isClosed()) {
    try {
      const domViolations = await page.evaluate(() => {
        const list = (window as unknown as Record<string, unknown>).__e2eCspViolations;
        return Array.isArray(list) ? (list as CspViolationPayload[]) : [];
      });
      for (const v of domViolations) {
        const directive = v.effectiveDirective || v.violatedDirective;
        if (isKnownClerkProtectProbeCsp(directive, v.blockedURI, v.sourceFile)) {
          continue;
        }
        state.cspViolations.push(
          `securitypolicyviolation: directive=${directive} blocked=${v.blockedURI} source=${v.sourceFile}`
        );
      }
    } catch {
      // Page may have navigated or closed during teardown; listener checks still apply.
    }
  }

  const unconsumed = state.expectedStatuses
    .filter((entry) => entry.hits === 0)
    .map(
      (entry) => `Expected HTTP ${entry.status} matching ${String(entry.matcher)} never occurred`
    );

  const allFailures: string[] = [];
  if (state.pageErrors.length > 0) {
    allFailures.push(
      `pageerror (${state.pageErrors.length}):\n  - ${state.pageErrors.join("\n  - ")}`
    );
  }
  if (state.consoleErrors.length > 0) {
    allFailures.push(
      `console.error (${state.consoleErrors.length}):\n  - ${state.consoleErrors.join("\n  - ")}`
    );
  }
  if (state.apiServerErrors.length > 0) {
    allFailures.push(
      `API 5xx (${state.apiServerErrors.length}):\n  - ${state.apiServerErrors.join("\n  - ")}`
    );
  }
  if (state.unexpectedApiClientErrors.length > 0) {
    allFailures.push(
      `Unexpected API 4xx (${state.unexpectedApiClientErrors.length}):\n  - ${state.unexpectedApiClientErrors.join("\n  - ")}`
    );
  }
  if (state.failedRequests.length > 0) {
    allFailures.push(
      `Failed API requests (${state.failedRequests.length}):\n  - ${state.failedRequests.join("\n  - ")}`
    );
  }
  if (state.cspViolations.length > 0) {
    allFailures.push(
      `CSP violations (${state.cspViolations.length}):\n  - ${state.cspViolations.join("\n  - ")}`
    );
  }
  if (unconsumed.length > 0) {
    allFailures.push(
      `Unconsumed expectApiStatus (${unconsumed.length}):\n  - ${unconsumed.join("\n  - ")}`
    );
  }

  if (allFailures.length > 0) {
    throw new Error(
      `Console/Network/CSP guard failed for [${contextLabel}]:\n${allFailures.join("\n")}`
    );
  }
}
