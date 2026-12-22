#!/usr/bin/env python3
"""Offline adversarial tests for the Stage 1 chronological fold runner. Synthetic fixtures only.

Bundles come from the real collector code with injected fixture responses and are read back with the
real verified loader; nothing here touches the network. Strategies are test fixtures that exercise
mechanics. They are not trading signals, and no result here says anything about profitability.
"""
import json
import os
import sys
import unittest
from decimal import Decimal as D
from fractions import Fraction as F

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import engine as eng  # noqa: E402
from backtest import folds  # noqa: E402
from backtest.engine import RunConfig, run_backtest  # noqa: E402
from backtest.folds import FoldPlanError, canonical_json, render_fold_report, run_folds, validate_fold_plan  # noqa: E402
from test_backtest_engine import ALWAYS, BARS_GE_1, doc, load, close_is, local_closure  # noqa: E402
from test_research_dataset import HOUR, START  # noqa: E402

NO_RESULT, EXPLORATORY, REJECTED = eng.VERDICT_NO_RESULT, eng.VERDICT_EXPLORATORY, eng.VERDICT_REJECTED


def at(k):
    return START + k * HOUR


def base(fee="10", slip="100", equity="10000", start=1, end=2):
    return RunConfig(D(equity), D(fee), D(slip), at(start), at(end))


def flat_rows(n):
    return [(100, 101, 99, 100)] * n


def trend_rows(up, down):
    """`up` rising bars then `down` falling bars, one price unit per bar; open == close, so fills are exact."""
    rows, p = [], 100
    for _ in range(up):
        rows.append((p, p + 1, p - 1, p))
        p += 1
    for _ in range(down):
        rows.append((p, p + 1, p - 1, p))
        p -= 1
    return rows


SPEC = doc(entry_long=ALWAYS, exit=BARS_GE_1)


def summary(result):
    return (result.trades, result.metrics, result.equity_curve, result.counters, result.verdict)


class PlanValidationTest(unittest.TestCase):
    def bad(self, plan, dataset=None):
        with self.assertRaises(FoldPlanError, msg=repr(plan)):
            validate_fold_plan(plan, dataset)

    def test_structural_rejections(self):
        for plan in (None, (), [], "ab", 5, {1: 2}, [None], [(1,)], [(1, 2, 3)], [("a", "b")], [(1.0, 2)], [(True, 2)],
                     [(1, 2.5)], [(0, 1), None], [(-1, 5)], [(5, 5)], [(6, 5)], [(1, eng.MAX_MS + 1)]):
            self.bad(plan)

    def test_unsorted_overlapping_and_gapped_are_never_repaired(self):
        self.bad([(10, 20), (0, 10)])  # unsorted
        self.bad([(0, 10), (9, 20)])  # overlap by one
        self.bad([(0, 10), (0, 10)])  # duplicate
        self.bad([(0, 10), (11, 20)])  # gap of one
        self.bad([(0, 10), (10, 20), (21, 30)])  # gap later in the plan

    def test_adjacent_half_open_segments_are_accepted_and_returned_unchanged(self):
        self.assertEqual(validate_fold_plan([(5, 10), (10, 20), (20, 21)]), ((5, 10), (10, 20), (20, 21)))
        self.assertEqual(validate_fold_plan(([5, 6],)), ((5, 6),))

    def test_range_is_checked_against_the_dataset_decision_times(self):
        ds = load(flat_rows(10))  # D_0 = at(1), D_last = at(10)
        self.assertEqual(validate_fold_plan([(at(1), at(10))], ds), ((at(1), at(10)),))
        self.bad([(at(1) - 1, at(5))], ds)
        self.bad([(at(1), at(10) + 1)], ds)
        self.bad([(at(0), at(5))], ds)
        self.bad([(at(2), at(5)), (at(5), at(11))], ds)

    def test_run_folds_raises_before_running_anything(self):
        ds = load(flat_rows(10))
        with self.assertRaises(FoldPlanError):
            run_folds(SPEC, ds, base(), [(at(1), at(5)), (at(6), at(9))])


class SegmentRunTest(unittest.TestCase):
    N = 80

    @classmethod
    def setUpClass(cls):
        cls.ds = load(flat_rows(cls.N))
        cls.full = run_backtest(SPEC, cls.ds, base(end=cls.N))

    def test_half_open_partition_of_decisions(self):
        agg = run_folds(SPEC, self.ds, base(), [(at(1), at(40)), (at(40), at(80))])
        self.assertEqual([s.decisions for s in agg.segments], [39, 40])
        self.assertEqual(sum(s.decisions for s in agg.segments), self.full.decisions)
        shifted = run_folds(SPEC, self.ds, base(), [(at(1), at(41)), (at(41), at(80))])
        self.assertEqual([s.decisions for s in shifted.segments], [40, 39])  # a one-hour move shifts exactly one decision

    def test_each_segment_differs_from_the_base_only_in_the_scoring_interval(self):
        cfg = base(fee="7", slip="3", equity="5000")
        agg = run_folds(SPEC, self.ds, cfg, [(at(1), at(40)), (at(40), at(80))])
        for s in agg.segments:
            pairs = dict(s.result.config)
            self.assertEqual((pairs["initial_equity"], pairs["taker_fee_bps"], pairs["slippage_bps"]), ("5000", "7", "3"))
            self.assertEqual((pairs["score_start_ms"], pairs["score_end_ms"]), (str(s.start_ms), str(s.end_ms)))
            self.assertEqual(s.result.strategy_sha256, self.full.strategy_sha256)
            self.assertEqual(s.result.manifest_sha256, self.full.manifest_sha256)

    def test_segment_equals_a_direct_engine_run_of_the_same_interval(self):
        agg = run_folds(SPEC, self.ds, base(), [(at(1), at(40)), (at(40), at(80))])
        for s in agg.segments:
            direct = run_backtest(SPEC, self.ds, RunConfig(D(10000), D(10), D(100), s.start_ms, s.end_ms))
            self.assertEqual(summary(s.result), summary(direct))

    def test_truncation_invariance_for_an_earlier_segment(self):
        rows = trend_rows(40, 40)
        plan_first = [(at(1), at(40))]
        full = run_folds(SPEC, load(rows), base(fee="0", slip="0"), plan_first)
        truncated = run_folds(SPEC, load(rows[:40]), base(fee="0", slip="0"), plan_first)  # bar 39 is the last needed bar
        self.assertEqual(summary(full.segments[0].result), summary(truncated.segments[0].result))
        changed = rows[:40] + [(500, 900, 1, 3)] * 40  # a wildly different future
        other = run_folds(SPEC, load(changed), base(fee="0", slip="0"), plan_first)
        self.assertEqual(summary(full.segments[0].result), summary(other.segments[0].result))
        self.assertTrue(full.segments[0].completed_trades > 0)

    def test_first_segment_inside_a_two_segment_plan_ignores_the_later_segment(self):
        rows = trend_rows(40, 40)
        two = run_folds(SPEC, load(rows), base(fee="0", slip="0"), [(at(1), at(40)), (at(40), at(80))])
        one = run_folds(SPEC, load(rows[:40]), base(fee="0", slip="0"), [(at(1), at(40))])
        self.assertEqual(summary(two.segments[0].result), summary(one.segments[0].result))

    def test_no_position_carries_and_open_positions_are_disclosed_not_counted(self):
        agg = run_folds(SPEC, self.ds, base(), [(at(1), at(40)), (at(40), at(80))])
        first, second = agg.segments
        self.assertTrue(first.open_position_at_end)
        self.assertEqual(dict(first.open_position)["side"], "long")
        self.assertIn("not a completed trade", dict(first.open_position)["status"])
        self.assertIsNotNone(first.unrealised_mtm_pnl)
        self.assertEqual(first.completed_trades, len(first.result.trades))  # the unfinished trade is not counted
        self.assertEqual(agg.segments_with_open_position, sum(1 for s in agg.segments if s.open_position_at_end))
        # the second segment starts flat: its first trade is decided inside its own interval
        self.assertGreaterEqual(second.result.trades[0].decision_index, 39)
        self.assertEqual(second.result.trades[0].entry_bar_index, second.result.trades[0].decision_index + 1)
        # no trade is created or merged across the boundary: totals are the sum of the parts
        self.assertEqual(agg.pooled_completed_trades, first.completed_trades + second.completed_trades)
        self.assertLess(agg.pooled_completed_trades, self.full.metric("completed_trades") + 1)
        self.assertIn("mark-to-market", render_fold_report(agg))

    def test_zero_trade_segment_is_safe(self):
        spec = doc(entry_long=close_is(12345))
        agg = run_folds(spec, self.ds, base(), [(at(1), at(40)), (at(40), at(80))])
        for s in agg.segments:
            self.assertEqual((s.simulated, s.completed_trades, s.wins, s.realised_net_pnl), (True, 0, 0, D(0)))
            self.assertTrue(s.weak)
            self.assertFalse(s.open_position_at_end)
        self.assertEqual((agg.verdict, agg.pooled_completed_trades), (NO_RESULT, 0))
        self.assertIn("0 pooled completed trades", " ".join(agg.reasons))
        self.assertIn("Pooled verdict", render_fold_report(agg))
        json.loads(canonical_json(agg))


class AggregationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = trend_rows(80, 80)  # profitable then losing, fee 0 and slippage 0
        cls.ds = load(rows)
        cls.cfg = base(fee="0", slip="0")
        cls.plan = [(at(1), at(80)), (at(80), at(160))]
        cls.agg = run_folds(SPEC, cls.ds, cls.cfg, cls.plan)

    def test_profitable_segment_cannot_hide_a_losing_segment(self):
        good, bad = self.agg.segments
        self.assertGreater(good.realised_net_pnl, 0)
        self.assertGreaterEqual(good.completed_trades, 30)
        self.assertFalse(good.weak)
        self.assertLess(bad.realised_net_pnl, 0)
        self.assertTrue(bad.weak)
        self.assertEqual(self.agg.segments_weak, 1)
        self.assertEqual(len(self.agg.segments), 2)  # the breakdown is always present
        text = render_fold_report(self.agg)
        self.assertLess(text.index("Segment 1"), text.index("Pooled verdict"))
        self.assertIn("WEAK True", text)
        self.assertEqual(self.agg.verdict, EXPLORATORY)  # pooled count passes, the weak flag still survives
        self.assertTrue(json.loads(canonical_json(self.agg))["segments"][1]["weak"])

    def test_weakness_rules_trades_below_30_or_pnl_at_or_below_zero(self):
        flat = run_folds(SPEC, load(flat_rows(80)), base(fee="0", slip="0", end=80), [(at(1), at(80))])
        self.assertEqual(flat.segments[0].realised_net_pnl, D(0))  # exactly zero PnL is weak
        self.assertTrue(flat.segments[0].weak)
        small = run_folds(SPEC, load(trend_rows(30, 0)), base(fee="0", slip="0"), [(at(1), at(30))])
        self.assertGreater(small.segments[0].realised_net_pnl, 0)
        self.assertLess(small.segments[0].completed_trades, 30)
        self.assertTrue(small.segments[0].weak)
        self.assertIn("fewer than 30", " ".join(small.segments[0].weak_reasons))

    def test_totals_reconcile_exactly(self):
        agg = self.agg
        self.assertEqual(agg.pooled_completed_trades, sum(s.completed_trades for s in agg.segments))
        self.assertEqual(F(str(agg.pooled_realised_net_pnl)), sum(F(str(s.realised_net_pnl)) for s in agg.segments))
        counts = dict(agg.verdict_counts)
        for verdict in (NO_RESULT, EXPLORATORY, REJECTED):
            self.assertEqual(counts[verdict], sum(1 for s in agg.segments if s.verdict == verdict))
        self.assertEqual(sum(n for _, n in agg.verdict_counts), agg.segments_total)
        self.assertEqual(agg.segments_total, agg.segments_simulated)

    def test_hundred_trade_indicator_is_a_count_with_explicit_wording(self):
        self.assertFalse(self.agg.reaches_100_pooled_trades)
        big = run_folds(SPEC, load(trend_rows(200, 200)), base(fee="0", slip="0"), [(at(1), at(200)), (at(200), at(400))])
        self.assertGreaterEqual(big.pooled_completed_trades, 100)
        self.assertTrue(big.reaches_100_pooled_trades)
        self.assertEqual(big.verdict, EXPLORATORY)  # never PASS
        text = render_fold_report(big)
        self.assertIn("not out-of-sample evidence", text)
        self.assertIn("does not show an edge", text)
        self.assertNotIn("PASS", big.verdict)
        self.assertTrue(text.endswith(eng.REPORT_FOOTER))

    def test_verdicts_are_only_the_existing_enum(self):
        allowed = {NO_RESULT, EXPLORATORY, REJECTED}
        for agg in (self.agg, run_folds(SPEC, load(flat_rows(80)), base(), [(at(1), at(80))])):
            self.assertIn(agg.verdict, allowed)
            self.assertTrue({s.verdict for s in agg.segments} <= allowed)


class FailClosedTest(unittest.TestCase):
    ds = None

    @classmethod
    def setUpClass(cls):
        cls.ds = load(flat_rows(80))

    def test_missing_or_invalid_base_config_is_no_result_never_zero(self):
        for config in (None, "x"):
            agg = run_folds(SPEC, self.ds, config, [(at(1), at(80))])
            self.assertEqual((agg.verdict, agg.segments, agg.pooled_realised_net_pnl), (NO_RESULT, (), None))
        bad = RunConfig(None, D(10), D(100), at(1), at(2))
        agg = run_folds(SPEC, self.ds, bad, [(at(1), at(40)), (at(40), at(80))])
        self.assertEqual(agg.verdict, NO_RESULT)
        for s in agg.segments:
            self.assertEqual((s.simulated, s.realised_net_pnl, s.max_drawdown_abs, s.verdict), (False, None, None, NO_RESULT))
            self.assertTrue(s.weak)
        self.assertIsNone(agg.pooled_realised_net_pnl)  # nothing was coerced to zero
        negative = base(fee="-1")
        self.assertEqual(run_folds(SPEC, self.ds, negative, [(at(1), at(80))]).verdict, NO_RESULT)

    def test_invalid_dataset_or_strategy_is_not_coerced(self):
        agg = run_folds(SPEC, None, base(), [(at(1), at(80))])
        self.assertEqual((agg.verdict, agg.segments[0].verdict, agg.segments[0].simulated), (NO_RESULT, REJECTED, False))
        agg = run_folds(None, self.ds, base(), [(at(1), at(80))])
        self.assertEqual((agg.verdict, agg.segments[0].verdict), (NO_RESULT, REJECTED))

    def test_one_unrunnable_segment_makes_the_pool_no_result(self):
        spec = doc(entry_long={"gt": [{"sma": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 10}}, {"const": "0"}]}, exit=BARS_GE_1)
        agg = run_folds(spec, self.ds, base(), [(at(2), at(40)), (at(40), at(80))])
        self.assertEqual(agg.segments[0].verdict, NO_RESULT)
        self.assertFalse(agg.segments[0].simulated)  # warm-up: the first decision is too early
        self.assertIn("warm-up", " ".join(agg.segments[0].reasons))
        self.assertTrue(agg.segments[1].simulated)
        self.assertEqual(agg.verdict, NO_RESULT)
        self.assertIn("segment 0", " ".join(agg.reasons))

    def test_later_segment_warm_up_uses_only_earlier_history(self):
        spec = doc(entry_long={"gt": [{"sma": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 10}}, {"const": "0"}]}, exit=BARS_GE_1)
        agg = run_folds(spec, self.ds, base(), [(at(20), at(40)), (at(40), at(80))])
        self.assertTrue(all(s.simulated for s in agg.segments))  # bars before the interval are history, not a look-ahead


class OutputTest(unittest.TestCase):
    def test_canonical_output_is_deterministic_and_marked_read_only(self):
        ds = load(trend_rows(80, 80))
        plan = [(at(1), at(80)), (at(80), at(160))]
        a = canonical_json(run_folds(SPEC, ds, base(fee="0", slip="0"), plan))
        b = canonical_json(run_folds(SPEC, ds, base(fee="0", slip="0"), plan))
        self.assertEqual(a, b)
        data = json.loads(a)
        self.assertEqual(data["mode"], "read-only")
        self.assertEqual(data["footer"], eng.REPORT_FOOTER)
        self.assertIsInstance(data["segments"][0]["realised_net_pnl"], str)  # Decimals are exact strings, never floats
        self.assertEqual(render_fold_report(run_folds(SPEC, ds, base(fee="0", slip="0"), plan)),
                         render_fold_report(run_folds(SPEC, ds, base(fee="0", slip="0"), plan)))

    def test_limitations_state_the_boundaries(self):
        text = " ".join(folds.LIMITATIONS)
        for needle in ("not out-of-sample", "not independent", "not force-closed", "PASS is unavailable"):
            self.assertIn(needle, text)


class IdentityBoundaryTest(unittest.TestCase):
    def test_fold_runner_is_outside_every_source_identity_manifest(self):
        for paths in (eng.ENGINE_SOURCE_PATHS, eng.LOADER_SOURCE_PATHS, eng.STORAGE_SOURCE_PATHS):
            self.assertNotIn("backtest/folds.py", paths)
        self.assertNotIn("backtest/folds.py", local_closure(HERE, "backtest/engine.py"))
        self.assertNotIn("backtest/folds.py", local_closure(HERE, "backtest/runstore.py"))

    def test_folds_module_imports_are_the_small_allowlist(self):
        import ast
        with open(os.path.join(HERE, "backtest", "folds.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules.add((node.module or "").split(".")[0])
        self.assertEqual(modules, {"json", "dataclasses", "decimal", "typing", "backtest"})  # defense in depth, not a sandbox


if __name__ == "__main__":
    unittest.main()
