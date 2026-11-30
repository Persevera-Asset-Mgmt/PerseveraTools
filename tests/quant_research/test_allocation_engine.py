"""Motor de alocação de ofertas (allocation_engine): restrições, objetivos, top-up,
loader do snapshot e CLI. Offline.

Os testes ``xfail(strict=True)`` descrevem bugs conhecidos: passam a falhar (XPASS)
quando o bug é corrigido, e aí o marcador sai.
"""
import json
import random

import pytest

from persevera_tools.quant_research.allocation_engine import (
    AllocationConfig, AllocationEngine, Asset, Client, load_snapshot, normalize_issuer)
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


def test_max_volume_prioriza_quem_comporta_mais():
    clients = [Client("P", PL, 200_000), Client("G", 5 * PL, 1_000_000)]
    r = _run(clients, [Asset("CRA", total_units=100, unit_price=1000.0)], objective="max_volume")
    # G comporta até 100.000 (2% de 5 mi) e fica com a oferta inteira
    assert _by_key(r) == {("G", "CRA"): 100}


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
    """Sobram 9 cotas. A cota de cada cliente sai do remanescente já reduzido pelos
    anteriores na mesma volta (A: 9/2 → 4; B: 5/2 → 2; ...), então o resultado
    depende da ordem e não é exatamente igual. Registra o comportamento atual."""
    clients = [Client("A", PL, 200_000), Client("B", 2 * PL, 400_000)]
    r = _run(clients, [Asset("CRA", total_units=54, unit_price=1000.0)], topup_method="equal")
    assert _by_key(r) == {("A", "CRA"): 20, ("B", "CRA"): 34}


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
    assert todos["BBB"].cash == 0.0

    assert [c.code for c in load_snapshot(str(path), officer_filter="otavio")] == ["AAA"]
    assert {c.code for c in load_snapshot(str(path), exclude=["AAA"])} == {"BBB", "DDD"}


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_parse_asset_cli():
    a = _parse_asset("CRA022008NF:18:1059.38:BANCO BMG")
    assert (a.ticker, a.total_units, a.unit_price, a.issuer) == ("CRA022008NF", 18, 1059.38,
                                                                  "BANCO BMG")
    b = _parse_asset("M8CREDIT::59850.30")
    assert not b.is_discrete and b.total_value == 59850.30 and b.issuer is None
    for ruim in ("CRA:18", ":18:100", "CRA:x:100"):
        with pytest.raises(ValueError):
            _parse_asset(ruim)


# ── Bugs conhecidos ──────────────────────────────────────────────────────────

@pytest.mark.xfail(strict=True, reason="max_clients enumera no máximo 6 clientes no ativo principal")
def test_bug_max_clients_limitado_a_seis():
    # 120 cotas, mínimo 15 → cabem 8 clientes
    r = _run(_clients(10), [Asset("CRA", total_units=120, unit_price=1000.0)], topup=False)
    assert r.unique_clients == 8


@pytest.mark.xfail(strict=True, reason="top-up compara a folga do emissor (incremental) com a "
                                       "posição total do cliente")
def test_bug_topup_ignora_folga_do_emissor():
    # folga no emissor 20.000; X recebe 15 no mínimo e deveria subir para 20 no top-up
    c = Client("A", PL, 300_000, existing_by_issuer={"BMG": 30_000})
    assets = [Asset("X", total_units=20, unit_price=1000.0, issuer="BMG"),
              Asset("Y", total_units=20, unit_price=1000.0, issuer="BMG")]
    r = _run([c], assets, max_issuer_pct=0.05)
    assert sum(a.value for a in r.allocations) == pytest.approx(20_000)


@pytest.mark.xfail(strict=True, reason="binding_constraint só é calculado com teto de emissor ligado")
def test_bug_restricao_vazia_sem_teto_de_emissor():
    r = _run([Client("A", PL, 200_000)], [Asset("CRA", total_units=50, unit_price=1000.0)])
    assert _by_key(r) == {("A", "CRA"): 20}
    assert r.allocations[0].binding_constraint == "asset"
