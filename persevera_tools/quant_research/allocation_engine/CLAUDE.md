# Motor de alocação de ofertas (allocation_engine)

Distribui uma oferta entre carteiras. Usado pela página Otimizador de Alocação do Hub
(`backend/apps/carteiras/otimizador.py` e `api_posicoes.py`). Porquê, modelo e tempos em
[docs/allocation_engine/otimizador-milp.md](../../../docs/allocation_engine/otimizador-milp.md).

- MILP (HiGHS, `scipy.optimize.milp`) em estágios lexicográficos: max_clients = clientes →
  desempate; max_volume = volume → clientes → desempate. Cada estágio fixa os anteriores por
  restrição; mudança no desempate não pode alterar o objetivo principal (há testes disso).
- Contínuo entra em centavos inteiros no solver; contagem de clientes usa gap 0,999/n.
- Limites: `time_limit_s` (60 s, com aviso) e `tiebreak_time_limit_s` (15 s por desempate,
  sem aviso). Universos de ~300 carteiras × 20+ ativos podem estourar.
- Desempate padrão `class_gap` precisa de `Asset.asset_class` e `Client.class_gaps`; sem
  eles, ou sem carteira elegível abaixo da meta, avisa e cai no volume.
- `client_margin` (padrão 0): fase depois dos estágios normais que aceita até essa quantidade
  de clientes a menos que o máximo, só se o critério puro melhorar; `max_clients_possible`
  guarda o máximo. Com 0 o resultado tem de ser idêntico ao de sem margem (há teste).
- Decisão em aberto: carteira com posição entre `min_pct` e `max_pct` é inelegível
  (`existing_in_range`).
- Testes: `tests/quant_research/test_allocation_engine.py` (inclui força bruta e invariantes).
