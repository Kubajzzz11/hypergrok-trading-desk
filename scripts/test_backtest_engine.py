#!/usr/bin/env python3
"""Offline adversarial tests for the Stage 1 backtest execution engine. Synthetic fixtures only.

Bundles are written with the real collector code from injected fixture responses and read back with
the real verified loader; nothing here touches the network. The strategies are test fixtures that
exercise execution mechanics. They are not trading signals.
"""
import ast
import dataclasses
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import engine as eng  # noqa: E402
from backtest.dataset import load_dataset  # noqa: E402
from backtest.dsl import parse_strategy  # noqa: E402
from backtest.engine import RunConfig, run_backtest  # noqa: E402
from backtest.evaluator import EvalContext, FundingRecord, evaluate  # noqa: E402
from test_research_dataset import HOUR, META, START, FixtureReader, bar, parameters, rate, write_bundle  # noqa: E402

NO_RESULT, EXPLORATORY, REJECTED = eng.VERDICT_NO_RESULT, eng.VERDICT_EXPLORATORY, eng.VERDICT_REJECTED


def candle(i, o, h, low, c):
    return bar(i, o=str(o), h=str(h), l=str(low), c=str(c), v="10")


def load(rows, funding_hours=0):
    """rows: (o, h, l, c) per hourly bar. funding_hours > 0 adds that many hourly funding records."""
    hours = len(rows)
    p = parameters(hours, with_funding=bool(funding_hours))
    responses = [META, [candle(i, *r) for i, r in enumerate(rows)]]
    if funding_hours:
        responses.append([rate(i, fundingRate=f"0.0000{i % 7 + 1}") for i in range(hours)])
    directory = tempfile.mkdtemp()
    write_bundle(directory, p, FixtureReader(*responses))
    return load_dataset(directory)


def doc(entry_long=None, entry_short=None, exit=None, stop=None, take_profit=None, sizing=None, define=None):
    value = {"dsl_version": 1, "name": "fixture", "stop": stop or {"percent": "5"}, "sizing": sizing or {"fixed_notional": "1000"}}
    for key, item in (("entry_long", entry_long), ("entry_short", entry_short), ("exit", exit), ("take_profit", take_profit), ("define", define)):
        if item is not None:
            value[key] = item
    return parse_strategy(json.dumps(value))


def close_is(x):
    return {"eq": [{"bar": {"field": "close", "offset": 0}}, {"const": str(x)}]}


def cfg(n, equity="10000", fee="10", slip="100", start=1, end=None):
    """Interval from the first decision time to the last observable decision time."""
    return RunConfig(D(equity), D(fee), D(slip), START + start * HOUR, START + (end or n) * HOUR)


FLAT = (100, 101, 99, 100)
ALWAYS = {"gt": [{"bar": {"field": "close", "offset": 0}}, {"const": "0"}]}
BARS_GE_1 = {"ge": [{"bars_in_trade": {}}, {"const": "1"}]}


def exact(value):
    return F(str(value))


def assert_close(test, got, want):
    test.assertLess(abs(F(got) - want), F(1, 10 ** 30), (got, float(want)))


class TradeMechanicsTest(unittest.TestCase):
    def long_rows(self, bar4):
        return [FLAT, FLAT, (100, 111, 99, 110), (110, 112, 109, 111), bar4, (120, 121, 119, 120), (120, 121, 119, 120), (120, 121, 119, 120)]

    def run_long(self, bar4, **doc_kw):
        rows = self.long_rows(bar4)
        spec = doc(entry_long=close_is(110), stop={"percent": "5"}, take_profit={"percent": "10"}, **doc_kw)
        return run_backtest(spec, load(rows), cfg(len(rows)))

    def test_target_fill_next_bar_open_with_exact_fees_and_slippage(self):
        result = self.run_long((111, 125, 110, 120))
        (trade,) = result.trades
        self.assertEqual((trade.entry_bar_index, trade.decision_index), (3, 2))  # decided at bar 2, filled at the open of bar 3
        self.assertEqual(trade.entry_open_time_ms, START + 3 * HOUR)
        self.assertEqual((trade.entry_reference, trade.entry_price), (D(110), D("111.10")))  # open 110, buy slippage 1%
        self.assertEqual((trade.stop_level, trade.target_level), (D("105.545"), D("122.210")))  # referenced to the fill, not the open
        self.assertEqual((trade.exit_reason, trade.exit_bar_index, trade.exit_reference), ("target", 4, D("122.210")))
        self.assertEqual(trade.exit_price, D("120.98790"))  # sell slippage on the target level, no gap improvement
        qty = F(1000) / F("111.1")
        self.assertEqual(trade.entry_fee, D(1))
        assert_close(self, trade.quantity, qty)
        assert_close(self, trade.exit_fee, qty * F("120.9879") / 1000)
        assert_close(self, trade.gross_pnl, qty * (F("120.9879") - F("111.1")))
        assert_close(self, trade.net_pnl, qty * (F("120.9879") - F("111.1")) - 1 - qty * F("120.9879") / 1000)
        assert_close(self, result.metric("realised_net_pnl"), exact(trade.net_pnl))
        self.assertEqual(result.verdict, NO_RESULT)  # one trade is far below the 30-trade threshold
        self.assertIsNone(result.open_position)

    def test_target_gap_gets_no_price_improvement_and_stop_wins_a_double_touch(self):
        gap = self.run_long((130, 131, 129, 130)).trades[0]
        self.assertEqual((gap.exit_reason, gap.exit_reference), ("target", D("122.210")))
        both = self.run_long((111, 125, 100, 110))
        (trade,) = both.trades
        self.assertEqual(trade.exit_reason, "stop")
        self.assertTrue(trade.same_bar_stop_and_target)
        self.assertEqual(both.counter("same_bar_stop_and_target"), 1)
        self.assertTrue(any("OHLC ambiguity" in line for line in both.limitations))

    def test_stop_gap_fills_at_the_worse_of_stop_and_open(self):
        normal = self.run_long((111, 112, 100, 101)).trades[0]
        self.assertEqual((normal.exit_reason, normal.exit_reference, normal.stop_gap), ("stop", D("105.545"), False))
        gapped = self.run_long((100, 104, 98, 99)).trades[0]
        self.assertEqual((gapped.exit_reason, gapped.exit_reference, gapped.stop_gap), ("stop", D(100), True))
        self.assertEqual(gapped.exit_price, D("99.00"))
        self.assertLess(gapped.net_pnl, 0)

    def test_stop_can_trigger_on_the_entry_bar(self):
        rows = self.long_rows((111, 112, 100, 101))
        rows[3] = (110, 112, 100, 101)  # entry bar itself trades through the stop
        result = run_backtest(doc(entry_long=close_is(110)), load(rows), cfg(len(rows)))
        self.assertEqual((result.trades[0].entry_bar_index, result.trades[0].exit_bar_index), (3, 3))

    def test_short_mirrors_long_with_adverse_slippage(self):
        rows = [FLAT, FLAT, (100, 101, 89, 90), (90, 91, 89, 90), (90, 91, 80, 85), (85, 86, 84, 85), (85, 86, 84, 85), (85, 86, 84, 85)]
        spec = doc(entry_short=close_is(90), stop={"percent": "5"}, take_profit={"percent": "10"})
        (trade,) = run_backtest(spec, load(rows), cfg(len(rows))).trades
        self.assertEqual(trade.side, "short")
        self.assertEqual(trade.entry_price, D("89.10"))  # sell slippage lowers the short entry
        self.assertEqual((trade.stop_level, trade.target_level), (D("93.555"), D("80.190")))
        self.assertEqual((trade.exit_reason, trade.exit_reference), ("target", D("80.190")))
        self.assertEqual(trade.exit_price, D("80.99190"))  # buy slippage raises the cover price
        qty = F(1000) / F("89.1")
        assert_close(self, trade.gross_pnl, qty * (F("89.1") - F("80.9919")))
        gap_rows = [FLAT, FLAT, (100, 101, 89, 90), (90, 91, 89, 90), (96, 99, 95, 98)] + [(98, 99, 97, 98)] * 3
        (gap,) = run_backtest(spec, load(gap_rows), cfg(len(gap_rows))).trades
        self.assertEqual((gap.exit_reason, gap.exit_reference, gap.stop_gap), ("stop", D(96), True))

    def test_signal_exit_fills_next_open_and_bars_in_trade_is_one_on_the_fill_bar(self):
        exit_rule = {"ge": [{"bars_in_trade": {}}, {"const": "3"}]}
        rows = [FLAT, FLAT, (100, 111, 99, 110)] + [(110, 116, 109, 110 + i) for i in range(1, 6)]
        spec = doc(entry_long=close_is(110), exit=exit_rule, stop={"percent": "50"})
        with patch.object(eng, "evaluate", wraps=eng.evaluate) as spy:
            result = run_backtest(spec, load(rows), cfg(len(rows)))
        (trade,) = result.trades
        # fill at bar 3: its decision sees 1, bar 4 sees 2, bar 5 sees 3 and schedules the exit at the open of bar 6
        self.assertEqual((trade.entry_bar_index, trade.exit_reason, trade.exit_bar_index, trade.bars_held), (3, "signal", 6, 4))
        by_decision = [c.args[1].states[-1] for c in spy.call_args_list]
        self.assertEqual([(s.in_position, s.bars_in_trade) for s in by_decision[:7]],
                         [(False, 0), (False, 0), (False, 0), (True, 1), (True, 2), (True, 3), (False, 0)])
        self.assertEqual(trade.exit_reference, D(rows[6][0]))  # the open of the bar after the decision

    def test_entry_conflict_skips_and_signals_are_ignored_while_in_position_or_flat(self):
        rows = self.long_rows((111, 112, 109, 111))
        both = run_backtest(doc(entry_long=close_is(110), entry_short=close_is(110)), load(rows), cfg(len(rows)))
        self.assertEqual((both.counter("entry_conflicts"), len(both.trades), both.open_position), (1, 0, None))
        held = run_backtest(doc(entry_long=ALWAYS, stop={"percent": "50"}), load(rows), cfg(len(rows)))
        self.assertEqual(held.counter("entries_filled"), 1)  # no pyramiding, no flip
        self.assertGreater(held.counter("entry_signals_ignored_in_position"), 0)
        flat_exit = run_backtest(doc(entry_long=close_is(110), exit=ALWAYS, stop={"percent": "50"}), load(rows), cfg(len(rows)))
        self.assertGreater(flat_exit.counter("exit_signals_while_flat"), 0)
        self.assertEqual(flat_exit.counter("entries_filled"), 1)  # exit while flat did not block the entry

    def test_open_position_at_the_end_is_marked_not_closed_and_not_counted(self):
        rows = self.long_rows((111, 112, 109, 111))
        result = run_backtest(doc(entry_long=close_is(110), stop={"percent": "50"}), load(rows), cfg(len(rows)))
        self.assertEqual(result.metric("completed_trades"), 0)
        self.assertIsNone(result.metric("win_rate"))
        self.assertEqual(result.metric("realised_net_pnl"), 0)
        pos = result.open_position
        self.assertEqual((pos.side, pos.entry_price, pos.mark_price), ("long", D("111.10"), D(rows[-1][3])))
        qty = F(1000) / F("111.1")
        assert_close(self, pos.unrealised_mtm_pnl, qty * (F(120) - F("111.1")))
        assert_close(self, result.metric("unrealised_mtm_pnl"), qty * (F(120) - F("111.1")))
        self.assertEqual(result.metric("open_position_entry_fee"), D(1))
        assert_close(self, result.metric("ending_cash_equity"), F(10000) - 1)
        self.assertEqual(result.trades, ())


class SizingTest(unittest.TestCase):
    ROWS = [FLAT, FLAT, (100, 111, 99, 110), (110, 111, 109, 110), (110, 111, 109, 110), (110, 111, 109, 110)]

    def entry(self, sizing, equity="10000", fee="10", slip="0", stop=None):
        spec = doc(entry_long=close_is(110), stop=stop or {"percent": "5"}, sizing=sizing)
        return run_backtest(spec, load(self.ROWS), cfg(len(self.ROWS), equity=equity, fee=fee, slip=slip))

    def test_fixed_fraction_and_risk_to_stop_formulas(self):
        self.assertEqual(self.entry({"fixed_fraction_equity": "0.25"}).open_position.notional, D(2500))
        risk = self.entry({"risk_to_stop_fraction": "0.01"})  # 10000 * 0.01 / 0.05 = 2000
        assert_close(self, risk.open_position.notional, F(2000))
        self.assertEqual(risk.open_position.stop_level, D("104.5"))

    def test_risk_to_stop_fraction_uses_the_slipped_fill_for_long_and_short(self):
        # Contract (docs 11.5): stop-distance fraction = d_s / F, F the slipped entry fill (also the stop reference).
        # With an ATR stop d_s is independent of F, so d_s / F differs from d_s / open and the test tells them apart.
        rows = [(100, 102, 98, 100)] * 4 + [(100, 112, 96, 110)] + [(110, 111, 109, 110)] * 3
        stop = {"atr_multiple": {"window": 3, "multiple": "2"}}  # ATR(3) at decision bar 4 is 8, so d_s = 16
        sizing = {"risk_to_stop_fraction": "0.01"}
        long_run = run_backtest(doc(entry_long=close_is(110), stop=stop, sizing=sizing), load(rows), cfg(len(rows), slip="100", fee="0", start=4))
        short_run = run_backtest(doc(entry_short=close_is(110), stop=stop, sizing=sizing), load(rows), cfg(len(rows), slip="100", fee="0", start=4))
        for run, fill, stop_level in ((long_run, F("111.1"), F("95.1")), (short_run, F("108.9"), F("124.9"))):
            pos = run.open_position
            assert_close(self, pos.entry_price, fill)
            assert_close(self, pos.stop_level, stop_level)
            assert_close(self, pos.notional, F(10000) * F("0.01") / (F(16) / fill))  # equity * risk / (d_s / F)
            assert_close(self, pos.quantity, F(10000) * F("0.01") / F(16))
            self.assertNotEqual(F(pos.notional), F(10000) * F("0.01") / (F(16) / F(110)))  # not d_s / the raw open

    def test_unfundable_entries_are_rejected_not_resized(self):
        too_big = self.entry({"fixed_notional": "10000"})  # notional alone fits, with the entry fee it does not
        self.assertIsNone(too_big.open_position)
        self.assertGreaterEqual(too_big.counter("entries_rejected"), 1)
        self.assertTrue(any("no leverage and no resizing" in r for r in too_big.reasons))
        self.assertIsNone(self.entry({"fixed_notional": "9990.01"}).open_position)  # 9990.01 * 1.001 = 10000.00001 > 10000
        self.assertIsNotNone(self.entry({"fixed_notional": "9990"}).open_position)  # 9990 * 1.001 = 9999.99
        self.assertIsNone(self.entry({"risk_to_stop_fraction": "0.9"}).open_position)  # 10000 * 0.9 / 0.05 = 180000
        self.assertIsNone(self.entry({"fixed_fraction_equity": "1"}).open_position)  # fraction 1 plus any fee exceeds equity

    def test_atr_stop_uses_the_decision_bar_atr_and_freezes_it(self):
        rows = [(100, 102, 98, 100)] * 4 + [(100, 112, 96, 110)] + [(110, 130, 40, 110)] * 3
        spec = doc(entry_long=close_is(110), stop={"atr_multiple": {"window": 3, "multiple": "2"}}, sizing={"fixed_notional": "1000"})
        result = run_backtest(spec, load(rows), cfg(len(rows), slip="0", fee="0", start=4))
        # ATR(3) at decision bar 4: true ranges 4, 4 and max(16, 12, 4) = 16 (bars 2..4) -> mean 8; stop 110 - 2 * 8
        assert_close(self, result.trades[0].stop_level, F(94))
        self.assertEqual(result.trades[0].exit_bar_index, 5)  # the later wild bars cannot move the frozen stop
        self.assertEqual(result.trades[0].exit_reason, "stop")

    def test_sizing_atr_edge_rejects_when_stop_level_is_not_positive(self):
        rows = [(100, 102, 98, 100)] * 4 + [(100, 112, 96, 110)] + [(110, 111, 109, 110)] * 3
        spec = doc(entry_long=close_is(110), stop={"atr_multiple": {"window": 3, "multiple": "100"}})
        result = run_backtest(spec, load(rows), cfg(len(rows), start=4))
        self.assertGreaterEqual(result.counter("entries_rejected"), 1)
        self.assertEqual((result.counter("entries_filled"), result.open_position), (0, None))


class FailClosedTest(unittest.TestCase):
    def setUp(self):
        self.rows = [FLAT] * 8
        self.data = load(self.rows)
        self.spec = doc(entry_long=ALWAYS)

    def run_with(self, **changes):
        fields = {"initial_equity": D(1000), "taker_fee_bps": D(5), "slippage_bps": D(5), "score_start_ms": START + HOUR, "score_end_ms": START + 8 * HOUR}
        fields.update(changes)
        return run_backtest(self.spec, self.data, RunConfig(**fields))

    def test_bad_or_missing_config_values_give_no_result(self):
        for name, bad in (("initial_equity", 1000), ("initial_equity", 1000.0), ("initial_equity", "1000"), ("initial_equity", D("NaN")),
                          ("initial_equity", D(0)), ("initial_equity", D(-1)), ("initial_equity", None), ("initial_equity", True),
                          ("taker_fee_bps", D(-1)), ("taker_fee_bps", D("Infinity")), ("taker_fee_bps", 5),
                          ("slippage_bps", D(-1)), ("slippage_bps", D(10000)), ("slippage_bps", None), ("slippage_bps", 1.5),
                          ("score_start_ms", None), ("score_start_ms", -1), ("score_start_ms", 1.0), ("score_start_ms", True),
                          ("score_end_ms", "x"), ("score_end_ms", None), ("score_end_ms", START + HOUR)):
            result = self.run_with(**{name: bad})
            self.assertEqual(result.verdict, NO_RESULT, (name, bad))
            self.assertEqual((result.trades, result.decisions, result.metrics), ((), 0, ()), (name, bad))
            self.assertIsNone(result.config_sha256)

    def test_fee_has_no_upper_bound_but_slippage_stays_below_100_percent(self):
        for fee in (D(10000), D(50000)):
            result = self.run_with(taker_fee_bps=fee)
            self.assertIsNotNone(result.config_sha256, fee)  # a valid config
            self.assertFalse(any("must be" in r for r in result.reasons), (fee, result.reasons))
            self.assertEqual(result.counter("entries_filled"), 0)  # the entry fee cannot be funded, so it is rejected, not resized
            self.assertGreaterEqual(result.counter("entries_rejected"), 1)
        self.assertIsNone(self.run_with(slippage_bps=D(10000)).config_sha256)
        self.assertIn("zero or negative", self.run_with(slippage_bps=D(10000)).reasons[0])
        self.assertIsNotNone(self.run_with(taker_fee_bps=D(0), slippage_bps=D(0)).config_sha256)  # zero only when supplied

    def test_config_is_required_and_has_no_defaults(self):
        with self.assertRaises(TypeError):
            RunConfig()
        with self.assertRaises(TypeError):
            RunConfig(D(1000), D(5), D(5))
        self.assertEqual(run_backtest(self.spec, self.data, None).verdict, NO_RESULT)
        self.assertEqual(run_backtest(self.spec, self.data, {"initial_equity": D(1)}).verdict, NO_RESULT)

    def test_wrong_strategy_or_dataset_objects_are_rejected(self):
        self.assertEqual(run_backtest("{}", self.data, cfg(8)).verdict, REJECTED)
        self.assertEqual(run_backtest(None, self.data, cfg(8)).verdict, REJECTED)
        self.assertEqual(run_backtest(self.spec, None, cfg(8)).verdict, REJECTED)
        self.assertEqual(run_backtest(self.spec, {"bars": ()}, cfg(8)).verdict, REJECTED)
        broken = dataclasses.replace(self.data, bars=self.data.bars[:1])
        self.assertEqual(run_backtest(self.spec, broken, cfg(8)).verdict, REJECTED)
        bad_bar = dataclasses.replace(self.data.bars[3], high=D(1))
        tampered = dataclasses.replace(self.data, bars=self.data.bars[:3] + (bad_bar,) + self.data.bars[4:])
        self.assertEqual(run_backtest(self.spec, tampered, cfg(8)).verdict, REJECTED)
        missing = dataclasses.replace(self.data.bars[3], low=None)
        gappy = dataclasses.replace(self.data, bars=self.data.bars[:3] + (missing,) + self.data.bars[4:])
        self.assertEqual(run_backtest(self.spec, gappy, cfg(8)).verdict, REJECTED)
        phantom = dataclasses.replace(self.data, funding=load(self.rows, funding_hours=8).funding)
        self.assertEqual(run_backtest(self.spec, phantom, cfg(8)).verdict, REJECTED)

    def test_scoring_interval_must_lie_inside_the_dataset_and_contain_decisions(self):
        self.assertEqual(self.run_with(score_start_ms=START).verdict, NO_RESULT)  # before the first observable decision time
        self.assertEqual(self.run_with(score_end_ms=START + 9 * HOUR).verdict, NO_RESULT)  # extends past the data
        self.assertEqual(self.run_with(score_start_ms=START + HOUR + 1, score_end_ms=START + 2 * HOUR).verdict, NO_RESULT)  # the end is exclusive
        self.assertIn("no decision", self.run_with(score_start_ms=START + HOUR + 1, score_end_ms=START + 2 * HOUR).reasons[0])
        self.assertEqual(self.run_with(score_start_ms=START + 7 * HOUR + 1, score_end_ms=START + 8 * HOUR).verdict, NO_RESULT)

    def test_warm_up_is_required_before_the_first_decision(self):
        spec = doc(entry_long={"gt": [{"sma": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 5}}, {"const": "0"}]})
        early = run_backtest(spec, self.data, cfg(8, start=2))
        self.assertEqual(early.verdict, NO_RESULT)
        self.assertIn("warm-up", early.reasons[0])
        self.assertNotIn("warm-up", " ".join(run_backtest(spec, self.data, cfg(8, start=6)).reasons))

    def test_funding_strategy_needs_requested_and_sufficient_funding(self):
        spec = doc(entry_long={"gt": [{"funding_rate": {"offset": 2}}, {"const": "0"}]})
        absent = run_backtest(spec, self.data, cfg(8))
        self.assertEqual(absent.verdict, NO_RESULT)
        self.assertIn("funding", absent.reasons[0])
        funded = load(self.rows, funding_hours=8)
        # offset 2 needs three records strictly before the first decision time. Only bar 0's decision sees one.
        early = run_backtest(spec, funded, cfg(8, start=1))
        self.assertEqual(early.verdict, NO_RESULT)
        self.assertIn("no zero-fill", early.reasons[0])
        later = run_backtest(spec, funded, cfg(8, start=4))
        self.assertNotIn("no zero-fill", " ".join(later.reasons))
        self.assertGreater(later.decisions, 0)
        offset_zero = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "0"}]})
        self.assertEqual(run_backtest(offset_zero, self.data, cfg(8)).verdict, NO_RESULT)  # offset 0 still reads funding

    def test_funding_cross_needs_the_previous_decision_funding_too(self):
        funded = load(self.rows, funding_hours=8)  # a complete hourly schedule: record i at START + i hours
        # The decision of bar b is at START + (b + 1) hours and sees records 0..b; the previous decision sees 0..b-1.
        # With offset 2 and the first decision at bar 2, the current decision has 3 records but the previous has 2.
        cross = doc(entry_long={"cross_above": [{"funding_rate": {"offset": 2}}, {"const": "0"}]})
        result = run_backtest(cross, funded, cfg(8, start=3))
        self.assertEqual(result.verdict, NO_RESULT)
        self.assertEqual(result.decisions, 0)
        self.assertIn("previous decision", result.reasons[0])
        ok = run_backtest(cross, funded, cfg(8, start=4))  # one decision later both decisions have enough records
        self.assertNotIn("previous decision", " ".join(ok.reasons))
        self.assertGreater(ok.decisions, 0)
        # a funding read that is not under a cross keeps the plain rule and does not demand the previous record
        plain = doc(entry_long={"gt": [{"funding_rate": {"offset": 2}}, {"const": "0"}]})
        self.assertGreater(run_backtest(plain, funded, cfg(8, start=3)).decisions, 0)
        # reached through a named expression, the cross rule still applies
        named = doc(entry_long={"ref": "x"}, define={"x": {"cross_below": [{"funding_rate": {"offset": 2}}, {"const": "1"}]}})
        self.assertEqual(run_backtest(named, funded, cfg(8, start=3)).verdict, NO_RESULT)

    def tampered_funding(self, funding, expected=None):
        funded = load(self.rows, funding_hours=8)
        prov = funded.provenance
        if expected is not None:
            prov = dataclasses.replace(prov, funding_expected=expected, funding_observed=expected)
        return dataclasses.replace(funded, funding=tuple(funding), provenance=prov)

    def test_incomplete_or_misaligned_funding_schedule_is_no_result_when_funding_is_read(self):
        reads = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "-1"}]})  # true whenever it can be read
        base = list(load(self.rows, funding_hours=8).funding)
        good = run_backtest(reads, self.tampered_funding(base), cfg(8, start=2))
        self.assertGreater(good.decisions, 0)
        self.assertGreater(good.counter("entries_filled") + good.counter("entries_rejected"), 0)  # the rule really evaluates true
        cases = {
            "gap inside the interval, provenance still claims 8": (base[:5] + base[6:], None),
            "gap inside the interval, provenance counts rewritten to 7": (base[:5] + base[6:], 7),
            "last record removed": (base[:-1], 7),
            "hour 4 doubled and hour 5 missing": (base[:5] + [eng.FundingRecord(base[4].time_ms + 1, base[4].rate)] + base[6:], None),
            "record shifted into the previous hour": (base[:5] + [eng.FundingRecord(base[5].time_ms - HOUR // 2, base[5].rate)] + base[6:], None),
            "extra record inside hour 0": (base[:1] + [eng.FundingRecord(base[0].time_ms + 1, base[0].rate)] + base[1:], None),
        }
        for label, (funding, expected) in cases.items():
            result = run_backtest(reads, self.tampered_funding(funding, expected), cfg(8, start=2))
            self.assertEqual(result.verdict, NO_RESULT, label)
            self.assertEqual((result.decisions, result.trades, result.simulated_bars), (0, (), 0), label)  # nothing was evaluated
            self.assertEqual((result.counters, result.equity_curve), ((), ()), label)  # the simulation never started
            self.assertIn("funding", result.reasons[0], label)

    def test_funding_completeness_is_only_demanded_when_funding_is_read(self):
        base = list(load(self.rows, funding_hours=8).funding)
        broken = self.tampered_funding(base[:5] + base[6:])
        self.assertGreater(run_backtest(doc(entry_long=ALWAYS), broken, cfg(8, start=2)).decisions, 0)

    def test_arithmetic_or_evaluator_failure_fails_closed(self):
        with patch.object(eng, "evaluate", side_effect=eng.EvalError("x", "boom")):
            result = run_backtest(self.spec, self.data, cfg(8))
        self.assertEqual((result.verdict, result.trades), (NO_RESULT, ()))
        self.assertIn("failed closed", result.reasons[0])

    def assert_rejected(self, spec, data, label, word):
        result = run_backtest(spec, data, cfg(8))
        self.assertEqual(result.verdict, REJECTED, label)
        self.assertIn(word, " ".join(result.reasons), label)
        self.assertEqual((result.decisions, result.trades, result.simulated_bars, result.counters, result.equity_curve), (0, (), 0, (), ()), label)

    def test_bars_must_match_the_declared_candle_timeline(self):
        funded = load(self.rows, funding_hours=8)
        reads = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "-1"}]})
        self.assertNotEqual(run_backtest(reads, funded, cfg(8, start=2)).verdict, REJECTED)  # the untampered baseline is accepted
        bars, prov = funded.bars, funded.provenance

        def shift(bar, ms):
            return dataclasses.replace(bar, close_time_ms=bar.close_time_ms + ms)

        def with_bars(new_bars, **prov_changes):
            return dataclasses.replace(funded, bars=tuple(new_bars), provenance=dataclasses.replace(prov, **prov_changes))

        cases = {
            "one bar shifted by a millisecond": (with_bars(bars[:3] + (shift(bars[3], 1),) + bars[4:]), "bars[3]"),
            "one bar shifted a whole interval later": (with_bars(bars[:5] + (shift(bars[5], HOUR),) + bars[6:]), "dataset observations are invalid"),
            "every bar shifted an hour, provenance unchanged": (with_bars([shift(b, HOUR) for b in bars]), "bars[0]"),
            "a bar missing, provenance counts unchanged": (with_bars(bars[:3] + bars[4:]), "candle counts disagree"),
            "a bar missing, provenance counts rewritten to match": (with_bars(bars[:3] + bars[4:], candles_expected=7, candles_observed=7), "candle counts disagree"),
            "a bar missing, range rewritten to match": (with_bars(bars[:3] + bars[4:], candles_expected=7, candles_observed=7, end_ms=prov.end_ms - HOUR), "bars[3]"),
            "a bar duplicated": (with_bars(bars[:3] + bars[2:3] + bars[3:]), "dataset observations are invalid"),
            "a duplicated bar replacing the last one": (with_bars(bars[:7] + bars[6:7]), "dataset observations are invalid"),
            "interval declared as 30m": (with_bars(bars, interval="30m"), "candle counts disagree"),
            "interval declared as 4h": (with_bars(bars, interval="4h"), ""),
            "unsupported interval": (with_bars(bars, interval="7h"), "interval"),
            "interval not a string": (with_bars(bars, interval=["1h"]), "interval"),
            "range moved an hour, same length": (with_bars(bars, start_ms=prov.start_ms + HOUR, end_ms=prov.end_ms + HOUR), "bars[0]"),
            "range start not on a candle boundary": (with_bars(bars, start_ms=prov.start_ms + 1), "boundaries"),
            "range end before start": (with_bars(bars, end_ms=prov.start_ms), "boundaries"),
            "range bounds not integers": (with_bars(bars, start_ms=str(prov.start_ms)), "boundaries"),
            "candles_expected disagrees": (with_bars(bars, candles_expected=9), "candle counts disagree"),
            "candles_observed disagrees": (with_bars(bars, candles_observed=7), "candle counts disagree"),
            "candle counts are bools": (with_bars(bars, candles_expected=True, candles_observed=True), "candle counts disagree"),
        }
        for label, (data, word) in cases.items():
            self.assert_rejected(reads, data, label, word)
            self.assert_rejected(self.spec, data, label + " (strategy without funding)", word)

    def test_funding_that_matches_provenance_but_not_the_bars_is_rejected(self):
        funded = load(self.rows, funding_hours=8)
        reads = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "-1"}]})
        prov = dataclasses.replace(funded.provenance, start_ms=funded.provenance.start_ms + HOUR, end_ms=funded.provenance.end_ms + HOUR)
        moved = tuple(eng.FundingRecord(r.time_ms + HOUR, r.rate) for r in funded.funding)
        data = dataclasses.replace(funded, funding=moved, provenance=prov)
        # The funding schedule is complete for the declared range, so only the candle timeline can catch this.
        self.assertIsNone(eng._Sim(reads, data, cfg(8, start=2)).funding_schedule_problem())
        self.assert_rejected(reads, data, "funding and range agree with each other but not with the bars", "bars[0]")

    def test_empty_funding_when_requested_is_no_result_not_rejected(self):
        funded = load(self.rows, funding_hours=8)
        empty = dataclasses.replace(funded, funding=())
        reads = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "-1"}]})
        result = run_backtest(reads, empty, cfg(8, start=2))
        self.assertEqual(result.verdict, NO_RESULT)  # the approved missing-data rule, not an inconsistent dataset
        self.assertIn("funding counts disagree", result.reasons[0])
        self.assertEqual((result.decisions, result.trades, result.counters, result.equity_curve), (0, (), (), ()))
        # empty funding with provenance rewritten to say nothing was observed is still NO RESULT
        zero = dataclasses.replace(empty, provenance=dataclasses.replace(funded.provenance, funding_expected=0, funding_observed=0))
        self.assertEqual(run_backtest(reads, zero, cfg(8, start=2)).verdict, NO_RESULT)
        # a strategy that never reads funding_rate is unaffected by the missing observations
        self.assertGreater(run_backtest(doc(entry_long=ALWAYS), empty, cfg(8, start=2)).decisions, 0)
        # records present although funding was not requested stays an inconsistent dataset
        contradictory = dataclasses.replace(funded, provenance=dataclasses.replace(funded.provenance, funding_requested=False, funding_expected=None, funding_observed=None))
        self.assert_rejected(reads, contradictory, "funding present, not requested", "not requested")

    def test_funding_metadata_types_fail_closed(self):
        reads = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "-1"}]})
        funded = load(self.rows, funding_hours=8)
        bare = load(self.rows)
        self.assertIsNone(bare.provenance.funding_expected)  # the loader's canonical absent form
        for spec in (reads, self.spec):  # canonical datasets stay accepted, with and without funding
            self.assertNotEqual(run_backtest(spec, funded, cfg(8, start=2)).verdict, REJECTED)
            self.assertNotEqual(run_backtest(spec, bare, cfg(8, start=2)).verdict, REJECTED)

        def with_prov(data, **changes):
            return dataclasses.replace(data, provenance=dataclasses.replace(data.provenance, **changes))

        cases = {
            "funding_requested is the string 'yes'": (with_prov(funded, funding_requested="yes"), "funding_requested"),
            "funding_requested is the int 1": (with_prov(funded, funding_requested=1), "funding_requested"),
            "funding_requested is None": (with_prov(funded, funding_requested=None), "funding_requested"),
            "absent series with requested=0 (int)": (with_prov(bare, funding_requested=0), "funding_requested"),
            "requested, counts are bools": (with_prov(funded, funding_expected=True, funding_observed=True), "non-negative integers"),
            "requested, expected is a bool only": (with_prov(funded, funding_expected=True), "non-negative integers"),
            "requested, counts are strings": (with_prov(funded, funding_expected="8", funding_observed="8"), "non-negative integers"),
            "requested, counts are None": (with_prov(funded, funding_expected=None, funding_observed=None), "non-negative integers"),
            "requested, counts are negative": (with_prov(funded, funding_expected=-8, funding_observed=-8), "non-negative integers"),
            "requested, counts are floats": (with_prov(funded, funding_expected=8.0, funding_observed=8.0), "non-negative integers"),
            "not requested, expected is 0": (with_prov(bare, funding_expected=0), "must be None"),
            "not requested, observed is 0": (with_prov(bare, funding_observed=0), "must be None"),
            "not requested, observed is False": (with_prov(bare, funding_observed=False), "must be None"),
            "not requested, both counts set": (with_prov(bare, funding_expected=8, funding_observed=8), "must be None"),
        }
        for label, (data, word) in cases.items():
            self.assert_rejected(reads, data, label, word)
            self.assert_rejected(self.spec, data, label + " (strategy without funding)", word)

        # A bool equals the int 1, so equality alone would accept it; the type check runs first. (A hourly
        # count of 1 cannot be built with two or more hourly bars, so this is pinned on the helper too.)
        self.assertFalse(eng._is_int(True))
        self.assertTrue(eng._is_int(1))
        # well-typed but wrong counts remain NO RESULT, not REJECTED
        wrong = with_prov(funded, funding_expected=7, funding_observed=7)
        self.assertEqual(run_backtest(reads, wrong, cfg(8, start=2)).verdict, NO_RESULT)
        # absent funding with a strategy that reads it is NO RESULT; one that does not is unaffected
        self.assertEqual(run_backtest(reads, bare, cfg(8, start=2)).verdict, NO_RESULT)
        self.assertGreater(run_backtest(doc(entry_long=ALWAYS), bare, cfg(8, start=2)).decisions, 0)

    def test_dataset_source_is_part_of_the_engine_identity(self):
        result = run_backtest(self.spec, self.data, cfg(8))
        names = {name for name, _ in result.engine_source_files}
        self.assertIn("backtest/dataset.py", names)
        self.assertIn("dataset_core.py", names)  # consumed through dataset.py, so part of the identity (11.11)
        self.assertNotIn("backtest/runstore.py", names)  # storage is a separate identity

    def test_no_result_never_returns_edge_metrics_as_a_verdict(self):
        result = run_backtest(self.spec, self.data, cfg(8))
        self.assertNotIn(result.verdict, ("PASS", EXPLORATORY))


class NoLookAheadTest(unittest.TestCase):
    def test_every_decision_sees_only_bars_closed_before_its_decision_time(self):
        rows = [(100 + i % 5, 106, 94, 100 + (i * 3) % 7) for i in range(30)]
        spec = doc(entry_long={"cross_above": [{"bar": {"field": "close", "offset": 0}}, {"sma": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 3}}]},
                   exit={"lt": [{"bar": {"field": "close", "offset": 0}}, {"const": "100"}]})
        with patch.object(eng, "evaluate", wraps=eng.evaluate) as spy:
            result = run_backtest(spec, load(rows), cfg(30, start=5))
        self.assertGreater(len(spy.call_args_list), 20)
        for call in spy.call_args_list:
            ctx = call.args[1]
            self.assertEqual(ctx.bars[ctx.index].close_time_ms + 1, ctx.decision_time_ms)
            self.assertEqual(len(ctx.bars), ctx.index + 1)  # nothing after the decision bar is supplied
            self.assertTrue(all(b.close_time_ms < ctx.decision_time_ms for b in ctx.bars))
            self.assertTrue(all(f.time_ms < ctx.decision_time_ms for f in ctx.funding))
        for trade in result.trades:
            self.assertGreater(trade.entry_bar_index, trade.decision_index)  # never the decision bar itself
            self.assertEqual(trade.entry_reference, D(rows[trade.entry_bar_index][0]))  # next open, not the decision close
            self.assertEqual(trade.entry_open_time_ms, START + trade.entry_bar_index * HOUR)

    def test_changing_future_bars_never_changes_earlier_decisions_or_fills(self):
        base = [FLAT, FLAT, (100, 111, 99, 110), (110, 112, 109, 111), (111, 112, 109, 111), (111, 112, 109, 111), (111, 112, 109, 111), (111, 112, 109, 111)]
        spec = doc(entry_long=close_is(110), stop={"percent": "5"})
        a = run_backtest(spec, load(base), cfg(8))
        altered = base[:5] + [(50, 200, 1, 150)] * 3  # only bars after index 4 change
        b = run_backtest(spec, load(altered), cfg(8))
        (later,) = b.trades  # the altered future closes the position, but only after the same entry
        self.assertEqual((a.open_position.entry_bar_index, a.open_position.entry_price), (later.entry_bar_index, later.entry_price))
        self.assertEqual(a.equity_curve[:4], b.equity_curve[:4])  # marked equity through bar 4 is identical
        self.assertEqual(a.counter("decisions"), b.counter("decisions"))

    def test_same_bar_fill_is_impossible_even_when_the_decision_bar_has_a_perfect_price(self):
        rows = [FLAT, FLAT, (100, 130, 99, 110), (110, 111, 109, 110), (110, 111, 109, 110), (110, 111, 109, 110)]
        result = run_backtest(doc(entry_long=close_is(110), take_profit={"percent": "5"}), load(rows), cfg(len(rows), slip="0"))
        # Bar 2 reached 130, but the order was only decided at its close. Bar 3 never touches the target.
        self.assertEqual(result.trades, ())
        self.assertEqual(result.open_position.entry_bar_index, 3)

    def test_sliced_evaluator_context_matches_a_full_history_evaluation(self):
        rows = [(100 + (i * 7) % 11, 112 + i % 3, 90 - i % 4, 100 + (i * 5) % 13) for i in range(60)]
        close = {"bar": {"field": "close", "offset": 0}}
        spec = doc(entry_long={"and": [{"cross_above": [close, {"ema": {"of": close, "window": 4}}]},
                                       {"gt": [{"atr": {"window": 3}}, {"const": "1"}]},
                                       {"gt": [{"funding_rate": {"offset": 2}}, {"const": "0"}]}]},
                   entry_short={"cross_below": [close, {"sma": {"of": close, "window": 6}}]},
                   exit={"lt": [{"highest": {"of": close, "window": 5}}, {"const": "0"}]})
        data = load(rows, funding_hours=60)
        checked = []

        eng_evaluate = eng.evaluate

        def compare(spec_arg, ctx):
            i = (ctx.decision_time_ms - data.bars[0].close_time_ms - 1) // HOUR
            full = EvalContext(data.bars[:i + 1], data.funding, i, ctx.decision_time_ms)
            got, want = eng_evaluate(spec_arg, ctx), evaluate(spec_arg, full)
            self.assertEqual((got.entry_long, got.entry_short, got.exit), (want.entry_long, want.entry_short, want.exit), i)
            checked.append(i)
            return got

        with patch.object(eng, "evaluate", compare):
            run_backtest(spec, data, cfg(60, start=10))
        self.assertEqual(checked, list(range(10 - 1, 59)))


class DeterminismAndImmutabilityTest(unittest.TestCase):
    def setUp(self):
        self.rows = [(100 + (i * 7) % 11, 120, 80, 100 + (i * 5) % 13) for i in range(120)]
        self.spec = doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 0}}, {"const": "105"}]},
                        exit=BARS_GE_1, stop={"percent": "20"}, sizing={"fixed_fraction_equity": "0.5"})

    def test_identical_inputs_replay_to_identical_results_and_reports(self):
        first = run_backtest(self.spec, load(self.rows), cfg(120))
        rebuilt = doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 0}}, {"const": "105"}]},
                      exit=BARS_GE_1, stop={"percent": "20"}, sizing={"fixed_fraction_equity": "0.5"})
        second = run_backtest(rebuilt, load(self.rows), cfg(120))
        self.assertEqual(first, second)
        self.assertEqual(eng.render_report(first), eng.render_report(second))
        self.assertEqual(first.strategy_sha256, second.strategy_sha256)
        self.assertGreaterEqual(len(first.trades), 1)

    def test_inputs_are_not_mutated_and_results_are_frozen(self):
        data = load(self.rows, funding_hours=120)
        before = (data.bars, data.funding, data.provenance, eng._canonical(self.spec))
        first = run_backtest(self.spec, data, cfg(120))
        run_backtest(self.spec, data, cfg(120))
        self.assertEqual(before, (data.bars, data.funding, data.provenance, eng._canonical(self.spec)))
        for target, attribute in ((first, "verdict"), (first.trades[0], "net_pnl"), (data, "bars"), (self.spec, "name"), (cfg(120), "initial_equity")):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(target, attribute, None)
        for container in (first.trades, first.metrics, first.counters, first.equity_curve, first.limitations, first.reasons):
            self.assertIsInstance(container, tuple)

    def test_runs_share_no_state(self):
        data = load(self.rows)
        alone = run_backtest(self.spec, data, cfg(120))
        run_backtest(self.spec, data, cfg(60))
        self.assertEqual(alone, run_backtest(self.spec, data, cfg(120)))

    def test_config_changes_change_results_and_identity(self):
        data = load(self.rows)
        base = run_backtest(self.spec, data, cfg(120))
        costly = run_backtest(self.spec, data, cfg(120, fee="50"))
        self.assertNotEqual(base.config_sha256, costly.config_sha256)
        self.assertLess(costly.metric("realised_net_pnl"), base.metric("realised_net_pnl"))
        other = run_backtest(doc(entry_long=ALWAYS), data, cfg(120))
        self.assertNotEqual(base.strategy_sha256, other.strategy_sha256)

    def test_config_hash_covers_full_decimals_beyond_the_display_truncation(self):
        data = load(self.rows)
        prefix = "10." + "0" * 80  # str() is longer than the 80 character display limit
        first = dataclasses.replace(cfg(120), taker_fee_bps=D(prefix + "1"))
        second = dataclasses.replace(cfg(120), taker_fee_bps=D(prefix + "2"))
        a, b = run_backtest(self.spec, data, first), run_backtest(self.spec, data, second)
        self.assertIsNotNone(a.config_sha256)
        self.assertNotEqual(a.config_sha256, b.config_sha256)
        # The result carries the full effective config, never a shortened display form (issue #11 item 9).
        self.assertEqual(dict(a.config)["taker_fee_bps"], str(first.taker_fee_bps))
        self.assertEqual(dict(b.config)["taker_fee_bps"], str(second.taker_fee_bps))
        self.assertNotEqual(a.config, b.config)
        self.assertNotIn("...", dict(a.config)["taker_fee_bps"])


class VerdictAndEvidenceTest(unittest.TestCase):
    def churn(self, bars):
        rows = [(100, 101, 99, 100)] * bars
        spec = doc(entry_long=ALWAYS, exit=BARS_GE_1, stop={"percent": "50"}, sizing={"fixed_notional": "1000"})
        return run_backtest(spec, load(rows), cfg(bars, slip="5", fee="5"))

    def test_thirty_completed_trades_is_exploratory_even_when_net_pnl_is_negative(self):
        result = self.churn(140)
        self.assertGreaterEqual(result.metric("completed_trades"), 30)
        self.assertLess(result.metric("realised_net_pnl"), 0)  # flat prices, so only costs
        self.assertEqual(result.verdict, EXPLORATORY)
        self.assertNotEqual(result.verdict, REJECTED)
        self.assertIn("PASS is unavailable", result.reasons[0])
        self.assertFalse(result.metric("oos_100_trade_threshold_evaluated"))
        self.assertEqual(result.metric("folds"), 1)
        self.assertEqual(result.metric("win_rate"), 0)

    def test_fewer_than_thirty_completed_trades_is_no_result(self):
        for bars in (20, 60):
            result = self.churn(bars)
            self.assertLess(result.metric("completed_trades"), 30)
            self.assertEqual(result.verdict, NO_RESULT)
        threshold = next(b for b in range(60, 140) if self.churn(b).metric("completed_trades") >= 30)
        self.assertEqual(self.churn(threshold - 1).metric("completed_trades"), 29)
        self.assertEqual((self.churn(threshold - 1).verdict, self.churn(threshold).verdict), (NO_RESULT, EXPLORATORY))

    def test_no_run_can_reach_pass(self):
        self.assertNotEqual(self.churn(300).verdict, "PASS")
        self.assertNotIn("PASS", (NO_RESULT, EXPLORATORY, REJECTED))

    def test_realised_and_unrealised_results_are_reported_separately_with_drawdown(self):
        rows = [FLAT, FLAT, (100, 111, 99, 110), (110, 111, 109, 110), (110, 111, 80, 90), (90, 91, 70, 75), (75, 76, 70, 75)]
        spec = doc(entry_long=close_is(110), stop={"percent": "50"})
        result = run_backtest(spec, load(rows), cfg(len(rows), slip="0", fee="0"))
        self.assertEqual(result.metric("realised_net_pnl"), 0)
        assert_close(self, result.metric("unrealised_mtm_pnl"), F(1000) / 110 * (75 - 110))
        curve = [e for _, e in result.equity_curve]
        self.assertEqual(curve[0], D(10000))
        assert_close(self, result.metric("max_drawdown_abs"), F(10000) - F(min(curve)))
        self.assertGreater(result.metric("max_drawdown_fraction"), 0)

    def test_evidence_identity_and_limitations_are_recorded(self):
        data = load([FLAT] * 6)
        result = run_backtest(doc(entry_long=ALWAYS), data, cfg(6))
        self.assertEqual(result.manifest_sha256, data.provenance.manifest_sha256)
        self.assertEqual(len(result.strategy_sha256), 64)
        self.assertEqual(len(result.engine_source_sha256), 64)
        self.assertEqual(tuple(name for name, _ in result.engine_source_files), eng.ENGINE_SOURCE_PATHS)
        self.assertEqual(dict(result.config)["taker_fee_bps"], "10")
        self.assertEqual(dict(result.runtime)["python_version"], sys.version.split()[0])
        self.assertIn("funding cash flow not modelled", " ".join(result.limitations).lower())
        self.assertIn("G-7 is not fully satisfied", " ".join(result.limitations))
        self.assertIn("follow-up", result.g7_status)
        json.loads(result.strategy_content)
        report = eng.render_report(result)
        self.assertTrue(report.endswith(eng.REPORT_FOOTER))
        self.assertIn("funding cash flow", report.lower())

    def test_unreadable_engine_source_fails_closed(self):
        with patch.object(eng, "_engine_sources", side_effect=OSError("gone")):
            result = run_backtest(doc(entry_long=ALWAYS), load([FLAT] * 6), cfg(6))
        self.assertEqual(result.verdict, NO_RESULT)
        self.assertIsNone(result.engine_source_sha256)

    def test_funding_is_a_signal_only_and_never_a_cash_flow(self):
        rows = [FLAT] * 10
        spec = doc(entry_long={"gt": [{"funding_rate": {"offset": 0}}, {"const": "0"}]}, stop={"percent": "50"})
        with_funding = run_backtest(spec, load(rows, funding_hours=10), cfg(10, slip="0", fee="0", start=2))
        self.assertEqual(with_funding.metric("funding_cash_flow"), "not modelled")
        self.assertEqual(with_funding.metric("ending_cash_equity"), D(10000))
        self.assertEqual(with_funding.metric("unrealised_mtm_pnl"), 0)


class OfflineBoundaryTest(unittest.TestCase):
    FORBIDDEN_MODULES = ("socket", "ssl", "http", "http.client", "urllib.request", "urllib.error", "subprocess",
                         "cli_contract", "research_dataset", "requests", "hyperliquid", "eth_account", "web3")

    def test_importing_the_engine_loads_no_network_modules(self):
        code = ("import sys; sys.path.insert(0, %r); import backtest.engine; "
                "bad = [m for m in %r if m in sys.modules]; "
                "print(','.join(bad)); sys.exit(1 if bad else 0)") % (HERE, self.FORBIDDEN_MODULES)
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_run_makes_no_network_process_or_environment_access(self):
        data = load([FLAT] * 8)

        def blocked(*args, **kwargs):
            raise AssertionError("network or process access attempted")
        with patch.object(socket, "socket", blocked), patch.object(socket, "create_connection", blocked), \
                patch.object(socket, "getaddrinfo", blocked), patch.object(subprocess, "Popen", blocked), \
                patch.object(os, "system", blocked), patch.dict(os.environ, {}, clear=True):
            result = run_backtest(doc(entry_long=ALWAYS), data, cfg(8))
        self.assertEqual(result.decisions, 7)

    def test_source_has_no_forbidden_capabilities(self):
        banned_imports = {"socket", "ssl", "http", "urllib", "urllib.parse", "urllib.request", "urllib.error", "subprocess", "requests",
                          "importlib", "ctypes", "pickle", "marshal", "shelve", "cli_contract", "research_dataset", "os", "random",
                          "time", "datetime", "secrets", "dataset_core", "platform"}
        banned_names = {"eval", "exec", "compile", "__import__", "getenv", "environ", "system", "popen", "float", "random", "time"}
        tree = ast.parse((Path(HERE) / "backtest" / "engine.py").read_text())
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) else []
            for name in names:
                self.assertNotIn(name, banned_imports)
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, banned_names)
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, banned_names - {"time", "compile"})

    def test_engine_exceptions_to_the_package_guards_stay_narrow(self):
        tree = ast.parse((Path(HERE) / "backtest" / "engine.py").read_text())
        imported = {(n.module if isinstance(n, ast.ImportFrom) else a.name).split(".")[0]
                    for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in (getattr(n, "names", None) or [None])}
        self.assertEqual(imported, {"hashlib", "json", "re", "sys", "bisect", "dataclasses", "decimal", "pathlib", "typing", "backtest"})
        reads = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "read_bytes"]
        self.assertEqual(len(reads), 1)  # only the explicit manifests are read, one call site
        self.assertEqual(eng.LEGACY_SOURCE_FILES, ("engine.py", "evaluator.py", "dsl.py", "dataset.py"))  # v1 never changes

    def test_result_has_no_order_or_authority_surface(self):
        names = {f.name for cls in (eng.BacktestResult, eng.Trade, eng.OpenPosition, eng.RunConfig) for f in dataclasses.fields(cls)}
        for word in ("api", "key", "wallet", "secret", "approve", "ticket", "endpoint", "testnet", "mainnet", "live"):
            self.assertFalse([n for n in names if word in n.lower()], word)
        self.assertFalse(hasattr(eng, "place_order"))


def local_closure(root, start):
    """Transitive closure of local (scripts/-relative) modules imported from `start`, found by AST.

    A static guard against a silently omitted dependency. It does NOT see dynamic imports, imports inside
    strings, or code reached any other way; the package AST guards separately ban importlib, __import__ and
    exec. It is a drift check, not proof that the manifest is complete.
    """
    root, seen, todo = Path(root), set(), [start]
    while todo:
        rel = todo.pop()
        if rel in seen:
            continue
        seen.add(rel)
        for node in ast.walk(ast.parse((root / rel).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                targets = [(a.name, []) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                targets = [(node.module or "", [a.name for a in node.names])]
            else:
                continue
            for module, names in targets:
                parts = module.split(".")
                if parts[0] == "backtest":
                    todo.append("backtest/__init__.py")
                    if len(parts) > 1:
                        todo.append("backtest/" + parts[1] + ".py")
                    else:
                        todo += [f"backtest/{n}.py" for n in names if (root / "backtest" / f"{n}.py").is_file()]
                elif (root / (parts[0] + ".py")).is_file():
                    todo.append(parts[0] + ".py")
    return seen


class SourceIdentityTest(unittest.TestCase):
    """docs/STAGE1_DECISIONS.md 11.11. Offline, synthetic. Hashes are bookkeeping, not tamper-proofing."""
    H = "a" * 64

    def tweak(self, target):
        original = Path.read_bytes

        def read_bytes(path):
            data = original(path)
            return data + b" " if path.name == target.rsplit("/", 1)[-1] and str(path).endswith(target) else data
        return patch.object(Path, "read_bytes", read_bytes)

    def digests(self):
        entries, engine = eng._engine_sources()
        _, loader = eng.loader_sources(entries)
        _, storage = eng.storage_sources()
        return dict(entries), engine, loader, storage

    def test_manifest_matches_the_real_import_closure(self):
        self.assertEqual(local_closure(HERE, "backtest/engine.py"), set(eng.ENGINE_SOURCE_PATHS))
        self.assertEqual(local_closure(HERE, "backtest/runstore.py") - {"backtest/runstore.py"}, set(eng.ENGINE_SOURCE_PATHS))
        self.assertTrue(set(eng.LOADER_SOURCE_PATHS) <= set(eng.ENGINE_SOURCE_PATHS))
        self.assertFalse(set(eng.STORAGE_SOURCE_PATHS) & set(eng.ENGINE_SOURCE_PATHS))
        self.assertEqual(list(eng.ENGINE_SOURCE_PATHS), sorted(eng.ENGINE_SOURCE_PATHS))

    def test_a_new_or_transitive_local_import_is_not_silently_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "backtest").mkdir()
            (root / "backtest" / "__init__.py").write_text("")
            (root / "backtest" / "engine.py").write_text("from backtest.dataset import x\n")
            (root / "backtest" / "dataset.py").write_text("import dataset_core as core\nfrom backtest import helper\n")
            (root / "backtest" / "helper.py").write_text("import hidden\n")
            (root / "dataset_core.py").write_text("")
            (root / "hidden.py").write_text("")
            found = local_closure(root, "backtest/engine.py")
        self.assertEqual(found, {"backtest/__init__.py", "backtest/engine.py", "backtest/dataset.py", "dataset_core.py",
                                 "backtest/helper.py", "hidden.py"})
        self.assertNotEqual(found, set(eng.ENGINE_SOURCE_PATHS))  # the manifest check would fail

    def test_one_byte_change_moves_exactly_the_covering_identities(self):
        base_files, engine, loader, storage = self.digests()
        for path in eng.ENGINE_SOURCE_PATHS:
            with self.tweak(path):
                files, e, l, s = self.digests()
            self.assertEqual([p for p in files if files[p] != base_files[p]], [path])
            self.assertNotEqual(e, engine, path)
            self.assertEqual(l != loader, path in eng.LOADER_SOURCE_PATHS, path)
            self.assertEqual(s, storage, path)  # storage is not affected by computation sources
        with self.tweak("backtest/runstore.py"):  # a storage-only change
            files, e, l, s = self.digests()
        self.assertEqual((files, e, l), (base_files, engine, loader))
        self.assertNotEqual(s, storage)

    def test_dataset_core_change_changes_the_loader_identity_and_the_run_record_fields(self):
        _, _, loader, _ = self.digests()
        with self.tweak("dataset_core.py"):
            result = run_backtest(doc(entry_long=ALWAYS), load([FLAT] * 8), cfg(8))
        self.assertNotEqual(eng.loader_sources(result.engine_source_files)[1], loader)

    def test_entries_are_validated_never_normalised(self):
        h = self.H
        good = [("a.py", h), ("b/c.py", h)]
        self.assertEqual(eng.check_source_entries(good), tuple(good))
        bad = [[("./a.py", h)], [("a//b.py", h)], [("../a.py", h)], [("/a.py", h)], [("a\\b.py", h)], [("A.py", h)],
               [("\u00e9.py", h)], [("a.txt", h)], [("a.py/", h)], [("a b.py", h)], [("", h)], [("a.py", "A" * 64)], [("a.py", "a" * 63)],
               [("a.py", h), ("a.py", h)], [("b.py", h), ("a.py", h)], [("a.py",)], [("a.py", h, h)], [("a.py", 1)], [None], ["a.py"]]
        for entries in bad:
            with self.assertRaises(ValueError, msg=str(entries)):
                eng.check_source_entries(entries)
            with self.assertRaises(ValueError, msg=str(entries)):
                eng.source_manifest_digest(eng.ENGINE_SCHEME, entries)

    def test_digest_is_domain_separated_length_prefixed_and_matches_the_documented_preimage(self):
        entries = (("backtest/a.py", self.H), ("z.py", "b" * 64))
        text = "hypergrok.engine-source.v2\n" + f"13:backtest/a.py {self.H}\n" + f"4:z.py {'b' * 64}\n"
        self.assertEqual(eng.source_manifest_digest(eng.ENGINE_SCHEME, entries), eng._sha256(text))
        schemes = {eng.source_manifest_digest(s, entries) for s in (eng.ENGINE_SCHEME, eng.LOADER_SCHEME, eng.STORAGE_SCHEME, "x.v3")}
        self.assertEqual(len(schemes), 4)
        self.assertNotEqual(eng.legacy_source_digest(entries), eng.source_manifest_digest(eng.ENGINE_SCHEME, entries))
        self.assertNotIn(eng.source_manifest_digest(eng.ENGINE_SCHEME, entries), text)  # no self-reference

    def test_legacy_v1_formula_is_unchanged(self):
        entries = (("engine.py", "326e8d98f6b3036fa87c47fda477bb413ad59af06be563450169499a884d62c3"),
                   ("evaluator.py", "e6aec2c4e2f765bfbe494489ceebddf25f354f47c23a9cf8d8e0dabca2b8c457"),
                   ("dsl.py", "0a041caa2e12ee3d222e9ed47cd862679eb2d64ad399da2e0c2300029e5824b9"),
                   ("dataset.py", "0e4ea2804ef3d87a9c82ec1968c1e8c99b541870847c9df55ff55af685eb6ed2"))
        self.assertEqual(eng.legacy_source_digest(entries), "0b26de18fe01b63ec2b2942a27039aa037cac261da93c1d1461a9850e80f7c1a")  # unsorted order, as written

    def test_missing_unreadable_symlinked_or_noncanonical_sources_fail_closed(self):
        with patch.object(Path, "read_bytes", side_effect=FileNotFoundError("gone")):
            with self.assertRaises(OSError):
                eng._engine_sources()
            result = run_backtest(doc(entry_long=ALWAYS), load([FLAT] * 8), cfg(8))
        self.assertIsNone(result.engine_source_sha256)
        self.assertEqual(result.engine_source_files, ())
        self.assertEqual(result.verdict, NO_RESULT)
        original = Path.resolve

        def resolve(path, *args, **kwargs):  # as if backtest/dsl.py were a symlink to elsewhere
            return Path("/elsewhere/dsl.py") if path.name == "dsl.py" else original(path, *args, **kwargs)
        with patch.object(Path, "resolve", resolve):
            with self.assertRaises(OSError):
                eng.read_source_entries(("backtest/dsl.py",))
        for rel in ("../x.py", "/etc/passwd", "backtest/../dsl.py", "a\\b.py", "nofile"):
            with self.assertRaises(OSError):
                eng.read_source_entries((rel,))
        with self.assertRaises(OSError):
            eng.read_source_entries(("backtest/does_not_exist.py",))

    def test_non_regular_symlinked_malformed_and_duplicate_sources_are_refused_without_reading(self):
        import signal
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "backtest").mkdir()
            (root / "real").mkdir()
            (root / "real" / "inner.py").write_text("x = 1\n")
            (root / "good.py").write_text("x = 1\n")
            (root / "target.py").write_text("x = 1\n")
            os.symlink(root / "target.py", root / "link.py")
            os.symlink(root / "real", root / "linkdir")
            os.symlink(root / "nowhere.py", root / "dangling.py")
            (root / "isdir.py").mkdir()
            fifo = hasattr(os, "mkfifo")
            if fifo:
                os.mkfifo(root / "fifo.py")
            fake = str(root / "backtest" / "engine.py")
            alarm = hasattr(signal, "alarm")
            if alarm:
                signal.signal(signal.SIGALRM, lambda *a: (_ for _ in ()).throw(AssertionError("source read hung")))
                signal.alarm(10)
            try:
                with patch.object(eng, "__file__", fake):
                    self.assertEqual([p for p, _ in eng.read_source_entries(("good.py",))], ["good.py"])
                    refused = ["link.py", "linkdir/inner.py", "dangling.py", "isdir.py", "missing.py"] + (["fifo.py"] if fifo else [])
                    for rel in refused:
                        with self.subTest(rel):
                            with self.assertRaises(OSError) as ctx:
                                eng.read_source_entries((rel,))
                            self.assertNotIn(tmp, str(ctx.exception))  # no absolute local path leaks
                    with patch.object(Path, "read_bytes", side_effect=AssertionError("must not read")):
                        for rel in ("link.py", "isdir.py") + (("fifo.py",) if fifo else ()):
                            with self.assertRaises(OSError):
                                eng.read_source_entries((rel,))
                    for bad in (("Good.py",), ("a//b.py",), ("./good.py",), ("good.PY",), ("\u00e9.py",), (1,), ("",)):
                        with self.subTest(bad):
                            with self.assertRaises(OSError):
                                eng.read_source_entries(bad)
                    with self.assertRaises((OSError, ValueError)):
                        eng.read_source_entries(("good.py", "good.py"))  # duplicate path
            finally:
                if alarm:
                    signal.alarm(0)

    def test_engine_results_are_stable_across_repeated_runs(self):
        a = run_backtest(doc(entry_long=ALWAYS), load([FLAT] * 8), cfg(8))
        b = run_backtest(doc(entry_long=ALWAYS), load([FLAT] * 8), cfg(8))
        self.assertEqual((a.engine_source_files, a.engine_source_sha256), (b.engine_source_files, b.engine_source_sha256))
        self.assertEqual(a.engine_version, eng.ENGINE_VERSION)


if __name__ == "__main__":
    unittest.main()
