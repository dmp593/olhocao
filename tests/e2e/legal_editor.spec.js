const { test, expect } = require("@playwright/test");

test.use({ viewport: { width: 320, height: 800 } });

async function expectReadablePublications(page, path, panelSelector) {
  await page.goto(path);
  const rows = page.locator(panelSelector).locator("li.management-site-area-row");
  await expect(rows).toHaveCount(2);

  const layout = await rows.evaluateAll(async (rows) => {
    await document.fonts.ready;
    const root = document.documentElement;
    root.style.fontSize = "200%";
    const roomForTitle = 5 * parseFloat(getComputedStyle(root).fontSize);
    const siteColumn = document.querySelector(".management-site-areas");
    const overlaps = (a, b) => (
      a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top
    );

    return {
      columnVisible: !siteColumn || siteColumn.getBoundingClientRect().width > 0,
      noHorizontalScroll: root.scrollWidth <= root.clientWidth + 1,
      sectionHeadingsReadable: [...document.querySelectorAll(".management-site-areas .management-site-panel-heading h2")].every(
        (heading) => heading.getBoundingClientRect().width >= roomForTitle,
      ),
      rows: rows.map((row) => {
        const title = row.querySelector("h3").getBoundingClientRect();
        const status = row.querySelector(".management-payment-badge").getBoundingClientRect();
        const link = row.querySelector(".management-site-link").getBoundingClientRect();
        return title.width >= roomForTitle && status.width > 0 && link.width > 0 && !overlaps(status, link);
      }),
    };
  });

  expect(layout).toEqual({ columnVisible: true, noHorizontalScroll: true, sectionHeadingsReadable: true, rows: [true, true] });
}

test("legal sections and clauses remain editable with enlarged text", async ({ page, browser, baseURL }) => {
  await page.goto("/accounts/login/");
  await page.getByLabel("Username").fill("e2e-admin");
  await page.getByLabel("Password").fill("e2e-admin-password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.goto("/backoffice/legal-documents/create/?type=terms");
  await page.getByRole("button", { name: "Ver em português" }).click();
  await page.locator("html").evaluate((root) => { root.style.fontSize = "200%"; });

  const addSection = page.getByRole("button", { name: "Adicionar Secção" });
  const clauses = (number) => page.getByRole("region", { name: `Cláusulas Secção ${number}`, exact: true });
  await expect(page.getByRole("region", { name: /^Cláusulas/ })).toHaveCount(0);
  await addSection.press("Enter");
  await expect(page.getByLabel("Título em português", { exact: true })).toBeFocused();
  await clauses(1).getByRole("button", { name: "Adicionar Cláusula" }).press("Enter");
  await expect(clauses(1).getByLabel("Cláusula em português")).toBeFocused();

  await addSection.press("Enter");
  const addClause = clauses(2).getByRole("button", { name: "Adicionar Cláusula" });
  await addClause.press("Enter");
  await clauses(2).getByLabel("Cláusula em inglês").fill("Text for the second section");
  await addClause.press("Enter");
  await clauses(2).getByRole("button", { name: "Remover cláusula" }).last().press("Enter");
  await expect(addClause).toBeFocused();

  await page.getByRole("button", { name: "Remover secção" }).first().press("Enter");
  await expect(addSection).toBeFocused();
  await expect(clauses(2)).toHaveCount(0);
  const textarea = clauses(1).getByRole("textbox", { name: "Cláusula em inglês" });
  await expect(textarea).toHaveValue("Text for the second section");
  await addSection.press("Enter");
  await expect(clauses(2)).toBeVisible();

  await expect.poll(async () => (await textarea.boundingBox()).width).toBeGreaterThan(180);
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  )).toBeLessThanOrEqual(1);

  // An empty effective date exercises the server's validation response without saving a document.
  await page.locator("[data-legal-document-editor]").evaluate((form) => { form.noValidate = true; });
  await page.getByRole("button", { name: "Guardar Documento" }).press("Enter");
  await expect(page.getByRole("region", { name: /^Cláusulas/ })).toHaveCount(2);
  await expect(textarea).toHaveValue("Text for the second section");
  await expect(page.locator("[data-legal-section][hidden]")).toHaveCount(1);
  await expect(page.locator("[data-legal-clause][hidden]")).toHaveCount(1);

  await expectReadablePublications(page, "/backoffice/legal-documents/", "[aria-labelledby='publication-status-title']");
  await expectReadablePublications(page, "/backoffice/site-content/#site-legal", "#site-legal");

  const desktop = await browser.newPage({
    baseURL,
    storageState: await page.context().storageState(),
    viewport: { width: 1024, height: 800 },
  });
  try {
    await expectReadablePublications(desktop, "/backoffice/site-content/#site-legal", "#site-legal");
  } finally {
    await desktop.close();
  }
});
