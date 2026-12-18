const { test, expect } = require('@playwright/test');

test('catalog management uses clear Portuguese labels and contextual actions', async ({ page }) => {
  await page.goto('/accounts/login/');
  await page.getByLabel('Username').fill('e2e-admin');
  await page.getByLabel('Password').fill('e2e-admin-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.goto('/backoffice/catalog/');
  await page.getByRole('button', { name: 'Ver em português' }).click();

  const card = page.locator('article', { hasText: 'ATL E2E' });
  await expect(card.getByText('1 opção de venda')).toBeVisible();
  await expect(card.getByText('Ativo', { exact: true })).toBeVisible();
  await expect(card.getByRole('link', { name: 'Abrir ATL E2E' })).toBeVisible();

  await page.goto('/backoffice/catalog/types/create/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Criar tipo de catálogo');
  await expect(page.getByLabel('Modelo operacional')).toBeVisible();
  await expect(page.getByLabel('Capacidade padrão')).toBeVisible();

  await page.setViewportSize({ width: 320, height: 800 });
  await page.goto('/backoffice/catalog/optional-services/');
  const destination = page.getByLabel('Serviço ou nível');
  const fullName = 'ATL E2E · Todo o serviço';
  await expect(destination).toHaveValue('');
  await expect(page.locator('#optional-service-picker')).toHaveCount(0);
  await destination.selectOption({ label: fullName });
  await expect(destination.locator('option:checked')).toHaveText(fullName);
  await page.getByRole('button', { name: 'Mostrar extras' }).click();
  await expect(page.locator('#extra-current-target')).toHaveText(fullName);
  await expect(page.getByRole('button', { name: 'Criar extra para este serviço' })).toBeVisible();
  const catalogNavigation = page.getByRole('navigation', { name: 'Secções do catálogo' });
  await expect(catalogNavigation.getByRole('link')).toHaveText(['Serviços e preços', 'Extras', 'Artigos importados']);
  await expect(catalogNavigation.locator('[aria-current=page]')).toHaveText('Extras');
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  )).toBeLessThanOrEqual(1);
});

for (const width of [320, 390, 768, 1024, 1440]) {
  test(`catalog rows and extras remain readable with enlarged text at ${width}px`, async ({ browser, baseURL }) => {
    const context = await browser.newContext({ baseURL, viewport: { width, height: 680 } });
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill('e2e-admin');
    await page.locator('#id_password').fill('e2e-admin-password');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    for (const path of ['/backoffice/catalog/', '/backoffice/catalog/optional-services/', '/backoffice/catalog/projections/']) {
      await page.goto(path);
      if (path.includes('/optional-services/')) {
        const service = page.locator('#id_target');
        const target = await service.locator('option').evaluateAll(options => options.find(option => option.value)?.value);
        expect(target).toBeTruthy();
        await service.selectOption(target);
        await service.locator('xpath=ancestor::form').locator('button[type=submit]').click();
      }
      await page.waitForTimeout(310);
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await page.waitForTimeout(360);
      const problems = await page.evaluate(() => {
        const errors = [];
        if (document.documentElement.scrollWidth > innerWidth + 1) errors.push('page overflow');
        const intersects = (a, b) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
        for (const row of document.querySelectorAll('.management-catalog-row .management-catalog-columns, .management-import-row:not(.management-site-list-labels), [data-optional-service-card] > div:first-child')) {
          const children = [...row.children].filter((element) => element.getClientRects().length);
          for (let i = 0; i < children.length; i++) for (let j = i + 1; j < children.length; j++) {
            if (intersects(children[i].getBoundingClientRect(), children[j].getBoundingClientRect())) errors.push('overlapping row content');
          }
          const title = row.querySelector('h2');
          if (title && title.getBoundingClientRect().width < 65) errors.push('service title too narrow');
        }
        return errors;
      });
      expect(problems, `${width} ${path}`).toEqual([]);
    }
    await context.close();
  });
}

for (const width of [1024, 1440]) {
  test(`optional service controls retain readable widths at ${width}px`, async ({ browser, baseURL }) => {
    const context = await browser.newContext({ baseURL, viewport: { width, height: 900 } });
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill('e2e-admin');
    await page.locator('#id_password').fill('e2e-admin-password');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    await page.goto('/backoffice/catalog/optional-services/');
    const select = page.locator('select').first();
    const value = await select.locator('option').evaluateAll(options => options.map(option => option.value).find(Boolean));
    expect(value).toBeTruthy();
    await select.selectOption(value);
    await select.locator('xpath=ancestor::form').locator('button[type=submit]').click();
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.waitForTimeout(300);
    const geometry = await page.evaluate(() => {
      const target = document.querySelector('#id_target');
      const targetSubmit = target.closest('form').querySelector('button');
      const cards = [...document.querySelectorAll('[data-optional-service-card]')];
      const intersects = (a, b) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
      const overlaps = intersects(target.getBoundingClientRect(), targetSubmit.getBoundingClientRect());
      const linkWidths = cards.map(card => card.querySelector('a.ui-link').getBoundingClientRect().width);
      const clipped = cards.some(card => card.scrollWidth > card.clientWidth + 1);
      const checkboxWidths = cards.flatMap(card => [...card.querySelectorAll('input[type=checkbox]')].map(input => input.getBoundingClientRect().width));
      return { overlaps, linkWidths, clipped, checkboxWidths };
    });
    expect(geometry.overlaps).toBeFalsy();
    expect(geometry.clipped).toBeFalsy();
    expect(geometry.linkWidths.length).toBeGreaterThan(0);
    expect(geometry.checkboxWidths.length).toBeGreaterThan(0);
    for (const linkWidth of geometry.linkWidths) expect(linkWidth).toBeGreaterThan(80);
    for (const checkboxWidth of geometry.checkboxWidths) expect(checkboxWidth).toBeGreaterThanOrEqual(24);
    await context.close();
  });
}
