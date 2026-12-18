const { test, expect } = require('@playwright/test');

test('password completion returns each profile to its own area', async ({ browser, baseURL }) => {
  for (const profile of ['staff', 'customer']) {
    const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 790 } });
    await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill(profile === 'staff' ? 'e2e-operator' : 'e2e-customer');
    await page.locator('#id_password').fill(profile === 'staff' ? 'e2e-operator-password' : 'test-password-123');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    await page.goto('/accounts/password-change/');
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await expect(page.locator('main form button[type=submit]')).toHaveText('Atualizar palavra-passe');
    expect(await page.locator('main form button[type=submit]').evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await page.locator('main form').evaluate((form) => { form.noValidate = true; });
    await page.locator('main form button[type=submit]').click();
    await expect(page.locator('[data-error-focus]')).toBeFocused();
    const oldPassword = page.locator('#id_old_password');
    await expect(oldPassword).toHaveAttribute('aria-invalid', 'true');
    await expect(page.locator('#id_old_password_error')).toBeVisible();
    await page.locator('[data-error-focus] a[href="#id_old_password"]').click();
    await expect(oldPassword).toBeFocused();
    await page.goto('/accounts/password-change/done/');
    const action = page.locator('main a.ui-btn-primary');
    await expect(action).toHaveAttribute('href', profile === 'staff' ? '/backoffice/catalog/' : '/accounts/');
    await context.close();
  }
});

test('password recovery fits enlarged mobile text and focuses field errors', async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  await page.setViewportSize({ width: 320, height: 790 });
  for (const theme of ['light', 'dark']) {
    await page.goto('/accounts/password-reset/');
    await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
    await page.reload();
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const button = page.locator('main form button[type=submit]');
    await expect(button).toHaveText('Enviar link');
    expect(await button.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.locator('main form').evaluate((form) => { form.noValidate = true; });
    await page.locator('#id_email').fill('bad');
    await button.click();
    await expect(page.locator('[data-error-focus]')).toBeFocused();
    const field = page.locator('#id_email');
    await expect(field).toHaveAttribute('aria-invalid', 'true');
    await expect(field).toHaveAttribute('aria-describedby', /id_email_error/);
    await expect(page.locator('#id_email_error')).toBeVisible();
    await page.locator('[data-error-focus] a[href="#id_email"]').click();
    await expect(field).toBeFocused();
    for (const path of ['/accounts/password-reset/done/', '/accounts/reset/invalid/invalid/']) {
      await page.goto(path);
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      const actions = page.locator('main a.ui-btn');
      for (const action of await actions.all()) {
        expect(await action.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      }
      if (path.includes('/done/')) await expect(page.getByRole('heading', { name: 'Consulte o seu email' })).toBeVisible();
      else await expect(page.getByRole('link', { name: 'Pedir novo link' })).toBeVisible();
    }
  }
});
