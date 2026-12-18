const { expect, test } = require("@playwright/test");

test.use({ viewport: { width: 320, height: 807 }, locale: "en-US" });

test("signup starts at the top and links a server error to the invalid field", async ({ page }) => {
  await page.goto("/accounts/signup/");
  await page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  expect(await page.evaluate(() => [scrollY, document.activeElement.tagName])).toEqual([0, "BODY"]);
  await expect(page.getByRole("heading", { name: "Create account" })).toBeInViewport();

  const firstName = page.locator("#id_first_name");
  const lastName = page.locator("#id_last_name");
  const taxNumber = page.locator("#id_vat");
  await expect(firstName).toBeInViewport();
  await firstName.press("Tab");
  await expect(lastName).toBeFocused();
  await lastName.press("Tab");
  await expect(taxNumber).toBeFocused();
  await expect(taxNumber).toHaveAttribute("inputmode", "text");

  await firstName.fill("Eva");
  await lastName.fill("Silva");
  await taxNumber.fill("PT 123456780");
  await page.locator("#id_phone").fill("912345678");
  await page.locator("#id_email").fill("signup-validation@example.com");
  await page.locator("#id_username").fill("signup-validation");
  await page.locator("#id_password1").fill("Comet-Hedgehog-122!");
  await page.locator("#id_password2").fill("Comet-Hedgehog-122!");
  const response = page.waitForResponse(
    (result) => result.request().method() === "POST" && result.url().endsWith("/accounts/signup/"),
  );
  await page.getByRole("button", { name: "Create account" }).click();
  expect((await response).status()).toBe(200);
  const summary = page.locator("[data-error-focus]");
  await expect(summary).toBeFocused();
  await expect(summary).toContainText("Enter a valid Portuguese tax number.");

  await summary.getByRole("link", { name: "VAT Number" }).press("Enter");
  await expect(taxNumber).toBeFocused();
  await expect(taxNumber).toHaveAttribute("aria-invalid", "true");
});
