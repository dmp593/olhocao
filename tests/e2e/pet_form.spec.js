const { test, expect } = require('@playwright/test');

for (const [profile, username, password] of [
  ['customer', 'e2e-customer', 'test-password-123'],
  ['staff', 'e2e-operator', 'e2e-operator-password'],
]) {
  test(`dog form keeps its labels and error focus usable for ${profile} at 320px and 200%`, async ({ browser, baseURL }) => {
    const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 900 }, bypassCSP: true });
    try {
      await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
      const page = await context.newPage();
      await page.goto('/accounts/login/');
      await page.locator('#id_username').fill(username);
      await page.locator('#id_password').fill(password);
      await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
      await page.goto('/pets/add/');
      await page.locator('html').evaluate(element => { element.style.fontSize = '200%'; });
      await expect(page.locator('html')).toHaveCSS('font-size', '32px');
      const breed = page.getByRole('textbox', { name: 'Raça', exact: true });
      await expect(breed).toHaveValue('Sem raça definida');
      expect(await breed.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
      await expect(page.getByRole('group', { name: 'Identificação' })).toBeVisible();
      await expect(page.getByRole('group', { name: 'Saúde e cuidados' })).toBeVisible();
      const checkbox = page.getByRole('checkbox', { name: 'Está esterilizado' });
      const geometry = await checkbox.evaluate(element => {
        const label = element.closest('label');
        return { width: label.clientWidth, scroll: label.scrollWidth, page: document.documentElement.scrollWidth, viewport: innerWidth };
      });
      expect(geometry.scroll).toBeLessThanOrEqual(geometry.width + 1);
      expect(geometry.page).toBeLessThanOrEqual(geometry.viewport + 1);
      await expect(page.locator('#id_medication')).toHaveAttribute('aria-describedby', 'id_medication_helptext');
      await expect(page.locator('#id_owner')).toHaveCount(profile === 'staff' ? 1 : 0);

      const form = page.locator('form').filter({ has: page.locator('#id_name') });
      await form.evaluate(element => { element.noValidate = true; });
      await form.locator('button[type="submit"]').click();
      const summary = page.locator('[data-error-focus]');
      await expect(summary).toBeFocused();
      await summary.getByRole('link', { name: 'Nome', exact: true }).click();
      await expect(page.locator('#id_name')).toBeFocused();
    } finally {
      await context.close();
    }
  });
}
