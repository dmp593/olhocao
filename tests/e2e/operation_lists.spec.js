const { test, expect } = require('@playwright/test');

const operationsTables = [
  ['/backoffice/dashboard/?view=all', 'Care'],
  ['/backoffice/activities/', 'Care priority'],
  ['/backoffice/subscriptions/', 'State'],
];

test.beforeEach(async ({ page, context, baseURL }) => {
  const origin = new URL(baseURL).origin;
  await context.route('**/*', (route) => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    return route.abort();
  });
  await context.addCookies([{ name: 'django_language', value: 'en', url: origin }]);
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-admin');
  await page.locator('#id_password').fill('e2e-admin-password');
  await page.locator('form').filter({ has: page.locator('#id_password') }).locator('button[type=submit]').click();
});

test.describe('desktop operations', () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test('the lists retain the table layout', async ({ page }) => {
    for (const [path, header] of operationsTables) {
      await page.goto(path);
      const table = page.getByRole('table').filter({ has: page.getByRole('columnheader', { name: header, exact: true }) });
      await expect(table).toHaveCSS('display', 'table');
    }
  });

  test('stat card labels fit at 200% text', async ({ page, context, baseURL }) => {
    await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
    for (const [path, titles] of [
      ['/backoffice/dashboard/', ['Entradas hoje', 'Em estadia', 'Saídas hoje', 'Cuidados hoje']],
      ['/backoffice/activities/', ['Sessões hoje', 'Cães hoje', 'Medicação hoje', 'Atenção a pagamentos']],
    ]) {
      await page.goto(path);
      await page.evaluate(async () => {
        document.documentElement.style.transition = 'none';
        document.documentElement.style.fontSize = '200%';
        await document.fonts.ready;
      });
      const labels = path.includes('dashboard')
        ? page.locator('.hotel-ops-counter > span')
        : page.locator('.management-content > div > article.ui-card > p:first-child');
      await expect(labels).toHaveText(titles);
      const overflowing = await labels.evaluateAll((elements) => elements
        .filter((label) => label.scrollWidth > label.clientWidth + 1 || label.scrollHeight > label.clientHeight + 1)
        .map((label) => label.textContent.trim()));
      expect(overflowing, path).toEqual([]);
    }
  });
});

test.describe('mobile operations', () => {
  test.use({ viewport: { width: 390, height: 900 } });

  test('heads and actions remain accessible at 200% text', async ({ page }) => {
    for (const [path, header] of operationsTables) {
      await page.goto(path);
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      const table = page.getByRole('table').filter({ has: page.getByRole('columnheader', { name: header, exact: true }) });
      await expect(table).toHaveCSS('display', 'block');
      expect(await table.evaluate((element) => {
        const wrapper = element.parentElement;
        return wrapper.scrollWidth - wrapper.clientWidth;
      })).toBeLessThanOrEqual(1);

      const action = table.locator('tbody a.ui-btn, tbody button.ui-btn, tbody a.hotel-ops-link').first();
      await action.focus();
      await expect(action).toBeFocused();
      await expect(action).toBeInViewport();
    }
  });
});
