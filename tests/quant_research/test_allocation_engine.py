"""Motor de alocação de ofertas (allocation_engine): restrições, objetivos, top-up,
loader do snapshot e CLI. Offline.

A seção "Regressões" cobre bugs do motor guloso anterior ao MILP.
"""
import itertools
import json
import random
import time

import pytest

from persevera_tools.quant_research.allocation_engine import (
    REASONS, AllocationConfig, AllocationEngine, Asset, Client, load_snapshot, normalize_issuer)
from persevera_tools.quant_research.allocation_engine.cli import _parse_asset

PL = 1_000_000.0
EPS = 1e-6


def _run(clients, assets, **kw):
    return AllocationEngine(AllocationConfig(**kw)).allocate(clients, assets)


def _by_key(result) -> dict[tuple[str, str], float]:
    return {(a.client_code, a.ticker): a.units for a in result.allocations}


def _clients(n: int, pl: float = PL, cash: float = 200_000.0) -> list[Client]:
    return [Client(f"C{i:02d}", pl=pl, cash=cash) for i in range(n)]


# ── Dataclasses e validação ──────────────────────────────────────────────────

def test_normalize_issuer():
    assert normalize_issuer("  banco   bmg ") == "BANCO BMG"
    assert normalize_issuer("") is None
    assert normalize_issuer(None) is None


def test_asset_discreto_calcula_valor_total_e_normaliza_emissor():
    a = Asset("CRA", total_units=18, unit_price=1000.0, issuer=" banco  bmg")
    assert a.is_discrete
    assert a.total_value == 18_000.0
    assert a.issuer == "BANCO BMG"
    assert a.value_for(3) == 3000.0
    assert a.units_for(3000.0) == 3.0


def test_asset_continuo_exige_valor_total():
    a = Asset("FUNDO", total_value=50_000.0)
    assert not a.is_discrete
    assert a.value_for(1234.5) == 1234.5
    with pytest.raises(ValueError, match="requer total_value"):
        Asset("FUNDO")


@pytest.mark.parametrize("kw", [
    dict(min_pct=-0.01),
    dict(max_pct=1.5),
    dict(min_pct=0.03, max_pct=0.02),
    dict(min_cash_pct_after=2.0),
    dict(objective="outro"),
    dict(topup_method="outro"),
    dict(max_issuer_pct=1.1),
    dict(issuer_unknown_policy="outro"),
    dict(time_limit_s=0),
    dict(tiebreak_time_limit_s=-1),
    dict(client_margin=-1),
    dict(client_margin=1.5),
    dict(client_margin=True),
])
def test_config_invalida(kw):
    with pytest.raises(ValueError):
        AllocationConfig(**kw)


def test_client_cash_pct():
    assert Client("A", pl=PL, cash=50_000).cash_pct == pytest.approx(0.05)
    assert Client("A", pl=0.0, cash=50_000).cash_pct == 0.0


# ── Elegibilidade ────────────────────────────────────────────────────────────

def test_lote_discreto_arredonda_minimo_para_cima_e_maximo_para_baixo():
    # PU 700: mínimo 15.000 → 22 cotas (15.400); máximo 20.000 → 28 cotas (19.600)
    asset = Asset("CRA", total_units=1000, unit_price=700.0)
    r = _run([Client("A", PL, 200_000)], [asset], topup=False)
    assert _by_key(r) == {("A", "CRA"): 22}
    r = _run([Client("A", PL, 200_000)], [asset], objective="max_volume")
    assert _by_key(r) == {("A", "CRA"): 28}


def test_lote_maior_que_a_faixa_torna_inelegivel():
    # PU 6.000: mínimo 15.000 → 3 cotas (18.000), máximo 20.000 → 3 cotas: cabe
    # PU 9.000: mínimo → 2 cotas (18.000), máximo → 2 cotas: cabe
    # PU 12.000: mínimo → 2 cotas (24.000) > máximo 20.000 → 1 cota: não cabe
    r = _run([Client("A", PL, 200_000)], [Asset("CRA", total_units=10, unit_price=12_000.0)])
    assert r.allocations == []


def test_caixa_insuficiente_torna_inelegivel():
    # caixa 60.000, caixa mínimo 5% = 50.000 → sobra 10.000 < mínimo de 15.000
    r = _run([Client("A", PL, 60_000)], [Asset("CRA", total_units=100, unit_price=1000.0)])
    assert r.allocations == []


def test_caixa_limita_o_maximo():
    # sobra 68.000 - 50.000 = 18.000 → no máximo 18 cotas (abaixo do teto de 20)
    r = _run([Client("A", PL, 68_000)], [Asset("CRA", total_units=100, unit_price=1000.0)],
             objective="max_volume")
    assert _by_key(r) == {("A", "CRA"): 18}
    assert r.allocations[0].cash_after == pytest.approx(50_000)


def test_posicao_existente_reduz_o_gap():
    c = Client("A", PL, 200_000, existing_positions={"CRA": 5_000})
    asset = Asset("CRA", total_units=100, unit_price=1000.0)
    r = _run([c], [asset], topup=False)
    assert _by_key(r) == {("A", "CRA"): 10}          # 15.000 - 5.000
    a = r.allocations[0]
    assert a.existing_value == 5_000
    assert a.total_exposure == pytest.approx(0.015)
    r = _run([c], [asset], consider_existing=False, topup=False)
    assert _by_key(r) == {("A", "CRA"): 15}


def test_posicao_existente_acima_do_maximo_fica_de_fora():
    c = Client("A", PL, 200_000, existing_positions={"CRA": 25_000})
    r = _run([c], [Asset("CRA", total_units=100, unit_price=1000.0)])
    assert r.allocations == []


def test_posicao_existente_entre_minimo_e_maximo_fica_de_fora():
    """Comportamento atual: com 1,6% já na carteira (mín 1,5%, máx 2%), o gap até o
    mínimo é zero e o cliente vira inelegível, embora coubessem mais 0,4%.
    Decisão em aberto; se mudar, este teste muda junto."""
    c = Client("A", PL, 200_000, existing_positions={"CRA": 16_000})
    r = _run([c, Client("B", PL, 200_000)], [Asset("CRA", total_units=100, unit_price=1000.0)],
             topup=False)
    assert _by_key(r) == {("B", "CRA"): 15}


# ── Emissor ──────────────────────────────────────────────────────────────────

def test_teto_de_emissor_limita_pela_exposicao_existente():
    # teto 5% = 50.000; já tem 32.000 no emissor → folga 18.000
    c = Client("A", PL, 200_000, existing_by_issuer={"BANCO BMG": 32_000})
    asset = Asset("CRA", total_units=100, unit_price=1000.0, issuer="Banco BMG")
    r = _run([c], [asset], max_issuer_pct=0.05, objective="max_volume")
    assert _by_key(r) == {("A", "CRA"): 18}
    a = r.allocations[0]
    assert a.issuer == "BANCO BMG"
    assert a.issuer_exposure_before_pct == pytest.approx(0.032)
    assert a.issuer_exposure_after_pct == pytest.approx(0.050)
    assert a.binding_constraint == "issuer"


def test_emissor_ja_no_teto_fica_de_fora():
    c = Client("A", PL, 200_000, existing_by_issuer={"BMG": 50_000})
    r = _run([c], [Asset("CRA", total_units=100, unit_price=1000.0, issuer="BMG")],
             max_issuer_pct=0.05)
    assert r.allocations == []


def test_teto_de_emissor_desligado_ignora_exposicao():
    c = Client("A", PL, 200_000, existing_by_issuer={"BMG": 500_000})
    r = _run([c], [Asset("CRA", total_units=100, unit_price=1000.0, issuer="BMG")], topup=False)
    assert _by_key(r) == {("A", "CRA"): 15}
    assert r.allocations[0].issuer_exposure_after_pct is None


def test_emissor_desconhecido_avisa_ou_bloqueia():
    asset = Asset("CRA", total_units=100, unit_price=1000.0)
    r = _run([Client("A", PL, 200_000)], [asset], max_issuer_pct=0.05, topup=False)
    assert _by_key(r) == {("A", "CRA"): 15}
    assert any("sem emissor" in w for w in r.warnings)
    r = _run([Client("A", PL, 200_000)], [asset], max_issuer_pct=0.05,
             issuer_unknown_policy="block")
    assert r.allocations == []


def test_teto_de_emissor_vale_para_a_soma_dos_ativos_da_rodada():
    # dois ativos do mesmo emissor, folga 20.000: o segundo (mín 15.000) não cabe
    c = Client("A", PL, 300_000, existing_by_issuer={"BMG": 30_000})
    assets = [Asset("X", total_units=20, unit_price=1000.0, issuer="BMG"),
              Asset("Y", total_units=20, unit_price=1000.0, issuer="BMG")]
    for objective in ("max_clients", "max_volume"):
        r = _run([c], assets, max_issuer_pct=0.05, objective=objective)
        assert sum(a.value for a in r.allocations) <= 20_000 + EPS


# ── Objetivos ────────────────────────────────────────────────────────────────

def test_max_clients_reparte_oferta_escassa_no_minimo():
    # 45 cotas, mínimo 15 por cliente → 3 clientes
    r = _run(_clients(5), [Asset("CRA", total_units=45, unit_price=1000.0)], topup=False)
    assert r.unique_clients == 3
    assert set(_by_key(r).values()) == {15}
    assert r.per_asset["CRA"]["remaining_units"] == 0


def test_max_clients_combina_dois_ativos():
    clients = [Client("A", PL, 100_000), Client("B", PL, 70_000), Client("C", PL, 70_000)]
    assets = [Asset("X", total_units=15, unit_price=1000.0),
              Asset("Y", total_units=30, unit_price=1000.0)]
    r = _run(clients, assets, topup=False)
    assert r.unique_clients == 3
    assert r.total_value_allocated == pytest.approx(45_000)


def test_max_volume_coloca_a_oferta_inteira_e_desempata_por_clientes():
    clients = [Client("P", PL, 200_000), Client("G", 5 * PL, 1_000_000)]
    r = _run(clients, [Asset("CRA", total_units=100, unit_price=1000.0)], objective="max_volume")
    # G sozinho comporta a oferta inteira (2% de 5 mi); com o mesmo volume, o
    # segundo estágio prefere dois clientes
    assert r.total_value_allocated == pytest.approx(100_000)
    assert r.unique_clients == 2
    assert _by_key(r)[("P", "CRA")] >= 15


def test_max_volume_supera_o_guloso():
    # O guloso dava X a A (empate na folga), A ficava sem caixa para Y e o volume
    # parava em 35.000. O ótimo é X para B e Y para os dois.
    clients = [Client("A", PL, 70_000), Client("B", PL, 85_000)]
    assets = [Asset("X", total_units=15, unit_price=1000.0),
              Asset("Y", total_units=40, unit_price=1000.0)]
    r = _run(clients, assets, objective="max_volume", topup=False)
    assert r.total_value_allocated == pytest.approx(55_000)
    assert _by_key(r) == {("A", "Y"): 20, ("B", "X"): 15, ("B", "Y"): 20}


def test_ativo_continuo_aloca_valor_livre():
    r = _run(_clients(2), [Asset("FUNDO", total_value=35_000.0)])
    alloc = _by_key(r)
    assert set(alloc) == {("C00", "FUNDO"), ("C01", "FUNDO")}
    assert sum(alloc.values()) == pytest.approx(35_000)
    for a in r.allocations:
        assert 0.015 - EPS <= a.pct_pl <= 0.02 + EPS


def test_sem_clientes_ou_sem_oferta_cabivel():
    r = _run(_clients(2), [Asset("CRA", total_units=10, unit_price=1000.0)])
    assert r.allocations == [] and r.unique_clients == 0
    assert r.per_asset["CRA"]["remaining_units"] == 10


# ── Top-up ───────────────────────────────────────────────────────────────────

def test_topup_proporcional_ao_pl():
    clients = [Client("A", PL, 200_000), Client("B", 2 * PL, 400_000)]
    # mínimos: A 15, B 30 = 45; sobram 9 → proporcional ao PL: A +3, B +6
    r = _run(clients, [Asset("CRA", total_units=54, unit_price=1000.0)])
    assert _by_key(r) == {("A", "CRA"): 18, ("B", "CRA"): 36}


def test_topup_igualitario():
    """Sobram 9 cotas: 4 para cada um e a última para o maior PL."""
    clients = [Client("A", PL, 200_000), Client("B", 2 * PL, 400_000)]
    r = _run(clients, [Asset("CRA", total_units=54, unit_price=1000.0)], topup_method="equal")
    assert _by_key(r) == {("A", "CRA"): 19, ("B", "CRA"): 35}


def test_topup_respeita_teto_e_nao_cria_cliente_novo():
    # 3 clientes cabem; top-up leva cada um ao máximo (20) e sobram 40 cotas
    r = _run(_clients(3), [Asset("CRA", total_units=100, unit_price=1000.0)])
    assert _by_key(r) == {(f"C0{i}", "CRA"): 20 for i in range(3)}
    assert r.per_asset["CRA"]["remaining_units"] == 40


def test_sem_topup_fica_no_minimo():
    r = _run(_clients(3), [Asset("CRA", total_units=100, unit_price=1000.0)], topup=False)
    assert set(_by_key(r).values()) == {15}


# ── Invariantes em universos aleatórios ──────────────────────────────────────

def _universo(seed: int):
    rng = random.Random(seed)
    issuers = ["BMG", "ITAU", None]
    clients = []
    for i in range(rng.randint(3, 9)):
        pl = rng.uniform(3e5, 5e6)
        clients.append(Client(
            f"K{i}", pl=pl, cash=rng.uniform(0, 0.3) * pl,
            existing_positions={"A0": rng.choice([0.0, 0.005 * pl, 0.025 * pl])},
            existing_by_issuer={"BMG": rng.uniform(0, 0.06) * pl},
        ))
    assets = []
    for j in range(rng.randint(1, 3)):
        issuer = rng.choice(issuers)
        if rng.random() < 0.7:
            assets.append(Asset(f"A{j}", total_units=rng.randint(5, 300),
                                unit_price=rng.choice([100.0, 1000.0, 1059.38, 5000.0]),
                                issuer=issuer))
        else:
            assets.append(Asset(f"A{j}", total_value=rng.uniform(1e4, 5e5), issuer=issuer))
    return clients, assets


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
@pytest.mark.parametrize("topup", [True, False])
def test_invariantes(seed, objective, topup):
    clients, assets = _universo(seed)
    cfg = AllocationConfig(objective=objective, topup=topup, max_issuer_pct=0.05)
    r = AllocationEngine(cfg).allocate(clients, assets)
    cmap = {c.code: c for c in clients}
    amap = {a.ticker: a for a in assets}

    spend: dict[str, float] = {}
    issuer_round: dict[tuple[str, str], float] = {}
    for a in r.allocations:
        c, asset = cmap[a.client_code], amap[a.ticker]
        assert a.units > 0
        if asset.is_discrete:
            assert a.units == int(a.units)
        existing = c.existing_positions.get(a.ticker, 0.0)
        total = existing + a.value
        assert total >= cfg.min_pct * c.pl - EPS
        assert total <= cfg.max_pct * c.pl + EPS
        spend[c.code] = spend.get(c.code, 0.0) + a.value
        if asset.issuer:
            key = (c.code, asset.issuer)
            issuer_round[key] = issuer_round.get(key, 0.0) + a.value

    for code, s in spend.items():
        c = cmap[code]
        assert c.cash - s >= cfg.min_cash_pct_after * c.pl - EPS
    for (code, issuer), v in issuer_round.items():
        c = cmap[code]
        assert c.existing_by_issuer.get(issuer, 0.0) + v <= cfg.max_issuer_pct * c.pl + EPS
    for ticker, info in r.per_asset.items():
        assert info["allocated_units"] <= info["total_units"] + EPS
        assert info["remaining_units"] >= -EPS

    assert r.unique_clients == len({a.client_code for a in r.allocations})
    assert r.total_value_allocated == pytest.approx(sum(a.value for a in r.allocations))


# ── Resultado ────────────────────────────────────────────────────────────────

def test_resultado_dataframe_e_resumo():
    r = _run(_clients(2), [Asset("CRA", total_units=30, unit_price=1000.0),
                           Asset("FUNDO", total_value=40_000.0)])
    df = r.to_dataframe()
    assert list(df.columns) == ["Cliente", "Ativo", "Cotas/Valor", "Valor (R$)", "% PL (nova)",
                                "Exposição total %", "Caixa após (R$)", "Caixa após %"]
    assert len(df) == len(r.allocations)
    texto = r.summary()
    assert "Clientes únicos alocados : 2" in texto
    assert "CRA" in texto and "FUNDO" in texto


def test_caixa_apos_desconta_a_rodada_inteira():
    r = _run([Client("A", PL, 200_000)], [Asset("X", total_units=15, unit_price=1000.0),
                                          Asset("Y", total_units=15, unit_price=1000.0)])
    assert len(r.allocations) == 2
    assert all(a.cash_after == pytest.approx(170_000) for a in r.allocations)


# ── Loader do snapshot ───────────────────────────────────────────────────────

def test_load_snapshot(tmp_path):
    snap = {
        "AAA": {
            "patrimonio_brl": 1_000_000.0,
            "officer_atual": "Otavio Ferreira",
            "distribuicao_por_classe": {"Caixa e Equivalentes": {"saldo_brl": 120_000.0}},
            "posicoes_por_classe": {
                "Renda Fixa": [{"nome": "CRA1", "saldo_brl": 10_000.0},
                               {"nome": "CRA1", "saldo_brl": 5_000.0}],
                "Fundos": [{"ticker": "FUNDO", "saldo_brl": 7_000.0}],
            },
            "concentracao_emissores_rf": {"banco  bmg": {"saldo_brl": 15_000.0}},
            "targets_e_gaps": {
                "Crédito Privado": {"target_pct": 20.0, "atual_pct": 15.5, "gap_pp": 4.5},
                "Ações": {"target_pct": None, "atual_pct": 3.0, "gap_pp": None},
            },
        },
        "BBB": {"patrimonio_brl": 500_000.0, "officer_atual": "Outra Pessoa"},
        "CCC": {"patrimonio_brl": 0.0, "officer_atual": "Otavio Ferreira"},
        "DDD": {"patrimonio_brl": 800_000.0},
    }
    path = tmp_path / "snap.json"
    path.write_text(json.dumps(snap), encoding="utf-8")

    todos = {c.code: c for c in load_snapshot(str(path))}
    assert set(todos) == {"AAA", "BBB", "DDD"}          # PL zero sai
    a = todos["AAA"]
    assert a.cash == 120_000.0
    assert a.existing_positions == {"CRA1": 15_000.0, "FUNDO": 7_000.0}
    assert a.existing_by_issuer == {"BANCO BMG": 15_000.0}
    assert a.officer == "Otavio Ferreira"
    assert a.class_gaps == {"Crédito Privado": pytest.approx(0.045)}
    assert todos["BBB"].class_gaps == {}
    assert todos["BBB"].cash == 0.0

    assert [c.code for c in load_snapshot(str(path), officer_filter="otavio")] == ["AAA"]
    assert {c.code for c in load_snapshot(str(path), exclude=["AAA"])} == {"BBB", "DDD"}


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_parse_asset_cli():
    a = _parse_asset("CRA022008NF:18:1059.38:BANCO BMG")
    assert (a.ticker, a.total_units, a.unit_price, a.issuer) == ("CRA022008NF", 18, 1059.38,
                                                                  "BANCO BMG")
    c = _parse_asset("CRA1:10:1000:BMG:Crédito Privado")
    assert (c.issuer, c.asset_class) == ("BMG", "Crédito Privado")
    assert _parse_asset("FUNDO::5000::Multimercado").asset_class == "Multimercado"
    b = _parse_asset("M8CREDIT::59850.30")
    assert not b.is_discrete and b.total_value == 59850.30 and b.issuer is None
    for ruim in ("CRA:18", ":18:100", "CRA:x:100"):
        with pytest.raises(ValueError):
            _parse_asset(ruim)


# ── Regressões ──────────────────────────────────────────────────────────

def test_max_clients_nao_para_em_seis():
    # 120 cotas, mínimo 15 → cabem 8 clientes
    r = _run(_clients(10), [Asset("CRA", total_units=120, unit_price=1000.0)], topup=False)
    assert r.unique_clients == 8


def test_topup_usa_a_folga_do_emissor():
    # folga no emissor 20.000; X recebe 15 no mínimo e deveria subir para 20 no top-up
    c = Client("A", PL, 300_000, existing_by_issuer={"BMG": 30_000})
    assets = [Asset("X", total_units=20, unit_price=1000.0, issuer="BMG"),
              Asset("Y", total_units=20, unit_price=1000.0, issuer="BMG")]
    r = _run([c], assets, max_issuer_pct=0.05)
    assert sum(a.value for a in r.allocations) == pytest.approx(20_000)


def test_restricao_ativa_sem_teto_de_emissor():
    r = _run([Client("A", PL, 200_000)], [Asset("CRA", total_units=50, unit_price=1000.0)])
    assert _by_key(r) == {("A", "CRA"): 20}
    assert r.allocations[0].binding_constraint == "asset"


def test_continuo_em_centavos_inteiros():
    # oferta com fração de centavo: o MILP trabalha em centavos e o top-up
    # distribui o resto sem passar da oferta
    r = _run(_clients(2), [Asset("FUNDO", total_value=35_000.567)])
    assert r.per_asset["FUNDO"]["remaining_units"] >= -EPS
    assert r.total_value_allocated == pytest.approx(35_000.567, abs=0.01)


# ── Ótimo e desempenho ───────────────────────────────────────────────────────

def _melhor_por_forca_bruta(clients, assets, cfg) -> int:
    """Máximo de clientes únicos testando todos os subconjuntos de pares no mínimo."""
    eng = AllocationEngine(cfg)
    elig = eng._build_eligibility(clients, assets)
    pares = [(c, a) for c in clients for a in assets
             if elig.get((c.code, a.ticker), {}).get("eligible")]
    melhor = 0
    for mask in itertools.product((0, 1), repeat=len(pares)):
        usados = [p for p, m in zip(pares, mask) if m]
        gasto: dict[str, float] = {}
        oferta: dict[str, float] = {}
        emissor: dict[tuple[str, str], float] = {}
        for c, a in usados:
            u = elig[(c.code, a.ticker)]["min_units"]
            v = a.value_for(u)
            gasto[c.code] = gasto.get(c.code, 0.0) + v
            oferta[a.ticker] = oferta.get(a.ticker, 0.0) + u
            if a.issuer:
                emissor[(c.code, a.issuer)] = emissor.get((c.code, a.issuer), 0.0) + v
        cmap = {c.code: c for c in clients}
        if any(cmap[k].cash - v < cfg.min_cash_pct_after * cmap[k].pl - EPS
               for k, v in gasto.items()):
            continue
        if any(v > (a.total_units if a.is_discrete else a.total_value) + EPS
               for a in assets for k, v in oferta.items() if k == a.ticker):
            continue
        if any(cmap[k].existing_by_issuer.get(i, 0.0) + v > cfg.max_issuer_pct * cmap[k].pl + EPS
               for (k, i), v in emissor.items()):
            continue
        melhor = max(melhor, len({c.code for c, _ in usados}))
    return melhor


@pytest.mark.parametrize("seed", range(25))
def test_max_clients_otimo_contra_forca_bruta(seed):
    rng = random.Random(1000 + seed)
    clients = [Client(f"K{i}", pl=PL, cash=rng.uniform(0.05, 0.10) * PL,
                      existing_by_issuer={"BMG": rng.uniform(0, 0.04) * PL})
               for i in range(rng.randint(3, 6))]
    assets = [Asset(f"A{j}", total_units=rng.randint(15, 60), unit_price=1000.0,
                    issuer=rng.choice(["BMG", None]))
              for j in range(rng.randint(1, 2))]
    cfg = AllocationConfig(max_issuer_pct=0.05, topup=False)
    r = AllocationEngine(cfg).allocate(clients, assets)
    assert r.unique_clients == _melhor_por_forca_bruta(clients, assets, cfg)


@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
def test_universo_grande_em_tempo_razoavel(objective):
    # O guloso antigo enumerava C(n, 6) subconjuntos e não terminava com 150.
    rng = random.Random(7)
    clients = []
    for i in range(150):
        pl = rng.uniform(3e5, 3e7)
        clients.append(Client(f"K{i:03d}", pl, rng.uniform(0.0, 0.25) * pl,
                              existing_by_issuer={"BMG": rng.uniform(0, 0.05) * pl}))
    assets = [Asset("CRA", total_units=400, unit_price=1059.38, issuer="BMG"),
              Asset("DEB", total_units=150, unit_price=5000.0, issuer="ITAU"),
              Asset("FUNDO", total_value=2_000_000.0)]
    t0 = time.perf_counter()
    r = _run(clients, assets, objective=objective, max_issuer_pct=0.05)
    assert time.perf_counter() - t0 < 30
    assert r.unique_clients > 0
    assert not any(w.startswith("Solver") for w in r.warnings)


# ── Diagnóstico por cliente ──────────────────────────────────────────────────

def _diag(result) -> dict[tuple[str, str], tuple[str, str | None]]:
    return {(d.client_code, d.ticker): (d.status, d.reason) for d in result.diagnostics}


@pytest.mark.parametrize("client, asset, kw, reason", [
    (Client("A", PL, 200_000), Asset("CRA", total_units=100, unit_price=1000.0),
     dict(max_issuer_pct=0.05, issuer_unknown_policy="block"), "issuer_unknown"),
    (Client("A", PL, 200_000, existing_positions={"CRA": 25_000}),
     Asset("CRA", total_units=100, unit_price=1000.0), {}, "existing_at_max"),
    (Client("A", PL, 200_000, existing_by_issuer={"BMG": 50_000}),
     Asset("CRA", total_units=100, unit_price=1000.0, issuer="BMG"),
     dict(max_issuer_pct=0.05), "issuer_at_cap"),
    (Client("A", PL, 200_000, existing_positions={"CRA": 16_000}),
     Asset("CRA", total_units=100, unit_price=1000.0), {}, "existing_in_range"),
    (Client("A", PL, 200_000, existing_by_issuer={"BMG": 40_000}),
     Asset("CRA", total_units=100, unit_price=1000.0, issuer="BMG"),
     dict(max_issuer_pct=0.05), "issuer_headroom_below_min"),
    (Client("A", PL, 200_000), Asset("CRA", total_units=10, unit_price=12_000.0), {},
     "lot_too_large"),
    (Client("A", PL, 60_000), Asset("CRA", total_units=100, unit_price=1000.0), {},
     "insufficient_cash"),
    (Client("A", PL, 200_000, existing_by_issuer={"BMG": 40_000}),
     Asset("FUNDO", total_value=100_000.0, issuer="BMG"),
     dict(max_issuer_pct=0.05), "issuer_headroom_below_min"),
])
def test_diagnostico_inelegivel(client, asset, kw, reason):
    r = _run([client], [asset], **kw)
    assert r.allocations == []
    assert _diag(r) == {(client.code, asset.ticker): ("ineligible", reason)}
    assert r.diagnostics[0].reason_text == REASONS[reason]


def test_diagnostico_oferta_esgotada():
    r = _run(_clients(2), [Asset("CRA", total_units=15, unit_price=1000.0)])
    assert sorted(_diag(r).values()) == [("allocated", "offer"),
                                         ("not_allocated", "offer_exhausted")]


def test_diagnostico_caixa_usado_na_rodada():
    # disponível 25.000: cabe X ou Y (mínimo 15.000 cada), não os dois
    c = Client("A", PL, 75_000)
    r = _run([c], [Asset("X", total_units=15, unit_price=1000.0),
                   Asset("Y", total_units=15, unit_price=1000.0)])
    assert sorted(_diag(r).values()) == [("allocated", "offer"),
                                         ("not_allocated", "cash_used_in_round")]


def test_diagnostico_emissor_usado_na_rodada():
    c = Client("A", PL, 300_000, existing_by_issuer={"BMG": 30_000})
    r = _run([c], [Asset("X", total_units=20, unit_price=1000.0, issuer="BMG"),
                   Asset("Y", total_units=20, unit_price=1000.0, issuer="BMG")],
             max_issuer_pct=0.05)
    assert sorted(_diag(r).values()) == [("allocated", "asset"),
                                         ("not_allocated", "issuer_used_in_round")]


def test_diagnostico_alocado_com_folga():
    r = _run([Client("A", PL, 200_000)], [Asset("CRA", total_units=100, unit_price=1000.0)],
             topup=False)
    d = r.diagnostics[0]
    assert (d.status, d.reason, d.reason_text) == ("allocated", None, "com folga")
    assert d.allocated_value == 15_000
    assert (d.min_value, d.max_value) == (15_000, 20_000)
    assert d.cash_available == pytest.approx(150_000)


def test_diagnostico_tabela_contagem_e_resumo():
    clients = [Client("A", PL, 200_000), Client("B", PL, 60_000),
               Client("C", PL, 200_000, existing_positions={"CRA": 25_000})]
    r = _run(clients, [Asset("CRA", total_units=100, unit_price=1000.0)])
    assert len(r.diagnostics) == 3
    assert r.reason_counts() == {"CRA": {"insufficient_cash": 1, "existing_at_max": 1}}
    df = r.diagnostics_dataframe()
    assert list(df["Status"]) == ["Alocado", "Inelegível", "Inelegível"]
    assert list(df["Código"]) == ["asset", "insufficient_cash", "existing_at_max"]
    texto = r.summary()
    assert "Sem alocação (2):" in texto
    assert REASONS["insufficient_cash"] in texto


def test_min_pct_zero_aloca_a_partir_de_uma_cota():
    r = _run(_clients(3), [Asset("CRA", total_units=3, unit_price=1000.0)],
             min_pct=0.0, topup=False)
    assert _by_key(r) == {(f"C0{i}", "CRA"): 1 for i in range(3)}


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
@pytest.mark.parametrize("topup", [True, False])
def test_diagnostico_consistente(seed, objective, topup):
    clients, assets = _universo(seed)
    r = _run(clients, assets, objective=objective, topup=topup, max_issuer_pct=0.05)
    assert len(r.diagnostics) == len(clients) * len(assets)
    alocados = {(a.client_code, a.ticker) for a in r.allocations}
    for d in r.diagnostics:
        assert (d.status == "allocated") == ((d.client_code, d.ticker) in alocados)
        if d.status == "ineligible":
            assert d.reason in REASONS
        if d.status == "not_allocated":
            # com o ótimo, um par elegível só fica de fora se a rodada usou o que ele
            # precisava (oferta, caixa ou emissor)
            assert d.reason in ("offer_exhausted", "cash_used_in_round",
                                "issuer_used_in_round")


# ── Critério de desempate ────────────────────────────────────────────────────

CRED = "Crédito Privado"


def _cra(units: int, **kw) -> Asset:
    return Asset("CRA", total_units=units, unit_price=1000.0, asset_class=CRED, **kw)


@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
def test_desempate_gap_da_classe(objective):
    # só cabe um cliente; B é o mais abaixo da meta e C está acima (gap negativo)
    clients = [Client("A", PL, 200_000, class_gaps={CRED: 0.0}),
               Client("B", PL, 200_000, class_gaps={CRED: 0.05}),
               Client("C", PL, 200_000, class_gaps={CRED: -0.03})]
    r = _run(clients, [_cra(15)], objective=objective)
    assert set(_by_key(r)) == {("B", "CRA")}
    assert not any("Desempate" in w for w in r.warnings)
    assert not any("abaixo da meta" in w for w in r.warnings)


@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
def test_desempate_caixa_ocioso(objective):
    clients = [Client("A", PL, 100_000), Client("B", PL, 200_000), Client("C", PL, 150_000)]
    r = _run(clients, [_cra(15)], objective=objective, tiebreak="idle_cash")
    assert set(_by_key(r)) == {("B", "CRA")}


def test_desempate_equilibrio_entre_officers():
    # cabem dois clientes; o volume preferiria dois de X (lote mínimo maior)
    clients = [Client("A", 2 * PL, 400_000, officer="X"),
               Client("B", 2 * PL, 400_000, officer="X"),
               Client("C", 2 * PL, 400_000, officer="X"),
               Client("D", PL, 200_000, officer="Y")]
    asset = Asset("CRA", total_units=60, unit_price=1000.0)
    por_volume = _run(clients, [asset], tiebreak="volume", topup=False)
    assert por_volume.unique_clients == 2
    assert ("D", "CRA") not in _by_key(por_volume)
    por_officer = _run(clients, [asset], tiebreak="officer_balance", topup=False)
    assert por_officer.unique_clients == 2
    assert ("D", "CRA") in _by_key(por_officer)


def test_desempate_por_volume_favorece_lote_maior():
    clients = [Client("P", PL, 200_000), Client("G", 2 * PL, 400_000)]
    r = _run(clients, [Asset("CRA", total_units=30, unit_price=1000.0)],
             tiebreak="volume", topup=False)
    assert _by_key(r) == {("G", "CRA"): 30}


def test_desempate_gap_sem_classe_avisa_e_usa_volume():
    clients = [Client("P", PL, 200_000, class_gaps={CRED: 0.10}),
               Client("G", 2 * PL, 400_000)]
    r = _run(clients, [Asset("CRA", total_units=30, unit_price=1000.0)], topup=False)
    assert _by_key(r) == {("G", "CRA"): 30}
    assert any("sem classe para CRA" in w for w in r.warnings)


def test_desempate_nao_muda_o_objetivo_principal():
    # 120 cotas, mínimo 15: cabem 8 clientes com qualquer critério
    clients = [Client(f"C{i}", PL, 200_000, officer=f"O{i % 3}",
                      class_gaps={CRED: i / 100}) for i in range(10)]
    for tiebreak in ("class_gap", "idle_cash", "officer_balance", "volume"):
        r = _run(clients, [_cra(120)], tiebreak=tiebreak, topup=False)
        assert r.unique_clients == 8, tiebreak
    gap = _run(clients, [_cra(120)], topup=False)
    assert {k[0] for k in _by_key(gap)} == {f"C{i}" for i in range(2, 10)}


def test_config_desempate_invalido():
    with pytest.raises(ValueError, match="tiebreak"):
        AllocationConfig(tiebreak="outro")


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("tiebreak", ["class_gap", "idle_cash", "officer_balance"])
@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
def test_desempate_mantem_invariantes_e_objetivo(seed, tiebreak, objective):
    clients, assets = _universo(seed)
    for k, c in enumerate(clients):
        c.officer = f"O{k % 3}"
        c.class_gaps = {CRED: (k % 4 - 1) / 50}
    for a in assets:
        a.asset_class = CRED
    base = _run(clients, assets, objective=objective, tiebreak="volume",
                max_issuer_pct=0.05, topup=False)
    r = _run(clients, assets, objective=objective, tiebreak=tiebreak,
             max_issuer_pct=0.05, topup=False)
    if objective == "max_clients":
        assert r.unique_clients == base.unique_clients
    else:
        assert r.total_value_allocated == pytest.approx(base.total_value_allocated, abs=0.01)
    cmap = {c.code: c for c in clients}
    gasto: dict[str, float] = {}
    for a in r.allocations:
        gasto[a.client_code] = gasto.get(a.client_code, 0.0) + a.value
    for code, s in gasto.items():
        c = cmap[code]
        assert c.cash - s >= 0.05 * c.pl - EPS


# ── Margem de clientes ───────────────────────────────────────────────────────

def _margem_clients():
    # A e B (PL 500 mil, lote 8) cabem juntos em 16 cotas; G (PL 1 mi, lote 15) só sozinho
    return [Client("A", PL / 2, 200_000, class_gaps={CRED: 0.0}),
            Client("B", PL / 2, 200_000, class_gaps={CRED: 0.0}),
            Client("G", PL, 200_000, class_gaps={CRED: 0.05})]


@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
def test_margem_zero_mantem_o_maximo(objective):
    r = _run(_margem_clients(), [_cra(16)], objective=objective, topup=False)
    assert {k[0] for k in _by_key(r)} == {"A", "B"}
    assert r.unique_clients == r.max_clients_possible == 2


@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
@pytest.mark.parametrize("margem", [1, 5])
def test_margem_deixa_o_criterio_decidir(objective, margem):
    r = _run(_margem_clients(), [_cra(16)], objective=objective, topup=False,
             client_margin=margem)
    assert {k[0] for k in _by_key(r)} == {"G"}
    assert r.unique_clients == 1 and r.max_clients_possible == 2
    if objective == "max_volume":
        assert r.total_value_allocated == pytest.approx(16_000)


def _sem_criterio_clients():
    # A e B (lote 8) cabem juntos em 20 cotas; G (PL 1,2 mi, lote 18) tem lote maior que A+B
    return [Client("A", PL / 2, 200_000, officer="X", class_gaps={CRED: 0.0}),
            Client("B", PL / 2, 200_000, officer="X", class_gaps={CRED: 0.0}),
            Client("G", 1.2 * PL, 200_000, officer="X", class_gaps={CRED: 0.0})]


@pytest.mark.parametrize("tiebreak", ["officer_balance", "class_gap", "idle_cash", "volume"])
@pytest.mark.parametrize("topup", [True, False])
def test_margem_sem_criterio_nao_cede_cliente(tiebreak, topup):
    clients = _sem_criterio_clients()
    if tiebreak == "idle_cash":  # caixa no mínimo: nota zero para todos
        clients = [Client(c.code, c.pl, 0.05 * c.pl + 20_000, officer="X") for c in clients]
    r = _run(clients, [_cra(20)], tiebreak=tiebreak, topup=topup, client_margin=1)
    assert {k[0] for k in _by_key(r)} == {"A", "B"}


def test_margem_nao_cede_cliente_de_nota_zero_por_volume():
    # H tem gap; A, B e G não. H+A+B (3 clientes) e H+G (2) têm a mesma nota.
    clients = [Client("H", PL / 2, 200_000, class_gaps={CRED: 0.05}),
               Client("A", PL / 2, 200_000, class_gaps={CRED: 0.0}),
               Client("B", PL / 2, 200_000, class_gaps={CRED: 0.0}),
               Client("G", 1.4 * PL, 200_000, class_gaps={CRED: 0.0})]
    r = _run(clients, [_cra(30)], topup=False, client_margin=1)
    assert {k[0] for k in _by_key(r)} == {"H", "A", "B"}


@pytest.mark.parametrize("seed", range(10))
@pytest.mark.parametrize("objective", ["max_clients", "max_volume"])
@pytest.mark.parametrize("topup", [True, False])
def test_margem_zero_igual_ao_padrao(seed, objective, topup):
    clients, assets = _universo(seed)
    base = _run(clients, assets, objective=objective, topup=topup)
    r = _run(clients, assets, objective=objective, topup=topup, client_margin=0)
    assert _by_key(r) == _by_key(base)
    assert r.max_clients_possible is None or r.unique_clients >= r.max_clients_possible


def test_margem_com_topup_respeita_o_piso():
    r = _run(_margem_clients(), [_cra(16)], client_margin=1)
    assert r.unique_clients >= r.max_clients_possible - 1


def test_resumo_mostra_clientes_cedidos():
    r = _run(_margem_clients(), [_cra(16)], topup=False, client_margin=1)
    assert "Clientes: 1 de 2 possíveis (margem 1)" in r.summary()
    assert "possíveis" not in _run(_margem_clients(), [_cra(16)], topup=False).summary()


def test_desempate_gap_sem_carteira_abaixo_da_meta_avisa():
    clients = [Client("P", PL, 200_000, class_gaps={CRED: -0.01}),
               Client("G", 2 * PL, 400_000, class_gaps={CRED: 0.0})]
    r = _run(clients, [_cra(30)], topup=False)
    assert _by_key(r) == {("G", "CRA"): 30}
    assert any("nenhuma carteira elegível abaixo da meta" in w for w in r.warnings)
