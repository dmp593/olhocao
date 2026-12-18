const { test, expect } = require('@playwright/test');

test('capacity feedback preserves the mobile selection and receives focus', { tag: '@capacity' }, async ({ browser, browserName, baseURL }) => {
  test.skip(process.env.EXPECT_CAPACITY_FIXTURE !== '1', 'Requires isolated capacity fixture');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
  const page = await context.newPage();
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.goto('/hotel/book-now/');
    const dogs = page.locator('input[name="pet_ids"]');
    expect(await dogs.count()).toBe(2);
    for (const dog of await dogs.all()) { await dog.focus(); await page.keyboard.press('Space'); }
    const dates = await page.evaluate(() => {
      const date = new Date(); date.setUTCDate(date.getUTCDate() + 40);
      const start = date.toISOString().slice(0, 10); date.setUTCDate(date.getUTCDate() + 2);
      return { start, end: date.toISOString().slice(0, 10) };
    });
    await page.locator('#start_date').fill(dates.start);
    await page.locator('#end_date').fill(dates.end);
    await page.locator('button[type="submit"]').filter({ hasText: /Continue|Continuar/ }).click();
    const error = page.locator('[data-error-focus]');
    await expect(error).toBeFocused();
    await expect(error).not.toContainText(/__all__|offer_id|pet_ids|start_date|end_date|intent_token/);
    await expect(error).toContainText(language === 'pt' ? 'não tem capacidade para todos os cães' : 'cannot hold all selected dogs');
    await expect(dogs.nth(0)).toBeChecked();
    await expect(dogs.nth(1)).toBeChecked();
    await expect(page.locator('#start_date')).toHaveValue(dates.start);
    await expect(page.locator('#end_date')).toHaveValue(dates.end);
    // On macOS WebKit, Option+Tab includes radios in keyboard navigation.
    await page.keyboard.press(browserName === 'webkit' && process.platform === 'darwin' ? 'Alt+Tab' : 'Tab');
    await expect(page.locator('input[name="offer_id"]:checked')).toBeFocused();
  }
  await context.close();
});

test('invalid request without dogs or offers has a focused summary and no dead links', { tag: '@empty' }, async ({ browser, baseURL }) => {
  test.skip(process.env.EXPECT_EMPTY_STAY_FIXTURE !== '1', 'Requires an isolated empty accommodation fixture');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
  const page = await context.newPage();
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('no-dogs-test');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await page.goto('/hotel/book-now/');
  await Promise.all([
    page.waitForURL('**/hotel/book-now/'),
    page.evaluate(() => {
      const form = document.createElement('form');
      form.method = 'post';
      form.action = '/hotel/book-now/';
      const data = { csrfmiddlewaretoken: document.querySelector('meta[name="csrf-token"]').content, offer_id: 'invalid', start_date: 'bad', end_date: 'bad' };
      for (const [name, value] of Object.entries(data)) {
        const input = document.createElement('input'); input.type = 'hidden'; input.name = name; input.value = value; form.append(input);
      }
      document.body.append(form);
      form.submit();
    }),
  ]);
  const summary = page.locator('[data-error-focus]');
  await expect(summary).toBeFocused();
  await expect(summary.locator('a')).toHaveCount(0);
  await expect(page.getByText('Accommodation options are being updated.')).toBeVisible();
  await expect(page.getByText('Add a dog before continuing with the booking.')).toHaveCount(0);
  await expect(page.locator('main a[href^="/pets/add/"]')).toHaveCount(0);
  await context.close();
});

test('occupied family accommodation reports a readable error in the daily demo', async ({ browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== '1', 'Requires the isolated daily demo dataset');
  const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
  const page = await context.newPage();
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.goto('/hotel/');
    await page.getByRole('link', { name: language === 'pt' ? 'Escolher Estadia familiar' : 'Choose Family accommodation' }).click();
    const dog = page.locator('input[name="pet_ids"]').first();
    await dog.focus();
    await page.keyboard.press('Space');
    const dates = await page.locator('#start_date').evaluate((input) => {
      const date = new Date(`${input.min}T12:00:00Z`);
      date.setUTCDate(date.getUTCDate() + 12);
      const start = date.toISOString().slice(0, 10);
      date.setUTCDate(date.getUTCDate() + 1);
      return { start, end: date.toISOString().slice(0, 10) };
    });
    await page.locator('#start_date').fill(dates.start);
    await page.locator('#end_date').fill(dates.end);
    await page.locator('button[type="submit"]').filter({ hasText: /Continue|Continuar/ }).click();
    const error = page.locator('[data-error-focus]');
    await expect(error).toBeFocused();
    await expect(error).toContainText(language === 'pt' ? 'está completo para uma ou mais noites' : 'full for one or more');
    await expect(error).not.toContainText(/__all__|offer_id|pet_ids|start_date|end_date|intent_token/);
    await expect(dog).toBeChecked();
    await expect(page.locator('#start_date')).toHaveValue(dates.start);
  }
  await page.goto('/hotel/book-now/');
  await page.evaluate(() => {
    document.querySelector('form[data-bound]').noValidate = true;
    document.querySelectorAll('input[name="offer_id"], input[name="pet_ids"]').forEach((input) => { input.checked = false; });
    document.querySelectorAll('#start_date, #end_date').forEach((input) => { input.value = ''; });
    document.querySelector('input[name="intent_token"]').value = 'invalid';
  });
  await page.locator('button[type="submit"]').filter({ hasText: /Continue|Continuar/ }).click();
  const summary = page.locator('[data-error-focus]');
  await expect(summary).toBeFocused();
  await expect(summary).not.toContainText(/__all__|offer_id|pet_ids|start_date|end_date|intent_token/);
  const links = summary.locator('a');
  await expect(links).toHaveCount(4);
  for (const link of await links.all()) {
    const target = await link.getAttribute('href');
    await expect(page.locator(target)).toHaveCount(1);
    await link.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator(target)).toBeFocused();
  }
  await context.close();
});
