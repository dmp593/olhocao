const { test, expect } = require('@playwright/test');

test('secondary pages fit enlarged text and contact actions stay accessible', async ({ browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== '1', 'Requires the isolated daily demo dataset');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
  await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  const page = await context.newPage();
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-admin');
  await page.locator('#id_password').fill('e2e-admin-password');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await page.evaluate(() => localStorage.setItem('olhocao-theme', 'dark'));
  for (const path of ['/backoffice/contacts-requests/', '/backoffice/activities/trainers/', '/backoffice/activities/schedules/', '/backoffice/activities/service-requests/2/', '/hotel/bookings/4/refund/', '/about-us/', '/privacy-policy/', '/backoffice/catalog/types/6/']) {
    expect((await page.goto(path)).status(), path).toBe(200);
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const issues = await page.evaluate(() => {
      const problems = [];
      if (document.documentElement.scrollWidth > innerWidth + 1) problems.push('page overflow');
      for (const el of document.querySelectorAll('main p, main dt, main dd, main a, main h2, main h3, main label')) {
        if (!el.getClientRects().length || !el.clientWidth) continue;
        if (el.scrollWidth > el.clientWidth + 1) problems.push(`${el.tagName}: ${el.textContent.trim().slice(0, 60)}`);
      }
      for (const el of document.querySelectorAll('.management-price-group')) {
        const box = el.getBoundingClientRect();
        if (box.left < -1 || box.right > innerWidth + 1) problems.push('price group outside viewport');
      }
      return problems;
    });
    expect(issues, path).toEqual([]);
    if (path.includes('contacts-requests')) {
      await expect(page.locator('summary a, summary button, summary input')).toHaveCount(0);
      const names = await page.locator('input[name="selected_requests"]').evaluateAll((items) => items.map((item) => item.getAttribute('aria-label')));
      expect(names.length).toBeGreaterThan(0);
      expect(new Set(names).size).toBe(names.length);
      const targets = await page.locator('input[name="selected_requests"] + *, a[href^="mailto:"], a[href^="tel:"]').evaluateAll((items) => items.map((item) => ({ width: item.getBoundingClientRect().width, height: item.getBoundingClientRect().height })));
      expect(targets.every((item) => item.width >= 24 && item.height >= 24)).toBe(true);
      const labels = await page.locator('input[name="selected_requests"]').evaluateAll((items) => items.map((item) => ({ width: item.parentElement.getBoundingClientRect().width, height: item.parentElement.getBoundingClientRect().height })));
      expect(labels.every((item) => item.width >= 24 && item.height >= 24)).toBe(true);
      await page.locator('input[name="selected_requests"]').first().check();
      await expect(page.locator('[data-selection-submit]')).toBeEnabled();
      const summary = page.locator('main summary').first();
      await summary.focus();
      await page.keyboard.press('Enter');
      await expect(summary.locator('..')).toHaveAttribute('open', '');
    }
  }
  await context.close();
});
