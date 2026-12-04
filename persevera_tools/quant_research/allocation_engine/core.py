"""
core.py
=======
Dataclasses e motor de alocação de ativos agnóstico a instrumento.

Suporta:
- Ativos discretos: CRA, CRI, Debêntures (alocação em cotas inteiras)
- Ativos contínuos: Fundos, ETFs (alocação em R$ livre)

Restrições configuráveis:
- Alocação por cliente entre [min_pct, max_pct] do PL
- Exposição máxima por emissor (max_issuer_pct), via concentracao_emissores_rf no snapshot
- Caixa mínimo pós-alocação (min_cash_pct_after)
- Posição existente (opcional): considera exposição atual no cálculo do gap

Objetivo configurável:
- 'max_clients': maximiza número de clientes únicos alocados
- 'max_volume': maximiza volume total alocado (dentro das restrições)

A atribuição é um problema de programação inteira mista (MILP), resolvido pelo
HiGHS via ``scipy.optimize.milp`` em estágios lexicográficos (cada um com os
anteriores fixados por restrição):
- max_clients: 1) máximo de clientes únicos; 2) critério de desempate, cada par
  cliente × ativo no seu lote mínimo. O top-up distribui o resto.
- max_volume: 1) máximo de volume, cada par entre o mínimo e o máximo;
  2) máximo de clientes únicos; 3) critério de desempate.

O critério de desempate (``AllocationConfig.tiebreak``) decide entre soluções
empatadas no objetivo principal: 'class_gap' (carteiras mais abaixo da meta da
classe do ativo), 'idle_cash' (mais caixa ocioso), 'officer_balance' (espalha
entre officers) ou 'volume' (maior volume).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

# Quanto o estágio 2 pode perder do volume ótimo do estágio 1 (R$): só a folga
# numérica do solver, abaixo de um centavo.
_VOLUME_TOL = 0.005
# Gap relativo aceito no estágio do critério de desempate (ou do volume no
# lote mínimo, com tiebreak='volume'). Contagens de clientes usam 0,999/n.
_TIEBREAK_GAP = 1e-3

TIEBREAKS = ("class_gap", "idle_cash", "officer_balance", "volume")
# Ganho mínimo do critério (notas em [0, 1]) para a margem trocar clientes.
_MARGIN_MIN_GAIN = 1e-6
# Peso total do volume quando ele só separa empates do critério escolhido.
_VOLUME_EPS = 1e-3


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalize_issuer(issuer: Optional[str]) -> Optional[str]:
    """Normaliza nome de emissor para comparação consistente."""
    if not issuer:
        return None
    return " ".join(issuer.upper().split())


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class Asset:
    """
    Representa um ativo a ser alocado.

    Para ativos discretos (CRA, CRI, Debênture):
        unit_price  = preço por cota/unidade
        total_units = número de cotas disponíveis
        total_value = calculado automaticamente

    Para ativos contínuos (Fundos, ETFs):
        unit_price  = None
        total_units = None
        total_value = valor total disponível em R$
    """
    ticker: str
    total_units: Optional[int] = None    # None → contínuo
    unit_price: Optional[float] = None   # None → contínuo
    total_value: Optional[float] = None  # obrigatório se contínuo
    issuer: Optional[str] = None         # emissor; chave compatível com o snapshot
    asset_class: Optional[str] = None    # classe da política (desempate 'class_gap')

    def __post_init__(self):
        if self.issuer is not None:
            self.issuer = normalize_issuer(self.issuer)
        if self.is_discrete:
            self.total_value = self.total_units * self.unit_price
        elif self.total_value is None:
            raise ValueError(f"Ativo contínuo '{self.ticker}' requer total_value.")

    @property
    def is_discrete(self) -> bool:
        return self.unit_price is not None and self.total_units is not None

    def value_for(self, units_or_value: float) -> float:
        """Converte cotas → R$ (discreto) ou passa o valor direto (contínuo)."""
        return units_or_value * self.unit_price if self.is_discrete else units_or_value

    def units_for(self, value: float) -> float:
        """Converte R$ → cotas (discreto) ou R$ (contínuo)."""
        return value / self.unit_price if self.is_discrete else value


@dataclass
class Client:
    """
    Representa um cliente/portfólio.

    existing_positions: dict {ticker: valor_atual_em_brl}
        Usado quando AllocationConfig.consider_existing = True
        para calcular o gap até o target.

    existing_by_issuer: dict {emissor: valor_atual_em_brl}
        Exposição agregada em RF por emissor (concentracao_emissores_rf).

    officer: nome do assessor/officer (filtros e desempate 'officer_balance').

    class_gaps: dict {classe: meta - atual}, em fração do PL (targets_e_gaps do
        snapshot). Usado no desempate 'class_gap'.
    """
    code: str
    pl: float
    cash: float
    existing_positions: dict[str, float] = field(default_factory=dict)
    existing_by_issuer: dict[str, float] = field(default_factory=dict)
    officer: Optional[str] = None
    # {classe: meta - atual, em fração do PL}; positivo = abaixo da meta
    class_gaps: dict[str, float] = field(default_factory=dict)

    @property
    def cash_pct(self) -> float:
        return self.cash / self.pl if self.pl > 0 else 0.0


@dataclass
class AllocationConfig:
    """Parâmetros globais da alocação."""
    min_pct: float = 0.015            # exposição mínima por ativo (% PL)
    max_pct: float = 0.020            # exposição máxima por ativo (% PL)
    min_cash_pct_after: float = 0.05  # caixa mínimo pós-alocação (% PL)
    consider_existing: bool = True    # descontar posição existente do gap
    objective: str = "max_clients"    # 'max_clients' | 'max_volume'
    topup: bool = True                # distribuir cotas/valor remanescente
    topup_method: str = "proportional"  # 'proportional' | 'equal'
    max_issuer_pct: Optional[float] = None  # teto por emissor (% PL); None = desligado
    issuer_unknown_policy: str = "warn_allow"  # 'warn_allow' | 'block'
    time_limit_s: float = 60.0           # limite do solver no objetivo principal
    tiebreak_time_limit_s: float = 15.0  # limite no desempate (2º estágio)
    tiebreak: str = "class_gap"       # ver TIEBREAKS
    # Quantos clientes abaixo do máximo o desempate pode ceder (0 = sempre o máximo)
    client_margin: int = 0

    def __post_init__(self):
        if (not isinstance(self.client_margin, int) or isinstance(self.client_margin, bool)
                or self.client_margin < 0):
            raise ValueError(
                f"client_margin deve ser um inteiro >= 0, recebido: {self.client_margin!r}"
            )
        if self.tiebreak not in TIEBREAKS:
            raise ValueError(
                f"tiebreak deve ser um de {TIEBREAKS}, recebido: '{self.tiebreak}'"
            )
        for name in ("time_limit_s", "tiebreak_time_limit_s"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} deve ser > 0, recebido: {getattr(self, name)}")
        if not 0.0 <= self.min_pct <= 1.0:
            raise ValueError(f"min_pct deve estar em [0, 1], recebido: {self.min_pct}")
        if not 0.0 <= self.max_pct <= 1.0:
            raise ValueError(f"max_pct deve estar em [0, 1], recebido: {self.max_pct}")
        if self.min_pct > self.max_pct:
            raise ValueError(
                f"min_pct ({self.min_pct}) não pode ser maior que max_pct ({self.max_pct})"
            )
        if not 0.0 <= self.min_cash_pct_after <= 1.0:
            raise ValueError(
                f"min_cash_pct_after deve estar em [0, 1], recebido: {self.min_cash_pct_after}"
            )
        if self.objective not in ("max_clients", "max_volume"):
            raise ValueError(
                f"objective deve ser 'max_clients' ou 'max_volume', recebido: '{self.objective}'"
            )
        if self.topup_method not in ("proportional", "equal"):
            raise ValueError(
                f"topup_method deve ser 'proportional' ou 'equal', recebido: '{self.topup_method}'"
            )
        if self.max_issuer_pct is not None and not 0.0 <= self.max_issuer_pct <= 1.0:
            raise ValueError(
                f"max_issuer_pct deve estar em [0, 1], recebido: {self.max_issuer_pct}"
            )
        if self.issuer_unknown_policy not in ("warn_allow", "block"):
            raise ValueError(
                f"issuer_unknown_policy deve ser 'warn_allow' ou 'block', "
                f"recebido: '{self.issuer_unknown_policy}'"
            )


@dataclass
class ClientAllocation:
    """Resultado de alocação de um ativo para um cliente."""
    client_code: str
    ticker: str
    units: float          # cotas (discreto) ou R$ (contínuo)
    value: float          # R$
    pct_pl: float         # % do PL do cliente
    existing_value: float # posição existente em R$
    total_exposure: float # existing + novo, em % PL
    cash_before: float
    cash_after: float     # caixa após TODAS as alocações do cliente nesta rodada
    cash_pct_after: float
    issuer: Optional[str] = None
    issuer_exposure_before_pct: Optional[float] = None
    issuer_exposure_after_pct: Optional[float] = None
    # O que impede aumentar a alocação: 'asset' (max_pct), 'issuer' (teto do
    # emissor), 'cash' (caixa mínimo), 'offer' (oferta esgotada) ou None (há folga).
    binding_constraint: Optional[str] = None


# Motivo de cada par cliente × ativo no diagnóstico. Inelegível: o par não cabe
# nem sozinho. Não alocado: cabia sozinho, mas a rodada usou o que ele precisava.
# Alocado: o código diz o que impede aumentar (ver ClientAllocation).
REASONS: dict[str, str] = {
    # inelegível
    "issuer_unknown": "ativo sem emissor e política 'block'",
    "existing_at_max": "posição existente já no máximo por ativo",
    "issuer_at_cap": "exposição ao emissor já no teto",
    "existing_in_range": "posição existente já entre o mínimo e o máximo",
    "issuer_headroom_below_min": "folga do emissor menor que o lote mínimo",
    "lot_too_large": "lote mínimo acima do máximo por ativo (PU alto para o PL)",
    "insufficient_cash": "caixa disponível menor que o lote mínimo",
    # não alocado
    "offer_exhausted": "oferta esgotada por outros clientes",
    "cash_used_in_round": "caixa usado por outros ativos da rodada",
    "issuer_used_in_round": "folga do emissor usada por outros ativos da rodada",
    "not_selected": "preterido pelo otimizador",
    # alocado
    "asset": "no máximo por ativo",
    "issuer": "no teto do emissor",
    "cash": "no caixa mínimo",
    "offer": "oferta esgotada",
}


@dataclass
class ClientDiagnostic:
    """Situação de um par cliente × ativo ao fim da rodada."""
    client_code: str
    ticker: str
    status: str                  # 'allocated' | 'not_allocated' | 'ineligible'
    reason: Optional[str]        # código de REASONS; None = alocado com folga
    allocated_value: float       # R$ alocado nesta rodada
    min_value: Optional[float]   # lote mínimo em R$ (None se o par nem teve faixa)
    max_value: Optional[float]   # máximo em R$ com o par isolado
    cash_available: float        # caixa acima do mínimo, antes da rodada
    existing_value: float        # posição existente no ativo
    existing_issuer_value: float # exposição existente ao emissor

    @property
    def reason_text(self) -> str:
        if self.reason is None:
            return "com folga" if self.status == "allocated" else ""
        return REASONS.get(self.reason, self.reason)


@dataclass
class AllocationResult:
    """Resultado completo da rodada de alocação."""
    allocations: list[ClientAllocation]
    unique_clients: int
    total_value_allocated: float
    per_asset: dict[str, dict]   # {ticker: {allocated, remaining, n_clients, is_discrete}}
    config: AllocationConfig
    warnings: list[str] = field(default_factory=list)
    diagnostics: list[ClientDiagnostic] = field(default_factory=list)
    # Máximo de clientes provado na etapa de clientes do solver (None sem par elegível)
    max_clients_possible: Optional[int] = None

    def diagnostics_dataframe(self):
        """Um registro por par cliente × ativo, com status e motivo (requer pandas)."""
        import pandas as pd
        status_pt = {"allocated": "Alocado", "not_allocated": "Não alocado",
                     "ineligible": "Inelegível"}
        rows = [{
            "Cliente": d.client_code,
            "Ativo": d.ticker,
            "Status": status_pt[d.status],
            "Motivo": d.reason_text,
            "Código": d.reason,
            "Alocado (R$)": round(d.allocated_value, 2),
            "Lote mínimo (R$)": None if d.min_value is None else round(d.min_value, 2),
            "Máximo (R$)": None if d.max_value is None else round(d.max_value, 2),
            "Caixa disponível (R$)": round(d.cash_available, 2),
            "Posição existente (R$)": round(d.existing_value, 2),
            "Emissor existente (R$)": round(d.existing_issuer_value, 2),
        } for d in self.diagnostics]
        return pd.DataFrame(rows)

    def reason_counts(self) -> dict[str, dict[str, int]]:
        """{ticker: {código: n}} dos pares não alocados ou inelegíveis."""
        counts: dict[str, dict[str, int]] = {}
        for d in self.diagnostics:
            if d.status == "allocated":
                continue
            per = counts.setdefault(d.ticker, {})
            per[d.reason] = per.get(d.reason, 0) + 1
        return counts

    def to_dataframe(self):
        """Converte para pandas DataFrame (requer pandas instalado)."""
        import pandas as pd
        rows = []
        for a in self.allocations:
            rows.append({
                "Cliente": a.client_code,
                "Ativo": a.ticker,
                "Cotas/Valor": a.units,
                "Valor (R$)": round(a.value, 2),
                "% PL (nova)": round(a.pct_pl * 100, 2),
                "Exposição total %": round(a.total_exposure * 100, 2),
                "Caixa após (R$)": round(a.cash_after, 2),
                "Caixa após %": round(a.cash_pct_after * 100, 2),
            })
        return pd.DataFrame(rows)

    def summary(self) -> str:
        lines = [
            f"=== Resultado de Alocação ===",
            f"Clientes únicos alocados : {self.unique_clients}",
            f"Volume total alocado     : R${self.total_value_allocated:,.2f}",
        ]
        if (self.max_clients_possible is not None
                and self.unique_clients < self.max_clients_possible):
            lines.append(
                f"Clientes: {self.unique_clients} de {self.max_clients_possible} possíveis "
                f"(margem {self.config.client_margin})"
            )
        lines.append("")
        if self.warnings:
            lines.append("Avisos:")
            for warning in self.warnings:
                lines.append(f"  - {warning}")
            lines.append("")
        for ticker, info in self.per_asset.items():
            discrete = info.get("is_discrete", True)
            unit_label = "cotas" if discrete else "R$"
            lines.append(f"  {ticker}")
            val_str = f"R${info['allocated_value']:,.2f}" if info['allocated_units'] else '-'
            lines.append(f"    Alocado  : {info['allocated_units']} "
                         f"de {info['total_units']} {unit_label} ({val_str})")
            lines.append(f"    Restante : {info['remaining_units']} {unit_label}"
                         f" / R${info['remaining_value']:,.2f}")
            lines.append(f"    Clientes : {info['n_clients']}")
            fora = self.reason_counts().get(ticker, {})
            if fora:
                lines.append(f"    Sem alocação ({sum(fora.values())}):")
                for code, n in sorted(fora.items(), key=lambda kv: (-kv[1], kv[0] or "")):
                    lines.append(f"      {n:>4}  {REASONS.get(code, code)}")
        lines.append("")
        col_label = "Cotas/R$"
        lines.append(f"{'Cliente':<8}  {'Ativo':<14}  {col_label:>8}  "
                     f"{'Valor R$':>12}  {'%PL':>6}  {'Cx após':>8}")
        lines.append("-" * 64)
        for a in sorted(self.allocations, key=lambda x: (x.ticker, x.client_code)):
            units_str = f"{int(a.units)}" if float(a.units).is_integer() else f"{a.units:.2f}"
            lines.append(f"{a.client_code:<8}  {a.ticker:<14}  {units_str:>6}  "
                         f"R${a.value:>10,.2f}  {a.pct_pl*100:>5.2f}%  "
                         f"{a.cash_pct_after*100:>7.1f}%")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Core engine
# ---------------------------------------------------------------------------

class AllocationEngine:
    """
    Motor de alocação multi-ativo.

    Exemplo de uso:
        engine = AllocationEngine(config)
        result = engine.allocate(clients, assets)
        print(result.summary())
    """

    def __init__(self, config: Optional[AllocationConfig] = None):
        self.config = config or AllocationConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def allocate(
        self,
        clients: list[Client],
        assets: list[Asset],
    ) -> AllocationResult:
        """
        Ponto de entrada principal.

        Retorna AllocationResult com todas as alocações e metadados.
        """
        cfg = self.config
        warnings = self._collect_warnings(assets)

        # 1. Para cada (cliente, ativo): calcular range válido de alocação
        eligibility = self._build_eligibility(clients, assets)

        # 2. Otimizar: atribuir ativos a clientes (MILP)
        raw, solver_warnings, max_clients = self._optimize(clients, assets, eligibility)
        warnings.extend(solver_warnings)

        # 3. Top-up: distribuir cotas remanescentes dentro do max_pct
        if cfg.topup:
            raw = self._topup(clients, assets, raw, eligibility)

        # 4. Montar resultado
        result = self._build_result(clients, assets, raw, warnings, eligibility)
        result.max_clients_possible = max_clients
        return result

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------

    def _collect_warnings(self, assets: list[Asset]) -> list[str]:
        warnings: list[str] = []
        if self.config.tiebreak == "class_gap":
            sem_classe = [a.ticker for a in assets if not a.asset_class]
            if sem_classe:
                warnings.append(
                    "Desempate por gap da classe: sem classe para "
                    + ", ".join(sem_classe) + "; nesses ativos o desempate é por volume."
                )
        if self.config.max_issuer_pct is None:
            return warnings
        for asset in assets:
            if not asset.issuer:
                if self.config.issuer_unknown_policy == "warn_allow":
                    warnings.append(
                        f"Ativo '{asset.ticker}' sem emissor definido; "
                        "limite por emissor ignorado para este ativo."
                    )
        return warnings

    def _issuer_headroom(
        self,
        client: Client,
        asset: Asset,
        issuer_allocated: Optional[dict[tuple[str, str], float]] = None,
    ) -> Optional[float]:
        """Folga em R$ até max_issuer_pct, ou None se limite desligado."""
        cfg = self.config
        if cfg.max_issuer_pct is None or not asset.issuer:
            return None
        pl = client.pl
        if pl <= 0:
            return 0.0
        round_val = 0.0
        if issuer_allocated is not None:
            round_val = issuer_allocated.get((client.code, asset.issuer), 0.0)
        existing = client.existing_by_issuer.get(asset.issuer, 0.0)
        return max(0.0, cfg.max_issuer_pct * pl - existing - round_val)

    def _build_eligibility(
        self,
        clients: list[Client],
        assets: list[Asset],
    ) -> dict[tuple[str, str], dict]:
        """
        Faixa válida de cada par cliente × ativo, considerado isoladamente.

        Retorna {(client_code, ticker): {eligible, reason, min_units, max_units,
        min_val, max_val, cash_available, ...}}. ``reason`` é um código de
        ``REASONS`` quando o par é inelegível. O mínimo é ``min_pct`` do PL menos a
        posição existente, e nunca menos que uma cota (discreto) ou um centavo
        (contínuo); com ``min_pct = 0``, isso permite alocar qualquer lote.
        """
        cfg = self.config
        result = {}

        for client in clients:
            for asset in assets:
                pl = client.pl
                existing = client.existing_positions.get(asset.ticker, 0.0)                     if cfg.consider_existing else 0.0
                existing_issuer = client.existing_by_issuer.get(asset.issuer, 0.0)                     if asset.issuer else 0.0
                max_spend = client.cash - cfg.min_cash_pct_after * pl
                base = {
                    "eligible": False,
                    "existing": existing,
                    "existing_pct": existing / pl if pl > 0 else 0.0,
                    "existing_issuer": existing_issuer,
                    "cash_available": max_spend,
                    "issuer": asset.issuer,
                }
                key = (client.code, asset.ticker)

                def ineligible(reason: str, **extra) -> None:
                    result[key] = {**base, "reason": reason, **extra}

                issuer_cap_on = cfg.max_issuer_pct is not None and bool(asset.issuer)
                if (cfg.max_issuer_pct is not None and not asset.issuer
                        and cfg.issuer_unknown_policy == "block"):
                    ineligible("issuer_unknown")
                    continue
                if existing >= cfg.max_pct * pl:
                    ineligible("existing_at_max")
                    continue
                if issuer_cap_on and existing_issuer >= cfg.max_issuer_pct * pl:
                    ineligible("issuer_at_cap")
                    continue
                if existing > 0 and existing >= cfg.min_pct * pl:
                    ineligible("existing_in_range")
                    continue

                target_min_val = cfg.min_pct * pl - existing
                target_max_val = cfg.max_pct * pl - existing
                issuer_headroom = None
                if issuer_cap_on:
                    issuer_headroom = cfg.max_issuer_pct * pl - existing_issuer
                    target_max_val = min(target_max_val, issuer_headroom)

                if asset.is_discrete:
                    min_u = max(1, math.ceil(target_min_val / asset.unit_price - 1e-9))
                    max_u = math.floor(target_max_val / asset.unit_price + 1e-9)
                    min_v = min_u * asset.unit_price
                    max_v = max_u * asset.unit_price
                else:
                    min_u = max(0.01, target_min_val)
                    max_u = target_max_val
                    min_v, max_v = min_u, max_u

                if min_u > max_u:
                    by_issuer = issuer_headroom is not None and issuer_headroom < min_v
                    ineligible(
                        "issuer_headroom_below_min" if by_issuer else "lot_too_large",
                        min_units=min_u, max_units=max_u, min_val=min_v, max_val=max_v,
                    )
                    continue

                if max_spend < min_v:
                    ineligible(
                        "insufficient_cash",
                        min_units=min_u, max_units=max_u, min_val=min_v, max_val=max_v,
                    )
                    continue

                # Limitar max pela disponibilidade de caixa
                if asset.is_discrete:
                    max_u = min(max_u, math.floor(max_spend / asset.unit_price))
                    max_v = max_u * asset.unit_price
                else:
                    max_u = min(max_u, max_spend)
                    max_v = max_u

                result[key] = {
                    **base,
                    "eligible": True,
                    "reason": None,
                    "min_units": min_u,
                    "max_units": max_u,
                    "min_val": min_v,
                    "max_val": max_v,
                }

        return result

    # ------------------------------------------------------------------
    # Optimization (MILP)
    # ------------------------------------------------------------------

    def _optimize(
        self,
        clients: list[Client],
        assets: list[Asset],
        eligibility: dict,
    ) -> tuple[dict[tuple[str, str], float], list[str], Optional[int]]:
        """
        Atribui ativos a clientes resolvendo um MILP em estágios lexicográficos.

        Variáveis, por par elegível p = (cliente, ativo):
            y_p ∈ {0, 1}  o cliente recebe o ativo
            x_p           cotas (discreto) ou centavos (contínuo), inteiros; só no
                          max_volume. Contínuo em centavos deixa o volume exato e
                          evita perder frações de R$ na tolerância do solver.
                          No max_clients x_p = min_p · y_p, pois reduzir qualquer
                          alocação ao mínimo não viola nenhuma restrição.
        e, por cliente, z_c ∈ {0, 1} com z_c ≤ Σ_p∈c y_p (cliente único alocado).

        Restrições: min_p·y_p ≤ x_p ≤ max_p·y_p; Σ_c x ≤ oferta do ativo;
        Σ_a valor ≤ caixa disponível do cliente; Σ valor do mesmo emissor ≤ folga
        do emissor. Os limites por par (max_pct, posição existente, caixa e emissor
        isolados) já vêm de ``_build_eligibility``.

        A etapa de clientes fixa o piso das seguintes em máximo − ``client_margin``.

        Retorna ({(cliente, ticker): cotas_ou_valor}, avisos, máximo de clientes).
        """
        cfg = self.config

        def to_solver_units(a: Asset, units: float, up: bool) -> int:
            if a.is_discrete:
                return int(units)
            cents = units * 100
            return math.ceil(cents - 1e-6) if up else math.floor(cents + 1e-6)

        # (cliente, ativo, mín, máx) em unidades do solver: cotas ou centavos
        pairs: list[tuple[int, int, int, int]] = []
        for i, c in enumerate(clients):
            for j, a in enumerate(assets):
                e = eligibility.get((c.code, a.ticker), {})
                if not e.get("eligible"):
                    continue
                lo = to_solver_units(a, e["min_units"], up=True)
                hi = to_solver_units(a, e["max_units"], up=False)
                if 0 < lo <= hi:
                    pairs.append((i, j, lo, hi))
        if not pairs:
            return {}, [], None

        n_p, n_c = len(pairs), len(clients)
        volume_mode = cfg.objective == "max_volume"
        # Layout: [y (n_p) | x (n_p, só max_volume) | z (n_c)]
        y0 = 0
        x0 = n_p if volume_mode else None
        z0 = 2 * n_p if volume_mode else n_p
        n_var = z0 + n_c

        price = np.array([
            assets[j].unit_price if assets[j].is_discrete else 0.01 for _, j, _, _ in pairs
        ])
        min_u = np.array([float(lo) for _, _, lo, _ in pairs])
        max_u = np.array([float(hi) for _, _, _, hi in pairs])

        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        lb: list[float] = []
        ub: list[float] = []

        def add_row(entries: list[tuple[int, float]], lo: float, hi: float) -> None:
            r = len(lb)
            for col, v in entries:
                rows.append(r)
                cols.append(col)
                vals.append(v)
            lb.append(lo)
            ub.append(hi)

        # "quantidade" do par em cotas/R$ e em R$, como (coluna, coeficiente)
        def qty(p: int) -> tuple[int, float]:
            return (x0 + p, 1.0) if volume_mode else (y0 + p, min_u[p])

        def value(p: int) -> tuple[int, float]:
            col, coef = qty(p)
            return col, coef * price[p]

        if volume_mode:
            for p in range(n_p):
                add_row([(x0 + p, 1.0), (y0 + p, -min_u[p])], 0.0, np.inf)
                add_row([(x0 + p, 1.0), (y0 + p, -max_u[p])], -np.inf, 0.0)

        by_asset: dict[int, list[int]] = {}
        by_client: dict[int, list[int]] = {}
        by_issuer: dict[tuple[int, str], list[int]] = {}
        for p, (i, j, _, _) in enumerate(pairs):
            by_asset.setdefault(j, []).append(p)
            by_client.setdefault(i, []).append(p)
            if cfg.max_issuer_pct is not None and assets[j].issuer:
                by_issuer.setdefault((i, assets[j].issuer), []).append(p)

        for j, ps in by_asset.items():
            a = assets[j]
            cap = to_solver_units(a, a.total_units if a.is_discrete else a.total_value, up=False)
            add_row([qty(p) for p in ps], -np.inf, float(cap))

        for i, ps in by_client.items():
            c = clients[i]
            avail = c.cash - cfg.min_cash_pct_after * c.pl
            add_row([value(p) for p in ps], -np.inf, avail)
            add_row([(z0 + i, 1.0)] + [(y0 + p, -1.0) for p in ps], -np.inf, 0.0)

        for (i, issuer), ps in by_issuer.items():
            headroom = self._issuer_headroom(clients[i], assets[pairs[ps[0]][1]])
            add_row([value(p) for p in ps], -np.inf, headroom)

        # officer_balance: t = menor fração de clientes elegíveis atendidos entre
        # os officers (Σ z_c do officer ≥ n_o · t). Precisa de 2 officers ou mais.
        # As restrições entram só no estágio do critério.
        t_col = None
        officer_groups: list[list[int]] = []
        if cfg.tiebreak == "officer_balance":
            groups: dict[str, list[int]] = {}
            for i in by_client:
                if clients[i].officer:
                    groups.setdefault(str(clients[i].officer), []).append(i)
            if len(groups) >= 2:
                officer_groups = list(groups.values())
                t_col = n_var
                n_var += 1

        integrality = np.ones(n_var)
        upper = np.ones(n_var)
        upper[z0:z0 + n_c] = [1.0 if i in by_client else 0.0 for i in range(n_c)]
        if volume_mode:
            upper[x0:x0 + n_p] = max_u
        if t_col is not None:
            integrality[t_col] = 0
        bounds = Bounds(np.zeros(n_var), upper)

        officer_lc = None
        if t_col is not None:
            o_rows, o_cols, o_vals = [], [], []
            for r, members in enumerate(officer_groups):
                for i in members:
                    o_rows.append(r)
                    o_cols.append(z0 + i)
                    o_vals.append(1.0)
                o_rows.append(r)
                o_cols.append(t_col)
                o_vals.append(-float(len(members)))
            officer_lc = LinearConstraint(
                coo_matrix((o_vals, (o_rows, o_cols)),
                           shape=(len(officer_groups), n_var)).tocsr(),
                0.0, np.inf,
            )

        def fix_t(x: np.ndarray) -> np.ndarray:
            """t de uma solução recalculado pelos z (fora do estágio do critério,
            o solver deixa t livre)."""
            if t_col is None:
                return x
            x = x.copy()
            x[t_col] = min(sum(x[z0 + i] for i in g) / len(g) for g in officer_groups)
            return x

        obj_clients = np.zeros(n_var)
        obj_clients[z0:z0 + n_c] = 1.0
        obj_volume = np.zeros(n_var)
        for p in range(n_p):
            col, coef = value(p)
            obj_volume[col] = coef

        criterion = self._tiebreak_criterion(
            clients, assets, pairs, min_u * price, n_var, y0, t_col,
        )
        pure_criterion = criterion
        if criterion is not None and not volume_mode:
            # volume no mínimo, com peso total ≤ _VOLUME_EPS, separa empates do critério
            vmin = min_u * price
            criterion = criterion.copy()
            criterion[y0:y0 + n_p] += _VOLUME_EPS * vmin / (vmin.max() * n_p)

        # Estágios lexicográficos: (objetivo, limite de tempo, gap, tipo). Contagem
        # de clientes é inteira: gap relativo < 1/n já prova o ótimo.
        count_gap = 0.999 / max(1, len(by_client))
        tb_time = cfg.tiebreak_time_limit_s
        if volume_mode:
            stages = [(obj_volume, cfg.time_limit_s, 1e-9, "volume"),
                      (obj_clients, tb_time, count_gap, "clients")]
        else:
            stages = [(obj_clients, cfg.time_limit_s, count_gap, "clients")]
            if criterion is None:
                stages.append((obj_volume, tb_time, _TIEBREAK_GAP, "tiebreak"))
        if criterion is not None:
            stages.append((criterion, tb_time, _TIEBREAK_GAP, "tiebreak"))

        warnings: list[str] = []
        if (cfg.tiebreak == "class_gap" and criterion is None
                and any(assets[j].asset_class for _, j, _, _ in pairs)):
            warnings.append(
                "Desempate por gap da classe: nenhuma carteira elegível abaixo da meta da "
                "classe; desempate por volume."
            )

        def solve(objective, time_limit, gap, extra):
            a_mat = coo_matrix((vals, (rows, cols)), shape=(len(lb), n_var)).tocsr()
            constraints = [LinearConstraint(a_mat, np.array(lb), np.array(ub)), *extra]
            res = milp(
                -objective,
                integrality=integrality,
                bounds=bounds,
                constraints=constraints,
                options={"time_limit": time_limit, "mip_rel_gap": gap},
            )
            return res if res.x is not None else None

        # O primeiro estágio define o resultado; os seguintes só desempatam, com
        # os anteriores fixados por restrição. Um estágio de desempate que não
        # termina a tempo, ou não melhora, mantém a solução anterior.
        floors: list[tuple[np.ndarray, float]] = []
        max_clients: Optional[int] = None
        sol = None
        for k, (obj, time_limit, gap, kind) in enumerate(stages):
            extra = [LinearConstraint(v.reshape(1, -1), fl, np.inf) for v, fl in floors]
            if kind == "tiebreak" and officer_lc is not None and obj is criterion:
                extra.append(officer_lc)
            res = solve(obj, time_limit, gap, extra)
            if k == 0:
                if res is None:
                    warnings.append("Solver não encontrou solução; nenhuma alocação gerada.")
                    return {}, warnings, None
                if res.status != 0:
                    goal = "volume" if volume_mode else "número de clientes"
                    warnings.append(
                        f"Solver atingiu o limite de {cfg.time_limit_s:g}s sem provar o "
                        f"{goal} ótimo; usada a melhor solução encontrada."
                    )
                sol = fix_t(res.x)
            elif res is not None:
                cand = fix_t(res.x)
                if (all(float(v @ cand) >= fl - 1e-9 for v, fl in floors)
                        and float(obj @ cand) > float(obj @ sol) + 1e-12):
                    sol = cand
            val = float(obj @ sol)
            if kind == "volume":
                floors.append((obj, val - _VOLUME_TOL))
            elif kind == "clients":
                max_clients = round(val)
                floors.append((obj, max_clients - 0.5))

        # Margem de clientes: com o piso baixado para máximo − margem, o critério puro
        # (sem o volume que só separa empates) é otimizado de novo. A troca só vale se
        # ele melhorar de fato; depois, o máximo de clientes com aquele critério.
        if (cfg.client_margin > 0 and pure_criterion is not None
                and max_clients is not None and max_clients > 0):
            low = [(v, max(0, max_clients - cfg.client_margin) - 0.5) if v is obj_clients
                   else (v, fl) for v, fl in floors]
            officer_extra = [officer_lc] if officer_lc is not None else []

            def with_floors(fl_list):
                return [LinearConstraint(v.reshape(1, -1), fl, np.inf)
                        for v, fl in fl_list] + officer_extra

            res = solve(pure_criterion, tb_time, _TIEBREAK_GAP, with_floors(low))
            base = float(pure_criterion @ sol)
            if res is not None:
                cand = fix_t(res.x)
                gained = float(pure_criterion @ cand)
                if (all(float(v @ cand) >= fl - 1e-9 for v, fl in low)
                        and gained > base + _MARGIN_MIN_GAIN):
                    keep = low + [(pure_criterion, gained - _MARGIN_MIN_GAIN / 2)]
                    res = solve(obj_clients, tb_time, count_gap, with_floors(keep))
                    best = fix_t(res.x) if res is not None else None
                    if (best is not None
                            and all(float(v @ best) >= fl - 1e-9 for v, fl in keep)
                            and float(obj_clients @ best) > float(obj_clients @ cand)):
                        cand = best
                    sol = cand

        assignment: dict[tuple[str, str], float] = {}
        for p, (i, j, _, _) in enumerate(pairs):
            if sol[y0 + p] < 0.5:
                continue
            a = assets[j]
            q = int(round(float(np.clip(sol[x0 + p], min_u[p], max_u[p]))))                 if volume_mode else int(min_u[p])
            assignment[(clients[i].code, a.ticker)] = q if a.is_discrete else q / 100
        return assignment, warnings, max_clients

    def _tiebreak_criterion(
        self,
        clients: list[Client],
        assets: list[Asset],
        pairs: list[tuple[int, int, int, int]],
        min_value: np.ndarray,
        n_var: int,
        y0: int,
        t_col: Optional[int],
    ) -> Optional[np.ndarray]:
        """
        Vetor do critério de desempate sobre as variáveis do MILP, ou None para
        'volume' (o objetivo de volume já é o desempate).

        class_gap e idle_cash dão a cada par uma nota em [0, 1] (normalizada pelo
        maior valor) aplicada a y_p; officer_balance maximiza t.
        """
        cfg = self.config
        if cfg.tiebreak == "volume":
            return None
        crit = np.zeros(n_var)
        if cfg.tiebreak == "officer_balance":
            if t_col is None:
                return None
            crit[t_col] = 1.0
            return crit
        scores = np.zeros(len(pairs))
        for p, (i, j, _, _) in enumerate(pairs):
            c, a = clients[i], assets[j]
            if cfg.tiebreak == "class_gap":
                gap = c.class_gaps.get(a.asset_class, 0.0) if a.asset_class else 0.0
                scores[p] = max(0.0, gap or 0.0)
            else:  # idle_cash
                avail = c.cash - cfg.min_cash_pct_after * c.pl
                scores[p] = max(0.0, avail / c.pl) if c.pl > 0 else 0.0
        if scores.max() <= 0:
            return None
        crit[y0:y0 + len(pairs)] = scores / scores.max()
        return crit

    # ------------------------------------------------------------------
    # Top-up
    # ------------------------------------------------------------------

    def _topup(
        self,
        clients: list[Client],
        assets: list[Asset],
        assignment: dict[tuple[str, str], float],
        eligibility: dict,
    ) -> dict[tuple[str, str], float]:
        """
        Distribui cotas/valor remanescentes dentro do teto de max_pct.
        Mantém o número de clientes (não adiciona novos no top-up).

        Em cada volta, a parte de cada cliente sai do remanescente do início da
        volta (proporcional ao PL ou igual). O que o arredondamento deixa vai,
        uma cota por vez, para os maiores PLs.
        """
        cfg = self.config
        assignment = dict(assignment)
        asset_map = {a.ticker: a for a in assets}
        client_map = {c.code: c for c in clients}
        pl_map = {c.code: c.pl for c in clients}

        cash_res = {c.code: c.cash for c in clients}
        issuer_allocated: dict[tuple[str, str], float] = {}
        for (cod, ticker), units in assignment.items():
            asset = asset_map[ticker]
            val = asset.value_for(units)
            cash_res[cod] -= val
            if asset.issuer:
                key = (cod, asset.issuer)
                issuer_allocated[key] = issuer_allocated.get(key, 0.0) + val

        for asset in assets:
            allocated = [cod for (cod, t) in assignment if t == asset.ticker]
            if not allocated:
                continue

            cap = asset.total_units if asset.is_discrete else asset.total_value
            leftover = cap - sum(assignment[(cod, asset.ticker)] for cod in allocated)
            step = 1 if asset.is_discrete else 1e-6
            if leftover < step:
                continue

            # Folga de cada cliente, em cotas (discreto) ou R$ (contínuo)
            absorption: dict[str, float] = {}
            for cod in allocated:
                cur = assignment[(cod, asset.ticker)]
                elig = eligibility.get((cod, asset.ticker), {})
                slack_value = [
                    asset.value_for(elig.get("max_units", cur) - cur),
                    cash_res[cod] - cfg.min_cash_pct_after * pl_map[cod],
                ]
                headroom = self._issuer_headroom(
                    client_map[cod], asset, issuer_allocated
                )
                if headroom is not None:
                    slack_value.append(headroom)
                slack = asset.units_for(max(0.0, min(slack_value)))
                if asset.is_discrete:
                    slack = math.floor(slack + 1e-9)
                if slack >= step:
                    absorption[cod] = slack

            def give(cod: str, add: float) -> None:
                nonlocal leftover
                assignment[(cod, asset.ticker)] += add
                val = asset.value_for(add)
                cash_res[cod] -= val
                if asset.issuer:
                    key = (cod, asset.issuer)
                    issuer_allocated[key] = issuer_allocated.get(key, 0.0) + val
                absorption[cod] -= add
                if absorption[cod] < step:
                    del absorption[cod]
                leftover -= add

            for _ in range(1000):
                if leftover < step or not absorption:
                    break
                cods = list(absorption)
                if cfg.topup_method == "proportional":
                    total_pl = sum(pl_map[c] for c in cods)
                    weights = {c: pl_map[c] / total_pl for c in cods}
                else:
                    weights = {c: 1 / len(cods) for c in cods}

                pool = leftover
                distributed = 0.0
                for cod in cods:
                    share = pool * weights[cod]
                    add = min(share, absorption[cod])
                    if asset.is_discrete:
                        add = math.floor(add)
                    if add >= step:
                        give(cod, add)
                        distributed += add

                if distributed < step:
                    if not asset.is_discrete:
                        break
                    for cod in sorted(absorption, key=lambda x: -pl_map[x]):
                        if leftover < 1:
                            break
                        give(cod, 1)

        return assignment

    # ------------------------------------------------------------------
    # Result builder
    # ------------------------------------------------------------------

    def _build_result(
        self,
        clients: list[Client],
        assets: list[Asset],
        assignment: dict[tuple[str, str], float],
        warnings: Optional[list[str]] = None,
        eligibility: Optional[dict] = None,
    ) -> AllocationResult:
        cfg = self.config
        pl_map = {c.code: c.pl for c in clients}
        cash_map = {c.code: c.cash for c in clients}
        existing_map = {c.code: c.existing_positions for c in clients}
        issuer_map = {c.code: c.existing_by_issuer for c in clients}
        asset_map = {a.ticker: a for a in assets}

        # Compute cumulative spend per client
        spend: dict[str, float] = {}
        issuer_round: dict[tuple[str, str], float] = {}
        for (cod, ticker), units in assignment.items():
            asset = asset_map[ticker]
            val = asset.value_for(units)
            spend[cod] = spend.get(cod, 0.0) + val
            if asset.issuer:
                key = (cod, asset.issuer)
                issuer_round[key] = issuer_round.get(key, 0.0) + val

        remaining = {
            a.ticker: (a.total_units if a.is_discrete else a.total_value)
            - sum(u for (_, t), u in assignment.items() if t == a.ticker)
            for a in assets
        }

        allocations = []
        for (cod, ticker), units in sorted(assignment.items()):
            asset = asset_map[ticker]
            pl = pl_map[cod]
            cash_before = cash_map[cod]
            val = asset.value_for(units)
            existing = existing_map[cod].get(ticker, 0.0) if cfg.consider_existing else 0.0
            total_exp = (existing + val) / pl if pl > 0 else 0.0
            cash_after = cash_before - spend[cod]

            # Folga em R$ de cada limite superior; a primeira menor que um lote
            # (uma cota, ou um centavo no contínuo) é a restrição ativa.
            step = asset.unit_price if asset.is_discrete else 0.01
            slacks = [
                ("asset", cfg.max_pct * pl - existing - val),
                ("cash", cash_after - cfg.min_cash_pct_after * pl),
                ("offer", asset.value_for(remaining[ticker])),
            ]

            issuer_before_pct = None
            issuer_after_pct = None
            if cfg.max_issuer_pct is not None and asset.issuer:
                existing_issuer = issuer_map[cod].get(asset.issuer, 0.0)
                round_before = issuer_round.get((cod, asset.issuer), 0.0) - val
                issuer_before_pct = (existing_issuer + round_before) / pl if pl > 0 else 0.0
                issuer_after_pct = (existing_issuer + round_before + val) / pl if pl > 0 else 0.0
                slacks.insert(1, (
                    "issuer",
                    cfg.max_issuer_pct * pl - existing_issuer - round_before - val,
                ))
            binding = next((name for name, s in slacks if s < step - 1e-6), None)

            allocations.append(ClientAllocation(
                client_code=cod,
                ticker=ticker,
                units=units,
                value=val,
                pct_pl=val / pl if pl > 0 else 0.0,
                existing_value=existing,
                total_exposure=total_exp,
                cash_before=cash_before,
                cash_after=cash_after,
                cash_pct_after=cash_after / pl if pl > 0 else 0.0,
                issuer=asset.issuer,
                issuer_exposure_before_pct=issuer_before_pct,
                issuer_exposure_after_pct=issuer_after_pct,
                binding_constraint=binding,
            ))

        per_asset = {}
        for asset in assets:
            allocs = [(cod, u) for (cod, t), u in assignment.items() if t == asset.ticker]
            used = sum(u for _, u in allocs)
            cap = asset.total_units if asset.is_discrete else asset.total_value
            per_asset[asset.ticker] = {
                "allocated_units": used,
                "total_units": cap,
                "remaining_units": cap - used,
                "allocated_value": asset.value_for(used),
                "remaining_value": asset.value_for(cap - used),
                "n_clients": len(allocs),
                "is_discrete": asset.is_discrete,
            }

        diagnostics = self._build_diagnostics(
            clients, assets, eligibility or {}, allocations, spend, issuer_round, remaining,
        )

        return AllocationResult(
            allocations=allocations,
            unique_clients=len(set(cod for cod, _ in assignment)),
            total_value_allocated=sum(a.value for a in allocations),
            per_asset=per_asset,
            config=cfg,
            warnings=warnings or [],
            diagnostics=diagnostics,
        )

    def _build_diagnostics(
        self,
        clients: list[Client],
        assets: list[Asset],
        eligibility: dict,
        allocations: list[ClientAllocation],
        spend: dict[str, float],
        issuer_round: dict[tuple[str, str], float],
        remaining: dict[str, float],
    ) -> list[ClientDiagnostic]:
        """Um diagnóstico por par cliente × ativo, na ordem dos clientes e ativos."""
        cfg = self.config
        by_pair = {(a.client_code, a.ticker): a for a in allocations}
        out: list[ClientDiagnostic] = []
        for client in clients:
            avail0 = client.cash - cfg.min_cash_pct_after * client.pl
            for asset in assets:
                key = (client.code, asset.ticker)
                e = eligibility.get(key, {})
                alloc = by_pair.get(key)
                min_v = e.get("min_val")
                if alloc is not None:
                    status, reason = "allocated", alloc.binding_constraint
                elif not e.get("eligible"):
                    status, reason = "ineligible", e.get("reason")
                else:
                    status = "not_allocated"
                    cash_left = avail0 - spend.get(client.code, 0.0)
                    headroom = None
                    if cfg.max_issuer_pct is not None and asset.issuer:
                        headroom = (cfg.max_issuer_pct * client.pl
                                    - e.get("existing_issuer", 0.0)
                                    - issuer_round.get((client.code, asset.issuer), 0.0))
                    if asset.value_for(remaining[asset.ticker]) < min_v - 1e-6:
                        reason = "offer_exhausted"
                    elif cash_left < min_v - 1e-6:
                        reason = "cash_used_in_round"
                    elif headroom is not None and headroom < min_v - 1e-6:
                        reason = "issuer_used_in_round"
                    else:
                        reason = "not_selected"
                out.append(ClientDiagnostic(
                    client_code=client.code,
                    ticker=asset.ticker,
                    status=status,
                    reason=reason,
                    allocated_value=alloc.value if alloc is not None else 0.0,
                    min_value=min_v,
                    max_value=e.get("max_val"),
                    cash_available=e.get("cash_available", avail0),
                    existing_value=e.get("existing", 0.0),
                    existing_issuer_value=e.get("existing_issuer", 0.0),
                ))
        return out
