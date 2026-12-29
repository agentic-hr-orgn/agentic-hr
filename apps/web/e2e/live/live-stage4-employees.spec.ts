import fs from "node:fs";
import { fixturePath, readFileSha256, uniqueSuffix } from "../support/data";
import { expect, expectNoSeriousA11yViolations, setContextTheme, test } from "../support/fixtures";

test.describe("Live Stage 4 — Employees Directory, RBAC, Wildcard Search & Document Vault", () => {
  test("Owner searches literal % and _, scans drawers/dialogs in Light & Dark, and creates an employee", async ({
    openPersona,
  }) => {
    const tag = uniqueSuffix("emp");
    const newName = `E2E Test ${tag}`;
    const newEmail = `${tag}@acme-tech.example`;

    const owner = await openPersona("owner", { theme: "light" });
    await owner.page.goto("/employees", { waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText("Amna Khan").first()).toBeVisible();

    // Literal SQL LIKE wildcards (%%) and (__) (2+ chars to meet MIN_EMPLOYEE_SEARCH_CHARS=2)
    // must be escaped via escape_like(..., escape="\\") and not match arbitrary employees.
    const searchInput = owner.page.getByRole("searchbox").first();
    await searchInput.fill("%%");
    await owner.page.waitForTimeout(450);
    await expect(owner.page.getByText("Amna Khan")).toHaveCount(0);

    await searchInput.fill("__");
    await owner.page.waitForTimeout(450);
    await expect(owner.page.getByText("Amna Khan")).toHaveCount(0);

    await searchInput.fill("");
    await expect(owner.page.getByText("Amna Khan").first()).toBeVisible();

    // Light theme axe scans: list, profile drawer, add-employee dialog
    await expectNoSeriousA11yViolations(owner.page, "Employees Directory", { theme: "light" });
    await owner.page.getByText("Amna Khan").first().click();
    await expect(owner.page.getByRole("dialog")).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Employee Profile Drawer", { theme: "light" });
    await owner.page.keyboard.press("Escape");
    await expect(owner.page.getByRole("dialog")).toBeHidden();

    await owner.page.getByRole("button", { name: /Add Employee/i }).click();
    const addDialog = owner.page.getByRole("dialog");
    await expect(addDialog).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Add Employee Dialog", { theme: "light" });

    // Create a new employee with unique per-run suffix (employee code is generated server-side)
    await addDialog.getByLabel(/Full Name/i).fill(newName);
    await addDialog.getByLabel(/Work Email/i).fill(newEmail);
    await addDialog.getByLabel(/Job Title/i).fill("QA Automation Engineer");
    await addDialog.getByLabel(/Join Date/i).fill("2026-06-01");
    await addDialog.getByRole("button", { name: /^Create Employee$/i }).click();
    await expect(addDialog).toBeHidden({ timeout: 15000 });

    await searchInput.fill(newEmail);
    await expect(owner.page.getByText(newName)).toBeVisible({ timeout: 10000 });

    // Dark theme axe scans: list, profile drawer, add-employee dialog
    await searchInput.fill("");
    await setContextTheme(owner.context, "dark");
    await owner.page.reload({ waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText("Amna Khan").first()).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Employees Directory", { theme: "dark" });

    await owner.page.getByText("Amna Khan").first().click();
    await expect(owner.page.getByRole("dialog")).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Employee Profile Drawer", { theme: "dark" });
    await owner.page.keyboard.press("Escape");
    await expect(owner.page.getByRole("dialog")).toBeHidden();

    await owner.page.getByRole("button", { name: /Add Employee/i }).click();
    await expect(owner.page.getByRole("dialog")).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Add Employee Dialog", { theme: "dark" });
    await owner.page.keyboard.press("Escape");
  });

  test("Manager edits only direct report fields, never sees CNIC doc type, rejects 10MB+1 client-side, and uploads/downloads byte-identical PDF", async ({
    openPersona,
  }, testInfo) => {
    const tag = uniqueSuffix("mgr");
    const newPhone = `+92-300-${String(Date.now()).slice(-7)}`;
    const newTitle = `Staff Lead ${tag.slice(-6)}`;
    const pdfPath = fixturePath("sample-policy.pdf");
    const expectedSha = readFileSha256(pdfPath);
    const docTitle = `Live Vault Cert ${tag}`;

    const manager = await openPersona("manager", { theme: "light" });
    await manager.page.goto("/employees", { waitUntil: "domcontentloaded" });
    const mgrSearch = manager.page.getByRole("searchbox").first();
    await mgrSearch.fill("Zainab Ali");
    await expect(manager.page.getByText("Zainab Ali").first()).toBeVisible({ timeout: 10000 });

    // Open direct report Zainab Ali (EMP-006 reports directly to Tariq Mahmood EMP-003)
    await manager.page.getByText("Zainab Ali").first().click();
    const drawer = manager.page.getByRole("dialog");
    await expect(drawer).toBeVisible();

    // Edit allowed direct-report fields (phone & job title)
    await drawer.getByRole("button", { name: /Edit Profile/i }).click();
    await drawer.getByLabel(/^Phone$/i).fill(newPhone);
    await drawer.getByLabel(/Job Title/i).fill(newTitle);
    await drawer.getByRole("button", { name: /Save Changes/i }).click();
    await expect(drawer.getByText(/Profile updated|saved/i).first()).toBeVisible({
      timeout: 10000,
    });

    // Switch to Document Vault tab
    await drawer.getByRole("tab", { name: /Document Vault/i }).click();

    // CNIC document type MUST NOT be available to non-HR-Head Managers
    const docTypeSelect = drawer.getByLabel(/Document Type/i);
    const optionValues = await docTypeSelect
      .locator("option")
      .evaluateAll((opts) => opts.map((o) => (o as HTMLOptionElement).value.toLowerCase()));
    expect(optionValues).not.toContain("cnic");

    // 10 MB + 1 byte client-side rejection (zero 500 request sent)
    const oversizedBuf = Buffer.alloc(10 * 1024 * 1024 + 1, 0x41);
    const fileInput = drawer.locator('input[type="file"]');
    await drawer.getByLabel(/Document Title|Title/i).fill(`Oversized ${tag}`);
    await fileInput.setInputFiles({
      name: "oversized.pdf",
      mimeType: "application/pdf",
      buffer: oversizedBuf,
    });
    await expect(drawer.getByText(/10\s*MB|exceeds|too large/i).first()).toBeVisible();
    await expect(drawer.getByRole("button", { name: /Upload Document/i })).toBeDisabled();

    // Valid small PDF upload -> byte-identical download under testInfo.outputPath()
    await docTypeSelect.selectOption("certificate");
    await drawer.getByLabel(/Document Title|Title/i).fill(docTitle);
    await fileInput.setInputFiles(pdfPath);
    await drawer.getByRole("button", { name: /Upload Document/i }).click();

    const downloadBtn = drawer.getByRole("button", {
      name: `Download document ${docTitle}`,
    });
    await expect(downloadBtn).toBeVisible({ timeout: 15000 });

    const [download] = await Promise.all([
      manager.page.waitForEvent("download"),
      downloadBtn.click(),
    ]);
    const savedPath = testInfo.outputPath("downloaded-doc.pdf");
    await download.saveAs(savedPath);
    expect(fs.existsSync(savedPath)).toBe(true);
    expect(readFileSha256(savedPath)).toBe(expectedSha);
  });

  test("Plain Employee sees restricted directory fields and no Add Employee button", async ({
    openPersona,
  }) => {
    const employee = await openPersona("employee", { theme: "light" });
    await employee.page.goto("/employees", { waitUntil: "domcontentloaded" });
    await expect(
      employee.page.getByRole("heading", { name: /Employee Directory & Sheets Synchronization/i })
    ).toBeVisible();
    await expect(employee.page.getByRole("button", { name: /Add Employee/i })).toHaveCount(0);
    await expect(employee.page.getByText("Restricted").first()).toBeVisible();
  });
});
