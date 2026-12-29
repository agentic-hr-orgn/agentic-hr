import { fixturePath, uniqueSuffix } from "../support/data";
import { expect, expectNoSeriousA11yViolations, setContextTheme, test } from "../support/fixtures";

test.describe("Live Stage 5 — Policy Ingestion, Bilingual Search, Preview, Publish & Onboarding", () => {
  test("Owner uploads PDF & bilingual DOCX, confirms indexed, searches, previews, submits publish, archives via ConfirmDialog, and passes Light & Dark axe gates", async ({
    openPersona,
  }) => {
    const tag = uniqueSuffix("pol");
    const pdfTitle = `Remote Work Expense ${tag}`;
    const docxTitle = `Hybrid Bilingual Guide ${tag}`;

    const owner = await openPersona("owner", { theme: "light" });
    await owner.page.goto("/policies", { waitUntil: "domcontentloaded" });
    await expect(
      owner.page.getByRole("heading", { name: /Corporate Policy Brain \(Bilingual RAG\)/i })
    ).toBeVisible();

    // Upload deterministic PDF fixture
    await owner.page
      .getByLabel(/Policy Title|Title/i)
      .first()
      .fill(pdfTitle);
    await owner.page
      .locator('input[type="file"]')
      .first()
      .setInputFiles(fixturePath("sample-policy.pdf"));
    await owner.page
      .getByRole("button", { name: /Upload|Submit Policy/i })
      .first()
      .click();

    await expect(owner.page.getByText(pdfTitle).first()).toBeVisible({ timeout: 20000 });
    const pdfRow = owner.page.locator("tr", { hasText: pdfTitle }).first();
    await expect(pdfRow.getByText(/Indexed/i).first()).toBeVisible({ timeout: 20000 });

    // Upload deterministic bilingual DOCX fixture
    await owner.page
      .getByLabel(/Policy Title|Title/i)
      .first()
      .fill(docxTitle);
    await owner.page
      .locator('input[type="file"]')
      .first()
      .setInputFiles(fixturePath("sample-policy-bilingual.docx"));
    await owner.page
      .getByRole("button", { name: /Upload|Submit Policy/i })
      .first()
      .click();

    await expect(owner.page.getByText(docxTitle).first()).toBeVisible({ timeout: 20000 });
    const docxRow = owner.page.locator("tr", { hasText: docxTitle }).first();
    await expect(docxRow.getByText(/Indexed/i).first()).toBeVisible({ timeout: 20000 });

    // Light axe scan on Policy Library
    await expectNoSeriousA11yViolations(owner.page, "Policies - Library", { theme: "light" });

    // Submit publish approval on PDF row (draft -> review)
    await pdfRow.getByRole("button", { name: /Submit for Publish/i }).click();
    await expect(pdfRow.getByText(/Review/i).first()).toBeVisible({ timeout: 10000 });

    // Archive bilingual DOCX via Radix ConfirmDialog (alertdialog)
    await docxRow.getByRole("button", { name: `Archive policy ${docxTitle}` }).click();
    const confirmDialog = owner.page.locator('[role="alertdialog"]');
    await expect(confirmDialog).toBeVisible();
    await expectNoSeriousA11yViolations(owner.page, "Policies - Archive ConfirmDialog", {
      theme: "light",
    });
    await confirmDialog.getByRole("button", { name: /Archive/i }).click();
    await expect(confirmDialog).toBeHidden({ timeout: 10000 });

    // Bilingual Search tab returns expected chunk/section from seeded active handbook
    await owner.page.getByRole("tab", { name: /Bilingual Search/i }).click();
    const searchBox = owner.page.getByRole("searchbox");
    await searchBox.fill("annual leave 20 days");
    const searchBtn = owner.page.getByRole("button", { name: /Search Policies/i });
    await searchBtn.click();
    await expect(owner.page.getByText(/Acme Leave & Working Hours Handbook/i).first()).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Policies - Bilingual Search", {
      theme: "light",
    });

    // OCR & Review Queue tab
    await owner.page.getByRole("tab", { name: /OCR & Review Queue/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Policies - OCR & Review Queue", {
      theme: "light",
    });

    // Policy Preview page
    await owner.page.getByRole("tab", { name: /Policy Library/i }).click();
    await owner.page
      .locator("tr", { hasText: pdfTitle })
      .first()
      .getByRole("link", { name: /Preview/i })
      .click();
    await expect(owner.page).toHaveURL(/\/policies\/.+\/preview/);
    await expect(owner.page.getByText(/PKR 5000|internet stipend/i).first()).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Policy Preview", { theme: "light" });

    // Dark theme scans on Preview & /policies tabs
    const previewUrl = owner.page.url();
    await setContextTheme(owner.context, "dark");
    await owner.page.goto(previewUrl, { waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText(/PKR 5000|internet stipend/i).first()).toBeVisible({
      timeout: 15000,
    });
    await expectNoSeriousA11yViolations(owner.page, "Policy Preview", { theme: "dark" });

    await owner.page.goto("/policies", { waitUntil: "domcontentloaded" });
    await expect(owner.page.getByText(pdfTitle).first()).toBeVisible({ timeout: 15000 });
    await expectNoSeriousA11yViolations(owner.page, "Policies - Library", { theme: "dark" });
    await owner.page.getByRole("tab", { name: /Bilingual Search/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Policies - Bilingual Search", {
      theme: "dark",
    });
    await owner.page.getByRole("tab", { name: /OCR & Review Queue/i }).click();
    await expectNoSeriousA11yViolations(owner.page, "Policies - OCR & Review Queue", {
      theme: "dark",
    });
  });

  test("Onboarding Wizard Steps 1-5 pass WCAG 2.1 AA in Light & Dark themes", async ({
    openPersona,
  }) => {
    const owner = await openPersona("owner", { theme: "light" });
    for (const theme of ["light", "dark"] as const) {
      await setContextTheme(owner.context, theme);
      await owner.page.goto("/onboarding", { waitUntil: "domcontentloaded" });
      await expect(
        owner.page.getByRole("heading", { name: /Workspace Onboarding Wizard/i })
      ).toBeVisible();
      await expectNoSeriousA11yViolations(owner.page, "Onboarding - Step 1", { theme });

      await owner.page
        .getByRole("button", { name: /Upload Policies/i })
        .first()
        .click();
      await expectNoSeriousA11yViolations(owner.page, "Onboarding - Step 2", { theme });

      await owner.page
        .getByRole("button", { name: /Company Structure/i })
        .first()
        .click();
      await expectNoSeriousA11yViolations(owner.page, "Onboarding - Step 3", { theme });

      await owner.page
        .getByRole("button", { name: /Add Employees/i })
        .first()
        .click();
      await expectNoSeriousA11yViolations(owner.page, "Onboarding - Step 4", { theme });

      await owner.page
        .getByRole("button", { name: /Test & Launch/i })
        .first()
        .click();
      await expect(owner.page.getByText(/Google Workspace Connectors OK/i)).toBeVisible();
      await expectNoSeriousA11yViolations(owner.page, "Onboarding - Step 5", { theme });
    }
  });
});
