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
  if (patterned) {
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
  await expect(catalogBadges).toHaveCount(2);

  const badgeLayout = await catalogBadges.evaluateAll((badges) => {
    const rectangles = badges.map((badge) => badge.getBoundingClientRect());
    const countBadge = badges.at(-1);
    const countBadgeStyle = getComputedStyle(countBadge);
    const countBadgeLineHeight = Number.parseFloat(countBadgeStyle.lineHeight);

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
      countBadgeUsesOneLine: countBadge.getBoundingClientRect().height <= countBadgeLineHeight + 10,
    };
  });

  expect(badgeLayout).toEqual({
    badgesDoNotOverlap: true,
    badgesKeepNaturalWidth: true,
    countBadgeUsesOneLine: true,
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

  await page.getByRole("link", { name: "Subscribe" }).click();
  await expect(page).toHaveURL(/\/accounts\/login\/\?next=/);
  await page.getByLabel("Username").fill(customerCredentials.username);
  await page.getByLabel("Password").fill(customerCredentials.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/activities\/offers\/\d+\/purchase\/$/);
  await expect(page.getByRole("heading", { name: "Treino duas vezes por semana" })).toBeVisible();
});

test("public navigation survives resize, reload, history and delayed JavaScript", async ({
  browser,
  page,
}) => {
  const publicNavigation = page.locator("#public-navigation-menu");
  const hotelLink = publicNavigation.getByRole("link", { name: "Hotel" });

  for (const width of [1440, 768, 390, 2048, 767, 1024]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/pricing/");

    if (width >= 768) {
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

test("appearance switcher supports light, dark and automatic themes", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/pricing/");
  await expectConsistentPage(page, { patterned: false });

  const root = page.locator("html");
  const themePicker = page.locator("[data-theme-picker]");
  await expect(root).toHaveAttribute("data-theme-preference", "auto");
  await expect(root).toHaveAttribute("data-theme-resolved", "dark");

  const darkPalette = await page.evaluate(() => {
    const bodyStyle = getComputedStyle(document.body);
    const cardStyle = getComputedStyle(document.querySelector(".ui-card"));
    const headingStyle = getComputedStyle(document.querySelector("h1"));
    return {
      bodyBackground: bodyStyle.backgroundColor,
      cardBackground: cardStyle.backgroundColor,
      headingColor: headingStyle.color,
      colorScheme: document.documentElement.style.colorScheme,
    };
  });
  expect(darkPalette).toEqual({
    bodyBackground: "rgb(17, 21, 29)",
    cardBackground: "rgb(28, 34, 45)",
    headingColor: "rgb(248, 250, 252)",
    colorScheme: "dark",
  });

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

test("customer can read and open dashboard records with a pointer or keyboard", async ({ page }) => {
  await login(page, customerCredentials);
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const colorScheme of ["dark", "light"]) {
    await page.emulateMedia({ colorScheme });
    await page.goto("/accounts/");
    await expect(page.locator("html")).toHaveAttribute("data-theme-resolved", colorScheme);
    await page.keyboard.press("Tab");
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
        await page.keyboard.press("Shift+Tab");
        await page.keyboard.press("Tab");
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
  await page.getByLabel("Gender").selectOption("F");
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
  await page.getByRole("button", { name: /Continue to Services/ }).click();
  await expect(page).toHaveURL("/hotel/book-now/services/");
  await expect(page.getByText("1 day", { exact: true })).toBeVisible();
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
  await page.setViewportSize({ width: 1280, height: 900 });
  await expectCatalogBadgesToRemainLegible(portugueseDaycareCard);
  await page.setViewportSize({ width: 390, height: 844 });
  await expectCatalogBadgesToRemainLegible(portugueseDaycareCard);

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByRole("button", { name: "Ver em inglês" }).click();
  const daycareCard = page.locator("article", { hasText: "E2E daycare" });
  await daycareCard.getByRole("link", { name: "Manage structure" }).click();
  await expectConsistentPage(page);
  await expect(page.getByRole("heading", { name: "Levels, prices and plans" })).toBeVisible();
  await expect(page.getByText("A level defines operational rules", { exact: false })).toBeVisible();

  const levelItems = page.locator("[data-level-order-item]");
  await expect(levelItems).toHaveCount(2);
  await levelItems.first().getByRole("button", { name: "Reorder Normal" }).press("ArrowDown");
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

  await page.getByRole("link", { name: "Optional services" }).click();
  await expectConsistentPage(page);
  await expect(
    page.getByRole("heading", { name: "Optional services", exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel("Service destination")).toHaveValue(/type:\d+/);
  await page.getByLabel("Select Bath and grooming").check();
  await page.getByRole("button", { name: "Add" }).click();
  await expect(page.getByRole("status")).toHaveText("You have unsaved changes.");
  await page.getByRole("button", { name: "Save optional services" }).click();

  await expect(page.getByText("Optional services updated.")).toBeVisible();
  await expect(page.getByText("Bath and grooming", { exact: true })).toBeVisible();
  await expect(page.getByText("Customers may add these services", { exact: false })).toBeVisible();
});

test("administrator can search large promotion audiences without loading them into the form", async ({
  page,
}) => {
  await login(page, administratorCredentials);
  await page.goto("/backoffice/promotions/create/");
  await expectConsistentPage(page);

  await page.getByLabel("Specific customers").fill("Joana");
  const customerResult = page.getByRole("option").filter({ hasText: "Joana Silva" });
  await expect(customerResult).toBeVisible();
  await customerResult.click();
  const customerPicker = page.locator("[data-async-multi-select]").filter({
    has: page.getByLabel("Specific customers"),
  });
  await expect(
    customerPicker.locator("[data-async-selected-item]", { hasText: "Joana Silva" }),
  ).toBeVisible();

  await page.getByLabel("Eligible breeds").fill("Mixed");
  const breedResult = page.getByRole("option").filter({ hasText: "Mixed" });
  await expect(breedResult).toBeVisible();
  await breedResult.click();
  const breedPicker = page.locator("[data-async-multi-select]").filter({
    has: page.getByLabel("Eligible breeds"),
  });
  await expect(
    breedPicker.locator("[data-async-selected-item]", { hasText: "Mixed" }),
  ).toBeVisible();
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
  await expect(page.getByRole("heading", { name: "Website content", exact: true })).toBeVisible();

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
  await page.getByLabel("VAT number").fill("245716350");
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

  await page.locator('select[name="doc_type"]').selectOption("privacy");
  await page.locator('input[name="effective_date"]').fill("2026-09-02");
  await page.locator('input[name="name_pt"]').fill("Privacidade E2E");
  await page.locator('input[name="name_en"]').fill("E2E Privacy");
  await page.locator('textarea[name="heading_pt"]').fill("Como protegemos os seus dados.");
  await page.locator('textarea[name="heading_en"]').fill("How we protect your data.");

  await page.getByRole("button", { name: "Add Section" }).click();
  const section = page.locator("[data-legal-section]");
  await expect(section).toHaveCount(1);
  await section.locator('input[name$="-title_pt"]').fill("Dados pessoais");
  await section.locator('input[name$="-title_en"]').fill("Personal data");
  await section.getByRole("button", { name: "Add Clause" }).click();
  await section.locator('textarea[name$="-text_pt"]').fill("Recolhemos apenas os dados necessários.");
  await section.locator('textarea[name$="-text_en"]').fill("We only collect necessary data.");
  await page.getByRole("button", { name: "Save Document" }).click();

  await expect(page).toHaveURL("/backoffice/legal-documents/");
  await expect(page.getByText("E2E Privacy", { exact: false })).toBeVisible();
});

test("management UI remains usable on a phone viewport", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page, administratorCredentials);
  await page.goto("/backoffice/activities/");
  await expectConsistentPage(page);
  await page.getByRole("button", { name: "Open management menu" }).click();
  await expect(page.getByRole("link", { name: "Catalog" })).toBeVisible();
  await page.getByRole("link", { name: "Catalog" }).click();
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
  await expect(hero.getByRole("link")).toHaveCount(1);
  await expect(hero.getByRole("link")).toBeInViewport();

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
      if (index === 0) await expect(slide.locator("a")).toHaveCount(1);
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
            for (let node = element; node && node !== slideElement; node = node.parentElement) {
              layers.unshift(getComputedStyle(node).backgroundColor);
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
    "Capacidade do horário", "Níveis elegíveis", "Treinadores", "Ignorar dias de encerramento",
    "Notas", "Ativo",
  ];
  for (const label of portugueseLabels) {
    await expect(page.getByLabel(label, { exact: true })).toBeVisible();
  }
  await expect(page.locator('select[name="catalog_type"] option').first()).toHaveText(
    "Selecione um serviço",
  );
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
  await page.locator('input[name="title"]').fill("Horário E2E");
  await page.locator('input[name="starts_on"]').fill("2027-01-11");
  await page.locator('input[name="ends_on"]').fill("2027-01-10");
  await page.locator('input[name="starts_at_time"]').fill("09:00");
  await page.locator('input[name="ends_at_time"]').fill("10:00");
  await page.locator('input[name="capacity_override"]').fill("5");
  await page.getByRole("button", { name: "Guardar horário" }).click();
  await expect(page.locator('.ui-error').first()).toBeVisible();
  for (const index of [0, 2, 6]) await expect(weekdays.nth(index)).toBeChecked();
  await page.locator('input[name="ends_on"]').fill("2027-01-17");
  await page.getByRole("button", { name: "Guardar horário" }).click();
  await expect(page).toHaveURL("/backoffice/activities/schedules/");
  await page.locator("article", { hasText: "Horário E2E" }).getByRole("link", { name: /Editar|Edit/ }).click();
  for (const index of [0, 2, 6]) await expect(weekdays.nth(index)).toBeChecked();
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
