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
HiGHS via ``scipy.optimize.milp`` em dois estágios lexicográficos:
- max_clients: 1) máximo de clientes únicos; 2) com esse número fixo, máximo de
  volume, cada par cliente × ativo no seu lote mínimo. O top-up distribui o resto.
- max_volume: 1) máximo de volume, cada par entre o mínimo e o máximo;
  2) com esse volume fixo, máximo de clientes únicos.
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
# Gap relativo aceito no desempate: 0,1% do volume (max_clients) ou, no
# max_volume, menos de um cliente para universos de até mil clientes.
_TIEBREAK_GAP = 1e-3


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

    officer: nome do assessor/officer (opcional, para filtros externos).
    """
    code: str
    pl: float
    cash: float
    existing_positions: dict[str, float] = field(default_factory=dict)
    existing_by_issuer: dict[str, float] = field(default_factory=dict)
    officer: Optional[str] = None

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

    def __post_init__(self):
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


@dataclass
class AllocationResult:
    """Resultado completo da rodada de alocação."""
    allocations: list[ClientAllocation]
    unique_clients: int
    total_value_allocated: float
    per_asset: dict[str, dict]   # {ticker: {allocated, remaining, n_clients, is_discrete}}
    config: AllocationConfig
    warnings: list[str] = field(default_factory=list)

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
            "",
        ]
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
        lines.append("")
        col_label = "Cotas/R$"
        lines.append(f"{'Cliente':<8}  {'Ativo':<14}  {col_label:>8}  "
                     f"{'Valor R$':>12}  {'%PL':>6}  {'Cx após':>8}")
        lines.append("-" * 64)
        for a in sorted(self.allocations, key=lambda x: (x.ticker, x.client_code)):
            units_str = f"{int(a.units)}" if isinstance(a.units, float) and a.units == int(a.units) else f"{a.units:.2f}"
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
        raw, solver_warnings = self._optimize(clients, assets, eligibility)
        warnings.extend(solver_warnings)

        # 3. Top-up: distribuir cotas remanescentes dentro do max_pct
        if cfg.topup:
            raw = self._topup(clients, assets, raw, eligibility)

        # 4. Montar resultado
        return self._build_result(clients, assets, raw, warnings)

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------

    def _collect_warnings(self, assets: list[Asset]) -> list[str]:
        warnings: list[str] = []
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
        Retorna {(client_code, ticker): {min_units, max_units, min_val, max_val, eligible}}
        """
        cfg = self.config
        result = {}

        for client in clients:
            for asset in assets:
                pl = client.pl
                existing = client.existing_positions.get(asset.ticker, 0.0) \
                    if cfg.consider_existing else 0.0
                existing_pct = existing / pl if pl > 0 else 0.0

                # Gap = quanto ainda pode alocar até atingir min_pct (e até max_pct)
                target_min_val = max(0.0, cfg.min_pct * pl - existing)
                target_max_val = max(0.0, cfg.max_pct * pl - existing)

                if cfg.max_issuer_pct is not None:
                    if not asset.issuer:
                        if cfg.issuer_unknown_policy == "block":
                            result[(client.code, asset.ticker)] = {
                                "eligible": False,
                                "reason": "emissor desconhecido",
                            }
                            continue
                    else:
                        existing_issuer = client.existing_by_issuer.get(asset.issuer, 0.0)
                        target_max_issuer = max(
                            0.0, cfg.max_issuer_pct * pl - existing_issuer
                        )
                        target_max_val = min(target_max_val, target_max_issuer)

                if target_max_val <= 0:
                    reason = "posição existente já >= max_pct"
                    if cfg.max_issuer_pct is not None and asset.issuer:
                        existing_issuer = client.existing_by_issuer.get(asset.issuer, 0.0)
                        if existing_issuer >= cfg.max_issuer_pct * pl:
                            reason = "exposição ao emissor já >= max_issuer_pct"
                    result[(client.code, asset.ticker)] = {"eligible": False,
                        "reason": reason}
                    continue

                if asset.is_discrete:
                    min_u = math.ceil(target_min_val / asset.unit_price)
                    max_u = math.floor(target_max_val / asset.unit_price)
                    eligible = min_u >= 1 and min_u <= max_u
                    min_v = min_u * asset.unit_price
                    max_v = max_u * asset.unit_price
                else:
                    # Contínuo: qualquer valor no range é válido
                    min_u = target_min_val
                    max_u = target_max_val
                    min_v = min_u
                    max_v = max_u
                    eligible = min_v > 0

                # Verificar cash
                max_spend = client.cash - cfg.min_cash_pct_after * pl
                if max_spend < min_v:
                    result[(client.code, asset.ticker)] = {
                        "eligible": False,
                        "reason": f"caixa insuficiente (disp R${max_spend:,.0f} < mín R${min_v:,.0f})",
                        "min_units": min_u, "max_units": max_u,
                        "cash_available": max_spend,
                    }
                    continue

                # Limitar max pela disponibilidade de caixa
                if asset.is_discrete:
                    max_u_cash = math.floor(max_spend / asset.unit_price)
                    max_u = min(max_u, max_u_cash)
                    max_v = max_u * asset.unit_price
                else:
                    max_u = min(max_u, max_spend)
                    max_v = max_u

                result[(client.code, asset.ticker)] = {
                    "eligible": eligible,
                    "min_units": min_u,
                    "max_units": max_u,
                    "min_val": min_v,
                    "max_val": max_v,
                    "cash_available": max_spend,
                    "existing": existing,
                    "existing_pct": existing_pct,
                    "issuer": asset.issuer,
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
    ) -> tuple[dict[tuple[str, str], float], list[str]]:
        """
        Atribui ativos a clientes resolvendo um MILP em dois estágios.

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

        Retorna ({(cliente, ticker): cotas_ou_valor}, avisos).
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
            return {}, []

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

        integrality = np.ones(n_var)
        upper = np.ones(n_var)
        upper[z0:] = [1.0 if i in by_client else 0.0 for i in range(n_c)]
        if volume_mode:
            upper[x0:x0 + n_p] = max_u
        bounds = Bounds(np.zeros(n_var), upper)

        obj_clients = np.zeros(n_var)
        obj_clients[z0:] = 1.0
        obj_volume = np.zeros(n_var)
        for p in range(n_p):
            col, coef = value(p)
            obj_volume[col] = coef

        first, second = (
            (obj_volume, obj_clients) if volume_mode else (obj_clients, obj_volume)
        )
        warnings: list[str] = []

        def solve(
            objective: np.ndarray,
            time_limit: float,
            gap: float,
            extra: Optional[LinearConstraint] = None,
        ):
            a_mat = coo_matrix((vals, (rows, cols)), shape=(len(lb), n_var)).tocsr()
            constraints = [LinearConstraint(a_mat, np.array(lb), np.array(ub))]
            if extra is not None:
                constraints.append(extra)
            res = milp(
                -objective,
                integrality=integrality,
                bounds=bounds,
                constraints=constraints,
                options={"time_limit": time_limit, "mip_rel_gap": gap},
            )
            return res if res.x is not None else None

        res1 = solve(first, cfg.time_limit_s, 1e-9)
        if res1 is None:
            warnings.append("Solver não encontrou solução; nenhuma alocação gerada.")
            return {}, warnings
        if res1.status != 0:
            goal = "volume" if volume_mode else "número de clientes"
            warnings.append(
                f"Solver atingiu o limite de {cfg.time_limit_s:g}s sem provar o "
                f"{goal} ótimo; usada a melhor solução encontrada."
            )
        best = float(first @ res1.x)
        floor = best - _VOLUME_TOL if volume_mode else round(best) - 0.5
        # O desempate não precisa de prova de ótimo: a restrição garante o
        # resultado do estágio 1, e o tempo esgotado só deixa o desempate parcial.
        res2 = solve(
            second,
            cfg.tiebreak_time_limit_s,
            _TIEBREAK_GAP,
            LinearConstraint(first.reshape(1, -1), floor, np.inf),
        )
        sol = res1.x
        if (
            res2 is not None
            and float(first @ res2.x) >= floor - 1e-9
            and float(second @ res2.x) > float(second @ res1.x)
        ):
            sol = res2.x

        assignment: dict[tuple[str, str], float] = {}
        for p, (i, j, _, _) in enumerate(pairs):
            if sol[y0 + p] < 0.5:
                continue
            a = assets[j]
            q = int(round(float(np.clip(sol[x0 + p], min_u[p], max_u[p]))))                 if volume_mode else int(min_u[p])
            assignment[(clients[i].code, a.ticker)] = q if a.is_discrete else q / 100
        return assignment, warnings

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

        return AllocationResult(
            allocations=allocations,
            unique_clients=len(set(cod for cod, _ in assignment)),
            total_value_allocated=sum(a.value for a in allocations),
            per_asset=per_asset,
            config=cfg,
            warnings=warnings or [],
        )
