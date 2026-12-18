const { test, expect } = require('@playwright/test');

test('hotel photographs open in an accessible dialog without assigning a photo to an offer', async ({ page }) => {
  await page.goto('/accounts/login/');
  await page.getByLabel('Username').fill('e2e-customer');
  await page.getByLabel('Password').fill('test-password-123');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.goto('/hotel/book-now/');
  await expect(page.locator('.hotel-gallery')).toHaveCount(0);
  const stayChoices = page.locator('[data-hotel-stay-option]');
  await expect(stayChoices.first()).toBeVisible();
  await expect(stayChoices.locator('label img, label [data-hotel-photo]')).toHaveCount(0);
  const photo = page.locator('[data-hotel-photo]').first();
  if (process.env.EXPECT_HOTEL_PHOTOS) {
    await expect(page.locator('[data-hotel-photo]')).toHaveCount(Number(process.env.EXPECT_HOTEL_PHOTOS));
  }
  if (await photo.count()) {
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      for (const size of ['100%', '200%']) {
        await page.evaluate((fontSize) => {
          document.documentElement.style.transition = 'none';
          document.documentElement.style.fontSize = fontSize;
        }, size);
        const layout = await stayChoices.evaluateAll((choices) => {
          const dogs = document.querySelector('[aria-labelledby="booking-dogs-title"]').getBoundingClientRect();
          return choices.flatMap((choice) => {
            const photo = choice.querySelector('[data-hotel-photo] img');
            if (!photo) return [];
            const card = choice.getBoundingClientRect();
            const image = photo.getBoundingClientRect();
            const fits = image.height > 0 && image.left >= card.left && image.right <= card.right
              && image.top >= card.top && image.bottom <= card.bottom;
            return [{ fits, beforeDogs: card.bottom <= dogs.top }];
          });
        });
        expect(layout.length).toBeGreaterThan(0);
        expect(layout, `${width}px, ${size} text`).toEqual(layout.map(() => ({ fits: true, beforeDogs: true })));
      }
    }
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    await photo.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('dialog')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Close', exact: true })).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).not.toBeVisible();
    await expect(photo).toBeFocused();
  }
});

test('inactive carousel actions are skipped by keyboard', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/');
  const inactiveActions = page.locator('.slider-slide[inert] .slider-editorial-action');
  expect(await inactiveActions.count()).toBeGreaterThan(0);
  for (const action of await inactiveActions.all()) {
    await expect(action).toHaveAttribute('tabindex', '-1');
  }
  for (let index = 0; index < 60; index++) {
    await page.keyboard.press('Tab');
    expect(await page.evaluate(() => Boolean(document.activeElement.closest('.slider-slide[inert]')))).toBe(false);
  }
});
