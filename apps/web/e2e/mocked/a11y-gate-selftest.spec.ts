import { expect, test } from "@playwright/test";
import { expectNoSeriousA11yViolations } from "../support/a11y";

test.describe("WCAG 2.1 AA axe-core gate & /sign-in accessibility", () => {
  for (const theme of ["light", "dark"] as const) {
    test(`/sign-in has zero serious or critical WCAG 2.1 AA violations (${theme} theme)`, async ({
      browser,
    }) => {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      await context.addCookies([
        { name: "ah_theme", value: theme, domain: "127.0.0.1", path: "/", sameSite: "Lax" },
      ]);
      const page = await context.newPage();
      try {
        await page.goto("/sign-in", { waitUntil: "domcontentloaded" });
        await expect(
          page.getByRole("heading", { name: /SME Workforce Platform Sign In/i })
        ).toBeVisible();
        await page.waitForTimeout(800);
        await expectNoSeriousA11yViolations(page, "/sign-in", { theme });
      } finally {
        await context.close();
      }
    });
  }

  test("expectNoSeriousA11yViolations self-test throws on deliberate color-contrast failure", async ({
    page,
  }) => {
    await page.setContent(`
      <!DOCTYPE html>
      <html lang="en">
        <head><title>Axe Self-Test</title></head>
        <body style="background:#aaaaaa;">
          <main>
            <h1>Contrast Self-Test</h1>
            <p id="bad-contrast" style="color:#999999;background:#aaaaaa;font-size:14px;">
              Unreadable low-contrast text
            </p>
          </main>
        </body>
      </html>
    `);

    await expect(
      expectNoSeriousA11yViolations(page, "deliberate-contrast-failure")
    ).rejects.toThrow(/color-contrast/i);
  });
});
