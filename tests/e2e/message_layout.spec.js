const { randomUUID } = require('node:crypto');
const { test, expect } = require('@playwright/test');

async function loginAsStaff(page) {
  await page.goto('/accounts/login/');
  await page.getByLabel('Username').fill('e2e-operator');
  await page.getByLabel('Password').fill('e2e-operator-password');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
}

async function registerCustomer(page) {
  const username = `notice-${randomUUID()}`;
  await page.goto('/accounts/signup/');
  const fields = {
    first_name: 'Beatriz',
    last_name: 'Example',
    vat: '123456789',
    phone: '912345678',
    email: `${username}@example.invalid`,
    username,
    password1: 'Comet-Hedgehog-122!',
    password2: 'Comet-Hedgehog-122!',
  };
  for (const [field, value] of Object.entries(fields)) {
    await page.locator(`#id_${field}`).fill(value);
  }
  await page.getByRole('button', { name: 'Create account', exact: true }).click();
  await expect(page.locator('main #messages-container')).toContainText('Account created.');
}

for (const [width, javaScriptEnabled] of [[320, false], [320, true], [390, true], [1440, true]]) {
  test(`customer and management notices stay outside the header at ${width}px with scripts ${javaScriptEnabled ? 'on' : 'off'}`, async ({ browser, baseURL }) => {
    for (const profile of ['customer', 'staff']) {
      const staff = profile === 'staff';
      const context = await browser.newContext({
        baseURL,
        viewport: { width, height: 900 },
        javaScriptEnabled,
        colorScheme: width === 320 ? 'dark' : 'light',
      });
      try {
        await context.addCookies([{ name: 'django_language', value: 'en', url: baseURL }]);
        const page = await context.newPage();
        if (javaScriptEnabled) await page.clock.install();
        if (staff) {
          await loginAsStaff(page);
          await page.goto('/hotel/book-now/');
          await expect(page.locator('.management-content #messages-container')).toBeVisible();
        } else {
          await registerCustomer(page);
          await page.goto('/pets/add/?return=overview');
          await page.locator('#id_name').fill('Biscoito');
          await page.locator('#id_breed').fill('Mixed Breed');
          await page.locator('#id_gender').selectOption('F');
          await page.locator('#id_birthdate').fill('2020-01-02');
          await page.locator('main form button[type=submit]').click();
          await expect(page).toHaveURL(new URL('/accounts/', baseURL).href);
        }
        const notice = page.locator('main #messages-container');
        await expect(notice).toContainText(staff ? 'Select a customer' : 'profile is ready');
        const header = page.locator(staff ? '.management-rail' : '#navbar');
        const heading = page.locator('main h1');
        const headerBox = await header.boundingBox();
        const noticeBox = await notice.boundingBox();
        expect(noticeBox.x).toBeGreaterThanOrEqual(0);
        expect(noticeBox.x + noticeBox.width).toBeLessThanOrEqual(width + 1);
        const belowHeader = noticeBox.y >= headerBox.y + headerBox.height - 1;
        const besideSidebar = staff && noticeBox.x >= headerBox.x + headerBox.width - 1;
        expect(belowHeader || besideSidebar).toBe(true);

        const close = notice.getByRole('button', { name: 'Close', exact: true });
        if (javaScriptEnabled) {
          await page.evaluate(() => document.fonts.ready);
          const headingBefore = (await heading.boundingBox()).y;
          await page.clock.fastForward(6000);
          await expect(notice).toBeVisible();
          expect((await heading.boundingBox()).y).toBeCloseTo(headingBefore, 0);

          if (width < 1440) {
            const menu = page.locator(staff ? '#management-menu-button' : '#mobile-menu-button');
            await menu.click();
            await expect(menu).toHaveAttribute('aria-expanded', 'true');
            await page.keyboard.press('Escape');
            await expect(menu).toHaveAttribute('aria-expanded', 'false');
          } else {
            await header.getByRole('link').first().click({ trial: true });
          }

          await close.focus();
          await page.keyboard.press('Enter');
          await expect(notice).toHaveCount(0);
          await expect(page.locator('main')).toBeFocused();
        } else {
          await expect(close).toHaveCount(0);
          await expect(notice).toBeVisible();
        }
      } finally {
        await context.close();
      }
    }
  });
}
