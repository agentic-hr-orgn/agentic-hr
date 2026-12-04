import { afterEach, describe, expect, it, vi } from "vitest";
import {
  formatBearerToken,
  getAuthHeader,
  isAuthQueryReady,
  isAutomatedTestSession,
} from "@/lib/auth-header";

const originalWebdriverDescriptor = Object.getOwnPropertyDescriptor(window.navigator, "webdriver");

function stubNavigatorWebdriver(value: boolean): void {
  Object.defineProperty(window.navigator, "webdriver", {
    configurable: true,
    get: () => value,
  });
}

describe("auth-header P2-23 production bundle & webdriver isolation", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    if (originalWebdriverDescriptor) {
      Object.defineProperty(window.navigator, "webdriver", originalWebdriverDescriptor);
    } else {
      Reflect.deleteProperty(window.navigator, "webdriver");
    }
  });

  it("returns null and false when NEXT_PUBLIC_E2E_MOCK_AUTH is unset even if navigator.webdriver is true", async () => {
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "");
    stubNavigatorWebdriver(true);

    expect(isAutomatedTestSession()).toBe(false);
    expect(isAuthQueryReady(false, false)).toBe(false);
    await expect(getAuthHeader(undefined, false, false)).resolves.toBeNull();
    await expect(formatBearerToken(null)).resolves.toBeNull();
  });

  it("uses real Clerk JWT token cleanly and never falls back to mock when signed out or loading", async () => {
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "");
    const getToken = vi.fn().mockResolvedValue("clerk_jwt_123");

    await expect(getAuthHeader(getToken, true, true)).resolves.toBe("Bearer clerk_jwt_123");
    await expect(getAuthHeader(async () => "Bearer already_prefixed", true, true)).resolves.toBe(
      "Bearer already_prefixed"
    );
    await expect(getAuthHeader(getToken, false, false)).resolves.toBeNull();
    await expect(getAuthHeader(async () => null, true, true)).resolves.toBeNull();
    await expect(formatBearerToken("direct_token")).resolves.toBe("Bearer direct_token");
  });

  it("loads synthetic E2E mock bearer via dynamic import only when NEXT_PUBLIC_E2E_MOCK_AUTH=true", async () => {
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "true");

    expect(isAutomatedTestSession()).toBe(true);
    expect(isAuthQueryReady(false, false)).toBe(true);
    await expect(getAuthHeader(undefined, false, false)).resolves.toBe(
      "Bearer mock:user_test_owner_01:org_acme_tech_01"
    );
    await expect(formatBearerToken(null)).resolves.toBe(
      "Bearer mock:user_test_owner_01:org_acme_tech_01"
    );
  });
});
