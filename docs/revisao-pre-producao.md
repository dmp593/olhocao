# Revisão de entrega do OlhóCão

Revisão local e testes de integração realizados em 28 e 29 de novembro de 2026.

**Decisão de entrega.** A demonstração ao cliente pode avançar. A abertura de cobranças depende de um ensaio completo com a Easypay sandbox e da confirmação de que os jobs de reconciliação correm no ambiente de destino.

## O produto visto pelo cliente

O tutor escolhe um serviço do centro canino, regista o cão e reserva uma estadia ou uma atividade. No hotel indica datas, cuidados e extras. Nas atividades pode comprar sessões avulsas, packs ou subscrições e usar o saldo nas sessões disponíveis. A área de cliente reúne reservas, pagamentos e documentos. A equipa tem um backoffice para gerir catálogo, preços, descontos, capacidade, reservas assistidas e reembolsos.

A distinção mais importante na apresentação ao cliente é entre **comprar um pack** e **reservar um lugar numa sessão**. Vale a pena demonstrar os dois passos seguidos. O site define os preços e as condições contratadas. A Easypay cobra e o TOConline emite os documentos.

## Falhas encontradas e corrigidas

| Impacto | Evidência e correção |
|---|---|
| Dupla cobrança ou subscrição incompatível | Em MariaDB 11.8 falharam os testes que exigem a rejeição de duas tentativas pendentes na mesma reserva e de duas subscrições abertas incompatíveis. O Django avisou que dez restrições condicionais seriam ignoradas. As novas migrações usam índices únicos que a MariaDB aplica. Acrescentámos este motor à configuração de CI. |
| Instalação interrompida | A criação de raiz da tabela de configuração do site falhava com o erro MariaDB 1901. A chave fixa da configuração deixou de depender de auto-incremento. Verificámos uma instalação limpa e a atualização de uma cópia da base SQLite existente. |
| Fatura inacessível | A chamada de impressão sem os parâmetros do documento devolvia HTTP 500. Com os parâmetros, o ERP devolvia um caminho de descarga que o adaptador rejeitava. Corrigimos os dois pontos e descarregámos os PDFs da fatura e da nota de crédito. |
| Pack pago sem fatura | Se o ERP falhasse até à expiração do pack, o job deixava de tentar emitir a fatura. A seleção passou a usar a captura confirmada e o tipo contratado. O teste cobre um pack que expira durante a própria execução do job. |
| Produto impossibilitado de sincronizar | O SDK interpretava o código fiscal alfanumérico OC-P como número. A publicação de produtos preserva agora o código no pedido autenticado. O serviço e o produto QA foram encontrados pelo código no ERP após a escrita. |
| Atualização do contribuinte errado | Após uma pesquisa por NIF sem resultado, uma coincidência de email ou telefone podia selecionar um cliente com outro NIF. A sincronização agora interrompe essa associação e regista a falha para revisão. |
| Carrossel difícil de operar | O primeiro slide dependia de JavaScript para aparecer, os links dos slides invisíveis continuavam acessíveis e o código recriava os indicadores em inglês. Corrigimos a apresentação inicial, a interação por teclado e toque, a tradução e a rotação em modo de movimento reduzido. A 320 px, o texto e a ação passaram a dispor de toda a largura útil. |
| Traduções ausentes numa imagem limpa | O repositório inclui o catálogo português em texto. O build Docker passa a compilá-lo e a incluí-lo na imagem final. Confirmámos a tradução dentro da imagem. |

## O que os testes externos demonstraram

- O TOConline aceitou autenticação, leitura de catálogo e sincronização de um cliente fictício com os campos de faturação do registo preenchidos. Confirmámos o email relendo a ficha no ERP. Um ensaio com NIF e telefone vazios recebeu HTTP 403. Perfis históricos incompletos precisam de revisão antes de serem sincronizados.
- Publicámos e relemos o serviço `OC-S-QA-20261128` e o produto `OC-P-QA-20261128`.
- Para a referência `OLHOCAO-QA-20261128-1839`, o ERP criou a **FR 2025/44** de **1,00 €** e a **NC 2025/4** de **1,00 €**, associada à FR. A pesquisa pela referência encontrou os documentos. Obtivemos PDFs com 85 165 e 84 522 bytes. Estes são registos persistentes do ambiente de teste. O prefixo de série 2025 foi atribuído pelo ERP a documentos datados de 2026.
- A aplicação integrou a Easypay em substituição do Stripe. No ambiente disponível faltam as credenciais de conta, API e autenticação do webhook. O cliente interrompe o pedido antes de o enviar. Os testes locais exercitam captura, notificações repetidas, falhas e reembolsos com fornecedores simulados. A FR e a NC de teste foram emitidas diretamente pelo adaptador do ERP.

## O que falta antes de aceitar dinheiro

1. **Cobrar e devolver na Easypay sandbox.** A partir do checkout do site, seguir uma reserva até ao pagamento confirmado por webhook, à emissão e ao PDF no portal do titular. Reentregar a notificação e confirmar a contagem de documentos. Reembolsar e conferir valor, nota de crédito e referência à venda. Para lançar subscrições, validar também autorização, renovação e cancelamento no fornecedor.
2. **Confirmar o ambiente de destino.** Validar a série fiscal, a configuração dos webhooks e o agendamento dos comandos de sincronização, faturação e reembolso. Uma verificação HTTP de prontidão só confirma acesso à base de dados. Verificar a execução dos jobs e a idade do documento pendente mais antigo.
3. **Ensaiar as migrações sobre uma cópia dos dados do cliente.** Se já existirem duplicados numa MariaDB que ignorava as restrições antigas, a criação de um índice único poderá falhar. Rever esses registos com o responsável pela faturação antes da migração.
4. **Verificar o catálogo se ultrapassar uma página do ERP.** O adaptador pede até 1 000 serviços e produtos por lista, e a reconciliação marca como ausentes os itens que não vieram na resposta. Um catálogo paginado precisa de leitura integral antes dessa decisão. Este risco resulta da leitura do código.
5. **Confirmar os formatos dos dados fiscais.** O registo aceita NIF e telefone como texto. O percurso externo validado usou um NIF português de teste e telefone com dígitos. Testar também os formatos internacionais aceites pelo negócio antes de os anunciar.

## Verificações locais

Os 395 testes Django cobrem, entre outros casos, notificações repetidas, capturas divergentes, descontos, documentos pendentes, notas de crédito, recuperação de falhas e autorização de acesso. Os 19 percursos Playwright passaram em Chrome, incluindo navegação pública, reserva de hotel, gestão de catálogo, acesso por papel, mudança de língua e interação com o carrossel em português. A primeira página foi também observada a 320, 390 e 1 280 px.

O lint e a formatação passaram no código da aplicação. O Django confirmou a consistência das migrações. Foi construída uma imagem Docker local. A publicação em produção, a entrega real de emails, o agendamento dos jobs e a operação em PostgreSQL ficaram fora dos resultados demonstrados.

## Fotografias

Foram substituídas as 12 fotografias editoriais usadas no site. O conjunto passou de 2 367 001 para 1 337 353 bytes. Logótipo, bandeiras, ícones e ficheiros carregados por clientes foram tratados como identidade e dados do produto. A imagem antiga slide-01.png não tem referências nos templates ou no conteúdo inicial.

O ImageGen integrado produziu as seguintes cenas com luz natural, cores quentes discretas e sem texto. Os seis serviços têm composição horizontal com o cão ao centro. Os três retratos são quadrados. As imagens das fichas da equipa ilustram a especialidade de cada profissional.

| Destino | Cenas usadas na geração |
|---|---|
| [Serviços](../assets/images/services/) | Cão a correr no parque, spaniel no banho, treino com sinal de mão, cão em repouso numa cama, beagle com tapete olfativo e retriever em transportadora. |
| [Retratos](../assets/images/testimonials/) | Border collie, pastor-branco-suíço e golden retriever, ao ar livre. |
| [Equipa](../frontoffice/static/frontoffice/about-us/trainers/) | Obediência com cão de água, reforço com recompensa e salto de agility. |

Referências técnicas do fornecedor consultadas durante o diagnóstico. [Documentos de venda](https://api-docs.toconline.pt/apis/vendas/documentos-de-venda) e [descarga de PDF](https://api-docs.toconline.pt/apis/vendas/descarregar-pdf-de-documentos-de-venda).
