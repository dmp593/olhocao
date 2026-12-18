const { test, expect } = require('@playwright/test');

test('public navigation keeps a continuous bar and opaque menus for every profile', async ({ browser, baseURL }) => {
  for (const profile of ['anonymous', 'customer', 'staff']) {
    const context = await browser.newContext({ baseURL, viewport: { width: 1800, height: 1010 }, deviceScaleFactor: 2 });
    const page = await context.newPage();
    if (profile !== 'anonymous') {
      await page.goto('/accounts/login/');
      await page.locator('#id_username').fill(profile === 'staff' ? 'e2e-operator' : 'e2e-customer');
      await page.locator('#id_password').fill(profile === 'staff' ? 'e2e-operator-password' : 'test-password-123');
      await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    }
    for (const language of ['pt', 'en']) {
      await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
      for (const theme of ['light', 'dark']) {
        await page.goto('/');
        await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
        for (const width of [1800, 900, 320]) {
          await page.setViewportSize({ width, height: 1010 });
          await page.reload();
          await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', theme);
          const menu = page.locator('#public-navigation-menu');
          const button = page.locator('#mobile-menu-button');
          if (width < 1280) await button.click();
          await expect(menu.getByRole('link', { name: 'Hotel', exact: true })).toBeVisible();
          await expect(menu.getByRole('link', { name: 'Hotel', exact: true })).toHaveAttribute('href', '/hotel/');
          const background = () => menu.evaluate((el) => getComputedStyle(el).backgroundColor);
          if (width >= 1280) {
            expect(await background()).toBe('rgba(0, 0, 0, 0)');
            await page.evaluate(() => window.scrollTo(0, 500));
            expect(await background()).toBe('rgba(0, 0, 0, 0)');
            const themePanel = menu.locator('[data-theme-desktop-picker]');
            await themePanel.locator('summary').click();
            await expect(themePanel.locator('.ui-menu-panel')).toBeVisible();
            expect(await themePanel.locator('.ui-menu-panel').evaluate((el) => getComputedStyle(el).backgroundColor)).not.toBe('rgba(0, 0, 0, 0)');
            await themePanel.locator('summary').click();
          } else {
            expect(await background()).not.toBe('rgba(0, 0, 0, 0)');
          }
          if (profile !== 'anonymous') {
            const account = menu.locator('details[data-dropdown]').filter({ has: page.locator('form[action*="logout"]') });
            await account.locator('summary').click();
            const panel = account.locator('.ui-menu-panel');
            await expect(panel).toBeVisible();
            expect(await panel.evaluate((el) => getComputedStyle(el).backgroundColor)).not.toBe('rgba(0, 0, 0, 0)');
          }
          // Enlarged text exercises the navigation at the same effective width as zoom.
          await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
          await expect(menu.getByRole('link', { name: 'Hotel', exact: true })).toBeVisible();
        }
      }
    }
    expect((await page.goto('/hotel/')).status()).toBe(200);
    await context.close();
  }
});
