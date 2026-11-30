# Otimizador de alocação de ofertas: busca gulosa → MILP

- **Status:** Implementado (branch `feat/allocation-engine-milp`; testes no PR #57)
- **Atualizado em:** 2026-11-30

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
- **Objetivos lexicográficos, em dois estágios:**
  - `max_clients`: 1) máximo de clientes únicos; 2) com esse número fixo, máximo
    de volume com cada par no lote mínimo. O top-up distribui o resto, como
    antes. No lote mínimo, `x = mín·y`: reduzir uma alocação ao mínimo não viola
    nenhuma restrição, então o estágio 1 é exato só com `y`.
  - `max_volume`: 1) máximo de volume; 2) com esse volume fixo (tolerância de
    meio centavo), máximo de clientes únicos.

## Tempo de execução

O estágio 1 é rápido. O estágio 2 é só desempate e pode ser difícil de provar
ótimo: no `max_clients`, ele é uma mochila múltipla com muitos empates. Por isso:

- **Estágio 1:** limite `time_limit_s` (60 s) e gap de 1e-9. Se o tempo
  acabar, o resultado sai com aviso.
- **Estágio 2:** limite `tiebreak_time_limit_s` (15 s) e gap relativo de 1e-3,
  sem aviso. A restrição do estágio 1 garante o objetivo principal. Se o
  estágio 2 não melhorar o desempate, fica a solução do estágio 1.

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
- **`AllocationConfig` com dois campos novos:** `time_limit_s` e
  `tiebreak_time_limit_s`. A interface pública não mudou. O Hub só recebe a
  mudança quando atualizar o pin do `persevera-tools`.

## Em aberto

- **Posição entre `min_pct` e `max_pct`:** a carteira continua inelegível (o
  gap até o mínimo é zero), mesmo havendo espaço até o máximo. Mudar é uma
  decisão de negócio.
- **Critério de desempate:** volume no mínimo (`max_clients`) favorece
  carteiras com lote mínimo maior. Alternativas: gap da meta da classe, caixa
  sobrando, rodízio entre officers.
