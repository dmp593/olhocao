const { test, expect } = require('@playwright/test');

test('payment retry text fits and support link has contrast at enlarged sizes', async ({ browser, baseURL }) => {
  for (const profile of ['staff', 'customer']) {
    const context = await browser.newContext({ baseURL, viewport: { width: 320, height: 900 } });
    const page = await context.newPage();
    await page.goto('/accounts/login/');
    await page.locator('#id_username').fill(profile === 'staff' ? 'e2e-operator' : 'e2e-customer');
    await page.locator('#id_password').fill(profile === 'staff' ? 'e2e-operator-password' : 'test-password-123');
    await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
    for (const language of ['pt', 'en']) {
      await context.addCookies([{ name: 'django_language', value: language, url: baseURL }]);
      for (const theme of ['light', 'dark']) {
        await page.goto('/hotel/bookings/1/retry/');
        await page.evaluate((value) => localStorage.setItem('olhocao-theme', value), theme);
        for (const width of [320, 1440]) {
          await page.setViewportSize({ width, height: 900 });
          await page.reload();
          await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
          const issues = await page.evaluate(() => {
            const errors = [];
            if (document.documentElement.scrollWidth > innerWidth + 1) errors.push('page overflow');
            for (const element of document.querySelectorAll('main .customer-payment-flow p, main .customer-payment-flow h2, main .customer-payment-flow h3, main .customer-payment-flow a, main .customer-payment-flow li')) {
              if (!element.getClientRects().length || !element.clientWidth) continue;
              if (element.scrollWidth > element.clientWidth + 1) errors.push(element.textContent.trim().slice(0, 100));
              const card = element.closest('.ui-card');
              if (card) {
                const box = element.getBoundingClientRect(), parent = card.getBoundingClientRect();
                if (box.left < parent.left - 1 || box.right > parent.right + 1) errors.push(`outside card: ${element.textContent.trim().slice(0, 50)}`);
              }
            }
            return errors;
          });
          expect(issues, `${profile} ${language} ${theme} ${width}`).toEqual([]);
          const support = page.locator('main a[href^="mailto:"]');
          await expect(support).toBeVisible();
          for (const interaction of ['hover', 'focus']) {
            if (interaction === 'hover') await support.hover(); else await support.focus();
            const contrast = await support.evaluate((element, { profile, theme }) => {
              const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d', { willReadFrequently: true });
              const luminance = () => {
                const channels = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map((value) => {
                  const v = value / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
                });
                return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
              };
              const backgrounds = profile === 'staff'
                ? [getComputedStyle(document.body).backgroundColor]
                : theme === 'dark'
                  ? ['#202631', '#11151d']
                  : ['#ffffff', getComputedStyle(document.documentElement).getPropertyValue('--color-primary-100').trim()];
              return Math.min(...backgrounds.map((color) => {
                ctx.fillStyle = color;
                ctx.fillRect(0, 0, 1, 1);
                const background = luminance();
                ctx.fillStyle = getComputedStyle(element).color;
                ctx.fillRect(0, 0, 1, 1);
                const foreground = luminance();
                return (Math.max(background, foreground) + 0.05) / (Math.min(background, foreground) + 0.05);
              }));
            }, { profile, theme });
            expect(contrast, `${profile} ${language} ${theme} ${interaction}`).toBeGreaterThanOrEqual(4.5);
          }
        }
      }
    }
    await context.close();
  }
});
