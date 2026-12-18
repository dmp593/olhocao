const { randomUUID } = require('node:crypto');
const { expect } = require('@playwright/test');

async function registerForOffer(page, offerLink, flow) {
  await expect(offerLink).toHaveAttribute('href', /^\//);
  const offerUrl = new URL(await offerLink.getAttribute('href'), page.url());
  const next = `${offerUrl.pathname}${offerUrl.search}`;

  await offerLink.click();
  await expect(page).toHaveURL(url => url.pathname === '/accounts/login/' && url.searchParams.get('next') === next);
  await page.getByRole('link', { name: 'Create an account', exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === '/accounts/signup/' && url.searchParams.get('next') === next);
  await expect(page.locator('main input[name="next"]')).toHaveValue(next);

  const username = `first-dog-${flow}-${randomUUID()}`;
  const password = 'Comet-Hedgehog-122!';
  await page.locator('#id_first_name').fill('Nina');
  await page.locator('#id_last_name').fill('Example');
  await page.locator('#id_vat').fill('123456789');
  await page.locator('#id_phone').fill('912345678');
  await page.locator('#id_email').fill(`${username}@example.invalid`);
  await page.locator('#id_username').fill(username);
  await page.locator('#id_password1').fill(password);
  await page.locator('#id_password2').fill(password);
  await page.getByRole('button', { name: 'Create account', exact: true }).click();
  await expect(page).toHaveURL(offerUrl.href);
  return offerUrl;
}

async function createFirstDog(page) {
  const createUrl = page.url();
  const form = page.locator('main form');
  const submit = form.locator('button[type=submit]');
  await form.evaluate(element => { element.noValidate = true; });
  await submit.click();
  await expect(page.locator('#id_name_error')).toBeVisible();
  await expect(page).toHaveURL(createUrl);

  await page.locator('#id_name').fill('Nina');
  await page.locator('#id_breed').fill('Mixed Breed');
  await page.locator('#id_gender').selectOption('F');
  await page.locator('#id_birthdate').fill('2020-01-02');
  await submit.click();
}

module.exports = { createFirstDog, registerForOffer };
