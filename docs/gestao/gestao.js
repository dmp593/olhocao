"use strict";

const iconPaths = {
  tag: '<path d="M20 13 13 20a2 2 0 0 1-3 0L3 13V4h9l8 6a2 2 0 0 1 0 3Z"/><circle cx="7.5" cy="8" r="1"/>',
  people: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2m20 0v-2a4 4 0 0 0-3-4m-3-12a4 4 0 0 1 0 8"/><circle cx="9" cy="7" r="4"/>',
  cal: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 10h18m-12 5h.01M14 15h.01"/>',
  payment: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18M7 15h4"/>',
  site: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18m-14-2.5h.01m3 0h.01M7 13h7m-7 3h10"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="10.7" cy="10.7" r="6.4"/><path d="m16 16 4 4"/>',
  right: '<path d="m9 6 6 6-6 6"/>',
  left: '<path d="m15 6-6 6 6 6"/>',
  edit: '<path d="m14 5 5 5M4 20l5-1 12-12a1.4 1.4 0 0 0 0-2l-2-2a1.4 1.4 0 0 0-2 0L5 15l-1 5Z"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  paw: '<path d="M12 11c-2.9 0-6 4-6 6.7 0 2.4 2.4 2.6 4 1.8 1.3-.6 2.7-.6 4 0 1.6.8 4 .6 4-1.8 0-2.7-3.1-6.7-6-6.7Z"/><ellipse cx="4.3" cy="10" rx="1.6" ry="2.2" transform="rotate(-27 4.3 10)"/><ellipse cx="9" cy="6" rx="1.6" ry="2.2" transform="rotate(-13 9 6)"/><ellipse cx="15" cy="6" rx="1.6" ry="2.2" transform="rotate(13 15 6)"/><ellipse cx="19.7" cy="10" rx="1.6" ry="2.2" transform="rotate(27 19.7 10)"/>',
};
const icon = (name) => `<svg class="icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${iconPaths[name]}</svg>`;
const navItems = {
  servicos: ["Serviços e preços", "tag"],
  clientes: ["Clientes e cães", "people"],
  agenda: ["Agenda", "cal"],
  descontos: ["Descontos", "tag"],
  pagamentos: ["Pagamentos", "payment"],
  conteudo: ["Site público", "site"],
};
const main = document.querySelector("main");
const nav = document.querySelector("nav");
const dialog = document.querySelector("dialog");
const toast = document.querySelector("#status");
const euros = new Intl.NumberFormat("pt-PT", { style: "currency", currency: "EUR", minimumFractionDigits: 2 });
const pretty = new Intl.DateTimeFormat("pt-PT", { dateStyle: "long", timeZone: "UTC" });
const shortDate = new Intl.DateTimeFormat("pt-PT", { day: "numeric", month: "long", timeZone: "UTC" });
const monthYear = new Intl.DateTimeFormat("pt-PT", { month: "long", year: "numeric", timeZone: "UTC" });
const uid = () => Math.random().toString(36).slice(2, 10);
const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
const normalize = (value) => String(value).normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase().trim();
const dayDate = (iso) => new Date(iso + "T12:00Z");
const shiftDate = (iso, amount) => {
  const date = dayDate(iso);
  date.setUTCDate(date.getUTCDate() + amount);
  return date.toISOString().slice(0, 10);
};
const diffDays = (from, to) => (dayDate(to) - dayDate(from)) / 86400000;
const mondayFor = (iso) => shiftDate(iso, -((dayDate(iso).getUTCDay() + 6) % 7));
const serviceById = (id) => model.services.find((item) => item.id === id);
const clientById = (id) => model.clients.find((item) => item.id === id);
const quantities = (amount, single, multiple = single + "s") => amount + " " + (amount === 1 ? single : multiple);
const currency = (amount) => euros.format(amount);
const pathForService = (id) => "#servicos/" + id;
const pathForClient = (id) => "#clientes/" + id;

let model = structuredClone(seed);
let view = { serviceSearch: "", status: "all", clientSearch: "", week: demoWeek, day: 0, language: "pt" };
let activeEditor = null;
let bookingDraft = null;
let scheduleDraft = null;
let siteDraft = structuredClone(model.site);
let siteReview = false;
let toastTimer;
let dialogAction;

function notify(message) {
  clearTimeout(toastTimer);
  toast.textContent = message;
  toast.classList.add("visible");
  toastTimer = setTimeout(() => {
    toast.classList.remove("visible");
    toast.textContent = "";
  }, 4600);
}

function button(label, options = {}) {
  const { href, style = "secondary", symbol, end, action, attrs = "", type = "button" } = options;
  const inner = `${symbol ? icon(symbol) : ""}${escape(label)}${end ? icon(end) : ""}`;
  if (href) return `<a class="button ${style}" href="${href}" ${attrs}>${inner}</a>`;
  return `<button class="button ${style}" type="${type}"${action ? ` data-action="${action}"` : ""} ${attrs}>${inner}</button>`;
}

function linkCrumb(label, href) {
  return `<a href="${href}">${escape(label)}</a>${icon("right")}`;
}

function layout(section, title, body, crumbs = "") {
  nav.innerHTML = Object.entries(navItems).map(([id, [label, symbol]]) => `
    <a class="nav-item${id === section ? " active" : ""}" href="#${id}"${id === section ? ' aria-current="location"' : ""}>${icon(symbol)}<span>${label}</span></a>
  `).join("");
  document.title = title + " | Gestão Olhó Cão";
  main.innerHTML = `<div class="workspace"><div class="topline">Gestão${icon("right")}${crumbs}<span class="current">${escape(title)}</span></div>${body}</div>`;
}

function heading(title, description = "", action = "") {
  return `<header class="page-head"><div><h1>${escape(title)}</h1>${description ? `<p>${escape(description)}</p>` : ""}</div>${action}</header>`;
}

function field(name, label, value, options = {}) {
  const { type = "text", required = false, hint = "", choices, attributes = "", wide = false } = options;
  const help = hint ? ` aria-describedby="${name}-hint"` : "";
  const constraints = `${required ? " required" : ""}${help} ${attributes}`;
  let control;
  if (choices) {
    control = `<select id="${name}" name="${name}"${constraints}>${choices.map(([key, text]) => `<option value="${escape(key)}"${String(value) === String(key) ? " selected" : ""}>${escape(text)}</option>`).join("")}</select>`;
  } else if (type === "textarea") {
    control = `<textarea id="${name}" name="${name}"${constraints}>${escape(value)}</textarea>`;
  } else {
    control = `<input id="${name}" name="${name}" type="${type}" value="${escape(value)}"${constraints}>`;
  }
  return `<div class="field${wide ? " " + (wide === true ? "full" : wide) : ""}"><label for="${name}">${escape(label)}</label>${control}${hint ? `<small id="${name}-hint">${escape(hint)}</small>` : ""}</div>`;
}

function choice(name, value, title, explanation, checked) {
  return `<label class="choice"><input type="checkbox" name="${name}" value="${escape(value)}"${checked ? " checked" : ""}><span class="choice-copy"><span>${escape(title)}</span>${explanation ? `<small>${escape(explanation)}</small>` : ""}</span></label>`;
}

function statusChip(state, label = visibility[state]?.[0]) {
  const style = state === "public" ? "" : state === "pending" ? " pending" : " private";
  return `<span class="status${style}">${escape(label)}</span>`;
}

function thumb(key, alt = "") {
  return `<img class="thumbnail" src="${assets}images/services/${servicePhotos[key][0]}" alt="${escape(alt)}" width="74" height="52">`;
}

function portrait(client) {
  return client.photo
    ? `<img class="portrait" src="${assets}images/testimonials/${client.photo}" alt="" width="56" height="56">`
    : `<span class="portrait avatar" aria-hidden="true">${icon("paw")}</span>`;
}

function showDialog(title, message, label, action, danger = false) {
  dialogAction = action;
  dialog.innerHTML = `
    <h2 id="dialog-title">${escape(title)}</h2><p>${escape(message)}</p>
    <div class="form-actions">
      ${button("Cancelar", { action: "close-dialog", attrs: "autofocus" })}
      ${button(label, { style: danger ? "button-danger" : "primary", action: "confirm-dialog" })}
    </div>`;
  dialog.showModal();
}

function searchBox(name, placeholder, value) {
  return `<div class="search">${icon("search")}<label class="sr-only" for="${name}">${escape(placeholder)}</label><input id="${name}" type="search" placeholder="${escape(placeholder)}" value="${escape(value)}"></div>`;
}

function segments(items, selected, action, label) {
  return `<div class="segments" role="group" aria-label="${escape(label)}">${items.map(([id, name]) =>
    `<button type="button" data-action="${action}" data-value="${id}" aria-pressed="${selected === id}">${name}</button>`
  ).join("")}</div>`;
}

function formatDescription(item, workflow) {
  const unit = workflows[workflow][2];
  if (item.format === "pack") return quantities(item.units, unit, unit === "sessão" ? "sessões" : unit === "serviço" ? "serviços" : unit + "s");
  if (item.format === "subscription") return quantities(item.units, unit, unit === "sessão" ? "sessões" : unit + "s") + (item.period === "week" ? " por semana" : " por mês");
  return "Por " + unit;
}

function extraChoices(serviceId) {
  return model.services.flatMap((service) => {
    if (service.id === serviceId || service.workflow !== "flexible" || service.state === "paused") return [];
    return service.offers.filter((item) => item.format === "unit").map((item) => ({
      key: service.id + ":" + item.id,
      name: item.name,
      price: item.price,
    }));
  });
}

function servicesPage() {
  layout("servicos", "Serviços e preços", `
    ${heading("Serviços e preços", "Gira os preços, as formas de venda e o que aparece no site.", `<div class="head-actions">${button("Extras", { href: "#servicos/extras", symbol: "tag" })}${button("Novo serviço", { href: "#servicos/novo", style: "primary", symbol: "plus" })}</div>`)}
    <section class="directory" data-directory="servicos" aria-label="Lista de serviços">
      <div class="toolbar">
        ${searchBox("search-services", "Pesquisar serviços ou preços", view.serviceSearch)}
        ${segments([["all", "Todos"], ["public", "No site"], ["team", "Só equipa"], ["paused", "Pausados"]], view.status, "service-filter", "Visibilidade dos serviços")}
      </div>
      <div class="column-row column-labels" aria-hidden="true"><span>Serviço</span><span>Preço e opções</span><span>Visibilidade</span><span></span></div>
      <div id="service-list"></div>
      <div class="directory-foot"><span id="service-count" role="status"></span><span>Preços com IVA incluído</span></div>
    </section>
  `);
  renderServiceList();
}

function renderServiceList() {
  const query = normalize(view.serviceSearch);
  const catalog = model.services.filter((service) => service.id !== extrasBucket);
  const items = catalog.filter((service) => (view.status === "all" || service.state === view.status) &&
    normalize([service.name, ...service.offers.map((item) => item.name)].join(" ")).includes(query));
  document.querySelector("#service-list").innerHTML = items.length ? items.map((service) => {
    const startPrice = [...service.offers].sort((a, b) => a.price - b.price)[0];
    const label = service.offers.length > 1 ? quantities(service.offers.length, "opção", "opções") + " de venda" : formatDescription(startPrice, service.workflow);
    return `
      <article class="column-row data-row" aria-label="${escape(service.name)}">
        <div class="cell service-cell col-subject">
          ${thumb(service.photo)}
          <div><a class="title-text" href="${pathForService(service.id)}">${escape(service.name)}</a><small>${workflows[service.workflow][0]}</small></div>
        </div>
        <div class="cell col-price"><span class="price">${service.offers.length > 1 ? "Desde " : ""}${currency(startPrice.price)}</span><small>${label}</small></div>
        <div class="cell col-state">${statusChip(service.state)}</div>
        <div class="row-action">${button("Abrir", { href: pathForService(service.id), style: "quiet", end: "right", attrs: `aria-label="Abrir ${escape(service.name)}"` })}</div>
      </article>`;
  }).join("") : '<div class="empty"><strong>Não há serviços com estes filtros</strong><p>Experimente outro nome ou escolha «Todos».</p></div>';
  document.querySelector("#service-count").textContent = items.length + " de " + quantities(catalog.length, "serviço");
}

function servicePage(service) {
  const base = pathForService(service.id);
  const extras = extraChoices(service.id).filter((item) => service.extras.includes(item.key));
  layout("servicos", service.name, `
    <header class="page-head">
      <div class="identity">${thumb(service.photo)}<div><div class="identity-heading"><h1>${escape(service.name)}</h1>${statusChip(service.state)}</div><p>${workflows[service.workflow][0]}</p></div></div>
      ${button("Editar serviço", { href: base + "/editar", style: "primary", symbol: "edit" })}
    </header>
    <div class="detail-grid">
      <div class="stack">
        <section class="panel">
          <div class="section-head"><div><h2>Preços e formas de venda</h2><p>Preços com IVA incluído.</p></div>${button("Adicionar preço", { href: base + "/editar/adicionar", symbol: "plus" })}</div>
          <ul class="offer-list">${service.offers.map((item) => `
            <li class="offer-row">
              <div class="cell"><span class="title-text">${escape(item.name)}</span><small>${formats[item.format]} · ${formatDescription(item, service.workflow)}${item.variant ? " · " + escape(item.variant) : ""}</small></div>
              <strong class="price">${currency(item.price)}</strong>
              ${button("Editar", { href: base + "/editar/" + item.id, style: "quiet", attrs: `aria-label="Editar ${escape(item.name)}"` })}
            </li>`).join("")}</ul>
        </section>
        <section class="panel">
          <div class="section-head"><h2>Extras na reserva</h2>${button("Editar extras", { href: base + "/editar/extras", style: "quiet" })}</div>
          ${extras.length ? `<ul class="offer-list">${extras.map((item) => `<li class="summary-line"><span>${escape(item.name)}</span><strong>${currency(item.price)}</strong></li>`).join("")}</ul>` : '<p>Nenhum extra associado.</p>'}
        </section>
      </div>
      <aside class="panel">
        <h2>Como se reserva</h2>
        <dl class="info-list">
          <div><dt>Marcação</dt><dd>${workflows[service.workflow][1]}</dd></div>
          <div><dt>Visibilidade</dt><dd>${visibility[service.state][1]}</dd></div>
          <div><dt>Antecedência para cancelar</dt><dd>${quantities(service.cancellation, "hora")}</dd></div>
        </dl>
        ${["day", "timed"].includes(service.workflow) ? '<p><a class="inline-link" href="#agenda">Ver na agenda</a></p>' : ""}
      </aside>
    </div>
  `, linkCrumb("Serviços e preços", "#servicos"));
}

function blankService() {
  return {
    id: uid(), name: "", photo: "atl", workflow: "day", state: "team", cancellation: 24, extras: [],
    offers: [{ ...offer(uid(), "", ""), price: "" }],
  };
}

function offerEditor(item, index, removable) {
  const prefix = "offer-" + index + "-";
  const variant = item.variant || "";
  return `<section class="offer-fields" data-offer-index="${index}">
    <div class="section-head"><h3>${escape(item.name || "Novo preço")}</h3>
      ${removable ? button("Remover", { style: "quiet", action: "remove-offer", attrs: `data-index="${index}"` }) : ""}
    </div>
    <div class="fields">
      ${field(prefix + "name", "Nome para o tutor", item.name, { required: true, wide: true, attributes: 'maxlength="65"' })}
      ${field(prefix + "format", "Forma de venda", item.format, { choices: Object.entries(formats), attributes: 'data-offer-format' })}
      ${field(prefix + "price", "Preço com IVA (€)", item.price, { type: "number", required: true, attributes: 'min="0" max="99999" step="0.01" inputmode="decimal"' })}
      <div class="field full" data-quantity ${item.format === "unit" ? "hidden" : ""}>
        ${field(prefix + "units", "Utilizações incluídas", item.units, { type: "number", attributes: 'min="1" max="365" step="1" inputmode="numeric"' })}
      </div>
      <div class="field full" data-period ${item.format !== "subscription" ? "hidden" : ""}>
        ${field(prefix + "period", "Renovação", item.period, { choices: [["week", "Semanal"], ["month", "Mensal"]] })}
      </div>
      ${field(prefix + "vat", "Taxa de IVA", item.vat, { choices: [[23, "23%"], [13, "13%"], [6, "6%"], [0, "0%"]] })}
      ${field(prefix + "variant", "Variante do serviço", variant, { hint: "Opcional. Exemplo: em grupo ou individual.", attributes: 'maxlength="55"' })}
    </div>
  </section>`;
}

function editServicePage(service, target = "") {
  const previous = service || null;
  const key = (service?.id || "new") + "/" + target;
  if (!activeEditor || activeEditor.key !== key) {
    const draft = previous ? structuredClone(previous) : blankService();
    if (target === "adicionar") draft.offers.push(offer(uid(), "", ""));
    activeEditor = { key, previous, draft, target, step: "edit" };
  }
  const { draft, step } = activeEditor;
  const back = previous ? pathForService(previous.id) : "#servicos";
  const singleOffer = target && target !== "extras";
  const targetIndex = target === "adicionar" ? draft.offers.length - 1 : draft.offers.findIndex((item) => item.id === target);
  const title = step === "review" ? "Rever alterações" : !previous ? "Novo serviço" : target === "extras" ? "Editar extras" : singleOffer ? target === "adicionar" ? "Adicionar preço" : "Editar preço" : "Editar serviço";
  const crumbs = linkCrumb("Serviços e preços", "#servicos") + (previous ? linkCrumb(previous.name, back) : "");
  if (step === "review") {
    serviceReview(draft, previous, title, crumbs);
    return;
  }
  if (singleOffer && targetIndex < 0) {
    missing("servicos");
    return;
  }
  const extras = extraChoices(draft.id);
  layout("servicos", title, `
    ${heading(title, previous ? previous.name : "Defina como a equipa e os tutores podem reservar.")}
    <div class="edit-wrap">
      <form data-form="service">
        ${!target ? `<section class="form-section"><h2>Identificação</h2><div class="fields">
          ${field("service-name", "Nome do serviço", draft.name, { required: true, wide: true, attributes: 'maxlength="65"' })}
          ${field("service-workflow", "Como é reservado?", draft.workflow, { choices: Object.entries(workflows).map(([key, item]) => [key, item[0]]) })}
          ${field("service-photo", "Fotografia", draft.photo, { choices: Object.entries(servicePhotos).map(([key, item]) => [key, item[1]]) })}
        </div></section>` : ""}
        ${target !== "extras" ? `<section class="form-section"><h2>${singleOffer ? "Condições de venda" : "Preços e formas de venda"}</h2>
          <div class="form-rows">${singleOffer ? offerEditor(draft.offers[targetIndex], targetIndex, false) : draft.offers.map((item, index) => offerEditor(item, index, draft.offers.length > 1)).join("")}</div>
          ${!singleOffer ? `<div class="form-actions">${button("Adicionar outro preço", { action: "add-offer", style: "quiet", symbol: "plus" })}</div>` : ""}
        </section>` : ""}
        ${!singleOffer ? `<section class="form-section"><div class="section-head"><div><h2>Extras na reserva</h2><p>Serviços avulsos que o tutor pode acrescentar à marcação.</p></div>${target === "extras" ? button("Criar extra", { href: "#servicos/extras/novo/" + draft.id, action: "context-extra", symbol: "plus", attrs: 'data-action="context-extra"' }) : ""}</div>
          ${extras.length ? `<div class="choice-list">${extras.map((item) => choice("service-extras", item.key, item.name, currency(item.price), draft.extras.includes(item.key))).join("")}</div>` : '<p>Sem extras disponíveis.</p>'}
        </section>` : ""}
        ${!target ? `<section class="form-section"><h2>Visibilidade</h2><div class="fields">
          ${field("service-state", "Quem pode reservar?", draft.state, { choices: Object.entries(visibility).map(([key, item]) => [key, item[0]]), hint: visibility[draft.state][1], wide: true })}
        </div></section>
        <section class="form-section"><details><summary>Condições avançadas</summary><div class="fields">
          ${field("service-cancellation", "Antecedência mínima para cancelar (horas)", draft.cancellation, { type: "number", required: true, wide: true, attributes: 'min="0" max="720" step="1"' })}
        </div></details></section>` : ""}
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: back, style: "quiet" })}${button("Rever alterações", { style: "primary", type: "submit", end: "right" })}</div>
      </form>
      <aside class="panel"><h2>Antes de guardar</h2><p>Pode rever as alterações aos preços, os extras e a disponibilidade. As reservas já feitas mantêm as condições originais.</p></aside>
    </div>`, crumbs);
}

function serviceReview(draft, previous, title, crumbs) {
  const items = draft.offers.map((item) => {
    const old = previous?.offers.find((existing) => existing.id === item.id);
    const changed = old && old.price !== item.price;
    const value = changed ? `${currency(old.price)} → ${currency(item.price)}` : currency(item.price);
    return `<li><div class="summary-line"><span><strong>${escape(item.name)}</strong></span><strong>${value}</strong></div><small>${old ? "" : "Novo preço · "}${formats[item.format]} · ${formatDescription(item, draft.workflow)} · IVA ${item.vat}%</small></li>`;
  });
  const removed = previous?.offers.filter((old) => !draft.offers.some((item) => item.id === old.id)) || [];
  const extras = extraChoices(draft.id).filter((item) => draft.extras.includes(item.key));
  layout("servicos", title, `
    ${heading(title, draft.name)}
    <div class="edit-wrap"><div class="form-main">
      <section class="review">
        <h2>Preços com IVA incluído</h2>
        <ul class="review-list">${items.join("")}${removed.map((item) => `<li><strong>${escape(item.name)}</strong><small>Deixa de estar disponível para novas reservas.</small></li>`).join("")}</ul>
      </section>
      <section class="review"><h2>Disponibilidade</h2>
        <dl class="info-list">
          <div><dt>Visibilidade${previous && previous.state !== draft.state ? " anterior e nova" : ""}</dt><dd>${previous && previous.state !== draft.state ? visibility[previous.state][0] + " → " : ""}${visibility[draft.state][0]}</dd></div>
          <div><dt>Marcação</dt><dd>${workflows[draft.workflow][0]}</dd></div>
          <div><dt>Extras nas novas reservas</dt><dd>${extras.map((item) => escape(item.name)).join(", ") || "Nenhum"}</dd></div>
        </dl>
      </section>
      <div class="form-actions">${button("Voltar à edição", { action: "service-edit", style: "quiet", symbol: "left" })}${button(previous ? "Guardar alterações" : "Criar serviço", { action: "save-service", style: "primary", symbol: "check" })}</div>
    </div><aside class="panel"><h2>Efeito nas reservas</h2><p>As condições acima passam a valer para novas reservas. Os valores já registados em reservas anteriores ficam preservados.</p></aside></div>
  `, crumbs);
}

function captureService(form) {
  const { draft, target } = activeEditor;
  const data = new FormData(form);
  if (!target) {
    draft.name = data.get("service-name").trim();
    draft.workflow = data.get("service-workflow");
    draft.photo = data.get("service-photo");
    draft.state = data.get("service-state");
    draft.cancellation = Number(data.get("service-cancellation") || 0);
  }
  if (!target || target === "extras") draft.extras = data.getAll("service-extras");
  for (const editor of form.querySelectorAll("[data-offer-index]")) {
    const index = Number(editor.dataset.offerIndex);
    const prefix = "offer-" + index + "-";
    const item = draft.offers[index];
    item.name = data.get(prefix + "name").trim();
    item.format = data.get(prefix + "format");
    item.price = data.get(prefix + "price") === "" ? "" : Number(data.get(prefix + "price"));
    item.units = item.format === "unit" ? 1 : Number(data.get(prefix + "units") || 0);
    item.vat = Number(data.get(prefix + "vat"));
    item.period = data.get(prefix + "period");
    item.variant = data.get(prefix + "variant").trim();
  }
}

function formError(form, message) {
  const alert = form.querySelector(".form-error");
  alert.hidden = false;
  alert.tabIndex = -1;
  alert.textContent = message;
  alert.focus();
}

function missing(section) {
  const name = navItems[section][0];
  layout(section, "Página indisponível", `${heading("Página indisponível", "Abra uma ficha a partir da lista.", button("Voltar a " + name, { href: "#" + section, style: "primary" }))}`, linkCrumb(name, "#" + section));
}

function render(focus = false) {
  const [section = "servicos", id, action, target] = (location.hash.slice(1) || "servicos").split("/");
  if (section === "servicos") {
    const service = serviceById(id);
    if (!id) servicesPage();
    else if (id === "novo") editServicePage(null);
    else if (id === "extras" && !action) extrasPage();
    else if (id === "extras" && ["novo", "editar"].includes(action)) extraEditor(action, target);
    else if (service && action === "editar") editServicePage(service, target);
    else if (service && !action) servicePage(service);
    else missing("servicos");
  } else if (section === "clientes" && typeof routeClients === "function") routeClients(id, action);
  else if (section === "agenda" && typeof routeAgenda === "function") routeAgenda(id, action);
  else if (section === "descontos") routeDiscounts(id);
  else if (section === "pagamentos") routePayments(id, action);
  else if (section === "conteudo" && typeof contentPage === "function") contentPage();
  else missing(navItems[section] ? section : "servicos");
  if (focus) {
    const title = main.querySelector("h1");
    title.tabIndex = -1;
    title.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

window.addEventListener("hashchange", () => {
  activeEditor = suspendedEditor?.key === location.hash.split("/")[1] + "/extras" && location.hash.endsWith("/editar/extras") ? suspendedEditor : null;
  if (activeEditor) suspendedEditor = null;
  extraDraft = null;
  discountDraft = null;
  bookingDraft = null;
  scheduleDraft = null;
  siteReview = false;
  render(true);
});

document.querySelector(".skip").addEventListener("click", (event) => {
  event.preventDefault();
  main.focus();
});

document.addEventListener("input", (event) => {
  const control = event.target;
  if (control.id === "search-services") {
    view.serviceSearch = control.value;
    renderServiceList();
  }
  if (control.id === "search-clients") {
    view.clientSearch = control.value;
    renderClientList();
  }
  if (control.closest('[data-form="content"]')) updateContentForm(control.form);
});

document.addEventListener("change", (event) => {
  const control = event.target;
  if (control.matches("[data-offer-format]")) {
    const row = control.closest(".offer-fields");
    row.querySelector("[data-quantity]").hidden = control.value === "unit";
    row.querySelector("[data-period]").hidden = control.value !== "subscription";
  }
  if (control.id === "discount-kind") {
    const isPercent = control.value === "percent";
    const field = document.querySelector("#discount-value");
    field.max = isPercent ? 100 : 99999;
    field.labels[0].textContent = isPercent ? "Percentagem (%)" : "Valor (€)";
  }
  if (control.id === "service-state") document.querySelector("#service-state-hint").textContent = visibility[control.value][1];
  if (control.closest('[data-form="booking"]')) updateBookingForm(control);
  if (control.id === "calendar-day") {
    view.day = Number(control.value);
    main.querySelectorAll(".week-day").forEach((day, index) => day.classList.toggle("selected-day", index === view.day));
  }
});

document.addEventListener("click", (event) => {
  const trigger = event.target.closest("[data-action]");
  if (!trigger) return;
  const { action, value } = trigger.dataset;
  if (action === "service-filter") {
    view.status = value;
    trigger.parentElement.querySelectorAll("button").forEach((item) => item.setAttribute("aria-pressed", item === trigger));
    renderServiceList();
  } else if (action === "add-offer" || action === "remove-offer") {
    captureService(trigger.closest("form"));
    if (action === "add-offer") activeEditor.draft.offers.push(offer(uid(), "", ""));
    else activeEditor.draft.offers.splice(Number(trigger.dataset.index), 1);
    render();
    const focusIndex = action === "add-offer" ? activeEditor.draft.offers.length - 1 : Math.min(Number(trigger.dataset.index), activeEditor.draft.offers.length - 1);
    document.querySelector("#offer-" + focusIndex + "-name").focus();
  } else if (action === "context-extra") {
    captureService(trigger.closest("form"));
    suspendedEditor = activeEditor;
  } else if (action === "extra-back") {
    extraDraft.review = false;
    render(true);
  } else if (action === "extra-save") {
    saveExtra(trigger.dataset.origin);
  } else if (action === "service-edit") {
    activeEditor.step = "edit";
    render(true);
  } else if (action === "save-service") {
    const { draft, previous } = activeEditor;
    const index = model.services.findIndex((item) => item.id === draft.id);
    if (index >= 0) model.services[index] = draft;
    else model.services.push(draft);
    location.hash = pathForService(draft.id);
    notify(previous ? "Alterações guardadas na demonstração." : "Serviço criado na demonstração.");
  } else if (action === "reset") {
    showDialog("Repor exemplo?", "As alterações desta demonstração serão apagadas.", "Repor exemplo", () => {
      model = structuredClone(seed);
      view = { serviceSearch: "", status: "all", clientSearch: "", week: demoWeek, day: 0, language: "pt" };
      activeEditor = bookingDraft = scheduleDraft = extraDraft = suspendedEditor = discountDraft = null;
      siteDraft = structuredClone(model.site);
      siteReview = false;
      if (location.hash !== "#servicos") location.hash = "#servicos";
      else render(true);
      notify("Exemplo reposto.");
    }, true);
  } else if (action === "close-dialog") {
    dialog.close();
  } else if (action === "confirm-dialog") {
    dialog.close();
    dialogAction?.();
  } else if (action.startsWith("discount-") || action === "apply-discount") {
    discountAction(action, trigger);
  } else if (typeof otherAction === "function") {
    otherAction(action, trigger);
  }
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  event.preventDefault();
  if (form.dataset.form === "service") {
    captureService(form);
    const { draft } = activeEditor;
    if (!draft.name || draft.offers.some((item) => !item.name || item.price === "" || item.units < 1)) {
      formError(form, "Indique um nome, um preço e as utilizações incluídas em cada opção.");
      return;
    }
    activeEditor.step = "review";
    render(true);
  } else if (form.dataset.form === "extra") {
    submitExtra(form);
  } else if (form.dataset.form === "discount") {
    submitDiscount(form);
  } else if (typeof otherSubmit === "function") {
    otherSubmit(form);
  }
});

render();
