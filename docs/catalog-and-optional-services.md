# Catálogo e serviços opcionais

O catálogo é a fonte de verdade comercial do OlhóCão. Os nomes apresentados
ao cliente são livres e traduzíveis; o comportamento operacional é definido por
capacidades estáveis. Assim, renomear “Premium” para “GOLD” nunca altera uma
regra de reserva, pagamento ou acesso.

## Hierarquia

```text
Tipo de catálogo (Hotel, ATL, Treino, ...)
  └── Nível opcional (Canil interno, Normal, Internato, ...)
        └── Preço ou plano final (avulso, pack ou subscrição)
              └── CatalogItem fiscal versionado para o TOConline
```

- O **tipo** define o fluxo: intervalo de datas, dia completo, sessão com hora
  ou prestação flexível.
- O **nível** reúne regras operacionais comuns, como capacidade, antecedência
  de cancelamento e imagem herdada.
- O **preço ou plano** é o que o cliente compra. Guarda preço, IVA, formato de
  venda e, quando aplicável, número de utilizações ou periodicidade.

Os fluxos e as referências internas, não os nomes comerciais, são usados pela
lógica de negócio. Um preço já projetado no TOConline não é reescrito: uma
alteração fiscal cria um sucessor e preserva compras e documentos anteriores.

## Sincronização do catálogo fiscal

A sincronização valida a leitura de serviços e produtos antes de atualizar
preços. Com `sales_price_includes_vat` verdadeiro, usa `sales_price`. Com a
opção falsa, exige `sales_price_vat_display`. Um preço de zero é aceite quando
vem explicitamente no campo aplicável. Um valor incompleto ou inválido deixa o
último preço em vigor e assinala a falha no artigo conhecido.

Uma coleção inteira vazia com artigos ativos já associados interrompe a
sincronização. Isto também se aplica quando a outra coleção tem resultados.
Um artigo desaparecido individualmente de uma coleção válida continua a ser
desativado. Uma remoção integral exige revisão da coleção antes de a conciliar.

A recuperação de um artigo publicado exige o código reservado exato e a
correspondência do nome, preço e IVA. Uma divergência fica por conciliar, sem
associar o identificador remoto. Os artigos com sucessor mantêm-se inativos.

Antes de enviar um artigo, o site grava o início da publicação nessa versão.
Se a resposta se perder, a projeção fica com o estado **Publicação a aguardar
confirmação**. Novas sincronizações procuram o código reservado e só associam
uma correspondência fiscal exata. Uma edição fiscal cria outra versão e
mantém os dados do envio original.

Para resolver o estado, procure o código OC da projeção no TOConline e confirme
o tipo, nome, preço com IVA e código de IVA. Se o artigo existir com esses
dados, execute a sincronização. Se for possível confirmar que o envio não criou
o artigo, pode criá-lo no TOConline com o código reservado exato e sincronizar.
Peça revisão se o código já estiver atribuído a outros dados ou se ainda não
for possível confirmar o resultado do envio. Uma falha de pesquisa antes do
envio volta a ser tentada na próxima sincronização.

## Usar um artigo do TOConline

Uma sincronização pode trazer artigos fiscais sem criar opções de venda.
Em **Gestão → Serviços e preços**, abra **Artigos importados** para ver os que
podem ser associados. Também os encontra em **Projeções do TOConline**.

1. Encontre o artigo e escolha **Usar no site**.
2. Selecione um tipo ativo e, se existir, um nível. Indique o nome público em
   português e inglês e os termos de venda aplicáveis.
3. Reveja o preço com IVA, a origem fiscal e o destino. A opção fica visível
   apenas à equipa, a menos que escolha publicá-la.
4. Escolha **Associar artigo**. A aplicação reutiliza o registo importado e
   mantém o nome, o preço e o IVA no TOConline.

O preço importado tem de estar confirmado. Artigos obsoletos, já associados,
usados em reservas ou com um sucessor ficam fora das opções disponíveis.
Alterações ao artigo e ao tipo ou nível depois da revisão exigem nova
confirmação. Um artigo isento de IVA pode ficar oculto. A publicação requer
um motivo de isenção no registo fiscal.

Depois de associar, edite o nome público e os termos comerciais no preço ou
plano. O nome fiscal tem um campo próprio. Alterar dados fiscais de um artigo
importado cria uma versão local com código `OC-S-…` ou `OC-P-…` para
sincronização. As compras existentes conservam os dados originais.

Na primeira configuração em produção, confirme o preço com IVA no artigo
importado, associe-o inicialmente à equipa e valide o nível e os termos.
Publique quando tiver revisto o resultado. Para uma oferta flexível e avulsa,
escolha em **Extras** as reservas que a podem incluir.

## Serviços opcionais

Um serviço reutilizável, como banho ou grooming, é criado como um preço avulso
num tipo com prestação flexível. A página **Gestão → Serviços e preços →
Extras** controla onde esse serviço pode ser acrescentado.

O procedimento é deliberadamente centralizado:

1. escolher um único destino;
2. pesquisar e selecionar serviços disponíveis à esquerda;
3. movê-los para a lista da direita;
4. guardar as alterações.

Um destino pode ser o tipo completo ou um nível específico. Uma associação no
tipo é herdada por todos os níveis; uma associação no nível aplica-se a todos
os preços e planos desse nível. Isto evita repetir a mesma configuração em
planos de uma, três ou cinco utilizações semanais. Um item herdado aparece como
somente leitura e tem de ser removido no tipo onde foi configurado.

As associações têm histórico operacional: remover um serviço desativa a relação
em vez de apagar o registo. Um serviço não pode ser associado ao próprio tipo,
e apenas ofertas avulsas de prestação flexível são elegíveis. Estas regras são
validadas no serviço de domínio e novamente no modelo.

## Disponibilidade e compra

A associação apenas decide se o serviço é oferecido naquele contexto. Data,
hora e conclusão continuam a seguir as regras do próprio serviço:

- numa reserva de hotel, pode ser pedido sem data, com uma preferência dentro
  da estadia ou agendado pela equipa;
- numa reserva de ATL ou treino, fica ligado à sessão de origem;
- quando vendido isoladamente, segue o fluxo avulso configurado.

Preços e IVA vêm sempre do preço/plano do serviço opcional. Não são copiados
para a associação e não criam outro artigo no TOConline.

Uma compra de atividade paga em separado, incluindo um extra de ATL ou treino,
tem um mínimo de 0,50 €. Os extras exclusivos do hotel são somados à estadia.
As cortesias e os valores históricos conservam o tratamento aplicável.

## Promoções aplicadas a opcionais

Para descontar o serviço opcional, a promoção seleciona o tipo, nível ou preço
do próprio opcional e inclui o fluxo “serviço opcional”. O campo de contexto do
serviço principal é uma restrição adicional: por exemplo, permite descontar
grooming apenas quando foi acrescentado ao Hotel, sem descontar o alojamento.

## Código relevante

- `catalog/models.py`: hierarquia e invariantes de associação;
- `catalog/services/add_ons.py`: substituição transacional das associações;
- `backoffice/catalog_forms.py`: seleção explícita do destino;
- `hotel/services/` e `activities/services/`: adaptação ao contexto de compra;
- `discounts/services.py`: elegibilidade sem dependência de nomes comerciais.
