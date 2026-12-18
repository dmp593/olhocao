const { test, expect } = require('@playwright/test');

test('shared account and booking pages use the correct shell and expose payment anchor', async ({ browser, baseURL }) => {
  for (const profile of ['staff', 'customer']) {
    const context = await browser.newContext({ baseURL });
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill(profile === 'staff' ? 'e2e-operator' : 'e2e-customer');
    await page.locator('#id_password').fill(profile === 'staff' ? 'e2e-operator-password' : 'test-password-123');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    for (const theme of ['light', 'dark']) {
      await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 900 });
        for (const path of ['/accounts/password-change/', '/hotel/bookings/1/#booking-payment-title']) {
          const response = await page.goto(path);
          expect(response.status()).toBe(200);
          await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', theme);
          if (profile === 'staff') {
            await expect(page.locator('body')).toHaveClass(/management-shell/);
            await expect(page.locator('main .ui-patterned-page')).toHaveCount(0);
            await expect(page.locator('link[href*="management.css"]')).toHaveCount(1);
            const brand = page.locator('.management-brand-mark');
            await expect(brand).toBeVisible();
            const brandWidth = await brand.evaluate((el) => el.getBoundingClientRect().width);
            expect(brandWidth).toBeLessThan(80);
            if (width < 992) await page.locator('#management-menu-button').click();
            await expect(page.locator('.management-nav-link').first()).toBeVisible();
            expect(await page.locator('.management-nav-link').first().evaluate((el) => getComputedStyle(el).display)).toBe('flex');
            if (path.includes('password-change')) {
              const colors = await page.locator('input.ui-field').first().evaluate((el) => ({ field: getComputedStyle(el).backgroundColor, surface: getComputedStyle(el.closest('.ui-card')).backgroundColor }));
              expect(colors.field).toBe(colors.surface);
            }
          } else {
            await expect(page.locator('#navbar')).toBeVisible();
            await expect(page.locator('body')).not.toHaveClass(/management-shell/);
            await expect(page.locator('link[href*="management.css"]')).toHaveCount(0);
          }
          if (path.includes('#')) {
            const heading = page.locator('#booking-payment-title');
            await expect(heading).toBeVisible();
            const bounds = await heading.boundingBox();
            expect(bounds.y).toBeGreaterThanOrEqual(profile === 'customer' ? 80 : 0);
          }
        }
      }
    }
    await context.close();
  }
});
