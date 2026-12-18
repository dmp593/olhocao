const { expect, test } = require("@playwright/test");

const customerCredentials = {
  username: "e2e-customer",
  password: "test-password-123",
};
const administratorCredentials = {
  username: "e2e-admin",
  password: "e2e-admin-password",
};
const operatorCredentials = {
  username: "e2e-operator",
  password: "e2e-operator-password",
};

async function login(page, credentials, next = "") {
  const loginPath = next ? `/accounts/login/?next=${encodeURIComponent(next)}` : "/accounts/login/";
  await page.goto(loginPath);
  await page.getByLabel("Username").fill(credentials.username);
  await page.getByLabel("Password").fill(credentials.password);
  await page.getByRole("button", { name: "Sign in" }).click();
}

async function expectConsistentPage(page, { patterned = true } = {}) {
  await expect(page.locator("h1")).toHaveCount(1);
  await expect(page.locator("main")).toBeVisible();

  const problems = await page.evaluate(() => {
    const visible = (element) => {
      const style = getComputedStyle(element);
      return style.display !== "none" && style.visibility !== "hidden";
    };
    const controls = [...document.querySelectorAll("input, select, textarea")]
      .filter((control) => control.type !== "hidden" && visible(control));
    const unlabeledControls = controls.filter((control) => {
      const id = control.id;
      return !(
        control.getAttribute("aria-label") ||
        control.getAttribute("aria-labelledby") ||
        control.closest("label") ||
        (id && document.querySelector(`label[for="${CSS.escape(id)}"]`))
      );
    });
    const oversizedCheckboxes = controls
      .filter((control) => control.type === "checkbox")
      .filter((control) => {
        const box = control.getBoundingClientRect();
        return box.width > 36 || box.height > 36;
      });
    const oversizedActions = [...document.querySelectorAll(".ui-btn")]
      .filter(visible)
      .filter((action) => action.getBoundingClientRect().height > 72);
    const cardsWithoutSpacing = [...document.querySelectorAll(".ui-card")]
      .filter(visible)
      .filter((card) => {
        if (Number.parseFloat(getComputedStyle(card).paddingLeft) >= 16) return false;
        return ![...card.children].some(
          (child) => Number.parseFloat(getComputedStyle(child).paddingLeft) >= 16,
        );
      });
    return {
      horizontalOverflow:
        document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      unlabeledControls: unlabeledControls.map((control) => control.outerHTML),
      oversizedCheckboxes: oversizedCheckboxes.map((control) => control.outerHTML),
      oversizedActions: oversizedActions.map((action) => action.outerHTML),
      cardsWithoutSpacing: cardsWithoutSpacing.map((card) => card.outerHTML),
      usesBrandTypeface: getComputedStyle(document.body).fontFamily.includes("Bricolage Grotesque"),
    };
  });

  expect(problems).toEqual({
    horizontalOverflow: false,
    unlabeledControls: [],
    oversizedCheckboxes: [],
    oversizedActions: [],
    cardsWithoutSpacing: [],
    usesBrandTypeface: true,
  });
  if (await page.locator("body.management-shell").count()) {
    await expect(page.locator(".management-content")).toBeVisible();
    await expect(page.locator(".bg-paws")).toHaveCount(0);
  } else if (patterned) {
    await expect(page.locator(".ui-patterned-page .bg-paws").first()).toBeAttached();
  }
}

async function visitAndAudit(page, path, options = {}) {
  const response = await page.goto(path);
  expect(response, `No HTTP response received for ${path}`).not.toBeNull();
  expect(response.status(), `${path} returned HTTP ${response.status()}`).toBeLessThan(400);
  await expectConsistentPage(page, options);
}

async function expectCatalogBadgesToRemainLegible(catalogCard) {
  const catalogBadges = catalogCard.locator("[data-catalog-card-badges] .ui-badge");
  await expect(catalogBadges).toHaveCount(3);

  const badgeLayout = await catalogBadges.evaluateAll(async (badges) => {
    await document.fonts.ready;
    const rectangles = badges.map((badge) => badge.getBoundingClientRect());
    const usesOneLine = (selector) => {
      const badge = badges.find((element) => element.matches(selector));
      const range = document.createRange();
      range.selectNodeContents(badge);
      return range.getClientRects().length === 1;
    };

    return {
      badgesDoNotOverlap: rectangles.every((rectangle, index) =>
        rectangles.slice(index + 1).every(
          (otherRectangle) =>
            rectangle.right <= otherRectangle.left ||
            otherRectangle.right <= rectangle.left ||
            rectangle.bottom <= otherRectangle.top ||
            otherRectangle.bottom <= rectangle.top,
        ),
      ),
      badgesKeepNaturalWidth: badges.every(
        (badge) => getComputedStyle(badge).flexShrink === "0",
      ),
      countBadgeUsesOneLine: usesOneLine(".management-option-count"),
      visibilityBadgeUsesOneLine: usesOneLine(".management-visibility"),
      pageHasHorizontalOverflow:
        document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
    };
  });

  expect(badgeLayout).toEqual({
    badgesDoNotOverlap: true,
    badgesKeepNaturalWidth: true,
    countBadgeUsesOneLine: true,
    visibilityBadgeUsesOneLine: true,
    pageHasHorizontalOverflow: false,
  });
}

test.beforeEach(async ({ page }) => {
  const browserErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") browserErrors.push(message.text());
  });
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.browserErrors = browserErrors;
});

test.afterEach(async ({ page }) => {
  expect(page.browserErrors).toEqual([]);
});

test("public navigation, offer cards and authentication return path", async ({ page }) => {
  await page.goto("/activities/");
  await expectConsistentPage(page, { patterned: false });
  await expect(page.getByRole("heading", { name: "Daycare, training and obedience" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Buy" }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "Subscribe" })).toBeVisible();

  const subscriptionLink = page.getByRole("link", { name: "Subscribe" }).first();
  const commercialName = (await subscriptionLink.locator("xpath=ancestor::article").getByRole("heading", { level: 3 }).innerText()).trim();
  await subscriptionLink.click();
  await expect(page).toHaveURL(/\/accounts\/login\/\?next=/);
  await page.getByLabel("Username").fill(customerCredentials.username);
  await page.getByLabel("Password").fill(customerCredentials.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/activities\/offers\/\d+\/purchase\/$/);
  await expect(page.getByRole("heading", { name: commercialName, level: 1, exact: true })).toBeVisible();
});

test("public navigation survives resize, reload, history and delayed JavaScript", async ({
  browser,
  page,
}) => {
  const publicNavigation = page.locator("#public-navigation-menu");
  const hotelLink = publicNavigation.getByRole("link", { name: "Hotel" });

  for (const width of [1440, 768, 390, 2048, 767, 1024, 1279, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/pricing/");

    if (width >= 1280) {
      await expect(publicNavigation).toBeVisible();
      await expect(hotelLink).toBeVisible();
    } else {
      await page.getByRole("button", { name: "Open navigation menu" }).click();
      await expect(publicNavigation).toBeVisible();
      await expect(hotelLink).toBeVisible();
    }
  }

  await page.goto("/about-us/");
  await page.goBack();
  await expect(publicNavigation).toBeVisible();
  await expect(hotelLink).toBeVisible();
  await page.reload();
  await expect(hotelLink).toBeVisible();

  const noJavaScriptContext = await browser.newContext({
    javaScriptEnabled: false,
    viewport: { width: 1440, height: 900 },
  });
  const noJavaScriptPage = await noJavaScriptContext.newPage();
  await noJavaScriptPage.goto("/pricing/");
  await expect(
    noJavaScriptPage.locator("#public-navigation-menu").getByRole("link", { name: "Hotel" }),
  ).toBeVisible();
  await noJavaScriptContext.close();
});

test("appearance switcher supports light, dark and automatic themes", async ({ page, browserName }) => {
  if (browserName === "firefox") {
    // Start the Firefox content process before applying the media override.
    await page.goto("/health/live/");
  }
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/pricing/");
  await expectConsistentPage(page, { patterned: false });

  const root = page.locator("html");
  const themePicker = page.locator("[data-theme-picker]");
  await expect(root).toHaveAttribute("data-theme-preference", "auto");
  await expect(root).toHaveAttribute("data-theme-resolved", "dark");

  const darkPalette = await page.evaluate(() => {
    const bodyStyle = getComputedStyle(document.body);
    const headingStyle = getComputedStyle(document.querySelector("h1"));
    return {
      bodyBackground: bodyStyle.backgroundColor,
      headingColor: headingStyle.color,
      colorScheme: document.documentElement.style.colorScheme,
    };
  });
  expect(darkPalette).toEqual({
    bodyBackground: "rgb(17, 21, 29)",
    headingColor: "rgb(248, 250, 252)",
    colorScheme: "dark",
  });
  await page.goto("/hotel/");
  await expect(root).toHaveAttribute("data-theme-resolved", "dark");
  await expect(page.locator("[data-hotel-options] .ui-card").first()).toHaveCSS("background-color", "rgb(28, 34, 45)");
  await page.goto("/pricing/");

  await themePicker.locator("summary").click();
  await themePicker.getByRole("button", { name: /Light/ }).click();
  await expect(root).toHaveAttribute("data-theme-preference", "light");
  await expect(root).toHaveAttribute("data-theme-resolved", "light");
  expect(await page.evaluate(() => localStorage.getItem("olhocao-theme"))).toBe("light");

  await page.reload();
  await expect(root).toHaveAttribute("data-theme-resolved", "light");

  await themePicker.locator("summary").click();
  await themePicker.getByRole("button", { name: /Automatic/ }).click();
  await expect(root).toHaveAttribute("data-theme-resolved", "dark");
  await page.emulateMedia({ colorScheme: "light" });
  await expect(root).toHaveAttribute("data-theme-resolved", "light");

  await login(page, administratorCredentials);
  await page.goto("/backoffice/dashboard/");
  await expectConsistentPage(page);
  await expect(page.locator("[data-theme-picker]")).toBeVisible();
  await expect(root).toHaveAttribute("data-theme-preference", "auto");

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/pricing/");
  await page.getByRole("button", { name: "Open navigation menu" }).click();

  const mobilePicker = page.locator(".ui-theme-segmented");
  await expect(mobilePicker).toBeVisible();
  await expect(page.locator("[data-theme-desktop-picker]")).toBeHidden();
  await expect(mobilePicker.getByRole("button", { name: "Automatic" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );

  const automaticIconParts = await mobilePicker
    .getByRole("button", { name: "Automatic" })
    .locator("svg g")
    .evaluateAll((parts) =>
      parts.map((part) => {
        const rectangle = part.getBoundingClientRect();
        return { left: rectangle.left, right: rectangle.right };
      }),
    );
  expect(automaticIconParts).toHaveLength(2);
  expect(automaticIconParts[0].right).toBeLessThan(automaticIconParts[1].left);

  await mobilePicker.getByRole("button", { name: "Dark" }).click();
  await expect(root).toHaveAttribute("data-theme-resolved", "dark");
});

test("all public pages share the visual system and render without errors", async ({ page }) => {
  const publicPaths = [
    "/",
    "/pricing/",
    "/contact-us/",
    "/about-us/",
    "/terms-and-conditions/",
    "/privacy-policy/",
    "/activities/",
    "/accounts/login/",
    "/accounts/signup/",
    "/accounts/password-reset/",
  ];

  for (const path of publicPaths) {
    await visitAndAudit(page, path, { patterned: false });
  }
});

test("customer can read and open dashboard records with a pointer or keyboard", async ({ page, browserName }) => {
  const tabKey = browserName === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab";
  await login(page, customerCredentials);
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const colorScheme of ["dark", "light"]) {
    await page.emulateMedia({ colorScheme });
    await page.goto("/accounts/");
    await expect(page.locator("html")).toHaveAttribute("data-theme-resolved", colorScheme);
    await page.keyboard.press(tabKey);
    await expect(page.getByRole("link", { name: "Skip to main content" })).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.locator("main")).toBeFocused();

    const booking = page.locator('main a[href="/hotel/bookings/1/"]');
    for (const interaction of ["hover", "focus"]) {
      if (interaction === "hover") {
        await booking.hover();
      } else {
        await page.mouse.move(0, 0);
        await booking.focus();
        await page.keyboard.press("Shift+" + tabKey);
        await page.keyboard.press(tabKey);
        await expect(booking).toBeFocused();
        await expect(booking).toHaveCSS("outline-style", "solid");
      }

      const contrast = await booking.locator("strong, .ui-badge, .text-sm").evaluateAll((labels) => {
        // Composite the actual CSS colours, including translucent status badges.
        const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
        const luminance = () => {
          const rgb = Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3).map((byte) => {
            const value = byte / 255;
            return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
          });
          return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
        };
        return labels.map((label) => {
          const layers = ["white"];
          for (let node = label; node; node = node.parentElement) {
            layers.splice(1, 0, getComputedStyle(node).backgroundColor);
          }
          for (const color of layers) {
            ctx.fillStyle = color;
            ctx.fillRect(0, 0, 1, 1);
          }
          const background = luminance();
          ctx.fillStyle = getComputedStyle(label).color;
          ctx.fillRect(0, 0, 1, 1);
          const text = luminance();
          return (Math.max(text, background) + 0.05) / (Math.min(text, background) + 0.05);
        });
      });
      expect(Math.min(...contrast), colorScheme + " " + interaction).toBeGreaterThanOrEqual(4.5);
    }
  }
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL("/hotel/bookings/1/");

  await page.goto("/hotel/bookings/");
  const cancelled = page.getByRole("article").filter({ has: page.getByRole("heading", { name: "Booking #2" }) });
  await expect(cancelled.getByText("Cancelled", { exact: true })).toBeVisible();
  await page.goto("/accounts/");
  const plan = page.locator('main a[href*="#plan-"]').first();
  const href = await plan.getAttribute("href");
  await plan.click();
  await expect(page).toHaveURL(href);
  await expect(page.locator(href.slice(href.indexOf("#")))).toBeInViewport();
});

test("customer can navigate every portal and complete a one-night booking review", async ({ page }) => {
  await login(page, customerCredentials);
  const portalPaths = [
    "/accounts/",
    "/pets/",
    "/hotel/bookings/",
    "/activities/my/",
    "/activities/my/documents/",
    "/accounts/change/",
  ];
  for (const path of portalPaths) {
    await visitAndAudit(page, path);
    await expect(page.locator('nav[aria-label="Customer area"]')).toBeVisible();
  }

  await page.goto("/pets/add/");
  await expectConsistentPage(page);
  await expect(page.locator('select[name="species"]')).toHaveCount(0);
  await page.getByLabel("Name").fill("Pipoca");
  await page.getByLabel("Breed").fill("Labrador");
  await page.getByRole("combobox", { name: "Sex", exact: true }).selectOption("F");
  await page.getByLabel("Birthdate").fill("2022-04-10");
  await page.getByRole("button", { name: "Add dog" }).click();
  await expect(page).toHaveURL("/pets/");
  await expect(page.getByText("Pipoca", { exact: true })).toBeVisible();

  await page.goto("/hotel/bookings/1/");
  await expectConsistentPage(page);
  await expect(page.getByText("Dog • Mixed", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "Complete Payment" })).toBeVisible();

  await page.goto("/hotel/book-now/");
  await page.locator('label[for^="pet-"]').first().click();
  const startDate = new Date();
  startDate.setDate(startDate.getDate() + 10);
  const endDate = new Date(startDate);
  endDate.setDate(endDate.getDate() + 1);
  const dateValue = (value) => value.toISOString().slice(0, 10);
  await page.locator('#start_date').fill(dateValue(startDate));
  await page.locator('#end_date').fill(dateValue(endDate));
  await page.getByRole("button", { name: /Continue to extras/ }).click();
  await expect(page).toHaveURL("/hotel/book-now/services/");
  await expect(page.getByText("1 night", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Review booking/i }).click();
  await expect(page).toHaveURL("/hotel/book-now/review/");
  await expect(page.getByText("Dog • Mixed", { exact: true })).toBeVisible();
});

test("all customer self-service pages remain consistent and reachable", async ({ page }) => {
  await login(page, customerCredentials);
  const customerPaths = [
    "/accounts/password-change/",
    "/pets/1/",
    "/pets/1/edit/",
    "/pets/1/delete/",
    "/hotel/bookings/1/modify/",
    "/hotel/bookings/1/cancel/",
    "/activities/sessions/",
    "/activities/offers/1/purchase/",
    "/activities/offers/2/purchase/",
  ];

  for (const path of customerPaths) {
    await visitAndAudit(page, path);
    await expect(page.locator('nav[aria-label="Customer area"]')).toBeVisible();
  }
});

test("cancelled booking never exposes a stale payment action", async ({ page }) => {
  await login(page, customerCredentials);
  await page.goto("/hotel/bookings/2/");
  await expectConsistentPage(page);
  await expect(page.getByText("Booking cancelled", { exact: true })).toBeVisible();
  await expect(page.getByText("No further payment is required.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Complete Payment" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Try payment again" })).toHaveCount(0);
});

test("administrator navigation stays inside management and exposes developer admin separately", async ({ page }) => {
  await login(page, administratorCredentials);
  const managementPaths = [
    "/backoffice/dashboard/",
    "/backoffice/users/",
    "/backoffice/activities/",
    "/backoffice/activities/calendar/",
    "/backoffice/activities/trainers/",
    "/backoffice/activities/trainers/create/",
    "/backoffice/activities/schedules/",
    "/backoffice/activities/schedules/create/",
    "/backoffice/activities/closures/",
    "/backoffice/activities/closures/create/",
    "/backoffice/subscriptions/",
    "/backoffice/catalog/",
    "/backoffice/catalog/optional-services/",
    "/backoffice/catalog/types/create/",
    "/backoffice/catalog/projections/",
    "/backoffice/promotions/create/",
    "/backoffice/activities/sessions/create/",
    "/backoffice/users/2/",
    "/backoffice/users/2/edit/",
    "/backoffice/users/2/password/",
    "/backoffice/subscriptions/2/",
    "/backoffice/contacts-requests/",
    "/backoffice/legal-documents/",
    "/backoffice/legal-documents/create/",
    "/backoffice/site-content/",
    "/backoffice/site-content/settings/",
    "/backoffice/site-content/slides/",
    "/backoffice/site-content/slides/1/edit/",
    "/hotel/bookings/1/",
  ];
  for (const path of managementPaths) {
    await visitAndAudit(page, path);
    await expect(page.locator('nav[aria-label="Management navigation"]')).toBeVisible();
    if (path === "/backoffice/activities/calendar/") {
      const filters = page.locator(".management-calendar-disclosures details").first();
      await filters.locator("summary").click();
      const apply = filters.getByRole("button", { name: "Show schedule", exact: true });
      await expect(apply).toBeVisible();
      const dimensions = await apply.boundingBox();
      expect(dimensions.height).toBeGreaterThanOrEqual(44);
      expect(dimensions.height).toBeLessThanOrEqual(72);
      await expectConsistentPage(page);
    }
  }

  await page.goto("/hotel/bookings/");
  await expect(page).toHaveURL("/backoffice/dashboard/");
  await page.goto("/hotel/bookings/1/");
  await expect(page.getByRole("link", { name: "Send link for payment" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Hotel bookings" })).toBeVisible();
  await page.locator("details[data-dropdown]").last().locator("summary").click();
  const developerAdminLink = page.getByRole("link", { name: "Django administration" });
  await expect(developerAdminLink).toBeVisible();
  const menuItemGap = await developerAdminLink.evaluate((link) =>
    Number.parseFloat(getComputedStyle(link).columnGap),
  );
  expect(menuItemGap).toBeGreaterThanOrEqual(12);
});

test("administrator can understand prices, plans and centrally associate a reusable optional service", async ({
  page,
}) => {
  await login(page, administratorCredentials);
  await page.goto("/backoffice/catalog/");
  await page.getByRole("button", { name: "Ver em português" }).click();

  const portugueseDaycareCard = page.locator("article", { hasText: "ATL E2E" });
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await expectCatalogBadgesToRemainLegible(portugueseDaycareCard);
  }

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByRole("button", { name: "Ver em inglês" }).click();
  const daycareCard = page.locator("article", { hasText: "E2E daycare" });
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await expectCatalogBadgesToRemainLegible(daycareCard);
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  await daycareCard.getByRole("link", { name: "Open E2E daycare" }).click();
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Levels, prices and plans" })).toBeVisible();
  const levelHelp = page.getByText("About levels", { exact: true });
  const levelDefinition = page.getByText("A level defines operational rules", { exact: false });
  const reorderInstructions =
    "Drag the six-dot handle to reorder levels. With the handle focused, use the up and down arrow keys.";
  await expect(levelDefinition).toBeHidden();
  await levelHelp.focus();
  await expect(levelHelp).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(levelDefinition).toBeVisible();
  await expect(page.getByText(reorderInstructions, { exact: true })).toBeVisible();
  await page.keyboard.press("Space");
  await expect(levelDefinition).toBeHidden();

  const levelItems = page.locator("[data-level-order-item]");
  await expect(levelItems).toHaveCount(2);
  const reorderNormal = levelItems.first().getByRole("button", { name: "Reorder Normal" });
  await expect(reorderNormal).toHaveAccessibleDescription(reorderInstructions);
  await reorderNormal.press("ArrowDown");
  await expect(page.getByRole("status")).toHaveText("Catalog level order saved.");
  await expect(levelItems.first().getByRole("heading", { name: "Premium E2E" })).toBeVisible();
  await page.reload();
  await expect(levelItems.first().getByRole("heading", { name: "Premium E2E" })).toBeVisible();

  const lastLevelBounds = await levelItems.last().boundingBox();
  const dragSaveResponse = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      response.url().endsWith("/levels/order/"),
  );
  await levelItems
    .first()
    .getByRole("button", { name: "Reorder Premium E2E" })
    .dragTo(levelItems.last(), {
      targetPosition: {
        x: lastLevelBounds.width / 2,
        y: lastLevelBounds.height - 8,
      },
    });
  expect((await dragSaveResponse).ok()).toBe(true);
  await expect(levelItems.first().getByRole("heading", { name: "Normal" })).toBeVisible();
  await page.reload();
  await expect(levelItems.first().getByRole("heading", { name: "Normal" })).toBeVisible();

  await page.getByRole("link", { name: "Manage extras" }).click();
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Extras", exact: true })).toBeVisible();
  await expect(page.getByLabel("Service or level")).toHaveValue(/type:\d+/);
  await page.getByRole("checkbox", { name: "Bath and grooming", exact: true }).check();
  await expect(page.getByRole("status")).toHaveText("You have unsaved changes.");
  await page.getByRole("button", { name: "Save extras", exact: true }).click();

  await expect(page.getByText("Extras updated.")).toBeVisible();
  await expect(page.getByRole("checkbox", { name: "Bath and grooming", exact: true })).toBeChecked();
  await expect(page.getByRole("heading", { name: /E2E daycare · Whole service/ })).toBeVisible();
});

test("administrator can search large promotion audiences without loading them into the form", async ({
  page,
}) => {
  await login(page, administratorCredentials);
  await page.goto("/backoffice/promotions/create/");
  await expectConsistentPage(page);
  await page.getByText("Advanced conditions", { exact: true }).click();

  await page.getByLabel("Specific customers").fill("Joana");
  const customerResult = page.getByRole("button").filter({ hasText: "Joana Silva" });
  await expect(customerResult).toBeVisible();
  await customerResult.click();
  const customerPicker = page.locator("[data-async-multi-select]").filter({
    has: page.getByLabel("Specific customers"),
  });
  await expect(
    customerPicker.locator("[data-async-selected-item]", { hasText: "Joana Silva" }),
  ).toBeVisible();

  const breedPicker = page.locator("[data-async-multi-select]").filter({
    has: page.getByLabel("Eligible breeds"),
  });
  await breedPicker.getByLabel("Eligible breeds").fill("Mixed");
  const breedResult = breedPicker.getByRole("button", { name: "Mixed", exact: true });
  await expect(breedResult).toBeVisible();
  await breedResult.click();
  await expect(
    breedPicker.locator("[data-async-selected-item]").getByText("Mixed", { exact: true }),
  ).toBeVisible();
});

test('opening the booking payment anchor keeps verification in view for staff and tutors', async ({ browser, baseURL }) => {
  for (const [username, password] of [['e2e-operator', 'e2e-operator-password'], ['e2e-customer', 'test-password-123']]) {
    const context = await browser.newContext({ baseURL, viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' });
    try {
      const page = await context.newPage();
      await context.addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
      await page.goto('/accounts/login/');
      await page.locator('#id_username').fill(username);
      await page.locator('#id_password').fill(password);
      await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
      await page.goto('/hotel/bookings/1/#booking-payment-title');

      const card = page.locator('section[aria-labelledby="booking-payment-title"]');
      const button = page.getByRole('button', { name: 'Verificar estado do pagamento' });
      await expect(button).toHaveCount(1);
      await expect(card.getByRole('button', { name: 'Verificar estado do pagamento' })).toBeVisible();
      await expect(card.locator('form')).toHaveAttribute('action', '/hotel/bookings/1/verify/');
      await expect(card.getByRole('heading', { name: 'Pagamento' })).toBeInViewport({ ratio: 1 });
      await expect(button).toBeInViewport({ ratio: 1 });
      if (username === 'e2e-operator') await expect(page.locator('main a[href*="easypay"]')).toHaveCount(0);

      await page.goto('/hotel/bookings/2/#booking-payment-title');
      await expect(page.locator('#booking-payment-title')).toBeInViewport();
      await expect(button).toHaveCount(0);
    } finally {
      await context.close();
    }
  }
});

test("administrator can confirm a documented complimentary stay without a fake payment", async ({
  page,
}) => {
  await login(page, administratorCredentials);
  await page.goto("/hotel/bookings/1/price/");
  await expectConsistentPage(page);
  await page.getByLabel("New final price").fill("0.00");
  await page.getByLabel("Reason for the change").fill("E2E goodwill after a service complaint");
  await page.getByRole("button", { name: "Save final price" }).click();

  await expect(page).toHaveURL("/hotel/bookings/1/");
  await expect(page.getByText("The booking is confirmed as complimentary.")).toBeVisible();
  await expect(page.getByText("Confirmed complimentary stay")).toBeVisible();
  await expect(page.getByRole("link", { name: "Send link for payment" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Complete Payment" })).toHaveCount(0);
});

test("administrator uses audited cancellation pages for reservations and sessions", async ({
  page,
}) => {
  await login(page, administratorCredentials);

  await page.goto("/backoffice/activities/reservations/1/cancel/");
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Cancel activity reservation" })).toBeVisible();
  await expect(page.getByLabel("Return this use to the customer")).toBeChecked();
  await page
    .getByLabel("Cancellation reason")
    .fill("Customer requested an exceptional management cancellation");
  await page.getByRole("button", { name: "Confirm cancellation" }).click();
  await expect(page).toHaveURL("/backoffice/activities/");
  await expect(page.getByText("Reservation cancelled and the use was returned.")).toBeVisible();

  await page.goto("/backoffice/activities/sessions/2/edit/");
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Cancel session" })).toBeVisible();
  await page.getByLabel("Cancellation reason").fill("Exceptional closure confirmed by management");
  await page.getByRole("button", { name: "Cancel session and notify customers" }).click();
  await expect(page).toHaveURL("/backoffice/activities/calendar/");
  await expect(
    page.getByText("Session cancelled; 1 customer reservations were released."),
  ).toBeVisible();

  await page.goto("/backoffice/activities/sessions/2/edit/");
  await expectConsistentPage(page);
  await expect(page.getByText("This session is cancelled.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Save session" })).toHaveCount(0);
});

test("operator uses management but cannot access developer administration", async ({ page }) => {
  await login(page, operatorCredentials);
  await page.goto("/backoffice/dashboard/");
  await expectConsistentPage(page);
  await expect(page.locator('nav[aria-label="Management navigation"]')).toBeVisible();

  await page.locator("details[data-dropdown]").last().locator("summary").click();
  await expect(page.getByRole("link", { name: "Django administration" })).toHaveCount(0);

  await page.goto("/admin/");
  await expect(page).toHaveURL(/\/admin\/login\/\?next=\/admin\//);
});

test("administrator can switch language without leaving management", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto("/backoffice/dashboard/?medical=medication");

  const portugueseFlag = page.getByRole("button", { name: "Ver em português" }).locator("img");
  await expect(portugueseFlag).toBeVisible();
  expect(await portugueseFlag.evaluate((flag) => flag.getBoundingClientRect().width)).toBe(24);
  expect(await portugueseFlag.evaluate((flag) => flag.getBoundingClientRect().height)).toBe(24);

  await page.getByRole("button", { name: "Ver em português" }).click();
  await expect(page).toHaveURL("/backoffice/dashboard/?medical=medication");
  await expect(page.getByRole("heading", { name: "Gestão do hotel" })).toBeVisible();
  await expect(page.locator('nav[aria-label="Navegação da gestão"]')).toBeVisible();

  const englishFlag = page.locator('button[name="language"][value="en"] img');
  await expect(englishFlag).toBeVisible();
  expect(await englishFlag.evaluate((flag) => flag.getBoundingClientRect().width)).toBe(24);
  expect(await englishFlag.evaluate((flag) => flag.getBoundingClientRect().height)).toBe(24);
});

test("operator can update translated frontoffice content without changing its layout", async ({
  page,
}) => {
  await login(page, operatorCredentials);
  await page.goto("/backoffice/site-content/");
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Public website", exact: true })).toBeVisible();

  await page.getByRole("link", { name: "Edit information" }).click();
  await expect(page).toHaveURL("/backoffice/site-content/settings/");
  await expectConsistentPage(page);
  await page.getByLabel("Pricing title (English)").fill("E2E managed pricing");
  await page.getByRole("button", { name: "Save information" }).click();
  await expect(page).toHaveURL("/backoffice/site-content/");
  await expect(page.getByText("Website settings updated.")).toBeVisible();

  await page.goto("/pricing/");
  await expect(page.getByRole("heading", { name: "E2E managed pricing" })).toBeVisible();
  await expectConsistentPage(page, { patterned: false });

  await page.goto("/backoffice/site-content/slides/1/edit/");
  await expect(page.getByText("Current image", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Image description (English)")).not.toHaveValue("");
});

test("administrator can create a customer and set an emergency password", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.goto("/backoffice/users/create/");
  await page.getByLabel("First name").fill("Rita");
  await page.getByLabel("Last name").fill("Costa");
  await page.getByLabel("Email address").fill("rita.e2e@example.com");
  await page.getByLabel("Username").fill("rita-e2e");
  await page.getByLabel("Phone number").fill("912345678");
  await page.getByLabel("VAT number").fill("245716351");
  await page.getByRole("button", { name: "Create and send invitation" }).click();
  await expect(page).toHaveURL(/\/backoffice\/users\/\d+\/$/);
  const userId = page.url().match(/users\/(\d+)\/$/)[1];

  await page.goto(`/backoffice/users/${userId}/password/`);
  await expectConsistentPage(page);
  await page.getByLabel("New password", { exact: true }).fill("Rita-E2E-Only-8472");
  await page.getByLabel("New password confirmation").fill("Rita-E2E-Only-8472");
  await page.getByRole("button", { name: "Set password" }).click();
  await expect(page).toHaveURL(`/backoffice/users/${userId}/`);
  await expect(page.getByText("The customer's password was updated.")).toBeVisible();
});

test("administrator can build a legal document with dynamic sections and clauses", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.goto("/backoffice/legal-documents/create/");
  await expectConsistentPage(page);
  await page.setViewportSize({ width: 390, height: 844 });

  await page.locator('select[name="doc_type"]').selectOption("privacy");
  const effectiveDate = page.locator('input[name="effective_date"]');
  await page.locator('input[name="name_pt"]').fill("Privacidade E2E");
  await page.locator('input[name="name_en"]').fill("E2E Privacy");
  await page.locator('textarea[name="heading_pt"]').fill("Como protegemos os seus dados.");
  await page.locator('textarea[name="heading_en"]').fill("How we protect your data.");

  await page.getByRole("button", { name: "Add Section" }).click();
  const section = page.locator("[data-legal-section]");
  await expect(section).toHaveCount(1);
  const portugueseTitle = section.locator('input[name$="-title_pt"]');
  await portugueseTitle.evaluate((field) => field.removeAttribute("maxlength"));
  await portugueseTitle.fill("a".repeat(256));
  await section.locator('input[name$="-title_en"]').fill("Personal data");
  await section.getByRole("button", { name: "Add Clause" }).click();
  await section.locator('textarea[name$="-text_pt"]').fill("Recolhemos apenas os dados necessários.");
  await section.locator('textarea[name$="-text_en"]').fill("We only collect necessary data.");
  const save = page.getByRole("button", { name: "Save Document" });
  await page.locator("[data-legal-document-editor]").evaluate((form) => { form.noValidate = true; });
  await save.click();
  const summary = page.locator("[data-error-focus]");
  await expect(summary).toBeFocused();
  await expect(summary).toBeInViewport();
  await expect(summary.locator('a[href="#id_effective_date"]')).toBeVisible();

  await effectiveDate.fill("2026-09-02");
  await page.locator("[data-legal-document-editor]").evaluate((form) => { form.noValidate = true; });
  await save.click();
  await expect(summary).toHaveCount(0);
  await expect(portugueseTitle).toHaveAttribute("aria-invalid", "true");
  await expect(portugueseTitle).toBeFocused();
  await expect(portugueseTitle).toBeInViewport();

  await portugueseTitle.fill("Dados pessoais");
  await save.click();

  await expect(page).toHaveURL("/backoffice/legal-documents/");
  await expect(page.getByText("E2E Privacy", { exact: false })).toBeVisible();
});

test("management UI remains usable on a phone viewport", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 780 });
  await login(page, administratorCredentials);
  await page.goto("/backoffice/activities/");
  await expectConsistentPage(page);
  await page.getByRole("button", { name: "Open management menu" }).click();
  await expect(page.getByRole("link", { name: "Services and prices" })).toBeVisible();
  await page.getByRole("link", { name: "Services and prices", exact: true }).click();
  await expect(page).toHaveURL("/backoffice/catalog/");
  await expectConsistentPage(page);
});

test("home carousel exposes the current action and keeps Portuguese controls", async ({ page }) => {
  await page.context().addCookies([{ name: "django_language", value: "pt", url: "http://127.0.0.1:8765" }]);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto("/");
  const hero = page.locator(".slider-container").first();
  const active = hero.locator(".slider-slide:not([inert])");
  await expect(active).toHaveCount(1);
  await expect(active).toHaveAttribute("data-index", "0");
  await hero.getByRole("button", { name: "Ir para o slide 2", exact: true }).click();
  await expect(active).toHaveAttribute("data-index", "1");
  await expect(hero.getByRole("link")).toHaveCount(3);
  for (const link of await hero.getByRole("link").all()) await expect(link).toBeInViewport();

  await page.setViewportSize({ width: 844, height: 390 });
  const carousels = page.locator(".slider-container");
  for (let index = 0; index < await carousels.count(); index++) {
    const carousel = carousels.nth(index);
    const indicators = carousel.locator(".slider-indicator");
    for (let slideIndex = 0; slideIndex < await indicators.count(); slideIndex++) {
      await indicators.nth(slideIndex).click();
      const slide = carousel.locator(".slider-slide:not([inert])");
      await expect(slide).toHaveAttribute("data-index", String(slideIndex));
      await expect(slide.locator("h1, h2")).toHaveCount(1);
      if (index === 0) expect(await slide.locator("a").count()).toBeGreaterThanOrEqual(2);
      const layout = await slide.evaluate((element) => {
        const bounds = element.getBoundingClientRect();
        const indicators = element.parentElement.querySelector(".slider-indicators").getBoundingClientRect();
        const items = [...element.querySelectorAll("h1, h2, p, a")];
        return items.map((item) => {
          const box = item.getBoundingClientRect();
          return {
            inside: box.top >= bounds.top && box.bottom <= bounds.bottom && box.left >= bounds.left && box.right <= bounds.right,
            clear: box.bottom <= indicators.top || box.top >= indicators.bottom || box.right <= indicators.left || box.left >= indicators.right,
          };
        });
      });
      expect(layout.length, `carousel ${index}, slide ${slideIndex}`).toBeGreaterThan(0);
      expect(layout, `carousel ${index}, slide ${slideIndex}`).toEqual(layout.map(() => ({ inside: true, clear: true })));
    }
  }
});

test("home carousel text remains legible in both themes", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme });
    await page.goto("/");
    await expect(page.locator("html")).toHaveAttribute("data-theme-resolved", colorScheme);
    const carousels = page.locator(".slider-container");
    expect(await carousels.count()).toBeGreaterThan(0);

    for (let carouselIndex = 0; carouselIndex < await carousels.count(); carouselIndex++) {
      const carousel = carousels.nth(carouselIndex);
      const indicators = carousel.locator(".slider-indicator");
      const slideCount = await indicators.count();
      expect(slideCount).toBeGreaterThan(1);
      for (let slideIndex = 0; slideIndex < slideCount; slideIndex++) {
        await indicators.nth(slideIndex).click();
        const slide = carousel.locator(".slider-slide:not([inert])");
        await expect(slide).toHaveAttribute("data-index", String(slideIndex));
        const contrast = await slide.evaluate((slideElement) => {
          const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
          const luminance = () => {
            const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map((byte) => {
              const value = byte / 255;
              return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
            });
            return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
          };
          const walker = document.createTreeWalker(slideElement, NodeFilter.SHOW_TEXT);
          const textElements = [];
          while (walker.nextNode()) {
            const node = walker.currentNode;
            const element = node.parentElement;
            if (node.textContent.trim() && element.closest("h1, h2, p") && !element.closest('[aria-hidden="true"]')) {
              textElements.push(element);
            }
          }
          return textElements.flatMap((element) => {
            const style = getComputedStyle(element);
            // Clipped gradients paint the text with their stops, not with the transparent color.
            const foregrounds = style.backgroundClip === "text"
              ? style.backgroundImage.match(/(?:rgba?|oklch|oklab|color)\([^)]*\)|#[\da-f]{3,8}/gi) || []
              : [style.color];
            if (!foregrounds.length) return [0];
            const layers = [];
            for (let node = element; node; node = node.parentElement) {
              layers.unshift(getComputedStyle(node).backgroundColor);
              if (node === slideElement) break;
            }
            return foregrounds.flatMap((foreground) => ["black", "white"].map((underlay) => {
              // Bound the unknown photo with black and white under the actual CSS panel.
              ctx.clearRect(0, 0, 1, 1);
              for (const color of [underlay, ...layers]) {
                ctx.fillStyle = color;
                ctx.fillRect(0, 0, 1, 1);
              }
              const background = luminance();
              ctx.fillStyle = foreground;
              ctx.fillRect(0, 0, 1, 1);
              const text = luminance();
              return (Math.max(text, background) + 0.05) / (Math.min(text, background) + 0.05);
            }));
          });
        });
        expect(contrast.length, `missing text: ${colorScheme}, carousel ${carouselIndex}, slide ${slideIndex}`).toBeGreaterThan(0);
        expect(Math.min(...contrast), `${colorScheme}, carousel ${carouselIndex}, slide ${slideIndex}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  }
});

test("weekly schedules keep Portuguese weekdays usable and preserve selections", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.context().addCookies([{ name: "django_language", value: "pt", url: "http://127.0.0.1:8765" }]);
  await page.goto("/backoffice/activities/schedules/create/");

  const portugueseLabels = [
    "Serviço", "Título", "Data de início", "Data de fim", "Hora de início", "Hora de fim",
    "Capacidade do horário", "Ignorar dias de encerramento",
    "Notas", "Ativo",
  ];
  for (const label of portugueseLabels) {
    await expect(page.getByLabel(label, { exact: true })).toBeVisible();
  }
  await expect(page.locator('select[name="catalog_type"] option').first()).toHaveText(
    "Selecione um serviço",
  );
  const levels = page.getByRole("group", { name: "Níveis elegíveis", exact: true });
  const trainers = page.getByRole("group", { name: "Treinadores", exact: true });
  await expect(levels).toBeVisible();
  await expect(trainers).toBeVisible();
  await expect(levels.getByRole("checkbox")).toHaveCount(0);
  const weekdays = page.locator('input[name="weekdays"]');
  const labels = page.locator('label').filter({ has: weekdays });
  await expect(weekdays).toHaveCount(7);
  await expect(labels).toHaveText([
    "Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo",
  ]);

  for (const [width, height] of [[1280, 900], [390, 844]]) {
    await page.setViewportSize({ width, height });
    const layout = await labels.evaluateAll((elements) => {
      const boxes = elements.map((element) => element.getBoundingClientRect());
      const neighbors = [...document.querySelectorAll('input[name="starts_at_time"], input[name="ends_at_time"]')]
        .map((element) => element.getBoundingClientRect());
      const separate = (a, b) =>
        a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
      return boxes.every((box, index) => box.width >= 44 && box.height >= 44 &&
        boxes.slice(index + 1).every((other) => separate(box, other)) &&
        neighbors.every((other) => separate(box, other)));
    });
    expect(layout, `weekday targets overlap at ${width}px`).toBe(true);
    const noOverflow = await page.evaluate(
      () => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1,
    );
    expect(noOverflow).toBe(true);
  }

  await weekdays.nth(0).check();
  await weekdays.nth(2).focus();
  await page.keyboard.press("Space");
  await weekdays.nth(6).check();
  await expect(weekdays.nth(2)).toBeChecked();
  await page.locator('select[name="catalog_type"]').selectOption({ label: "ATL E2E" });
  const atlLevels = levels.getByRole("group", { name: "ATL E2E", exact: true });
  await expect(atlLevels).toBeVisible();
  const level = atlLevels.getByRole("checkbox").first();
  await level.check();
  await page.locator('input[name="title"]').fill("Horário E2E");
  await page.locator('input[name="starts_on"]').fill("2027-01-11");
  await page.locator('input[name="ends_on"]').fill("2027-01-10");
  await page.locator('input[name="starts_at_time"]').fill("09:00");
  await page.locator('input[name="ends_at_time"]').fill("10:00");
  await page.locator('input[name="capacity_override"]').fill("5");
  await page.getByRole("button", { name: "Guardar horário" }).click();
  await expect(page.locator('.ui-error').first()).toBeVisible();
  for (const index of [0, 2, 6]) await expect(weekdays.nth(index)).toBeChecked();
  await expect(level).toBeChecked();
  await page.locator('input[name="ends_on"]').fill("2027-01-17");
  await page.getByRole("button", { name: "Guardar horário" }).click();
  await expect(page).toHaveURL("/backoffice/activities/schedules/");
  await page.locator("article", { hasText: "Horário E2E" }).getByRole("link", { name: /Editar|Edit/ }).click();
  for (const index of [0, 2, 6]) await expect(weekdays.nth(index)).toBeChecked();
  await expect(level).toBeChecked();
  await expect(page.locator('input[name="starts_on"]')).toHaveValue("2027-01-11");
  await expect(page.locator('input[name="ends_on"]')).toHaveValue("2027-01-17");
  await expect(page.locator('input[name="starts_at_time"]')).toHaveValue(/^09:00(?::00)?$/);
  await expect(page.locator('input[name="ends_at_time"]')).toHaveValue(/^10:00(?::00)?$/);
  await weekdays.nth(2).uncheck();
  await weekdays.nth(4).check();
  await page.getByRole("button", { name: "Guardar horário" }).click();
  await page.locator("article", { hasText: "Horário E2E" }).getByRole("link", { name: /Editar|Edit/ }).click();
  for (const index of [0, 4, 6]) await expect(weekdays.nth(index)).toBeChecked();
  await expect(weekdays.nth(2)).not.toBeChecked();
});

test("hotel accommodation cards fit narrow screens in both languages and themes", async ({ page, baseURL }) => {
  for (const language of ["en", "pt"]) {
    await page.context().addCookies([{ name: "django_language", value: language, url: baseURL }]);
    for (const colorScheme of ["dark", "light"]) {
      await page.emulateMedia({ colorScheme });
      for (const width of [320, 388, 768, 1024]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto("/hotel/");
        const cards = page.locator("[data-hotel-options] article.ui-card");
        await expect(cards.first()).toBeVisible();
        // Exercise both the real family label and unusually long names without changing the database.
        await page.evaluate((lang) => {
          const grid = document.querySelector("[data-hotel-options]");
          while (grid.children.length < 3) grid.append(grid.children[0].cloneNode(true));
          const names = lang === "en"
            ? ["Indoor kennel", "Family accommodation", "ExceptionallyLongAccommodationNameWithoutSpaces"]
            : ["Canil interior", "Estadia familiar", "AlojamentoExcecionalmenteCompridoSemEspacos"];
          [...grid.children].slice(0, 3).forEach((card, index) => {
            card.querySelector("h3").textContent = names[index];
            card.querySelector("a.ui-btn").textContent = `${lang === "en" ? "Choose" : "Escolher"} ${names[index]}`;
          });
        }, language);
        const layout = await page.evaluate(() => ({
          viewport: document.documentElement.clientWidth,
          page: document.documentElement.scrollWidth,
          cards: [...document.querySelectorAll("[data-hotel-options] article.ui-card")].map((card) => ({
            left: card.getBoundingClientRect().left,
            right: card.getBoundingClientRect().right,
            textFits: [...card.querySelectorAll("h3, a.ui-btn")].every((el) => el.scrollWidth <= el.clientWidth + 1),
            cardFits: card.scrollWidth <= card.clientWidth + 1,
          })),
        }));
        expect(layout.page, `${language}, ${colorScheme}, ${width}px`).toBeLessThanOrEqual(layout.viewport);
        for (const card of layout.cards) {
          expect(card.left).toBeGreaterThanOrEqual(0);
          expect(card.right).toBeLessThanOrEqual(layout.viewport);
          expect(card.textFits).toBe(true);
          expect(card.cardFits).toBe(true);
        }
      }
    }
  }
});

test("home hero adapts to long content and enlarged text", async ({ page, baseURL }) => {
  await page.context().addCookies([{ name: "django_language", value: "en", url: baseURL }]);
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const width of [320, 390, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    const hero = page.locator(".slider-container").first();
    await hero.locator(".slider-indicator").nth(1).click();
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
    for (const scale of [100, 125, 200]) {
      const layout = await page.evaluate((percent) => {
        document.documentElement.style.fontSize = `${percent}%`;
        const hero = document.querySelector('.slider-container');
        const slide = hero.querySelector('.slider-slide:not([inert])');
        slide.querySelector('.slider-text-panel p:last-child').textContent = 'A longer description from the website editor, with enough detail to wrap over several lines and stay readable on every screen. '.repeat(3);
        const bounds = slide.getBoundingClientRect();
        const controls = [...hero.querySelectorAll('.slider-arrow, .slider-indicators')].map(e => e.getBoundingClientRect());
        const items = [...slide.querySelectorAll('h2, p, a, img')];
        return {
          pageWidth: document.documentElement.scrollWidth,
          viewport: document.documentElement.clientWidth,
          itemsInside: items.every(e => { const r = e.getBoundingClientRect(); return r.left >= bounds.left - 1 && r.right <= bounds.right + 1 && r.top >= bounds.top - 1 && r.bottom <= bounds.bottom + 1; }),
          controlsInside: controls.every(r => r.left >= -1 && r.right <= innerWidth + 1 && r.bottom <= bounds.bottom + 1),
          controlsClear: controls.every((a, i) => controls.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)),
          contentClear: items.every(e => { const a = e.getBoundingClientRect(); return controls.every(b => a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top); }),
        };
      }, scale);
      expect(layout, `width ${width}, text ${scale}%`).toEqual({ pageWidth: width, viewport: width, itemsInside: true, controlsInside: true, controlsClear: true, contentClear: true });
    }
  }
});

test("checkout errors receive focus and stay associated with their fields", async ({ page, browser, baseURL }) => {
  await login(page, customerCredentials);
  for (const language of ["pt", "en"]) {
    await page.context().addCookies([{ name: "django_language", value: language, url: baseURL }]);
    for (const [width, theme] of [[390, "dark"], [1440, "light"]]) {
      await page.setViewportSize({ width, height: 796 });
      await page.emulateMedia({ colorScheme: theme });
      await page.goto("/activities/offers/1/purchase/");
      const pet = page.locator("#id_pet");
      await pet.selectOption({ index: 1 });
      const code = page.locator("#id_promotion_code");
      await code.fill("INVALIDO");
      await page.locator('button[name="action"][value="review_purchase"]').click();
      const summary = page.locator("[data-error-focus]");
      await expect(summary).toBeFocused();
      await expect(summary).toBeInViewport();
      await expect(code).toHaveAttribute("aria-invalid", "true");
      const errorId = await code.getAttribute("aria-describedby");
      await expect(page.locator(`#${errorId}`)).toHaveCount(1);
      expect(await summary.evaluate((el) => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(80);
      await summary.locator('a[href="#id_promotion_code"]').click();
      await expect(code).toBeFocused();
    }
  }
  const context = await browser.newContext({ javaScriptEnabled: false, storageState: await page.context().storageState(), viewport: { width: 390, height: 796 } });
  const noJs = await context.newPage();
  await noJs.goto(`${baseURL}/activities/offers/1/purchase/`);
  await noJs.locator("#id_pet").selectOption({ index: 1 });
  await noJs.locator("#id_promotion_code").fill("INVALIDO");
  await noJs.locator('button[name="action"][value="review_purchase"]').click();
  await expect(noJs.locator('[data-error-focus] a[href="#id_promotion_code"]')).toBeVisible();
  await context.close();
});

test("conflicting catalog edits focus the error summary", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.setViewportSize({ width: 390, height: 796 });
  await page.goto("/backoffice/catalog/types/7/offers/3/edit/");
  const form = page.locator('form[enctype="multipart/form-data"]');
  await form.locator('input[name="edit_confirmation"]').evaluate(el => { el.value = "invalid"; });
  const conflictResponse = page.waitForResponse(response => response.status() === 409);
  await form.locator('button[type="submit"]').click();
  await conflictResponse;
  page.browserErrors = page.browserErrors.filter(message => !message.includes("status of 409 (Conflict)"));
  const summary = page.locator('[data-error-focus]');
  await expect(summary).toBeFocused();
  await expect(summary).toBeInViewport();
  await expect(summary).toContainText(/latest|atual/i);
  expect(await summary.evaluate((el) => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(80);
});

test("hotel payment review errors are focused and remain available", async ({ page }) => {
  await login(page, { username: "e2e-payment-customer", password: "test-password-123" });
  await page.setViewportSize({ width: 390, height: 796 });
  await page.goto("/hotel/bookings/");
  const bookingPaths = await page.locator('main a[href^="/hotel/bookings/"]').evaluateAll(
    links => links.map(link => link.getAttribute("href")).filter(href => /^\/hotel\/bookings\/\d+\/$/.test(href)),
  );
  expect(bookingPaths).toHaveLength(1);
  const bookingPath = bookingPaths[0];
  const retryPath = `${bookingPath}retry/`;
  await page.goto(retryPath);
  const form = page.locator('form').filter({ has: page.locator('input[name="payment_review_revision"]') });
  if (await form.count() === 0) {
    // Submit an expired revision without creating or contacting a payment provider.
    const csrf = (await page.context().cookies()).find(c => c.name === 'csrftoken').value;
    await Promise.all([
      page.waitForNavigation(),
      page.evaluate(({ token, retryPath }) => {
        const form = document.createElement('form');
        form.method = 'post';
        form.action = retryPath;
        for (const [name, value] of [['csrfmiddlewaretoken', token], ['payment_review_revision', 'invalid']]) {
          const input = document.createElement('input');
          input.name = name;
          input.value = value;
          form.append(input);
        }
        document.body.append(form);
        form.submit();
      }, { token: csrf, retryPath }),
    ]);
  } else {
    await form.locator('input[name="payment_review_revision"]').evaluate(el => { el.value = 'invalid'; });
    await form.locator('button[type="submit"]').click();
  }
  const error = page.locator('[data-error-message]');
  await expect(error).toBeFocused();
  await expect(error).toBeInViewport();
  await page.waitForTimeout(5200);
  await expect(error).toBeVisible();
});

test("changed activity price is announced before the revised purchase details", async ({ page, browser }) => {
  await login(page, customerCredentials);
  await page.setViewportSize({ width: 390, height: 796 });
  await page.goto('/activities/offers/1/purchase/');
  await page.locator('#id_pet').selectOption({ index: 1 });
  await page.locator('button[name="action"][value="review_purchase"]').click();
  await expect(page.getByText('Review your purchase', { exact: true })).toBeVisible();
  const adminContext = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const admin = await adminContext.newPage();
  await login(admin, administratorCredentials);
  await admin.goto('/backoffice/catalog/types/7/offers/3/edit/');
  await admin.locator('#id_unit_price_eur').fill('54.90');
  await admin.locator('form[enctype="multipart/form-data"] button[type="submit"]').click();
  await expect(admin.locator('[data-error-focus]')).toHaveCount(0);
  await adminContext.close();
  await page.locator('input[name="terms_accepted"]').check();
  await page.locator('button[name="action"][value="purchase"]').click();
  const summary = page.locator('[data-error-focus]');
  await expect(summary).toBeFocused();
  await expect(summary).toBeInViewport();
  await expect(summary).toContainText('The price or terms changed.');
  await expect(summary).not.toContainText('Please correct the following errors');
  await expect(page.locator('dl').first()).toContainText('54.90');
});

test("corrupt hotel images receive a useful translated upload error", async ({ page }) => {
  await login(page, administratorCredentials);
  await page.context().addCookies([{ name: 'django_language', value: 'pt', url: new URL(page.url()).origin }]);
  await page.goto('/hotel/bookings/1/');
  const corruptPng = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/rYkAAAAASUVORK5CYII=', 'base64');
  const uploadResponse = page.waitForResponse(response => response.url().includes('/media/upload-chunk/') && response.request().method() === 'POST');
  await page.locator('[data-media-input]').first().setInputFiles({ name: 'danificado.png', mimeType: 'image/png', buffer: corruptPng });
  expect((await uploadResponse).status()).toBe(400);
  page.browserErrors = page.browserErrors.filter(message => !message.includes('status of 400 (Bad Request)'));
  await expect(page.locator('[data-media-progress]').first()).toContainText('O ficheiro é inválido ou está danificado. Escolha outro ficheiro.');
});
