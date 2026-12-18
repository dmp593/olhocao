const { test, expect } = require('@playwright/test');

for (const language of ['pt', 'en']) {
  test(`contact map is requested only after activation (${language})`, async ({ page, baseURL }) => {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    const requests = [];
    await page.route('https://www.google.com/**', async (route) => {
      requests.push(route.request().url());
      await route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>Map</title>' });
    });
    await page.goto('/contact-us/');
    const section = page.locator('section[aria-labelledby="contact-location-title"]');
    await expect(section.locator('address')).not.toBeEmpty();
    await expect(section.locator('a[href]')).toHaveCount(1);
    await expect(section.locator('iframe')).toHaveCount(0);
    expect(requests).toEqual([]);
    const button = section.locator('[data-map-toggle]');
    await expect(button).toBeVisible();
    await expect(button).toHaveAttribute('aria-expanded', 'false');
    await button.focus();
    await page.keyboard.press('Enter');
    await expect(button).toHaveAttribute('aria-expanded', 'true');
    await expect(section.locator('iframe')).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await page.keyboard.press('Enter');
    await expect(button).toHaveAttribute('aria-expanded', 'false');
    await expect(section.locator('iframe')).toBeHidden();
    await expect(section.locator('address')).toBeVisible();
  });
}

test('directions remain available without JavaScript and no map is requested', async ({ browser, baseURL }) => {
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  const google = [];
  page.on('request', request => { if (new URL(request.url()).hostname.endsWith('google.com')) google.push(request.url()); });
  await page.goto(`${baseURL}/contact-us/`);
  const section = page.locator('section[aria-labelledby="contact-location-title"]');
  await expect(section.locator('address')).toBeVisible();
  await expect(section.locator('a[href]')).toHaveCount(1);
  await expect(section.locator('a[href]')).toBeVisible();
  await expect(section.locator('[data-map-toggle]')).toBeHidden();
  await expect(section.locator('iframe')).toHaveCount(0);
  expect(google).toEqual([]);
  await context.close();
});

test('mobile visitors can reach directions, phone and the contact form directly', async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: 'django_language', value: 'en', url: baseURL }]);
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto('/about-us/');
  await page.locator('main').getByRole('link', { name: 'Contact us', exact: true }).click();
  await expect(page).toHaveURL(new URL('/contact-us/', baseURL).href);
  const directions = page.locator('#contact-us').getByRole('link', { name: 'Get Directions' });
  const phone = page.locator('#contact-us a[href^="tel:"]').first();
  await expect(directions).toBeInViewport();
  await expect(phone).toBeInViewport();
  await page.locator('#contact-us').getByRole('link', { name: 'Send us a message', exact: true }).click();
  await expect(page).toHaveURL(/#contact-message$/);
  await expect(page.locator('#contact-message')).toBeInViewport();
  await expect(page.locator('#id_name')).toHaveAttribute('autocomplete', 'name');
  await expect(page.locator('#id_phone')).toHaveAttribute('type', 'tel');
  await expect(page.locator('#id_email')).toHaveAttribute('autocomplete', 'email');
});

test('automatic appearance icon has a visible gap at mobile size', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await page.locator('#mobile-menu-button').click();
  const svg = page.locator('button[data-theme-option="auto"]:visible svg');
  const geometry = await svg.evaluate(element => {
    const outer = element.getBoundingClientRect();
    const parts = [...element.querySelectorAll('g')].map(part => part.getBoundingClientRect());
    return { gap: parts[1].left - parts[0].right, left: parts[0].left - outer.left, right: outer.right - parts[1].right };
  });
  expect(geometry.gap).toBeGreaterThanOrEqual(0.8);
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeGreaterThanOrEqual(0);
});

test('contact details and actions fit at enlarged text size', async ({ page, baseURL }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  for (const language of ['pt', 'en']) {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    for (const theme of ['light', 'dark']) {
      await page.goto('/contact-us/');
      await page.evaluate((value) => { document.documentElement.style.fontSize = '200%'; document.documentElement.dataset.themeResolved = value; }, theme);
      await page.waitForTimeout(300);
      const problems = await page.evaluate(() => [...document.querySelectorAll('#contact-us .ui-card :is(h2, address, a, button, .ui-field)')].filter((element) => {
        if (!element.getClientRects().length) return false;
        const box = element.getBoundingClientRect();
        const card = element.closest('.ui-card').getBoundingClientRect();
        return box.left < card.left - 1 || box.right > card.right + 1 || (element.type !== 'file' && element.scrollWidth > element.clientWidth + 1);
      }).map((element) => element.outerHTML.slice(0, 160)));
      expect(problems, `${language} ${theme}`).toEqual([]);
    }
  }
});
