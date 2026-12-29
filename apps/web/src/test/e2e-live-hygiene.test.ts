import fs from "node:fs";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  E2E_IDENTITY_COOKIE_NAME,
  getE2eMockBearer,
  parseE2eIdentityCookie,
} from "@/lib/test-support/e2e-mock-auth";

const webRoot = path.resolve(import.meta.dirname, "../..");
const e2eRoot = path.join(webRoot, "e2e");
const liveDir = path.join(e2eRoot, "live");

function walkTsFiles(dir: string): string[] {
  if (!fs.existsSync(dir)) return [];
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkTsFiles(full));
    } else if (/\.ts$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

describe("P2-15 live E2E hygiene & cookie-based persona switching", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    document.cookie = `${E2E_IDENTITY_COOKIE_NAME}=; Max-Age=0; Path=/`;
  });

  it("bans page.route / context.route, disableRules, test.skip/fixme, and hardcoded temp paths in e2e/live", () => {
    const liveFiles = walkTsFiles(liveDir);
    expect(liveFiles.length).toBeGreaterThanOrEqual(5);

    for (const filePath of liveFiles) {
      const rel = path.relative(webRoot, filePath).replace(/\\/g, "/");
      const content = fs.readFileSync(filePath, "utf8");

      expect(content, `${rel} must not use page.route`).not.toMatch(/\bpage\.route\s*\(/);
      expect(content, `${rel} must not use context.route`).not.toMatch(/\bcontext\.route\s*\(/);
      expect(content, `${rel} must not use disableRules`).not.toMatch(/\bdisableRules\b/);
      expect(content, `${rel} must not use test.skip/fixme`).not.toMatch(
        /\btest\.(?:skip|fixme)\s*\(/
      );
      expect(content, `${rel} must not hardcode temp paths`).not.toMatch(
        /\/tmp\/|C:\\\\Temp|os\.tmpdir\s*\(/i
      );

      if (rel.endsWith(".spec.ts")) {
        expect(content, `${rel} must import shared console-guard fixtures`).toMatch(
          /from\s+["']\.\.\/support\/fixtures["']/
        );
      }
    }
  });

  it("bans disableRules and undocumented .exclude() calls across all e2e/ files", () => {
    const allFiles = walkTsFiles(e2eRoot);
    expect(allFiles.length).toBeGreaterThanOrEqual(10);

    for (const filePath of allFiles) {
      const rel = path.relative(webRoot, filePath).replace(/\\/g, "/");
      const content = fs.readFileSync(filePath, "utf8");

      expect(content, `${rel} must not use axe disableRules`).not.toMatch(/\bdisableRules\b/);
      if (rel !== "e2e/support/a11y.ts") {
        expect(content, `${rel} must not call .exclude() directly`).not.toMatch(/\.exclude\s*\(/);
      }
    }

    const a11ySource = fs.readFileSync(path.join(e2eRoot, "support", "a11y.ts"), "utf8");
    expect(a11ySource).toContain("getExclusionsForUrl");
  });

  it("verifies playwright.config.ts enforces CI hygiene flags and two-project architecture", () => {
    const cfg = fs.readFileSync(path.join(webRoot, "playwright.config.ts"), "utf8");
    expect(cfg).toContain("reuseExistingServer: !process.env.CI");
    expect(cfg).toContain("forbidOnly: !!process.env.CI");
    expect(cfg).toContain("workers: 1");
    expect(cfg).toContain('name: "mocked"');
    expect(cfg).toContain('name: "live"');
    expect(cfg).toContain("127.0.0.1");
    expect(cfg).toContain("gracefulShutdown");
    expect(cfg).toContain('"SIGTERM"');

    const apiScript = fs.readFileSync(path.join(webRoot, "scripts", "e2e-api.mjs"), "utf8");
    expect(apiScript).toMatch(/\bdetached\s*:\s*false\b/);
    expect(apiScript).not.toMatch(/process\.kill\s*\(\s*-/);
  });

  it("parseE2eIdentityCookie and getE2eMockBearer switch personas safely and fall back on malformed cookies", () => {
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_SUB", "env_sub_01");
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_ORG", "env_org_01");

    expect(getE2eMockBearer()).toBe("Bearer mock:env_sub_01:env_org_01");

    const encoded = encodeURIComponent(JSON.stringify({ sub: "sub_abc", org: "org_xyz" }));
    document.cookie = `${E2E_IDENTITY_COOKIE_NAME}=${encoded}; Path=/`;
    expect(parseE2eIdentityCookie(document.cookie)).toEqual({ sub: "sub_abc", org: "org_xyz" });
    expect(getE2eMockBearer()).toBe("Bearer mock:sub_abc:org_xyz");

    // Malformed JSON or unsafe colon segment falls back safely
    document.cookie = `${E2E_IDENTITY_COOKIE_NAME}=not-json; Path=/`;
    expect(parseE2eIdentityCookie(document.cookie)).toBeNull();
    expect(getE2eMockBearer()).toBe("Bearer mock:env_sub_01:env_org_01");

    const badSub = encodeURIComponent(JSON.stringify({ sub: "bad:sub", org: "org_ok" }));
    document.cookie = `${E2E_IDENTITY_COOKIE_NAME}=${badSub}; Path=/`;
    expect(parseE2eIdentityCookie(document.cookie)).toEqual({ sub: undefined, org: "org_ok" });
    expect(getE2eMockBearer()).toBe("Bearer mock:env_sub_01:org_ok");
  });
});
