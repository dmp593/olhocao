const { test, expect } = require('@playwright/test');

test('activity catalogue stays readable in both languages and themes', async ({ page, context, baseURL }) => {
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    for (const theme of ['light', 'dark']) {
      await page.goto('/activities/');
      await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
      for (const width of [1440, 320]) {
        await page.setViewportSize({ width, height: 900 });
        await page.reload();
        for (const size of ['100%', '200%']) {
          await page.evaluate((value) => { document.documentElement.style.fontSize = value; }, size);
          const layout = await page.evaluate(() => {
            const issues = [];
            if (document.documentElement.scrollWidth > innerWidth + 1) issues.push('page overflow');
            for (const card of document.querySelectorAll('section[aria-labelledby^="service-group-"]')) {
              const elements = [...card.querySelectorAll('h2, h3, [data-price-terms], a.ui-btn')];
              for (const el of elements) {
                const box = el.getBoundingClientRect();
                if (box.left < -1 || box.right > innerWidth + 1 || el.scrollWidth > el.clientWidth + 1) issues.push(el.outerHTML.slice(0, 100));
              }
              const image = card.querySelector('img');
              const title = card.querySelector('h2');
              if (image && title) {
                const a = image.getBoundingClientRect(), b = title.getBoundingClientRect();
                if (a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom) issues.push('image overlaps heading');
              }
            }
            return issues;
          });
          expect(layout, `${language} ${theme} ${width} ${size}`).toEqual([]);
          await expect(page.locator('[data-price-terms]').first()).toBeVisible();
        }
      }
    }
  }
  await expect(page.locator('main a[href="/pricing/"]')).toBeVisible();
  const images = page.locator('section[aria-labelledby^="service-group-"] img');
  const styles = await images.evaluateAll((items) => items.map((item) => ({ src: item.getAttribute('src'), fit: getComputedStyle(item).objectFit, position: getComputedStyle(item).objectPosition })));
  if (process.env.EXPECT_CATALOG_DEMO === '1') {
    expect(styles.find((item) => item.src.includes('park-play.webp'))).toMatchObject({ fit: 'cover', position: '50% 70%' });
    expect(styles.find((item) => item.src.includes('training.webp'))).toMatchObject({ fit: 'contain' });
    expect(styles.find((item) => item.src.includes('grooming.webp'))).toMatchObject({ fit: 'cover' });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/activities/');
  const alignment = await page.locator('section[aria-labelledby^="service-group-"]').evaluateAll((groups) => groups.filter((group) => group.querySelectorAll('article').length === 1).map((group) => {
    const column = group.querySelector('article').parentElement.getBoundingClientRect();
    const item = group.querySelector('article').getBoundingClientRect();
    return Math.abs((column.top + column.bottom - item.top - item.bottom) / 2);
  }));
  expect(alignment.length).toBeGreaterThan(0);
  expect(Math.max(...alignment)).toBeLessThanOrEqual(1);
});

test('activity and pricing pages show the same amount and terms', async ({ page, context, baseURL }) => {
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.goto('/activities/');
    const offers = await page.locator('section[aria-labelledby^="service-group-"] article').evaluateAll((cards) => cards.map((card) => ({
      name: card.querySelector('h3').textContent.trim(),
      terms: card.querySelector('[data-price-terms]').textContent.trim().replace(/\s+/g, ' '),
      amount: card.querySelector('.text-xl.font-bold').textContent.trim(),
    })));
    await page.goto('/pricing/');
    const activityNames = new Set(offers.map(offer => offer.name));
    const priceNames = await page.locator('#pricing li h3').evaluateAll(headings => headings.map(h => h.textContent.trim()));
    expect(priceNames.filter(name => activityNames.has(name))).toEqual(offers.map(offer => offer.name));
    for (const offer of offers) {
      const row = page.locator('#pricing li').filter({ has: page.getByRole('heading', { name: offer.name, exact: true }) });
      await expect(row).toHaveCount(1);
      await expect(row.locator('[data-pricing-amount]')).toHaveText(offer.amount);
      expect((await row.locator('[data-pricing-unit]').innerText()).trim().replace(/\s+/g, ' ')).toBe(offer.terms);
      expect(await row.getAttribute('id')).toMatch(/^service-/);
    }
  }
});
