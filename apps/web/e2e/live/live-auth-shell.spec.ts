import { apiFetchAs } from "../support/data";
import {
  expect,
  expectApiStatus,
  expectNoSeriousA11yViolations,
  setContextTheme,
  test,
} from "../support/fixtures";

interface ReadinessResponse {
  counts: {
    connectors: number;
    policies: number;
    departments: number;
    employees: number;
  };
}

test.describe("Live Auth, Multi-Tenant Isolation & Shell Accessibility", () => {
  test("Owner dashboard readiness counts match direct API and pass WCAG 2.1 AA in Light & Dark themes incl. Notification popover and mobile sheet", async ({
    openPersona,
  }) => {
    const apiRes = await apiFetchAs("owner", "/api/v1/onboarding/readiness");
    expect(apiRes.ok).toBe(true);
    const readiness = (await apiRes.json()) as ReadinessResponse;

    const owner = await openPersona("owner", { theme: "light" });
    await owner.page.goto("/", { waitUntil: "domcontentloaded" });

    await expect(
      owner.page.getByRole("heading", { name: /Agentic HR Core Platform/i })
    ).toBeVisible();
    await expect(owner.page.getByText(/Fake Mode \(ADR 006\)/i).first()).toBeVisible();
    await expect(
      owner.page.getByText(`${readiness.counts.policies} Uploaded`, { exact: true })
    ).toBeVisible();
    await expect(
      owner.page.getByText(`${readiness.counts.connectors} Connected`, { exact: true })
    ).toBeVisible();
    await expect(
      owner.page.getByText(String(readiness.counts.employees), { exact: true }).first()
    ).toBeVisible();
    await expect(
      owner.page.getByText(String(readiness.counts.departments), { exact: true }).first()
    ).toBeVisible();

    // Light theme scan: dashboard + notification popover open
    await expectNoSeriousA11yViolations(owner.page, "Dashboard (/)", { theme: "light" });
    await owner.page.getByRole("button", { name: /^Notifications/i }).click();
    await expect(owner.page.getByRole("dialog", { name: /Notifications/i })).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Notification Popover Open", {
      theme: "light",
    });
    await owner.page.keyboard.press("Escape");

    // Dark theme scan: dashboard + notification popover open
    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText(/Fake Mode \(ADR 006\)/i).first()).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Dashboard (/)", { theme: "dark" });
    await owner.page.getByRole("button", { name: /^Notifications/i }).click();
    await expect(owner.page.getByRole("dialog", { name: /Notifications/i })).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Notification Popover Open", { theme: "dark" });
    await owner.page.keyboard.press("Escape");

    // Mobile 390x844 viewport with Sidebar Sheet open in Light & Dark themes
    const mobileLight = await openPersona("owner", {
      theme: "light",
      viewport: { width: 390, height: 844 },
    });
    await mobileLight.page.goto("/", { waitUntil: "domcontentloaded" });
    await mobileLight.page.getByRole("button", { name: /Open sidebar navigation/i }).click();
    await expect(mobileLight.page.getByRole("dialog")).toBeVisible();
    await expectNoSeriousA11yViolations(mobileLight.page, "Mobile 390x844 Sidebar Sheet", {
      theme: "light",
    });

    await setContextTheme(mobileLight.context, "dark");
    await mobileLight.page.reload({ waitUntil: "domcontentloaded" });
    await mobileLight.page.getByRole("button", { name: /Open sidebar navigation/i }).click();
    await expect(mobileLight.page.getByRole("dialog")).toBeVisible();
    await expectNoSeriousA11yViolations(mobileLight.page, "Mobile 390x844 Sidebar Sheet", {
      theme: "dark",
    });
  });

  test("Zero-membership outsider receives HTTP 403 and fails closed without HR navigation", async ({
    openPersona,
  }) => {
    const outsider = await openPersona("outsider", { theme: "light" });
    expectApiStatus(outsider.page, "/api/v1/auth/me", 403);
    expectApiStatus(outsider.page, "/api/v1/notifications", 403);
    expectApiStatus(outsider.page, "/api/v1/onboarding/readiness", 403);

    const authMe403 = outsider.page.waitForResponse(
      (res) => res.url().includes("/api/v1/auth/me") && res.status() === 403
    );
    const notif403 = outsider.page.waitForResponse(
      (res) => res.url().includes("/api/v1/notifications") && res.status() === 403
    );
    const readiness403 = outsider.page.waitForResponse(
      (res) => res.url().includes("/api/v1/onboarding/readiness") && res.status() === 403
    );
    await outsider.page.goto("/", { waitUntil: "domcontentloaded" });
    await Promise.all([authMe403, notif403, readiness403]);
    await expect(outsider.page.locator('a[href="/policy-gaps"]')).toHaveCount(0);

    // Confirm protected employee directory also rejects with 403 and shows explicit error alert
    expectApiStatus(outsider.page, "/api/v1/employees", 403);
    expectApiStatus(outsider.page, "/api/v1/departments", 403);
    const emp403 = outsider.page.waitForResponse(
      (res) => res.url().includes("/api/v1/employees") && res.status() === 403
    );
    const dept403 = outsider.page.waitForResponse(
      (res) => res.url().includes("/api/v1/departments") && res.status() === 403
    );
    await outsider.page.goto("/employees", { waitUntil: "domcontentloaded" });
    await Promise.all([emp403, dept403]);
    await expect(outsider.page.getByRole("alert").first()).toBeVisible();
    await expect(outsider.page.getByText("Amna Khan")).toHaveCount(0);
  });

  test("Role-gated primary navigation matches verified persona permissions", async ({
    openPersona,
  }) => {
    const owner = await openPersona("owner");
    await owner.page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(owner.page.locator('aside a[href="/policy-gaps"]')).toHaveCount(1);

    const hrHead = await openPersona("hrHead");
    await hrHead.page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(hrHead.page.locator('aside a[href="/policy-gaps"]')).toHaveCount(1);

    const manager = await openPersona("manager");
    await manager.page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(manager.page.getByText(/Fake Mode \(ADR 006\)/i).first()).toBeVisible();
    await expect(manager.page.locator('a[href="/policy-gaps"]')).toHaveCount(0);

    const employee = await openPersona("employee");
    await employee.page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(employee.page.getByText(/Fake Mode \(ADR 006\)/i).first()).toBeVisible();
    await expect(employee.page.locator('a[href="/policy-gaps"]')).toHaveCount(0);
  });

  test("Second-tenant Globex Owner sees zero Acme Tech Solutions employees", async ({
    openPersona,
  }) => {
    const globex = await openPersona("globexOwner");
    await globex.page.goto("/employees", { waitUntil: "domcontentloaded" });
    await expect(
      globex.page.getByRole("heading", { name: /Employee Directory & Sheets Synchronization/i })
    ).toBeVisible();
    await expect(globex.page.getByText("Amna Khan")).toHaveCount(0);
    await expect(globex.page.getByText("Zainab Ali")).toHaveCount(0);
    await expect(globex.page.getByText("Tariq Mahmood")).toHaveCount(0);
  });
});
