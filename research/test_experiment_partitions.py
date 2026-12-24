"""Issue #36 benchmark step 3: chronological partitions, holdout safeguards and point-in-time enforcement.

Synthetic fixtures validate mechanics only. Nothing here is evidence of an edge.
"""
import inspect
import os
import sys
import unittest
from decimal import Decimal as D, localcontext
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import experiment as ex, paper_sim as ps  # noqa: E402
from research.test_experiment_harness import BARS, DATES, ZERO, NONZERO, go  # noqa: E402

FR = ("0.6", "0.2", "0.2")          # 228 / 76 / 76 sessions of the 380-session fixture
ONE = {"zero": ZERO}


def shifted_holdout(bars, after, factor):
    """Same bars, but every price dated after `after` is multiplied by `factor`."""
    out = {}
    for s, series in bars.items():
        out[s] = {d: (b if d <= after else ps.Bar(b.open * factor, b.close * factor, b.dividend, b.split))
                  for d, b in series.items()}
    return out


class PartitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = go(scenarios=ONE, partition_fractions=FR)

    def test_pure_split_is_contiguous_ordered_and_unshuffled(self):
        parts = ex.partition_dates(DATES, FR)
        self.assertEqual([len(p) for p in parts.values()], [228, 76, 76])
        self.assertEqual(list(parts), ["train", "validation", "holdout"])
        self.assertEqual([d for p in parts.values() for d in p], DATES)
        self.assertEqual(ex.partition_dates(list(reversed(DATES)), FR), parts)   # input order is irrelevant

    def test_default_fractions_are_half_quarter_quarter(self):
        parts = ex.partition_dates(DATES)
        self.assertEqual([len(p) for p in parts.values()], [190, 95, 95])

    def test_invalid_fractions_are_rejected(self):
        for bad in (("0.5", "0.5"), ("0.5", "0.3", "0.3"), ("1", "0", "0"), ("-0.1", "0.6", "0.5"),
                    ("0.5", "0.25", "0.25", "0")):
            with self.assertRaises(ValueError, msg=str(bad)):
                ex.partition_dates(DATES, bad)
        with self.assertRaises(ValueError):
            ex.partition_dates(DATES[:2], FR)                                    # an empty partition

    def test_result_reports_the_partitions_and_binds_them_to_the_identity(self):
        p = self.res["partitions"]
        self.assertEqual([p[k]["sessions"] for k in ("train", "validation", "holdout")], [228, 76, 76])
        self.assertEqual(p["train"]["first"], DATES[0])
        self.assertEqual(p["holdout"]["last"], DATES[-1])
        self.assertLess(p["train"]["last"], p["validation"]["first"])
        self.assertLess(p["validation"]["last"], p["holdout"]["first"])
        self.assertEqual(self.res["identity"]["partitions"]["fractions"], ["0.6", "0.2", "0.2"])
        other = go(scenarios=ONE, partition_fractions=("0.5", "0.25", "0.25"))
        self.assertNotEqual(other["experiment_sha256"], self.res["experiment_sha256"])
        same = go(scenarios=ONE, partition_fractions=(D("0.60"), D("0.2"), D("0.20")))
        self.assertEqual(same["experiment_sha256"], self.res["experiment_sha256"])

    def test_period_returns_chain_to_the_full_range_return(self):
        for run in self.res["runs"]:
            dev, rep = run["development"], run["report_only"]
            with localcontext() as ctx:
                ctx.prec = 50
                chain = (1 + dev["train"]["net_return"]) * (1 + dev["validation"]["net_return"]) \
                    * (1 + rep["holdout"]["net_return"])
                self.assertLess(abs(chain - (1 + rep["full_range"]["net_return"])), D("1E-30"))
            self.assertEqual(dev["validation"]["start_equity"], dev["train"]["end_equity"])
            self.assertEqual(rep["holdout"]["start_equity"], dev["validation"]["end_equity"])
            self.assertEqual(sum(m["fills"] for m in (dev["train"], dev["validation"], rep["holdout"])),
                             rep["full_range"]["fills"])

    def test_requested_range_defines_the_partitions(self):
        r = go(scenarios=ONE, partition_fractions=FR, start=DATES[100], end=DATES[299])
        self.assertEqual(r["partitions"]["train"]["first"], DATES[100])
        self.assertEqual(r["partitions"]["holdout"]["last"], DATES[299])
        self.assertEqual(sum(p["sessions"] for p in r["partitions"].values()), 200)


class HoldoutSafeguardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = go(scenarios=ONE, partition_fractions=FR)
        cls.val_end = cls.res["partitions"]["validation"]["last"]

    def test_development_view_contains_no_holdout_or_full_range_data(self):
        view = ex.development_view(self.res)
        text = repr(view).lower()
        self.assertNotIn("holdout", text)
        self.assertNotIn("full_range", text)
        self.assertNotIn("report_only", text)
        self.assertEqual(set(view["partitions"]), {"train", "validation"})
        for run in view["runs"]:
            self.assertEqual(set(run["development"]), {"train", "validation"})

    def test_development_metrics_do_not_depend_on_holdout_bars(self):
        changed = go(bars=shifted_holdout(BARS, self.val_end, D("1.7")), scenarios=ONE, partition_fractions=FR)
        self.assertNotEqual(changed["experiment_sha256"], self.res["experiment_sha256"])
        for a, b in zip(self.res["runs"], changed["runs"]):
            self.assertEqual(a["development"], b["development"], a["strategy_id"])
            self.assertEqual(ex.development_view(self.res)["runs"][0]["development"],
                             ex.development_view(changed)["runs"][0]["development"])
        holdout_changed = [a["report_only"]["holdout"] != b["report_only"]["holdout"]
                           for a, b in zip(self.res["runs"], changed["runs"])]
        self.assertTrue(any(holdout_changed))

    def test_runs_are_never_ordered_or_filtered_by_performance(self):
        keys = [(r["strategy_id"], r["cost_scenario"]) for r in self.res["runs"]]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 4)                                # nothing dropped or "selected"

    def test_there_is_no_selection_ranking_or_tuning_api(self):
        banned = ("select", "rank", "tune", "optimi", "best", "search", "fit", "grid", "choose", "winner")
        names = [n for n, _ in inspect.getmembers(ex) if not n.startswith("_")]
        self.assertEqual([n for n in names if any(b in n.lower() for b in banned)], [])
        params = set(inspect.signature(ex.run_experiment).parameters)
        self.assertEqual(params, {"bars", "initial_cash", "cost_scenarios", "specs", "start", "end",
                                  "partition_fractions"})
        for p in inspect.signature(ex.run_experiment).parameters.values():
            self.assertNotIn("callback", p.name)

    def test_specs_are_fixed_inputs_not_fed_by_results(self):
        # Two runs with different holdout data use identical specs: nothing in the harness re-parameterises them.
        changed = go(bars=shifted_holdout(BARS, self.val_end, D("0.5")), scenarios=ONE, partition_fractions=FR)
        self.assertEqual(changed["identity"]["strategies"], self.res["identity"]["strategies"])

    def test_automatic_truncation_check_runs_at_the_validation_end(self):
        calls = []
        real = ex.check_point_in_time

        def spy(spec, bars, initial_cash, probe_date, *a, **k):
            calls.append((spec.id, probe_date))
            return real(spec, bars, initial_cash, probe_date, *a, **k)
        with mock.patch.object(ex, "check_point_in_time", spy):
            go(scenarios=ONE, partition_fractions=FR)
        self.assertEqual(sorted(c[0] for c in calls), sorted(s.id for s in ex.predeclared_specs()))
        self.assertEqual({c[1] for c in calls}, {self.val_end})


class PointInTimeTests(unittest.TestCase):
    @staticmethod
    def _rebalance_date():
        return next(d for i, d in enumerate(DATES) if i >= 300 and d[:7] != DATES[i - 1][:7])

    @staticmethod
    def _value_leak():
        """History keeps legal dates but the last close is replaced by the NEXT session's close (a value leak)."""
        real = ps._HistoryBuilder.at

        def leaky(self, t):
            out = real(self, t)
            later = sorted({d for sv in self.bars.values() for d in sv if d > t})[:1]   # only what the run contains
            if later:
                for s, series in out.items():
                    if series and later[0] in self.bars[s]:
                        series[-1] = (series[-1][0], self.bars[s][later[0]].close)
            return out
        return mock.patch.object(ps._HistoryBuilder, "at", leaky)

    def test_a_value_leak_through_history_is_detected_by_truncation_at_a_rebalance_date(self):
        cand = next(s for s in ex.predeclared_specs() if s.id == "momentum_trend_v1")
        probe = self._rebalance_date()
        ex.check_point_in_time(cand, BARS, 100000, probe)                 # clean: passes
        with self._value_leak():
            with self.assertRaises(ex.LookAheadError):
                ex.check_point_in_time(cand, BARS, 100000, probe)

    def test_history_seen_by_a_strategy_never_exceeds_the_decision_date(self):
        seen = []

        def factory(symbols):
            def strat(date, history):
                seen.append((date, max(d for series in history.values() for d, _ in series)))
                return None
            return strat
        go(scenarios=ONE, partition_fractions=FR, specs=[ex.StrategySpec("probe", "probe_v1", {}, factory)])
        self.assertTrue(seen)
        self.assertTrue(all(last <= date for date, last in seen))
        self.assertTrue(any(last == date for date, last in seen))

    def test_predeclared_specs_pass_the_truncation_check_directly(self):
        for spec in ex.predeclared_specs():
            ex.check_point_in_time(spec, BARS, 100000, DATES[300])

    def test_history_containing_a_future_date_is_rejected_by_the_guard(self):
        guard = ex._PointInTime(ex.predeclared_specs()[0].factory(["A"]), "x")
        with self.assertRaises(ex.LookAheadError):
            guard(DATES[10], {"A": [(DATES[9], D(1)), (DATES[11], D(1))]})

    def test_unordered_or_duplicate_history_dates_are_rejected_by_the_guard(self):
        guard = ex._PointInTime(ex.predeclared_specs()[0].factory(["A"]), "x")
        for series in ([(DATES[3], D(1)), (DATES[2], D(1))], [(DATES[2], D(1)), (DATES[2], D(1))]):
            with self.assertRaises(ex.LookAheadError):
                guard(DATES[10], {"A": series})

    def test_a_leaking_simulator_history_fails_the_experiment(self):
        real = ps._HistoryBuilder.at

        def leaky(self, t):
            out = real(self, t)
            later = [d for d in DATES if d > t][:1]
            if later and "A" in out:
                out["A"] = out["A"] + [(later[0], BARS["A"][later[0]].close)]
            return out
        with mock.patch.object(ps._HistoryBuilder, "at", leaky):
            with self.assertRaises(ex.LookAheadError):
                go(scenarios=ONE, partition_fractions=FR)

    def test_a_strategy_that_mutates_the_shared_bars_is_rejected(self):
        bars = {s: dict(v) for s, v in BARS.items()}

        def factory(symbols):
            def strat(date, history):
                bars["D"][DATES[0]] = ps.Bar(D(1), D(1))   # tamper with input bars mid-run
                return None
            return strat
        with self.assertRaises(ex.FairnessError):
            ex.run_experiment(bars, 100000, ONE, specs=[ex.StrategySpec("tamper", "t_v1", {}, factory)])

    def test_every_predeclared_strategy_ignores_data_after_the_decision_date(self):
        cut = DATES[300]
        truncated = {s: {d: b for d, b in v.items() if d <= cut} for s, v in BARS.items()}
        for spec in ex.predeclared_specs():
            full = ps.run(BARS, spec.factory(sorted(BARS)), 100000, NONZERO)["decisions"]
            part = ps.run(truncated, spec.factory(sorted(BARS)), 100000, NONZERO)["decisions"]
            self.assertEqual([(d["date"], d["weights"]) for d in full if d["date"] <= cut],
                             [(d["date"], d["weights"]) for d in part], spec.id)


if __name__ == "__main__":
    unittest.main()
