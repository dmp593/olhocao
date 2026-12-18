# Deployment

## 1. Segredos e configuração

Crie a configuração a partir de `.env.example` num gestor de segredos. Reveja
as definições de desenvolvimento do exemplo antes de usar em produção.

- `DEBUG=off`, `E2E_TESTING` desativado e uma `SECRET_KEY` aleatória exclusiva;
- MariaDB 11.8 com tabelas InnoDB, backups testados e `DATABASE_URL` com esquema `mysql://`;
- nomes públicos em `ALLOWED_HOSTS` e origens HTTPS em `CSRF_TRUSTED_ORIGINS` e `PUBLIC_BASE_URL`;
- credenciais OAuth TOConline autorizadas;
- credenciais Easypay de produção com permissões `single`, `subscription`,
  `capture` e `refund`, e Basic Auth do webhook;
- SMTP funcional e endereços `DEFAULT_FROM_EMAIL`/`SUPPORT_EMAIL`;
- `SESSION_COOKIE_SECURE=on`, `CSRF_COOKIE_SECURE=on`, redirecionamento HTTPS e HSTS ativos.

Proteja os ficheiros de segredos com permissões `0600`. Execute as verificações
antes da promoção.

```bash
DJANGO_ENV_FILE=/caminho/seguro/.env.prod python manage.py check --deploy
DJANGO_ENV_FILE=/caminho/seguro/.env.prod python manage.py check_integrations --mode production
```

Utilize bases de dados, volumes, credenciais e jobs separados no sandbox e em
produção. Configure cada ambiente para a empresa fiscal correspondente no
TOConline e para a conta Easypay desse ambiente. Nunca copie a base de dados
local do sandbox para produção. Cada serviço e job deve carregar o seu próprio
`DJANGO_ENV_FILE`.

O cliente TOConline 2.x deriva por omissão o OAuth de
`<TOCONLINE_BASE_URL>/oauth`. Defina `TOCONLINE_OAUTH_BASE_URL` apenas se a conta
usar um endpoint OAuth separado.

O pré-voo normal só valida a configuração local. Num ambiente sandbox, use
`--probe` para fazer uma consulta Easypay a `GET /single`, filtrada por uma
referência aleatória. Use `--probe-toconline` para consultar a primeira página
de `GET /api/services` na conta fiscal configurada. Ambas as opções exigem
`--mode sandbox` e `EASYPAY_ENVIRONMENT=sandbox`.

```bash
DJANGO_ENV_FILE=/caminho/seguro/.env.sandbox python manage.py check_integrations --mode sandbox --probe
DJANGO_ENV_FILE=/caminho/seguro/.env.sandbox python manage.py check_integrations --mode sandbox --probe-toconline
```

Pode combinar as opções. A consulta fiscal também funciona isoladamente se
faltarem credenciais Easypay. Nesse caso, o comando reporta a leitura fiscal e
devolve erro pela configuração Easypay em falta.

A consulta fiscal usa o OAuth da aplicação. Pode obter ou renovar o token e
guardá-lo na base de dados do sandbox. O resultado distingue estes casos do
uso de um token existente. A consulta apenas lê o catálogo da conta fiscal
configurada, sem sincronizar artigos. Confirme que as credenciais e a base de
dados pertencem à empresa fiscal de teste.

Um resultado positivo confirma a leitura do endpoint consultado. A entrega e
o Basic Auth do webhook recebido, a emissão fiscal e o SMTP exigem validação
separada. O comando indica as definições com problemas sem mostrar credenciais,
tokens ou dados do fornecedor.

O pré-voo de produção permite validar a configuração offline em SQLite e
assinala a falta de bloqueios de linha. Use MariaDB com `mysqlclient` antes de
aceitar pagamentos. O pré-voo rejeita o modo de testes E2E e os backends de
email que não entregam mensagens. Confirme a versão da base de dados e a
entrega de um email para um destinatário controlado.

Nos links de pagamento, `EASYPAY_PAYMENT_METHODS` aceita os códigos suportados
pela aplicação (`CC`, `MBW`, `MB`, `AP`, `GP`, `DD` e `VI`). A disponibilidade
de cada método depende da conta Easypay.

## 2. Build e release

Ao atualizar uma instalação com pagamentos em curso, suspenda novas operações e
pause os jobs de pagamentos e reembolsos. Aguarde que os processos anteriores
terminem. Faça backup da base de dados e de `MEDIA_ROOT`, confirme a restauração
num ambiente isolado e aplique aí as migrações antes da atualização real.
Após o deploy, reveja as ligações e os
reembolsos pendentes na Easypay pelas referências originais antes de retomar os
jobs. Se uma consulta não encontrar a operação, confirme com a Easypay antes de
voltar a enviá-la.

O `Dockerfile` não executa migrações no arranque, evitando corridas entre
réplicas. Execute uma única release task:

```bash
python manage.py migrate --noinput
python manage.py collectstatic --clear --noinput
```

O release não chama fornecedores externos. Uma indisponibilidade do TOConline
não pode impedir a promoção da aplicação.

Depois inicie
`gunicorn olhocao.wsgi:application --bind=0.0.0.0:8000 --no-control-socket`.
O socket de controlo não é necessário neste serviço e desligá-lo mantém o
contentor compatível com um sistema de ficheiros read-only.

### Servidor sem Docker

Instale Python e Poetry nas versões indicadas no README, Node.js com npm,
GNU gettext (`msgfmt`) e `flock` (normalmente no pacote `util-linux`). Para
compilar `mysqlclient` em Debian ou Ubuntu, instale também `build-essential`,
`pkg-config`, `libmariadb-dev` e os cabeçalhos do Python usado na aplicação.
[README](../README.md)

Execute na pasta da aplicação com acesso ao ficheiro de configuração seguro.

```bash
export DJANGO_ENV_FILE=/etc/olhocao/production.env
POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --only main --no-root
poetry run python -c "from io import BytesIO; from PIL import Image, features; assert features.check('webp'), 'Pillow sem suporte WebP'; b = BytesIO(); Image.new('RGB', (1, 1)).save(b, 'WEBP'); b.seek(0); Image.open(b).load(); print('WebP: leitura e escrita OK')"
poetry run python manage.py check --deploy
poetry run python manage.py check_integrations --mode production
msgfmt --check locale/pt/LC_MESSAGES/django.po -o locale/pt/LC_MESSAGES/django.mo
npm ci
npm run build
poetry run python manage.py migrate --noinput
poetry run python manage.py collectstatic --clear --noinput
```

Execute as migrações uma vez por release. Configure um serviço Gunicorn com
um utilizador dedicado que possa ler a configuração segura. Exemplo para um
proxy na mesma máquina:

```ini
[Unit]
After=network.target

[Service]
User=olhocao
WorkingDirectory=/srv/olhocao
Environment=DJANGO_ENV_FILE=/etc/olhocao/production.env
ExecStart=/srv/olhocao/.venv/bin/gunicorn olhocao.wsgi:application --bind=127.0.0.1:8000 --no-control-socket
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Guarde como `/etc/systemd/system/olhocao.service`, ative o serviço com
`systemctl enable --now olhocao` e reinicie-o após cada release. Use o proxy
para o HTTPS e para servir os ficheiros públicos. Agende os jobs com o mesmo
utilizador e ficheiro de configuração.

### Documentos legais

Antes de abrir o site às reservas, publique os Termos e Condições e a Política
de Privacidade aprovados em **Gestão → Documentos legais**, com texto em
português e inglês e data de entrada em vigor até à abertura. Em
**Gestão → Site público → Documentos legais**, confirme o estado e abra as
duas páginas públicas.

Depois das migrações, pode verificar a publicação pela linha de comandos,
usando a configuração do ambiente que vai abrir.

```bash
poetry run python manage.py check_legal_documents
```

O comando lê a versão apresentada no site, indica os documentos ou idiomas em
falta e devolve erro se houver trabalho pendente. Confirme com o responsável
pelos documentos a adequação do conteúdo publicado.

## 3. Proxy e volumes

- Termine TLS no proxy e mantenha o Gunicorn acessível apenas pelo proxy
  quando o tráfego interno usar HTTP. Ative `USE_X_FORWARDED_PROTO=on` apenas
  quando o proxy substituir `X-Forwarded-Proto` e descartar valores recebidos
  do cliente. Use `SECURE_SSL_REDIRECT=on` depois de verificar que o Django
  reconhece HTTPS. Se o redirecionamento ficar só no proxy, confirme que todos
  os pedidos HTTP públicos são enviados para HTTPS sem ciclos de redirecionamento.
- Sirva `/static/` diretamente a partir do resultado de `collectstatic`.
- Sirva apenas `/media/catalog/` e `/media/frontoffice/` diretamente pelo proxy.
  São as imagens públicas do catálogo e do site.
- Proteja os restantes diretórios de media, incluindo `/media/stay_media/`,
  `/media/tmp/`, `/media/pets/` e `/media/activities/trainers/`. O Django
  serve as fotos dos cães em `/pets/<id>/photo/` ao tutor e à equipa, e as
  fotos dos formadores em `/backoffice/activities/trainers/<id>/photo/` à
  equipa. As imagens das reservas usam a respetiva rota autenticada.
- Monte `MEDIA_ROOT` num volume persistente e inclua-o no plano de backup.
- O contentor cria `/app/media` com o utilizador não privilegiado `olhocao`.
  Se a plataforma montar um volume já existente, confirme no release que esse
  utilizador mantém permissão de escrita antes de aceitar uploads.
- Encaminhe logs stdout/stderr para o agregador da plataforma.

### Exemplo opcional com Nginx

Se usar Nginx, o limite predefinido de `1m` pode devolver HTTP 413 antes de o
pedido chegar ao Django. `12m` deixa margem para o formulário multipart de
uma imagem de 10 MiB ou um fragmento de 5 MiB. Se o formulário enviar vários
ficheiros no mesmo pedido, ajuste o limite da rota ao tamanho total, incluindo
os campos e a codificação multipart. [Limite do corpo do pedido](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size)

Adapte os caminhos ao `STATIC_ROOT` e ao `MEDIA_ROOT` e coloque o fragmento
dentro do bloco `server` que já termina HTTPS. O Gunicorn escuta em loopback.

```nginx
client_max_body_size 12m;
autoindex off;

location ^~ /static/ {
    alias /srv/olhocao/.staticfiles/;
}

location ^~ /media/catalog/ {
    alias /srv/olhocao/media/catalog/;
}

location ^~ /media/frontoffice/ {
    alias /srv/olhocao/media/frontoffice/;
}

location = /media {
    return 404;
}

location ^~ /media/ {
    return 404;
}

location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header Range $http_range;
    proxy_set_header If-Range $http_if_range;
    proxy_cache off;
}
```

O proxy preserva a autenticação dos webhooks e os pedidos de intervalos dos
vídeos. Ative `USE_X_FORWARDED_PROTO=on` só quando o Django estiver atrás de um
proxy de confiança que sobrescreva esse cabeçalho. Para diagnosticar erros como
413, registe o método, o estado HTTP e a duração. Mantenha URLs, cabeçalhos de
autenticação, cookies e corpos dos pedidos fora dos registos de acesso.
[Cabeçalhos enviados ao servidor da aplicação](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)

## 4. Integrações

Em **Developers → Configuration API 2.0 → Notifications**, selecione a conta
Easypay e configure **Generic** com este URL HTTPS final:

```text
https://www.olhocao.pt/hotel/webhooks/easypay/
```

Use as mesmas credenciais Basic Auth configuradas no ambiente. A aplicação
confirma a receção das notificações financeiras depois de as gravar. O job
valida cada pagamento pela API e pode concluí-lo depois da resposta HTTP 200.
Faça primeiro um pagamento completo no sandbox e valide tentativa, evento,
reserva e FR. Valide
também uma subscrição com autorização por cartão, `subscription_create`, uma
captura `subscription_capture`, cancelamento e FR do ciclo. Só depois altere
`EASYPAY_ENVIRONMENT=production` e use as chaves de produção.

No TOConline, confirme que o OAuth tem âmbito comercial e que a série/tipos `FR`
e `NC` usados pela empresa estão disponíveis. O
`TOCONLINE_OAUTH_REDIRECT_URI` tem de coincidir exatamente com o URI registado
no cliente OAuth. Registe o cliente OAuth no ambiente e guarde o ID e o
segredo no ficheiro seguro do serviço. Autorize o cliente na conta fiscal
correta antes de ativar os jobs de sincronização e emissão. O transporte lê
o código no redirecionamento do TOConline e usa por omissão a callback Postman
documentada em `.env.example`, sem uma rota pública de callback na aplicação.

### Criação de cliente fiscal por confirmar

Pause a sincronização de clientes durante a atualização e retome-a depois de
aplicar a migração e atualizar os processos que a executam.

O job `sync_toconline_customers` assinala a tentativa antes de pedir a criação
de um cliente. Uma falha de pesquisa antes do pedido pode ser repetida. Se o
envio tiver ficado por confirmar, o job procura o cliente original e só o
associa quando houver uma correspondência verificada. Uma consulta vazia
mantém o caso pendente, mesmo após uma interrupção. Se a atualização do
telefone falhar depois da criação, o job volta a verificar a associação
guardada antes de atualizar o contacto.

Se o caso persistir ou se os dados locais tiverem mudado, confirme na empresa
fiscal correta se o primeiro pedido criou um registo. Reveja a identidade
fiscal e os contactos originais com a equipa responsável antes de decidir a
associação. Confirme com o TOConline que o pedido anterior ficou sem efeito
antes de autorizar uma nova criação.

### Multibanco e reembolsos

Nos pagamentos pontuais, o Multibanco Single SPG devolve o dinheiro à conta de
origem sem pedir IBAN. Os produtos CHECKDIGIT e FILE fazem a devolução por
transferência SEPA e exigem dados bancários. O OlhóCão não recolhe esses dados.
Enquanto a Easypay não confirmar Single SPG na conta a utilizar, configure
`EASYPAY_PAYMENT_METHODS=CC,MBW` para disponibilizar cartão e MB WAY nas novas
ligações. As ligações já emitidas mantêm os métodos originais. Consulte os
[métodos de pagamento da Easypay](https://docs.easypay.pt/pt/docs/guides/payment-methods).

1. No ambiente de testes da loja, inclua `MB` em `EASYPAY_PAYMENT_METHODS`.
   Crie uma reserva com dados fictícios e escolha Multibanco na
   [sandbox da Easypay](https://docs.easypay.pt/pt/docs/environments).
2. No backoffice da Easypay, abra **Pontual → Listar**, expanda a conta,
   encontre a referência e use **Testar pagamento**. Confirme no OlhóCão
   que o webhook ou a reconciliação validou a cobrança e que a FR foi emitida.
3. Na ficha da reserva, peça um reembolso total ou parcial. Confirme que a
   Easypay aceitou e concluiu a devolução sem dados bancários. Verifique a
   confirmação no OlhóCão e a emissão da NC na empresa fiscal de teste.
4. Se houver recusa, consulte o motivo, a captura, o saldo disponível e os
   reembolsos já pedidos antes de repetir. Confirme o produto com a Easypay
   se o motivo remeter para o método ou o contrato. Valide o produto da conta
   de produção separadamente antes de disponibilizar Multibanco nessa conta.

## 5. Jobs

No MariaDB, o gateway TOConline coordena a aquisição e a renovação OAuth
entre os jobs e os processos web. A confirmação do token usa uma ligação
separada à mesma base de dados e termina antes do pedido ao serviço. Os tokens
são reutilizados para a mesma configuração de API, OAuth, cliente, callback e
ambiente de pagamentos. A primeira requisição após uma mudança de configuração
ou com apenas tokens legados faz uma nova autorização. Em SQLite, a coordenação
é apenas dentro de cada processo e destina-se ao desenvolvimento.

Agende com lock para impedir execuções simultâneas:

- `process_easypay_webhooks` a cada minuto;
- catálogo e clientes a cada 15 minutos;
- documentos, pagamentos de hotel, reembolsos, `maintain_activities` e notificações de pagamento a cada 5 minutos.

```bash
python manage.py process_easypay_webhooks --limit 50
python manage.py sync_toconline_catalog
python manage.py sync_toconline_customers
python manage.py retry_toconline_documents
python manage.py reconcile_hotel_payments --limit 25 --lookback-hours 72
python manage.py retry_easypay_refunds
python manage.py maintain_activities
python manage.py retry_payment_notifications --limit 25
```

Num servidor sem Docker, coloque as entradas seguintes no crontab do
utilizador do serviço. Crie previamente os diretórios de locks e logs com
permissão de escrita para esse utilizador. Adapte os caminhos ao servidor.
Mantenha os jobs de catálogo, clientes, documentos e atividades em minutos
diferentes para evitar concentrar os pedidos ao TOConline no início da hora.

```cron
PATH=/usr/bin:/bin
DJANGO_ENV_FILE=/etc/olhocao/production.env

* * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/easypay-webhooks.lock .venv/bin/python manage.py process_easypay_webhooks --limit 50 >> /var/log/olhocao/jobs.log 2>&1
4-59/15 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/catalog.lock .venv/bin/python manage.py sync_toconline_catalog >> /var/log/olhocao/jobs.log 2>&1
7-59/15 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/customers.lock .venv/bin/python manage.py sync_toconline_customers >> /var/log/olhocao/jobs.log 2>&1
1-59/5 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/documents.lock .venv/bin/python manage.py retry_toconline_documents >> /var/log/olhocao/jobs.log 2>&1
*/5 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/hotel-payments.lock .venv/bin/python manage.py reconcile_hotel_payments --limit 25 --lookback-hours 72 >> /var/log/olhocao/jobs.log 2>&1
*/5 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/refunds.lock .venv/bin/python manage.py retry_easypay_refunds >> /var/log/olhocao/jobs.log 2>&1
3-59/5 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/activities.lock .venv/bin/python manage.py maintain_activities >> /var/log/olhocao/jobs.log 2>&1
*/5 * * * * cd /srv/olhocao && flock -n /var/lib/olhocao/locks/notifications.lock .venv/bin/python manage.py retry_payment_notifications --limit 25 >> /var/log/olhocao/jobs.log 2>&1
```

Os comandos continuam a processar os restantes registos quando uma operação
individual falha. Alerte por ausência de execução, logs `ERROR` e estados
`failed` persistentes; use também o código de saída para falhas globais.

Se o TOConline responder HTTP 429, aguarde o próximo ciclo agendado antes de
voltar a consultar. Uma submissão incerta fica reservada para verificação por
referência. Se os 429 persistirem, reveja a sobreposição e duração dos jobs e
confirme os limites aplicáveis à conta com o TOConline.

A fila de notificações funciona na base de dados da aplicação. O
`reconcile_hotel_payments` também processa notificações pendentes caso o job
dedicado esteja interrompido. Em **Gestão → Pagamentos**, consulte
**Notificações Easypay a rever** para identificar falhas e notificações por
processar há mais de cinco minutos.
Depois de resolver a causa de uma falha que esgotou as tentativas, execute
`python manage.py process_easypay_webhooks --retry <ID>` no servidor.

O job de notificações consulta apenas envios já registados. Quando falta o
recibo, o endereço ou o SMTP falha, tenta novamente após 15 minutos. Os
recibos ainda em emissão são recuperados pelos jobs fiscais antes do envio.
O mesmo job entrega cancelamentos e reagendamentos de sessões para os tutores
afetados. Os avisos com vários destinatários são enviados pelo job. Se existir
um só destinatário, a aplicação tenta um envio rápido após gravar a alteração e
o job pode recuperar uma falha. O job descarta reagendamentos entretanto
substituídos ou cancelados.

### cPanel

1. Abra o **Terminal** do cPanel com a conta que executa o site. Na pasta que
   contém `manage.py`, obtenha o caminho com `pwd`. Com o ambiente virtual do
   site ativo, obtenha os executáveis com `command -v python` e
   `command -v flock`. Use esses caminhos no exemplo abaixo.
2. Aponte `DJANGO_ENV_FILE` para um ficheiro legível com a mesma configuração de
   produção do site, incluindo a mesma base de dados. Guarde o ficheiro com
   permissões `0600` e mantenha-o, tal como o lock e o log, fora da raiz pública.
   Ainda na pasta da aplicação, valide a configuração local com os caminhos
   reais, sem adicionar `--probe`.

   ```sh
   DJANGO_ENV_FILE="$HOME/olhocao/.env.prod" "$HOME/virtualenv/olhocao/3.13/bin/python" manage.py check_integrations --mode production
   ```

3. Em **Advanced → Cron Jobs**, coloque `*` em cada um dos campos **Minute**,
   **Hour**, **Day**, **Month** e **Weekday** para correr a cada minuto. Cole
   apenas a linha abaixo, já adaptada, no campo **Command** e clique em
   **Add New Cron Job**. O `flock -n` salta a execução se a anterior ainda
   tiver o lock. [Documentação do cPanel](https://docs.cpanel.net/cpanel/advanced/cron-jobs/#add-a-cron-job)

   ```sh
   umask 077 && (cd "$HOME/olhocao" || exit 1; export DJANGO_ENV_FILE="$HOME/olhocao/.env.prod"; if [ ! -f "$DJANGO_ENV_FILE" ] || [ ! -r "$DJANGO_ENV_FILE" ]; then echo "Ficheiro de configuração em falta ou ilegível." >&2; exit 1; fi; /usr/bin/flock -n "$HOME/easypay-webhooks.lock" "$HOME/virtualenv/olhocao/3.13/bin/python" manage.py process_easypay_webhooks --limit 50) >> "$HOME/easypay-webhooks.log" 2>&1
   ```

4. Após a primeira execução, consulte `tail -n 20 "$HOME/easypay-webhooks.log"`.
   Em cada lote de até 50 notificações, `Processed` conta as processadas,
   `retry` as que ficaram com nova tentativa automática agendada e `review`
   as que exigem intervenção em **Gestão → Pagamentos**. O job preserva o
   histórico de avisos e as contestações abertas seguem o processo de revisão.

## 6. Verificação pós-deployment

1. `/health/live/` e `/health/ready/` respondem `200`.
2. Um artigo criado no site fica imediatamente utilizável e passa de `Waiting to
   publish` a `Synchronized` quando o job alcança o TOConline.
3. Uma divergência manual no TOConline fica visível sem substituir nome/preço
   locais.
4. Uma reserva com vários cães e extras calcula o total correto.
5. Os métodos de pagamento ativos confirmam por webhook ou reconciliação.
   Se usar Multibanco, conclua a [validação de reembolsos](#multibanco-e-reembolsos).
6. O documento FR e respetivo PDF ficam acessíveis ao dono.
7. O reagendamento mantém a duração e os limites originais da promoção. O
   cancelamento elegível usa a percentagem guardada na reserva. A NC é emitida
   após a confirmação do reembolso.
8. Outro utilizador não consegue abrir reserva nem media alheia.
9. Um pack ATL credita exatamente as sessões compradas e uma reserva consome um
   crédito.
10. Uma subscrição limita reservas por semana e deixa de renovar depois do
    cancelamento.
11. Uma cobrança contestada bloqueia o serviço, conserva a transação original e
    aparece na fila de atenção sem emitir automaticamente uma nota de crédito.
12. Uma conta operacional não entra em `/admin/`; apenas um superutilizador
    técnico tem esse acesso.
13. Um código de teste limitado reserva uma utilização no checkout, consome-a
    depois da captura e liberta-a quando a compra pendente é cancelada.
14. Um ajuste de hotel para `0,00 €` confirma uma cortesia sem criar pagamento
    ou FR; um link anterior pago depois do ajuste é reembolsado sem confirmar a
    reserva.
15. Um email enviado pela aplicação chega a um destinatário de teste no SMTP
    final. Confirme o remetente, os links HTTPS e a entrega efetiva.

## 7. Rollback

Faça backup da base de dados e `MEDIA_ROOT` antes de aplicar migrações. O
rollback de aplicação deve reutilizar esses dados; não reverta migrações depois
de terem recebido dados sem um plano específico. Desative temporariamente novos
pagamentos no proxy se houver inconsistência financeira e reconcilie tentativas
na Easypay antes de reabrir.
