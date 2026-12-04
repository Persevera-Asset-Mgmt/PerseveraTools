# Otimizador de alocação de ofertas: busca gulosa → MILP

- **Status:** Implementado (testes no PR #57, MILP no #58, diagnóstico no #59 e critério de
  desempate no branch `feat/allocation-engine-desempate`; o Hub ainda não atualizou o pin)
- **Atualizado em:** 2026-12-04 (margem de clientes)

O `allocation_engine` distribui uma oferta (CRA, CRI, debêntures, fundos) entre
as carteiras administradas. O Hub o usa na página Otimizador de Alocação
(`backend/apps/carteiras/otimizador.py` e a rota `/otimizador-alocacao`).

## Problemas da versão gulosa

Os casos abaixo foram medidos em 2026-11-30 e estão nos testes de
`tests/quant_research/test_allocation_engine.py`.

1. **`max_clients` não chegava ao ótimo.** A busca testava subconjuntos de no
   máximo 6 clientes no ativo de menor volume e distribuía os outros ativos de
   forma gulosa. Com 10 clientes e uma oferta que cabia para 8, só 6 recebiam.
2. **O tempo crescia como C(n, 6).** 25 clientes levavam 0,2 s, 40 clientes
   5,2 s, e 150 clientes não terminavam em 5 minutos.
3. **`max_volume` era guloso.** Quem tinha mais folga recebia primeiro, e isso
   deixava caixa ou oferta sem uso. Exemplo: A e B com PL de 1 mi; A com
   20 mil disponíveis e B com 35 mil; X de 15 cotas e Y de 40, PU 1.000. O
   guloso alocava 35 mil e o ótimo é 55 mil.
4. **O top-up comparava grandezas diferentes.** Ele confrontava a folga do
   emissor, que é incremental, com a posição total do cliente. Perto do teto,
   o cliente não recebia mais nada.
5. **O top-up "igualitário" dependia da ordem.** Cada cliente recebia uma
   fração do que sobrou depois dos anteriores na mesma volta.
6. **`binding_constraint` era incompleto.** Ficava `None` sem teto de emissor e
   nunca indicava caixa nem oferta esgotada.

## Modelo

O modelo é um MILP resolvido pelo HiGHS (`scipy.optimize.milp`, scipy ≥ 1.9,
que já era dependência).

- **Variáveis:** por par elegível cliente × ativo, `y` binário (o cliente
  recebe o ativo) e, no `max_volume`, `x` inteiro com as cotas. Ativos
  contínuos entram em **centavos inteiros**; em R$ contínuo, a tolerância do
  solver fazia o volume perder frações de real entre os estágios. Por
  cliente, `z` binário, com `z ≤ Σ y`; para cliente sem nenhum par elegível,
  `z` tem limite superior zero.
- **Restrições:** `mín·y ≤ x ≤ máx·y`; soma por ativo ≤ oferta; soma em R$ por
  cliente ≤ caixa disponível; soma em R$ por cliente e emissor ≤ folga do
  emissor. Os limites de cada par (max_pct, posição existente, caixa e emissor
  isolados) continuam vindo de `_build_eligibility`.
- **Objetivos lexicográficos, em estágios:** cada estágio fixa o resultado
  dos anteriores por restrição.
  - `max_clients`: 1) máximo de clientes únicos; 2) critério de desempate
    (seção "Critério de desempate"), com cada par no lote mínimo. O top-up
    distribui o resto, como antes. No lote mínimo, `x = mín·y`: reduzir uma
    alocação ao mínimo não viola nenhuma restrição, então o estágio 1 é exato
    só com `y`.
  - `max_volume`: 1) máximo de volume; 2) com esse volume fixo (tolerância de
    meio centavo), máximo de clientes únicos; 3) critério de desempate, exceto
    com `tiebreak="volume"`.

## Tempo de execução

O estágio 1 costuma ser rápido. Os estágios seguintes são só desempate e podem
ser difíceis de provar ótimos: no `max_clients`, o desempate é uma mochila
múltipla com muitos empates. Por isso:

- **Estágio 1:** limite `time_limit_s` (60 s). O gap é de 1e-9 para volume e
  de 0,999/n para contagem de clientes (n = clientes com par elegível); como
  a contagem é inteira, isso já prova o ótimo. Se o tempo acabar, o resultado
  sai com aviso.
- **Desempates:** cada estágio tem limite `tiebreak_time_limit_s` (15 s) e não
  gera aviso. A contagem de clientes do `max_volume` usa o gap 0,999/n; o
  critério usa gap relativo de 1e-3. As restrições dos estágios anteriores
  garantem o objetivo principal. Um desempate que não termina a tempo, ou não
  melhora, mantém a solução anterior.

Tabela medida de novo em 2026-11-30, depois da troca para estágios, com o
desempate padrão. Sem classe cadastrada, ele equivale a `volume`.

Medição local com universos aleatórios. "Farta" e "escassa" são ofertas de
50–3.000 cotas por ativo e um décimo disso; os tempos são o pior entre as duas.

| Clientes × ativos | max_clients | max_volume |
|---|---|---|
| 150 × 3 | 0,5 s | 0,2 s |
| 150 × 10 | 2–15 s | 0,6–1,1 s |
| 300 × 20 | 12–19 s | 4–5 s |
| 300 × 30 | 16–22 s | 16–17 s |

No caso 300 × 30 com oferta escassa, o desempate do `max_volume` esgota os 15 s
sem achar solução melhor. O resultado fica com o volume ótimo, mas com 60
clientes, contra 91 se o solver tivesse mais tempo.

## Comparação com o motor guloso (400 universos aleatórios, sem top-up)

- **`max_clients`:** mais clientes em 75 casos, empate em 325, nunca pior.
- **`max_volume`:** melhor em 213 casos (mais volume, ou o mesmo volume com mais
  clientes), igual em 163. Nos outros 24, perde no máximo R$ 0,03, porque as
  ofertas contínuas com fração de centavo são arredondadas para baixo no
  solver. Com top-up, essa fração volta a ser distribuída.

## Mudanças de comportamento visíveis no Hub

- **Resultados melhores:** mais clientes ou mais volume nos casos acima.
- **`max_volume` desempata por número de clientes:** com o mesmo volume, a
  oferta se espalha. Antes, ia toda para quem tinha mais folga.
- **Top-up igualitário de fato:** a última cota indivisível vai para o maior PL.
- **Coluna "Restrição" com novos valores:** `asset`, `issuer`, `cash`, `offer`
  ou vazio (há folga). `offer` é novo.
- **Campos novos, todos opcionais:** `AllocationConfig.time_limit_s`,
  `tiebreak_time_limit_s` e `tiebreak`; `Asset.asset_class`;
  `Client.class_gaps`. O resultado ganhou `diagnostics`. Nada do que o Hub
  chama hoje mudou de assinatura.
- **Aviso "sem classe" em toda rodada:** o desempate padrão é `class_gap`, e
  o Hub ainda não envia a classe dos ativos. Até o Hub ser atualizado (ou
  passar `tiebreak="volume"`), cada rodada mostra esse aviso e o desempate
  continua por volume.
- O Hub só recebe tudo isso quando atualizar o pin do `persevera-tools`.

## Diagnóstico por cliente (proposta E)

`AllocationResult.diagnostics` traz um registro por par cliente × ativo, com
`status` e um código de motivo (`REASONS`). `diagnostics_dataframe()` monta a
tabela, `reason_counts()` conta os motivos por ativo, e `summary()` lista
esses motivos abaixo de cada ativo.

| Status | Código | Significado |
|---|---|---|
| Inelegível | `issuer_unknown` | ativo sem emissor e política `block` |
| | `existing_at_max` | posição existente já no `max_pct` |
| | `issuer_at_cap` | exposição ao emissor já no teto |
| | `existing_in_range` | posição existente já entre `min_pct` e `max_pct` |
| | `issuer_headroom_below_min` | folga do emissor menor que o lote mínimo |
| | `lot_too_large` | lote mínimo acima do máximo (PU alto para o PL) |
| | `insufficient_cash` | caixa disponível menor que o lote mínimo |
| Não alocado | `offer_exhausted` | oferta esgotada por outros clientes |
| | `cash_used_in_round` | caixa usado por outros ativos da rodada |
| | `issuer_used_in_round` | folga do emissor usada por outros ativos da rodada |
| | `not_selected` | preterido pelo otimizador (só com desempate incompleto) |
| Alocado | `asset`, `issuer`, `cash`, `offer` ou vazio | o que impede aumentar a alocação |

Com a solução ótima, um par elegível só fica de fora por oferta, caixa ou
emissor. Os testes conferem isso em 160 universos aleatórios.

Junto com o diagnóstico, mudam dois pontos da elegibilidade:

- **`min_pct = 0`:** passa a permitir alocar a partir de uma cota (ou um
  centavo, no contínuo). Antes, nenhum par era elegível.
- **Ativo contínuo com folga do emissor menor que o mínimo:** agora é
  inelegível (`issuer_headroom_below_min`). Antes, o par era marcado como
  elegível com mínimo acima do máximo, e o solver o descartava sem motivo
  registrado.

**Hub:** o resumo (`summary()`) já mostra os motivos quando o pin for
atualizado. Mostrar a tabela de `diagnostics_dataframe()` na tela exige
mudança no Hub (rota e página do Otimizador de Alocação).

## Critério de desempate (proposta B)

O desempate do `max_clients` pelo volume no lote mínimo favorecia as
carteiras de PL maior. Agora o critério é configurável em
`AllocationConfig.tiebreak` (`TIEBREAKS`):

- **`class_gap` (padrão):** prioriza as carteiras mais abaixo da meta da
  política na classe do ativo. Usa `Asset.asset_class` e `Client.class_gaps`
  (meta − atual, em fração do PL); `load_snapshot` preenche esse campo a
  partir de `targets_e_gaps`. Carteira acima da meta conta como gap zero.
  Ativo sem classe gera aviso e cai no desempate por volume. Se nenhuma
  carteira elegível está abaixo da meta, também cai no volume, com o aviso
  "nenhuma carteira elegível abaixo da meta da classe".
- **`idle_cash`:** prioriza a carteira com mais caixa acima do mínimo, em %
  do PL.
- **`officer_balance`:** maximiza a fração de clientes elegíveis atendidos
  do officer menos atendido (max-min). Precisa de pelo menos dois officers
  com clientes elegíveis; com menos que isso, cai no volume.
- **`volume`:** o comportamento anterior.

**Como entra no MILP:** como último estágio lexicográfico, com os anteriores
fixados por restrição. O critério nunca muda o objetivo principal.
- `class_gap` e `idle_cash` dão a cada par uma nota em [0, 1], normalizada
  pelo maior valor.
- **`max_clients`:** 1) clientes; 2) critério, mais o volume no lote mínimo
  com peso total ≤ 0,001, só para separar empates do critério.
- **`max_volume`:** 1) volume; 2) clientes; 3) critério. Na primeira versão
  o critério entrava junto com os clientes no estágio 2, o problema ficava
  mais difícil e, com o tempo esgotado, saíam até 2 clientes a menos. Com o
  estágio próprio, o número de clientes é o mesmo do desempate por `volume`.
- **Restrições de `officer_balance`:** entram só no estágio do critério.
  Dentro do estágio 1, elas o deixavam 5 vezes mais lento.
- **Gap da contagem de clientes:** é inteira, então o gap relativo passou a
  0,999/n (n = clientes com par elegível), o que já prova o ótimo.

**Tempo por critério** (150 ou 300 clientes, 8 officers, todos os ativos na
mesma classe; pior entre oferta farta e escassa):

| Clientes × ativos | class_gap | idle_cash | officer_balance | volume |
|---|---|---|---|---|
| 150 × 3 | ≤ 1 s | ≤ 1 s | ≤ 1,3 s | ≤ 0,4 s |
| 150 × 10 | 15–16 s | 15–16 s | 2–16 s | 1–15 s |
| 300 × 20 | 18–75 s | 18–75 s | 11–75 s | 9–75 s |

Os 75 s do caso 300 × 20 com oferta farta vêm do estágio 1 do `max_clients`,
com qualquer critério: 209 clientes elegíveis disputam ofertas que não cabem
para todos no lote mínimo. O solver acha 169 clientes, mas o limite que prova
é 170. A solução sai com o aviso de tempo e fica a no máximo um cliente do
ótimo.

**Hub:** para usar `class_gap`, o Hub precisa preencher `Asset.asset_class`
(o `build_ticker_class_lookup` já existe) e `Client.class_gaps` no
`clients_from_snapshot`, e oferecer o critério na tela. Até lá, o padrão
gera o aviso "sem classe" e o desempate se comporta como antes.

## Margem de clientes (2026-12-04)

**Problema:** com ativo em cotas e oferta pequena, o máximo de clientes
costuma ter uma única solução: as carteiras de menor lote mínimo. O critério
de desempate nunca age. Caso real no Hub (CRA022008NF, 50 cotas a
R$ 1.059,38): as 16 combinações de objetivo, critério e top-up deram as
mesmas 8 carteiras, cujos lotes somavam 49 cotas; o menor lote de fora tinha
11. Havia 26 carteiras elegíveis sem nada.

**Mudança:** `AllocationConfig.client_margin` (inteiro ≥ 0, padrão 0). Os
estágios normais rodam como antes, com o piso no máximo de clientes. Depois,
numa fase própria, o critério puro (sem o volume que só separa empates) é
otimizado de novo com o piso em `máximo − client_margin` (nunca abaixo de 0).
A troca só vale se o critério melhorar de fato; aí o motor busca o máximo de
clientes que mantém esse critério. Sem critério ativo (`volume`, `class_gap`
sem carteira abaixo da meta, `officer_balance` com um officer), a margem não
age: na primeira versão o desempate por volume cedia clientes sem ganho
(achado da revisão). O máximo provado sai em
`AllocationResult.max_clients_possible` e o resumo mostra "Clientes: k de n
possíveis (margem m)" quando houve cessão. No `max_volume`, o piso do volume
não muda.

- Com margem 0 o resultado é idêntico ao anterior (teste com 40 universos).
- Margem não cede cliente sem ganho no critério: nem para o volume, nem para
  trocar carteiras de nota zero (há testes dos dois casos).
- `class_gap` e `idle_cash` somam as notas dos clientes atendidos, então cada
  cliente a mais ainda conta; a margem troca clientes só quando os que entram
  pesam mais que os que saem.

## Em aberto

- **Posição entre `min_pct` e `max_pct`:** a carteira continua inelegível (o
  gap até o mínimo é zero), mesmo havendo espaço até o máximo. Mudar é uma
  decisão de negócio.
