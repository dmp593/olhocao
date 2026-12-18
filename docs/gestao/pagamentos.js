"use strict";

const paymentExamples = [
  {
    id: "hotel-cancelado",
    name: "Estadia cancelada",
    method: "Hotel · Pagamento pontual",
    status: "Reembolso parcial",
    tone: "public",
    amount: 4.59,
    breakdown: [["Alojamento", 4], ["Extra", 2], ["Desconto (10%)", -0.60], ["Total pago", 5.40], ["Devolvido (85%)", 4.59], ["Valor retido", 0.81]],
    event: "O cancelamento elegível deu origem a um reembolso de 85%. A Easypay confirmou a devolução.",
    team: "Confirme o valor devolvido na ficha da reserva e a nota de crédito em Pagamentos.",
    customer: "Pode consultar o cancelamento e os documentos na área pessoal.",
    documents: [["Fatura-recibo", 5.40], ["Nota de crédito", 4.59]],
  },
  {
    id: "pack-reembolsado",
    name: "Pack de 5 sessões",
    method: "Pack · MB WAY",
    status: "Reembolso total",
    tone: "public",
    amount: 5.40,
    breakdown: [["Preço do pack", 6], ["Desconto (10%)", -0.60], ["Total pago", 5.40], ["Devolvido", 5.40]],
    event: "A Easypay confirmou o reembolso total. A equipa escolheu revogar o acesso restante e o pack perdeu as cinco utilizações.",
    team: "Confira na compra o reembolso e a revogação do acesso.",
    customer: "Pode consultar a nota de crédito na área pessoal.",
    documents: [["Fatura-recibo", 5.40], ["Nota de crédito", 5.40]],
  },
  {
    id: "renovacao-paga",
    name: "Renovação do plano de treino",
    method: "Subscrição · Cartão",
    status: "Pago",
    tone: "public",
    amount: 5.50,
    breakdown: [["Total pago neste ciclo", 5.50]],
    event: "A renovação foi paga. Depois, o cliente parou a renovação. O plano mantém-se disponível até ao fim do período pago.",
    team: "Na ficha da subscrição, confira a data de fim do acesso e o movimento deste ciclo.",
    customer: "Pode usar o plano até essa data e consultar a fatura-recibo na área pessoal.",
    documents: [["Fatura-recibo", 5.50]],
  },
  {
    id: "hotel-pendente",
    name: "Estadia por confirmar",
    method: "Hotel · Multibanco",
    status: "A aguardar pagamento",
    tone: "pending",
    amount: 5.40,
    event: "A reserva está pendente. A Easypay ainda pode confirmar o pagamento.",
    team: "Acompanhe a tentativa na reserva e mantenha a mesma referência enquanto estiver válida.",
    customer: "Pode pagar com os dados da tentativa em curso até ao prazo indicado.",
  },
  {
    id: "pack-recusado",
    name: "Compra de pack recusada",
    method: "Pack · Cartão",
    status: "Recusado",
    tone: "private",
    amount: 5.40,
    attention: true,
    event: "A Easypay confirmou a recusa. O pack continua por ativar.",
    team: "Abra a compra e confirme a falha. A ficha indica se é possível retomar o pagamento.",
    customer: "Se a compra ainda puder ser paga, pode retomá-la na área pessoal.",
  },
  {
    id: "hotel-expirado",
    name: "Pagamento de estadia expirado",
    method: "Hotel · Multibanco",
    status: "Expirado",
    tone: "private",
    amount: 5.40,
    event: "O prestador confirmou que a referência expirou sem cobrança. A retenção da estadia é libertada.",
    team: "Confirme o estado da reserva e a disponibilidade das datas antes de preparar outra tentativa.",
    customer: "Pode verificar se as datas continuam disponíveis e iniciar nova reserva, se necessário.",
  },
  {
    id: "hotel-em-revisao",
    name: "Prazo de pagamento ultrapassado",
    method: "Hotel · Multibanco",
    status: "Aguarda confirmação",
    tone: "pending",
    amount: 5.40,
    attention: true,
    event: "Passou o prazo, mas ainda falta confirmação do prestador sobre a tentativa original.",
    team: "Confirme o estado com a Easypay antes de emitir outra referência. Se a reserva tiver sido cancelada, reveja uma eventual captura tardia.",
    customer: "Deve aguardar a confirmação da equipa antes de voltar a pagar.",
  },
];

function routePayments(id, source) {
  if (!id || id === "atencao") {
    paymentsPage(id === "atencao");
    return;
  }
  const example = paymentExamples.find((item) => item.id === id);
  if (example) paymentDetail(example, source === "atencao");
  else missing("pagamentos");
}

function paymentsPage(attention) {
  const examples = attention ? paymentExamples.filter((item) => item.attention) : paymentExamples;
  const attentionCount = paymentExamples.filter((item) => item.attention).length;
  layout("pagamentos", "Pagamentos", `
    ${heading("Pagamentos", "Demonstração de consulta com operações fictícias.")}
    <section class="directory payments-directory" aria-label="Movimentos de demonstração">
      <div class="toolbar payment-filters">
        <div class="segments" role="group" aria-label="Filtrar movimentos">
          <a href="#pagamentos"${!attention ? ' aria-current="true"' : ""}>Todos</a>
          <a href="#pagamentos/atencao"${attention ? ' aria-current="true"' : ""}>Requer atenção <span class="numeric">${attentionCount}</span></a>
        </div>
      </div>
      <div class="payment-columns column-labels" aria-hidden="true"><span>Movimento</span><span>Estado</span><span>Montante</span><span></span></div>
      <ul class="payment-list" role="list">
        ${examples.map((item) => {
          const route = "#pagamentos/" + item.id + (attention ? "/atencao" : "");
          return `<li class="payment-columns payment-row data-row">
            <div class="cell"><span class="title-text">${escape(item.name)}</span><small>${escape(item.method)}</small></div>
            <div class="cell payment-row-status">${statusChip(item.tone, item.status)}</div>
            <strong class="price">${currency(item.amount)}</strong>
            <div class="row-action">${button("Ver", { href: route, style: "quiet", end: "right", attrs: `aria-label="Ver ${escape(item.name)}"` })}</div>
          </li>`;
        }).join("")}
      </ul>
    </section>
  `);
}

function paymentDetail(item, attention) {
  const back = attention ? "#pagamentos/atencao" : "#pagamentos";
  const breakdown = item.breakdown || [["Montante da tentativa", item.amount]];
  layout("pagamentos", item.name, `
    ${heading(item.name, item.method + " · Demonstração", button("Voltar aos movimentos", { href: back, symbol: "left" }))}
    <div class="detail-grid payment-detail">
      <section class="panel payment-context" aria-labelledby="payment-context-title">
        <div class="section-head"><h2 id="payment-context-title">O que aconteceu</h2>${statusChip(item.tone, item.status)}</div>
        <p>${escape(item.event)}</p>
        <dl class="payment-next">
          <div><dt>Equipa</dt><dd>${escape(item.team)}</dd></div>
          <div><dt>Cliente</dt><dd>${escape(item.customer)}</dd></div>
        </dl>
      </section>
      <div class="stack">
        <section class="panel" aria-labelledby="payment-amounts-title">
          <h2 id="payment-amounts-title">Valores</h2>
          <dl class="payment-lines">${breakdown.map(([label, amount]) => `
            <div><dt>${escape(label)}</dt><dd class="numeric">${currency(amount)}</dd></div>
          `).join("")}</dl>
        </section>
        <section class="panel" aria-labelledby="payment-documents-title">
          <h2 id="payment-documents-title">Documentos</h2>
          ${item.documents ? `<dl class="payment-lines">${item.documents.map(([label, amount]) => `
            <div><dt>${escape(label)}</dt><dd class="numeric">${currency(amount)}</dd></div>
          `).join("")}</dl>` : '<p>Ainda sem documentos fiscais.</p>'}
          <p class="payment-guide"><a class="inline-link" href="mapa.html#documentos-fiscais">Onde consultar os documentos no portal</a></p>
        </section>
      </div>
    </div>
  `, linkCrumb("Pagamentos", back));
}
