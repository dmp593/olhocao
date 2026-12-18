(() => {
  const map = document.querySelector("[data-contact-map]");
  const button = document.querySelector("[data-map-toggle]");
  if (!map || !button) return;

  let url;
  try {
    url = new URL(map.dataset.mapUrl);
  } catch {
    return;
  }
  if (url.protocol !== "https:" || !["google.com", "www.google.com", "maps.google.com"].includes(url.hostname)) return;

  button.hidden = false;
  button.addEventListener("click", () => {
    const opening = button.getAttribute("aria-expanded") !== "true";
    if (opening && !map.querySelector("iframe")) {
      const frame = document.createElement("iframe");
      frame.className = "block h-80 w-full border-0";
      frame.title = map.dataset.mapTitle;
      frame.loading = "lazy";
      frame.referrerPolicy = "no-referrer";
      frame.allowFullscreen = true;
      frame.src = url.href;
      map.append(frame);
    }
    map.hidden = !opening;
    button.setAttribute("aria-expanded", String(opening));
    button.textContent = opening ? map.dataset.hideLabel : map.dataset.showLabel;
  });
})();
