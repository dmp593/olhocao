const { test, expect } = require('@playwright/test');

async function checkContrast(labels) {
  expect(await labels.count()).toBeGreaterThan(0);
  await expect.poll(() => labels.evaluateAll(elements => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    const context = canvas.getContext('2d', { willReadFrequently: true });
    const luminance = () => {
      const pixel = context.getImageData(0, 0, 1, 1).data;
      const linear = Array.from(pixel.slice(0, 3), component => {
        const value = component / 255;
        return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
      });
      return .2126 * linear[0] + .7152 * linear[1] + .0722 * linear[2];
    };
    const paint = color => {
      context.fillStyle = color;
      context.fillRect(0, 0, 1, 1);
    };
    return elements.flatMap(element => {
      const layers = [];
      for (let ancestor = element; ancestor; ancestor = ancestor.parentElement) {
        layers.unshift(getComputedStyle(ancestor).backgroundColor);
      }
      paint('white');
      layers.forEach(paint);
      const background = luminance();
      paint(getComputedStyle(element).color);
      const foreground = luminance();
      const ratio = (Math.max(foreground, background) + .05) / (Math.min(foreground, background) + .05);
      return ratio < 4.5 ? [{ text: element.textContent.trim(), ratio }] : [];
    });
  })).toEqual([]);
}

test('activity card contrast follows the chosen theme when the device uses the opposite theme', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/accounts/login/?next=/activities/my/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await expect(page).toHaveURL('/activities/my/');

  const cards = page.locator('.activity-payment-card');
  const openPaymentDetails = async () => {
    for (const detail of await cards.locator('details').all()) {
      if (!(await detail.evaluate(element => element.open))) await detail.locator('summary').click();
    }
  };
  await openPaymentDetails();
  const details = await cards.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))
    .filter(href => href.startsWith('/activities/payments/') && href.endsWith('/return/')));
  expect(details.length).toBeGreaterThanOrEqual(2);

  for (const [site, system] of [['light', 'dark'], ['dark', 'light']]) {
    await page.emulateMedia({ colorScheme: system });
    const picker = page.locator('[data-theme-desktop-picker]:visible');
    await picker.locator('summary').click();
    await picker.locator(`[data-theme-option="${site}"]`).click();
    await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', site);
    expect(await page.evaluate(theme => matchMedia(`(prefers-color-scheme: ${theme})`).matches, system)).toBe(true);

    for (const path of ['/activities/my/', ...details]) {
      if (new URL(page.url()).pathname !== path) await page.goto(path);
      await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', site);
      await openPaymentDetails();
      const labels = cards.locator('h1, h2, h3, .ui-kicker, .text-slate-600, .text-primary-600, summary, strong, dt, dd, .ui-badge, .ui-btn').filter({ visible: true });
      await checkContrast(labels);
    }
    await page.goto('/activities/my/');
  }
});
