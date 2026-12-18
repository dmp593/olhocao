const { test, expect } = require('@playwright/test');
const { registerForOffer, createFirstDog } = require('./first_dog_helpers');

test.use({ viewport: { width: 390, height: 844 }, locale: 'en-US' });

test('first dog creation returns to the selected hotel accommodation', async ({ page }) => {
  await page.goto('/hotel/');
  const richDemo = process.env.EXPECT_RICH_DEMO === '1';
  const linkName = richDemo ? 'Choose Family accommodation' : /^Choose /;
  const selectedCard = page.locator('main article').filter({ has: page.getByRole('link', { name: linkName }) }).first();
  const selectedTitle = await selectedCard.getByRole('heading', { level: 3 }).innerText();
  if (richDemo) expect(selectedTitle).toBe('Family accommodation');
  const offerUrl = await registerForOffer(page, selectedCard.getByRole('link', { name: linkName }), 'hotel');
  const selectedOffer = offerUrl.searchParams.get('offer');
  expect(selectedOffer).toMatch(/^\d+$/);

  await expect(page.locator('main article')).toHaveCount(1);
  await expect(page.locator('main article h3')).toHaveText(selectedTitle);
  await expect(page.locator('input[name="start_date"]')).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Accommodation', exact: true })).toHaveCount(0);
  await page.locator('main article a').click();
  expect(new URL(page.url()).searchParams.get('offer')).toBe(selectedOffer);

  await createFirstDog(page);
  await expect(page).toHaveURL(offerUrl.href);
  await expect(page.locator(`input[name="offer_id"][value="${selectedOffer}"]`)).toBeChecked();
  await expect(page.locator('label').filter({ hasText: 'Nina' })).toBeVisible();
});
