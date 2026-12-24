"""Issue #36 benchmark step 1: the four predeclared strategies. Synthetic fixtures; mechanics only, no edge claim."""
import os
import sys
import unittest
from datetime import date
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import momentum_trend as mt, paper_sim as ps  # noqa: E402
from research import experiment as ex  # noqa: E402
from research.test_momentum_trend import weekdays, path, hist, first_sessions  # noqa: E402

N = 520
DATES = weekdays(date(2020, 1, 1), N)
M = next(DATES.index(d) for d in first_sessions(DATES) if DATES.index(d) >= 260)  # a rebalance with >= 253 closes
R = DATES[M]
QUANT = D("0.33333333")


def rise_then_drop(m, n=N, up="0.004", down="0.05"):
    """Strong 12-1 momentum, but the last 21 sessions before index m collapse below the 200-session SMA."""
    out, c = [], D(100)
    for k in range(n):
        if k > m - 21 and k <= m:
            c *= 1 - D(down)
        elif k <= m - 21:
            c *= 1 + D(up)
        out.append(c)
    return out


PATHS = {"A": path("0.003", "0.004", n=N), "B": path("0.002", "0.004", n=N), "C": path("0.001", "0.004", n=N),
         "D": path("-0.002", "0.004", n=N), "DROP": rise_then_drop(M)}
UNIVERSE = sorted(PATHS)


def decide(strat, upto=R, paths=PATHS):
    return strat(upto, hist(paths, upto, DATES))


def spec(spec_id):
    return next(s for s in ex.predeclared_specs() if s.id == spec_id)


class SpecTests(unittest.TestCase):
    def test_four_predeclared_specs_in_fixed_order(self):
        ids = [s.id for s in ex.predeclared_specs()]
        self.assertEqual(ids, ["equal_weight_hold", "momentum_top3_equal_nofilter", "momentum_top3_equal_sma200",
                               mt.STRATEGY_ID])
        for s in ex.predeclared_specs():
            self.assertTrue(s.version and s.version != "")
        versions = [s.version for s in ex.predeclared_specs()]
        self.assertEqual(len(set(versions)), 4)

    def test_candidate_spec_is_the_frozen_v1_1_unmodified(self):
        s = spec(mt.STRATEGY_ID)
        self.assertEqual(s.version, "momentum_trend_v1.1")
        self.assertEqual(s.params, dict(mt.PARAMS))
        self.assertIsInstance(s.factory(UNIVERSE), mt.MomentumTrendV1)
        self.assertEqual(dict(mt.PARAMS), {
            "lookback_sessions": 252, "skip_sessions": 21, "sma_sessions": 200, "vol_sessions": 20,
            "max_positions": 3, "per_asset_cap": D("0.40"), "weight_quantum": D("1E-8")})

    def test_new_benchmarks_have_own_ids_and_documented_params(self):
        for sid in ("momentum_top3_equal_nofilter", "momentum_top3_equal_sma200"):
            s = spec(sid)
            self.assertTrue(s.version.endswith("_v1"))
            self.assertEqual(s.params["sizing"], "equal_weight_1_over_max_positions_cash_remainder")
            self.assertEqual(s.params["max_positions"], mt.PARAMS["max_positions"])
        self.assertFalse(spec("momentum_top3_equal_nofilter").params["sma_filter"])
        self.assertTrue(spec("momentum_top3_equal_sma200").params["sma_filter"])

    def test_factories_return_fresh_instances(self):
        for s in ex.predeclared_specs():
            self.assertIsNot(s.factory(UNIVERSE), s.factory(UNIVERSE))


class BenchmarkMomentumTests(unittest.TestCase):
    def test_nofilter_takes_top3_by_momentum_including_a_below_trend_symbol(self):
        w = decide(spec("momentum_top3_equal_nofilter").factory(UNIVERSE))
        self.assertEqual(sorted(w), ["A", "B", "DROP"])
        self.assertTrue(all(v == QUANT for v in w.values()))
        self.assertLessEqual(sum(w.values()), 1)

    def test_sma_ablation_excludes_the_below_trend_symbol(self):
        strat = spec("momentum_top3_equal_sma200").factory(UNIVERSE)
        w = decide(strat)
        self.assertEqual(sorted(w), ["A", "B", "C"])
        self.assertTrue(all(v == QUANT for v in w.values()))
        drop = next(r for r in strat.diagnostics if r.get("symbol") == "DROP")
        self.assertEqual(drop["reason"], "below_trend")
        self.assertFalse(drop["selected"])

    def test_candidate_uses_inverse_vol_sizing_not_equal_weight(self):
        w = decide(spec(mt.STRATEGY_ID).factory(UNIVERSE))
        self.assertEqual(sorted(w), ["A", "B", "C"])
        self.assertTrue(all(v <= D("0.40") for v in w.values()))
        self.assertGreater(len(set(w.values())), 1)  # inverse-vol: unequal weights on this fixture

    def test_fewer_than_three_qualifiers_leave_cash_not_redistributed(self):
        paths = {"A": PATHS["A"], "B": PATHS["B"], "D": PATHS["D"]}
        for sid in ("momentum_top3_equal_nofilter", "momentum_top3_equal_sma200"):
            w = decide(spec(sid).factory(sorted(paths)), paths=paths)
            self.assertEqual(sorted(w), ["A", "B"])
            self.assertEqual(sum(w.values()), 2 * QUANT)

    def test_non_positive_momentum_is_never_selected_even_without_sma_filter(self):
        paths = {"D": PATHS["D"], "A": PATHS["A"]}
        strat = spec("momentum_top3_equal_nofilter").factory(sorted(paths))
        w = decide(strat, paths=paths)
        self.assertEqual(sorted(w), ["A"])
        d = next(r for r in strat.diagnostics if r.get("symbol") == "D")
        self.assertEqual(d["reason"], "momentum_not_positive")

    def test_short_history_gives_all_cash(self):
        early = DATES[200]
        for sid in ("momentum_top3_equal_nofilter", "momentum_top3_equal_sma200"):
            strat = spec(sid).factory(UNIVERSE)
            first = next(d for d in first_sessions(DATES) if d >= early)
            self.assertEqual(strat(first, hist(PATHS, first, DATES)), {})

    def test_non_rebalance_day_returns_none_and_logs_no_order(self):
        strat = spec("momentum_top3_equal_sma200").factory(UNIVERSE)
        nxt = DATES[M + 1]
        self.assertIsNone(strat(nxt, hist(PATHS, nxt, DATES)))
        self.assertEqual(strat.diagnostics[-1]["action"], "NO_ORDER")

    def test_stale_or_gapped_symbols_are_excluded_via_shared_data_quality(self):
        paths = dict(PATHS)
        h = hist(paths, R, DATES)
        h["A"] = [x for x in h["A"] if x[0] != DATES[M - 100]]  # one missing session inside the window
        strat = spec("momentum_top3_equal_nofilter").factory(UNIVERSE)
        w = strat(R, h)
        self.assertNotIn("A", w)
        a = next(r for r in strat.diagnostics if r.get("symbol") == "A")
        self.assertEqual(a["reason"], "gapped_history")

    def test_diagnostics_digest_is_deterministic_and_version_bound(self):
        a, b = (spec("momentum_top3_equal_sma200").factory(UNIVERSE) for _ in range(2))
        decide(a), decide(b)
        self.assertEqual(a.diagnostics_sha256(), b.diagnostics_sha256())
        c = spec("momentum_top3_equal_nofilter").factory(UNIVERSE)
        decide(c)
        self.assertNotEqual(a.diagnostics_sha256(), c.diagnostics_sha256())

    def test_equal_weight_hold_is_the_existing_baseline(self):
        strat = spec("equal_weight_hold").factory(UNIVERSE)
        self.assertEqual(strat("2020-01-02", {}), {s: D(1) / 5 for s in UNIVERSE})
        self.assertIsNone(strat("2020-01-03", {}))

    def test_weights_are_valid_for_the_simulator(self):
        for sid in ("momentum_top3_equal_nofilter", "momentum_top3_equal_sma200"):
            w = decide(spec(sid).factory(UNIVERSE))
            self.assertTrue(all(isinstance(v, D) and v >= 0 for v in w.values()))
            self.assertLessEqual(sum(w.values()), 1)
            self.assertTrue(set(w) <= set(UNIVERSE))


if __name__ == "__main__":
    unittest.main()
