import { test as base, expect, type Page } from "@playwright/test";
import { assertNoGuardViolations, installConsoleAndNetworkGuard } from "./console-guard";
import { type PersonaKey } from "./data";
import { openPersonaSession, type PersonaSession, type PersonaSessionOptions } from "./live-auth";

export interface LiveFixtures {
  openPersona: (personaKey: PersonaKey, options?: PersonaSessionOptions) => Promise<PersonaSession>;
  checkPageGuard: (page: Page, label?: string) => Promise<void>;
}

/**
 * Shared Playwright fixture for ALL unmocked live E2E specs.
 * Automatically installs the strict console/network/CSP guard on the default
 * `page` and on every persona BrowserContext created through `openPersona`,
 * verifying zero violations and closing all contexts cleanly in teardown.
 */
export const test = base.extend<LiveFixtures>({
  page: async ({ page }, provide) => {
    await installConsoleAndNetworkGuard(page);
    await provide(page);
    await assertNoGuardViolations(page, "default-page");
  },

  openPersona: async ({ browser }, provide) => {
    const opened: PersonaSession[] = [];
    const factory = async (
      personaKey: PersonaKey,
      options?: PersonaSessionOptions
    ): Promise<PersonaSession> => {
      const session = await openPersonaSession(browser, personaKey, options);
      opened.push(session);
      return session;
    };

    await provide(factory);

    const errors: string[] = [];
    for (const session of opened) {
      try {
        await assertNoGuardViolations(session.page, `persona:${session.key}`);
      } catch (err: unknown) {
        errors.push(err instanceof Error ? err.message : String(err));
      } finally {
        await session.context.close().catch(() => {});
      }
    }
    if (errors.length > 0) {
      throw new Error(errors.join("\n\n"));
    }
  },

  checkPageGuard: async ({}, provide) => {
    await provide(assertNoGuardViolations);
  },
});

export { expect };
export { expectApiStatus } from "./console-guard";
export { expectNoSeriousA11yViolations } from "./a11y";
export { setContextTheme } from "./live-auth";
