import { apiFetchAs, uniqueSuffix } from "../support/data";
import {
  expect,
  expectApiStatus,
  expectNoSeriousA11yViolations,
  setContextTheme,
  test,
} from "../support/fixtures";

interface LeaveBalance {
  leave_type_code: string;
  leave_type_id: string;
  available_days: string;
  used_days: string;
}

interface MonthReviewEmployee {
  employee_id: string;
  missing_days: string[];
}

interface MonthReview {
  is_locked: boolean;
  employees: MonthReviewEmployee[];
}

function nextFreeWeekdayIso(offsetDays: number): string {
  const now = new Date();
  const currentYear = now.getUTCFullYear();
  const cursor = new Date(now.getTime());
  cursor.setUTCHours(12, 0, 0, 0);
  cursor.setUTCDate(cursor.getUTCDate() + offsetDays);
  while (cursor.getUTCDay() === 0 || cursor.getUTCDay() === 6) {
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  // Keep request inside the seeded current calendar year when possible (e.g. Dec 29-30)
  if (cursor.getUTCFullYear() !== currentYear) {
    const fallback = new Date(now.getTime());
    fallback.setUTCHours(12, 0, 0, 0);
    fallback.setUTCDate(fallback.getUTCDate() + 1);
    while (fallback.getUTCDay() === 0 || fallback.getUTCDay() === 6) {
      fallback.setUTCDate(fallback.getUTCDate() + 1);
    }
    if (fallback.getUTCFullYear() === currentYear) {
      return fallback.toISOString().slice(0, 10);
    }
  }
  return cursor.toISOString().slice(0, 10);
}

test.describe("Live Stage 6 — Leave Lifecycle, Self Check-In & Locked Month Rejection", () => {
  test("Employee submits leave, Manager approves, balance deducts working days, calendar_sync/Sheets badges render truthful fake state", async ({
    openPersona,
  }) => {
    const tag = uniqueSuffix("lv");
    const targetDate = nextFreeWeekdayIso(30 + Math.floor(Math.random() * 40));
    const targetYear = targetDate.slice(0, 4);

    // Read initial Annual Leave balance via API for the exact leave year
    const beforeBalRes = await apiFetchAs(
      "employee",
      `/api/v1/leave/balances/me?year=${targetYear}`
    );
    expect(beforeBalRes.ok).toBe(true);
    const beforeBalances = (await beforeBalRes.json()) as LeaveBalance[];
    const beforeAnnual = beforeBalances.find((b) => b.leave_type_code === "annual");
    expect(beforeAnnual).toBeTruthy();
    const initialAvailable = Number(beforeAnnual?.available_days ?? "0");

    // Employee opens /leave, submits via Plain Leave Form
    const emp = await openPersona("employee", { theme: "light" });
    await emp.page.goto("/leave", { waitUntil: "domcontentloaded" });
    await expect(emp.page.getByText("Annual Leave").first()).toBeVisible();
    await emp.page.getByRole("button", { name: /Plain Leave Form/i }).click();
    await expect(
      emp.page.getByRole("heading", { name: /Structured Leave Application/i })
    ).toBeVisible();

    await emp.page.getByLabel(/Leave Type/i).selectOption("annual");
    await emp.page.getByLabel(/Start Date/i).fill(targetDate);
    await emp.page.getByLabel(/End Date/i).fill(targetDate);
    await emp.page.getByLabel(/Reason/i).fill(`Live E2E leave ${tag}`);
    await emp.page.getByRole("button", { name: /^Submit Leave Request$/i }).click();
    await expect(emp.page.getByText(/submitted|reserved/i).first()).toBeVisible({ timeout: 15000 });

    // Manager approves from Manager Inbox
    const mgr = await openPersona("manager", { theme: "light" });
    await mgr.page.goto("/leave", { waitUntil: "domcontentloaded" });
    await mgr.page.getByRole("tab", { name: /Manager Inbox/i }).click();
    const reqCard = mgr.page
      .locator("div")
      .filter({ hasText: `Live E2E leave ${tag}` })
      .filter({ has: mgr.page.getByRole("button", { name: /^Approve$/i }) })
      .last();
    await expect(reqCard).toBeVisible({ timeout: 15000 });
    await reqCard.getByRole("button", { name: /^Approve$/i }).click();
    await expect(mgr.page.getByText(/Leave Request Approved/i).first()).toBeVisible({
      timeout: 15000,
    });

    // Verify balance updated by exact working day (1.00)
    const afterBalRes = await apiFetchAs(
      "employee",
      `/api/v1/leave/balances/me?year=${targetYear}`
    );
    expect(afterBalRes.ok).toBe(true);
    const afterBalances = (await afterBalRes.json()) as LeaveBalance[];
    const afterAnnual = afterBalances.find((b) => b.leave_type_code === "annual");
    expect(Number(afterAnnual?.available_days ?? "0")).toBe(initialAvailable - 1);

    // Owner checks HR Overview truthful fake-mode calendar_sync badge & scans all tabs Light & Dark
    const owner = await openPersona("owner", { theme: "light" });
    await owner.page.goto("/leave", { waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText("Annual Leave").first()).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Leave - AI Intake", { theme: "light" });

    await owner.page.getByRole("button", { name: /Plain Leave Form/i }).click();
    await expect(
      owner.page.getByRole("heading", { name: /Structured Leave Application/i })
    ).toBeVisible();
    await owner.page.waitForTimeout(250);
    await expectNoSeriousA11yViolations(owner.page, "Leave - Plain Form", { theme: "light" });
    await owner.page.getByRole("tab", { name: /My Requests/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Leave - My Requests", { theme: "light" });
    await owner.page.getByRole("tab", { name: /Manager Inbox/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Leave - Manager Inbox", { theme: "light" });
    await owner.page.getByRole("tab", { name: /Team Calendar/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Leave - Team Calendar", { theme: "light" });
    await owner.page.getByRole("tab", { name: /HR Overview/i }).click();
    await expect(
      owner.page.getByText(/Calendar Sync Pending|Calendar N\/A|Calendar Synced/i).first()
    ).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Leave - HR Overview", { theme: "light" });

    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText("Annual Leave").first()).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Leave - AI Intake", { theme: "dark" });
    await owner.page.getByRole("tab", { name: /HR Overview/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Leave - HR Overview", { theme: "dark" });
    await owner.page.getByRole("tab", { name: /Team Calendar/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Leave - Team Calendar", { theme: "dark" });
  });

  test("Employee self check-in works and locked past month rejects edits with ATTENDANCE_MONTH_LOCKED guidance", async ({
    openPersona,
  }) => {
    // 1. Employee self check-in
    const emp = await openPersona("employee", { theme: "light" });
    await emp.page.goto("/attendance", { waitUntil: "domcontentloaded" });
    await expect(
      emp.page.getByRole("heading", { name: /Attendance & Payroll Month Lock/i })
    ).toBeVisible();
    const checkInBtn = emp.page.getByRole("button", { name: /^Check In$/i });
    if (await checkInBtn.isVisible()) {
      await checkInBtn.click();
      await expect(
        emp.page.getByRole("button", { name: /Check Out|Checked In/i }).first()
      ).toBeVisible({
        timeout: 15000,
      });
    }

    // 2. Owner opens /attendance Daily Grid on 2022-01-17 (only EMP-001 active in 2022-01)
    const owner = await openPersona("owner", { theme: "light" });
    await owner.page.goto("/attendance", { waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /Attendance & Payroll Month Lock/i })
    ).toBeVisible();

    const dateInput = owner.page.getByLabel(/Date/i).first();
    await dateInput.fill("2022-01-17");
    await owner.page.waitForTimeout(400);

    // Stage a status edit BEFORE HR locks 2022-01 (so Save Daily Grid button stays enabled)
    const firstSelect = owner.page.locator("tbody select").first();
    await expect(firstSelect).toBeVisible({ timeout: 10000 });
    await firstSelect.selectOption("PRESENT");

    // Auto-fill and lock 2022-01 via HR Head API
    await apiFetchAs("hrHead", "/api/v1/attendance/months/2022-01/auto-fill", {
      method: "POST",
      body: JSON.stringify({ overwrite_existing: false }),
    });
    const revRes = await apiFetchAs("hrHead", "/api/v1/attendance/months/2022-01/review");
    expect(revRes.ok).toBe(true);
    const review = (await revRes.json()) as MonthReview;
    if (!review.is_locked) {
      const missingByDate = new Map<string, string[]>();
      for (const e of review.employees) {
        for (const day of e.missing_days) {
          const list = missingByDate.get(day) ?? [];
          list.push(e.employee_id);
          missingByDate.set(day, list);
        }
      }
      for (const [day, empIds] of Array.from(missingByDate.entries())) {
        const upRes = await apiFetchAs("hrHead", "/api/v1/attendance/daily", {
          method: "PUT",
          body: JSON.stringify({
            target_date: day,
            entries: empIds.map((employee_id: string) => ({ employee_id, status: "PRESENT" })),
          }),
        });
        expect(upRes.ok).toBe(true);
      }
      const lockRes = await apiFetchAs("hrHead", "/api/v1/attendance/months/2022-01/lock", {
        method: "POST",
      });
      expect(lockRes.ok).toBe(true);
    }

    // Attempt save against the now-locked month -> HTTP 409 ATTENDANCE_MONTH_LOCKED guidance
    expectApiStatus(owner.page, "/api/v1/attendance/daily", 409);
    await owner.page.getByRole("button", { name: /Save Daily Grid/i }).click();
    await expect(owner.page.getByText(/locked for payroll/i).first()).toBeVisible({
      timeout: 10000,
    });

    // Light & Dark axe scans across all 3 attendance tabs
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Daily Grid", { theme: "light" });
    await owner.page.getByRole("tab", { name: /Excel Import/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Excel Import", {
      theme: "light",
    });
    await owner.page.getByRole("tab", { name: /Month Review & Lock/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Month Review", {
      theme: "light",
    });

    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Daily Grid", { theme: "dark" });
    await owner.page.getByRole("tab", { name: /Excel Import/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Excel Import", { theme: "dark" });
    await owner.page.getByRole("tab", { name: /Month Review & Lock/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Attendance - Month Review", { theme: "dark" });
  });
});
