(() => {
  "use strict";

  const baseField = document.querySelector("#server");
  const serverStatus = document.querySelector("#server-status");
  const routes = [...document.querySelectorAll("a[data-route]")];
  const checks = [...document.querySelectorAll("[data-check]")];
  const baseKey = "olhocao.guia.servidor";
  const checkKey = "olhocao.guia.verificacao";

  const demoDetails = document.querySelector("#testar details");
  function openDemoFromHash() {
    if (location.hash === "#testar" && demoDetails) demoDetails.open = true;
  }
  openDemoFromHash();
  window.addEventListener("hashchange", openDemoFromHash);
  document.querySelectorAll('a[href="#testar"]').forEach((link) => {
    link.addEventListener("click", () => { if (demoDetails) demoDetails.open = true; });
  });

  function read(key) {
    try { return localStorage.getItem(key); } catch { return null; }
  }

  function store(key, value) {
    try { localStorage.setItem(key, value); } catch { /* The guide also works without storage. */ }
  }

  function updateLinks(value) {
    let base;
    try {
      base = new URL(value.trim());
      if (!["http:", "https:"].includes(base.protocol) ||
          base.username || base.password || base.search || base.hash) return false;
    } catch {
      return false;
    }
    if (!base.pathname.endsWith("/")) base.pathname += "/";
    for (const link of routes) link.href = new URL(link.dataset.route, base).href;
    baseField.value = base.href;
    return true;
  }

  updateLinks(read(baseKey) || baseField.value);

  function applyAddress() {
    const valid = updateLinks(baseField.value);
    baseField.setAttribute("aria-invalid", String(!valid));
    serverStatus.textContent = valid
      ? "Ligações atualizadas."
      : "Escreva um endereço HTTP ou HTTPS válido.";
    if (valid) store(baseKey, baseField.value);
  }

  document.querySelector("#apply-server").addEventListener("click", applyAddress);
  baseField.addEventListener("keydown", (event) => {
    if (event.key === "Enter") applyAddress();
  });

  let remembered = [];
  try {
    const values = JSON.parse(read(checkKey));
    if (Array.isArray(values)) remembered = values;
  } catch { /* Start with an unmarked list. */ }

  for (const check of checks) {
    check.checked = remembered.includes(check.dataset.check);
    check.addEventListener("change", () => {
      const completed = checks.filter((entry) => entry.checked).map((entry) => entry.dataset.check);
      store(checkKey, JSON.stringify(completed));
    });
  }
})();
