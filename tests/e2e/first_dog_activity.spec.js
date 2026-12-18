const { test, expect } = require('@playwright/test');
const { registerForOffer, createFirstDog } = require('./first_dog_helpers');

test.use({ viewport: { width: 390, height: 844 }, locale: 'en-US' });

test('first dog creation returns to the selected activity offer', async ({ page }) => {
  await page.goto('/activities/');
  const richDemo = process.env.EXPECT_RICH_DEMO === '1';
  const fiveDayPack = page.locator('main article').filter({
    has: page.locator('[data-price-terms]').filter({ hasText: /^5 days\b/ }),
  });
  const choice = richDemo
    ? page.getByRole('link', { name: 'Buy — Five-day daycare pack', exact: true })
    : fiveDayPack.first().getByRole('link', { name: /^Buy — / });
  const purchaseUrl = await registerForOffer(page, choice, 'activity');

  await expect(page.locator('[data-catalog-terms]')).toContainText('5 days');
  await expect(page.locator('select[name="pet"]')).toHaveCount(0);
  await expect(page.locator('button[value="review_purchase"]')).toHaveCount(0);
  await page.getByRole('link', { name: 'Add dog', exact: true }).click();

  await createFirstDog(page);
  await expect(page).toHaveURL(purchaseUrl.href);
  await expect(page.locator('select[name="pet"]')).toContainText('Nina');
});
