# Conteúdo editável do frontoffice

O conteúdo editorial é gerido em **Gestão → Site público**. A equipa
pode atualizar a apresentação pública sem editar templates e sem tocar no
catálogo, nas reservas ou nas transações.

## O que é editável

- imagens, títulos, descrições e ações dos carrosséis principal e de benefícios;
- cartões de serviços apresentados na página inicial;
- testemunhos reais ou princípios de cuidado;
- equipa, funções, especializações e fotografias;
- morada, email, telefones, horários, mapa e ligação para direções;
- texto de apresentação das páginas inicial, Sobre nós, Contacto e Preços;
- parceiros e respetivas ligações;
- redes sociais;
- assuntos disponíveis no formulário de contacto.

Cada campo público que contém texto editorial tem uma versão portuguesa e uma
inglesa. A publicação é imediata depois de guardar. `Ordem` controla a posição
e `Publicado` permite esconder um item sem o apagar; assim, o histórico e a
possibilidade de recuperação permanecem intactos.

## Ordem dos carrosséis

Em **Gestão → Site público → Carrosséis**, o carrossel principal e o de
benefícios têm listas independentes. Arraste um slide pela pega ou use os
botões de subir e descer com o rato, o toque ou o teclado. A nova posição é
guardada automaticamente. A homepage segue a ordem de cada lista e apresenta
apenas os slides publicados.

O campo `Ordem` no formulário do slide usa as mesmas posições, a partir de 1.
Um número superior ao tamanho da lista coloca o slide no fim. Se outra pessoa
editar o carrossel entretanto, recarregue a lista ou reabra o formulário antes
de tentar guardar de novo.

## Imagens

No CMS e nos formulários públicos do catálogo, níveis, preços ou planos e
extras, os novos uploads aceitam JPEG, PNG, GIF e WebP. O conteúdo é validado
antes de guardar. Uma fotografia estática é convertida para **um único WebP**
de alta qualidade, sem criar variantes por resolução. Mantêm-se as dimensões
nativas e a proporção, aplica-se a orientação EXIF e preservam-se a
transparência e o perfil de cor quando possível. Os metadados pessoais são
removidos. Um WebP válido sem rotação pendente mantém os dados da imagem, sem
nova compressão; um WebP estático com orientação EXIF é orientado e convertido.

GIF e WebP animados mantêm o formato, os fotogramas e a animação; comentários e
metadados não necessários são removidos. Um WebP animado com orientação EXIF
por corrigir tem de ser orientado antes do envio. Um GIF com blocos de texto é
rejeitado para evitar alterar a apresentação ou conservar dados pessoais.
Imagens inválidas, truncadas ou demasiado grandes recebem uma mensagem de erro.

Os limites `FRONTOFFICE_IMAGE_MAX_UPLOAD_BYTES` e
`CATALOG_IMAGE_MAX_UPLOAD_BYTES` aplicam-se, respetivamente, aos uploads do CMS
e do catálogo, tanto antes como depois do processamento. Por omissão são 10 MiB;
há também um limite de 400 fotogramas e de 80 milhões de píxeis no total dos
fotogramas. O servidor precisa de Pillow com suporte WebP de leitura e escrita.

As imagens já guardadas não são convertidas ao editar texto nem eliminadas ao
substituir uma fotografia. Um upload novo passa a ter prioridade sobre a imagem
estática de origem; sem upload mantém-se o fallback. A descrição da imagem é
obrigatória nos dois idiomas para acessibilidade. Um conteúdo que requer imagem
pode ser guardado como rascunho, mas não publicado sem imagem.

A galeria do hotel usa quatro fotografias reais fornecidas pelo cliente: uma do
exterior, uma do interior e duas de estadia familiar. O ATL e o treino usam
imagens reais de publicações indicadas pelo cliente; a fotografia de treino
mostra uma prova e não identifica as instalações do Olhó Cão. Outras imagens,
como as de banho e serviços, são ilustrativas. Para uma substituição, escolha
uma fotografia real aprovada pelo cliente e correspondente ao local ou serviço
que apresenta, e introduza descrições corretas em português e inglês. Os campos
editáveis aceitam essa fotografia no CMS ou catálogo; a galeria fixa do hotel
exige atualização dos ficheiros do site e uma nova publicação. Não apresente
uma imagem ilustrativa como fotografia das instalações.

## Guardrails editoriais

- apenas utilizadores `is_staff` entram nestas páginas;
- o conjunto global de configurações é uma única linha protegida também na base
  de dados;
- tem de existir pelo menos um slide publicado no carrossel principal, para a
  página inicial nunca ficar sem título;
- o mapa incorporado só aceita HTTPS em hosts oficiais do Google Maps;
- direções, parceiros e redes sociais exigem HTTPS;
- texto introduzido pela equipa é escapado pelos templates e não aceita HTML
  executável;
- cada alteração regista data e último editor;
- não existem ações de eliminação no backoffice editorial: itens deixam de ser
  publicados.

## Fronteira com dados de negócio

Este editor nunca altera preços, IVA, produtos, disponibilidade, capacidades,
promoções ou regras de ATL/treino. Esses dados continuam em **Gestão →
Serviços e preços**, **Gestão → Descontos** e nos serviços de domínio. A
página pública de preços lê diretamente o catálogo local autoritativo; o
editor controla apenas o respetivo cabeçalho.

Esta separação é deliberada: uma alteração de marketing não pode modificar um
snapshot financeiro nem afetar uma compra em curso.

## Desenvolvimento

Para acrescentar uma coleção editorial:

1. crie um modelo coeso em `frontoffice/models.py`;
2. registe apenas os campos traduzíveis em `frontoffice/translation.py`;
3. crie o `ModelForm` com ambos os idiomas em `backoffice/forms.py`;
4. adicione a coleção allowlisted em `backoffice/site_content.py`;
5. consuma o modelo no template, mantendo classes e componentes `ui-*`;
6. acrescente testes de autorização, tradução, validação e rendering público.

Não transforme o registo de coleções num construtor genérico de páginas. O
layout é deliberadamente controlado pelo código para preservar consistência,
acessibilidade e identidade visual.
