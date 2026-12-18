const { test, expect } = require('@playwright/test');

test('discounted activity review explains its price and terms on mobile', async ({ browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== '1', 'Requires the isolated daily demo dataset');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
  const page = await context.newPage();
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await page.goto('/activities/');
  const path = await page.locator('article').filter({ hasText: 'Five-day daycare pack' }).locator('a').getAttribute('href');
  for (const language of ['en', 'pt']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    for (const theme of ['light', 'dark']) {
      await page.goto(path);
      await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
      await page.reload();
      await expect(page.locator('[data-catalog-terms]')).toContainText(language === 'pt' ? '5 dias' : '5 days');
      await page.locator('select[name="pet"]').selectOption({ index: 1 });
      await page.locator('input[name="promotion_code"]').fill('ATL5');
      await page.locator('button[name="action"][value="review_purchase"]').click();
      await expect(page.locator('[data-checkout-original]')).toContainText(language === 'pt' ? '49,90' : '49.90');
      await expect(page.locator('[data-checkout-discount]')).toContainText(language === 'pt' ? '5,00' : '5.00');
      await expect(page.locator('[data-checkout-total]')).toContainText(language === 'pt' ? '44,90' : '44.90');
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      const issues = await page.evaluate(() => [...document.querySelectorAll('main dt, main dd, main label, main button')].filter((el) => el.getClientRects().length && el.clientWidth && el.scrollWidth > el.clientWidth + 1).map((el) => el.textContent.trim()));
      expect(issues, `${language} ${theme}`).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    }
  }
  await context.close();
});
