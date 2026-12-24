"""Benchmark / ablation harness for the daily ETF research candidate (research only, synthetic fixtures only).

Runs predeclared strategies on identical bars, universe, dates, initial cash and each caller-supplied cost scenario,
reconciles every run with the independent evaluator (fail closed), and reports mechanics-level metrics. Nothing here
selects, tunes or ranks strategies, and no output is evidence of an edge. See research/DECISIONS.md.
"""
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Any, Callable

from . import evaluate as ev
from . import momentum_trend as mt
from . import paper_sim as ps

EXPERIMENT_SCHEMA_VERSION = "experiment_v1"


class ExperimentError(Exception):
    """Base class: the experiment cannot be reported."""


@dataclass(frozen=True)
class StrategySpec:
    """A predeclared strategy: explicit id, version and parameters, plus a factory (fresh instance per run)."""
    id: str
    version: str
    params: dict
    factory: Callable[[list], Any]


class MomentumTopN:
    """12-1 momentum, long-only, top `max_positions`, equal 1/max_positions weight each, optional SMA200 filter.

    Reuses the candidate's feature definitions (`momentum_trend.features`), data-quality rule and first-session
    rebalance rule unchanged. Eligible = complete data window, momentum > 0 and (if `sma_filter`) decision close above
    the 200-session SMA. No volatility sizing, no per-asset cap: every selected symbol gets
    floor(1/3, 1e-8) = 0.33333333; with fewer than 3 qualifiers the remainder stays cash (not redistributed).
    Stateful diagnostics: use a fresh instance per run. Targets only; fills are never fed back.
    """

    def __init__(self, symbols, sma_filter, strategy_id, strategy_version):
        self.symbols = sorted(set(symbols))
        if not self.symbols:
            raise ValueError("symbols must not be empty")
        self.sma_filter, self.strategy_id, self.strategy_version = bool(sma_filter), strategy_id, strategy_version
        self.diagnostics = []

    def __call__(self, date, history):
        with localcontext() as ctx:
            ctx.prec = 50
            return self._decide(date, history)

    def _row(self, date, **kw):
        row = {"strategy": self.strategy_id, "strategy_version": self.strategy_version, "date": date}
        row.update(kw)
        self.diagnostics.append(row)

    def _decide(self, date, history):
        p = mt.PARAMS
        hist = {s: history[s] for s in self.symbols if s in history}
        if not mt.is_first_session(date, hist):
            self._row(date, rebalance=False, symbol=None, action="NO_ORDER", reason="non_rebalance_day")
            return None
        calendar = sorted({d for series in hist.values() for d, _ in series})
        need = p["lookback_sessions"] + 1
        feats, reasons = {}, {}
        for s in self.symbols:
            if s not in hist:
                feats[s], reasons[s] = None, "no_history"
                continue
            by_date = dict(hist[s])
            reason, _ = mt.data_quality(calendar, by_date, date)
            if reason is not None:
                feats[s], reasons[s] = None, reason
                continue
            f = mt.features([by_date[d] for d in calendar[-need:]])
            feats[s] = f
            if f["momentum"] is None:
                reasons[s] = "insufficient_history"
            elif f["momentum"] <= 0:
                reasons[s] = "momentum_not_positive"
            elif self.sma_filter and not f["trend_ok"]:
                reasons[s] = "below_trend"
            else:
                reasons[s] = "eligible"
        eligible = sorted((s for s in self.symbols if reasons[s] == "eligible"),
                          key=lambda s: (-feats[s]["momentum"], s))
        chosen = eligible[:p["max_positions"]]
        w = (Decimal(1) / p["max_positions"]).quantize(p["weight_quantum"], rounding=ROUND_DOWN)
        weights = {s: w for s in chosen}
        for s in self.symbols:
            f = feats[s]
            self._row(date, rebalance=True, symbol=s, reason=reasons[s], momentum=f and f["momentum"],
                      trend_ok=f and f["trend_ok"], rank=(eligible.index(s) + 1) if s in eligible else None,
                      selected=s in weights, target_weight=weights.get(s, Decimal(0)))
        return dict(weights)

    def diagnostics_sha256(self):
        return ps.log_hash([self.strategy_id, self.strategy_version, dict(mt.PARAMS), self.sma_filter,
                            self.diagnostics])


_TOPN_PARAMS = {"lookback_sessions": mt.PARAMS["lookback_sessions"], "skip_sessions": mt.PARAMS["skip_sessions"],
                "sma_sessions": mt.PARAMS["sma_sessions"], "max_positions": mt.PARAMS["max_positions"],
                "min_momentum": "exclusive_0", "rebalance": "first_session_of_month",
                "sizing": "equal_weight_1_over_max_positions_cash_remainder",
                "weight_quantum": mt.PARAMS["weight_quantum"]}


def predeclared_specs():
    """The four predeclared strategies, in fixed order. Fresh list each call; nothing here is tuned."""
    return [
        StrategySpec("equal_weight_hold", "equal_weight_hold_v1",
                     {"allocation": "equal_1_over_N_on_first_decision", "rebalance": "never"},
                     lambda symbols: ps.equal_weight_hold(sorted(set(symbols)))),
        StrategySpec("momentum_top3_equal_nofilter", "momentum_top3_equal_nofilter_v1",
                     dict(_TOPN_PARAMS, sma_filter=False),
                     lambda symbols: MomentumTopN(symbols, False, "momentum_top3_equal_nofilter",
                                                  "momentum_top3_equal_nofilter_v1")),
        StrategySpec("momentum_top3_equal_sma200", "momentum_top3_equal_sma200_v1",
                     dict(_TOPN_PARAMS, sma_filter=True),
                     lambda symbols: MomentumTopN(symbols, True, "momentum_top3_equal_sma200",
                                                  "momentum_top3_equal_sma200_v1")),
        StrategySpec(mt.STRATEGY_ID, mt.STRATEGY_VERSION, dict(mt.PARAMS),
                     lambda symbols: mt.MomentumTrendV1(symbols)),
    ]
