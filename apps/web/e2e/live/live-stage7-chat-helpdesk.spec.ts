import { apiFetchAs, fixturePath, readLiveStateMetadata, uniqueSuffix } from "../support/data";
import {
  expect,
  expectApiStatus,
  expectNoSeriousA11yViolations,
  setContextTheme,
  test,
} from "../support/fixtures";
import fs from "node:fs";

test.describe("Live Stage 7 — Policy Brain Chat, Helpdesk Privacy, Maker-Checker & Sheets Provisioning", () => {
  test("Employee gets streamed cited answer -> preview deep-link; out-of-scope abstains into ticket; HR resolves with hidden internal note", async ({
    openPersona,
  }) => {
    const state = readLiveStateMetadata();
    const expectedPolicyTitle = state?.seeded_policy_title || "Acme Leave & Working Hours Handbook";
    const secretNote = `INTERNAL-ONLY-${uniqueSuffix("sec")}`;

    // 1. Employee asks seeded policy question -> streamed answer + clickable citation chip
    const emp = await openPersona("employee", { theme: "light" });
    await emp.page.goto("/chat", { waitUntil: "domcontentloaded" });
    const composer = emp.page.getByLabel("Ask Policy Brain a question");
    await expect(composer).toBeVisible();
    await composer.fill("How many paid annual leave days do full-time employees receive?");
    await emp.page.getByRole("button", { name: /^Send$/i }).click();

    await expect(emp.page.getByText(/20/).first()).toBeVisible({ timeout: 20000 });
    const citationLink = emp.page
      .getByRole("link", { name: new RegExp(expectedPolicyTitle, "i") })
      .first();
    await expect(citationLink).toBeVisible({ timeout: 20000 });

    // Axe scan /chat with citation in Light & Dark
    await expectNoSeriousA11yViolations(emp.page, "Chat (/chat with citation)", { theme: "light" });
    await setContextTheme(emp.context, "dark");
    await emp.page.reload({ waitUntil: "domcontentloaded" });
    await expect(
      emp.page.getByRole("link", { name: new RegExp(expectedPolicyTitle, "i") }).first()
    ).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(emp.page, "Chat (/chat with citation)", { theme: "dark" });
    await setContextTheme(emp.context, "light");

    // Click citation chip -> opens real /policies/[id]/preview with highlighted source
    await emp.page
      .getByRole("link", { name: new RegExp(expectedPolicyTitle, "i") })
      .first()
      .click();
    await expect(emp.page).toHaveURL(/\/policies\/.+\/preview\?page=\d+&chunk=/);
    await expect(emp.page.getByText("Cited Policy Source Highlighted")).toBeVisible({
      timeout: 15000,
    });

    // 2. Employee asks out-of-scope question -> abstains & creates escalated HR ticket
    await emp.page.goto("/chat", { waitUntil: "domcontentloaded" });
    await emp.page
      .getByRole("button", { name: /New Chat/i })
      .first()
      .click();
    await emp.page
      .getByLabel("Ask Policy Brain a question")
      .fill("What is the corporate helicopter travel allowance policy?");
    await emp.page.getByRole("button", { name: /^Send$/i }).click();

    await expect(
      emp.page.getByText(/No verified policy clause covered this question|Escalated to HR/i).first()
    ).toBeVisible({ timeout: 20000 });
    const ticketLink = emp.page.locator('a[href^="/helpdesk?ticket="]').first();
    await expect(ticketLink).toBeVisible({ timeout: 15000 });
    const ticketNumber = ((await ticketLink.textContent()) || "").trim();
    expect(ticketNumber).toMatch(/TKT-/);

    // 3. HR Head opens ticket, adds internal note, marks resolved
    const hr = await openPersona("hrHead", { theme: "light" });
    await hr.page.goto("/helpdesk", { waitUntil: "domcontentloaded" });
    await hr.page.getByRole("tab", { name: /^Staff Queue/i }).click();
    await hr.page.getByText(ticketNumber).first().click();

    await expect(hr.page.getByLabel(/Internal Note \(Staff Only\)/i)).toBeVisible({
      timeout: 10000,
    });
    await hr.page.getByLabel(/Internal Note \(Staff Only\)/i).check();
    await hr.page
      .getByLabel(/Reply|Message/i)
      .first()
      .fill(secretNote);
    await hr.page
      .getByRole("button", { name: /Post|Add Internal Note|Send Reply/i })
      .first()
      .click();
    await expect(hr.page.getByText(secretNote)).toBeVisible({ timeout: 10000 });

    await hr.page
      .getByLabel(/^Status$/i)
      .last()
      .selectOption("resolved");
    await hr.page.getByRole("button", { name: /Save Changes/i }).click();
    await expect(hr.page.getByText(/Updated/i).first()).toBeVisible({ timeout: 10000 });

    // Light & Dark axe scans on Helpdesk + Ticket Detail Drawer
    await expectNoSeriousA11yViolations(hr.page, "Helpdesk - Ticket Detail", { theme: "light" });
    await setContextTheme(hr.context, "dark");
    await hr.page.reload({ waitUntil: "domcontentloaded" });
    await hr.page.getByRole("tab", { name: /^Staff Queue/i }).click();
    await hr.page.getByText(ticketNumber).first().click();
    await expectNoSeriousA11yViolations(hr.page, "Helpdesk - Ticket Detail", { theme: "dark" });

    // 4. Plain Employee sees Resolved ticket while internal note is COMPLETELY invisible
    await emp.page.goto("/helpdesk", { waitUntil: "domcontentloaded" });
    await emp.page.getByText(ticketNumber).first().click();
    await expect(emp.page.getByText("Resolved").first()).toBeVisible({ timeout: 10000 });
    await expect(emp.page.getByText(secretNote)).toHaveCount(0);
  });

  test("Owner toggles Maker-Checker on Settings, self-approval blocked with MAKER_CHECKER_VIOLATION, provisions fake Spreadsheets, and passes Light & Dark axe gates", async ({
    openPersona,
  }) => {
    const tag = uniqueSuffix("mc");
    const owner = await openPersona("owner", { theme: "light" });

    // 1. Provision Google Spreadsheets (fake mode) on Settings -> Platform & Connectors
    await owner.page.goto("/settings", { waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /Platform Settings & Connectors/i, level: 1 })
    ).toBeVisible();

    const provisionBtn = owner.page.getByRole("button", { name: /Provision spreadsheets/i });
    const sheetsTable = owner.page.getByRole("table", {
      name: /Registered Google Sheets synced views/i,
    });
    await expect(provisionBtn).toBeVisible({ timeout: 15000 });
    await expect(provisionBtn).toBeEnabled({ timeout: 15000 });
    await expect(owner.page.getByText("Loading spreadsheet registry...")).toBeHidden({
      timeout: 15000,
    });
    if (!(await sheetsTable.isVisible())) {
      await provisionBtn.click();
    }
    await expect(sheetsTable.getByRole("rowheader", { name: "Employee Directory" })).toBeVisible({
      timeout: 15000,
    });
    await expect(sheetsTable.getByRole("rowheader", { name: "Leave Tracker" })).toBeVisible();
    await expect(sheetsTable.getByRole("rowheader", { name: "Attendance" })).toBeVisible();

    // Light axe scans across all 3 Settings tabs
    await expectNoSeriousA11yViolations(owner.page, "Settings - Platform & Connectors", {
      theme: "light",
    });
    await owner.page.getByRole("tab", { name: "Leave & Attendance Rules" }).click();
    await expect(owner.page.getByText("Leave Types & Allowances", { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Settings - Leave Rules", { theme: "light" });
    await owner.page.getByRole("tab", { name: "Security" }).click();
    await expect(
      owner.page.getByText("Approval Governance & Maker-Checker", { exact: true })
    ).toBeVisible({ timeout: 15000 });

    // Enable Maker-Checker enforcement if currently off
    const toggle = owner.page.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i });
    await expect(toggle).toBeEnabled({ timeout: 10000 });
    if ((await toggle.getAttribute("aria-checked")) !== "true") {
      await toggle.click();
      await expect(toggle).toHaveAttribute("aria-checked", "true", { timeout: 10000 });
    }
    await expectNoSeriousA11yViolations(owner.page, "Settings - Security", { theme: "light" });

    // Open Disable Maker-Checker confirmation dialog for axe check, then cancel
    await toggle.click();
    const disableDlg = owner.page.getByRole("dialog");
    await expect(disableDlg).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Settings - Security Disable Dialog", {
      theme: "light",
    });
    await owner.page.keyboard.press("Escape");
    await expect(disableDlg).toBeHidden();

    // 2. Submit a policy.publish approval as Owner, then attempt self-approval on /approvals
    const fd = new FormData();
    fd.append(
      "file",
      new Blob([fs.readFileSync(fixturePath("sample-policy.pdf"))], { type: "application/pdf" }),
      `mc-${tag}.pdf`
    );
    fd.append("title", `Maker Checker Test ${tag}`);
    fd.append("doc_type", "company_policy");
    fd.append("visibility", "all");
    fd.append("language", "en");
    const uploadRes = await apiFetchAs("owner", "/api/v1/policies", { method: "POST", body: fd });
    expect(uploadRes.ok).toBe(true);
    const uploaded = (await uploadRes.json()) as { id: string };
    const pubRes = await apiFetchAs("owner", `/api/v1/policies/${uploaded.id}/publish`, {
      method: "POST",
      body: JSON.stringify({ approver_role: "owner" }),
    });
    expect(pubRes.ok).toBe(true);
    const pubJson = (await pubRes.json()) as { approval_id: string };
    const shortId = pubJson.approval_id.slice(0, 8);

    expectApiStatus(owner.page, "/approve", 403);
    await owner.page.goto("/approvals", { waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText(`ID: ${shortId}`).first()).toBeVisible({
      timeout: 15000,
    });
    await owner.page
      .getByRole("button", { name: /^Approve$/i })
      .first()
      .click();
    await owner.page.getByRole("button", { name: /^Confirm Approval$/i }).click();
    await expect(
      owner.page.getByText(/Self-Approval Blocked \(Maker-Checker\)/i).first()
    ).toBeVisible({
      timeout: 10000,
    });

    await expectNoSeriousA11yViolations(owner.page, "Approvals Inbox", { theme: "light" });
    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /Approvals Inbox/i, level: 1 })
    ).toBeVisible({
      timeout: 15000,
    });
    await expect(owner.page.getByText(`ID: ${shortId}`).first()).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Approvals Inbox", { theme: "dark" });

    // Policy Gaps Light & Dark scans
    await setContextTheme(owner.context, "light");
    await owner.page.goto("/policy-gaps", { waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /^HR Policy Gaps$/i, level: 1 })
    ).toBeVisible({
      timeout: 15000,
    });
    await expect(owner.page.getByText(/Knowledge Gaps by Topic/i)).toBeVisible({
      timeout: 15000,
    });
    await expect(
      owner.page.getByText(/Aggregating abstained and down-voted policy queries/i)
    ).toBeHidden({ timeout: 15000 });
    await expectNoSeriousA11yViolations(owner.page, "Policy Gaps", { theme: "light" });
    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /^HR Policy Gaps$/i, level: 1 })
    ).toBeVisible({
      timeout: 15000,
    });
    await expect(owner.page.getByText(/Knowledge Gaps by Topic/i)).toBeVisible({
      timeout: 15000,
    });
    await expect(
      owner.page.getByText(/Aggregating abstained and down-voted policy queries/i)
    ).toBeHidden({ timeout: 15000 });
    await expectNoSeriousA11yViolations(owner.page, "Policy Gaps", { theme: "dark" });

    // Settings Dark scans
    await owner.page.goto("/settings", { waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /Platform Settings & Connectors/i, level: 1 })
    ).toBeVisible({ timeout: 15000 });
    await expect(
      owner.page
        .getByRole("table", { name: /Registered Google Sheets synced views/i })
        .getByRole("rowheader", { name: "Employee Directory" })
    ).toBeVisible({ timeout: 15000 });
    await expectNoSeriousA11yViolations(owner.page, "Settings - Platform & Connectors", {
      theme: "dark",
    });
    await owner.page.getByRole("tab", { name: "Leave & Attendance Rules" }).click();
    await expect(owner.page.getByText("Leave Types & Allowances", { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Settings - Leave Rules", { theme: "dark" });
    await owner.page.getByRole("tab", { name: "Security" }).click();
    await expect(
      owner.page.getByText("Approval Governance & Maker-Checker", { exact: true })
    ).toBeVisible({ timeout: 15000 });
    await expect(
      owner.page.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i })
    ).toBeEnabled({ timeout: 10000 });
    await expectNoSeriousA11yViolations(owner.page, "Settings - Security", { theme: "dark" });
  });
});
