"use strict";

function routeClients(id, action) {
  const client = clientById(id);
  if (!id) clientsPage();
  else if (id === "novo") clientEditor();
  else if (client && action === "editar") clientEditor(client);
  else if (client && action === "reserva") bookingPage(client);
  else if (client && !action) clientPage(client);
  else missing("clientes");
}

function clientsPage() {
  const title = "Clientes e cães";
  layout("clientes", title, `
    ${heading(title, "Encontre uma ficha pelo nome do cão ou de quem cuida dele.", button("Novo cliente", { href: "#clientes/novo", style: "primary", symbol: "plus" }))}
    <section class="directory" data-directory="clientes" aria-label="Lista de clientes e cães">
      <div class="toolbar">${searchBox("search-clients", "Pesquisar cão ou tutor", view.clientSearch)}</div>
      <div class="column-row column-labels" aria-hidden="true"><span>Cão</span><span>Tutor</span><span>Contacto</span><span></span></div>
      <div id="client-list"></div>
      <div class="directory-foot"><span id="client-count" role="status"></span></div>
    </section>
  `);
  renderClientList();
}

function renderClientList() {
  const query = normalize(view.clientSearch);
  const clients = model.clients.filter((client) => normalize(client.dog + " " + client.owner).includes(query));
  document.querySelector("#client-list").innerHTML = clients.length ? clients.map((client) => `
    <article class="column-row data-row" aria-label="${escape(client.dog)}">
      <div class="cell service-cell col-subject">${portrait(client)}<div><a class="title-text" href="${pathForClient(client.id)}">${escape(client.dog)}</a><small>${escape(client.breed)}${client.age ? " · " + quantities(client.age, "ano") : ""}</small></div></div>
      <div class="cell col-price"><span class="title-text">${escape(client.owner)}</span></div>
      <div class="cell col-state"><small>${escape(client.email || client.phone || "Sem contacto registado")}</small></div>
      <div class="row-action">${button("Abrir", { href: pathForClient(client.id), style: "quiet", end: "right", attrs: `aria-label="Abrir ficha de ${escape(client.dog)}"` })}</div>
    </article>
    `).join("") : '<div class="empty"><strong>Nenhum resultado</strong><p>Experimente pesquisar pelo outro nome.</p></div>';
  document.querySelector("#client-count").textContent = clients.length + " de " + quantities(model.clients.length, "ficha");
}

function clientPage(client) {
  const base = pathForClient(client.id);
  const bookings = model.bookings.filter((item) => item.client === client.id).slice().reverse();
  layout("clientes", client.dog, `
    <header class="page-head">
      <div class="identity">${portrait(client)}<div><h1>${escape(client.dog)}</h1><p>${escape(client.breed)}${client.age ? " · " + quantities(client.age, "ano") : ""}</p></div></div>
      ${button("Nova reserva", { href: base + "/reserva", style: "primary", symbol: "plus" })}
    </header>
    <div class="detail-grid">
      <div class="stack">
        <section class="panel">
          <div class="section-head"><h2>Reservas de ${escape(client.dog)}</h2></div>
          ${bookings.length ? `<ul class="offer-list">${bookings.map((item) => `
            <li class="booking-row"><div class="cell"><span class="title-text">${escape(item.serviceName)}</span><small>${escape(item.offerName)} · ${escape(item.dateLabel)}</small></div><strong class="price">${currency(item.total)}</strong></li>
            `).join("")}</ul>` : "<p>Ainda não há reservas nesta ficha.</p>"}
        </section>
        <section class="panel"><div class="section-head"><h2>Cuidados e notas</h2></div><p>${escape(client.notes || "Sem notas registadas.")}</p></section>
      </div>
      <aside class="panel">
        <div class="section-head"><h2>Tutor e contactos</h2>${button("Editar ficha", { href: base + "/editar", style: "quiet", symbol: "edit" })}</div>
        <dl class="info-list">
          <div><dt>Tutor</dt><dd>${escape(client.owner)}</dd></div>
          <div><dt>Email</dt><dd>${escape(client.email || "Por indicar")}</dd></div>
          <div><dt>Telefone</dt><dd>${escape(client.phone || "Por indicar")}</dd></div>
        </dl>
      </aside>
    </div>
  `, linkCrumb("Clientes e cães", "#clientes"));
}

function clientEditor(client) {
  const draft = client || { dog: "", breed: "", age: "", owner: "", email: "", phone: "", notes: "" };
  const title = client ? "Editar ficha" : "Novo cliente";
  const back = client ? pathForClient(client.id) : "#clientes";
  layout("clientes", title, `
    ${heading(title, client ? client.dog : "Registe o cão e o tutor na mesma ficha. Use dados fictícios.")}
    <div class="edit-wrap">
      <form data-form="client" data-client="${client?.id || ""}">
        <section class="form-section"><h2>Cão</h2><div class="fields">
          ${field("dog", "Nome do cão", draft.dog, { required: true, wide: true, attributes: 'maxlength="50"' })}
          ${field("breed", "Raça", draft.breed, { attributes: 'maxlength="65"' })}
          ${field("age", "Idade em anos", draft.age, { type: "number", attributes: 'min="0" max="35" step="1"' })}
          ${field("notes", "Cuidados e notas", draft.notes, { type: "textarea", wide: true, attributes: 'maxlength="500"' })}
        </div></section>
        <section class="form-section"><h2>Tutor</h2><div class="fields">
          ${field("owner", "Nome do tutor", draft.owner, { required: true, wide: true, attributes: 'maxlength="90"' })}
          ${field("email", "Email", draft.email, { type: "email", wide: "full-narrow", attributes: 'maxlength="125"' })}
          ${field("phone", "Telefone", draft.phone, { type: "tel", wide: "full-narrow", attributes: 'maxlength="25"' })}
        </div></section>
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: back, style: "quiet" })}${button("Guardar ficha", { style: "primary", type: "submit", symbol: "check" })}</div>
      </form>
    </div>
  `, linkCrumb("Clientes e cães", "#clientes") + (client ? linkCrumb(client.dog, back) : ""));
}

function getWeek(week) {
  return weekDays.map((name, day) => ({ name, day, date: shiftDate(week, day) }));
}

function sessionFor(rule, date) {
  const key = rule.id + ":" + date;
  return { ...rule, key, date, isConfirmed: model.confirmed.includes(key), booked: model.bookings.filter((item) => item.session === key).length };
}

function getSessions(from, until, rules = model.rules) {
  const count = diffDays(from, until) + 1;
  return Array.from({ length: Math.max(0, count) }, (_, offset) => shiftDate(from, offset)).flatMap((date) =>
    rules.filter((rule) => date >= rule.from && date <= rule.until && rule.days.includes((dayDate(date).getUTCDay() + 6) % 7))
      .map((rule) => sessionFor(rule, date))
      .sort((a, b) => a.start.localeCompare(b.start))
  );
}

function bookingPage(client) {
  const services = model.services.filter((service) => service.state !== "paused" && service.id !== extrasBucket);
  if (!bookingDraft) {
    bookingDraft = { client: client.id, service: services[0]?.id || "", offer: services[0]?.offers[0]?.id || "", arrival: demoWeek, departure: shiftDate(demoWeek, 1), session: "", date: "", extras: [], step: "choose" };
  }
  const draft = bookingDraft;
  const service = serviceById(draft.service);
  const item = service?.offers.find((offer) => offer.id === draft.offer);
  if (!service || !item) {
    layout("clientes", "Nova reserva", `${heading("Nova reserva", "Não há serviços disponíveis para reservar.", button("Ver serviços", { href: "#servicos" }))}`, linkCrumb("Clientes e cães", "#clientes"));
    return;
  }
  const extras = extraChoices(service.id).filter((entry) => service.extras.includes(entry.key));
  const sessions = getSessions(demoWeek, shiftDate(demoWeek, 31)).filter((session) => session.service === service.id && session.isConfirmed && session.booked < session.capacity);
  if (!sessions.some((session) => session.key === draft.session)) draft.session = sessions[0]?.key || "";
  const summary = bookingSummary(draft);
  const crumbs = linkCrumb("Clientes e cães", "#clientes") + linkCrumb(client.dog, pathForClient(client.id));
  const stay = service.workflow === "stay";
  const sessionRequired = ["day", "timed"].includes(service.workflow);
  const review = draft.step === "review";
  const dateFields = stay ? `
    ${field("arrival", "Chegada", draft.arrival, { type: "date", required: true, attributes: `min="${demoWeek}"` })}
    ${field("departure", "Saída", draft.departure, { type: "date", required: true, attributes: `min="${shiftDate(demoWeek, 1)}"` })}` : sessionRequired ? `
    ${field("session", service.workflow === "day" ? "Dia disponível" : "Sessão disponível", draft.session, {
      choices: sessions.length ? sessions.map((session) => [session.key, shortDate.format(dayDate(session.date)) + " · " + session.start + " · " + quantities(session.capacity - session.booked, "lugar", "lugares")]) : [["", "Sem lugares nas sessões confirmadas"]], wide: true, required: true,
    })}
    ${sessions.length ? "" : '<p class="notice field full"><a class="inline-link" href="#agenda">Ver a agenda</a> para confirmar ou criar uma sessão.</p>'}
  ` : field("date", "Data preferida", draft.date, { type: "date", hint: "Opcional. A equipa pode combinar a data mais tarde.", wide: true, attributes: `min="${demoWeek}"` });
  layout("clientes", "Nova reserva", `
    ${heading("Nova reserva", client.dog + " · " + client.owner)}
    <ol class="steps"><li ${!review ? 'aria-current="step"' : ""}><span>1</span> Serviço e data</li><li ${review ? 'aria-current="step"' : ""}><span>2</span> Rever reserva</li></ol>
    <div class="edit-wrap">
      ${review ? `<div class="form-main">
        <section class="review">
          <h2>Confirmar para ${escape(client.dog)}</h2>
          <dl class="info-list"><div><dt>Serviço</dt><dd>${escape(service.name)} · ${escape(item.name)}</dd></div><div><dt>Quando</dt><dd>${summary.dateLabel}</dd></div></dl>
          <p>O valor fica registado na ficha do cão. A demonstração não cobra nem envia confirmações.</p>
        </section>
        <div class="form-actions">${button("Voltar aos dados", { style: "quiet", action: "booking-back", symbol: "left" })}${button("Confirmar reserva", { style: "primary", action: "booking-save", symbol: "check" })}</div>
      </div>` : `<form data-form="booking">
        <section class="form-section"><h2>Serviço e forma de venda</h2><div class="fields">
          ${field("booking-service", "Serviço", draft.service, { choices: services.map((entry) => [entry.id, entry.name]), wide: true })}
          ${field("booking-offer", "Preço ou plano", draft.offer, { choices: service.offers.map((entry) => [entry.id, entry.name + " · " + currency(entry.price)]), wide: true })}
        </div></section>
        <section class="form-section"><h2>Data da reserva</h2><div class="fields">${dateFields}</div></section>
        ${extras.length ? `<section class="form-section"><h2>Acrescentar extras</h2>
          <div class="choice-list">${extras.map((entry) => choice("booking-extra", entry.key, entry.name, currency(entry.price), draft.extras.includes(entry.key))).join("")}</div>
        </section>` : ""}
        <section class="form-section"><h2>Código promocional</h2>
          <div class="fields">
            ${field("booking-code", "Código promocional", draft.promoCode || "", { attributes: 'maxlength="40" autocapitalize="characters"' })}
            <div class="field discount-apply">${button("Aplicar código", { action: "apply-discount" })}</div>
            ${!stay && draft.extras.length ? field("booking-promo-purchase", "Aplicar o código à compra de", draft.promoPurchase || "principal", { wide: true, choices: [["principal", item.name], ...extras.filter((entry) => draft.extras.includes(entry.key)).map((entry) => [entry.key, entry.name])] }) : ""}
          </div>
          <p class="note discount-feedback" id="discount-feedback" role="status" ${summary.discount.error ? "" : "hidden"}>${escape(summary.discount.error || "")}</p>
        </section>
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: pathForClient(client.id), style: "quiet" })}${button("Rever reserva", { style: "primary", type: "submit", end: "right" })}</div>
      </form>`}
      <aside class="panel" id="booking-summary">${summary.body}</aside>
    </div>
  `, crumbs);
}

function bookingSummary(draft) {
  const service = serviceById(draft.service);
  const item = service.offers.find((entry) => entry.id === draft.offer);
  const extras = extraChoices(service.id).filter((entry) => service.extras.includes(entry.key) && draft.extras.includes(entry.key));
  const stay = service.workflow === "stay";
  const nights = stay && draft.arrival && draft.departure ? Math.max(diffDays(draft.arrival, draft.departure), 0) : 0;
  const unitQuantity = stay && item.format === "unit" ? nights : 1;
  const subtotal = unitQuantity * item.price;
  const beforeDiscount = subtotal + extras.reduce((sum, entry) => sum + entry.price, 0);
  const discount = quoteBookingDiscount(draft, service, item, subtotal, extras);
  const total = Math.round((beforeDiscount - (discount.amount || 0)) * 100) / 100;
  let dateLabel = "Data a combinar";
  if (stay && draft.arrival && draft.departure) dateLabel = shortDate.format(dayDate(draft.arrival)) + " a " + shortDate.format(dayDate(draft.departure));
  else if (draft.session) {
    const [ruleId, date] = draft.session.split(":");
    const rule = model.rules.find((entry) => entry.id === ruleId);
    if (rule) dateLabel = shortDate.format(dayDate(date)) + ", " + rule.start;
  } else if (draft.date) dateLabel = pretty.format(dayDate(draft.date));
  return {
    total, dateLabel, nights, discount, beforeDiscount,
    body: `<h2>Resumo do valor</h2><div class="summary-line"><span>${escape(item.name)}${unitQuantity > 1 ? " × " + unitQuantity : ""}</span><strong>${currency(subtotal)}</strong></div>
      ${extras.map((entry) => `<div class="summary-line"><span>${escape(entry.name)}</span><strong>${currency(entry.price)}</strong></div>`).join("")}
      ${discount.amount ? `<div class="summary-line"><span>${escape(discount.promo.code)}</span><strong>−${currency(discount.amount)}</strong></div>` : ""}
      <div class="summary-total"><span>${!stay && extras.length ? "Total previsto" : "Total"}</span><strong>${currency(total)}</strong></div>
      <p class="note">IVA incluído.${!stay && extras.length ? " Os extras são compras separadas." : ""}</p>
      ${item.format === "subscription" ? `<p class="note"><strong>${currency(subtotal - (discount.cycle || 0))}</strong> por ${item.period === "week" ? "semana" : "mês"} em todos os ciclos do contrato.</p>` : ""}
      ${item.format !== "unit" ? `<p class="note">${escape(formatDescription(item, service.workflow))}. A marcação usa ${stay ? quantities(nights, "noite") : "uma utilização"}.</p>` : ""}
    `,
  };
}

function captureBooking(form) {
  const data = new FormData(form);
  const draft = bookingDraft;
  const newService = data.get("booking-service");
  if (newService !== draft.service) {
    draft.service = newService;
    draft.offer = serviceById(newService).offers[0].id;
    draft.extras = [];
    draft.promoCode = String(data.get("booking-code") || "").trim().toUpperCase();
    draft.promoPurchase = "principal";
    draft.session = "";
    draft.date = "";
    return;
  }
  draft.offer = data.get("booking-offer");
  draft.arrival = data.get("arrival") ?? draft.arrival;
  draft.departure = data.get("departure") ?? draft.departure;
  draft.session = data.get("session") || "";
  draft.date = data.get("date") || "";
  draft.extras = data.getAll("booking-extra");
  draft.promoCode = String(data.get("booking-code") || "").trim().toUpperCase();
  const promoPurchase = data.get("booking-promo-purchase");
  draft.promoPurchase = draft.extras.includes(promoPurchase) ? promoPurchase : "principal";
}

function updateBookingForm(control) {
  captureBooking(control.form);
  if (control.id === "booking-service" || control.name === "booking-extra") {
    render();
    const target = control.id ? document.getElementById(control.id) : [...document.getElementsByName(control.name)].find((entry) => entry.value === control.value);
    target?.focus();
  } else if (control.id !== "booking-code") {
    refreshBookingDiscount();
  }
}

function saveBooking() {
  const draft = bookingDraft;
  const service = serviceById(draft.service);
  const item = service.offers.find((entry) => entry.id === draft.offer);
  const summary = bookingSummary(draft);
  model.bookings.push({
    id: "R-" + (102 + model.bookings.length), client: draft.client, service: service.id, serviceName: service.name,
    offerName: item.name, dateLabel: summary.dateLabel, session: draft.session, total: summary.total,
    beforeDiscount: summary.beforeDiscount, promotion: summary.discount.promo?.id, discountCode: summary.discount.promo?.code,
    discount: summary.discount.amount, cyclePrice: item.format === "subscription" ? item.price - (summary.discount.cycle || 0) : undefined,
  });
  location.hash = pathForClient(draft.client);
  notify("Reserva registada na demonstração.");
}

function routeAgenda(id, key) {
  if (!id) agendaPage();
  else if (id === "novo") schedulePage();
  else if (id === "sessao") sessionPage(key);
  else missing("agenda");
}

function agendaPage() {
  const title = "Agenda";
  const week = getWeek(view.week);
  const sessions = getSessions(week[0].date, week[6].date);
  const end = week[6].date;
  const crossesMonth = view.week.slice(0, 7) !== end.slice(0, 7);
  const range = (crossesMonth ? shortDate.format(dayDate(view.week)) : dayDate(view.week).getUTCDate()) + " a " + shortDate.format(dayDate(end));
  const pending = sessions.filter((item) => !item.isConfirmed);
  layout("agenda", title, `
    ${heading(title, "Organize os horários da semana e confirme as próximas sessões.", button("Novo horário semanal", { href: "#agenda/novo", style: "primary", symbol: "plus" }))}
    <section class="calendar" aria-label="Agenda semanal">
      <div class="calendar-toolbar"><h2>${range} <span class="muted text-small">${dayDate(end).getUTCFullYear()}</span></h2>
        <div class="week-actions">
          ${button("", { symbol: "left", style: "secondary icon-button", action: "previous-week", attrs: 'aria-label="Semana anterior"' })}
          ${button("Semana do exemplo", { action: "demo-week", style: "quiet" })}
          ${button("", { symbol: "right", style: "secondary icon-button", action: "next-week", attrs: 'aria-label="Semana seguinte"' })}
        </div>
      </div>
      <div class="calendar-day-select">${field("calendar-day", "Dia da semana", view.day, { choices: week.map((item) => [item.day, fullDays[item.day] + ", " + shortDate.format(dayDate(item.date))]) })}</div>
      <div class="week">${week.map((day) => {
        const slots = sessions.filter((item) => item.date === day.date);
        return `<section class="week-day${day.day === view.day ? " selected-day" : ""}" aria-label="${fullDays[day.day]}">
          <div class="week-label"><span>${day.name}</span><strong>${dayDate(day.date).getUTCDate()}</strong></div>
          <div class="week-slots">${slots.length ? slots.map((item) => `<a href="#agenda/sessao/${item.key}" class="slot" data-kind="${serviceById(item.service).photo}">
            <span class="numeric">${item.start}–${item.end}</span><strong>${escape(item.name)}</strong><span>${item.isConfirmed ? item.booked + "/" + item.capacity + " lugares ocupados" : "Por confirmar"}</span>
          </a>`).join("") : '<span class="empty-day">Sem sessões</span>'}</div>
        </section>`;
      }).join("")}</div>
    </section>
    <section class="panel">
      <div class="section-head"><div><h2>Sessões por confirmar</h2><p>As sessões confirmadas ficam disponíveis para novas reservas.</p></div></div>
      ${pending.length ? pending.slice(0, 4).map((item) => `<div class="session-detail"><div class="cell"><a class="session-link" href="#agenda/sessao/${item.key}">${escape(item.name)}</a><small>${shortDate.format(dayDate(item.date))} · ${item.start}–${item.end}</small></div>
        ${button("Ver sessão", { href: "#agenda/sessao/" + item.key, style: "quiet", end: "right", attrs: `aria-label="Ver sessão de ${escape(item.name)} de ${shortDate.format(dayDate(item.date))} às ${item.start}"` })}
      </div>`).join("") : "<p>Esta semana está em dia.</p>"}
    </section>
  `);
}

function sessionPage(key) {
  const [id, date] = (key || "").split(":");
  const rule = model.rules.find((item) => item.id === id);
  if (!rule || !date || !/^\d{4}-\d{2}-\d{2}$/.test(date) || !getSessions(date, date, [rule]).length) {
    missing("agenda");
    return;
  }
  const session = sessionFor(rule, date);
  const service = serviceById(rule.service);
  const booked = model.bookings.filter((item) => item.session === key);
  view.week = mondayFor(date);
  view.day = (dayDate(date).getUTCDay() + 6) % 7;
  layout("agenda", session.name, `
    ${heading(session.name, pretty.format(dayDate(session.date)) + " · " + session.start + "–" + session.end,
      session.isConfirmed ? statusChip("public", "Confirmada") : button("Confirmar sessão", { style: "primary", symbol: "check", action: "confirm-session", attrs: `data-value="${key}"` }))}
    <div class="detail-grid">
      <section class="panel">
        <div class="section-head"><h2>Cães inscritos</h2></div>
        ${booked.length ? booked.map((entry) => {
          const client = clientById(entry.client);
          return `<div class="session-detail"><div class="service-cell">${portrait(client)}<div class="cell"><a class="title-text" href="${pathForClient(client.id)}">${escape(client.dog)}</a><small>${escape(client.owner)}</small></div></div></div>`;
        }).join("") : "<p>Ainda não há cães inscritos.</p>"}
      </section>
      <aside class="panel">
        <h2>Detalhes da sessão</h2>
        <dl class="info-list">
          <div><dt>Serviço</dt><dd><a class="inline-link" href="${pathForService(service.id)}">${escape(service.name)}</a></dd></div>
          <div><dt>Lotação</dt><dd>${quantities(session.capacity, "lugar", "lugares")}</dd></div>
          <div><dt>Lugares livres</dt><dd>${session.capacity - session.booked}</dd></div>
          <div><dt>Estado</dt><dd>${statusChip(session.isConfirmed ? "public" : "pending", session.isConfirmed ? "Confirmada" : "Por confirmar")}</dd></div>
        </dl>
      </aside>
    </div>
  `, linkCrumb("Agenda", "#agenda"));
}

function scheduleDraftDefaults() {
  const choices = model.services.filter((item) => item.workflow !== "stay" && item.state !== "paused" && item.id !== extrasBucket);
  return { choices, draft: { id: uid(), name: "", service: choices[0]?.id || "", days: [], from: view.week, until: shiftDate(view.week, 27), start: "09:00", end: "10:00", capacity: 6, step: "edit" } };
}

function schedulePage() {
  const { choices, draft: defaults } = scheduleDraftDefaults();
  if (!scheduleDraft) scheduleDraft = defaults;
  const draft = scheduleDraft;
  const review = draft.step === "review";
  const title = review ? "Rever horário semanal" : "Novo horário semanal";
  const crumbs = linkCrumb("Agenda", "#agenda");
  if (!choices.length) {
    layout("agenda", title, heading(title, "Crie um serviço para dia completo ou sessão antes de adicionar um horário.", button("Novo serviço", { href: "#servicos/novo", style: "primary" })), crumbs);
    return;
  }
  const sessions = review ? getSessions(draft.from, draft.until, [draft]) : [];
  layout("agenda", title, `
    ${heading(title, review ? draft.name : "Escolha os dias em que o horário se deve repetir.")}
    <div class="edit-wrap">
      ${review ? `<div class="form-main">
        <section class="review">
          <h2>${quantities(sessions.length, "sessão", "sessões")} a criar</h2>
          <dl class="info-list">
            <div><dt>Dias</dt><dd>${draft.days.map((day) => fullDays[day]).join(", ")}</dd></div>
            <div><dt>Intervalo</dt><dd>${shortDate.format(dayDate(draft.from))} a ${pretty.format(dayDate(draft.until))}</dd></div>
            <div><dt>Horário e lotação</dt><dd>${draft.start}–${draft.end} · ${quantities(draft.capacity, "cão", "cães")} por sessão</dd></div>
          </dl>
        </section>
        <section class="review"><h2>Próximas sessões</h2><ul class="review-list">${sessions.slice(0, 4).map((session) => `<li>${pretty.format(dayDate(session.date))}<small>${session.start}–${session.end} · ${session.capacity} lugares</small></li>`).join("")}</ul></section>
        <div class="form-actions">${button("Voltar aos dados", { style: "quiet", action: "schedule-back", symbol: "left" })}${button("Criar horário", { style: "primary", action: "schedule-save", symbol: "check" })}</div>
      </div>` : `<form data-form="schedule">
        <section class="form-section"><h2>Serviço e nome</h2>
          <div class="fields">
            ${field("schedule-service", "Serviço", draft.service, { choices: choices.map((item) => [item.id, item.name]), wide: true })}
            ${field("schedule-name", "Nome na agenda", draft.name, { wide: true, required: true, attributes: 'maxlength="50"' })}
          </div>
        </section>
        <section class="form-section"><h2>Repetição e lotação</h2>
          <fieldset><legend>Dias da semana</legend><div class="day-checks">${weekDays.map((day, value) => choice("schedule-day", value, day, "", draft.days.includes(value))).join("")}</div></fieldset>
          <div class="fields">
            ${field("schedule-from", "Primeiro dia", draft.from, { type: "date", required: true })}
            ${field("schedule-until", "Último dia", draft.until, { type: "date", required: true })}
            ${field("schedule-start", "Hora de início", draft.start, { type: "time", required: true })}
            ${field("schedule-end", "Hora de fim", draft.end, { type: "time", required: true })}
            ${field("schedule-capacity", "Cães por sessão", draft.capacity, { type: "number", required: true, attributes: 'min="1" max="40" step="1"' })}
          </div>
        </section>
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: "#agenda", style: "quiet" })}${button("Rever horário", { style: "primary", type: "submit", end: "right" })}</div>
      </form>`}
      <aside class="panel"><h2>Disponibilidade</h2><p>O horário cria sessões por confirmar. Abra cada sessão na agenda para a confirmar e aceitar reservas.</p></aside>
    </div>
  `, crumbs);
}

function sitePreview() {
  const language = view.language;
  const draft = siteDraft;
  const entry = draft[language];
  return `<header><h2>Pré-visualização</h2><span class="muted text-small">${language === "pt" ? "Em português" : "Em inglês"}</span></header>
    <div class="preview-frame" lang="${language}">
      <img src="${assets}images/services/${servicePhotos[draft.image][0]}" alt="${escape(entry.alt)}">
      <h3>${escape(entry.title)}</h3><p>${escape(entry.description)}</p>
    </div>`;
}

function contentPage() {
  const language = view.language;
  const entry = siteDraft[language];
  const changed = JSON.stringify(siteDraft) !== JSON.stringify(model.site);
  const title = siteReview ? "Rever publicação" : "Site público";
  const tabs = segments([["pt", "Português"], ["en", "Inglês"]], language, "site-language", "Idioma do conteúdo");
  layout("conteudo", title, `
    ${heading(title, "Edite o texto e a fotografia que os tutores veem na página inicial.")}
    <div class="editor-tabs">${tabs}<span id="site-status">${changed ? "Rascunho pendente" : "Versão publicada no exemplo"}</span></div>
    <div class="editor">
      ${siteReview ? `<div class="form-main">
        <section class="review"><h2>Confirme o destaque</h2><p>Reveja a imagem e o texto em português e inglês. Depois de confirmar, o exemplo apresenta a nova versão.</p></section>
        <div class="form-actions">${button("Voltar à edição", { action: "site-back", style: "quiet", symbol: "left" })}${button("Publicar no exemplo", { action: "site-save", style: "primary", symbol: "check" })}</div>
      </div>` : `<form data-form="content">
        <section class="form-section"><h2>Texto e imagem</h2><div class="fields">
          ${field("site-title", "Título", entry.title, { required: true, wide: true, attributes: 'maxlength="65"' })}
          ${field("site-description", "Texto", entry.description, { type: "textarea", required: true, wide: true, attributes: 'maxlength="210"' })}
          ${field("site-image", "Imagem", siteDraft.image, { choices: Object.entries(servicePhotos).map(([key, value]) => [key, value[1]]), wide: true })}
          ${field("site-alt", "Descrição da imagem", entry.alt, { required: true, wide: true, hint: "Descreva a imagem para quem usa leitor de ecrã.", attributes: 'maxlength="125"' })}
        </div></section>
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Rever publicação", { style: "primary", type: "submit", end: "right" })}</div>
      </form>`}
      <section class="preview" id="site-preview" aria-label="Pré-visualização do destaque">${sitePreview()}</section>
    </div>
  `, siteReview ? linkCrumb("Site público", "#conteudo") : "");
}

function updateContentForm(form) {
  const data = new FormData(form);
  siteDraft[view.language] = { title: data.get("site-title"), description: data.get("site-description"), alt: data.get("site-alt") };
  siteDraft.image = data.get("site-image");
  document.querySelector("#site-preview").innerHTML = sitePreview();
  document.querySelector("#site-status").textContent = JSON.stringify(siteDraft) === JSON.stringify(model.site) ? "Versão publicada no exemplo" : "Rascunho pendente";
}

function otherAction(action, trigger) {
  const { value } = trigger.dataset;
  if (action === "booking-back") {
    bookingDraft.step = "choose";
    render(true);
  } else if (action === "booking-save") {
    saveBooking();
  } else if (["previous-week", "next-week", "demo-week"].includes(action)) {
    view.week = action === "demo-week" ? demoWeek : shiftDate(view.week, action === "previous-week" ? -7 : 7);
    render();
    main.querySelector(`[data-action="${action}"]`).focus();
  } else if (action === "confirm-session") {
    model.confirmed.push(value);
    render(true);
    notify("Sessão confirmada na demonstração.");
  } else if (action === "schedule-back") {
    scheduleDraft.step = "edit";
    render(true);
  } else if (action === "schedule-save") {
    const { step, ...rule } = scheduleDraft;
    model.rules.push(rule);
    view.week = mondayFor(getSessions(rule.from, rule.until, [rule])[0].date);
    location.hash = "#agenda";
    notify("Horário criado. As sessões ficam por confirmar.");
  } else if (action === "site-language") {
    view.language = value;
    contentPage();
    main.querySelector(`[data-action="site-language"][data-value="${value}"]`).focus();
  } else if (action === "site-back") {
    siteReview = false;
    render(true);
  } else if (action === "site-save") {
    model.site = structuredClone(siteDraft);
    siteReview = false;
    render(true);
    notify("Destaque publicado na demonstração.");
  }
}

function otherSubmit(form) {
  const data = new FormData(form);
  const clean = (key) => String(data.get(key) || "").trim();
  if (form.dataset.form === "client") {
    if (!clean("dog") || !clean("owner")) {
      formError(form, "Indique os nomes do cão e do tutor.");
      return;
    }
    const original = clientById(form.dataset.client);
    const client = {
      id: original?.id || uid(), photo: original?.photo || "", dog: clean("dog"), breed: clean("breed"), age: clean("age"),
      owner: clean("owner"), email: clean("email"), phone: clean("phone"), notes: clean("notes"),
    };
    if (original) Object.assign(original, client);
    else model.clients.push(client);
    location.hash = pathForClient(client.id);
    notify("Ficha guardada na demonstração.");
  } else if (form.dataset.form === "booking") {
    captureBooking(form);
    const service = serviceById(bookingDraft.service);
    const item = service.offers.find((entry) => entry.id === bookingDraft.offer);
    const summary = bookingSummary(bookingDraft);
    if (service.workflow === "stay" && (!summary.nights || (item.format !== "unit" && summary.nights > item.units))) {
      formError(form, summary.nights ? "A estadia ultrapassa as noites incluídas neste preço." : "A data de saída deve ser posterior à data de chegada.");
      return;
    }
    if (["day", "timed"].includes(service.workflow) && !bookingDraft.session) {
      formError(form, "Escolha uma sessão disponível antes de continuar.");
      return;
    }
    if (summary.discount.error) {
      formError(form, summary.discount.error);
      return;
    }
    bookingDraft.step = "review";
    render(true);
  } else if (form.dataset.form === "schedule") {
    Object.assign(scheduleDraft, {
      service: clean("schedule-service"), name: clean("schedule-name"), days: data.getAll("schedule-day").map(Number),
      from: clean("schedule-from"), until: clean("schedule-until"), start: clean("schedule-start"), end: clean("schedule-end"),
      capacity: Number(data.get("schedule-capacity")),
    });
    const draft = scheduleDraft;
    const days = diffDays(draft.from, draft.until);
    if (!draft.name || !draft.days.length || days < 0 || days > 365 || draft.start >= draft.end) {
      formError(form, "Indique um nome, pelo menos um dia da semana, datas num período até um ano e uma hora de fim posterior ao início.");
      return;
    }
    if (!getSessions(draft.from, draft.until, [draft]).length) {
      formError(form, "Nenhum dos dias escolhidos ocorre nesse período. Ajuste os dias ou as datas.");
      return;
    }
    draft.step = "review";
    render(true);
  } else if (form.dataset.form === "content") {
    updateContentForm(form);
    if (["pt", "en"].some((lang) => Object.values(siteDraft[lang]).some((value) => !value.trim()))) {
      formError(form, "Preencha o título, o texto e a descrição da imagem nos dois idiomas.");
      return;
    }
    siteReview = true;
    render(true);
  }
}
