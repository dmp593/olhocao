const { test, expect } = require('@playwright/test');

test('accommodation cards expose one photo, price and booking link', async ({ page, context, baseURL }) => {
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    for (const theme of ['light', 'dark']) {
      await page.goto('/hotel/');
      await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
      for (const width of [1440, 320]) {
        await page.setViewportSize({ width, height: 900 });
        await page.reload();
        const cards = page.locator('.hotel-public-stay-card');
        await expect(cards.first()).toBeVisible();
        if (process.env.EXPECT_HOTEL_PHOTOS) {
          await expect(cards.locator('[data-hotel-photo]')).toHaveCount(Number(process.env.EXPECT_HOTEL_PHOTOS));
        }
        await expect(page.locator('#hotel-gallery-title')).toHaveCount(0);
        await expect(page.locator('img[src*="hotel-family-2"]')).toHaveCount(0);
        for (const card of await cards.all()) {
          await expect(card.locator('h3')).toBeVisible();
          await expect(card).toContainText('€');
          const button = card.locator('a.ui-btn');
          await expect(button).toHaveClass(/ui-btn-primary/);
          const contrast = await button.evaluate((element) => {
            const ctx = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
            const luminance = (color) => {
              ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1);
              const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map((value) => {
                const v = value / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
              });
              return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
            };
            const style = getComputedStyle(element), foreground = luminance(style.color), background = luminance(style.backgroundColor);
            return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
          });
          expect(contrast, `${language} ${theme} ${width}`).toBeGreaterThanOrEqual(4.5);
          await expect(button).toHaveAttribute('href', /\/hotel\/book-now\/\?offer=\d+/);
          await expect(button.locator('[aria-hidden="true"]')).toHaveText(language === 'pt' ? 'Escolher' : 'Choose');
          await expect(button).toHaveAccessibleName(`${language === 'pt' ? 'Escolher' : 'Choose'} ${await card.locator('h3').innerText()}`);
        }
        const prices = page.locator('main').getByRole('link', { name: language === 'pt' ? 'Comparar preços' : 'Compare prices' });
        await expect(prices).toBeVisible();
        await expect(prices).toHaveAttribute('href', /^\/pricing\/#family-[\w-]+$/);
        const photo = cards.locator('[data-hotel-photo]').first();
        if (await photo.count()) {
          await expect(photo).toBeVisible();
          await expect(photo.locator('.hotel-photo-expand')).toHaveAttribute('aria-hidden', 'true');
          await expect(photo.locator('button')).toHaveCount(0);
          await photo.focus();
          await page.keyboard.press('Enter');
          await expect(page.locator('[data-hotel-dialog]')).toBeVisible();
          await page.keyboard.press('Escape');
          await expect(photo).toBeFocused();
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
        if (width === 320) {
          await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          for (const card of await cards.all()) {
            expect(await card.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
          }
        }
      }
    }
  }
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await page.goto('/hotel/book-now/');
  for (const photo of await page.locator('[data-hotel-photo]').all()) {
    await expect(photo.locator('.hotel-photo-expand')).toHaveAttribute('aria-hidden', 'true');
    await expect(photo.locator('button')).toHaveCount(0);
  }
  await expect(page.locator('.hotel-gallery')).toHaveCount(0);
  await expect(page.locator('img[src*="hotel-family-2"]')).toHaveCount(0);
});

test('prices and choices align when descriptions have different lengths', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/hotel/');
  const cards = page.locator('.hotel-public-stay-card');
  if (await cards.count() < 3) test.skip();
  await cards.nth(1).locator('h3').evaluate((heading) => {
    const description = document.createElement('p');
    description.textContent = 'A longer description that wraps across several lines and gives this accommodation more detail than the others.';
    heading.after(description);
  });
  const positions = await cards.evaluateAll((items) => items.map((card) => ({
    price: card.querySelector('[data-hotel-price]').getBoundingClientRect().top,
    button: card.querySelector('a.ui-btn').getBoundingClientRect().bottom,
  })));
  expect(Math.max(...positions.map((item) => item.price)) - Math.min(...positions.map((item) => item.price))).toBeLessThanOrEqual(1);
  expect(Math.max(...positions.map((item) => item.button)) - Math.min(...positions.map((item) => item.button))).toBeLessThanOrEqual(1);
});
