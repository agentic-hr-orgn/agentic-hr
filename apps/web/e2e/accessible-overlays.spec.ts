import { test, expect } from "@playwright/test";

const ARTIFACT_DIR =
  "C:/Users/Admin/.gemini/antigravity/brain/83455fae-6a33-49c9-a3b6-99d7cae158a9";

async function mockOwnerApi(page: import("@playwright/test").Page) {
  await page.route("**/api/v1/health**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok", mode: "fake", use_fake_integrations: true }),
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
        clerk_org_id: "org_acme",
        tenant_name: "Acme Tech Solutions",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: true,
        permissions: ["owner"],
      }),
    });
  });

  await page.route("**/api/v1/departments**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify([
        { id: "dept-eng", name: "Engineering", code: "ENG", employee_count: 1 },
      ]),
    });
  });

  await page.route("**/api/v1/employees**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        items: [],
        total: 0,
        page: 1,
        page_size: 20,
        total_pages: 1,
      }),
    });
  });

  await page.route("**/api/v1/notifications**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ unread_count: 0, items: [] }),
    });
  });

  await page.route("**/api/v1/helpdesk/**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify([]),
    });
  });

  await page.route("**/api/v1/tickets**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify([]),
    });
  });
}

test.describe("Sprint 5 P2-25: Keyboard-only overlay traps & 1280px shell polish", () => {
  test("1280px viewport has zero horizontal overflow and high-contrast FAKE MODE sidebar badge", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerApi(page);
    await page.goto("/");

    const primaryNav = page.getByRole("navigation", { name: "Primary" });
    await expect(primaryNav).toBeVisible();

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth
    );
    expect(overflow).toBeLessThanOrEqual(0);

    const badge = page.getByText(/FAKE MODE/i).first();
    await expect(badge).toBeVisible();

    await page.screenshot({
      path: `${ARTIFACT_DIR}/s5-p5.2-1280px-shell-sidebar.png`,
      fullPage: false,
    });
  });

  test("NotificationBell opens with keyboard, Escape closes, and focus returns to bell trigger", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerApi(page);
    await page.goto("/");

    const bell = page.getByRole("button", { name: "Notifications", exact: true });
    await bell.focus();
    await page.keyboard.press("Enter");

    const popover = page.getByRole("dialog", { name: "Notifications" });
    await expect(popover).toBeVisible();
    await expect(bell).toHaveAttribute("aria-expanded", "true");

    await page.keyboard.press("Escape");
    await expect(popover).toBeHidden();
    await expect(bell).toBeFocused();
  });

  test("Add Employee dialog traps Tab focus, closes on Escape, and returns focus to opener", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerApi(page);
    await page.goto("/employees");

    const opener = page.getByRole("button", { name: /Add Employee/i });
    await expect(opener).toBeVisible();
    await opener.focus();
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();

    // Capture visual verification of keyboard-driven dialog
    await page.screenshot({
      path: `${ARTIFACT_DIR}/s5-p5.2-dialog-add-employee.png`,
      fullPage: false,
    });

    // Tab through multiple controls and confirm focus never escapes dialog
    for (let i = 0; i < 16; i += 1) {
      await page.keyboard.press("Tab");
      const insideDialog = await page.evaluate(() => {
        const active = document.activeElement;
        const dlg = document.querySelector('[role="dialog"]');
        return Boolean(active && dlg && dlg.contains(active));
      });
      expect(insideDialog).toBe(true);
    }

    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(opener).toBeFocused();
  });

  test("New Ticket dialog traps Tab focus, closes on Escape, and returns focus to opener", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerApi(page);
    await page.goto("/helpdesk");

    const opener = page.getByRole("button", { name: /New Ticket/i });
    await expect(opener).toBeVisible();
    await opener.focus();
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();

    await page.screenshot({
      path: `${ARTIFACT_DIR}/s5-p5.2-dialog-new-ticket.png`,
      fullPage: false,
    });

    for (let i = 0; i < 10; i += 1) {
      await page.keyboard.press("Tab");
      const insideDialog = await page.evaluate(() => {
        const active = document.activeElement;
        const dlg = document.querySelector('[role="dialog"]');
        return Boolean(active && dlg && dlg.contains(active));
      });
      expect(insideDialog).toBe(true);
    }

    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(opener).toBeFocused();
  });
});
