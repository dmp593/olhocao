# Demo local diária

A demo em `http://127.0.0.1:8001/` usa uma base SQLite com seis tutores e nove cães fictícios. Inclui reservas de hotel passadas e futuras, um check-in hoje, packs e mensalidades, sessões, pedidos de serviço, cancelamentos, estornos e descontos. As datas acompanham o dia em que se gera a base. As imagens do site vêm dos ficheiros do projeto.

## Preparar e arrancar

```sh
.venv/bin/python -m scripts.refresh_demo_database --check
```

Este comando constrói e valida uma base temporária. Para instalar a demo, pare o servidor e outros processos que usem a base local. Corra os dois comandos abaixo na raiz do projeto.

```sh
.venv/bin/python -m scripts.refresh_demo_database --install
.venv/bin/python -m scripts.refresh_demo_database --serve
```

A instalação guarda a base anterior no caminho `.backup/olhocao-sqlite-…/db.sqlite3` indicado pelo comando. Para repô-la, pare a demo e copie a base de segurança de volta para `db.sqlite3` com permissões `0600`.

A demo instalada guarda os ficheiros enviados na pasta privada `.demo/daily/media/`, excluída do Git e do Docker. Os ficheiros continuam disponíveis após reiniciar o servidor. A instalação e a reposição da base deixam essa pasta intacta, para que as bases da demo restauradas encontrem os ficheiros. As demos temporárias usam uma pasta própria descartável.

O servidor lê a base marcada apenas no ambiente isolado. O envio de correio fica em memória e as ligações externas ficam bloqueadas. Os documentos de exemplo incluem a indicação **Sem valor fiscal**.

## Repetir as verificações de browser

Com as dependências Python e Node instaladas e a porta `8765` livre, corra `npm run test:e2e:fixtures` na raiz do projeto. O Playwright prepara três bases temporárias separadas para a demo diária, o hotel com lotação reduzida e o catálogo de alojamento vazio. Cada base é eliminada ao terminar o respetivo conjunto de testes. A demo instalada na porta `8001` conserva a sua base e pode continuar aberta.

## Contas

Na página de login da demo diária, abra **Contas de teste** abaixo do cartão de login e escolha **Preencher** para o cenário que quer explorar. Depois de confirmar o utilizador e a palavra-passe, use **Iniciar sessão**. O servidor local da demo carrega este painel, que inclui a conta sem cães e a conta com os documentos de exemplo.

| Utilizador | Palavra-passe | Cenário |
| --- | --- | --- |
| `e2e-admin` | `e2e-admin-password` | Administração |
| `e2e-operator` | `e2e-operator-password` | Operação e calendário |
| `e2e-customer` | `test-password-123` | Dois cães, reserva #1 pendente, fatura-recibo e nota de crédito de exemplo |
| `demo-ines` | `demo-tutor-password` | Reserva com dois cães, mensalidade e pedidos de banho |
| `demo-miguel` | `demo-tutor-password` | Estadia em curso, histórico de treino e pagamento falhado |
| `demo-rita` | `demo-tutor-password` | Estorno, mensalidade cancelada e reserva com pagamento falhado |
| `demo-tiago` | `demo-tutor-password` | Ligação de pagamento expirada e mensalidade expirada |
| `demo-sem-caes` | `demo-tutor-password` | Tutor sem cães ou compras |

Com `e2e-customer`, a secção [Pagamento da reserva #1](http://127.0.0.1:8001/hotel/bookings/1/#booking-payment-title) mostra a tentativa pendente. Os documentos podem ser descarregados no portal do tutor. Para comparar ofertas, o ATL tem dia avulso a 15,00 € e pack de cinco a 49,90 €, o treino custa 69,00 € por mês e o banho custa 24,50 €.

A Gestão tem três pedidos de contacto fictícios, um lido e dois por ler.

Cada opção de hotel tem duas vagas na demo. A reserva #4 da Inês ocupa as duas vagas da Estadia familiar durante três noites, a partir de 12 dias após a geração da base. Para testar uma reserva com dois cães, use a conta `demo-miguel` e escolha uma data quatro semanas depois da geração da demo.

## Descontos e confirmação

| Código | Cenário de teste |
| --- | --- |
| `PATAS10` | Numa nova reserva de hotel, aplique 10% ao rever o preço. |
| `ATL5` | Na compra do pack de cinco dias de ATL, aplique um desconto de 5 €. Fica ativo até 23 dias após a geração da demo. |
| `INVERNO5` | Numa nova reserva de hotel, tente aplicar o código expirado. |
| `BANHO5` | Com a conta `demo-ines`, tente aplicar o código a um banho avulso. A campanha começa 10 dias após a geração da demo. |

O passo de confirmação permite abrir os termos e a política de privacidade fictícios. Os dois exemplos também aparecem no editor **Documentos legais** da Gestão. A compra de serviços e a revisão da reserva assinalam que o pagamento está desligado na demo. Os novos pagamentos dependem de um prestador externo indisponível neste modo. Use os cenários já preenchidos para explorar pagamentos, estornos e documentos de exemplo.
