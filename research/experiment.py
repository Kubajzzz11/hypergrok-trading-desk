"""Benchmark / ablation harness for the daily ETF research candidate (research only, synthetic fixtures only).

Runs predeclared strategies on identical bars, universe, dates, initial cash and each caller-supplied cost scenario,
reconciles every run with the independent evaluator (fail closed), and reports mechanics-level metrics. Nothing here
selects, tunes or ranks strategies, and no output is evidence of an edge. See research/DECISIONS.md.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Any, Callable

from . import evaluate as ev
from . import momentum_trend as mt
from . import paper_sim as ps

EXPERIMENT_SCHEMA_VERSION = "experiment_v1"


class ExperimentError(ValueError):
    """Base class: the experiment cannot be reported."""


class ReconcileError(ExperimentError):
    """A run did not reconcile with the independent evaluator. Fail closed: no results are returned."""


class FairnessError(ExperimentError):
    """Runs were not made on identical dates, initial cash and costs."""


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


NOTICE = ("Mechanics report on synthetic fixtures; these numbers are not evidence of profitability or of any edge. "
          "Nothing here selects, tunes or ranks strategies.")

UNAVAILABLE_METRICS = {
    "gross_return": "not computed: costs compound with the path, and this run has no zero-cost shadow of the same "
                    "path; compare the caller-supplied zero-cost scenario instead",
    "annualized_return": "not computed: no annualisation convention is defined for this calendar",
    "risk_adjusted_ratios": "not computed: no annualisation or risk-free assumption is defined",
    "benchmark_relative": "not computed: every strategy is reported as its own run; no excess-return metric exists",
    "per_trade_pnl": "not computed: the logs record fills, not matched round trips",
    "intraday_drawdown": "not available: daily bars; drawdown is sampled at closes only",
    "total_return_with_dividend_signals": "not available: signals use price-only closes; dividends are paid to cash",
}


def _count(rows, key, value):
    return sum(1 for r in rows if r.get(key) == value)


def period_metrics(result, period_dates, reference_equity):
    """Metrics for one contiguous block of run dates, computed only from the simulator logs.

    net_return = equity(last)/reference - 1 (costs included: fees, spread and slippage are in the fills).
    max_drawdown_close_sampled: running peak starts at `reference_equity`; sampled at closes.
    fees_paid = sum of explicit fees. price_impact_cost = sum(shares * |fill price - ref_open|): the spread/slippage
    paid versus the open. notional_traded = sum(shares * fill price), both sides.
    turnover_two_sided_vs_mean_equity = notional_traded / mean(close equity over the period) (halve for one-way).
    exposure = 1 - cash_weight per close snapshot; holdings = symbols with shares > 0 per snapshot.
    A metric that cannot be computed from the logs is None with a reason; nothing is approximated.
    """
    dates = list(period_dates)
    if not dates:
        raise ExperimentError("empty period")
    eq, snaps = dict(result["equity"]), {s["date"]: s for s in result["snapshots"]}
    if any(d not in eq or d not in snaps for d in dates):
        raise ExperimentError("equity or snapshot rows missing for a period date")
    dset = set(dates)
    with localcontext() as ctx:
        ctx.prec = 50
        ref = ps.D(reference_equity)
        peak, mdd = ref, Decimal(0)
        for d in dates:
            peak = max(peak, eq[d])
            mdd = max(mdd, (peak - eq[d]) / peak)
        fills = [f for f in result["fills"] if f["date"] in dset]
        events = [e for e in result["events"] if e.get("date") in dset]
        notional = sum((f["shares"] * f["price"] for f in fills), Decimal(0))
        mean_eq = sum((eq[d] for d in dates), Decimal(0)) / len(dates)
        cws = [snaps[d]["cash_weight"] for d in dates]
        expo = {"exposure_mean": None, "exposure_min": None, "exposure_max": None, "sessions_fully_cash": None}
        reason = None
        if any(c is None for c in cws):
            reason = "cash_weight is null (zero equity) on at least one snapshot"
        else:
            e = [1 - c for c in cws]
            expo = {"exposure_mean": sum(e, Decimal(0)) / len(e), "exposure_min": min(e), "exposure_max": max(e),
                    "sessions_fully_cash": sum(1 for c in cws if c == 1)}
        held = [sum(1 for v in snaps[d]["shares"].values() if v > 0) for d in dates]
        return {
            "sessions": len(dates), "first_date": dates[0], "last_date": dates[-1],
            "start_equity": ref, "end_equity": eq[dates[-1]], "net_return": eq[dates[-1]] / ref - 1,
            "max_drawdown_close_sampled": mdd,
            "fees_paid": sum((f["fee"] for f in fills), Decimal(0)),
            "price_impact_cost": sum((f["shares"] * abs(f["price"] - f["ref_open"]) for f in fills), Decimal(0)),
            "fills": len(fills), "buys": _count(fills, "side", "buy"), "sells": _count(fills, "side", "sell"),
            "partial_fills": sum(1 for f in fills if f.get("partial")),
            "buy_unaffordable": _count(events, "event", "buy_unaffordable"),
            "skipped_missing_bar": _count(events, "event", "skipped_missing_bar"),
            "final_decisions_not_filled": _count(events, "event", "final_decision_not_filled"),
            "notional_traded": notional,
            "turnover_two_sided_vs_mean_equity": notional / mean_eq if mean_eq else None,
            **expo, "exposure_unavailable_reason": reason,
            "holdings_mean": Decimal(sum(held)) / len(held), "holdings_max": max(held),
        }


def _scenarios(cost_scenarios):
    items = list(cost_scenarios.items()) if isinstance(cost_scenarios, Mapping) else list(cost_scenarios)
    if not items:
        raise ExperimentError("at least one cost scenario is required (caller-supplied; none is assumed)")
    names = []
    for item in items:
        if not (isinstance(item, tuple) and len(item) == 2):
            raise ExperimentError("cost scenarios must be a mapping or (name, Costs) pairs")
        name, costs = item
        if not isinstance(name, str) or not name:
            raise ExperimentError("cost scenario names must be non-empty strings")
        if not isinstance(costs, ps.Costs):
            raise ExperimentError(f"cost scenario {name!r} must be a paper_sim.Costs")
        names.append(name)
    if len(set(names)) != len(names):
        raise ExperimentError("cost scenario names must be unique")
    return sorted(items, key=lambda x: x[0])


def _specs(specs):
    specs = predeclared_specs() if specs is None else list(specs)
    if not specs or not all(isinstance(s, StrategySpec) for s in specs):
        raise ExperimentError("specs must be a non-empty list of StrategySpec")
    ids = [s.id for s in specs]
    if len(set(ids)) != len(ids) or not all(s.id and s.version for s in specs):
        raise ExperimentError("strategy ids must be unique and every spec needs an id and a version")
    return sorted(specs, key=lambda s: s.id)


def _check_bars(bars):
    if not isinstance(bars, Mapping) or not bars:
        raise ExperimentError("bars must be a non-empty {symbol: {date: Bar}} mapping")
    for s, series in bars.items():
        if not series or not all(isinstance(b, ps.Bar) for b in series.values()):
            raise ExperimentError(f"{s}: bars must be a non-empty mapping of paper_sim.Bar")


def _identity_range(start, end, dates):
    return {"requested": {"start": start, "end": end},
            "effective": {"first": dates[0], "last": dates[-1], "sessions": len(dates)}}


def run_experiment(bars, initial_cash, cost_scenarios, specs=None, start=None, end=None):
    """Run every spec under every cost scenario on identical inputs, reconcile each run, and report.

    Fail closed: any fairness violation raises FairnessError and any run the independent evaluator cannot reconcile
    raises ReconcileError, in both cases before anything is reported. `cost_scenarios` is caller-supplied
    ({name: Costs} or (name, Costs) pairs); no cost level is assumed. Result order and identity do not depend on
    the input ordering of bars, specs or scenarios.
    """
    scenarios, specs = _scenarios(cost_scenarios), _specs(specs)
    _check_bars(bars)
    universe = sorted(bars)
    cash = ps.D(initial_cash)
    with localcontext() as ctx:
        ctx.prec = 50
        expected = sorted({d for s in bars.values() for d in s})
        expected = [d for d in expected if (start is None or d >= start) and (end is None or d <= end)]
        raw = []
        for spec in specs:
            for name, costs in scenarios:
                strat = spec.factory(list(universe))
                raw.append((spec, name, costs, strat, ps.run(bars, strat, cash, costs, start, end)))
        for spec, name, costs, _, result in raw:
            tag = f"{spec.id}/{name}"
            if [d for d, _ in result["equity"]] != expected:
                raise FairnessError(f"{tag}: run dates differ from the shared calendar")
            if result["initial_cash"] != cash:
                raise FairnessError(f"{tag}: initial cash differs from the shared initial cash")
            c = result["costs"]
            if (c["fee_bps"], c["spread_bps"], c["slippage_bps"]) != tuple(
                    ps.D(v) for v in (costs.fee_bps, costs.spread_bps, costs.slippage_bps)):
                raise FairnessError(f"{tag}: run costs differ from the supplied cost scenario")
        for spec, name, costs, _, result in raw:
            ok, details = ev.reconcile(bars, result, costs)
            if not ok:
                raise ReconcileError(f"{spec.id}/{name} did not reconcile: {details.get('errors')}")
        bars_sha, schema = ps.bars_digest(bars), {"experiment": EXPERIMENT_SCHEMA_VERSION,
                                                  "simulator": ps.SIM_SCHEMA_VERSION,
                                                  "evaluator": ev.EVAL_SCHEMA_VERSION}
        rng = _identity_range(start, end, expected)
        runs = []
        for spec, name, costs, strat, result in raw:
            diag = strat.diagnostics_sha256() if hasattr(strat, "diagnostics_sha256") else None
            run_id = {"strategy": {"id": spec.id, "version": spec.version, "params": dict(spec.params)},
                      "cost_scenario": name, "costs": dict(result["costs"]), "schema": schema,
                      "bars_sha256": bars_sha, "universe": universe, "initial_cash": cash, "range": rng,
                      "diagnostics_sha256": diag, "simulator_log_sha256": result["log_sha256"]}
            runs.append({"strategy_id": spec.id, "strategy_version": spec.version, "cost_scenario": name,
                         "bars_sha256": bars_sha, "diagnostics_sha256": diag,
                         "simulator_log_sha256": result["log_sha256"], "run_sha256": ps.log_hash(run_id),
                         "reconciled": True,
                         "report_only": {"full_range": period_metrics(result, expected, cash)}})
        identity = {"schema": schema, "bars_sha256": bars_sha, "universe": universe, "initial_cash": cash,
                    "range": rng,
                    "cost_ladder": {n: {"fee_bps": ps.D(c.fee_bps), "spread_bps": ps.D(c.spread_bps),
                                        "slippage_bps": ps.D(c.slippage_bps)} for n, c in scenarios},
                    "strategies": [{"id": s.id, "version": s.version, "params": dict(s.params)} for s in specs],
                    "runs": [[r["strategy_id"], r["cost_scenario"], r["run_sha256"]] for r in runs]}
        return {"schema_version": EXPERIMENT_SCHEMA_VERSION, "identity": identity,
                "experiment_sha256": ps.log_hash(identity), "runs": runs,
                "unavailable_metrics": dict(UNAVAILABLE_METRICS), "notice": NOTICE}
