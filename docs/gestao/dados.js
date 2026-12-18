"use strict";

const assets = "../../assets/";
const servicePhotos = {
  hotel: ["hotel-stay.webp", "Hotel"],
  atl: ["park-play.webp", "ATL"],
  treino: ["training.webp", "Treino"],
  grooming: ["grooming.webp", "Banhos e grooming"],
  enriquecimento: ["enrichment.webp", "Enriquecimento"],
  transporte: ["transport.webp", "Transporte"],
};
const workflows = {
  stay: ["Estadia", "O tutor escolhe as datas de chegada e saída.", "noite"],
  day: ["Dia completo", "O tutor escolhe um dia com lugares disponíveis.", "dia"],
  timed: ["Sessão com hora", "O tutor escolhe uma das sessões da agenda.", "sessão"],
  flexible: ["Data a combinar", "A equipa combina a marcação com o tutor.", "serviço"],
};
const formats = {
  unit: "Preço avulso",
  pack: "Pack pré-pago",
  subscription: "Subscrição",
};
const visibility = {
  public: ["No site", "Os tutores podem encontrar o serviço no site."],
  team: ["Só equipa", "A equipa pode incluir o serviço em reservas."],
  paused: ["Pausado", "Sem novas reservas enquanto estiver pausado."],
};
const weekDays = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"];
const fullDays = ["Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"];
const demoWeek = "2026-12-14";
const offer = (id, name, price, format = "unit", units = 1, vat = 23, variant = "") => ({
  id, name, price, format, units, vat, variant, period: "month",
});
const seed = {
  services: [
    { id: "hotel", name: "Hotel canino", photo: "hotel", workflow: "stay", state: "public", cancellation: 168, extras: ["grooming:banho"], offers: [
      offer("interior", "Canil interior", 26, "unit", 1, 23, "Alojamento interior"),
      offer("suite", "Suite individual", 38, "unit", 1, 23, "Suite"),
    ] },
    { id: "atl", name: "ATL canino", photo: "atl", workflow: "day", state: "public", cancellation: 24, extras: ["enriquecimento:farejo"], offers: [
      offer("dia", "Dia avulso", 17),
      offer("pack", "Pack de 5 sessões", 75, "pack", 5),
      offer("mensal", "Plano mensal", 136, "subscription", 8),
    ] },
    { id: "treino", name: "Treino e obediência", photo: "treino", workflow: "timed", state: "public", cancellation: 48, extras: [], offers: [
      offer("aula", "Aula em grupo", 30, "unit", 1, 23, "Grupo"),
      offer("pack", "Pack de 4 aulas", 105, "pack", 4, 23, "Grupo"),
    ] },
    { id: "grooming", name: "Banhos e grooming", photo: "grooming", workflow: "flexible", state: "public", cancellation: 24, extras: [], offers: [
      offer("banho", "Banho e secagem", 22),
      offer("grooming", "Banho e corte", 35),
    ] },
    { id: "enriquecimento", name: "Enriquecimento", photo: "enriquecimento", workflow: "flexible", state: "team", cancellation: 24, extras: [], offers: [
      offer("farejo", "Jogos de faro", 12),
    ] },
  ],
  clients: [
    { id: "lua", dog: "Lua", breed: "Border Collie", age: 4, photo: "border-collie.webp", owner: "Inês Martins", email: "ines.martins@example.com", phone: "", notes: "Dar espaço na chegada. Fica mais tranquila depois de uns minutos de passeio." },
    { id: "bento", dog: "Bento", breed: "Golden Retriever", age: 6, photo: "golden-retriever.webp", owner: "Pedro Silva", email: "pedro.silva@example.com", phone: "", notes: "Usa o próprio peitoral." },
    { id: "nala", dog: "Nala", breed: "Pastor Branco Suíço", age: 3, photo: "white-shepherd.webp", owner: "Mariana Costa", email: "mariana.costa@example.com", phone: "", notes: "" },
    { id: "milo", dog: "Milo", breed: "Cão de Água Português", age: 2, photo: "", owner: "Rita Ferreira", email: "rita.ferreira@example.com", phone: "", notes: "" },
  ],
  rules: [
    { id: "atl-manha", name: "ATL canino", service: "atl", days: [0, 1, 2, 3, 4], from: demoWeek, until: "2027-01-15", start: "08:30", end: "18:30", capacity: 12 },
    { id: "treino-grupo", name: "Treino em grupo", service: "treino", days: [1, 3, 5], from: demoWeek, until: "2027-01-15", start: "10:00", end: "11:00", capacity: 6 },
    { id: "grooming-manha", name: "Banhos e grooming", service: "grooming", days: [2, 4], from: demoWeek, until: "2027-01-15", start: "15:00", end: "17:00", capacity: 4 },
  ],
  confirmed: ["atl-manha:2026-12-14", "treino-grupo:2026-12-15", "atl-manha:2026-12-16", "grooming-manha:2026-12-16"],
  bookings: [
    { id: "R-102", client: "lua", service: "atl", serviceName: "ATL canino", offerName: "Dia avulso", dateLabel: "14 de dezembro, 08:30", session: "atl-manha:2026-12-14", total: 17 },
    { id: "R-103", client: "bento", service: "treino", serviceName: "Treino e obediência", offerName: "Aula em grupo", dateLabel: "15 de dezembro, 10:00", session: "treino-grupo:2026-12-15", total: 30 },
    { id: "R-104", client: "nala", service: "atl", serviceName: "ATL canino", offerName: "Dia avulso", dateLabel: "16 de dezembro, 08:30", session: "atl-manha:2026-12-16", total: 17 },
  ],
  site: {
    image: "atl",
    pt: {
      title: "Dias felizes para o seu cão",
      description: "Brincar, aprender e descansar ao seu ritmo. Conheça o ATL do Olhó Cão.",
      alt: "Cães a brincar no recinto exterior do Olhó Cão",
    },
    en: {
      title: "Happy days for your dog",
      description: "Play, learn and rest at their own pace. Discover Olhó Cão's dog daycare.",
      alt: "Dogs playing in Olhó Cão's outdoor area",
    },
  },
};
