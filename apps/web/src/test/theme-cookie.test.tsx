import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

const mockCookiesGet = vi.fn<(name: string) => { value: string } | undefined>();
const mockRouterRefresh = vi.fn();
const mockClerkProvider = vi.fn(
  ({
    children,
  }: {
    publishableKey?: string;
    appearance?: Record<string, unknown>;
    children: React.ReactNode;
  }) => <div data-testid="clerk-provider">{children}</div>
);

vi.mock("next/headers", () => ({
  cookies: async () => ({
    get: (name: string) => mockCookiesGet(name),
  }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    refresh: mockRouterRefresh,
  }),
}));

vi.mock("@clerk/nextjs", () => ({
  ClerkProvider: (props: {
    publishableKey?: string;
    appearance?: Record<string, unknown>;
    children: React.ReactNode;
  }) => mockClerkProvider(props),
}));

vi.mock("@clerk/themes", () => ({
  dark: { __mockClerkDarkTheme: true },
}));

vi.mock("@/providers/query-provider", () => ({
  QueryProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

describe("P2-26 server-readable ah_theme cookie, RootLayout, ThemeToggle & Clerk key guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCookiesGet.mockReturnValue(undefined);
    document.documentElement.removeAttribute("data-theme");
    document.cookie = "ah_theme=; Path=/; Max-Age=0";
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("parseThemeCookie defaults missing, empty, or invalid values to light", async () => {
    const { parseThemeCookie, DEFAULT_THEME, serializeThemeCookie, THEME_COOKIE_NAME } =
      await import("@/lib/theme");

    expect(DEFAULT_THEME).toBe("light");
    expect(THEME_COOKIE_NAME).toBe("ah_theme");
    expect(parseThemeCookie("dark")).toBe("dark");
    expect(parseThemeCookie("light")).toBe("light");
    expect(parseThemeCookie(undefined)).toBe("light");
    expect(parseThemeCookie(null)).toBe("light");
    expect(parseThemeCookie("")).toBe("light");
    expect(parseThemeCookie("midnight")).toBe("light");
    expect(parseThemeCookie("DARK")).toBe("light");

    const lightCookie = serializeThemeCookie("light", { secure: false });
    expect(lightCookie).toContain("ah_theme=light");
    expect(lightCookie).toContain("Path=/");
    expect(lightCookie).toContain("Max-Age=31536000");
    expect(lightCookie).toContain("SameSite=Lax");
    expect(lightCookie).not.toContain("Secure");

    const darkSecureCookie = serializeThemeCookie("dark", { secure: true });
    expect(darkSecureCookie).toContain("ah_theme=dark");
    expect(darkSecureCookie).toContain("Secure");
  });

  it("resolveClerkPublishableKey never falls back to pk_test_ when NODE_ENV=production", async () => {
    const { resolveClerkPublishableKey } = await import("@/lib/theme");

    expect(
      resolveClerkPublishableKey({
        NODE_ENV: "production",
        NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: undefined,
      })
    ).toBeUndefined();

    expect(
      resolveClerkPublishableKey({
        NODE_ENV: "production",
        NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: "pk_live_acme_prod_key",
      })
    ).toBe("pk_live_acme_prod_key");

    const devKey = resolveClerkPublishableKey({
      NODE_ENV: "development",
      NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: undefined,
    });
    expect(devKey).toMatch(/^pk_test_/);
  });

  it("RootLayout reads ah_theme cookie, defaults to light, syncs Clerk dark theme ONLY on dark, and renders zero inline scripts", async () => {
    const { default: RootLayout } = await import("@/app/layout");

    mockCookiesGet.mockReturnValue(undefined);
    const lightTree = await RootLayout({ children: <span>light-child</span> });
    expect(lightTree.type).not.toBe("script");
    const lightHtml = lightTree.props.children as React.ReactElement<{
      lang: string;
      "data-theme": string;
    }>;
    expect(lightHtml.props.lang).toBe("en");
    expect(lightHtml.props["data-theme"]).toBe("light");
    expect(lightTree.props.appearance.baseTheme).toBeUndefined();

    mockCookiesGet.mockReturnValue({ value: "invalid-theme" });
    const fallbackTree = await RootLayout({ children: <span>fallback-child</span> });
    const fallbackHtml = fallbackTree.props.children as React.ReactElement<{
      "data-theme": string;
    }>;
    expect(fallbackHtml.props["data-theme"]).toBe("light");
    expect(fallbackTree.props.appearance.baseTheme).toBeUndefined();

    mockCookiesGet.mockReturnValue({ value: "dark" });
    const darkTree = await RootLayout({ children: <span>dark-child</span> });
    const darkHtml = darkTree.props.children as React.ReactElement<{
      "data-theme": string;
    }>;
    expect(darkHtml.props["data-theme"]).toBe("dark");
    expect(darkTree.props.appearance.baseTheme).toEqual({ __mockClerkDarkTheme: true });
    expect(JSON.stringify(darkTree)).not.toContain("<script");
  });

  it("ThemeProvider + ThemeToggle toggles cookie, data-theme, aria-pressed, and router.refresh without localStorage", async () => {
    const setItemSpy = vi.spyOn(Storage.prototype, "setItem");
    const getItemSpy = vi.spyOn(Storage.prototype, "getItem");

    const { ThemeProvider } = await import("@/components/theme/theme-provider");
    const { ThemeToggle } = await import("@/components/theme/theme-toggle");

    render(
      <ThemeProvider initialTheme="light">
        <ThemeToggle />
      </ThemeProvider>
    );

    const toggle = screen.getByRole("button", { name: /switch to dark theme/i });
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(toggle);

    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(document.cookie).toContain("ah_theme=dark");
    expect(mockRouterRefresh).toHaveBeenCalledTimes(1);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(toggle).toHaveAttribute("aria-label", "Switch to light theme");

    fireEvent.click(toggle);

    expect(document.documentElement.dataset.theme).toBe("light");
    expect(document.cookie).toContain("ah_theme=light");
    expect(mockRouterRefresh).toHaveBeenCalledTimes(2);
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    expect(setItemSpy).not.toHaveBeenCalled();
    expect(getItemSpy).not.toHaveBeenCalled();
  });
});
