"""Issue #36 benchmark step 2: harness core (fairness, fail-closed reconcile, metrics, identity).

Synthetic fixtures validate mechanics only. No assertion here, and no output of the harness, is evidence of an edge.
"""
import os
import sys
import unittest
from datetime import date
from decimal import Decimal as D, localcontext
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import evaluate as ev, momentum_trend as mt, paper_sim as ps  # noqa: E402
from research import experiment as ex  # noqa: E402
from research.test_momentum_trend import weekdays, path, bars_from  # noqa: E402

N = 380
DATES = weekdays(date(2020, 1, 1), N)
_C = path("0.001", "0.004", n=N)
PATHS = {"A": path("0.003", "0.004", n=N), "B": path("0.002", "0.004", n=N),
         "C": [c if k < 340 else c / 2 for k, c in enumerate(_C)],       # 2:1 split on DATES[340]
         "D": path("-0.002", "0.004", n=N)}
EXTRA = {("A", DATES[300]): (D("0.2"),), ("C", DATES[340]): (D(0), D(2))}
ZERO, NONZERO = ps.Costs(), ps.Costs(fee_bps=5, spread_bps=4, slippage_bps=3)
SCENARIOS = {"zero": ZERO, "synthetic_nonzero": NONZERO}
BARS = bars_from(PATHS, DATES, extra=EXTRA)
REAL_RUN, REAL_RECONCILE = ps.run, ev.reconcile


def go(bars=None, cash=100000, scenarios=None, **kw):
    return ex.run_experiment(BARS if bars is None else bars, cash, SCENARIOS if scenarios is None else scenarios, **kw)


class Capture:
    def __init__(self):
        self.results = []

    def __call__(self, *a, **k):
        r = REAL_RUN(*a, **k)
        self.results.append(r)
        return r


class PeriodMetricTests(unittest.TestCase):
    def setUp(self):
        z = D(0)
        self.dates = ["d1", "d2", "d3", "d4"]
        self.result = {
            "initial_cash": D(1000),
            "equity": [("d1", D(1000)), ("d2", D(1100)), ("d3", D(990)), ("d4", D(1210))],
            "fills": [
                {"date": "d2", "symbol": "A", "side": "buy", "shares": D(10), "ref_open": D(100), "price": D("100.1"),
                 "fee": D("0.5"), "partial": False},
                {"date": "d4", "symbol": "A", "side": "sell", "shares": D(5), "ref_open": D(110), "price": D("109.9"),
                 "fee": D("0.3"), "partial": True}],
            "events": [{"date": "d3", "symbol": "B", "event": "buy_unaffordable"},
                       {"date": "d3", "symbol": "B", "event": "skipped_missing_bar"},
                       {"date": "d4", "event": "final_decision_not_filled"},
                       {"date": "d2", "symbol": "A", "event": "dividend", "amount": D(1)}],
            "snapshots": [
                {"date": "d1", "cash_weight": D(1), "shares": {"A": z, "B": z}},
                {"date": "d2", "cash_weight": D("0.5"), "shares": {"A": D(10), "B": z}},
                {"date": "d3", "cash_weight": D("0.5"), "shares": {"A": D(10), "B": z}},
                {"date": "d4", "cash_weight": D("0.25"), "shares": {"A": D(5), "B": D(1)}}]}

    def test_full_period_formulas(self):
        m = ex.period_metrics(self.result, self.dates, D(1000))
        self.assertEqual(m["sessions"], 4)
        self.assertEqual(m["start_equity"], D(1000))
        self.assertEqual(m["end_equity"], D(1210))
        self.assertEqual(m["net_return"], D("0.21"))
        self.assertEqual(m["max_drawdown_close_sampled"], D("0.1"))   # peak 1100 -> 990
        self.assertEqual(m["fees_paid"], D("0.8"))
        self.assertEqual(m["price_impact_cost"], D("1.5"))            # 10*0.1 + 5*0.1 vs ref_open
        self.assertEqual((m["fills"], m["buys"], m["sells"], m["partial_fills"]), (2, 1, 1, 1))
        self.assertEqual((m["buy_unaffordable"], m["skipped_missing_bar"]), (1, 1))
        self.assertEqual(m["notional_traded"], D("1550.5"))
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(m["turnover_two_sided_vs_mean_equity"], D("1550.5") / D(1075))
        self.assertEqual(m["exposure_mean"], D("0.4375"))
        self.assertEqual((m["exposure_min"], m["exposure_max"]), (D(0), D("0.75")))
        self.assertEqual(m["sessions_fully_cash"], 1)
        self.assertEqual((m["holdings_mean"], m["holdings_max"]), (D(1), 2))
        self.assertEqual(m["final_decisions_not_filled"], 1)

    def test_later_period_uses_prior_equity_as_reference_and_only_its_own_rows(self):
        m = ex.period_metrics(self.result, ["d3", "d4"], D(1100))
        self.assertEqual(m["net_return"], D("0.1"))                   # 1210/1100 - 1
        self.assertEqual(m["max_drawdown_close_sampled"], D("0.1"))   # peak starts at the reference 1100
        self.assertEqual((m["fills"], m["sells"], m["buys"]), (1, 1, 0))
        self.assertEqual(m["fees_paid"], D("0.3"))
        self.assertEqual(m["exposure_mean"], D("0.625"))

    def test_null_cash_weight_makes_exposure_unavailable_not_approximated(self):
        self.result["snapshots"][1]["cash_weight"] = None
        m = ex.period_metrics(self.result, self.dates, D(1000))
        self.assertIsNone(m["exposure_mean"])
        self.assertIn("cash_weight", m["exposure_unavailable_reason"])

    def test_missing_snapshot_or_equity_rows_are_rejected(self):
        del self.result["snapshots"][2]
        with self.assertRaises(ex.ExperimentError):
            ex.period_metrics(self.result, self.dates, D(1000))

    def test_no_float_values(self):
        m = ex.period_metrics(self.result, self.dates, D(1000))
        self.assertFalse([k for k, v in m.items() if isinstance(v, float)])


class HarnessCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cap = Capture()
        with mock.patch.object(ps, "run", cls.cap):
            cls.res = go()

    def test_every_strategy_runs_under_every_scenario_in_sorted_order(self):
        keys = [(r["strategy_id"], r["cost_scenario"]) for r in self.res["runs"]]
        self.assertEqual(len(keys), 8)
        self.assertEqual(keys, sorted(keys))
        self.assertEqual({k[0] for k in keys}, {s.id for s in ex.predeclared_specs()})
        self.assertEqual({k[1] for k in keys}, {"zero", "synthetic_nonzero"})

    def test_all_runs_share_dates_cash_and_bars(self):
        self.assertEqual(len(self.cap.results), 12)       # 8 experiment runs, then 4 truncated point-in-time checks
        main = self.cap.results[:8]
        self.assertEqual(len({tuple(d for d, _ in r["equity"]) for r in main}), 1)
        self.assertEqual({r["initial_cash"] for r in main}, {D(100000)})
        self.assertEqual(len({r["bars_sha256"] for r in self.res["runs"]}), 1)

    def test_every_run_is_reconciled_with_explicit_costs(self):
        calls = []

        def spy(bars, result, costs=None):
            calls.append(costs)
            return REAL_RECONCILE(bars, result, costs)
        with mock.patch.object(ev, "reconcile", spy):
            go()
        self.assertEqual(len(calls), 8)
        self.assertTrue(all(isinstance(c, ps.Costs) for c in calls))
        self.assertTrue(all(r["reconciled"] is True for r in self.res["runs"]))

    def test_metrics_agree_with_the_existing_evaluator_metrics(self):
        by_log = {r["log_sha256"]: r for r in self.cap.results}
        for run in self.res["runs"]:
            raw = by_log[run["simulator_log_sha256"]]
            with localcontext() as ctx:
                ctx.prec = 50
                m = ev.metrics(raw)
            full = run["report_only"]["full_range"]
            self.assertEqual(full["net_return"], m["total_return"])
            self.assertEqual(full["max_drawdown_close_sampled"], m["max_drawdown_close_sampled"])
            self.assertEqual(full["fees_paid"], m["fees_paid"])
            self.assertEqual(full["fills"], m["fills"])

    def test_candidate_run_is_the_unmodified_v1_1(self):
        for name, costs in SCENARIOS.items():
            cand = mt.run_candidate(BARS, sorted(BARS), 100000, costs)
            run = next(r for r in self.res["runs"] if r["strategy_id"] == mt.STRATEGY_ID
                       and r["cost_scenario"] == name)
            self.assertEqual(run["simulator_log_sha256"], cand["result"]["log_sha256"])
            self.assertEqual(run["diagnostics_sha256"], cand["diagnostics_sha256"])
            self.assertEqual(run["strategy_version"], "momentum_trend_v1.1")

    def test_costs_matter_only_through_the_supplied_scenarios(self):
        by = {(r["strategy_id"], r["cost_scenario"]): r["report_only"]["full_range"] for r in self.res["runs"]}
        for sid in {k[0] for k in by}:
            self.assertEqual(by[(sid, "zero")]["fees_paid"], 0)
            self.assertEqual(by[(sid, "zero")]["price_impact_cost"], 0)
            self.assertGreater(by[(sid, "synthetic_nonzero")]["fees_paid"], 0)
            self.assertGreater(by[(sid, "synthetic_nonzero")]["price_impact_cost"], 0)

    def test_unavailable_metrics_are_labelled_and_no_edge_vocabulary(self):
        for k in ("gross_return", "annualized_return", "risk_adjusted_ratios", "benchmark_relative", "per_trade_pnl"):
            self.assertIn(k, self.res["unavailable_metrics"])
        self.assertIn("not evidence", self.res["notice"])
        self.assertIn("synthetic", self.res["notice"])
        flat = str(self.res).lower()
        for word in ("sharpe", "alpha", "outperform", "profitable"):
            self.assertNotIn(word, flat.replace("not evidence of profitability", ""))


class FailClosedTests(unittest.TestCase):
    def test_a_run_that_does_not_reconcile_aborts_the_whole_experiment(self):
        with mock.patch.object(ev, "reconcile", lambda b, r, c=None: (False, {"errors": ["boom"]})):
            with self.assertRaises(ex.ReconcileError) as cm:
                go()
        self.assertIn("boom", str(cm.exception))

    def test_tampered_simulator_output_is_rejected_by_the_real_evaluator(self):
        def tampered(bars, strat, cash, costs, start=None, end=None):
            r = REAL_RUN(bars, strat, cash, costs, start, end)
            if isinstance(getattr(strat, "inner", strat), mt.MomentumTrendV1):
                r["equity"][-1] = (r["equity"][-1][0], r["equity"][-1][1] + 1)
            return r
        with mock.patch.object(ps, "run", tampered):
            with self.assertRaises(ex.ReconcileError) as cm:
                go()
        self.assertIn(mt.STRATEGY_ID, str(cm.exception))

    def test_reconcile_crash_also_fails_closed(self):
        def crash(*a, **k):
            raise RuntimeError("evaluator crashed")
        with mock.patch.object(ev, "reconcile", crash):
            with self.assertRaises(RuntimeError):
                go()


class FairnessTests(unittest.TestCase):
    def _patched(self, **override):
        def fake(bars, strat, cash, costs, start=None, end=None):
            if isinstance(getattr(strat, "inner", strat), mt.MomentumTrendV1):
                cash = override.get("cash", cash)
                costs = override.get("costs", costs)
                start = override.get("start", start)
                end = override.get("end", end)
            return REAL_RUN(bars, strat, cash, costs, start, end)
        return mock.patch.object(ps, "run", fake)

    def test_different_date_range_for_one_strategy_is_rejected(self):
        with self._patched(start=DATES[10]):
            with self.assertRaises(ex.FairnessError):
                go()

    def test_different_initial_cash_for_one_strategy_is_rejected(self):
        with self._patched(cash=D(99999)):
            with self.assertRaises(ex.FairnessError):
                go()

    def test_different_costs_for_one_strategy_are_rejected(self):
        with self._patched(costs=ps.Costs(fee_bps=1)):
            with self.assertRaises(ex.FairnessError):
                go()

    def test_inputs_are_validated(self):
        bad = [dict(scenarios={}), dict(scenarios={"x": "not costs"}), dict(scenarios={"": ZERO}),
               dict(scenarios=[("a", ZERO), ("a", NONZERO)]), dict(specs=[]),
               dict(specs=ex.predeclared_specs() + ex.predeclared_specs()[:1]), dict(start=DATES[5], end=DATES[2])]
        for kw in bad:
            with self.assertRaises(ValueError, msg=str(kw)):
                go(**kw)
        with self.assertRaises(ValueError):
            ex.run_experiment({}, 1000, SCENARIOS)
        with self.assertRaises(ValueError):
            go(cash=0)


class InvalidStrategyOutputTests(unittest.TestCase):
    def _spec(self, weights):
        return ex.StrategySpec("bad", "bad_v1", {}, lambda symbols: (lambda date, history: weights))

    def test_invalid_weights_abort_the_experiment(self):
        for w in ({"A": D("0.7"), "B": D("0.7")}, {"A": D("-0.1")}, {"ZZZ": D("0.1")}, {"A": D("NaN")}):
            with self.assertRaises(ValueError, msg=str(w)):
                go(specs=[self._spec(w)])


class IdentityTests(unittest.TestCase):
    ONE = {"zero": ZERO}

    @classmethod
    def setUpClass(cls):
        cls.base = go(scenarios=cls.ONE)["experiment_sha256"]

    def test_same_inputs_give_the_same_identity_and_results(self):
        again = go(scenarios=self.ONE)
        self.assertEqual(again["experiment_sha256"], self.base)
        self.assertEqual(again, go(scenarios=self.ONE))

    def test_input_ordering_does_not_change_identity(self):
        shuffled_bars = {s: dict(reversed(list(BARS[s].items()))) for s in reversed(sorted(BARS))}
        scen = [("synthetic_nonzero", NONZERO), ("zero", ZERO)]
        specs = list(reversed(ex.predeclared_specs()))
        r = go(bars=shuffled_bars, scenarios=scen, specs=specs)
        self.assertEqual(r["experiment_sha256"], go()["experiment_sha256"])
        self.assertEqual(r, go())

    def test_equivalent_decimal_spellings_do_not_change_identity(self):
        def respell(x):  # same value, extra trailing zeros: exact, no rounding
            t = x.as_tuple()
            return D((t.sign, t.digits + (0, 0, 0), t.exponent - 3))
        rows = {s: {d: tuple(respell(v) for v in (b.open, b.close, b.dividend, b.split))
                    for d, b in BARS[s].items()} for s in BARS}
        self.assertNotEqual(str(rows["A"][DATES[0]][0]), str(BARS["A"][DATES[0]].open))
        self.assertEqual(go(bars=ps.make_bars(rows), scenarios=self.ONE)["experiment_sha256"], self.base)

    def _changed(self, bars=None, scenarios=None, **kw):
        return go(bars=bars, scenarios=self.ONE if scenarios is None else scenarios, **kw)["experiment_sha256"] != self.base

    def test_any_relevant_input_change_changes_identity(self):
        def tweak(sym, d, **f):
            b = {s: dict(v) for s, v in BARS.items()}
            old = b[sym][d]
            b[sym][d] = ps.Bar(f.get("open", old.open), f.get("close", old.close), f.get("dividend", old.dividend),
                               f.get("split", old.split))
            return b
        self.assertTrue(self._changed(tweak("D", DATES[3], open=D("99.99"))))                # early OHLC
        self.assertTrue(self._changed(tweak("D", DATES[-1], close=D("1.5"))))                # last bar
        self.assertTrue(self._changed(tweak("D", DATES[7], dividend=D("0.01"))))             # unheld dividend
        self.assertTrue(self._changed(cash=100001))
        self.assertTrue(self._changed(scenarios={"zero": ps.Costs(fee_bps=6)}))
        self.assertTrue(self._changed(scenarios={"renamed": ZERO}))
        self.assertTrue(self._changed(scenarios=SCENARIOS))
        self.assertTrue(self._changed(start=DATES[1]))
        self.assertTrue(self._changed(end=DATES[-2]))
        dropped = {s: v for s, v in BARS.items() if s != "D"}
        self.assertTrue(self._changed(bars=dropped))                                          # universe

    def test_strategy_version_params_and_schema_versions_change_identity(self):
        specs = ex.predeclared_specs()
        s0 = specs[0]
        for alt in (ex.StrategySpec(s0.id, s0.version + "x", s0.params, s0.factory),
                    ex.StrategySpec(s0.id, s0.version, dict(s0.params, extra=1), s0.factory)):
            self.assertTrue(self._changed(specs=[alt] + specs[1:]))
        for mod, name in ((ps, "SIM_SCHEMA_VERSION"), (ev, "EVAL_SCHEMA_VERSION"), (ex, "EXPERIMENT_SCHEMA_VERSION")):
            with mock.patch.object(mod, name, getattr(mod, name) + "x"):
                self.assertTrue(self._changed(), name)

    def test_run_identity_binds_log_and_diagnostics_digests(self):
        res = go(scenarios=self.ONE)
        for run in res["runs"]:
            self.assertEqual(len(run["run_sha256"]), 64)
            self.assertEqual(len(run["simulator_log_sha256"]), 64)
        self.assertEqual(len({r["run_sha256"] for r in res["runs"]}), 4)
        self.assertEqual(res["identity"]["bars_sha256"], ps.bars_digest(BARS))
        self.assertEqual(res["identity"]["universe"], sorted(BARS))
        self.assertEqual(res["identity"]["schema"]["experiment"], ex.EXPERIMENT_SCHEMA_VERSION)
        self.assertEqual(ps.log_hash(res["identity"]), res["experiment_sha256"])


if __name__ == "__main__":
    unittest.main()
