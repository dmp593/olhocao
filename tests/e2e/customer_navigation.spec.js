const { test, expect } = require('@playwright/test');

test('customers keep their personal links while exploring services on desktop and mobile', async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: 'django_language', value: 'en', url: baseURL }]);
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();

  const personal = page.locator('main .ui-patterned-page > .ui-container > .ui-portal-nav');
  const publicMenu = page.locator('#public-navigation-menu');
  const mobileToggle = page.locator('#mobile-menu-button');
  const expectedLinks = ['Overview', 'My dogs', 'Hotel bookings', 'Plans and sessions', 'Documents'];
  const catalogues = [
    { path: '/hotel/', label: 'Hotel', title: 'Book a stay', personalLabel: 'Hotel bookings', personalPath: '/hotel/bookings/' },
    { path: '/activities/', label: 'Daycare and training', title: 'Explore daycare and training', personalLabel: 'Plans and sessions', personalPath: '/activities/my/' },
  ];

  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/accounts/');
    await expect(personal.getByRole('link')).toHaveText(expectedLinks);
    await expect(personal.locator('[aria-current=page]')).toHaveText('Overview');

    for (const catalogue of catalogues) {
      if (width < 1280) await mobileToggle.click();
      const link = publicMenu.getByRole('link', { name: catalogue.label, exact: true });
      await link.click();
      await expect(page).toHaveURL(new URL(catalogue.path, baseURL).href);
      if (width < 1280) await mobileToggle.click();
      await expect(link).toHaveAttribute('aria-current', 'page');
      if (width < 1280) await mobileToggle.click();
      await expect(page.getByRole('heading', { name: catalogue.title, level: 1 })).toHaveClass(/ui-title/);
      await expect(personal.getByRole('link')).toHaveText(expectedLinks);
      await expect(personal.locator('[aria-current]')).toHaveCount(0);

      const personalLink = personal.getByRole('link', { name: catalogue.personalLabel, exact: true });
      await personalLink.click();
      await expect(page).toHaveURL(new URL(catalogue.personalPath, baseURL).href);
      await expect(personalLink).toHaveAttribute('aria-current', 'page');
      await expect(publicMenu.locator(`a[href="${catalogue.path}"]:not([aria-current])`)).toHaveCount(1);
    }

    for (const [label, path] of [['Prices', '/pricing/'], ['About us', '/about-us/'], ['Contact', '/contact-us/']]) {
      if (width < 1280) await mobileToggle.click();
      await publicMenu.getByRole('link', { name: label, exact: true }).click();
      await expect(page).toHaveURL(new URL(path, baseURL).href);
      await expect(personal.getByRole('link')).toHaveText(expectedLinks);
      await expect(personal.locator('[aria-current]')).toHaveCount(0);
    }
    if (width < 1280) await mobileToggle.click();
    const account = publicMenu.locator('[data-account-menu]');
    await account.locator('summary').click();
    await expect(account.getByRole('link', { name: 'Plans and sessions', exact: true })).toHaveAttribute('href', '/activities/my/');
    await expect(account.getByRole('link', { name: 'Account details', exact: true })).toBeVisible();
  }
});

test('the service catalogues keep the public layout for visitors and staff', async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: 'django_language', value: 'en', url: baseURL }]);
  const catalogues = [
    ['/hotel/', 'A stay for your dog'],
    ['/activities/', 'Daycare, training and obedience'],
  ];
  for (const profile of ['visitor', 'staff']) {
    if (profile === 'staff') {
      await page.goto('/accounts/login/');
      await page.locator('#id_username').fill('e2e-operator');
      await page.locator('#id_password').fill('e2e-operator-password');
      await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    }
    for (const [path, title] of catalogues) {
      await page.goto(path);
      await expect(page.locator('main .ui-portal-nav')).toHaveCount(0);
      await expect(page.locator('main .ui-page')).toBeVisible();
      await expect(page.getByRole('heading', { name: title, level: 1 })).toBeVisible();
    }
  }
});

test('customer navigation remains usable with enlarged text', async ({ page, context }) => {
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: new URL('/', page.url()).href }]);
    for (const width of [320, 390, 768]) {
      await page.setViewportSize({ width, height: 900 });
      for (const path of ['/accounts/', '/hotel/book-now/']) {
        await page.goto(path);
        for (const scale of ['100%', '200%']) {
          await page.evaluate((size) => { document.documentElement.style.transition = 'none'; document.documentElement.style.fontSize = size; }, scale);
          await page.waitForTimeout(300);
          const layout = await page.evaluate(() => {
            const rect = (element) => { const r = element.getBoundingClientRect(); return { left:r.left, right:r.right, top:r.top, bottom:r.bottom }; };
            const logo = rect(document.querySelector('#navbar > div > a'));
            const buttonElement = document.querySelector('#mobile-menu-button');
            const button = getComputedStyle(buttonElement).display === 'none' ? null : rect(buttonElement);
            const links = [...document.querySelectorAll('.ui-portal-nav a')];
            return {
              width: document.documentElement.scrollWidth,
              viewport: innerWidth,
              logo, button,
              links: links.map((element) => ({ ...rect(element), scroll: element.scrollWidth, client: element.clientWidth })),
            };
          });
          expect(layout.width).toBeLessThanOrEqual(layout.viewport + 1);
          expect(layout.logo.left).toBeGreaterThanOrEqual(0);
          if (layout.button) {
            expect(layout.button.right).toBeLessThanOrEqual(width + 1);
            expect(layout.logo.right).toBeLessThanOrEqual(layout.button.left + 1);
            const menuButton = page.locator('#mobile-menu-button');
            await menuButton.click();
            await expect(menuButton).toHaveAttribute('aria-expanded', 'true');
            await page.keyboard.press('Escape');
            await expect(menuButton).toHaveAttribute('aria-expanded', 'false');
          }
          expect(layout.links).toHaveLength(5);
          for (const [index, link] of layout.links.entries()) {
            expect(link.left).toBeGreaterThanOrEqual(0);
            expect(link.right).toBeLessThanOrEqual(width + 1);
            expect(link.scroll).toBeLessThanOrEqual(link.client + 1);
            for (const other of layout.links.slice(index + 1)) {
              expect(link.right <= other.left + 1 || other.right <= link.left + 1 || link.bottom <= other.top + 1 || other.bottom <= link.top + 1).toBeTruthy();
            }
          }
        }
      }
    }
  }
});

test('enlarged public headings and customer fields fit their containers', async ({ page, context }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-customer');
  await page.locator('#id_password').fill('test-password-123');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: new URL('/', page.url()).href }]);
    for (const path of ['/', '/privacy-policy/', '/terms-and-conditions/', '/contact-us/', '/pets/add/', '/hotel/', '/pricing/']) {
      await page.goto(path);
      await page.evaluate(() => { document.documentElement.style.transition = 'none'; document.documentElement.style.fontSize = '200%'; });
      await page.waitForTimeout(300);
      const problems = await page.evaluate(() => [...document.querySelectorAll('main h1, main h2, main .ui-field')].filter((element) => {
        const style = getComputedStyle(element);
        if (style.display === 'none' || style.visibility === 'hidden' || element.classList.contains('sr-only')) return false;
        const box = element.getBoundingClientRect();
        const card = element.closest('.ui-card');
        const parent = card ? card.getBoundingClientRect() : { left: 0, right: innerWidth };
        return box.left < parent.left - 1 || box.right > parent.right + 1 || (element.type !== 'file' && element.scrollWidth > element.clientWidth + 1);
      }).map((element) => element.outerHTML.slice(0, 200)));
      expect(problems, `${language} ${path}`).toEqual([]);
    }
  }
});

test('management forms and schedules fit with enlarged text', async ({ page, context }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill('e2e-admin');
  await page.locator('#id_password').fill('e2e-admin-password');
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  for (const language of ['pt', 'en']) {
    await context.addCookies([{ name: 'django_language', value: language, url: new URL('/', page.url()).href }]);
    for (const path of ['/backoffice/catalog/types/create/', '/backoffice/activities/schedules/create/', '/backoffice/activities/sessions/create/', '/backoffice/activities/schedules/', '/backoffice/subscriptions/']) {
      await page.goto(path);
      await page.evaluate(() => { document.documentElement.style.transition = 'none'; document.documentElement.style.fontSize = '200%'; });
      await page.waitForTimeout(300);
      const problems = await page.evaluate(() => {
        const errors = [];
        if (document.documentElement.scrollWidth > innerWidth + 1) errors.push('page overflow');
        for (const element of document.querySelectorAll('.management-content legend, .management-content .ui-field')) {
          const box = element.getBoundingClientRect();
          if (box.width && (box.left < -1 || box.right > innerWidth + 1)) errors.push(element.outerHTML.slice(0, 150));
        }
        return errors;
      });
      expect(problems, `${language} ${path}`).toEqual([]);
    }
  }
});

test('photo selection exposes the full filename and works without JavaScript', async ({ browser, baseURL }) => {
  const filename = 'fotografia-muito-comprida-do-meu-cao-na-ferias-2026.png';
  for (const javascript of [true, false]) {
    const context = await browser.newContext({ baseURL, javaScriptEnabled: javascript, viewport: { width: 320, height: 900 } });
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill('e2e-customer');
    await page.locator('#id_password').fill('test-password-123');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    for (const language of ['pt', 'en']) {
      await context.addCookies([{ name: 'django_language', value: language, url: new URL('/', page.url()).href }]);
      await page.goto('/pets/add/');
      await page.evaluate(() => { document.documentElement.style.transition = 'none'; document.documentElement.style.fontSize = '200%'; });
      const input = page.locator('#id_photo');
      await expect(input).toBeVisible();
      await input.setInputFiles({ name: filename, mimeType: 'image/png', buffer: Buffer.from('not submitted') });
      expect(await input.evaluate((element) => element.files[0].name)).toBe(filename);
      if (javascript) {
        const status = page.locator('#pet-photo-selection');
        await expect(status).toBeVisible();
        await expect(status.locator('[data-selected-image-name]')).toHaveText(filename);
        await expect(status).toContainText(language === 'pt' ? 'Imagem selecionada' : 'Selected image');
        const bounds = await status.evaluate((element) => ({ scroll: element.scrollWidth, client: element.clientWidth, right: element.getBoundingClientRect().right }));
        expect(bounds.scroll).toBeLessThanOrEqual(bounds.client + 1);
        expect(bounds.right).toBeLessThanOrEqual(321);
      }
    }
    await context.close();
  }
});
