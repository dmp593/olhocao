const { test, expect } = require('@playwright/test');

for (const language of ['en', 'pt']) {
  test(`hotel wizard preserves selections after errors and back navigation (${language})`, async ({ page }) => {
    await page.goto('/accounts/login/');
    await page.getByLabel('Username').fill('e2e-customer');
    await page.getByLabel('Password').fill('test-password-123');
    await page.getByRole('button', { name: 'Sign in' }).click();
    await page.context().addCookies([{ name: 'django_language', value: language, url: new URL(page.url()).origin }]);

    await page.goto('/hotel/');
    const choice = page.locator('article a[href*="?offer="]').first();
    const offerId = new URL(await choice.getAttribute('href'), page.url()).searchParams.get('offer');
    await choice.click();
    await expect(page.locator('input[name="offer_id"]:checked')).toHaveValue(offerId);
    await page.locator('#start_date').fill('2030-07-10');
    await page.locator('#end_date').fill('2030-07-12');
    await Promise.all([
      page.waitForResponse((response) => response.request().method() === 'POST' && response.url().includes('/hotel/book-now/')),
      page.locator('form[data-bound]').evaluate((form) => form.submit()),
    ]);
    await expect(page.getByRole('alert').last()).toBeVisible();
    await expect(page.locator('#start_date')).toHaveValue('2030-07-10');
    await expect(page.locator('#end_date')).toHaveValue('2030-07-12');
    await expect(page.locator('input[name="offer_id"]:checked')).toHaveValue(offerId);

    await page.locator('input[name="pet_ids"]').first().check();
    await page.locator('#end_date').fill('2030-07-10');
    await Promise.all([
      page.waitForResponse((response) => response.request().method() === 'POST' && response.url().includes('/hotel/book-now/')),
      page.locator('form[data-bound]').evaluate((form) => form.submit()),
    ]);
    await expect(page.getByRole('alert').last()).toBeVisible();
    await expect(page.locator('#end_date')).toHaveValue('2030-07-10');
    await expect(page.locator('input[name="pet_ids"]').first()).toBeChecked();
    await page.locator('#end_date').fill('2030-07-12');
    await page.locator('form[data-bound] button[type="submit"]').click();
    await expect(page).toHaveURL(/\/hotel\/book-now\/services\//);
    await page.locator('button[name="action"][value="back"]').click();
    await expect(page.locator('#start_date')).toHaveValue('2030-07-10');
    await expect(page.locator('#end_date')).toHaveValue('2030-07-12');
    await expect(page.locator('input[name="pet_ids"]').first()).toBeChecked();
    await expect(page.locator('input[name="offer_id"]:checked')).toHaveValue(offerId);
    await page.locator('form[data-bound] button[type="submit"]').click();
    await page.locator('button[type="submit"]').last().click();
    await expect(page).toHaveURL(/\/hotel\/book-now\/review\//);
    await page.locator('a[href="/hotel/book-now/services/"]').click();
    await expect(page).toHaveURL(/\/hotel\/book-now\/services\//);
  });
}
