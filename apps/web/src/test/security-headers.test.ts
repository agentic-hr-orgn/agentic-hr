import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildCsp,
  buildSecurityHeaders,
  extractClerkAccountsPortalHost,
  extractClerkFrontendHost,
} from "../../security-headers.mjs";
import { POST as postCspReport } from "@/app/api/csp-report/route";

describe("security-headers P2-07 CSP & Clerk host extraction", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
  });

  it("extracts Clerk frontend host from pk_test_ and pk_live_ keys and handles invalid keys safely", () => {
    const sampleDevKey = "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA";
    expect(extractClerkFrontendHost(sampleDevKey)).toBe(
      "https://sincere-escargot-959.clerk.accounts.dev"
    );

    const livePayload = Buffer.from("clerk.acme-hr.com$", "utf8").toString("base64");
    expect(extractClerkFrontendHost(`pk_live_${livePayload}`)).toBe("https://clerk.acme-hr.com");

    expect(extractClerkFrontendHost(undefined)).toBeNull();
    expect(extractClerkFrontendHost(null)).toBeNull();
    expect(extractClerkFrontendHost("")).toBeNull();
    expect(extractClerkFrontendHost("   ")).toBeNull();
    expect(extractClerkFrontendHost("pk_test_not-valid-hostname!")).toBeNull();
    expect(extractClerkFrontendHost("placeholder_key")).toBeNull();
  });

  it("builds production CSP without unsafe-eval and emits upgrade-insecure-requests only in enforce mode", () => {
    const sampleKey = "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA";

    const reportOnlyCsp = buildCsp({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example/v1",
      clerkPublishableKey: sampleKey,
      mode: "report-only",
    });

    expect(reportOnlyCsp).toContain("default-src 'self'");
    expect(reportOnlyCsp).toContain("frame-ancestors 'none'");
    expect(reportOnlyCsp).toContain("object-src 'none'");
    expect(reportOnlyCsp).toContain("report-uri /api/csp-report");
    expect(reportOnlyCsp).toContain("https://sincere-escargot-959.clerk.accounts.dev");
    expect(reportOnlyCsp).toContain("https://sincere-escargot-959.accounts.dev");
    expect(reportOnlyCsp).toContain("https://challenges.cloudflare.com");
    expect(reportOnlyCsp).toContain("https://cdn.protect.clerk.com");
    expect(reportOnlyCsp).toContain("https://img.clerk.com");
    expect(reportOnlyCsp).toContain("https://clerk-telemetry.com");
    expect(reportOnlyCsp).toContain("https://api.agentic-hr.example");
    expect(reportOnlyCsp).not.toContain("*");
    expect(reportOnlyCsp).not.toContain("'unsafe-eval'");
    expect(reportOnlyCsp).not.toContain("upgrade-insecure-requests");

    const scriptDirective = reportOnlyCsp
      .split(";")
      .map((d) => d.trim())
      .find((d) => d.startsWith("script-src "));
    expect(scriptDirective).toContain("https://cdn.protect.clerk.com");

    const connectDirective = reportOnlyCsp
      .split(";")
      .map((d) => d.trim())
      .find((d) => d.startsWith("connect-src "));
    expect(connectDirective).toContain("https://sincere-escargot-959.accounts.dev");

    // Live custom domains must not derive an .accounts.dev origin
    const livePayload = Buffer.from("clerk.acme-hr.com$", "utf8").toString("base64");
    const liveCsp = buildCsp({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
      clerkPublishableKey: `pk_live_${livePayload}`,
      mode: "enforce",
    });
    expect(liveCsp).toContain("https://cdn.protect.clerk.com");
    expect(liveCsp).toContain("https://clerk.acme-hr.com");
    expect(liveCsp).not.toContain(".accounts.dev");
    expect(liveCsp).not.toContain("*");
    expect(extractClerkAccountsPortalHost("https://clerk.acme-hr.com")).toBeNull();
    expect(extractClerkAccountsPortalHost("https://sincere-escargot-959.clerk.accounts.dev")).toBe(
      "https://sincere-escargot-959.accounts.dev"
    );
    expect(
      extractClerkAccountsPortalHost("http://sincere-escargot-959.clerk.accounts.dev")
    ).toBeNull();

    const enforceCsp = buildCsp({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
      clerkPublishableKey: sampleKey,
      mode: "enforce",
    });
    expect(enforceCsp).toContain("upgrade-insecure-requests");
    expect(enforceCsp).not.toContain("'unsafe-eval'");

    const devEnforceCsp = buildCsp({
      isProduction: false,
      apiUrl: "http://localhost:8000",
      clerkPublishableKey: sampleKey,
      mode: "enforce",
    });
    expect(devEnforceCsp).toContain("'unsafe-eval'");
    expect(devEnforceCsp).not.toContain("upgrade-insecure-requests");

    const devReportOnlyCsp = buildCsp({
      isProduction: false,
      apiUrl: "http://localhost:8000",
      clerkPublishableKey: sampleKey,
      mode: "report-only",
    });
    expect(devReportOnlyCsp).toContain("'unsafe-eval'");
    expect(devReportOnlyCsp).not.toContain("upgrade-insecure-requests");
  });

  it("defaults to report-only in dev and prod when CSP_MODE is unset and honors explicit CSP_MODE", () => {
    vi.stubEnv("CSP_MODE", "");
    const defaultProdHeaders = buildSecurityHeaders({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
    });
    expect(
      defaultProdHeaders.find((h) => h.key === "Content-Security-Policy-Report-Only")
    ).toBeDefined();
    expect(defaultProdHeaders.find((h) => h.key === "Content-Security-Policy")).toBeUndefined();

    const defaultDevHeaders = buildSecurityHeaders({
      isProduction: false,
      apiUrl: "http://localhost:8000",
    });
    expect(
      defaultDevHeaders.find((h) => h.key === "Content-Security-Policy-Report-Only")
    ).toBeDefined();

    vi.stubEnv("CSP_MODE", "enforce");
    const envEnforceHeaders = buildSecurityHeaders({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
    });
    expect(envEnforceHeaders.find((h) => h.key === "Content-Security-Policy")).toBeDefined();
    expect(
      envEnforceHeaders.find((h) => h.key === "Content-Security-Policy-Report-Only")
    ).toBeUndefined();
  });

  it("selects report-only vs enforce header names and throws when mode=off in production", () => {
    const reportOnlyHeaders = buildSecurityHeaders({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
      mode: "report-only",
    });
    expect(
      reportOnlyHeaders.find((h) => h.key === "Content-Security-Policy-Report-Only")
    ).toBeDefined();
    expect(reportOnlyHeaders.find((h) => h.key === "Content-Security-Policy")).toBeUndefined();
    expect(reportOnlyHeaders.find((h) => h.key === "Strict-Transport-Security")).toBeDefined();

    const enforceHeaders = buildSecurityHeaders({
      isProduction: true,
      apiUrl: "https://api.agentic-hr.example",
      mode: "enforce",
    });
    expect(enforceHeaders.find((h) => h.key === "Content-Security-Policy")).toBeDefined();
    expect(
      enforceHeaders.find((h) => h.key === "Content-Security-Policy-Report-Only")
    ).toBeUndefined();

    expect(() =>
      buildSecurityHeaders({
        isProduction: true,
        apiUrl: "https://api.agentic-hr.example",
        mode: "off",
      })
    ).toThrow(/CSP_MODE=off/i);

    const devOffHeaders = buildSecurityHeaders({
      isProduction: false,
      apiUrl: "http://localhost:8000",
      mode: "off",
    });
    expect(devOffHeaders.find((h) => h.key === "X-Frame-Options")).toBeDefined();
    expect(devOffHeaders.find((h) => h.key.startsWith("Content-Security-Policy"))).toBeUndefined();
  });
});

describe("POST /api/csp-report", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("accepts valid legacy csp-report, strips query/path to origin-only log, and returns 204", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    const req = new Request("http://localhost:3000/api/csp-report", {
      method: "POST",
      headers: {
        "content-type": "application/csp-report",
        cookie: "session=secret-cookie-should-never-be-logged",
      },
      body: JSON.stringify({
        "csp-report": {
          "document-uri": "https://app.example.com/employees?secret=pii",
          "violated-directive": "script-src-elem",
          "effective-directive": "script-src",
          "blocked-uri": "https://evil.example/inject.js?token=abc123",
          disposition: "report",
        },
      }),
    });

    const res = await postCspReport(req);
    expect(res.status).toBe(204);
    expect(warnSpy).toHaveBeenCalledTimes(1);

    const logged = String(warnSpy.mock.calls[0]?.[1] ?? "");
    const parsedLog = JSON.parse(logged) as Record<string, string>;
    expect(parsedLog).toEqual({
      violatedDirective: "script-src-elem",
      effectiveDirective: "script-src",
      blockedOrigin: "https://evil.example",
      disposition: "report",
    });
    expect(logged).not.toContain("token=abc123");
    expect(logged).not.toContain("inject.js");
    expect(logged).not.toContain("secret-cookie");
  });

  it("accepts Reporting API application/reports+json array payloads", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    const req = new Request("http://localhost:3000/api/csp-report", {
      method: "POST",
      headers: { "content-type": "application/reports+json" },
      body: JSON.stringify([
        {
          type: "csp-violation",
          body: {
            effectiveDirective: "connect-src",
            blockedURL: "https://telemetry.other.example/collect?id=99",
            disposition: "enforce",
          },
        },
      ]),
    });

    const res = await postCspReport(req);
    expect(res.status).toBe(204);
    expect(warnSpy).toHaveBeenCalledTimes(1);
    const parsedLog = JSON.parse(String(warnSpy.mock.calls[0]?.[1] ?? "")) as Record<
      string,
      string
    >;
    expect(parsedLog.blockedOrigin).toBe("https://telemetry.other.example");
    expect(parsedLog.effectiveDirective).toBe("connect-src");
  });

  it("returns 413 when payload exceeds 16 KB (by Content-Length or actual body size)", async () => {
    const oversizedBody = JSON.stringify({
      "csp-report": {
        "violated-directive": "script-src",
        "blocked-uri": `https://evil.example/${"a".repeat(17000)}`,
      },
    });

    const streamReq = new Request("http://localhost:3000/api/csp-report", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: oversizedBody,
    });
    const streamRes = await postCspReport(streamReq);
    expect(streamRes.status).toBe(413);

    const headerReq = new Request("http://localhost:3000/api/csp-report", {
      method: "POST",
      headers: {
        "content-type": "application/csp-report",
        "content-length": "20000",
      },
      body: JSON.stringify({ "csp-report": {} }),
    });
    const headerRes = await postCspReport(headerReq);
    expect(headerRes.status).toBe(413);
  });

  it("returns 400 on malformed JSON payloads", async () => {
    const req = new Request("http://localhost:3000/api/csp-report", {
      method: "POST",
      headers: { "content-type": "application/csp-report" },
      body: "{not-valid-json",
    });

    const res = await postCspReport(req);
    expect(res.status).toBe(400);
  });
});
