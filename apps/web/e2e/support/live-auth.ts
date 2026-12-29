import type { Browser, BrowserContext, Page, ViewportSize } from "@playwright/test";
import { installConsoleAndNetworkGuard } from "./console-guard";
import { E2E_WEB_URL, PERSONAS, type PersonaKey } from "./data";

export type ThemeMode = "light" | "dark";

export interface PersonaSessionOptions {
  theme?: ThemeMode;
  viewport?: ViewportSize;
}

export interface PersonaSession {
  key: PersonaKey;
  context: BrowserContext;
  page: Page;
}

/**
 * Provisions a fresh isolated BrowserContext authenticated as a specific seeded
 * persona via the `e2e_identity` JSON cookie scoped strictly to `127.0.0.1`
 * (uniform origin matching Playwright baseURL & CORS without leaking custom
 * headers onto third-party origins such as Clerk's CDN).
 */
export async function openPersonaSession(
  browser: Browser,
  personaKey: PersonaKey,
  options: PersonaSessionOptions = {}
): Promise<PersonaSession> {
  const spec = PERSONAS[personaKey];
  const theme: ThemeMode = options.theme ?? "light";
  const viewport: ViewportSize = options.viewport ?? { width: 1280, height: 800 };

  const context = await browser.newContext({
    baseURL: E2E_WEB_URL,
    viewport,
  });

  const identityValue = encodeURIComponent(JSON.stringify({ sub: spec.sub, org: spec.org }));
  await context.addCookies([
    {
      name: "e2e_identity",
      value: identityValue,
      domain: "127.0.0.1",
      path: "/",
      sameSite: "Lax",
    },
    {
      name: "ah_theme",
      value: theme,
      domain: "127.0.0.1",
      path: "/",
      sameSite: "Lax",
    },
  ]);

  const page = await context.newPage();
  await installConsoleAndNetworkGuard(page);
  return { key: personaKey, context, page };
}

/**
 * Switches the active `ah_theme` cookie on an existing BrowserContext so both
 * Light and Dark themes can be verified cleanly on the same authenticated page.
 */
export async function setContextTheme(context: BrowserContext, theme: ThemeMode): Promise<void> {
  await context.addCookies([
    {
      name: "ah_theme",
      value: theme,
      domain: "127.0.0.1",
      path: "/",
      sameSite: "Lax",
    },
  ]);
}
