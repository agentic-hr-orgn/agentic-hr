import { test, expect, type Page } from "@playwright/test";

async function mockOwnerAuth(page: Page) {
  await page.route("**/health**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "healthy",
        database_connected: true,
        environment: "test",
        use_fake_integrations: true,
      }),
    });
  });

  await page.route("**/api/v1/auth/me**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "u-owner",
        clerk_user_id: "clerk-owner",
        email: "owner@acme-tech.example",
        name: "Acme Owner",
        tenant_id: "t-acme",
        clerk_org_id: "org_acme_example",
        tenant_name: "Acme Tech Solutions",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: true,
        permissions: ["owner"],
        tenant_timezone: "Asia/Karachi",
        ui_locale: "en",
      }),
    });
  });

  await page.route("**/api/v1/notifications**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], unread_count: 0 }),
    });
  });
}

test.describe("Frontend Smoke, Truthful States & Feature-Flagged Recruitment Tests", () => {
  test("unauthenticated visitors are redirected to sign-in page", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/.*\/sign-in/);
    await expect(
      page.getByRole("heading", { name: /Sign in|SME Workforce Platform Sign In/i })
    ).toBeVisible();
  });

  test("sign-up page loads with platform branding and security notice", async ({ page }) => {
    await page.goto("/sign-up");
    await expect(
      page.getByRole("heading", { name: /Create Your Workforce Account/i })
    ).toBeVisible();
  });

  test("authenticated dashboard shows truthful offline state when backend is unreachable", async ({
    page,
  }) => {
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await page.goto("/");
    await expect(page).toHaveTitle(/Agentic HR Core/i);
    await expect(page.getByRole("heading", { name: /Agentic HR Core Platform/i })).toBeVisible();
    await expect(page.getByText(/Unavailable \(Offline\)/i)).toBeVisible();
    await expect(page.getByText(/Synthetic Dataset/i)).toHaveCount(0);
    await expect(page.getByText("6 Policies")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Send Test Email/i })).toBeDisabled();
  });

  test("recruitment routes are omitted from navigation and return 404 by default", async ({
    page,
  }) => {
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await page.goto("/");
    await expect(page.locator('a[href="/candidates"]')).toHaveCount(0);
    await expect(page.locator('a[href="/assessments"]')).toHaveCount(0);

    const candResp = await page.goto("/candidates");
    expect(candResp?.status()).toBe(404);
    await expect(page.getByText(/404 Not Found/i)).toBeVisible();
    const assessResp = await page.goto("/assessments");
    expect(assessResp?.status()).toBe(404);
    await expect(page.getByText(/404 Not Found/i)).toBeVisible();
  });

  test("settings page renders truthful offline, not_connected, needs_reconnect, and connected states", async ({
    page,
  }, testInfo) => {
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });

    // 1. Offline state (backend unreachable)
    await page.goto("/settings");
    await expect(
      page.getByRole("heading", { name: /Platform Settings & Connectors/i })
    ).toBeVisible();
    await expect(page.getByText(/Can't reach the server/i).first()).toBeVisible();
    await page.screenshot({
      path: testInfo.outputPath("s5-p5.3-settings-offline.png"),
      fullPage: false,
    });

    // 2. Not Connected state
    await mockOwnerAuth(page);
    await page.route("**/api/v1/connectors**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: "[]",
      });
    });
    await page.reload();
    await expect(page.getByRole("button", { name: /Connect Google Workspace/i })).toBeVisible();
    await page.screenshot({
      path: testInfo.outputPath("s5-p5.3-settings-not-connected.png"),
      fullPage: false,
    });

    // 3. Needs Reconnect state
    await page.unroute("**/api/v1/connectors**");
    await page.route("**/api/v1/connectors**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            id: "conn-e2e-1",
            tenant_id: "t-acme",
            provider: "google",
            account_email: "owner@acme-tech.example",
            scopes: ["https://www.googleapis.com/auth/gmail.send"],
            status: "needs_reconnect",
            is_read_only: false,
            jobs_paused: true,
            error_message: "401 / invalid_grant",
            created_at: "2026-12-01T10:00:00Z",
            updated_at: "2026-12-20T10:00:00Z",
          },
        ]),
      });
    });
    await page.reload();
    await expect(page.getByText("Needs Reconnect").first()).toBeVisible();
    await page.screenshot({
      path: testInfo.outputPath("s5-p5.3-settings-needs-reconnect.png"),
      fullPage: false,
    });

    // 4. Connected state
    await page.unroute("**/api/v1/connectors**");
    await page.route("**/api/v1/connectors**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            id: "conn-e2e-1",
            tenant_id: "t-acme",
            provider: "google",
            account_email: "owner@acme-tech.example",
            scopes: [
              "https://www.googleapis.com/auth/gmail.send",
              "https://www.googleapis.com/auth/drive.file",
              "https://www.googleapis.com/auth/calendar.events",
            ],
            status: "connected",
            is_read_only: false,
            jobs_paused: false,
            error_message: null,
            created_at: "2026-12-01T10:00:00Z",
            updated_at: "2026-12-20T10:00:00Z",
          },
        ]),
      });
    });
    await page.reload();
    await expect(page.getByText("owner@acme-tech.example")).toBeVisible();
    await expect(page.getByText("Connected", { exact: true })).toBeVisible();
    await page.screenshot({
      path: testInfo.outputPath("s5-p5.3-settings-connected.png"),
      fullPage: false,
    });
  });

  test("directory route permanently redirects to /employees and core pages load without console or hydration errors", async ({
    page,
  }) => {
    const errors: string[] = [];
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        const text = msg.text();
        if (
          !text.includes("ERR_CONNECTION_REFUSED") &&
          !text.includes("Failed to load resource") &&
          !text.includes("clerk.accounts.dev")
        ) {
          errors.push(`console.error: ${text}`);
        }
      }
    });

    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });

    await page.goto("/directory");
    await expect(page).toHaveURL(/.*\/employees/);
    await expect(
      page.getByRole("heading", { name: /Employee Directory & Sheets Synchronization/i })
    ).toBeVisible();

    await page.goto("/approvals");
    await expect(page.getByRole("heading", { name: "Approvals Inbox" }).first()).toBeVisible();

    expect(errors).toEqual([]);
  });
});
