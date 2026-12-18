const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { expect, test } = require("@playwright/test");

test.use({ viewport: { width: 320, height: 800 } });

async function signIn(page, username, password) {
  await page.goto("/accounts/login/");
  await page.getByLabel("Username").fill(username);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
}

test("stay video upload creates a keyboard-operated preview without eager requests", async ({ page }) => {
  await signIn(page, "e2e-admin", "e2e-admin-password");
  await page.goto("/hotel/bookings/1/");

  const gallery = page.locator("[data-stay-media][data-can-edit='true']").first();
  const uploadPath = await gallery.getAttribute("data-upload-url");
  const mediaPath = uploadPath.replace("upload-chunk/", "999999/");
  const filename = "stay-video.mp4";
  let previewRequests = 0;
  await page.route(`**${uploadPath}`, (route) => route.fulfill({
    json: {
      completed: true,
      filename,
      content_type: "video/mp4",
      url: mediaPath,
      delete_url: `${mediaPath}delete/`,
    },
  }));
  await page.route(`**${mediaPath}`, (route) => {
    previewRequests += 1;
    return route.fulfill({ status: 204 });
  });
  await gallery.locator("input[type='file']").setInputFiles({
    name: filename,
    mimeType: "video/mp4",
    buffer: Buffer.from("upload response is mocked"),
  });

  const opener = gallery.getByRole("button", { name: `Open video: ${filename}` });
  await expect(opener).toBeVisible();
  await expect(gallery.getByRole("button", { name: `Delete media: ${filename}` })).toBeVisible();
  await expect(gallery.locator("video")).toHaveCount(0);
  await expect(gallery.locator("[data-media-progress]")).toBeEmpty();
  await expect(gallery.locator("[data-media-status]")).toHaveText("Added to the stay gallery.");
  expect(previewRequests).toBe(0);

  await opener.press("Enter");
  const dialog = page.getByRole("dialog", { name: filename });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Close media viewer" })).toBeFocused();
  const preview = dialog.locator("video");
  await expect(preview).toHaveAttribute("controls", "");
  await expect(preview).toHaveAttribute("playsinline", "");
  const download = dialog.getByRole("link", { name: "Download video" });
  await expect(download).toHaveAttribute("href", mediaPath);
  await expect(download).toHaveAttribute("download", filename);
  await expect.poll(() => previewRequests).toBeGreaterThan(0);

  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.locator("#media-viewer video")).toHaveCount(0);
  await expect(opener).toBeFocused();

  await page.route(`**${mediaPath}delete/`, (route) => route.fulfill({ json: { ok: true } }));
  page.once("dialog", dialog => dialog.accept());
  await gallery.getByRole("button", { name: `Delete media: ${filename}` }).click();
  await expect(opener).toHaveCount(0);
  await expect(gallery.locator("[data-media-progress]")).toBeEmpty();
  await expect(gallery.locator("[data-media-status]")).toHaveText("Removed from the stay gallery.");
  if (!(await gallery.locator("figure").count())) {
    await expect(gallery.locator("[data-media-empty]")).toBeVisible();
  }
});

test("hotel staff publish and remove a private stay photo from the arrivals card", async ({ page, browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== "1", "Requires the isolated daily hotel arrivals fixture");

  const filename = "tico-stay-photo.webp";
  const photo = readFileSync(join(__dirname, "../../assets/images/testimonials/border-collie.webp"));
  const photoLabel = `Open image: ${filename}`;
  await signIn(page, "e2e-admin", "e2e-admin-password");
  await page.goto("/backoffice/dashboard/?view=all&q=Baga");
  const baga = page.getByRole("row").filter({ has: page.getByRole("link", { name: "Baga", exact: true }) });
  const fallback = baga.getByRole("cell").filter({ has: page.getByRole("link", { name: "Baga", exact: true }) });
  await expect(fallback.locator("span[aria-hidden=true] svg")).toBeVisible();
  await expect(fallback.locator("img")).toHaveCount(0);

  await page.goto("/backoffice/dashboard/?view=arrivals");
  const card = page.getByRole("listitem").filter({ has: page.getByRole("link", { name: "Tico", exact: true }) });
  const avatar = card.locator("img");
  await avatar.scrollIntoViewIfNeeded();
  expect(await avatar.evaluate(async (image) => {
    await image.decode();
    return image.naturalWidth;
  })).toBeGreaterThan(0);
  await card.getByRole("link", { name: "Photos", exact: true }).click();
  const bookingURL = new URL(page.url());
  expect(bookingURL.hash).toMatch(/^#stay-\d+-media$/);
  const gallery = page.getByRole("region", { name: "Photos and videos of Tico" });
  await expect(gallery).toHaveAttribute("id", bookingURL.hash.slice(1));
  await expect(gallery).toContainText("Published files are visible to Miguel Exemplo");
  await gallery.getByLabel("Add photos or videos", { exact: false }).setInputFiles({
    name: filename,
    mimeType: "image/webp",
    buffer: photo,
  });
  await expect(gallery.getByRole("status")).toHaveText("Added to the stay gallery.");
  const mediaURL = await gallery.getByRole("button", { name: photoLabel }).getAttribute("data-media-src");
  expect(mediaURL).toBeTruthy();

  const ownerContext = await browser.newContext({ baseURL, locale: "en" });
  const anotherTutorContext = await browser.newContext({ baseURL, locale: "en" });
  try {
    const owner = await ownerContext.newPage();
    await signIn(owner, "demo-miguel", "demo-tutor-password");
    await owner.goto("/hotel/bookings/");
    const galleryLink = owner.getByRole("link", { name: "Photos for Tico", exact: true });
    await galleryLink.click();
    expect(new URL(owner.url()).hash).toBe(bookingURL.hash);
    const ownerGallery = owner.getByRole("region", { name: "Photos and videos of Tico" });
    await ownerGallery.getByRole("button", { name: photoLabel }).click();
    const preview = owner.getByRole("dialog", { name: filename }).locator("img");
    await expect(preview).toBeVisible();
    await expect.poll(() => preview.evaluate((image) => image.naturalWidth)).toBeGreaterThan(0);
    await expect(ownerGallery.locator("input[type=file]")).toHaveCount(0);
    const downloaded = await owner.request.get(mediaURL);
    expect(downloaded.ok()).toBe(true);
    expect(await downloaded.body()).toEqual(photo);

    const anotherTutor = await anotherTutorContext.newPage();
    await signIn(anotherTutor, "demo-tiago", "demo-tutor-password");
    await anotherTutor.goto("/hotel/bookings/");
    await expect(anotherTutor.getByRole("link", { name: "Photos for Tico" })).toHaveCount(0);
    expect((await anotherTutor.request.get(bookingURL.pathname)).status()).toBe(404);
    expect((await anotherTutor.request.get(mediaURL)).status()).toBe(404);

    page.once("dialog", (dialog) => dialog.accept());
    await gallery.getByRole("button", { name: `Delete media: ${filename}` }).click();
    await expect(gallery.getByRole("status")).toHaveText("Removed from the stay gallery.");
    await expect(gallery.getByText("No media yet.")).toBeVisible();
    expect((await owner.request.get(mediaURL)).status()).toBe(404);
    await owner.goto("/hotel/bookings/");
    await expect(galleryLink).toHaveCount(0);
  } finally {
    await Promise.all([ownerContext.close(), anotherTutorContext.close()]);
  }
});
