"""Issue #36: deterministic paired comparisons against the baselines (mechanics only).

Synthetic fixtures validate mechanics only. Nothing here is evidence of an edge or of profitability.
"""
import copy
import inspect
import os
import sys
import unittest
from decimal import Decimal as D, localcontext

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import experiment as ex, paper_sim as ps  # noqa: E402
from research.test_experiment_harness import BARS, DATES, ZERO, NONZERO, SCENARIOS, go  # noqa: E402
from research.test_experiment_partitions import FR, shifted_holdout  # noqa: E402

PAIRS = [("momentum_top3_equal_nofilter", "equal_weight_hold"),
         ("momentum_top3_equal_sma200", "equal_weight_hold"),
         ("momentum_trend_v1", "equal_weight_hold"),
         ("momentum_top3_equal_sma200", "momentum_top3_equal_nofilter")]
FIELDS = ("net_return_diff_pp", "end_equity_diff", "max_drawdown_diff_pp", "fees_diff", "turnover_diff",
          "exposure_mean_diff_pp")


def metrics(**kw):
    m = {"sessions": 3, "first_date": "d1", "last_date": "d3", "start_equity": D(1000), "end_equity": D(1100),
         "net_return": D("0.1"), "max_drawdown_close_sampled": D("0.05"), "fees_paid": D(3),
         "turnover_two_sided_vs_mean_equity": D("0.4"), "exposure_mean": D("0.5"), "exposure_unavailable_reason": None}
    m.update(kw)
    return m


def runs_of(res, cand, base, scenario):
    by = {(r["strategy_id"], r["cost_scenario"]): r for r in res["runs"]}
    return by[(cand, scenario)], by[(base, scenario)]


class CompareFormulaTests(unittest.TestCase):
    def test_formulas_and_signs(self):
        c = metrics()
        b = metrics(end_equity=D(1050), net_return=D("0.05"), max_drawdown_close_sampled=D("0.02"),
                    fees_paid=D(1), turnover_two_sided_vs_mean_equity=D("0.1"), exposure_mean=D("0.25"))
        out = ex.compare_periods(c, b)
        self.assertEqual(out["net_return_diff_pp"], D(5))
        self.assertEqual(out["end_equity_diff"], D(50))
        self.assertEqual(out["max_drawdown_diff_pp"], D(3))          # positive = deeper drawdown than the baseline
        self.assertEqual(out["fees_diff"], D(2))
        self.assertEqual(out["turnover_diff"], D("0.3"))
        self.assertEqual(out["exposure_mean_diff_pp"], D(25))
        self.assertEqual(out["unavailable"], {})
        self.assertEqual((out["first_date"], out["last_date"], out["sessions"]), ("d1", "d3", 3))

    def test_null_propagates_with_precise_reason_and_no_proxy(self):
        c = metrics(exposure_mean=None, exposure_unavailable_reason="cash_weight is null")
        b = metrics(turnover_two_sided_vs_mean_equity=None)
        out = ex.compare_periods(c, b)
        self.assertIsNone(out["exposure_mean_diff_pp"])
        self.assertIn("candidate", out["unavailable"]["exposure_mean_diff_pp"])
        self.assertIn("cash_weight is null", out["unavailable"]["exposure_mean_diff_pp"])
        self.assertIsNone(out["turnover_diff"])
        self.assertIn("baseline", out["unavailable"]["turnover_diff"])
        self.assertIsNotNone(out["net_return_diff_pp"])               # unaffected metrics are still reported
        self.assertEqual(set(out["unavailable"]), {"exposure_mean_diff_pp", "turnover_diff"})

    def test_different_period_boundaries_are_rejected(self):
        for bad in (metrics(last_date="d9"), metrics(first_date="d0"), metrics(sessions=4)):
            with self.assertRaises(ex.ComparisonError):
                ex.compare_periods(bad, metrics())

    def test_no_float_values(self):
        out = ex.compare_periods(metrics(), metrics(end_equity=D(1))).values()
        self.assertFalse([v for v in out if isinstance(v, float)])

    def test_precision_context_does_not_change_the_result(self):
        c, b = metrics(net_return=D(1) / D(3)), metrics(net_return=D(1) / D(7))
        with localcontext() as ctx:
            ctx.prec = 6
            low = ex.compare_periods(c, b)
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(low, ex.compare_periods(c, b))


class CompareRunsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = go(scenarios={"zero": ZERO})

    def _pair(self):
        return runs_of(self.res, "momentum_top3_equal_sma200", "equal_weight_hold", "zero")

    def test_mismatched_cost_scenarios_are_rejected(self):
        c, b = self._pair()
        with self.assertRaises(ex.ComparisonError):
            ex.compare_runs(dict(c, cost_scenario="other"), b)

    def test_mismatched_bars_are_rejected(self):
        c, b = self._pair()
        with self.assertRaises(ex.ComparisonError):
            ex.compare_runs(dict(c, bars_sha256="0" * 64), b)

    def test_same_strategy_is_rejected(self):
        c, _ = self._pair()
        with self.assertRaises(ex.ComparisonError):
            ex.compare_runs(c, c)

    def test_entry_binds_both_runs_and_has_all_four_periods(self):
        c, b = self._pair()
        e = ex.compare_runs(c, b)
        self.assertEqual((e["candidate_id"], e["baseline_id"], e["cost_scenario"]),
                         ("momentum_top3_equal_sma200", "equal_weight_hold", "zero"))
        self.assertEqual((e["candidate_run_sha256"], e["baseline_run_sha256"]),
                         (c["run_sha256"], b["run_sha256"]))
        self.assertEqual(set(e["development"]), {"train", "validation"})
        self.assertEqual(set(e["report_only"]), {"holdout", "full_range"})
        self.assertEqual(len(e["comparison_sha256"]), 64)


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = go()

    def test_every_pair_every_scenario_in_sorted_order_with_all_periods(self):
        comps = self.res["comparisons"]
        keys = [(c["candidate_id"], c["baseline_id"], c["cost_scenario"]) for c in comps]
        self.assertEqual(keys, sorted((c, b, s) for c, b in PAIRS for s in SCENARIOS))
        self.assertEqual(self.res["comparisons_unavailable"], [])
        for c in comps:
            for part in (c["development"], c["report_only"]):
                for diff in part.values():
                    self.assertTrue(all(f in diff for f in FIELDS))

    def test_values_equal_run_differences_inside_the_same_scenario(self):
        with localcontext() as ctx:
            ctx.prec = 50
            self._values_equal_run_differences()

    def _values_equal_run_differences(self):
        for c in self.res["comparisons"]:
            cr, br = runs_of(self.res, c["candidate_id"], c["baseline_id"], c["cost_scenario"])
            for grp, name in (("development", "train"), ("development", "validation"),
                              ("report_only", "holdout"), ("report_only", "full_range")):
                cm, bm, d = cr[grp][name], br[grp][name], c[grp][name]
                self.assertEqual(d["net_return_diff_pp"], (cm["net_return"] - bm["net_return"]) * 100)
                self.assertEqual(d["end_equity_diff"], cm["end_equity"] - bm["end_equity"])
                self.assertEqual(d["fees_diff"], cm["fees_paid"] - bm["fees_paid"])
                self.assertEqual((d["candidate_start_equity"], d["baseline_start_equity"]),
                                 (cm["start_equity"], bm["start_equity"]))   # each run's own path-continuous start
                self.assertEqual((d["first_date"], d["last_date"]), (cm["first_date"], cm["last_date"]))
                self.assertEqual((cm["first_date"], cm["last_date"]), (bm["first_date"], bm["last_date"]))

    def test_nonzero_costs_are_not_compared_with_zero_costs(self):
        for c in self.res["comparisons"]:
            cr, br = runs_of(self.res, c["candidate_id"], c["baseline_id"], c["cost_scenario"])
            self.assertEqual(cr["cost_scenario"], br["cost_scenario"])
            self.assertEqual((c["candidate_run_sha256"], c["baseline_run_sha256"]),
                             (cr["run_sha256"], br["run_sha256"]))

    def test_comparisons_are_bound_into_the_experiment_identity(self):
        ident = self.res["identity"]
        self.assertEqual(ident["comparisons"], [[c["candidate_id"], c["baseline_id"], c["cost_scenario"],
                                                 c["comparison_sha256"]] for c in self.res["comparisons"]])
        tampered = copy.deepcopy(self.res["comparisons"][0])
        tampered["report_only"]["full_range"]["fees_diff"] += 1
        self.assertNotEqual(ps.log_hash(tampered), ps.log_hash(self.res["comparisons"][0]))

    def test_deterministic_and_independent_of_input_order(self):
        again = go(bars={s: dict(reversed(list(BARS[s].items()))) for s in reversed(sorted(BARS))},
                   scenarios=list(reversed(list(SCENARIOS.items()))), specs=list(reversed(ex.predeclared_specs())))
        self.assertEqual(again["comparisons"], self.res["comparisons"])
        self.assertEqual(again["experiment_sha256"], self.res["experiment_sha256"])

    def test_missing_baseline_is_reported_as_unavailable_not_invented(self):
        specs = [s for s in ex.predeclared_specs() if s.id != "equal_weight_hold"]
        r = go(scenarios={"zero": ZERO}, specs=specs)
        pairs = {(c["candidate_id"], c["baseline_id"]) for c in r["comparisons"]}
        self.assertEqual(pairs, {("momentum_top3_equal_sma200", "momentum_top3_equal_nofilter")})
        missing = {(u["candidate_id"], u["baseline_id"]): u["reason"] for u in r["comparisons_unavailable"]}
        self.assertEqual(set(missing), {(c, b) for c, b in PAIRS if b == "equal_weight_hold"})
        self.assertTrue(all("equal_weight_hold" in v and "not in this experiment" in v for v in missing.values()))
        self.assertEqual(go(scenarios={"zero": ZERO}, specs=specs)["comparisons_unavailable"],
                         r["comparisons_unavailable"])

    def test_pair_with_absent_candidate_is_simply_not_reported(self):
        specs = [s for s in ex.predeclared_specs() if s.id == "equal_weight_hold"]
        r = go(scenarios={"zero": ZERO}, specs=specs)
        self.assertEqual((r["comparisons"], r["comparisons_unavailable"]), ([], []))

    def test_no_ranking_winner_or_selection_in_output_or_api(self):
        text = repr(self.res["comparisons"]).lower()
        for word in ("winner", "rank", "best", "better", "outperform", "edge", "profit"):
            self.assertNotIn(word, text)
        names = [n for n, _ in inspect.getmembers(ex) if not n.startswith("_")]
        self.assertEqual([n for n in names if any(b in n.lower() for b in ("select", "rank", "tune", "best",
                                                                           "winner", "choose", "optimi"))], [])

    def test_benchmark_relative_label_points_at_the_paired_comparisons(self):
        self.assertIn("comparisons", self.res["unavailable_metrics"]["benchmark_relative"])


class HoldoutIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sc = {"zero": ZERO, "synthetic_nonzero": NONZERO}
        cls.res = go(scenarios=cls.sc, partition_fractions=FR)
        cls.val_end = cls.res["partitions"]["validation"]["last"]
        cls.chg = go(bars=shifted_holdout(BARS, cls.val_end, D("1.7")), scenarios=cls.sc, partition_fractions=FR)

    def test_development_comparisons_are_unchanged_by_holdout_bars(self):
        self.assertEqual(len(self.res["comparisons"]), 8)
        for a, b in zip(self.res["comparisons"], self.chg["comparisons"]):
            self.assertEqual(a["development"], b["development"])
        self.assertEqual(ex.development_view(self.res)["comparisons"], ex.development_view(self.chg)["comparisons"])

    def test_holdout_comparisons_and_identity_change(self):
        changed = [a["report_only"]["holdout"] != b["report_only"]["holdout"]
                   for a, b in zip(self.res["comparisons"], self.chg["comparisons"])]
        self.assertTrue(any(changed))
        self.assertNotEqual(self.res["experiment_sha256"], self.chg["experiment_sha256"])
        self.assertNotEqual(self.res["identity"]["comparisons"], self.chg["identity"]["comparisons"])

    def test_development_view_has_development_comparisons_only(self):
        view = ex.development_view(self.res)
        self.assertEqual(len(view["comparisons"]), 8)
        for c in view["comparisons"]:
            self.assertEqual(set(c), {"candidate_id", "baseline_id", "cost_scenario", "development"})
            self.assertEqual(set(c["development"]), {"train", "validation"})
        text = repr(view).lower()
        for word in ("holdout", "full_range", "report_only", "comparison_sha256"):
            self.assertNotIn(word, text)

    def test_strategy_factories_never_receive_comparison_data(self):
        seen = []
        specs = [ex.StrategySpec(s.id, s.version, s.params,
                                 (lambda f: (lambda syms: (seen.append(syms), f(syms))[1]))(s.factory))
                 for s in ex.predeclared_specs()]
        go(scenarios={"zero": ZERO}, specs=specs)
        self.assertTrue(seen and all(isinstance(x, list) and all(isinstance(s, str) for s in x) for x in seen))
        self.assertEqual(set(inspect.signature(ex.run_experiment).parameters),
                         {"bars", "initial_cash", "cost_scenarios", "specs", "start", "end", "partition_fractions"})


if __name__ == "__main__":
    unittest.main()
