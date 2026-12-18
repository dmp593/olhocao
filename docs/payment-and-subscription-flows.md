# Pagamentos, subscrições e documentos fiscais

Este documento descreve as regras que não podem ser inferidas apenas a partir
dos ecrãs. A Easypay movimenta dinheiro, o TOConline emite documentos fiscais e
o OlhóCão mantém o estado operacional e o histórico imutável que liga ambos.

## Regras fundamentais

1. A receção grava cada notificação financeira de forma durável. A cada
   minuto, `process_easypay_webhooks --limit 50` consulta a API da Easypay
   e valida a referência, o valor, a moeda e a captura.
2. A aplicação guarda a referência e a marca de início antes de enviar uma
   operação. Se o prestador não responder, procura e valida a operação anterior
   antes de novo envio. Uma chave de idempotência, por si só, não garante que o
   prestador impeça outra cobrança. Quando não há confirmação suficiente, o
   movimento fica por verificar.
3. Confirmar dinheiro, emitir o documento e enviar email são efeitos
   independentes. Uma falha no TOConline ou SMTP nunca reverte um pagamento.
4. Reservas, tentativas, contratos, ciclos, movimentos de crédito e eventos
   financeiros não são apagados. Correções usam novos estados, reembolsos e
   notas de crédito.
5. Uma nota de crédito só é emitida depois de a Easypay confirmar o reembolso.
   Um pedido pendente ou falhado ainda não alterou fiscalmente a venda.
6. O backoffice nunca abre o checkout em nome do cliente. Numa operação
   assistida, envia o link alojado por email.

## Reembolsos por Multibanco

Para pagamentos pontuais, Single SPG devolve à conta de origem sem pedir IBAN.
CHECKDIGIT e FILE exigem dados bancários para a transferência SEPA. O OlhóCão
não recolhe IBAN. Use `EASYPAY_PAYMENT_METHODS=CC,MBW` para novas ligações até
confirmar Single SPG na conta a utilizar.
[Métodos de pagamento da Easypay](https://docs.easypay.pt/pt/docs/guides/payment-methods).

Na sandbox da loja, simule um pagamento Multibanco e confirme a captura.
Peça o reembolso na ficha da reserva e confirme a conclusão na Easypay e a
emissão da nota de crédito na empresa fiscal de teste. Perante uma recusa,
verifique o motivo, a captura, o valor e os pedidos anteriores em Pagamentos
antes de repetir. Uma recusa por si só não identifica o produto Multibanco.
[Passos do teste na sandbox](deployment.md#multibanco-e-reembolsos).

## Reserva de hotel

```text
reserva pendente
  -> criar/reutilizar link SINGLE
  -> cliente paga
  -> webhook ou reconciliação consulta a Easypay
  -> tentativa paga + reserva paga
  -> FR pendente no TOConline
  -> confirmação por email
```

O hotel contabiliza alojamento e extras em EUR. O mínimo para pagar online
é 0,50 € no total depois do desconto, pelo que várias noites ou extras
podem atingir o mínimo em conjunto. Se o total ficar abaixo desse valor,
o cliente pode corrigir a seleção ou retirar o cupão antes de criar a reserva.
Uma promoção que cubra um preço positivo ou uma cortesia confirmada
explicitamente pela equipa pode resultar num total de 0,00 €.

Preços noutra moeda ficam fora da seleção. Se uma reserva antiga tiver
linhas noutra moeda, novas ligações ficam bloqueadas para revisão. A
reconciliação de cobranças já iniciadas continua a consultar as tentativas
guardadas, preservando o histórico.

- Só pode existir uma tentativa `pending` por reserva.
- Um link ainda válido é reutilizado. Uma nova tentativa só é criada depois
  de confirmar que a anterior já não pode cobrar.
- A aplicação só apresenta ou envia por email ligações HTTPS dos domínios
  Easypay permitidos para o ambiente configurado. No hotel, o email inicial é
  enviado pela aplicação depois de validar a ligação. Uma falha de email
  mantém disponível a mesma ligação na reserva.
- Quando a criação devolve uma ligação em falta ou inválida, a tentativa fica
  a aguardar verificação. Se a resposta inclui o identificador do link, este
  é guardado para recuperar a ligação correta ou confirmar o pagamento.
- Abrir a página da reserva, a página de pagamento ou o endereço anterior
  `verify/` apenas apresenta o estado guardado. O tutor ou o colaborador
  com acesso à reserva pode pedir uma consulta à Easypay em **Verificar
  estado do pagamento**, no máximo uma vez por minuto por reserva.
- Uma rejeição clara permite seguir o percurso de retoma. Se faltar uma
  resposta conclusiva, a recuperação procura a ligação anterior pela referência
  guardada e confirma valor, moeda e destino antes de reutilizá-la.
- Um prazo ultrapassado pode continuar a aguardar confirmação, por exemplo
  com uma referência Multibanco pendente. Um movimento só aparece como
  expirado depois de ser possível fechar a tentativa.
- Uma notificação de captura falhada e verificada é registada sem confirmar a
  reserva. O cliente pode tentar novamente em segurança.
- Uma captura recebida depois do cancelamento não reabre a reserva: emite a FR
  da cobrança real e solicita automaticamente o reembolso total.
- Uma captura recebida depois de a data inicial já ter passado também não
  confirma a estadia: a cobrança é documentada e reembolsada integralmente.
- Alterar o preço desativa primeiro o link anterior. Uma captura tardia nesse
  link obsoleto não confirma a reserva e entra em reembolso automático.
- Uma segunda captura para uma reserva já paga é marcada como duplicada e
  reembolsada integralmente. Não cria uma segunda nota de crédito contra a FR
  original, porque essa segunda captura não originou essa FR.
- Quando a Easypay já mostra a primeira captura como integralmente
  reembolsada, a tentativa fica sinalizada para revisão financeira e fiscal.
  Essa consulta não confirma a reserva nem solicita outro reembolso.
- A aplicação regista o trabalho de pós-pagamento na mesma transação que
  regista a captura. O reconciliador retoma a preparação dos extras, a
  faturação, os avisos e o reembolso de uma cobrança tardia se o processo
  terminar antes de concluir essas ações. Um webhook repetido pode retomar
  trabalho pendente e os efeitos concluídos mantêm o registo original.

O cancelamento elegível de uma reserva paga usa a percentagem de reembolso
guardada quando a reserva é criada e mostrada antes do pagamento. O valor por
omissão é 85%. As reservas antigas sem percentagem guardada usam o valor
atual de `HOTEL_REFUND_PERCENTAGE`.
Se a chamada falhar, a reserva permanece cancelada e o reembolso fica
recuperável. A nota de crédito proporcional é emitida apenas depois da
confirmação final do reembolso.

Cada cão só pode ocupar as mesmas noites numa reserva confirmada ou numa
reserva pendente com retenção válida, independentemente da oferta. O dia de
saída pode coincidir com o de entrada noutra estadia. A capacidade e a
disponibilidade do cão são verificadas ao alterar datas e ao confirmar a
captura. Um reagendamento conserva o preço e respeita os limites da estadia
gravados no evento de aplicação da promoção, incluindo a última noite
elegível. Nas reservas antigas sem esse evento, a alteração mantém o desconto
sem aplicar retroativamente os limites atuais da promoção.

Nos reembolsos de packs, avulsos e ciclos de subscrição, uma rejeição
definitiva do pedido fica em revisão manual. As tarefas automáticas não
repetem esse POST. A Gestão apresenta o valor e a referência originais para
revisão e confirmação de uma nova tentativa no mesmo registo. Uma submissão
de resultado incerto continua a ser recuperada por consulta à captura.
Reembolsos com identificador confirmado continuam a ser conciliados.

Na Gestão de uma reserva, um reembolso com identificador Easypay em estado
`failed` permite rever o montante, a referência e o motivo da nova tentativa.
A submissão só avança depois de confirmar a falha e verificar os reembolsos da
captura na Easypay. Conserva o movimento, o montante reservado e o identificador
original, e regista a nova tentativa com referência própria. Um timeout ou uma
interrupção deixa a tentativa para consulta pelo `retry_easypay_refunds`. Se o
prestador apresentar estados incompatíveis ou movimentos sem correspondência,
a Gestão sinaliza revisão financeira e bloqueia novas submissões desse
reembolso.

O cliente só pode reagendar ou cancelar dentro da política comercial. Um
colaborador pode ultrapassar essa janela numa exceção operacional, mas a ação
fica no histórico da reserva. Nem o cliente nem o colaborador podem alterar ou
cancelar uma reserva com pagamento contestado: primeiro é obrigatória a revisão
financeira. Reservas canceladas nunca voltam a apresentar ações de pagamento,
mesmo que exista um URL antigo na tentativa.

## Packs de ATL ou treino

Um pack usa um link `SINGLE`. Depois de uma captura validada:

1. o contrato fica ativo;
2. é criado um movimento positivo no ledger com chave idempotente;
3. a FR fica pendente para o TOConline;
4. as reservas de sessões consomem movimentos negativos.

O saldo é calculado pelos movimentos. Um cancelamento de sessão até ao limite
de antecedência guardado na compra repõe um crédito do pack elegível. Um
cancelamento tardio antes da sessão mantém o crédito consumido. Uma falha de
pagamento mantém o contrato por ativar e o saldo intacto.

O aviso de ativação fica registado na mesma transação que a confirmação do
pagamento. Em avulsos flexíveis, o `maintain_activities` também recupera a
entrega operacional quando o processo termina logo após confirmar a cobrança.
O `retry_payment_notifications` aguarda essa entrega antes de enviar o aviso.

Se a equipa pedir um reembolso com revogação explícita do acesso, a
confirmação da Easypay cancela as sessões futuras ainda por iniciar, liberta as
vagas e retira os créditos restantes. O histórico regista cada cancelamento.
Sessões já iniciadas e compras de extras independentes mantêm o seu estado.
Os extras que ainda precisam de entrega ou confirmação ficam assinalados no
histórico de gestão da compra original.

O portal e a página de retorno mostram o estado da compra, o cão, o valor
acordado e as ações disponíveis. Esta informação também se aplica a avulsos e
extras. Só o tutor pode abrir a ligação de pagamento ainda utilizável ou pedir
uma verificação manual. A verificação consulta a Easypay e reutiliza a compra
existente, sem criar um pagamento. Pode ser pedida uma vez por minuto por compra.

O prazo da ligação condiciona a apresentação do botão de pagamento. Se a
Easypay criou um pagamento Multibanco e este ainda aguarda confirmação,
a compra e o desconto ficam reservados depois desse prazo. Um link
`FINALIZED` por si só não confirma o pagamento. A compra é ativada após uma
captura verificada, ou encerrada após a confirmação de que o pagamento e as
capturas associadas terminaram sem cobrança.

## Subscrições de ATL ou treino

A subscrição é criada na Easypay com montante e frequência congelados no
snapshot da compra. O acesso só é ativado por um `subscription_capture` bem
sucedido que também tenha uma captura bem sucedida na consulta à API.
O portal distingue um cartão autorizado da confirmação da primeira cobrança.

Cada captura cria um `SubscriptionCycle` imutável com o seu ID de captura,
período, valor, método e FR. Uma falha cria um ciclo falhado e nunca concede um
novo período. Se ainda existir um período anteriormente pago, esse acesso é
preservado até à respetiva data final e o erro fica imediatamente visível à
gestão. Depois dessa data, o contrato fica em `past_due`: o acesso termina, mas
o mandato recorrente continua identificado e impede uma segunda subscrição
acidental.

Por cão, só pode existir uma subscrição aberta por tipo dinâmico de catálogo.
O nome comercial não participa nesta regra. GOLD, Premium ou FreePass são
apenas nomes. O tipo e o nível comprados ficam congelados em
`catalog_type_reference` e `catalog_level_reference`; uma sessão restrita aceita
os níveis relacionados explicitamente em `ActivitySession.eligible_levels`.

Estados administrativos:

- `suspended` interrompe cobranças futuras e bloqueia o acesso. As reservas
  feitas ficam registadas.
- `cancel_at_period_end` interrompe a renovação e mantém o acesso já pago se este
  ainda estiver disponível.
- `cancelled` termina o acesso de imediato. Liberta lugares de reservas de
  sessões futuras e preserva ciclos, sessões passadas e histórico. Os extras
  comprados à parte mantêm o próprio estado e podem exigir seguimento. Um
  eventual reembolso é tratado separadamente.
- O bloqueio de acesso é operacional e mantém o calendário de cobranças.
- A reativação agendada programa a cobrança no prestador. O acesso regressa
  após a próxima captura confirmada.

Ao suspender, terminar, parar renovações ou agendar a retoma, o OlhóCão guarda
primeiro a ação pedida. O estado local só muda após consultar a Easypay e
confirmar o resultado para a mesma referência. Repetir o pedido mantém a
operação original. Enquanto esta aguarda confirmação, as outras ações de
cobrança ficam indisponíveis. Para retirar uma retoma já agendada, volte a
suspender a subscrição.

Se a resposta se perder, a tarefa `maintain_activities` verifica a operação antes
de reenviar. A retoma conserva a data escolhida e só é reenviada se a Easypay
ainda confirmar a cobrança inativa e a data estiver no futuro. Na gestão, reveja
as operações assinaladas na Easypay e use **Sincronizar com a Easypay**. Uma
retoma sinalizada para revisão que continue inativa é encerrada ao sincronizar.
Para retomar depois, agende explicitamente uma nova data. Uma
renovação paga antes do cancelamento conserva o acesso até ao fim do período
se o contrato ainda estiver aberto. Se já fechou e o período ficou por
disponibilizar, a aplicação solicita o reembolso sem reabrir a subscrição.

O bloqueio e a reposição de acesso exigem um motivo e criam eventos de auditoria.
Estas ações controlam a utilização do serviço; nunca editam o contrato comprado,
uma captura, um ciclo ou um documento fiscal. O Django admin é manutenção
técnica; a equipa gere estas exceções nas páginas próprias do backoffice.

Uma captura inesperada depois de cancelamento, fim ou suspensão é documentada e
reembolsada automaticamente sem restaurar acesso. O administrador pode ainda
pedir reembolsos parciais por ciclo; o valor de uma repetição tem de ser igual
ao pedido original para preservar a idempotência.

A confirmação de uma compra avulsa ou de um pack consulta o detalhe da captura.
Um reembolso externo parcial ou de montante incerto fica pendente de revisão
em **Gestão → Pagamentos**, com o valor da cobrança e os identificadores que a
Easypay confirmou. O cliente vê a indicação de revisão. Esse evento não concede
novo acesso nem gera um novo reembolso ou documento automático. Antes de pedir
outro reembolso, a aplicação compara os reembolsos da captura com os pedidos já
registados, preservando o saldo disponível para parciais conhecidas.

## Chargebacks e disputas

Uma notificação de chargeback também não é aceite como prova isolada. O sistema
consulta a Easypay pelo ID da captura e valida o ID, a referência ao pagamento e
o total disputado antes de alterar estado.

- Hotel: a tentativa e a reserva ficam `payment_disputed`; alterações,
  cancelamentos e novas ações de pagamento ficam bloqueados para revisão.
- Pack: os créditos e a FR histórica não são alterados, mas o acesso operacional
  é bloqueado.
- Subscrição: o ciclo fica `disputed` e o acesso é bloqueado. Se o contrato
  ainda aceitar renovações, a aplicação tenta pará-las no prestador. O
  encerramento concluído ou agendado continua em vigor e a disputa fica ligada
  ao contrato original. Se não for possível parar remotamente, o erro permanece
  destacado para intervenção administrativa.
- Uma reentrega do mesmo evento é idempotente e não duplica eventos.
- Um chargeback não emite automaticamente uma nota de crédito. É uma disputa
  bancária, não uma confirmação de reembolso fiscal; a regularização deve ser
  decidida e documentada pela gestão.

O administrador pode restaurar acesso após investigação, com motivo obrigatório
e evento de auditoria imutável. Restaurar acesso não altera nem elimina a
transação, o ciclo, a FR ou o chargeback.

## Recuperação de falhas

Os jobs são deliberadamente repetíveis:

| Comando | Recupera |
| --- | --- |
| `process_easypay_webhooks --limit 50` | valida e processa as notificações Generic Easypay persistidas, a cada minuto |
| `reconcile_hotel_payments` | confirma tentativas pendentes, ligações por verificar e fechos de pagamentos do hotel, e processa notificações pendentes como redundância |
| `retry_easypay_refunds` | reembolsos de hotel falhados e webhooks finais perdidos |
| `maintain_activities` | expiração, FR de atividades, reembolsos/capturas pendentes e NC |
| `retry_toconline_documents` | FR e NC de reservas em falta |
| `retry_payment_notifications --limit 25` | confirmações de hotel, ativações, avisos de cobranças inesperadas, recibos de ciclos e avisos de cancelamento ou reagendamento de sessões em fila |
| `sync_toconline_catalog` | projeções de catálogo pendentes ou divergentes |
| `sync_toconline_customers` | clientes fiscais pendentes |

O webhook HTTPS autentica a conta por Basic Auth, valida o formato **Generic**
e a referência local, e devolve 200 depois de gravar a notificação financeira.
São guardados apenas os identificadores da operação, o estado recebido e a
data. A confirmação financeira continua a depender da consulta à Easypay feita
pelo job. A autorização simples pode ser consultada durante o pedido HTTP sem
ativar a compra. O job retoma notificações interrompidas, espaça as novas
tentativas e sinaliza falhas persistentes em **Gestão → Pagamentos**.

Uma resposta de criação de reembolso sem ID requer averiguação da operação
anterior. Um reembolso com ID fica pendente e é consultado pelo job se o webhook
final não chegar. A recuperação usa os identificadores persistidos e só envia
novo pedido quando tem confirmação suficiente.

Os jobs de documentos filtram por capturas confirmadas e o próprio serviço de
faturação volta a validar captura, referência de compra e montante. Registos
pendentes, gratuitos ou falhados nunca são enviados automaticamente ao
TOConline como vendas pagas.

Uma resposta estruturada de validação HTTP 422 ao pedido de criação de uma FR
ou NC aparece em **Gestão → Pagamentos → Rejeições de validação do TOConline**.
Confirme no TOConline que a referência não tem documento emitido,
corrija a causa e registe a revisão com o identificador da rejeição, o motivo
e um administrador ativo. No motivo, registe a evidência da revisão sem
copiar dados de clientes nem mensagens do prestador.

```bash
python manage.py retry_rejected_fiscal_document --rejection 123 --administrator gestor --reason "Referência verificada no TOConline e série corrigida" --confirm-not-issued
```

O comando pesquisa novamente a referência externa e associa um documento
existente apenas após o validar. Se a pesquisa válida estiver vazia, a revisão
autoriza um único envio com a referência, o montante e a afetação fiscal
originais. A revisão, o responsável e a tentativa ficam no histórico. Se a
consulta falhar, pode repetir o comando com os mesmos dados de revisão. Quando
o resultado da escrita é incerto, os jobs apenas procuram o documento
existente. Uma nova rejeição explícita gera um novo identificador de revisão.

O job de email usa as intenções de envio registadas no processamento dos
pagamentos. Antes de enviar, verifica o estado atual, incluindo cancelamento,
reembolso, acesso, destinatário e disponibilidade do recibo. Uma confirmação
que deixou de ser válida é encerrada. Uma falha temporária deixa o envio
pendente. O job de email não reprocessa pagamentos nem emite documentos.

O idioma no momento da primeira submissão fica guardado por tentativa de
pagamento de hotel e por compra de atividade. A Easypay recebe o código
`PT` ou `EN`. Reutilizar ou reenviar o mesmo link mantém esse idioma. As
confirmações, ativações, avisos ao cliente e recibos de todos os ciclos da
subscrição usam o idioma guardado, mesmo perante webhooks e jobs em outro
idioma. As compras antigas sem essa informação e os avisos à equipa usam o
idioma base configurado no site. A confirmação no ecrã de uma compra
assistida mantém o idioma da sessão do colaborador.

Os comandos escrevem contagens em stdout e detalhes em logs estruturados. A
operação deve alertar por logs `ERROR`, por estados `failed` persistentes e por
jobs que deixem de executar; uma falha isolada recuperável pode não terminar o
comando com erro.

## Testes e limite de validação local

Os testes Django usam adaptadores falsos deterministas para validar máquinas de
estado, idempotência, concorrência, autorização e falhas externas. Os testes
Playwright validam os percursos completos do browser sem contactar prestadores.

Antes de produção é obrigatória uma aceitação real no sandbox da Easypay e na
empresa de testes do TOConline: pagamento por cada método ativo, captura
falhada, reentrega de webhook, subscrição inicial e renovação, cancelamento,
reembolso parcial/total, FR, NC e download dos PDFs. Só o prestador consegue
provar credenciais, permissões e contratos reais de resposta.
