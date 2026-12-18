const { test, expect } = require('@playwright/test');

test('enlarged password labels and home text remain inside their cards', async ({ browser, baseURL }) => {
  for (const profile of ['staff', 'customer']) {
    const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 780 } });
    await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill(profile === 'staff' ? 'e2e-operator' : 'e2e-customer');
    await page.locator('#id_password').fill(profile === 'staff' ? 'e2e-operator-password' : 'test-password-123');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    await page.goto('/accounts/password-change/');
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const problems = await page.locator('label.ui-label').evaluateAll((labels) => labels.filter((label) => {
      const container = label.closest('.ui-card').getBoundingClientRect();
      const box = label.getBoundingClientRect();
      return box.left < container.left || box.right > container.right || label.scrollWidth > label.clientWidth + 1;
    }).map((label) => label.textContent));
    expect(problems, profile).toEqual([]);
    await context.close();
  }
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 780 } });
  await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  const page = await context.newPage();
  await page.goto('/');
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  const text = page.locator('#care-principles article p').filter({ hasText: 'As reservas dependem' });
  await expect(text).toBeVisible();
  expect(await text.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await context.close();
});
