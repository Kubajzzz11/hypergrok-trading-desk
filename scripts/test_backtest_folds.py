#!/usr/bin/env python3
"""Offline adversarial tests for the Stage 1 chronological segment runner (docs/STAGE1_DECISIONS.md section 12).

Synthetic fixtures only; bundles come from the real collector code with injected responses and are read back by
the real verified loader. Nothing here touches the network. Strategies are mechanics fixtures, not trading signals.
"""
import dataclasses
import json
import os
import sys
import unittest
from decimal import Decimal as D

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import folds  # noqa: E402
from backtest.engine import VERDICT_EXPLORATORY as EXPLORATORY  # noqa: E402
from backtest.engine import VERDICT_NO_RESULT as NO_RESULT  # noqa: E402
from backtest.engine import VERDICT_REJECTED as REJECTED  # noqa: E402
from backtest.engine import RunConfig, run_backtest  # noqa: E402
from backtest.folds import FoldError, canonical_json, render_fold_report, run_chronological_segments, validate_segments  # noqa: E402
from backtest.evaluator import DECIMAL_CONTEXT  # noqa: E402
from test_backtest_engine import ALWAYS, BARS_GE_1, close_is, doc, load  # noqa: E402
from test_research_dataset import HOUR, START  # noqa: E402

N = 302  # bars 0..301, decisions 0..300
RISE, FALL = "rise", "fall"


def prices(kinds, per=100):
    """One price per bar, continuous across segments. Rising gains 1 per bar; falling loses 1 every 5 bars."""
    out, level = [], 1000
    for kind in kinds:
        for i in range(per):
            level += 1 if kind == RISE else (-1 if i % 5 == 4 else 0)
            out.append(level)
    while len(out) < N:
        out.append(out[-1])
    return out[:N]


def exact_sum(values):
    total = D(0)
    for v in values:
        total = DECIMAL_CONTEXT.add(total, v)  # the engine's own 50-digit arithmetic
    return total


def rows_for(series):
    return [(p, p + 1, p - 1, p) for p in series]


def seg(k, per=100):
    """Decision bars [k*per, (k+1)*per) as a half-open millisecond interval."""
    return (START + (k * per + 1) * HOUR, START + ((k + 1) * per + 1) * HOUR)


def base_config(**kw):
    values = dict(initial_equity=D("10000"), taker_fee_bps=D("0"), slippage_bps=D("0"), score_start_ms=START + HOUR, score_end_ms=START + 2 * HOUR)
    values.update(kw)
    return RunConfig(**values)


CYCLE = doc(entry_long=ALWAYS, exit=BARS_GE_1)  # enters, holds one bar, exits, repeats
HOLD = doc(entry_long=ALWAYS)  # enters once and never signals an exit
NEVER = doc(entry_long=close_is(99999))
THREE = (seg(0), seg(1), seg(2))


def run(kinds, spec=CYCLE, segments=THREE, config=None, dataset=None):
    dataset = dataset or load(rows_for(prices(kinds)))
    return run_chronological_segments(spec, dataset, config or base_config(), segments)


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        self.ds = load(rows_for(prices([RISE] * 3)))

    def bad(self, segments, text=None):
        with self.assertRaises(FoldError) as ctx:
            validate_segments(segments, self.ds)
        if text:
            self.assertIn(text, str(ctx.exception))

    def test_rejects_empty_and_malformed(self):
        for value in (None, (), [], "ab", b"ab", 5, {"a": 1}):
            self.bad(value)
        for value in ([(1,)], [(1, 2, 3)], [5], [None], ["ab"], [(True, 5)], [(1.0, 5)], [("1", 5)], [(-1, 5)], [(5, None)]):
            self.bad(value)

    def test_rejects_empty_reversed_and_zero_length(self):
        a = seg(0)
        self.bad([(a[1], a[0])], "empty or reversed")
        self.bad([(a[0], a[0])], "empty or reversed")

    def test_rejects_unsorted_overlapping_and_gapped(self):
        a, b = seg(0), seg(1)
        self.bad([b, a], "unsorted or overlapping")
        self.bad([a, (b[0] - 1, b[1])], "unsorted or overlapping")  # overlap by one millisecond
        self.bad([a, a], "unsorted or overlapping")
        self.bad([a, (b[0] + 1, b[1])], "gap")  # gap of one millisecond
        self.bad([a, seg(2)], "gap")

    def test_rejects_out_of_range_and_decisionless(self):
        first = START + HOUR
        last = START + N * HOUR
        self.bad([(first - 1, first + 5 * HOUR)], "valid scoring range")
        self.bad([(last - 5 * HOUR, last + 1)], "valid scoring range")
        self.bad([(START, START + 5 * HOUR)], "valid scoring range")
        self.bad([(first + 1, first + 2)], "no decision time")  # inside the range but between two decision times
        validate_segments([(first, last)], self.ds)  # the full valid range itself is accepted

    def test_adjacent_segments_meet_exactly(self):
        a, b = seg(0), seg(1)
        self.assertEqual(a[1], b[0])
        self.assertEqual(validate_segments([a, b], self.ds), (a, b))
        self.assertEqual(validate_segments([list(a), list(b)], self.ds), (a, b))  # lists are accepted, never mutated

    def test_invalid_boundaries_raise_before_any_run(self):
        with self.assertRaises(FoldError):
            run_chronological_segments(CYCLE, self.ds, base_config(), [seg(1), seg(0)])
        with self.assertRaises(FoldError):
            run_chronological_segments(CYCLE, self.ds, object(), THREE)


class HalfOpenTest(unittest.TestCase):
    def test_boundary_decision_belongs_to_the_next_segment_only(self):
        agg = run([RISE] * 3)
        decisions = [r.result.decisions for r in agg.segments]
        self.assertEqual(decisions, [100, 100, 100])
        full = run_backtest(CYCLE, load(rows_for(prices([RISE] * 3))), base_config(score_start_ms=THREE[0][0], score_end_ms=THREE[-1][1]))
        self.assertEqual(sum(decisions), full.decisions)  # no decision dropped or double counted at a boundary
        # A decision exactly at start is in; exactly at end is out.
        one = run_chronological_segments(CYCLE, load(rows_for(prices([RISE] * 3))), base_config(), [(THREE[0][0], THREE[0][0] + HOUR)])
        self.assertEqual(one.segments[0].result.decisions, 1)

    def test_only_scoring_interval_changes_in_the_config(self):
        base = base_config(initial_equity=D("12345"), taker_fee_bps=D("3"), slippage_bps=D("2"))
        agg = run([RISE] * 3, config=base)
        for r, (start, end) in zip(agg.segments, THREE):
            cfg = dict(r.result.config)
            self.assertEqual((cfg["initial_equity"], cfg["taker_fee_bps"], cfg["slippage_bps"]), ("12345", "3", "2"))
            self.assertEqual((cfg["score_start_ms"], cfg["score_end_ms"]), (str(start), str(end)))
        self.assertEqual(base.score_end_ms, START + 2 * HOUR)  # the caller's config is untouched


class NoLookAheadTest(unittest.TestCase):
    def test_earlier_segment_is_invariant_to_later_bars(self):
        series = prices([RISE, FALL, RISE])
        full = run_chronological_segments(CYCLE, load(rows_for(series)), base_config(), [seg(0)])
        cut = 101  # bars 0..100: exactly the bars the first segment may touch
        short = run_chronological_segments(CYCLE, load(rows_for(series[:cut])), base_config(), [seg(0)])
        a, b = full.segments[0].result, short.segments[0].result
        self.assertGreater(len(a.trades), 20)
        self.assertEqual((a.trades, a.metrics, a.counters, a.equity_curve, a.open_position, a.verdict),
                         (b.trades, b.metrics, b.counters, b.equity_curve, b.open_position, b.verdict))
        # Wildly different future bars change nothing either.
        altered = series[:cut] + [p * 7 + 3 for p in series[cut:]]
        c = run_chronological_segments(CYCLE, load(rows_for(altered)), base_config(), [seg(0)]).segments[0].result
        self.assertEqual((a.trades, a.metrics, a.equity_curve), (c.trades, c.metrics, c.equity_curve))

    def test_later_segment_uses_earlier_bars_only_as_warm_up(self):
        series = prices([RISE, FALL, RISE])
        spec = doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 0}}, {"bar": {"field": "close", "offset": 3}}]}, exit=BARS_GE_1)
        agg = run_chronological_segments(spec, load(rows_for(series)), base_config(), THREE)
        self.assertFalse(agg.segments[0].has_result)  # decision 0 has no earlier bars
        self.assertTrue(agg.segments[1].has_result and agg.segments[2].has_result)
        self.assertEqual(agg.segments[1].result.decisions, 100)  # decisions are only inside its own interval; earlier bars give context


class OpenPositionTest(unittest.TestCase):
    def test_positions_do_not_carry_and_unfinished_trades_are_disclosed(self):
        agg = run([RISE] * 3, spec=HOLD)
        self.assertEqual(agg.segments_with_open_position, 3)
        for r, (start, _) in zip(agg.segments, THREE):
            self.assertEqual(r.completed_trades, 0)
            self.assertEqual(r.result.trades, ())
            self.assertIsNotNone(r.open_position)
            self.assertEqual(r.open_position.entry_bar_index, (start - START) // HOUR)  # its own entry, at its own first fill
            self.assertGreater(r.unrealised_mtm_pnl, 0)
            self.assertIn("not force-closed", r.boundary_note)
            self.assertEqual(r.realised_net_pnl, 0)
        self.assertEqual(agg.pooled_completed_trades, 0)
        self.assertEqual(agg.verdict, NO_RESULT)
        text = render_fold_report(agg)
        self.assertIn("not a completed trade", text)
        self.assertIn("unrealised mark-to-market PnL", text)

    def test_no_forced_close_fill_is_invented(self):
        agg = run([RISE] * 3, spec=CYCLE)
        for r in agg.segments:
            self.assertEqual(r.result.counter("exits_signal") + r.result.counter("exits_stop") + r.result.counter("exits_target"), r.completed_trades)
            self.assertEqual(len(r.result.trades), r.completed_trades)


class AggregationTest(unittest.TestCase):
    def test_profitable_segment_cannot_hide_a_weak_one(self):
        agg = run([RISE, FALL, RISE])
        self.assertGreater(agg.pooled_realised_net_pnl, 0)
        self.assertEqual(agg.verdict, EXPLORATORY)
        weak = [r.index for r in agg.segments if r.weak]
        self.assertEqual(weak, [1])
        self.assertLessEqual(agg.segments[1].realised_net_pnl, 0)
        self.assertEqual(agg.segments[1].verdict, EXPLORATORY)  # negative performance is not REJECTED
        self.assertNotIn(REJECTED, [r.verdict for r in agg.segments])
        self.assertEqual(agg.weak_segment_count, 1)
        self.assertTrue(any("weak" in x for x in agg.reasons))
        self.assertIn("Segment 1", render_fold_report(agg))

    def test_weak_rule_is_trades_below_30_or_pnl_not_above_zero(self):
        for r in run([RISE, FALL, RISE]).segments:
            self.assertEqual(r.weak, r.completed_trades < 30 or r.realised_net_pnl <= 0)
        short = run([RISE] * 3, segments=(seg(0, per=20), seg(1, per=20)))  # 20 decisions each: far fewer than 30 trades
        for r in short.segments:
            self.assertLess(r.completed_trades, 30)
            self.assertTrue(r.weak)
        self.assertEqual(short.weak_segment_count, 2)

    def test_per_segment_values_reconcile_exactly_to_pooled(self):
        agg = run([RISE, FALL, RISE])
        trades = [t for r in agg.segments for t in r.result.trades]
        self.assertEqual(agg.pooled_completed_trades, len(trades))
        self.assertEqual(agg.pooled_completed_trades, sum(r.completed_trades for r in agg.segments))
        self.assertEqual(agg.pooled_realised_net_pnl, exact_sum(t.net_pnl for t in trades))
        self.assertEqual(agg.pooled_realised_net_pnl, exact_sum(r.realised_net_pnl for r in agg.segments))
        counts = dict(agg.verdict_counts)
        self.assertEqual(sum(counts.values()), len(agg.segments))
        self.assertEqual(set(counts), {EXPLORATORY, NO_RESULT, REJECTED})

    def test_each_segment_trades_stay_inside_its_interval(self):
        agg = run([RISE, FALL, RISE])
        for r in agg.segments:
            self.assertTrue(r.result.trades)
            for t in r.result.trades:
                self.assertGreaterEqual(t.entry_open_time_ms, r.start_ms)
                self.assertLessEqual(t.exit_bar_close_time_ms, r.end_ms + HOUR)

    def test_pooled_verdict_never_exceeds_exploratory(self):
        agg = run([RISE] * 3)
        self.assertEqual(agg.verdict, EXPLORATORY)
        self.assertGreaterEqual(agg.pooled_completed_trades, 100)
        self.assertTrue(agg.reaches_pooled_trade_indicator)
        self.assertEqual(agg.pooled_trade_indicator_threshold, 100)
        self.assertIn("not out-of-sample evidence", agg.indicator_wording)
        self.assertIn("does not prove an edge", agg.indicator_wording)
        self.assertNotIn("PASS", [agg.verdict] + [r.verdict for r in agg.segments])

    def test_below_100_is_reported_as_not_reached(self):
        agg = run([RISE] * 3, segments=(seg(0, per=40), seg(1, per=40)))
        self.assertLess(agg.pooled_completed_trades, 100)
        self.assertFalse(agg.reaches_pooled_trade_indicator)

    def test_pooled_below_30_trades_is_no_result(self):
        agg = run([RISE] * 3, segments=(seg(0, per=10), seg(1, per=10)))
        self.assertLess(agg.pooled_completed_trades, 30)
        self.assertEqual(agg.verdict, NO_RESULT)

    def test_no_oos_claim_in_output(self):
        text = render_fold_report(run([RISE] * 3)).lower()
        self.assertNotIn("out-of-sample evidence is", text)
        self.assertIn("not out-of-sample evidence", text)
        self.assertIn("not a risk pass", text)


class ZeroAndMissingTest(unittest.TestCase):
    def test_zero_trade_segments_are_safe(self):
        agg = run([RISE] * 3, spec=NEVER)
        for r in agg.segments:
            self.assertEqual((r.completed_trades, r.realised_net_pnl, r.max_drawdown_abs), (0, 0, 0))
            self.assertIsNone(r.result.metric("win_rate"))
            self.assertIsNone(r.result.metric("largest_trade_net_pnl"))
            self.assertTrue(r.weak)
            self.assertIsNone(r.open_position)
        self.assertEqual((agg.pooled_completed_trades, agg.pooled_realised_net_pnl, agg.reaches_pooled_trade_indicator), (0, 0, False))
        self.assertEqual(agg.verdict, NO_RESULT)
        json.loads(canonical_json(agg))
        render_fold_report(agg)

    def test_invalid_config_is_no_result_and_never_zero(self):
        agg = run([RISE] * 3, config=base_config(taker_fee_bps=None))
        self.assertEqual(agg.verdict, NO_RESULT)
        self.assertEqual(agg.segments_without_result, 3)
        for r in agg.segments:
            self.assertFalse(r.has_result)
            self.assertIsNone(r.completed_trades)
            self.assertIsNone(r.realised_net_pnl)
            self.assertTrue(r.weak)
        self.assertIsNone(agg.pooled_completed_trades)
        self.assertIsNone(agg.pooled_realised_net_pnl)
        self.assertIsNone(agg.reaches_pooled_trade_indicator)
        self.assertIn("not computed", render_fold_report(agg))

    def test_one_segment_without_data_makes_the_pool_no_result(self):
        spec = doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 0}}, {"bar": {"field": "close", "offset": 150}}]}, exit=BARS_GE_1)
        agg = run_chronological_segments(spec, load(rows_for(prices([RISE] * 3))), base_config(), THREE)
        self.assertFalse(agg.segments[0].has_result or agg.segments[1].has_result)  # 150 bars of warm-up are not available before bar 150
        self.assertTrue(agg.segments[2].has_result)
        self.assertEqual(agg.verdict, NO_RESULT)
        self.assertIsNone(agg.pooled_completed_trades)
        self.assertEqual(agg.segments_without_result, 2)
        self.assertGreater(agg.segments[2].completed_trades, 0)  # kept visible next to the missing one

    def test_invalid_inputs_stay_rejected_and_make_the_pool_no_result(self):
        agg = run_chronological_segments("not a spec", load(rows_for(prices([RISE] * 3))), base_config(), THREE)
        self.assertEqual(dict(agg.verdict_counts)[REJECTED], 3)
        self.assertEqual(agg.verdict, NO_RESULT)
        agg = run_chronological_segments(CYCLE, object(), base_config(), THREE)
        self.assertEqual(dict(agg.verdict_counts)[REJECTED], 3)
        self.assertEqual(agg.verdict, NO_RESULT)
        self.assertIsNone(agg.pooled_completed_trades)

    def test_funding_strategy_without_funding_is_no_result(self):
        spec = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "0"}]})
        agg = run_chronological_segments(spec, load(rows_for(prices([RISE] * 3))), base_config(), THREE)
        self.assertEqual(agg.segments_without_result, 3)
        self.assertEqual(agg.verdict, NO_RESULT)


class DeterminismTest(unittest.TestCase):
    def test_canonical_output_is_deterministic_and_complete(self):
        a, b = run([RISE, FALL, RISE]), run([RISE, FALL, RISE])
        self.assertEqual(canonical_json(a), canonical_json(b))
        self.assertEqual(render_fold_report(a), render_fold_report(b))
        body = json.loads(canonical_json(a))
        self.assertEqual(len(body["segments"]), 3)
        self.assertEqual(body["pooled_completed_trades"], a.pooled_completed_trades)
        self.assertEqual(body["pooled_realised_net_pnl"], {"decimal": str(a.pooled_realised_net_pnl)})
        self.assertEqual(body["weak_segment_count"], 1)
        self.assertEqual(dict(body["verdict_counts"]), dict(a.verdict_counts))
        self.assertTrue(canonical_json(a).isascii())
        self.assertNotIn("PASS", body["verdict"])

    def test_canonical_output_changes_when_a_segment_changes(self):
        self.assertNotEqual(canonical_json(run([RISE] * 3)), canonical_json(run([RISE, FALL, RISE])))

    def test_aggregate_is_immutable(self):
        agg = run([RISE] * 3)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            agg.verdict = "PASS"


if __name__ == "__main__":
    unittest.main()
