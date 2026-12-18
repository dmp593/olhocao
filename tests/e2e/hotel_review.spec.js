const { expect, test } = require("@playwright/test");

test.use({ viewport: { width: 320, height: 807 }, locale: "en-US" });

test("hotel review shows its full price and the total beside confirmation on mobile", async ({ page }) => {
  await page.goto("/accounts/login/");
  await page.getByLabel("Username").fill("e2e-customer");
  await page.getByLabel("Password").fill("test-password-123");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.goto("/hotel/book-now/");
  await page.locator("input[name='offer_id']").first().check();
  await page.locator("input[name='pet_ids']").first().check();
  await page.locator("#start_date").fill("2030-07-10");
  await page.locator("#end_date").fill("2030-07-12");
  await page.locator("form[data-bound] button[type='submit']").click();
  await expect(page).toHaveURL(/\/hotel\/book-now\/services\//);
  const optionalQuantity = page.locator("[data-service-row] input[name$='-quantity']").first();
  if (await optionalQuantity.count()) await optionalQuantity.fill("2");
  await page.getByRole("button", { name: /Review booking/ }).click();
  await expect(page).toHaveURL(/\/hotel\/book-now\/review\//);

  const prices = page.getByRole("region", { name: "Pricing Summary" });
  await expect(prices.getByText(/2 nights/)).toBeVisible();
  await expect(page.getByRole("region", { name: "Stay Details" }).getByText("2 nights")).toBeVisible();
  await expect(page.getByText("Promotion code", { exact: true })).toHaveCount(1);
  await expect(page.getByRole("textbox", { name: "Promotion code" })).toBeVisible();
  const grandTotal = prices.locator("#booking-review-grand-total");
  const value = (await grandTotal.locator("dd").innerText()).replace(/\s+/g, " ");
  const confirm = page.getByRole("button", { name: /Confirm & Pay Now/ });
  const paymentTotal = page.locator(".hotel-review-confirm p");
  await expect(confirm).toHaveAccessibleDescription(`Grand Total ${value}`);
  await expect(paymentTotal.locator("strong")).toHaveText(value);
  await expect(paymentTotal).toHaveAttribute("aria-hidden", "true");

  for (const width of [320, 375]) {
    await page.setViewportSize({ width, height: 807 });
    await grandTotal.scrollIntoViewIfNeeded();
    await expect(grandTotal).toBeInViewport();
    const clippedAmounts = await prices.locator("dd").evaluateAll((amounts) =>
      amounts.some((amount) => {
        const bounds = amount.getBoundingClientRect();
        return bounds.left < 0 || bounds.right > innerWidth || amount.scrollWidth > amount.clientWidth + 1;
      }),
    );
    expect(clippedAmounts).toBe(false);
    await confirm.scrollIntoViewIfNeeded();
    await expect(paymentTotal).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  }

  await page.getByRole("textbox", { name: "Promotion code" }).fill("NAOEXISTE");
  await page.getByRole("button", { name: "Apply code" }).click();
  const promotionError = page.locator("[data-error-focus]");
  const promotionCode = page.getByRole("textbox", { name: "Promotion code" });
  await expect(promotionError).toBeFocused();
  await expect(promotionCode).toHaveAttribute("aria-invalid", "true");
  await expect(promotionCode).toHaveAttribute("aria-describedby", "promotion-code-error");
  await expect(page.locator("form[action$='/confirm/']")).toHaveCount(0);
  await expect(page.getByRole("link", { name: /Back to Services/ })).toBeVisible();
  await promotionError.getByRole("link", { name: "Correct code" }).press("Enter");
  await expect(promotionCode).toBeFocused();
  await page.getByRole("link", { name: "Continue without discount" }).click();
  await expect(page).toHaveURL(/\/hotel\/book-now\/review\/$/);
  await expect(confirm).toBeVisible();

  await page.setViewportSize({ width: 320, height: 807 });
  await page.evaluate(() => { document.documentElement.style.fontSize = "200%"; });
  const enlarged = await page.evaluate(() => {
    const total = document.querySelector("#booking-review-grand-total dd");
    const text = document.createRange();
    text.selectNodeContents(total);
    const steps = [...document.querySelectorAll(".ui-booking-step")].map((step) =>
      step.getBoundingClientRect(),
    );
    return {
      amountLines: text.getClientRects().length,
      currencyFits: [...text.getClientRects()].every((rect) =>
        rect.left >= 0 && rect.right <= innerWidth,
      ),
      stepsDoNotOverlap: steps.every((step, index) =>
        index === 0 || step.top >= steps[index - 1].bottom,
      ),
    };
  });
  expect(enlarged).toEqual({ amountLines: 1, currencyFits: true, stepsDoNotOverlap: true });
});
