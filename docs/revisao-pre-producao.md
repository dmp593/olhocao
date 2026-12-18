# Revisão de pré-produção do Olhó Cão

**12 de dezembro de 2026.** A abertura de cobranças depende da validação das
contas, do webhook HTTPS e da configuração fiscal no ambiente final. O [guia
da gestão](gestao/mapa.html) reúne os percursos e a lista de verificações.

## Verificação local de 13 de dezembro de 2026

A demo na porta `8001` funciona offline com dados e montantes fictícios.
Continuam por validar a configuração final e a entrega real das notificações
Generic ao endereço HTTPS final. [Guia da demo local](demo-local.md)

- **Preços.** Numa cópia local, os preços alterados na Gestão para a Estadia
  familiar e o pack de ATL refletiram-se nas páginas dos serviços, em Preços
  e numa nova revisão da compra. Em ambos os percursos, outra alteração
  antes do pagamento exigiu rever o montante, incluindo quando havia desconto.
- **Django.** Foram descobertos 1094 testes por motor. Foram omitidos 19 em
  SQLite e um em MariaDB 11.8. Os restantes passaram.
- **Playwright.** Dos 90 testes base, passaram 84 em cada um de Chrome e
  Chromium, com seis condicionais. Em Firefox e WebKit passaram 83 em cada,
  com sete condicionais. Os cenários condicionais usaram
  bases separadas para a demo rica, a lotação reduzida e o catálogo de
  alojamento vazio. A simulação de toque por CDP correu apenas em Chrome e
  Chromium.
- **Firefox.** Dois timeouts de navegação em `/hotel/` numa execução adicional
  não se reproduziram em 100 aberturas nem na repetição da seleção completa.
  Nessa repetição passaram 19 testes e dois dependiam de outras bases de teste.
- **Acessibilidade e layout.** As verificações não detetaram ocorrências em
  1152 combinações, com 96 pares de página e perfil em quatro configurações
  e três motores. A amostra cobriu português e inglês, temas claro e escuro,
  larguras de 320 a 1440 px e texto até 200%.

## O que ficou confirmado em dezembro

- **Sandbox pública da Easypay.** O reembolso integral do pack retirou os
  cinco créditos. No hotel, o cancelamento elegível devolveu 85% do valor
  pago. A primeira cobrança e a renovação de uma subscrição foram devolvidas
  após a desativação. Também se verificaram a recusa de cartão e os estados
  pendente e anulado em Multibanco.
- **Notificações Generic reconstituídas em HTTPS local.** Sem identificação,
  receberam HTTP 401; autenticadas com Basic, receberam HTTP 200, incluindo a
  repetição. Após parar o servidor, o processamento confirmou o pagamento pela
  API da Easypay de teste. Não houve entrega externa real ao webhook local; a
  entrega pelo prestador no endereço HTTPS final ainda está por validar.
- **Catálogo TOConline.** A consulta autenticada devolveu 18 artigos. Duas
  sincronizações em memória e a associação de artigos aos quatro tipos
  operacionais preservaram um único registo por artigo.

### Emissão fiscal na empresa de demonstração do TOConline

A aplicação emitiu três faturas-recibo (FR) e três notas de crédito (NC) com
dados fictícios isolados, reconstruídos a partir das operações da sandbox
confirmadas pela API da Easypay.

| Operação | FR | NC |
| --- | ---: | ---: |
| Pack por MB WAY, de 6,00 € com 10% de desconto | 5,40 € | 5,40 € (integral) |
| Hotel, de 4,00 € mais 2,00 € de extra com 10% de desconto | 5,40 € | 4,59 € (3,06 € + 1,53 €) |
| Ciclo de renovação da subscrição por cartão | 5,50 € | 5,50 € (integral) |

No hotel ficaram 0,81 € após o reembolso. O reprocessamento em novas bases em
memória recuperou os seis documentos por referência sem novos envios. O
titular abriu os seis PDFs em Documentos com os valores corretos e cada NC
ligada à respetiva FR. Uma conta alheia recebeu HTTP 404 em todos os pedidos.
Os dois PDFs do pack devolveram `Cache-Control: private, no-store`.

Foram feitas 816 verificações automáticas em Chrome, Firefox e WebKit, com
136 combinações de página e perfil em seis configurações. Cobriram português
e inglês, temas claro e escuro, larguras de 320 a 1440 px e texto a 200%, sem
falhas no axe, cortes, transbordos ou sobreposições detetados. Os ensaios
incluíram HTTPS com Gunicorn e `DEBUG=off`.

Os 57 testes Playwright passaram em cada navegador, Chrome, Chromium,
Firefox e WebKit, num total de 228 execuções sem falhas. A bateria Django
registou 1041 testes por motor, sem falhas. Foram omitidos 19 no SQLite por
dependerem de bloqueios e um no MariaDB por ser específico de SQLite. Estas
verificações não cobrem todos os cenários reais. Em MariaDB, seis pedidos
OAuth concorrentes fizeram uma só renovação do token TOConline.

A instalação limpa sem Docker foi verificada. As migrações a partir de
`main` correram em MariaDB e SQLite com dados fictícios. Falta validar a
atualização e a recuperação sobre uma cópia dos dados reais.

## O que falta antes da abertura

1. **Configurar as contas finais.** Preencher as quatro variáveis Easypay
   `EASYPAY_ACCOUNT_ID`, `EASYPAY_API_KEY`, `EASYPAY_WEBHOOK_USERNAME` e
   `EASYPAY_WEBHOOK_PASSWORD`. Confirmar os métodos disponíveis.
   [Configuração e segredos](deployment.md#1-segredos-e-configuração)
2. **Ligar as notificações.** Configure **Generic** no backoffice da Easypay
   com autenticação Basic e o endereço HTTPS público. A receção grava a
   notificação. Agende `process_easypay_webhooks --limit 50` a cada minuto
   para confirmar o pagamento pela API. Verifique a entrega e o processamento.
   [Integrações](deployment.md#4-integrações) e [tarefas agendadas](deployment.md#5-jobs)
3. **Validar a configuração fiscal antes de ativar cobranças.** Confirmar o
   acesso OAuth à empresa final e a série de FR e NC. Fazer os ensaios de
   emissão e consulta dos PDFs numa empresa e série autorizadas para testes.
   Reservar os registos fiscais de produção para transações efetivas. Para
   ativar Multibanco, confirmar **Single SPG** com a Easypay e testar
   manualmente uma captura e um reembolso numa conta habilitada.
   [Multibanco e reembolsos](deployment.md#multibanco-e-reembolsos)
4. **Preparar a operação.** Testar a restauração e as migrações numa cópia
   dos dados reais, com MariaDB 11.8 e `mysqlclient`. Confirmar a entrega de
   um email por SMTP e os alertas da Gestão.
   [Instalação sem Docker](deployment.md#servidor-sem-docker)

5. **Publicar os documentos legais.** No ambiente revisto faltavam os Termos e
   Condições e a Política de Privacidade em vigor. Publique o texto aprovado
   em português e inglês, confirme as datas, abra as páginas públicas e corra
   `check_legal_documents` depois das migrações.
   [Documentos legais](deployment.md#documentos-legais)

## Registo histórico de 28 e 29 de novembro de 2026

A revisão de novembro identificou problemas na instalação e nas restrições
de concorrência em MariaDB, na recuperação de documentos e na sincronização
de clientes fiscais, que passaram a ter validações próprias. Nessa altura,
foram emitidos e descarregados documentos de teste no TOConline. A revisão
também corrigiu problemas de navegação por teclado, tradução e apresentação
do carrossel. O ensaio Easypay de dezembro está registado acima.

[Regras de pagamentos e recuperação](payment-and-subscription-flows.md)
