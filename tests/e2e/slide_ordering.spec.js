const { test, expect } = require('@playwright/test');

const listPath = '/backoffice/site-content/slides/';
const carousel = (page, kind = 'hero') => page.locator(`[data-slide-kind="${kind}"]`);
const rows = section => section.locator('[data-slide-id]');
const order = section => rows(section).evaluateAll(items => items.map(item => Number(item.dataset.slideId)));

async function login(page) {
  await page.goto(`/accounts/login/?next=${encodeURIComponent(listPath)}`);
  await page.locator('#id_username').fill('e2e-operator');
  await page.locator('#id_password').fill('e2e-operator-password');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await expect(page).toHaveURL(listPath);
}

async function resetOrder(page, original, kind = 'hero') {
  await page.goto(listPath);
  const section = carousel(page, kind);
  if ((await order(section)).join() === original.join()) return;
  const response = await page.request.post(await section.getAttribute('data-order-url'), {
    headers: { 'X-CSRFToken': await page.locator('[data-slide-ordering] [name="csrfmiddlewaretoken"]').inputValue() },
    data: { slide_ids: original, revision: await section.getAttribute('data-revision') },
  });
  expect(response.ok()).toBe(true);
}

async function dragPoints(section) {
  const sourceRow = rows(section).first();
  const targetRow = rows(section).nth(1);
  await sourceRow.evaluate(row => row.scrollIntoView({ block: 'center' }));
  const source = await sourceRow.locator('[data-slide-drag]').boundingBox();
  const target = await targetRow.boundingBox();
  return {
    start: { x: source.x + source.width / 2, y: source.y + source.height / 2 },
    end: { x: source.x + source.width / 2, y: target.y + target.height * .8 },
  };
}

test('staff drag slides to a visible destination and publish the saved order', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await login(page);
  const main = carousel(page);
  const benefits = await order(carousel(page, 'benefit'));
  const original = await order(main);
  try {
    expect(await main.evaluate(section => {
      const headings = section.querySelector('.management-carousel-labels').children;
      const row = section.querySelector('[data-slide-id]').children;
      return [1, 2].every(column => headings[column].getBoundingClientRect().left === row[column].getBoundingClientRect().left);
    })).toBe(true);
    const expectedFirst = await rows(main).nth(1).locator('strong').textContent();
    const { start, end } = await dragPoints(main);
    await page.mouse.move(start.x, start.y);
    await page.mouse.down();
    await page.mouse.move(end.x, end.y, { steps: 8 });
    await expect(page.locator('.management-carousel-drag-preview')).toBeVisible();
    await expect(rows(main).nth(1)).toHaveAttribute('data-slide-drop', 'after');
    await page.mouse.up();
    await expect(main.getByRole('status')).toHaveText('Slide order saved.');
    const saved = [original[1], original[0], ...original.slice(2)];
    expect(await order(main)).toEqual(saved);
    await expect(rows(main).first().locator('[data-slide-position]')).toHaveText(`Position 1 of ${original.length}`);
    await page.reload();
    expect(await order(main)).toEqual(saved);
    expect(await order(carousel(page, 'benefit'))).toEqual(benefits);
    const source = (await dragPoints(main)).start;
    const externalRow = await rows(carousel(page, 'benefit')).first().boundingBox();
    await page.mouse.move(source.x, source.y);
    await page.mouse.down();
    await page.mouse.move(externalRow.x + 30, externalRow.y + 10, { steps: 5 });
    await expect(page.locator('[data-slide-drop]')).toHaveCount(0);
    await page.mouse.up();
    await expect(page.locator('.management-carousel-drag-preview')).toHaveCount(0);
    expect(await order(main)).toEqual(saved);
    expect(await order(carousel(page, 'benefit'))).toEqual(benefits);
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.goto('/');
    await expect(page.locator('.slider-slide:not([inert]) .slider-site-summary').first()).toHaveText(expectedFirst);
  } finally {
    await resetOrder(page, original);
  }
});

test('Portuguese slide controls support touch dragging and keyboard at 320px in dark mode', async ({ browser, browserName, baseURL }) => {
  test.skip(browserName !== 'chromium', 'Touch gesture uses Chromium CDP.');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 850 }, hasTouch: true, isMobile: true, colorScheme: 'dark' });
  const page = await context.newPage();
  await login(page);
  await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  await page.reload();
  const benefits = carousel(page, 'benefit');
  const original = await order(benefits);
  try {
    await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', 'dark');
    await expect(benefits.getByRole('heading', { name: 'Carrossel de benefícios' })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    const { start, end } = await dragPoints(benefits);
    const session = await context.newCDPSession(page);
    await session.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [start] });
    await session.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [end] });
    await expect(rows(benefits).nth(1)).toHaveAttribute('data-slide-drop', 'after');
    await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await expect(benefits.getByRole('status')).toHaveText('Ordem dos slides guardada.');
    expect(await order(benefits)).toEqual([original[1], original[0], ...original.slice(2)]);

    const moveUp = benefits.locator(`[data-slide-id="${original[0]}"]`).getByRole('button', { name: /^Subir / });
    await moveUp.focus();
    await page.keyboard.press('Enter');
    await expect(moveUp).toBeFocused();
    await expect(benefits.getByRole('status')).toHaveText('Ordem dos slides guardada.');
    expect(await order(benefits)).toEqual(original);
  } finally {
    await resetOrder(page, original, 'benefit');
    await context.close();
  }
});

test('failed saves restore rows, and stale carousel edits require a reload', async ({ page, context }) => {
  await login(page);
  const main = carousel(page);
  const original = await order(main);
  const second = await context.newPage();
  await second.goto(listPath);
  try {
    await page.route('**/site-content/slides/hero/order/', route => route.fulfill({ status: 500, json: {} }), { times: 1 });
    await main.locator('[data-slide-move="down"]').first().click();
    await expect(main.getByRole('status')).toHaveText('The slide order could not be saved. Try again.');
    expect(await order(main)).toEqual(original);
    const secondMain = carousel(second);
    await secondMain.locator('[data-slide-move="down"]').first().click();
    await expect(secondMain.getByRole('status')).toHaveText('Slide order saved.');
    await main.locator('[data-slide-move="down"]').first().click();
    await expect(main.getByRole('status')).toHaveText('The carousel changed. Reload the page before reordering.');
    expect(await order(main)).toEqual(original);
    await main.getByRole('link', { name: 'Reload carousels' }).click();
    expect(await order(main)).toEqual([original[1], original[0], ...original.slice(2)]);
  } finally {
    await resetOrder(page, original);
    await second.close();
  }
});
