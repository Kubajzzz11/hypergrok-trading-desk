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
    """Runs were not made on identical bars, dates, initial cash and costs."""


class LookAheadError(ExperimentError):
    """A strategy was given, or its decisions depend on, data dated after the decision date."""


class ComparisonError(ExperimentError):
    """Two runs cannot be compared pairwise (different scenario, bars, period or identical strategy)."""


PARTITION_NAMES = ("train", "validation", "holdout")
DEFAULT_FRACTIONS = ("0.5", "0.25", "0.25")


def partition_dates(dates, fractions=DEFAULT_FRACTIONS):
    """Contiguous chronological {train, validation, holdout} date lists. Never shuffled; every part is non-empty."""
    fr = [ps.D(f) for f in fractions]
    if len(fr) != 3 or any(not f.is_finite() or f <= 0 for f in fr) or sum(fr) != 1:
        raise ExperimentError("partition_fractions must be three positive fractions summing to 1")
    with localcontext() as ctx:
        ctx.prec = 50
        parts = ps.chronological_split(sorted(set(dates)), fr)
    if any(not p for p in parts):
        raise ExperimentError("a partition would be empty: too few sessions for these fractions")
    return dict(zip(PARTITION_NAMES, parts))


class _PointInTime:
    """Transparent wrapper: rejects any history that is not strictly ascending and dated at or before the decision."""

    def __init__(self, inner, name):
        self.inner, self.name = inner, name

    def __getattr__(self, attr):
        return getattr(self.inner, attr)

    def __call__(self, date, history):
        for s, series in history.items():
            dates = [d for d, _ in series]
            if any(d > date for d in dates) or any(a >= b for a, b in zip(dates, dates[1:])):
                raise LookAheadError(f"{self.name}: history for {s} is not strictly ascending and <= {date}")
        return self.inner(date, history)


def check_point_in_time(spec, bars, initial_cash, probe_date, costs=None, full_decisions=None, start=None):
    """Raise LookAheadError unless every decision dated <= probe_date is unchanged when all later bars are removed.

    Detects dependence on bars after `probe_date` that flows through the simulator's inputs (for example a history
    value leak). It cannot see a strategy that reads data through a side channel such as a global or a closure, and a
    one-session leak only shows on decisions within that horizon of `probe_date` (a rebalance date for monthly rules).
    """
    costs = costs or ps.Costs()
    universe = sorted(bars)
    if full_decisions is None:
        full_decisions = ps.run(bars, _PointInTime(spec.factory(list(universe)), spec.id), initial_cash,
                                costs, start)["decisions"]
    cut = {s: {d: b for d, b in series.items() if d <= probe_date} for s, series in bars.items()}
    part = ps.run(cut, _PointInTime(spec.factory(list(universe)), spec.id), initial_cash, costs,
                  start)["decisions"]
    full = [(d["date"], d["weights"]) for d in full_decisions if d["date"] <= probe_date]
    if full != [(d["date"], d["weights"]) for d in part]:
        raise LookAheadError(f"{spec.id}: decisions through {probe_date} change when later bars are removed")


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
    "benchmark_relative": "not computed per run, and no annualised or risk-adjusted excess return exists; only the "
                          "paired period differences in `comparisons` are reported",
    "per_trade_pnl": "not computed: the logs record fills, not matched round trips",
    "intraday_drawdown": "not available: daily bars; drawdown is sampled at closes only",
    "total_return_with_dividend_signals": "not available: signals use price-only closes; dividends are paid to cash",
}


# (candidate, baseline) pairs, predeclared. Differences are always candidate minus baseline, never ranked.
COMPARISON_PAIRS = (("momentum_top3_equal_nofilter", "equal_weight_hold"),
                    ("momentum_top3_equal_sma200", "equal_weight_hold"),
                    ("momentum_trend_v1", "equal_weight_hold"),
                    ("momentum_top3_equal_sma200", "momentum_top3_equal_nofilter"))


def canonical_fraction(f):
    return ps.canonical_decimal(ps.D(f))


def development_view(result):
    """The result without the holdout and full-range sections: all that any model-selection code may look at.

    This module never ranks or selects. The view exists so a caller can hand off train/validation numbers without
    the holdout travelling with them. It carries no run/experiment/bars/log digest: those bind the full-range bars and
    logs and so change with the holdout. The full identity stays in the full report.
    """
    keep = ("strategy_id", "strategy_version", "cost_scenario", "reconciled", "development")
    return {"schema_version": result["schema_version"],
            "partitions": {n: result["partitions"][n] for n in ("train", "validation")},
            "runs": [{k: r[k] for k in keep} for r in result["runs"]],
            "comparisons": [{"candidate_id": c["candidate_id"], "baseline_id": c["baseline_id"],
                             "cost_scenario": c["cost_scenario"], "development": c["development"]}
                            for c in result["comparisons"]],
            "unavailable_metrics": result["unavailable_metrics"], "notice": result["notice"]}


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


def compare_periods(cand, base):
    """Candidate-minus-baseline differences for one period of two runs under the same scenario and period dates.

    Each run keeps its own path-continuous start equity for the period (its prior period's closing equity); both are
    reported, so a later period's end_equity_diff mixes the path before the period and the period itself.

    net_return_diff_pp = (net_return_c - net_return_b) * 100; end_equity_diff in currency; max_drawdown_diff_pp =
    (mdd_c - mdd_b) * 100 (positive = deeper drawdown than the baseline); fees_diff = fees_c - fees_b;
    turnover_diff = turnover_c - turnover_b (two-sided notional / mean equity); exposure_mean_diff_pp =
    (exposure_mean_c - exposure_mean_b) * 100. A difference is None with a reason if either input is None.
    """
    for k in ("first_date", "last_date", "sessions"):
        if cand[k] != base[k]:
            raise ComparisonError(f"periods differ in {k}: {cand[k]!r} vs {base[k]!r}")
    unavailable = {}
    with localcontext() as ctx:
        ctx.prec = 50

        def diff(name, a, b, scale=1, why=None):
            if a is None or b is None:
                who = "candidate" if a is None else "baseline"
                unavailable[name] = f"{who} input is None" + (f": {why[who]}" if why and why[who] else "")
                return None
            return (a - b) * scale
        why = {"candidate": cand["exposure_unavailable_reason"], "baseline": base["exposure_unavailable_reason"]}
        out = {"first_date": cand["first_date"], "last_date": cand["last_date"], "sessions": cand["sessions"],
               "candidate_start_equity": cand["start_equity"], "baseline_start_equity": base["start_equity"],
               "net_return_diff_pp": diff("net_return_diff_pp", cand["net_return"], base["net_return"], 100),
               "end_equity_diff": diff("end_equity_diff", cand["end_equity"], base["end_equity"]),
               "max_drawdown_diff_pp": diff("max_drawdown_diff_pp", cand["max_drawdown_close_sampled"],
                                            base["max_drawdown_close_sampled"], 100),
               "fees_diff": diff("fees_diff", cand["fees_paid"], base["fees_paid"]),
               "turnover_diff": diff("turnover_diff", cand["turnover_two_sided_vs_mean_equity"],
                                     base["turnover_two_sided_vs_mean_equity"]),
               "exposure_mean_diff_pp": diff("exposure_mean_diff_pp", cand["exposure_mean"], base["exposure_mean"],
                                             100, why)}
    out["unavailable"] = unavailable
    return out


def compare_runs(cand, base):
    """Paired comparison of two experiment runs: same cost scenario, same bars, same period boundaries."""
    if cand["cost_scenario"] != base["cost_scenario"]:
        raise ComparisonError("runs are from different cost scenarios; cross-scenario comparison is not allowed")
    if cand["bars_sha256"] != base["bars_sha256"]:
        raise ComparisonError("runs were made on different bars")
    if cand["strategy_id"] == base["strategy_id"]:
        raise ComparisonError("a strategy is not compared with itself")
    dev = {n: compare_periods(cand["development"][n], base["development"][n]) for n in ("train", "validation")}
    rep = {n: compare_periods(cand["report_only"][n], base["report_only"][n]) for n in ("holdout", "full_range")}
    entry = {"candidate_id": cand["strategy_id"], "baseline_id": base["strategy_id"],
             "cost_scenario": cand["cost_scenario"], "candidate_run_sha256": cand["run_sha256"],
             "baseline_run_sha256": base["run_sha256"], "development": dev, "report_only": rep}
    entry["comparison_sha256"] = ps.log_hash(entry)
    return entry


def paired_comparisons(runs):
    """Every predeclared pair under every scenario, sorted by (candidate, baseline, scenario); no ranking.

    A pair whose candidate is present but baseline is not is listed in the second return value with a reason.
    """
    by = {(r["strategy_id"], r["cost_scenario"]): r for r in runs}
    ids = {k[0] for k in by}
    scenarios = sorted({k[1] for k in by})
    comps, missing = [], []
    for c, b in sorted(COMPARISON_PAIRS):
        if c not in ids:
            continue
        if b not in ids:
            missing.append({"candidate_id": c, "baseline_id": b,
                            "reason": f"baseline {b} is not in this experiment; nothing was substituted"})
            continue
        comps.extend(compare_runs(by[(c, s)], by[(b, s)]) for s in scenarios)
    return comps, missing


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


def run_experiment(bars, initial_cash, cost_scenarios, specs=None, start=None, end=None,
                   partition_fractions=DEFAULT_FRACTIONS):
    """Run every spec under every cost scenario on identical inputs, reconcile each run, and report.

    Fail closed: any fairness violation raises FairnessError and any run the independent evaluator cannot reconcile
    raises ReconcileError, in both cases before anything is reported. `cost_scenarios` is caller-supplied
    ({name: Costs} or (name, Costs) pairs); no cost level is assumed. Result order and identity do not depend on
    the input ordering of bars, specs or scenarios.

    Partitions are chronological blocks of the effective run calendar. Train and validation metrics are reported under
    `development`; the holdout and the full range are under `report_only` and nothing consumes them. All runs are a
    single continuous run per (strategy, scenario); period metrics are slices of that run, each starting from the
    prior period's closing equity.
    """
    scenarios, specs = _scenarios(cost_scenarios), _specs(specs)
    _check_bars(bars)
    universe = sorted(bars)
    cash = ps.D(initial_cash)
    with localcontext() as ctx:
        ctx.prec = 50
        expected = sorted({d for s in bars.values() for d in s})
        expected = [d for d in expected if (start is None or d >= start) and (end is None or d <= end)]
        parts = partition_dates(expected, partition_fractions) if expected else {}
        bars_sha = ps.bars_digest(bars)
        raw = []
        for spec in specs:
            for name, costs in scenarios:
                strat = _PointInTime(spec.factory(list(universe)), spec.id)
                raw.append((spec, name, costs, strat, ps.run(bars, strat, cash, costs, start, end)))
        if ps.bars_digest(bars) != bars_sha:
            raise FairnessError("the input bars changed while the experiment was running")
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
        # Dev/holdout boundary: decisions through the validation end must not depend on any holdout bar.
        val_end, first_costs = parts["validation"][-1], scenarios[0][1]
        for spec in specs:
            full = next(r["decisions"] for sp, n, c, _, r in raw if sp is spec and c is first_costs)
            check_point_in_time(spec, bars, cash, val_end, first_costs, full, start)
        schema = {"experiment": EXPERIMENT_SCHEMA_VERSION, "simulator": ps.SIM_SCHEMA_VERSION,
                  "evaluator": ev.EVAL_SCHEMA_VERSION}
        rng = _identity_range(start, end, expected)
        frac = [canonical_fraction(f) for f in partition_fractions]
        part_info = {n: {"first": p[0], "last": p[-1], "sessions": len(p)} for n, p in parts.items()}
        runs = []
        for spec, name, costs, strat, result in raw:
            diag = strat.diagnostics_sha256() if hasattr(strat, "diagnostics_sha256") else None
            run_id = {"strategy": {"id": spec.id, "version": spec.version, "params": dict(spec.params)},
                      "cost_scenario": name, "costs": dict(result["costs"]), "schema": schema,
                      "bars_sha256": bars_sha, "universe": universe, "initial_cash": cash, "range": rng,
                      "partitions": {"fractions": frac, "periods": part_info}, "diagnostics_sha256": diag, "simulator_log_sha256": result["log_sha256"]}
            eq = dict(result["equity"])
            refs = {"train": cash, "validation": eq[parts["train"][-1]], "holdout": eq[parts["validation"][-1]]}
            pm = {n: period_metrics(result, parts[n], refs[n]) for n in PARTITION_NAMES}
            runs.append({"strategy_id": spec.id, "strategy_version": spec.version, "cost_scenario": name,
                         "bars_sha256": bars_sha, "diagnostics_sha256": diag,
                         "simulator_log_sha256": result["log_sha256"], "run_sha256": ps.log_hash(run_id),
                         "reconciled": True,
                         "development": {"train": pm["train"], "validation": pm["validation"]},
                         "report_only": {"holdout": pm["holdout"],
                                         "full_range": period_metrics(result, expected, cash)}})
        comps, comps_missing = paired_comparisons(runs)
        identity = {"schema": schema, "bars_sha256": bars_sha, "universe": universe, "initial_cash": cash,
                    "range": rng, "partitions": {"fractions": frac, "periods": part_info},
                    "cost_ladder": {n: {"fee_bps": ps.D(c.fee_bps), "spread_bps": ps.D(c.spread_bps),
                                        "slippage_bps": ps.D(c.slippage_bps)} for n, c in scenarios},
                    "strategies": [{"id": s.id, "version": s.version, "params": dict(s.params)} for s in specs],
                    "runs": [[r["strategy_id"], r["cost_scenario"], r["run_sha256"]] for r in runs],
                    "comparisons": [[c["candidate_id"], c["baseline_id"], c["cost_scenario"], c["comparison_sha256"]]
                                    for c in comps],
                    "comparisons_unavailable": comps_missing}
        return {"schema_version": EXPERIMENT_SCHEMA_VERSION, "identity": identity, "partitions": part_info,
                "experiment_sha256": ps.log_hash(identity), "runs": runs, "comparisons": comps,
                "comparisons_unavailable": comps_missing,
                "unavailable_metrics": dict(UNAVAILABLE_METRICS), "notice": NOTICE}
