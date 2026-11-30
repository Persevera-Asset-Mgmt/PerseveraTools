# docs

Aprendizados, diagnósticos e propostas de pesquisa. Código e docstrings dizem
*como* algo funciona; aqui fica *por que* foi feito assim, o que os testes
mostraram e o que ainda está em aberto.

## Convenções

- Um arquivo por assunto, dentro da pasta do módulo (`factor_investing/`,
  `factor_zoo/`, …).
- Cabeçalho com `Status` (Aprendizado, Proposta, Implementado, Descartado) e
  `Atualizado em` (data absoluta).
- Números de backtest sempre com a configuração que os gerou (período,
  seleção, rebalanceamento, custos).
- Quando uma proposta vira código, atualize o status e aponte o PR.
- **Backtests de factor investing usam o universo dos índices B3 de histórico
  longo:** `universe_index=("IBOV", "IBX100", "SMLL")` (Ibovespa, IBrX 100 e
  Small Caps) com `adtv_min=0`. Início em 2010-01-01 ou depois (SMLL começa em
  19/06/2008). As metodologias da B3 tiram empresas em recuperação judicial
  e outras situações especiais, que no universo por ADTV distorciam os
  resultados (Gol, Azul). Outro universo só como teste de sensibilidade,
  declarado na configuração. Detalhes em
  [factor_investing/universo-por-indice.md](factor_investing/universo-por-indice.md).

## Índice

| Arquivo | Status | Assunto |
|---|---|---|
| [factor_investing/estilos-longo-prazo.md](factor_investing/estilos-longo-prazo.md) | Aprendizado | Backtests de Value, Quality, Momentum e Risk; origem das quebras de performance |
| [factor_investing/ls-beta-neutro.md](factor_investing/ls-beta-neutro.md) | Implementado (PR #14) | Long/short beta-neutro |
| [factor_investing/universo-por-indice.md](factor_investing/universo-por-indice.md) | Implementado (PR #22; Hub #17) | Universo pelos membros de índices B3 em vez de ADTV fixo |
| [factor_investing/analise-do-sinal.md](factor_investing/analise-do-sinal.md) | Implementado (PR #31) | Sharpe sobre CDI, alfa vs Ibovespa, cobertura mínima de componentes e `analyze_signal` (IC, quintis, Fama-MacBeth) |
| [factor_investing/idade-dos-componentes.md](factor_investing/idade-dos-componentes.md) | Implementado (PR #26) | Limite de idade dos componentes por `Frequência` (Diário, Consenso, Trimestral) |
| [factor_investing/diagnostico-engine.md](factor_investing/diagnostico-engine.md) | Proposta (itens 1–3 implementados, PRs #29 e #31) | Problemas do engine e medição de drift e lag: pesos com drift, CDI no L/S e cobertura mínima (feitos), defasagem de execução |
| [factor_zoo/problemas-conhecidos.md](factor_zoo/problemas-conhecidos.md) | Aprendizado | Saltos de papéis em recuperação judicial (preços corretos), carga da composição de índices (PRs #15–#18, #21, #22), tickers antigos, mesmo emissor em raízes diferentes, BDRs no universo |
| [monitoring/validacao-diaria.md](monitoring/validacao-diaria.md) | Implementado (este PR) | Validação diária das rotinas agendadas pelo banco: checagens, limites e o que a primeira execução encontrou |
| [data/providers-tabelas-n8n.md](data/providers-tabelas-n8n.md) | Aprendizado | Tabela de destino de cada provider, chaves do upsert e workflows do n8n que replicam a carga |
| [risk_budgeting_spectrum/arquitetura.md](risk_budgeting_spectrum/arquitetura.md) | Aprendizado | RBS ponta a ponta: modelo no Fibery, motor, página Alocação · RBS do Hub, riscos e divergências entre docs |
| [risk_budgeting_spectrum/avaliacao-modelo.md](risk_budgeting_spectrum/avaliacao-modelo.md) | Aprendizado | Medição do RBS (Onshore e Offshore) com a calibração real: pesos por perfil, sensibilidade, isolamento do P10, concentração e retorno implícito |
| [risk_budgeting_spectrum/pipeline-atualizacao.md](risk_budgeting_spectrum/pipeline-atualizacao.md) | Proposta | Pipeline de atualização da calibração do RBS (vols EWMA, correlação de longo prazo, robustez, aprovação) |
| [risk_budgeting_spectrum/backtest.md](risk_budgeting_spectrum/backtest.md) | Implementado | Backtest walk-forward trimestral do RBS (Onshore 2012-2026, Offshore 2008-2026): σ realizado vs alvo, pior mês, drawdown, giro, efeito dos tetos de crédito. |
| [risk_budgeting_spectrum/calibracao.md](risk_budgeting_spectrum/calibracao.md) | Aprendizado | Calibração do Motor RBS no Fibery e problemas conhecidos |
| [risk_budgeting_spectrum/offshore.md](risk_budgeting_spectrum/offshore.md) | Proposta (loader por livro neste PR) | RBS offshore em USD: decisões de desenho, classes, protótipo e campo Livro no Fibery |
| [risk_budgeting_spectrum/estresse-e-drawdown.md](risk_budgeting_spectrum/estresse-e-drawdown.md) | Aprendizado | Estresse por janela, drawdown histórico da carteira atual e choque de vol e correlação por perfil (`stress.py`) |
| [risk_budgeting_spectrum/checagem-dados.md](risk_budgeting_spectrum/checagem-dados.md) | Implementado | Checagem de frescor, buracos, valores repetidos e extremos das séries de proxy do RBS (`data_checks.py`, `scripts/rbs_checar_dados.py`); resultado de 2026-11-26. |
| [allocation_engine/otimizador-milp.md](allocation_engine/otimizador-milp.md) | Implementado | Otimizador de alocação de ofertas: problemas da busca gulosa, modelo MILP em dois estágios, tempos, diagnóstico por cliente, critério de desempate e mudanças visíveis no Hub |
