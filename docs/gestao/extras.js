"use strict";

const extrasBucket = "extras-personalizados";
let extraDraft = null;
let suspendedEditor = null;

function availableDestinations(sourceId) {
  return model.services.filter((item) => item.id !== sourceId && item.id !== extrasBucket && item.state !== "paused");
}

function destinationsFor(key) {
  return model.services.filter((item) => item.extras.includes(key));
}

function extrasPage() {
  const title = "Extras";
  const extras = extraChoices("");
  layout("servicos", title, `
    ${heading(title, "Crie um extra e escolha em que reservas os tutores o podem adicionar.",
      button("Criar extra", { href: "#servicos/extras/novo", style: "primary", symbol: "plus" }))}
    <section class="directory extras-directory" aria-label="Extras para reservas">
      <div class="column-row column-labels" aria-hidden="true"><span>Extra</span><span>Preço</span><span>Disponível em</span><span></span></div>
      ${extras.length ? extras.map((extra) => {
        const [serviceId, offerId] = extra.key.split(":");
        const service = serviceById(serviceId);
        const destinations = destinationsFor(extra.key).map((item) => item.name);
        return `<article class="column-row data-row" aria-label="${escape(extra.name)}">
          <div class="cell service-cell col-subject">${thumb(service.photo)}<div><a class="title-text" href="#servicos/extras/editar/${extra.key}">${escape(extra.name)}</a></div></div>
          <div class="cell col-price"><span class="price">${currency(extra.price)}</span></div>
          <div class="cell col-extra-destinations cell"><small>${destinations.length ? destinations.map(escape).join(", ") : "Sem reservas associadas"}</small></div>
          <div class="row-action">${button("Editar", { href: "#servicos/extras/editar/" + serviceId + ":" + offerId, style: "quiet", end: "right", attrs: `aria-label="Editar extra ${escape(extra.name)}"` })}</div>
        </article>`;
      }).join("") : '<div class="empty"><strong>Ainda não há extras</strong><p>Crie um extra para o acrescentar a uma reserva.</p></div>'}
      <div class="directory-foot"><span>${quantities(extras.length, "extra")}</span><span>Preços com IVA incluído</span></div>
    </section>
  `, linkCrumb("Serviços e preços", "#servicos"));
}

function extraEditor(mode, key) {
  const editing = mode === "editar";
  const sourceKey = editing ? key?.split(":")[0] : extrasBucket;
  const source = serviceById(sourceKey);
  const item = editing ? source?.offers.find((entry) => entry.id === key.split(":")[1] && entry.format === "unit") : null;
  const origin = !editing ? serviceById(key) : null;
  if (editing && (!item || source.workflow !== "flexible")) {
    missing("servicos");
    return;
  }
  const routeKey = mode + "/" + (key || "");
  if (!extraDraft || extraDraft.routeKey !== routeKey) {
    extraDraft = {
      routeKey, sourceKey, itemId: item?.id || uid(), name: item?.name || "", price: item?.price ?? "", vat: item?.vat ?? 23,
      selected: item ? destinationsFor(key).map((entry) => entry.id) : origin ? [origin.id] : [],
      review: false,
    };
  }
  const { review, selected } = extraDraft;
  const title = review ? "Rever extra" : editing ? "Editar extra" : "Criar extra";
  const available = availableDestinations(sourceKey);
  const back = origin ? pathForService(origin.id) + "/editar/extras" : "#servicos/extras";
  const crumbs = linkCrumb("Serviços e preços", "#servicos") + (origin ? linkCrumb(origin.name, pathForService(origin.id)) : linkCrumb("Extras", "#servicos/extras"));
  layout("servicos", title, `
    ${heading(title, review ? extraDraft.name : "Defina o preço e em que reservas este extra pode aparecer.")}
    <div class="edit-wrap">
      ${review ? `<div class="form-main">
        <section class="review">
          <h2>Onde vai aparecer</h2>
          ${selected.length ? `<ul class="review-list">${selected.map((id) => `<li><strong>${escape(serviceById(id).name)}</strong><small>Ao escolher os extras da reserva</small></li>`).join("")}</ul>` : "<p>O extra fica disponível para configurar mais tarde.</p>"}
        </section>
        <section class="review">
          <h2>Preço em todas as reservas</h2>
          <div class="summary-total"><strong>${currency(extraDraft.price)}</strong><span>IVA ${extraDraft.vat}% incluído</span></div>
          ${item && item.price !== extraDraft.price ? `<p class="note">Preço anterior ${currency(item.price)}. As reservas já realizadas mantêm o valor registado.</p>` : ""}
        </section>
        <div class="form-actions">${button("Voltar à edição", { action: "extra-back", style: "quiet", symbol: "left" })}${button(editing ? "Guardar extra" : "Criar extra", { action: "extra-save", style: "primary", symbol: "check", attrs: `data-origin="${origin?.id || ""}"` })}</div>
      </div>` : `<form data-form="extra">
        <section class="form-section"><h2>Nome e preço</h2><div class="fields">
          ${field("extra-name", "Nome para o tutor", extraDraft.name, { wide: true, required: true, attributes: 'maxlength="65"' })}
          ${field("extra-price", "Preço com IVA (€)", extraDraft.price, { type: "number", required: true, attributes: 'min="0" max="99999" step="0.01" inputmode="decimal"' })}
          ${field("extra-vat", "Taxa de IVA", extraDraft.vat, { choices: [[23, "23%"], [13, "13%"], [6, "6%"], [0, "0%"]] })}
        </div></section>
        <section class="form-section"><h2>Em que reservas se pode acrescentar?</h2>
          <div class="choice-list">${available.map((entry) => choice("extra-destination", entry.id, entry.name, "", selected.includes(entry.id))).join("")}</div>
        </section>
        <p class="form-error" role="alert" hidden></p>
        <div class="form-actions">${button("Cancelar", { href: back, style: "quiet" })}${button("Rever extra", { style: "primary", type: "submit", end: "right" })}</div>
      </form>`}
      <aside class="panel"><h2>Um preço por extra</h2><p>O preço aplica-se em todos os serviços escolhidos. A equipa pode combinar a data com o tutor.</p></aside>
    </div>
  `, crumbs);
}

function saveExtra(origin) {
  let source = serviceById(extraDraft.sourceKey);
  if (!source) {
    source = {
      id: extrasBucket, name: "Extras", photo: "enriquecimento", workflow: "flexible", state: "team", cancellation: 24,
      extras: [], offers: [],
    };
    model.services.push(source);
  }
  const item = source.offers.find((entry) => entry.id === extraDraft.itemId);
  if (item) Object.assign(item, { name: extraDraft.name, price: extraDraft.price, vat: extraDraft.vat });
  else source.offers.push({ ...offer(extraDraft.itemId, extraDraft.name, extraDraft.price, "unit", 1, extraDraft.vat), standalone: false });
  const key = source.id + ":" + extraDraft.itemId;
  for (const service of availableDestinations(source.id)) {
    const shouldOffer = extraDraft.selected.includes(service.id);
    service.extras = service.extras.filter((item) => item !== key);
    if (shouldOffer) service.extras.push(key);
  }
  if (origin && suspendedEditor && extraDraft.selected.includes(origin)) suspendedEditor.draft.extras.push(key);
  location.hash = origin ? pathForService(origin) + "/editar/extras" : "#servicos/extras";
  notify(item ? "Extra atualizado na demonstração." : "Extra criado na demonstração.");
}

function submitExtra(form) {
  const data = new FormData(form);
  const name = data.get("extra-name").trim();
  if (!name) {
    formError(form, "Indique o nome do extra.");
    return;
  }
  Object.assign(extraDraft, { name, price: Number(data.get("extra-price")), vat: Number(data.get("extra-vat")), selected: data.getAll("extra-destination"), review: true });
  render(true);
}
