import { test, expect, type Page } from "@playwright/test";

async function mockOwnerCore(page: Page) {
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

  await page.route("**/api/v1/connectors", async (route) => {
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
}

test.describe("Sprint 5 Prompt 5.4: Security Tab, Spreadsheets Provisioning & Leave Calendar Sync", () => {
  test("1280px /settings header is untruncated and keyboard navigation opens Security tab disable dialog", async ({
    page,
  }, testInfo) => {
    let makerCheckerEnforced = true;

    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerCore(page);

    await page.route("**/api/v1/connectors/sheets/spreadsheets**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
    });

    await page.route("**/api/v1/settings/security**", async (route) => {
      if (route.request().method() === "PUT") {
        const body = route.request().postDataJSON() as { maker_checker_enforced: boolean };
        makerCheckerEnforced = body.maker_checker_enforced;
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            tenant_id: "t-acme",
            maker_checker_enforced: makerCheckerEnforced,
            updated_by: "u-owner",
            updated_at: "2026-12-24T13:00:00Z",
          }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          tenant_id: "t-acme",
          maker_checker_enforced: makerCheckerEnforced,
          updated_by: "u-owner",
          updated_at: "2026-12-20T10:00:00Z",
        }),
      });
    });

    await page.goto("/settings");

    // Verify 1280px header title is untruncated & zero horizontal overflow
    const headerTitle = page.locator("header h2", { hasText: "Platform Settings" });
    await expect(headerTitle).toBeVisible();
    const headerMetrics = await headerTitle.evaluate((el) => ({
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
      docOverflow: document.documentElement.scrollWidth - window.innerWidth,
    }));
    expect(headerMetrics.scrollWidth).toBeLessThanOrEqual(headerMetrics.clientWidth + 1);
    expect(headerMetrics.docOverflow).toBeLessThanOrEqual(0);

    // Keyboard tab switch: Platform & Connectors -> Leave & Attendance Rules -> Security
    const connTab = page.getByRole("tab", { name: "Platform & Connectors" });
    await connTab.focus();
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("ArrowRight");

    const securityTab = page.getByRole("tab", { name: "Security" });
    await expect(securityTab).toHaveAttribute("aria-selected", "true");
    await expect(
      page.getByText("Approval Governance & Maker-Checker", { exact: true })
    ).toBeVisible();

    await page.screenshot({
      path: testInfo.outputPath("s5-p5.4-settings-security-tab.png"),
      fullPage: false,
    });

    // Keyboard open disable confirmation dialog & confirm
    const toggle = page.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i });
    await toggle.focus();
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText(/Disable Maker-Checker Enforcement\?/i)).toBeVisible();

    const confirmBtn = dialog.getByRole("button", { name: "Disable Maker-Checker" });
    await confirmBtn.focus();
    await page.keyboard.press("Enter");

    await expect(dialog).toBeHidden();
    await expect(toggle).toHaveAttribute("aria-checked", "false");
  });

  test("keyboard provisioning on Spreadsheets panel populates all 3 synced view tabs", async ({
    page,
  }, testInfo) => {
    let provisioned = false;
    const rows = [
      {
        id: "ss-1",
        tenant_id: "t-acme",
        credential_id: "conn-e2e-1",
        purpose: "employee_directory",
        spreadsheet_id: "fake_sheet_acme_1",
        sheet_name: "Employees",
        title: "Acme Tech HR Workspace",
        status: "active",
        last_synced_at: "2026-12-24T10:00:00Z",
        last_reconciled_at: "2026-12-24T11:00:00Z",
        created_by: "u-owner",
        created_at: "2026-12-24T09:00:00Z",
        updated_at: "2026-12-24T11:00:00Z",
      },
      {
        id: "ss-2",
        tenant_id: "t-acme",
        credential_id: "conn-e2e-1",
        purpose: "leave_tracker",
        spreadsheet_id: "fake_sheet_acme_1",
        sheet_name: "Leave Tracker",
        title: "Acme Tech HR Workspace",
        status: "active",
        last_synced_at: null,
        last_reconciled_at: null,
        created_by: "u-owner",
        created_at: "2026-12-24T09:00:00Z",
        updated_at: "2026-12-24T09:00:00Z",
      },
      {
        id: "ss-3",
        tenant_id: "t-acme",
        credential_id: "conn-e2e-1",
        purpose: "attendance",
        spreadsheet_id: "fake_sheet_acme_1",
        sheet_name: "Attendance",
        title: "Acme Tech HR Workspace",
        status: "active",
        last_synced_at: null,
        last_reconciled_at: null,
        created_by: "u-owner",
        created_at: "2026-12-24T09:00:00Z",
        updated_at: "2026-12-24T09:00:00Z",
      },
    ];

    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerCore(page);

    await page.route("**/api/v1/connectors/sheets/spreadsheets**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(provisioned ? rows : []),
      });
    });

    await page.route("**/api/v1/connectors/sheets/provision**", async (route) => {
      provisioned = true;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          spreadsheet_id: "fake_sheet_acme_1",
          title: "Acme Tech HR Workspace",
          spreadsheets: rows,
        }),
      });
    });

    await page.goto("/settings");
    await expect(page.getByText(/NO_SPREADSHEET_REGISTERED/i)).toBeVisible();

    const provisionBtn = page.getByRole("button", { name: /Provision spreadsheets/i });
    await provisionBtn.focus();
    await page.keyboard.press("Enter");

    const sheetsTable = page.getByRole("table", {
      name: /Registered Google Sheets synced views/i,
    });
    await expect(sheetsTable.getByRole("rowheader", { name: "Employee Directory" })).toBeVisible();
    await expect(sheetsTable.getByRole("rowheader", { name: "Leave Tracker" })).toBeVisible();
    await expect(sheetsTable.getByRole("rowheader", { name: "Attendance" })).toBeVisible();

    await page.screenshot({
      path: testInfo.outputPath("s5-p5.4-spreadsheets-panel.png"),
      fullPage: true,
    });
  });

  test("leave HR overview renders all 4 calendar_sync badges and keyboard retries failed sync", async ({
    page,
  }, testInfo) => {
    let failedStatus: "failed" | "pending" = "failed";

    const makeReq = (id: string, name: string, calendarSync: string) => ({
      id,
      tenant_id: "t-acme",
      employee_id: `emp-${id}`,
      employee_name: name,
      department_id: "dept-1",
      department_name: "Engineering",
      leave_type_id: "lt-annual",
      leave_type_code: "annual",
      leave_type_name: "Annual Leave",
      start_date: "2026-12-26",
      end_date: "2026-12-27",
      is_half_day: false,
      half_day_period: null,
      working_days: "2.00",
      reason: "Planned leave",
      document_id: null,
      policy_check_status: "OK",
      policy_check_reasons: [],
      status: "approved",
      approver_user_id: "u-owner",
      escalated_to_user_id: null,
      hr_exception_approval_id: null,
      hr_exception_status: null,
      workflow_id: `wf-${id}`,
      calendar_event_id: null,
      calendar_event_ids: [],
      calendar_sync: calendarSync,
      sheets_row_synced: true,
      decided_by: "u-owner",
      decided_at: "2026-12-20T10:00:00Z",
      decision_note: "Approved",
      created_at: "2026-12-20T09:00:00Z",
      updated_at: "2026-12-20T10:00:00Z",
    });

    await page.setViewportSize({ width: 1280, height: 720 });
    await page.setExtraHTTPHeaders({ "x-e2e-test": "true" });
    await mockOwnerCore(page);

    await page.route("**/api/v1/leave/config/work-week**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          id: "ww-1",
          tenant_id: "t-acme",
          weekend_days: ["Saturday", "Sunday"],
          probation_months: 3,
          max_team_absent_pct: "30.00",
          min_team_present: 1,
          backup_approver_user_id: null,
          check_in_enabled: true,
          timezone: "Asia/Karachi",
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        }),
      });
    });
    await page.route("**/api/v1/leave/config/types**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
    });
    await page.route("**/api/v1/leave/balances/me**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
    });
    await page.route("**/api/v1/leave/requests/me**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
    });
    await page.route("**/api/v1/leave/inbox**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
    });
    await page.route("**/api/v1/leave/overview**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          total_requests: 4,
          pending_count: 0,
          pending_hr_exception_count: 0,
          approved_count: 4,
          rejected_count: 0,
          cancelled_count: 0,
          requests: [
            makeReq("r1", "Ali Raza", failedStatus),
            makeReq("r2", "Zainab Ali", "synced"),
            makeReq("r3", "Bilal Ahmed", "pending"),
            makeReq("r4", "Sara Khan", "not_applicable"),
          ],
        }),
      });
    });
    await page.route("**/api/v1/leave/requests/r1/calendar/retry**", async (route) => {
      failedStatus = "pending";
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(makeReq("r1", "Ali Raza", "pending")),
      });
    });

    await page.goto("/leave");
    await page.getByRole("tab", { name: "HR Overview" }).click();

    await expect(page.getByText("Calendar Sync Failed")).toBeVisible();
    await expect(page.getByText("Calendar Synced")).toBeVisible();
    await expect(page.getByText("Calendar Sync Pending")).toBeVisible();
    await expect(page.getByText("Calendar N/A")).toBeVisible();

    await page.screenshot({
      path: testInfo.outputPath("s5-p5.4-leave-calendar-sync.png"),
      fullPage: true,
    });

    const retryBtn = page.getByRole("button", { name: /Retry calendar sync/i });
    await retryBtn.focus();
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    const confirmBtn = dialog.getByRole("button", { name: "Confirm Retry" });
    await confirmBtn.focus();
    await page.keyboard.press("Enter");

    await expect(dialog).toBeHidden();
    await expect(page.getByText("Calendar Sync Failed")).toHaveCount(0);
  });
});
