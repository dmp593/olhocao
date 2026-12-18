const { test, expect } = require('@playwright/test');

const variants = [
  { width: 320, language: 'pt', colorScheme: 'light', textSize: 200 },
  { width: 390, language: 'en', colorScheme: 'dark', textSize: 100 },
  { width: 1800, language: 'en', colorScheme: 'light', textSize: 100 },
  { width: 1800, language: 'pt', colorScheme: 'dark', textSize: 100 },
];

for (const { width, language, colorScheme, textSize } of variants) {
  test(`carousel controls fit below the content at ${width}px, ${language}, ${colorScheme}, ${textSize}% text`, async ({ page, baseURL }) => {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.setViewportSize({ width, height: 1010 });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.addInitScript(theme => localStorage.setItem('olhocao-theme', theme), colorScheme);
    await page.goto('/');
    await expect(page.locator('html')).toHaveAttribute('data-theme-resolved', colorScheme);
    await page.locator('html').evaluate((element, size) => { element.style.fontSize = `${size}%`; }, textSize);

    const carousels = page.locator('.slider-container');
    await expect(carousels).toHaveCount(2);
    for (const [carouselIndex, slideCount] of [4, 5].entries()) {
      const carousel = carousels.nth(carouselIndex);
      const controls = carousel.locator('.slider-controls');
      const indicators = controls.locator('.slider-indicator');
      await expect(indicators).toHaveCount(slideCount);
      const geometry = await carousel.evaluate(element => {
        const controls = element.querySelector('.slider-controls');
        const buttons = Array.from(controls.querySelectorAll('button'), button => button.getBoundingClientRect());
        const content = element.querySelector('.slider-slide:not([inert]) .slider-editorial');
        const rotation = controls.querySelector('.slider-rotation').getBoundingClientRect();
        const indicators = controls.querySelector('.slider-indicators').getBoundingClientRect();
        const contentBottom = Math.max(...Array.from(
          content.querySelectorAll('h2, p, a, img'), item => item.getBoundingClientRect().bottom,
        ));
        return {
          belowContent: controls.getBoundingClientRect().top >= contentBottom,
          rotationAligned: rotation.top === indicators.top && rotation.bottom === indicators.bottom,
          targetsFit: buttons.every(box => box.width >= 44 && box.height >= 44 && box.left >= 0 && box.right <= innerWidth),
          targetsClear: buttons.every((a, i) => buttons.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)),
        };
      });
      expect(geometry).toEqual({ belowContent: true, rotationAligned: true, targetsFit: true, targetsClear: true });
      await indicators.last().click();
      await expect(indicators.last()).toHaveAttribute('aria-current', 'true');
      await indicators.last().focus();
      await page.keyboard.press('ArrowRight');
      await expect(indicators.first()).toHaveAttribute('aria-current', 'true');
      await expect(indicators.first()).toBeFocused();
      await expect(indicators.first()).toHaveCSS('outline-style', 'solid');
    }
  });
}

test('pauses on slide hover and resumes in the focused control while respecting page visibility', async ({ page, baseURL }) => {
  await page.context().addCookies([{ name: 'django_language', value: 'en', url: baseURL }]);
  await page.clock.install();
  await page.goto('/');
  const hero = page.locator('.slider-container').first();
  const active = hero.locator('.slider-slide:not([inert])');
  const rotation = hero.locator('.slider-rotation');
  await expect(active).toHaveAttribute('data-index', '0');
  await active.locator('.slider-heading').hover();
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '0');

  await rotation.click();
  await expect(rotation).toHaveAccessibleName('Resume automatic slide rotation');
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '0');
  await rotation.focus();
  await page.keyboard.press('Space');
  await expect(rotation).toBeFocused();
  await expect(rotation).toHaveAccessibleName('Pause automatic slide rotation');
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '1');
  await expect(rotation).toBeFocused();

  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '1');
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '2');

  const action = active.locator('.slider-editorial-action').first();
  await action.focus();
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '2');
  await expect(action).toBeFocused();
});

test('reduced motion starts without autoplay or fade', async ({ page, baseURL }) => {
  await page.context().addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.clock.install();
  await page.goto('/');
  const hero = page.locator('.slider-container').first();
  const active = hero.locator('.slider-slide:not([inert])');
  const rotation = hero.getByRole('button', { name: 'Retomar a rotação automática dos slides' });
  await expect(rotation).toBeVisible();
  await expect(active).toHaveCSS('transition-property', 'none');
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '0');
  await rotation.click();
  await expect(hero.getByRole('button', { name: 'Pausar a rotação automática dos slides' })).toBeVisible();
  await page.clock.fastForward(5100);
  await expect(active).toHaveAttribute('data-index', '1');
});
