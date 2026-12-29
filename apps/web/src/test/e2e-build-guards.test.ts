import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NextFetchEvent, NextRequest } from "next/server";
import { assertSafeRuntimeAuthConfig } from "@/instrumentation";

const webRoot = path.resolve(import.meta.dirname, "../..");

describe("P3-05 & P2-23 build-time & runtime E2E guards", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it("assertSafeRuntimeAuthConfig rejects runtime E2E flags when isE2eBuild=false", () => {
    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: false,
        env: { PLAYWRIGHT: "true" },
      })
    ).toThrow(/Unsafe runtime auth config/i);

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: false,
        env: { ALLOW_E2E_AUTH_BYPASS: "true" },
      })
    ).toThrow(/Unsafe runtime auth config/i);

    // Tampered runtime NEXT_PUBLIC_E2E_MOCK_AUTH must NOT bypass baked isE2eBuild=false
    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: false,
        env: {
          NEXT_PUBLIC_E2E_MOCK_AUTH: "true",
          PLAYWRIGHT: "true",
          ALLOW_E2E_AUTH_BYPASS: "true",
        },
      })
    ).toThrow(/Unsafe runtime auth config/i);

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: false,
        env: {
          NODE_ENV: "production",
          NEXT_PUBLIC_API_URL: "https://api.agentic-hr.example",
        },
      })
    ).not.toThrow();
  });

  it("assertSafeRuntimeAuthConfig restricts isE2eBuild=true to localhost API URLs", () => {
    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: true,
        env: { NEXT_PUBLIC_API_URL: "https://api.example.com" },
      })
    ).toThrow(/localhost API targets/i);

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: true,
        env: { NEXT_PUBLIC_API_URL: "http://localhost:8000" },
      })
    ).not.toThrow();

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: true,
        env: { NEXT_PUBLIC_API_URL: "http://127.0.0.1:8000" },
      })
    ).not.toThrow();

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: true,
        env: { NEXT_PUBLIC_API_URL: "http://[::1]:8000" },
      })
    ).not.toThrow();

    expect(() =>
      assertSafeRuntimeAuthConfig({
        isE2eBuild: true,
        env: { NEXT_PUBLIC_API_URL: "" },
      })
    ).not.toThrow();
  });

  it("register() uses baked build-time flag and throws on unsafe PLAYWRIGHT env", async () => {
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "");
    vi.stubEnv("PLAYWRIGHT", "true");
    vi.resetModules();

    const instrumentation = await import("@/instrumentation");
    await expect(instrumentation.register()).rejects.toThrow(/Unsafe runtime auth config/i);
  });

  it("middleware E2E bypass is inert when NEXT_PUBLIC_E2E_MOCK_AUTH is unset even with runtime flags and x-e2e-test header", async () => {
    const clerkHandlerSpy = vi.fn().mockResolvedValue(new Response("clerk-auth", { status: 401 }));

    vi.doMock("@clerk/nextjs/server", () => ({
      clerkMiddleware: vi.fn(() => clerkHandlerSpy),
      createRouteMatcher: vi.fn(() => () => false),
    }));

    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "");
    vi.stubEnv("PLAYWRIGHT", "true");
    vi.stubEnv("ALLOW_E2E_AUTH_BYPASS", "true");
    vi.resetModules();

    const { default: middleware } = await import("@/middleware");
    const reqWithOne = new NextRequest("http://localhost:3000/employees", {
      headers: { "x-e2e-test": "1" },
    });
    const reqWithTrue = new NextRequest("http://localhost:3000/employees", {
      headers: { "x-e2e-test": "true" },
    });
    const reqWithCookie = new NextRequest("http://localhost:3000/employees", {
      headers: {
        cookie: `e2e_identity=${encodeURIComponent(JSON.stringify({ sub: "u1", org: "o1" }))}`,
      },
    });
    const fakeEvent = {} as unknown as NextFetchEvent;

    await middleware(reqWithOne, fakeEvent);
    await middleware(reqWithTrue, fakeEvent);
    await middleware(reqWithCookie, fakeEvent);

    expect(clerkHandlerSpy).toHaveBeenCalledTimes(3);
  });

  it("middleware E2E bypass activates only when build flag and both runtime flags are true", async () => {
    const clerkHandlerSpy = vi.fn().mockResolvedValue(new Response("clerk-auth", { status: 401 }));

    vi.doMock("@clerk/nextjs/server", () => ({
      clerkMiddleware: vi.fn(() => clerkHandlerSpy),
      createRouteMatcher: vi.fn(() => () => false),
    }));

    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "true");
    vi.stubEnv("PLAYWRIGHT", "true");
    vi.stubEnv("ALLOW_E2E_AUTH_BYPASS", "true");
    vi.resetModules();

    const { default: middleware } = await import("@/middleware");
    const fakeEvent = {} as unknown as NextFetchEvent;

    const authedRes = await middleware(
      new NextRequest("http://localhost:3000/employees", {
        headers: { "x-e2e-test": "true" },
      }),
      fakeEvent
    );
    expect(authedRes?.status).toBe(200);
    expect(clerkHandlerSpy).not.toHaveBeenCalled();

    const unauthedRes = await middleware(
      new NextRequest("http://localhost:3000/employees"),
      fakeEvent
    );
    expect(unauthedRes?.status).toBe(307);
    expect(unauthedRes?.headers.get("location")).toContain("/sign-in");
  });

  it("scan-bundle.mjs fails on forbidden tokens or missing static dir and passes on clean bundle fixtures", () => {
    const tmpBase = fs.mkdtempSync(path.join(os.tmpdir(), "scan-bundle-test-"));
    try {
      const dirtyDir = path.join(tmpBase, "dirty");
      fs.mkdirSync(path.join(dirtyDir, "static", "chunks"), { recursive: true });
      fs.writeFileSync(
        path.join(dirtyDir, "static", "chunks", "app.js"),
        'const tok = "Bearer mock:u:o"; const wd = navigator.webdriver; const b = getE2eMockBearer();',
        "utf8"
      );

      const dirtyRun = spawnSync(
        process.execPath,
        [path.join(webRoot, "scripts", "scan-bundle.mjs"), dirtyDir],
        { encoding: "utf8" }
      );
      expect(dirtyRun.status).toBe(1);
      expect(dirtyRun.stderr).toContain("Bearer mock:");
      expect(dirtyRun.stderr).toContain("navigator.webdriver");
      expect(dirtyRun.stderr).toContain("getE2eMockBearer");

      const emptyDir = path.join(tmpBase, "empty");
      fs.mkdirSync(emptyDir, { recursive: true });
      const missingStaticRun = spawnSync(
        process.execPath,
        [path.join(webRoot, "scripts", "scan-bundle.mjs"), emptyDir],
        { encoding: "utf8" }
      );
      expect(missingStaticRun.status).toBe(1);

      const cleanDir = path.join(tmpBase, "clean");
      fs.mkdirSync(path.join(cleanDir, "static", "chunks"), { recursive: true });
      fs.mkdirSync(path.join(cleanDir, "server"), { recursive: true });
      fs.writeFileSync(
        path.join(cleanDir, "static", "chunks", "main.js"),
        'console.log("clean production bundle");',
        "utf8"
      );
      fs.writeFileSync(
        path.join(cleanDir, "server", "app.js"),
        'export const status = "ok";',
        "utf8"
      );

      const cleanRun = spawnSync(
        process.execPath,
        [path.join(webRoot, "scripts", "scan-bundle.mjs"), cleanDir],
        { encoding: "utf8" }
      );
      expect(cleanRun.status).toBe(0);
      expect(cleanRun.stdout).toContain("0 forbidden patterns found");
    } finally {
      fs.rmSync(tmpBase, { recursive: true, force: true });
    }
  });

  it("assert-no-e2e-flags.mjs exits 1 when E2E flags are set and 0 when clean", () => {
    const scriptPath = path.join(webRoot, "scripts", "assert-no-e2e-flags.mjs");
    const cleanBaseEnv = { ...process.env };
    delete cleanBaseEnv.NEXT_PUBLIC_E2E_MOCK_AUTH;
    delete cleanBaseEnv.PLAYWRIGHT;
    delete cleanBaseEnv.ALLOW_E2E_AUTH_BYPASS;

    const cleanRun = spawnSync(process.execPath, [scriptPath], {
      env: cleanBaseEnv,
      encoding: "utf8",
    });
    expect(cleanRun.status).toBe(0);

    const mockRun = spawnSync(process.execPath, [scriptPath], {
      env: { ...cleanBaseEnv, NEXT_PUBLIC_E2E_MOCK_AUTH: "true" },
      encoding: "utf8",
    });
    expect(mockRun.status).toBe(1);
    expect(mockRun.stderr).toContain("NEXT_PUBLIC_E2E_MOCK_AUTH");

    const pwRun = spawnSync(process.execPath, [scriptPath], {
      env: { ...cleanBaseEnv, PLAYWRIGHT: "true" },
      encoding: "utf8",
    });
    expect(pwRun.status).toBe(1);
    expect(pwRun.stderr).toContain("PLAYWRIGHT");

    const bypassRun = spawnSync(process.execPath, [scriptPath], {
      env: { ...cleanBaseEnv, ALLOW_E2E_AUTH_BYPASS: "1" },
      encoding: "utf8",
    });
    expect(bypassRun.status).toBe(1);
    expect(bypassRun.stderr).toContain("ALLOW_E2E_AUTH_BYPASS");
  });
});
