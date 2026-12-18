const { test, expect } = require('@playwright/test');

// Text enlargement uses an inline style in the browser fixture.
test.use({ bypassCSP: true });

test('price cards keep names, descriptions and units readable at narrow widths and enlarged text', async ({ page, baseURL }) => {
  for (const language of ['pt', 'en']) {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    for (const theme of ['light', 'dark']) {
      for (const width of [320, 390, 768, 1024, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto('/pricing/');
        await page.evaluate(value => {
          localStorage.setItem('olhocao-theme', value);
          window.dispatchEvent(new StorageEvent('storage', { key: 'olhocao-theme', newValue: value }));
        }, theme);
        await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', theme);
        await expect(page.locator('article[id^="family-"] li[id^="service-"]').first()).toBeVisible();
        for (const scale of [100, 200]) {
          const layout = await page.evaluate(percent => {
            document.documentElement.style.transition = 'none';
            document.documentElement.style.fontSize = `${percent}%`;
            const rows = [...document.querySelectorAll('article[id^="family-"] li[id^="service-"]')];
            if (!rows.some(row => !row.querySelector('img'))) {
              const noPhoto = rows[0].cloneNode(true);
              noPhoto.id = 'service-test-no-image';
              noPhoto.querySelector('img')?.remove();
              rows[0].parentElement.append(noPhoto);
              rows.push(noPhoto);
            }
            const samples = [rows.find(row => row.querySelector('img')), rows.find(row => !row.querySelector('img'))].filter(Boolean);
            for (const sample of samples) {
              const content = sample.querySelector('[data-pricing-content]');
              content.querySelector('h3').textContent = 'Alojamento especialmente confortável para uma estadia longa e tranquila';
              let description = content.querySelector(':scope > p');
              if (!description) {
                description = document.createElement('p');
                description.className = 'mt-1 text-sm text-primary-600';
                content.querySelector('h3').after(description);
              }
              description.textContent = 'Descrição mais longa para verificar que o preço e a unidade continuam legíveis sem se sobrepor ao texto.';
            }
            const overlap = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
            return rows.map(row => {
              const content = row.querySelector('[data-pricing-content]');
              const elements = [content.querySelector('h3'), content.querySelector(':scope > p'), content.querySelector('[data-pricing-amount]'), content.querySelector('[data-pricing-unit]'), row.querySelector('img')].filter(Boolean);
              const rects = elements.map(element => element.getBoundingClientRect());
              const bounds = row.getBoundingClientRect();
              return {
                textSize: parseFloat(getComputedStyle(document.documentElement).fontSize),
                pageFits: document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1,
                inside: rects.every(rect => rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1 && rect.bottom <= bounds.bottom + 1),
                clear: rects.every((rect, i) => rects.every((other, j) => i === j || !overlap(rect, other))),
                textFits: elements.filter(element => element.tagName !== 'IMG').every(element => element.scrollWidth <= element.clientWidth + 1),
              };
            });
          }, scale);
          expect(layout.length).toBeGreaterThan(0);
          expect(layout, `${language}, ${theme}, ${width}px, ${scale}%`).toEqual(layout.map(() => ({ textSize: 16 * scale / 100, pageFits: true, inside: true, clear: true, textFits: true })));
        }
      }
    }
  }
});

test('pricing groups share one price column and offer keyboard links to their details', async ({ page, browserName }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/pricing/');
  const families = page.locator('article[id^="family-"]');
  expect(await families.count()).toBeGreaterThan(1);
  await expect(families.locator('img')).toHaveCount(0);
  const rows = await families.evaluateAll(groups => groups.map(group => {
    const box = group.getBoundingClientRect();
    return {
      left: box.left,
      right: box.right,
      top: box.top,
      bottom: box.bottom,
      amounts: [...group.querySelectorAll('[data-pricing-amount]')].map(amount => ({
        right: amount.getBoundingClientRect().right,
        numeric: getComputedStyle(amount).fontVariantNumeric,
      })),
    };
  }));
  for (const [index, group] of rows.entries()) {
    expect(group.left).toBeCloseTo(rows[0].left, 0);
    expect(group.right).toBeCloseTo(rows[0].right, 0);
    if (index > 0) expect(group.top).toBeGreaterThanOrEqual(rows[index - 1].bottom);
    for (const amount of group.amounts) {
      expect(amount.right).toBeCloseTo(group.right, 0);
      expect(amount.numeric).toContain('tabular-nums');
    }
  }

  const link = families.first().getByRole('link');
  const destination = await link.getAttribute('href');
  const tabKey = browserName === 'webkit' && process.platform === 'darwin' ? 'Alt+Tab' : 'Tab';
  await link.focus();
  await page.keyboard.press(`Shift+${tabKey}`);
  await page.keyboard.press(tabKey);
  await expect(link).toBeFocused();
  await expect(link).toHaveCSS('outline-style', 'solid');
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(destination);
});

for (const [language, theme, width, zoom] of [['pt', 'dark', 320, 200], ['en', 'light', 1440, 100]]) {
  test(`comparison links land below the fixed header in the corresponding service group at ${width}px`, async ({ page, baseURL }) => {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(value => localStorage.setItem('olhocao-theme', value), theme);
    // Apply the text scale before the browser positions the fragment on the new page.
    await page.route(/\/static\/css\/styles\.css(?:\?|$)/, async route => {
      const response = await route.fetch();
      await route.fulfill({ response, body: `${await response.text()}\nhtml { font-size: ${zoom}%; }` });
    });
    const compareName = language === 'pt' ? 'Comparar preços' : 'Compare prices';
    const compare = page.locator('main').getByRole('link', { name: compareName });

    async function openPrices() {
      const href = await compare.getAttribute('href');
      expect(href).toMatch(/^\/pricing\/#family-[\w-]+$/);
      await compare.click();
      await expect(page).toHaveURL(href);
      const target = page.locator(new URL(href, baseURL).hash);
      const title = target.getByRole('heading', { level: 2 });
      await expect(title).toBeInViewport({ ratio: 1 });
      await expect.poll(() => title.evaluate(el => {
        const header = document.querySelector('#navbar');
        return el.getBoundingClientRect().top - header.getBoundingClientRect().bottom;
      })).toBeGreaterThanOrEqual(8);
      await expect(page.locator('html')).toHaveCSS('font-size', `${16 * zoom / 100}px`);
      return target;
    }

    await page.goto('/hotel/');
    const accommodation = await page.locator('.hotel-public-stay-card h3').first().innerText();
    const hotel = await openPrices();
    await expect(hotel.getByRole('heading', { level: 3 }).first()).toHaveText(accommodation);
    await hotel.getByRole('link').click();
    await expect(page).toHaveURL('/hotel/');

    await page.goto('/activities/');
    await expect(compare).toHaveAttribute('href', '/pricing/');
    await compare.click();
    const firstActivity = page.locator('.catalog-price-family a[href^="/activities/?type="]').first();
    const activityUrl = await firstActivity.getAttribute('href');
    await firstActivity.click();
    await expect(page).toHaveURL(activityUrl);
    const activityType = await page.locator('section[aria-labelledby^="service-group-"] h2').innerText();
    const activity = await openPrices();
    await expect(activity.getByRole('heading', { level: 2 })).toHaveText(activityType);
    await activity.getByRole('link').click();
    await expect(page).toHaveURL(activityUrl);

    await page.goto('/activities/?type=missing-catalog-type');
    await expect(compare).toHaveAttribute('href', '/pricing/');
  });
}
