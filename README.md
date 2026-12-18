# OlhóCão

Aplicação Django 6.1 do centro canino OlhóCão. O site gere o catálogo à venda
e as regras operacionais. A Easypay trata das ligações de pagamento, cobranças
e subscrições. O TOConline fornece artigos importados, recebe artigos criados
no site e emite documentos fiscais.

## Princípios da integração

- Em **Gestão → Serviços e preços**, a equipa configura o que se vende, como
  se reserva e o que fica público. Os artigos importados seguem o preço com
  IVA confirmado na sincronização com o TOConline. Nos artigos criados no
  site, o preço e o IVA são definidos na Gestão.
- Um artigo criado no site recebe um código reservado `OC-S-*` ou `OC-P-*`
  para a sincronização com o TOConline. Num artigo importado ou já publicado
  no TOConline, alterar o nome fiscal, o preço, o tipo fiscal ou o IVA cria
  uma nova versão com esse código e desativa localmente a anterior.
- Cada compra guarda snapshots imutáveis de nome, código, preço, moeda, IVA e
  regras contratadas. Alterações futuras nunca reescrevem uma transação antiga.
- A Easypay cria links `SINGLE`, gere subscrições recorrentes e processa
  reembolsos. O webhook Generic grava as notificações na base de dados.
  A cada minuto, `process_easypay_webhooks --limit 50` verifica as operações
  pela API da Easypay e processa os pagamentos e reembolsos confirmados.
- Nas reservas assistidas, o colaborador envia o link por email. O cliente
  abre o checkout e autoriza o pagamento.
- As tarefas agendadas sincronizam catálogo e clientes com o TOConline e
  retomam documentos fiscais pendentes.

Mais detalhe em [Arquitetura](docs/architecture.md), no
[guia do catálogo e serviços opcionais](docs/catalog-and-optional-services.md), no
[guia de pagamentos e subscrições](docs/payment-and-subscription-flows.md), no
[guia de promoções e ajustes de preço](docs/discounts-and-price-adjustments.md), no
[sistema de navegação e UI](docs/navigation-and-ui.md), no
[guia de conteúdo editável do frontoffice](docs/frontoffice-content.md), no
[roadmap de autonomia e personalização](docs/self-service-roadmap.md), no
[ADR do catálogo autoritativo](docs/adr/0003-website-catalog-authority.md) e no
[ADR da integração de pagamentos](docs/adr/0001-toconline-catalog-and-easypay-links.md).

## Desenvolvimento local

Use Python 3.13, Poetry 2.4 e Node.js apenas quando for necessário
recompilar o Tailwind CSS.

Se ainda não tiver um ficheiro `.env`, pode criá-lo a partir do exemplo. O
comando abaixo preserva a configuração existente.

```bash
if [ ! -e .env ] && [ ! -L .env ]; then
  cp -n .env.example .env
fi
poetry install
poetry run python manage.py migrate
poetry run python manage.py createsuperuser
poetry run python manage.py runserver
```

Para carregar novas fotografias públicas, o Pillow tem de estar compilado com
suporte de leitura e escrita WebP (libwebp). A aplicação mantém as dimensões
originais, aplica a orientação e remove metadados pessoais; GIF e WebP animados
conservam os fotogramas. WebP animado com orientação EXIF não normalizada deve
ser orientado antes do envio; GIF com blocos de texto também é rejeitado para
preservar a apresentação e a privacidade. Imagens demasiado grandes ou
danificadas são rejeitadas. Os limites `FRONTOFFICE_IMAGE_MAX_UPLOAD_BYTES` e `CATALOG_IMAGE_MAX_UPLOAD_BYTES`
aplicam-se ao ficheiro enviado e ao resultado.

Para compilar as traduções portuguesas após a instalação, é necessário ter GNU
gettext (incluindo `msgfmt`) disponível no `PATH`:

```bash
# macOS: brew install gettext; Debian/Ubuntu: sudo apt install gettext
poetry run python manage.py compilemessages -l pt
```

Para abrir uma **demonstração navegável da Gestão**, sem configurar `.env`:

```bash
poetry run ./scripts/start_e2e_server.sh --demo
```

Aceda a <http://127.0.0.1:8766/> e entre com `e2e-admin` / `e2e-admin-password`.
Também existem o operador `e2e-operator` / `e2e-operator-password` e o cliente
`e2e-customer` / `test-password-123`. Os nomes, preços, reservas e o código
`PATAS10` são fictícios. A demonstração inicia uma base SQLite e uma pasta de
uploads novas num diretório temporário privado; são eliminados ao parar o processo
normalmente. Cada arranque começa de novo. O servidor só escuta em `127.0.0.1`.

A demonstração e o servidor E2E usam um ambiente isolado, ignoram `.env` e
credenciais exportadas e bloqueiam ligações de saída do processo Django. Os
pagamentos e documentos são fictícios. Entre como `e2e-customer` e abra
**Documentos** para descarregar a fatura-recibo e a nota de crédito da mesma
compra de exemplo. Os dois PDFs mostram **DEMONSTRAÇÃO · SEM VALOR FISCAL**.
A demonstração usa a porta 8766 e os testes E2E usam a porta 8765.

Para trabalhar com dados fictícios persistentes na porta 8001, consulte a [demo local diária](docs/demo-local.md).

O [protótipo estático da Gestão](docs/gestao/index.html) e o respetivo
[mapa de navegação](docs/gestao/mapa.html) podem ser abertos diretamente no
navegador; não necessitam de servidor.

Para recompilar estilos:

```bash
npm ci
npm run build
```

Em alternativa, `docker compose up --build` inicia a aplicação e uma base
MariaDB apenas para desenvolvimento.

## Configuração externa

Preencha no gestor de segredos do ambiente:

- `TOCONLINE_OAUTH_CLIENT_ID`, `TOCONLINE_OAUTH_CLIENT_SECRET` e `TOCONLINE_OAUTH_REDIRECT_URI`;
- `TOCONLINE_OAUTH_BASE_URL` apenas quando o TOConline fornecer um host OAuth
  diferente de `<TOCONLINE_BASE_URL>/oauth`;
- `EASYPAY_ACCOUNT_ID` e `EASYPAY_API_KEY`;
- credenciais Basic Auth exclusivas em `EASYPAY_WEBHOOK_USERNAME` e
  `EASYPAY_WEBHOOK_PASSWORD`;
- email, base de dados, `SECRET_KEY`, hosts e origens HTTPS.

O ficheiro [.env.example](.env.example) contém a lista completa, sem segredos.
Nunca copie credenciais reais para o repositório.

Em **Developers → Configuration API 2.0 → Notifications**, configure a
notificação **Generic** da conta Easypay com o URL HTTPS final e as credenciais
Basic Auth do ambiente:

```text
POST https://www.olhocao.pt/hotel/webhooks/easypay/
Authorization: Basic <credenciais configuradas>
```

Antes de ligar os fornecedores, execute o pré-voo para o ambiente em uso.
Cada ambiente usa um ficheiro de configuração, uma base de dados e contas
próprias. O valor de `EASYPAY_ENVIRONMENT` tem de corresponder a `--mode`.

**Sandbox**, para as contas de teste.

```bash
DJANGO_ENV_FILE=/caminho/seguro/sandbox.env poetry run python manage.py check_integrations --mode sandbox
```

**Produção**, para a configuração final.

```bash
DJANGO_ENV_FILE=/caminho/seguro/production.env poetry run python manage.py check_integrations --mode production
```

O pré-voo verifica a configuração local. No sandbox, `--probe` verifica a autenticação
e a permissão de leitura da Easypay com um único GET filtrado por uma
referência aleatória. O webhook recebido, a autorização OAuth, a emissão
fiscal e o SMTP têm a sua própria validação no guia de deployment.
Se o pré-voo assinalar Multibanco (MB), siga os
[passos para confirmar Single SPG e testar o reembolso](docs/deployment.md#multibanco-e-reembolsos).

Depois de autorizar a aplicação OAuth no TOConline, configure os jobs de
sincronização para o mesmo ambiente. O catálogo importa e atualiza os artigos
do TOConline e publica os artigos pendentes criados no site. Consulte o
agendamento na secção [Operação](#operação).

Em **Gestão → Serviços e preços → Novo serviço**, escolha como se reserva
(intervalo de datas, dia inteiro, sessão com hora ou prestação flexível), o
nível se aplicável e os termos de venda. A configuração explícita do tipo e
do nível define as regras de reserva e o acesso a sessões. O nome público
pode mudar sem alterar essas regras.

Para vender um artigo do TOConline, abra **Gestão → Serviços e preços →
Artigos importados** e escolha **Usar no site**. Selecione o tipo, o nível
opcional, o nome público e os termos. Reveja o preço com IVA e guarde para a
equipa antes de publicar. A associação mantém o artigo fiscal importado e as
edições do nome público ou dos termos preservam essa versão.

Em **Gestão → Serviços e preços → Extras**, crie um extra avulso de prestação
flexível ou escolha um que já exista. Pode reutilizá-lo em vários serviços
ou níveis com o mesmo artigo fiscal.

## Operação

Use MariaDB 11.8 com o conector `mysqlclient` em produção. Num servidor sem
Docker, instale também GNU gettext, Node.js/npm, `flock` e os requisitos de
compilação do conector. Antes de migrar, restaure a cópia da base de dados e dos
ficheiros num ambiente isolado e ensaie a atualização.

Prepare a release antes de iniciar os serviços.

```bash
export DJANGO_ENV_FILE=/etc/olhocao/production.env
POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --only main --no-root
poetry run python manage.py check --deploy
poetry run python manage.py check_integrations --mode production
msgfmt --check locale/pt/LC_MESSAGES/django.po -o locale/pt/LC_MESSAGES/django.mo
npm ci
npm run build
poetry run python manage.py migrate --noinput
poetry run python manage.py collectstatic --clear --noinput
```

O [guia de deployment](docs/deployment.md#servidor-sem-docker) inclui a unidade
Gunicorn, a autorização OAuth e o crontab com locks por job.

Agende estes comandos com os locks do guia de deployment.

```bash
# A cada minuto
python manage.py process_easypay_webhooks --limit 50

# A cada 15 minutos
python manage.py sync_toconline_catalog
python manage.py sync_toconline_customers

# A cada 5 minutos
python manage.py retry_toconline_documents
python manage.py reconcile_hotel_payments --limit 25 --lookback-hours 72
python manage.py retry_easypay_refunds
python manage.py maintain_activities
python manage.py retry_payment_notifications --limit 25
```

Endpoints operacionais:

- `/health/live/`: processo Django ativo;
- `/health/ready/`: aplicação consegue consultar a base de dados.

Consulte o [guia de deployment](docs/deployment.md) antes de promover uma
versão.

## Qualidade

```bash
poetry run ruff check .
poetry run ruff format --check .
poetry run python manage.py makemigrations --check --dry-run
poetry run python manage.py check --deploy
poetry run python manage.py test
poetry run python manage.py makemessages -l pt \
  --ignore='static/*' --ignore='node_modules/*' --ignore='.venv/*' \
  --ignore='media/*' --ignore='.e2e/*' --ignore='test-results/*' \
  --ignore='playwright-report/*'
msgfmt --check --check-format --check-header locale/pt/LC_MESSAGES/django.po
poetry run python manage.py compilemessages -l pt
npm audit
npm run build
npm run test:e2e
```

Os testes cobrem sincronização do catálogo, snapshots, reservas e extras,
autorização, reagendamento, cancelamento, pagamentos, reconciliação, webhooks,
reembolsos, faturação, media privada, packs, subscrições, créditos, capacidade,
limites semanais, códigos promocionais, ajustes auditados de preço e health
checks.
O Playwright percorre os papéis de cliente e administrador em browser real e
aplica verificações transversais de acessibilidade e consistência visual.
