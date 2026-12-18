"use strict";

const promoKinds = {
  stay: ["Estadia de hotel", "Desconto sobre as noites elegíveis."],
  unit: ["Compra avulsa", "Exemplo: um dia de ATL ou uma aula de treino."],
  pack: ["Pack", "Aplica-se à compra do conjunto de utilizações."],
  subscription: ["Subscrição", "Aplica-se aos ciclos deste contrato, incluindo as renovações."],
  extra: ["Extra numa reserva", "Aplica-se ao extra que foi acrescentado."],
};
const demoPromotions = [
  { id: "bemvindo", name: "Primeira visita", code: "BEMVINDO10", kind: "percent", value: 10, contexts: ["stay", "unit", "pack"], active: true, perCustomer: 1 },
  { id: "atl-mensal", name: "Plano ATL", code: "ATLPLANO", kind: "fixed", value: 10, contexts: ["subscription"], product: "atl", active: true },
  { id: "banho-hotel", name: "Banho no hotel", code: "BANHOPLUS", kind: "percent", value: 15, contexts: ["extra"], product: "grooming", host: "hotel", active: true },
];
let discountDraft = null;

function promotions() {
  model.promotions ||= structuredClone(demoPromotions);
  return model.promotions;
}

function routeDiscounts(id) {
  if (!id) discountsPage();
  else if (id === "novo") discountEditor();
  else {
    const promo = promotions().find((item) => item.id === id);
    if (promo) discountEditor(promo);
    else missing("descontos");
  }
}

function promoValue(promo) {
  return promo.kind === "percent" ? new Intl.NumberFormat("pt-PT").format(promo.value) + "%" : currency(promo.value);
}

function promoUses(id, client = "") {
  return model.bookings.filter((item) => item.promotion === id && (!client || item.client === client)).length;
}

function discountsPage() {
  const title = "Descontos";
  layout("descontos", title, `
    ${heading(title, "Gira códigos promocionais, as condições e os limites de utilização.", button("Novo desconto", { href: "#descontos/novo", style: "primary", symbol: "plus" }))}
    <section class="directory extras-directory" aria-label="Códigos promocionais">
      <div class="column-row column-labels" aria-hidden="true"><span>Código promocional</span><span>Desconto</span><span>Onde se aplica</span><span></span></div>
      ${promotions().map((promo) => `<article class="column-row data-row" aria-label="${escape(promo.name)}">
        <div class="cell col-subject"><a class="title-text" href="#descontos/${promo.id}">${escape(promo.name)}</a><small>${escape(promo.code)} · ${promo.active ? "Ativo" : "Inativo"}</small></div>
        <div class="cell col-price"><span class="price">${promoValue(promo)}</span></div>
        <div class="cell col-extra-destinations"><small>${promo.contexts.map((key) => promoKinds[key][0]).join(", ")}</small></div>
        <div class="row-action">${button("Editar", { href: "#descontos/" + promo.id, style: "quiet", end: "right", attrs: `aria-label="Editar desconto ${escape(promo.name)}"` })}</div>
      </article>`).join("")}
      <div class="directory-foot"><span>${quantities(promotions().length, "código")}</span>${button("Simular numa reserva", { href: "#clientes/lua/reserva", style: "quiet", end: "right" })}</div>
    </section>
    <section class="panel discount-note"><h2>Ajuste manual de uma reserva</h2><p>Para uma exceção individual, abra a reserva de hotel pendente e escolha «Ajustar preço final». A equipa indica o motivo e o ajuste fica no histórico da reserva.</p></section>
  `);
}

function discountEditor(promo) {
  if (!discountDraft || discountDraft.id !== (promo?.id || "new")) {
    discountDraft = {
      id: promo?.id || "new", name: "", code: "", kind: "percent", value: "", contexts: [], active: true, review: false, ...structuredClone(promo || {}),
    };
  }
  const draft = discountDraft;
  const title = draft.review ? "Rever desconto" : promo ? "Editar desconto" : "Novo desconto";
  const productChoices = [["", "Todos os serviços"]].concat(model.services.map((item) => [item.id, item.name]));
  const hostChoices = [["", "Qualquer serviço principal"]].concat(model.services.filter((item) => item.id !== extrasBucket).map((item) => [item.id, item.name]));
  const crumbs = linkCrumb("Descontos", "#descontos");
  layout("descontos", title, `
    ${heading(title, promo ? promo.name : "Defina o código que o tutor pode usar na compra.")}
    <div class="edit-wrap">
      ${draft.review ? `<div class="form-main">
        <section class="review">
          <h2>Código ${escape(draft.code)}</h2>
          <div class="summary-total"><strong>${promoValue(draft)}</strong><span>Desconto sobre as linhas elegíveis</span></div>
          <dl class="info-list">
            <div><dt>Onde se aplica</dt><dd>${draft.contexts.map((key) => promoKinds[key][0]).join(", ")}</dd></div>
            ${draft.product ? `<div><dt>Serviço que recebe desconto</dt><dd>${escape(serviceById(draft.product).name)}</dd></div>` : ""}
            ${draft.host ? `<div><dt>Serviço principal da reserva com extras</dt><dd>${escape(serviceById(draft.host).name)}</dd></div>` : ""}
            <div><dt>Disponibilidade do código</dt><dd>${promoDates(draft.start, draft.end)}</dd></div>
            ${draft.serviceStart || draft.serviceEnd ? `<div><dt>Datas elegíveis do serviço</dt><dd>${promoDates(draft.serviceStart, draft.serviceEnd)}</dd></div>` : ""}
            ${draft.limit || draft.perCustomer || draft.minimum ? `<div><dt>Condições</dt><dd>${[draft.limit && quantities(draft.limit, "utilização", "utilizações") + " no total", draft.perCustomer && quantities(draft.perCustomer, "utilização", "utilizações") + " por cliente", draft.minimum && currency(draft.minimum) + " de subtotal elegível"].filter(Boolean).join(" · ")}</dd></div>` : ""}
          </dl>
          ${draft.contexts.includes("subscription") ? '<p class="notice">O valor contratado fica registado para todos os ciclos da subscrição. Alterações à promoção valem para novas compras.</p>' : ""}
        </section>
        <div class="form-actions">${button("Voltar à edição", { action: "discount-back", style: "quiet", symbol: "left" })}${button(promo ? "Guardar desconto" : "Criar desconto", { action: "discount-save", style: "primary", symbol: "check" })}</div>
      </div>` : `<form data-form="discount">
        <section class="form-section"><h2>Código e valor</h2><div class="fields">
          ${field("discount-name", "Nome da campanha", draft.name, { wide: true, required: true, attributes: 'maxlength="80"' })}
          ${field("discount-code", "Código promocional", draft.code, { wide: true, required: true, attributes: 'maxlength="40" autocapitalize="characters"' })}
          ${field("discount-kind", "Tipo de desconto", draft.kind, { choices: [["percent", "Percentagem"], ["fixed", "Valor em euros"]] })}
          ${field("discount-value", draft.kind === "percent" ? "Percentagem (%)" : "Valor (€)", draft.value, { type: "number", required: true, attributes: `min="0.01" max="${draft.kind === "percent" ? 100 : 99999}" step="0.01" inputmode="decimal"` })}
        </div></section>
        <section class="form-section"><h2>Onde se pode usar?</h2>
          <div class="choice-list">${Object.entries(promoKinds).map(([key, [label, note]]) => choice("discount-context", key, label, note, draft.contexts.includes(key))).join("")}</div>
          <div class="fields">
            ${field("discount-product", "Serviço que recebe o desconto", draft.product || "", { choices: productChoices, wide: true })}
            ${field("discount-host", "Serviço principal quando se desconta um extra", draft.host || "", { choices: hostChoices, wide: true, hint: "Opcional. Exemplo: desconto no banho apenas quando incluído numa reserva de hotel." })}
          </div>
        </section>
        <section class="form-section"><h2>Período e limites</h2><div class="fields">
          ${field("discount-start", "Código válido desde", draft.start, { type: "date" })}
          ${field("discount-end", "Código válido até", draft.end, { type: "date" })}
          ${field("discount-limit", "Utilizações no total", draft.limit, { type: "number", attributes: 'min="1" step="1"' })}
          ${field("discount-customer", "Utilizações por cliente", draft.perCustomer, { type: "number", attributes: 'min="1" step="1"' })}
          ${field("discount-minimum", "Subtotal elegível mínimo (€)", draft.minimum, { type: "number", attributes: 'min="0.01" step="0.01"', wide: true })}
        </div></section>
        <section class="form-section"><details ${draft.serviceStart || draft.serviceEnd ? "open" : ""}><summary>Restringir pelas datas do serviço</summary>
          <p class="note">Disponível para estadias e extras com data. Todas as noites da estadia devem caber no intervalo.</p><div class="fields">
            ${field("discount-service-start", "Primeiro dia elegível", draft.serviceStart, { type: "date" })}
            ${field("discount-service-end", "Último dia elegível", draft.serviceEnd, { type: "date" })}
          </div></details></section>
        ${promo ? `<section class="form-section"><div class="section-head"><div><h2>Estado</h2><p>${promo.active ? "Ativo nas compras elegíveis" : "Inativo para novas compras"}</p></div>${button(promo.active ? "Desativar código" : "Ativar código", { action: "discount-toggle", attrs: `data-value="${promo.id}"` })}</div></section>` : ""}
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: "#descontos", style: "quiet" })}${button("Rever desconto", { style: "primary", type: "submit", end: "right" })}</div>
      </form>`}
      <aside class="panel"><h2>Testar um código</h2><p>A demonstração usa 14 de dezembro de 2026 como data de compra. Pode experimentar o código no resumo de uma reserva.</p><p><a class="inline-link" href="#clientes/lua/reserva">Abrir reserva de exemplo</a></p></aside>
    </div>
  `, crumbs);
}

function promoDates(start, end) {
  if (start && end) return shortDate.format(dayDate(start)) + " a " + pretty.format(dayDate(end));
  if (start) return "A partir de " + pretty.format(dayDate(start));
  if (end) return "Até " + pretty.format(dayDate(end));
  return "Sem datas definidas";
}

function submitDiscount(form) {
  const data = new FormData(form);
  const draft = discountDraft;
  const clean = (key) => String(data.get("discount-" + key) || "").trim();
  Object.assign(draft, {
    name: clean("name"), code: clean("code").toUpperCase(), kind: clean("kind"), value: Number(clean("value")),
    contexts: data.getAll("discount-context"), product: clean("product"), host: clean("host"),
    start: clean("start"), end: clean("end"), minimum: Number(clean("minimum")),
    limit: Number(clean("limit")), perCustomer: Number(clean("customer")),
    serviceStart: clean("service-start"), serviceEnd: clean("service-end"),
  });
  if (!draft.name || !/^[A-Z0-9_-]+$/.test(draft.code) || promotions().some((item) => item.id !== draft.id && item.code === draft.code)) {
    formError(form, "Indique um nome e um código único com letras, números, hífen ou sublinhado.");
  } else if (!draft.contexts.length || (draft.host && !draft.contexts.includes("extra"))) {
    formError(form, "Escolha pelo menos um tipo de compra. A restrição pelo serviço principal aplica-se a extras.");
  } else if ((draft.start && draft.end && draft.start > draft.end) || (draft.serviceStart && draft.serviceEnd && draft.serviceStart > draft.serviceEnd)) {
    formError(form, "A data final deve ser igual ou posterior à inicial.");
  } else if ((draft.serviceStart || draft.serviceEnd) && draft.contexts.some((key) => !["stay", "extra"].includes(key))) {
    formError(form, "Use datas de serviço apenas com estadias ou extras com data.");
  } else {
    draft.review = true;
    render(true);
  }
}

function discountAction(action, trigger) {
  if (action === "discount-back") {
    discountDraft.review = false;
    render(true);
  } else if (action === "discount-save") {
    const { review, id, ...draft } = discountDraft;
    const existing = promotions().find((item) => item.id === id);
    if (existing) Object.assign(existing, draft);
    else promotions().push({ id: uid(), ...draft });
    location.hash = "#descontos";
    notify("Desconto guardado na demonstração.");
  } else if (action === "discount-toggle") {
    const promo = promotions().find((item) => item.id === trigger.dataset.value);
    const verb = promo.active ? "Desativar" : "Ativar";
    showDialog(verb + " o código " + promo.code + "?", "A alteração aplica-se a novas compras. Os contratos e reservas anteriores mantêm as condições registadas.", verb + " código", () => {
      promo.active = !promo.active;
      discountDraft.active = promo.active;
      render(true);
      notify("Disponibilidade do código atualizada.");
    }, promo.active);
  } else if (action === "apply-discount") {
    captureBooking(trigger.closest("form"));
    const feedback = document.querySelector("#discount-feedback");
    if (!bookingDraft.promoCode) {
      feedback.textContent = "Indique um código promocional.";
      feedback.hidden = false;
      return;
    }
    refreshBookingDiscount();
  }
}

function quoteBookingDiscount(draft, service, item, subtotal, extras) {
  if (!draft.promoCode) return { amount: 0, cycle: 0 };
  const promo = promotions().find((entry) => entry.code === draft.promoCode);
  if (!promo?.active) return { error: "Este código promocional está indisponível." };
  if ((promo.start && demoWeek < promo.start) || (promo.end && demoWeek > promo.end)) return { error: "Este código está fora da data de validade." };
  if ((promo.limit && promoUses(promo.id) >= promo.limit) || (promo.perCustomer && promoUses(promo.id, draft.client) >= promo.perCustomer)) {
    return { error: "Este código atingiu o limite de utilizações." };
  }
  const stay = service.workflow === "stay";
  const firstDay = stay ? draft.arrival : draft.session?.split(":")[1];
  const lastDay = stay && draft.departure ? shiftDate(draft.departure, -1) : firstDay;
  const principal = { key: "principal", service: service.id, channel: stay ? "stay" : item.format, cents: Math.round(subtotal * 100) };
  const addOns = extras.map((extra) => ({ key: extra.key, service: extra.key.split(":")[0], channel: "extra", cents: Math.round(extra.price * 100) }));
  const lines = stay ? [principal, ...addOns] : [principal, ...addOns].filter((line) => line.key === (draft.promoPurchase || "principal"));
  const eligible = lines.filter((line) => line.cents > 0 && promo.contexts.includes(line.channel) &&
    (!promo.product || line.service === promo.product) &&
    (!promo.host || line.channel !== "extra" || service.id === promo.host) &&
    (!promo.serviceStart || (firstDay && firstDay >= promo.serviceStart)) &&
    (!promo.serviceEnd || (lastDay && lastDay <= promo.serviceEnd)));
  const eligibleAmount = eligible.reduce((sum, line) => sum + line.cents, 0);
  if (!eligibleAmount) return { error: "Este código não se aplica à compra selecionada." };
  if (promo.minimum && eligibleAmount < Math.round(promo.minimum * 100)) return { error: "O código exige " + currency(promo.minimum) + " em linhas elegíveis." };
  const cents = Math.min(eligibleAmount, Math.round(promo.kind === "percent" ? eligibleAmount * promo.value / 100 : promo.value * 100));
  const selectedTotal = lines.reduce((sum, line) => sum + line.cents, 0) - cents;
  if (selectedTotal < 50 && (!stay || selectedTotal > 0)) return { error: "O valor fica abaixo do mínimo aceite para pagamento online. Contacte a equipa." };
  const cycle = !stay && item.format === "subscription" && eligible.includes(principal) ? cents / 100 : 0;
  return { promo, amount: cents / 100, cycle };
}

function refreshBookingDiscount() {
  const summary = bookingSummary(bookingDraft);
  document.querySelector("#booking-summary").innerHTML = summary.body;
  const feedback = document.querySelector("#discount-feedback");
  feedback.textContent = summary.discount.error || (summary.discount.promo ? "Código aplicado." : "");
  feedback.hidden = !feedback.textContent;
}
