"""Offline tests for the Stage 1 DSL v1 evaluator. Synthetic fixtures only.

The fixtures show arithmetic. They are not strategies, signals or recommendations.
"""
import dataclasses
import json
import os
import sys
import unittest
from decimal import Decimal as D

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import evaluator as ev  # noqa: E402
from backtest.dsl import Node, parse_strategy  # noqa: E402
from backtest.evaluator import (  # noqa: E402
    Bar, EvalContext, EvalError, FundingRecord, StateObs, evaluate, evaluate_value,
)

BASE = parse_strategy(json.dumps({
    "dsl_version": 1, "name": "fixture",
    "entry_long": {"gt": [{"bar": {"field": "close", "offset": 0}}, {"const": 1}]},
    "stop": {"percent": "2"}, "sizing": {"fixed_notional": "1000"},
}))
STEP = 60_000


def N(op, *operands, **params):
    return Node(op, operands=tuple(operands), params=tuple(params.items()))


def C(value):
    return N("const", value=D(value))


def B(name="close", offset=0):
    return N("bar", field=name, offset=offset)


def bars_of(closes, **others):
    """Bars from a list of closes (None = missing). `others` maps field -> list."""
    out = []
    for i, c in enumerate(closes):
        kw = {k: (None if v[i] is None else D(v[i])) for k, v in others.items()}
        out.append(Bar((i + 1) * STEP, close=None if c is None else D(c), **kw))
    return tuple(out)


def ctx_for(bars, index=None, funding=(), states=()):
    index = len(bars) - 1 if index is None else index
    return EvalContext(bars, tuple(funding), index, bars[index].close_time_ms + 1, tuple(states))


def val(node, closes, index=None, **kw):
    return evaluate_value(BASE, node, ctx_for(bars_of(closes), index, **kw))


def full(node, bars, index, **kw):
    return evaluate_value(BASE, node, ctx_for(bars, index, **kw))


class Leaves(unittest.TestCase):
    def test_const_and_bar_fields(self):
        bars = (Bar(1000, D("1"), D("4"), D("0.5"), D("3"), D("9")),)
        for name, want in (("open", "1"), ("high", "4"), ("low", "0.5"), ("close", "3"), ("volume", "9")):
            self.assertEqual(full(B(name), bars, 0), D(want))
        self.assertEqual(full(C("0.1"), bars, 0), D("0.1"))

    def test_bar_offsets(self):
        closes = ["1", "2", "3"]
        self.assertEqual(val(B("close", 0), closes), D(3))
        self.assertEqual(val(B("close", 2), closes), D(1))
        self.assertIsNone(val(B("close", 3), closes))
        self.assertIsNone(val(B("close", 200), closes))
        self.assertIsNone(val(B("close", 0), ["1", None]))
        self.assertIsNone(val(B("open", 0), closes))  # field not supplied

    def test_negative_offset_rejected(self):
        with self.assertRaises(EvalError):
            val(B("close", -1), ["1"])

    def test_no_future_bar_is_read(self):
        node = N("sma", B(), window=3)
        closes = ["1", "2", "3", "4", "5", "6"]
        whole = val(node, closes, index=3)
        truncated = val(node, closes[:4], index=3)
        poisoned = val(node, closes[:4] + ["1000000", "-5"], index=3)
        self.assertEqual(whole, D(3))
        self.assertEqual(truncated, whole)
        self.assertEqual(poisoned, whole)
        cross = N("cross_above", B(), C(2))
        self.assertEqual(val(cross, closes, index=2), val(cross, closes[:3] + ["0"], index=2))


class Indicators(unittest.TestCase):
    CLOSES = ["10", "11", "13", "12", "15"]

    def test_sma(self):
        node = N("sma", B(), window=3)
        self.assertEqual(val(node, self.CLOSES), ev._C.divide(D(40), D(3)))
        self.assertEqual(val(node, self.CLOSES, index=2), ev._C.divide(D(34), D(3)))
        self.assertEqual(val(N("sma", B(), window=2), self.CLOSES), D("13.5"))
        self.assertIsNone(val(node, self.CLOSES, index=1))  # warm-up
        self.assertEqual(val(N("sma", B(), window=1), self.CLOSES), D(15))

    def test_sma_null_gap_is_not_skipped(self):
        node = N("sma", B(), window=3)
        self.assertIsNone(val(node, ["1", None, "3", "4"], index=3))
        self.assertEqual(val(node, ["1", None, "3", "4", "5"], index=4), D(4))

    def test_ema_one_step(self):
        # n=3: seed = mean(10,11,13)=34/3 ; alpha=1/2 ; ema = .5*12 + .5*seed
        node = N("ema", B(), window=3)
        got = val(node, self.CLOSES, index=3)
        half_seed = ev._C.multiply(D("0.5"), ev._C.divide(D(34), D(3)))
        self.assertEqual(got, ev._C.add(D(6), half_seed))
        self.assertEqual(str(got)[:14], "11.66666666666")
        # exact short case: n=2, alpha=2/3 ; seed=(1+3)/2=2 ; x=6 -> 4 + 2/3
        two = N("ema", B(), window=2)
        self.assertEqual(val(two, ["1", "3", "6"]), ev._C.add(ev._C.multiply(ev._C.divide(D(2), D(3)), D(6)),
                                                            ev._C.multiply(ev._C.subtract(D(1), ev._C.divide(D(2), D(3))), D(2))))
        # n=1 degenerates to the current value
        self.assertEqual(val(N("ema", B(), window=1), ["5", "9"]), D(9))
        # ema is not sma
        self.assertNotEqual(val(two, ["1", "3", "6"]), val(N("sma", B(), window=2), ["1", "3", "6"]))

    def test_ema_warmup_and_gaps(self):
        node = N("ema", B(), window=3)
        self.assertIsNone(val(node, self.CLOSES, index=2))  # needs n+1 values
        self.assertIsNotNone(val(node, self.CLOSES, index=3))
        for gap in range(4):
            closes = list(self.CLOSES[:4])
            closes[gap] = None
            self.assertIsNone(val(node, closes, index=3), gap)
        # an old gap outside the n+1 window does not matter, and nothing restarts
        self.assertEqual(val(node, [None, "10", "11", "13", "12"]), val(node, ["10", "11", "13", "12"]))

    def test_highest_lowest(self):
        closes = ["5", "9", "2", "7"]
        self.assertEqual(val(N("highest", B(), window=3), closes), D(9))
        self.assertEqual(val(N("lowest", B(), window=3), closes), D(2))
        self.assertEqual(val(N("highest", B(), window=2), closes), D(7))
        self.assertIsNone(val(N("highest", B(), window=5), closes))
        self.assertIsNone(val(N("lowest", B(), window=3), ["1", None, "3"]))

    def test_roc(self):
        node = N("roc", B(), window=2)
        self.assertEqual(val(node, ["100", "7", "110"]), D(10))
        self.assertEqual(val(node, ["100", None, "110"]), D(10))  # only the endpoints matter
        self.assertEqual(val(node, ["200", "0", "100"]), D(-50))
        self.assertIsNone(val(node, ["0", "5", "5"]))  # zero denominator
        self.assertIsNone(val(node, ["100", "5", None]))
        self.assertIsNone(val(node, [None, "5", "5"]))
        self.assertIsNone(val(node, ["100", "110"]))  # warm-up

    def test_stdev_population_and_sqrt(self):
        node = N("stdev", B(), window=4)
        self.assertEqual(val(node, ["2", "4", "4", "4", "5", "5", "7", "9"], index=7), val(node, ["5", "5", "7", "9"]))
        # classic: [2,4,4,4,5,5,7,9] population stdev = 2 over the full window of 8
        self.assertEqual(val(N("stdev", B(), window=8), ["2", "4", "4", "4", "5", "5", "7", "9"]), D(2))
        self.assertEqual(val(N("stdev", B(), window=2), ["1", "3"]), D(1))  # divide by n, not n-1
        self.assertEqual(val(N("stdev", B(), window=2), ["7", "7"]), D(0))
        self.assertIsNone(val(N("stdev", B(), window=3), ["1", None, "3"]))
        self.assertIsNone(val(N("stdev", B(), window=3), ["1", "3"]))

    def test_sqrt_precision_is_deterministic(self):
        # variance of [0, 2] is 1; of [0, 1] is 0.25 -> 0.5 ; [0,1,... ] irrational case
        got = val(N("stdev", B(), window=2), ["0", "1"])
        self.assertEqual(got, D("0.5"))
        irrational = val(N("stdev", B(), window=3), ["0", "0", "3"])  # var = 2 -> sqrt(2)
        self.assertEqual(irrational, ev._C.sqrt(D(2)))
        self.assertEqual(len(irrational.as_tuple().digits), 50)
        self.assertEqual(irrational, val(N("stdev", B(), window=3), ["0", "0", "3"]))
        self.assertEqual(str(irrational)[:20], "1.414213562373095048")

    def test_rounding_is_half_even_at_50_digits(self):
        third = val(N("div", C("1"), C("3")), ["1"])
        self.assertEqual(third, D("0." + "3" * 50))
        self.assertEqual(val(N("div", C("2"), C("3")), ["1"]), D("0." + "6" * 49 + "7"))

    def test_atr(self):
        highs = ["10", "12", "13", "11"]
        lows = ["9", "10", "11", "9"]
        closes = ["9.5", "11", "12", "10"]
        bars = bars_of(closes, high=highs, low=lows)
        # TR: m=1 max(2,2.5,.5)=2.5 ; m=2 max(2,2,0)=2 ; m=3 max(2,1,1... high 11-close12=1, low 9-12=3)=3
        self.assertEqual(full(N("atr", window=1), bars, 3), D(3))
        self.assertEqual(full(N("atr", window=2), bars, 3), D("2.5"))
        self.assertEqual(full(N("atr", window=3), bars, 3), D("2.5") * 0 + ev._C.divide(D("7.5"), D(3)))
        self.assertIsNone(full(N("atr", window=4), bars, 3))  # needs 4 valid TR; first bar has none
        self.assertIsNone(full(N("atr", window=1), bars, 0))

    def test_atr_null_gap(self):
        highs = ["10", "12", None, "11", "12"]
        lows = ["9", "10", "11", "9", "10"]
        closes = ["9.5", "11", "12", "10", "11"]
        bars = bars_of(closes, high=highs, low=lows)
        self.assertIsNone(full(N("atr", window=2), bars, 3))  # TR at 2 is null
        self.assertIsNotNone(full(N("atr", window=2), bars, 4))
        self.assertIsNone(full(N("atr", window=3), bars, 4))
        bars = bars_of(["9.5", None, "12", "10"], high=["10", "12", "13", "11"], low=["9", "10", "11", "9"])
        self.assertIsNone(full(N("atr", window=1), bars, 2))  # previous close missing


class Arithmetic(unittest.TestCase):
    def test_operators(self):
        a, b = C("7.5"), C("2.5")
        for op, want in (("add", "10.0"), ("sub", "5.0"), ("mul", "18.75"), ("div", "3")):
            self.assertEqual(val(N(op, a, b), ["1"]), D(want), op)
        self.assertEqual(val(N("abs", C("-4")), ["1"]), D(4))
        self.assertEqual(val(N("neg", C("4")), ["1"]), D(-4))
        self.assertEqual(val(N("neg", C("0")), ["1"]), D(0))

    def test_decimal_is_exact_not_binary_float(self):
        self.assertEqual(val(N("add", C("0.1"), C("0.2")), ["1"]), D("0.3"))
        self.assertIsInstance(val(N("add", C("0.1"), C("0.2")), ["1"]), D)

    def test_null_propagates(self):
        miss = B("close", 5)
        for node in (N("add", miss, C(1)), N("sub", C(1), miss), N("mul", miss, miss), N("div", miss, C(1)),
                     N("div", C(1), miss), N("abs", miss), N("neg", miss)):
            self.assertIsNone(val(node, ["1"]))

    def test_div_by_zero_is_null(self):
        self.assertIsNone(val(N("div", C("1"), C("0")), ["1"]))
        self.assertIsNone(val(N("div", C("0"), C("0")), ["1"]))
        self.assertIsNone(val(N("div", C("1"), C("0.000")), ["1"]))
        self.assertEqual(val(N("div", C("0"), C("5")), ["1"]), D(0))

    def test_overflow_and_invalid_become_null(self):
        huge = Bar(1000, close=D("1E+999990"))
        ctx = ctx_for((huge,))
        self.assertIsNone(evaluate_value(BASE, N("mul", B(), B()), ctx))
        self.assertIsNone(evaluate_value(BASE, N("add", N("mul", B(), C("1E+10")), B()), ctx))
        self.assertIsNone(evaluate_value(BASE, N("div", B(), C("1E-30")), ctx))
        self.assertIsNone(evaluate_value(BASE, N("sma", N("mul", B(), B()), window=1), ctx))
        tiny = ctx_for((Bar(1000, close=D("1E-999990")),))
        self.assertEqual(evaluate_value(BASE, N("mul", B(), B()), tiny), D(0))  # underflow is zero, finite
        # a null overflow inside a comparison makes the comparison null
        self.assertIsNone(evaluate_value(BASE, N("gt", N("mul", B(), B()), C(1)), ctx))
        # the global decimal context is untouched
        import decimal
        self.assertEqual(decimal.getcontext().prec, 28)

    def test_comparisons(self):
        two, three = C("2"), C("3")
        cases = {"gt": (False, True, False), "ge": (False, True, True), "lt": (True, False, False),
                 "le": (True, False, True), "eq": (False, False, True)}
        for op, (lo, hi, same) in cases.items():
            self.assertIs(val(N(op, two, three), ["1"]), lo, op)
            self.assertIs(val(N(op, three, two), ["1"]), hi, op)
            self.assertIs(val(N(op, two, C("2.00")), ["1"]), same, op)
            self.assertIsNone(val(N(op, two, B("close", 9)), ["1"]), op)
            self.assertIsNone(val(N(op, B("close", 9), two), ["1"]), op)
        self.assertIs(val(N("eq", C("0.1"), N("div", C("1"), C("10"))), ["1"]), True)


class Logic(unittest.TestCase):
    T, F, U = N("gt", C(2), C(1)), N("gt", C(1), C(2)), N("gt", B("close", 9), C(1))

    def test_truth_tables(self):
        T, F, U = self.T, self.F, self.U
        table = {"T": T, "F": F, "U": U}
        and_expected = {("T", "T"): True, ("T", "F"): False, ("F", "T"): False, ("F", "F"): False,
                        ("T", "U"): None, ("U", "T"): None, ("F", "U"): False, ("U", "F"): False, ("U", "U"): None}
        or_expected = {("T", "T"): True, ("T", "F"): True, ("F", "T"): True, ("F", "F"): False,
                       ("T", "U"): True, ("U", "T"): True, ("F", "U"): None, ("U", "F"): None, ("U", "U"): None}
        for (x, y), want in and_expected.items():
            self.assertIs(val(N("and", table[x], table[y]), ["1"]), want, ("and", x, y))
        for (x, y), want in or_expected.items():
            self.assertIs(val(N("or", table[x], table[y]), ["1"]), want, ("or", x, y))
        self.assertIs(val(N("not", T), ["1"]), False)
        self.assertIs(val(N("not", F), ["1"]), True)
        self.assertIsNone(val(N("not", U), ["1"]))

    def test_many_operands(self):
        self.assertIs(val(N("and", self.T, self.U, self.F, self.T), ["1"]), False)
        self.assertIsNone(val(N("and", self.T, self.U, self.T), ["1"]))
        self.assertIs(val(N("or", self.F, self.U, self.T), ["1"]), True)
        self.assertIsNone(val(N("or", self.F, self.U, self.F), ["1"]))

    def test_cross_operators(self):
        a, b = B(), C("5")
        up, dn = N("cross_above", a, b), N("cross_below", a, b)
        self.assertIs(val(up, ["4", "6"]), True)
        self.assertIs(val(up, ["5", "6"]), True)   # previous a <= b includes equality
        self.assertIs(val(up, ["6", "7"]), False)  # already above
        self.assertIs(val(up, ["4", "5"]), False)  # equal now is not above
        self.assertIs(val(dn, ["6", "4"]), True)
        self.assertIs(val(dn, ["5", "4"]), True)
        self.assertIs(val(dn, ["4", "3"]), False)
        self.assertIs(val(dn, ["6", "5"]), False)
        self.assertIsNone(val(up, ["6"]))          # first index has no previous bar
        self.assertIsNone(val(dn, ["6"]))
        self.assertIsNone(val(up, [None, "6"]))    # null at i-1
        self.assertIsNone(val(up, ["4", None]))    # null at i
        self.assertIsNone(val(dn, [None, "4"]))
        self.assertIsNone(val(N("cross_above", a, B("close", 9)), ["4", "6"]))  # null other series

    def test_cross_uses_previous_bar_decision_time_for_funding(self):
        bars = bars_of(["1", "1", "1"])  # decision times 60001, 120001, 180001
        funding = (FundingRecord(60_001, D("1")), FundingRecord(100_000, D("9")))
        node = N("cross_above", N("funding_rate", offset=0), C("5"))
        # at bar 2 the latest record is 9 (> 5); at bar 1 the latest strictly earlier record
        # is 100000 > 60001+60000-... bar 1 decision 120001 sees 9; bar 0 decision 60001 sees nothing
        self.assertIsNone(full(node, bars, 1, funding=funding))
        bars = bars_of(["1", "1", "1", "1"])
        funding = (FundingRecord(10, D("1")), FundingRecord(130_000, D("9")))
        # bar 2 decision 180001 -> 9 ; bar 1 decision 120001 -> 1 (130000 is not yet visible)
        self.assertIs(full(node, bars, 2, funding=funding), True)
        # reusing the current timestamp for the prior bar would give 9 > 5 at both bars -> False
        self.assertIs(full(N("cross_below", N("funding_rate", offset=0), C("5")), bars, 2, funding=funding), False)


class Funding(unittest.TestCase):
    BARS = bars_of(["1"] * 5)  # decision times 60001 .. 300001

    def f(self, offset, index, records):
        return full(N("funding_rate", offset=offset), self.BARS, index, funding=records)

    def test_strictly_before_decision_time(self):
        decision = 120_001
        before = FundingRecord(decision - 1, D("1"))
        equal = FundingRecord(decision, D("2"))
        after = FundingRecord(decision + 1, D("3"))
        self.assertEqual(self.f(0, 1, (before, equal, after)), D(1))
        self.assertIsNone(self.f(0, 1, (equal, after)))  # equality is unavailable
        self.assertEqual(self.f(0, 2, (before, equal, after)), D(3))  # later decision sees all three
        self.assertEqual(self.f(1, 2, (before, equal, after)), D(2))
        self.assertEqual(self.f(2, 2, (before, equal, after)), D(1))

    def test_offsets_count_records_not_bars(self):
        records = tuple(FundingRecord(1000 * k, D(k)) for k in range(1, 31))  # all < 60001
        self.assertEqual(self.f(0, 0, records), D(30))
        self.assertEqual(self.f(1, 0, records), D(29))
        self.assertEqual(self.f(29, 0, records), D(1))
        self.assertIsNone(self.f(30, 0, records))  # before the first record: null, not zero
        self.assertIsNone(self.f(0, 0, ()))

    def test_unsorted_input_is_sorted_and_duplicates_rejected(self):
        records = (FundingRecord(30, D(3)), FundingRecord(10, D(1)), FundingRecord(20, D(2)))
        self.assertEqual(self.f(0, 0, records), D(3))
        self.assertEqual(self.f(2, 0, records), D(1))
        ctx = ctx_for(self.BARS, 0, funding=records)
        self.assertEqual([r.time_ms for r in ctx.funding], [10, 20, 30])
        with self.assertRaises(EvalError) as caught:
            ctx_for(self.BARS, 0, funding=(FundingRecord(5, D(1)), FundingRecord(5, D(2))))
        self.assertIn("duplicate", str(caught.exception))

    def test_missing_record_is_never_zero_or_backfilled(self):
        records = (FundingRecord(10, D("0.5")), FundingRecord(50_000, D("0.7")))  # gap of hours is a gap
        self.assertEqual(self.f(1, 0, records), D("0.5"))
        self.assertIsNone(self.f(2, 0, records))
        self.assertIsNone(val(N("add", N("funding_rate", offset=2), C(1)), ["1"], funding=records))

    def test_historical_decision_timestamps(self):
        records = (FundingRecord(70_000, D(1)), FundingRecord(130_000, D(2)), FundingRecord(190_000, D(3)))
        self.assertIsNone(self.f(0, 0, records))
        self.assertEqual(self.f(0, 1, records), D(1))
        self.assertEqual(self.f(0, 2, records), D(2))
        self.assertEqual(self.f(0, 3, records), D(3))
        # records after the decision time never change an earlier evaluation
        self.assertEqual(self.f(0, 1, records[:1]), self.f(0, 1, records))


class State(unittest.TestCase):
    def test_state_reads(self):
        bars = bars_of(["1", "1", "1"])
        states = (StateObs(False, 0), StateObs(True, 3), StateObs(True, D("4")))
        self.assertIs(full(N("in_position"), bars, 1, states=states), True)
        self.assertIs(full(N("in_position"), bars, 0, states=states), False)
        self.assertEqual(full(N("bars_in_trade"), bars, 1, states=states), D(3))
        self.assertEqual(full(N("bars_in_trade"), bars, 2, states=states), D(4))
        self.assertEqual(full(N("sma", N("bars_in_trade"), window=2), bars, 2, states=states), D("3.5"))

    def test_missing_state_is_null(self):
        bars = bars_of(["1", "1", "1"])
        self.assertIsNone(full(N("in_position"), bars, 2))  # no states at all
        states = (None, StateObs(True, None), StateObs(None, 1))
        self.assertIsNone(full(N("in_position"), bars, 0, states=states))
        self.assertIsNone(full(N("bars_in_trade"), bars, 1, states=states))
        self.assertIsNone(full(N("in_position"), bars, 2, states=states))
        # historical gap propagates through indicators and crosses
        self.assertIsNone(full(N("sma", N("bars_in_trade"), window=2), bars, 2, states=states))
        gt = N("gt", N("bars_in_trade"), C(0))
        self.assertIsNone(full(N("and", gt, N("not", gt)), bars, 1, states=states))

    def test_state_is_read_only(self):
        obs = StateObs(True, 2)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            obs.in_position = False
        bars = bars_of(["1", "1"])
        ctx = ctx_for(bars, states=(obs, obs))
        before = (ctx.bars, ctx.states, ctx.funding)
        evaluate_value(BASE, N("in_position"), ctx)
        evaluate(BASE, ctx)
        self.assertEqual(before, (ctx.bars, ctx.states, ctx.funding))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ctx.index = 0


def strategy(entry_long=None, entry_short=None, exit_=None, define=None):
    doc = {"dsl_version": 1, "name": "fixture", "stop": {"percent": "2"}, "sizing": {"fixed_notional": "1000"}}
    if entry_long is not None:
        doc["entry_long"] = entry_long
    if entry_short is not None:
        doc["entry_short"] = entry_short
    if exit_ is not None:
        doc["exit"] = exit_
    if define:
        doc["define"] = define
    return parse_strategy(json.dumps(doc))


CLOSE = {"bar": {"field": "close", "offset": 0}}


class Roots(unittest.TestCase):
    def test_roots_and_null_to_false(self):
        spec = strategy(
            entry_long={"gt": [CLOSE, {"const": 1}]},
            entry_short={"lt": [{"bar": {"field": "close", "offset": 5}}, {"const": 1}]},
            exit_={"gt": [CLOSE, {"const": 100}]},
        )
        result = evaluate(spec, ctx_for(bars_of(["2", "2"])))
        self.assertEqual((result.entry_long, result.entry_short, result.exit), (True, False, False))
        self.assertEqual((result.raw_entry_long, result.raw_entry_short, result.raw_exit), (True, None, False))
        self.assertEqual(result.root_null_count, 1)
        self.assertEqual(result.null_evaluations, 2)  # the offset-5 bar read and the lt above it
        self.assertEqual(result.defined, ("entry_long", "entry_short", "exit"))

    def test_undefined_roots_are_false_and_not_counted(self):
        spec = strategy(entry_long={"gt": [CLOSE, {"const": 1}]})
        result = evaluate(spec, ctx_for(bars_of(["2"])))
        self.assertEqual(result.defined, ("entry_long",))
        self.assertEqual((result.entry_short, result.exit, result.root_null_count), (False, False, 0))
        self.assertIsNone(result.raw_exit)

    def test_warmup_null_is_false_and_counted(self):
        spec = strategy(entry_long={"gt": [{"sma": {"of": CLOSE, "window": 3}}, {"const": 1}]})
        closes = ["5", "5", "5", "5"]
        flags = [evaluate(spec, ctx_for(bars_of(closes), i)) for i in range(4)]
        self.assertEqual([f.entry_long for f in flags], [False, False, True, True])
        self.assertEqual([f.root_null_count for f in flags], [1, 1, 0, 0])
        self.assertEqual([f.null_evaluations > 0 for f in flags], [True, True, False, False])

    def test_named_refs_and_determinism(self):
        spec = strategy(
            entry_long={"and": [{"ref": "up"}, {"gt": [{"ref": "fast"}, {"const": 3}]}]},
            exit_={"not": {"ref": "up"}},
            define={"fast": {"sma": {"of": CLOSE, "window": 2}}, "up": {"gt": [{"ref": "fast"}, {"const": 4}]}},
        )
        ctx = ctx_for(bars_of(["1", "5", "6"]))
        first = evaluate(spec, ctx)
        self.assertEqual((first.entry_long, first.exit), (True, False))
        for _ in range(3):
            self.assertEqual(evaluate(spec, ctx), first)
        low = evaluate(spec, ctx_for(bars_of(["1", "2", "3"])))
        self.assertEqual((low.entry_long, low.exit), (False, True))

    def test_refs_in_cross_and_evaluate_value(self):
        spec = strategy(entry_long={"cross_above": [CLOSE, {"ref": "level"}]}, define={"level": {"const": "5"}})
        self.assertTrue(evaluate(spec, ctx_for(bars_of(["4", "6"]))).entry_long)
        self.assertFalse(evaluate(spec, ctx_for(bars_of(["6", "7"]))).entry_long)
        self.assertFalse(evaluate(spec, ctx_for(bars_of(["6"]))).entry_long)
        self.assertEqual(evaluate_value(spec, N("ref", name="level"), ctx_for(bars_of(["1"]))), D(5))

    def test_unknown_ref_and_bad_spec_rejected(self):
        with self.assertRaises(EvalError):
            evaluate_value(BASE, N("ref", name="nope"), ctx_for(bars_of(["1"])))
        with self.assertRaises(EvalError):
            evaluate({"entry_long": 1}, ctx_for(bars_of(["1"])))
        with self.assertRaises(EvalError):
            evaluate(BASE, "ctx")
        with self.assertRaises(EvalError):
            evaluate_value(BASE, N("exec", C(1)), ctx_for(bars_of(["1"])))
        with self.assertRaises(EvalError):
            evaluate_value(BASE, "not a node", ctx_for(bars_of(["1"])))

    def test_hand_built_cyclic_ref_hits_depth_guard(self):
        loop = Node("ref", params=(("name", "a"),))
        spec = dataclasses.replace(BASE, definitions=(("a", loop),))
        with self.assertRaises(EvalError) as caught:
            evaluate_value(spec, loop, ctx_for(bars_of(["1"])))
        self.assertIn("depth", str(caught.exception))


class MalformedContexts(unittest.TestCase):
    OK = bars_of(["1", "2"])

    def build(self, **over):
        args = dict(bars=self.OK, funding=(), index=1, decision_time_ms=2 * STEP + 1, states=())
        args.update(over)
        return EvalContext(**args)

    def rejects(self, fragment, **over):
        with self.assertRaises(EvalError) as caught:
            self.build(**over)
        self.assertIn(fragment, str(caught.exception))

    def test_valid_baseline(self):
        self.assertEqual(self.build().index, 1)

    def test_decision_time_must_match_bar(self):
        self.rejects("decision_time_ms", decision_time_ms=2 * STEP)
        self.rejects("decision_time_ms", decision_time_ms=2 * STEP + 2)
        self.rejects("decision_time_ms", decision_time_ms=True)
        self.rejects("decision_time_ms", decision_time_ms=2.5 * STEP)
        self.rejects("decision_time_ms", decision_time_ms=None)
        self.rejects("decision_time_ms", decision_time_ms=-1)

    def test_index(self):
        for bad in (-1, 2, 1.0, True, "1", None):
            self.rejects("index", index=bad)

    def test_container_types(self):
        self.rejects("bars", bars=list(self.OK))
        self.rejects("bars", bars=None)
        self.rejects("funding", funding=[])
        self.rejects("states", states=[])
        self.rejects("states", states=(None,))  # wrong length
        self.rejects("index", bars=())

    def test_bar_contents(self):
        self.rejects("bars[0]", bars=("x", self.OK[1]))
        self.rejects("bars[1].close_time_ms", bars=(self.OK[0], Bar(self.OK[0].close_time_ms)))  # not increasing
        self.rejects("bars[0].close_time_ms", bars=(Bar(-1), Bar(5)), decision_time_ms=6)
        self.rejects("bars[0].close_time_ms", bars=(Bar(1.5), Bar(5)), decision_time_ms=6)
        self.rejects("bars[0].close_time_ms", bars=(Bar(True), Bar(5)), decision_time_ms=6)
        self.rejects("bars[0].close", bars=(Bar(1, close=1.5), Bar(5)), decision_time_ms=6)
        self.rejects("bars[0].close", bars=(Bar(1, close=1), Bar(5)), decision_time_ms=6)
        self.rejects("bars[0].high", bars=(Bar(1, high=D("NaN")), Bar(5)), decision_time_ms=6)
        self.rejects("bars[1].low", bars=(Bar(1), Bar(5, low=D("Infinity"))), decision_time_ms=6)
        self.rejects("bars[0].volume", bars=(Bar(1, volume="3"), Bar(5)), decision_time_ms=6)
        self.rejects("close_time_ms", bars=(Bar(2 ** 63), Bar(2 ** 63 + 1)), decision_time_ms=2 ** 63 + 2)

    def test_funding_contents(self):
        self.rejects("funding[0]", funding=("x",))
        self.rejects("funding[0].time_ms", funding=(FundingRecord(-1, D(1)),))
        self.rejects("funding[0].time_ms", funding=(FundingRecord(1.5, D(1)),))
        self.rejects("funding[0].rate", funding=(FundingRecord(1, 0.1),))
        self.rejects("funding[0].rate", funding=(FundingRecord(1, None),))
        self.rejects("funding[0].rate", funding=(FundingRecord(1, D("NaN")),))
        self.rejects("duplicate", funding=(FundingRecord(1, D(1)), FundingRecord(1, D(1))))

    def test_state_contents(self):
        self.rejects("states[0]", states=("x", None))
        self.rejects("states[0].in_position", states=(StateObs(1, 1), None))
        self.rejects("states[0].bars_in_trade", states=(StateObs(True, -1), None))
        self.rejects("states[0].bars_in_trade", states=(StateObs(True, 1.5), None))
        self.rejects("states[0].bars_in_trade", states=(StateObs(True, True), None))
        self.rejects("states[0].bars_in_trade", states=(StateObs(True, D("NaN")), None))

    def test_size_limits(self):
        with self.assertRaises(EvalError):
            EvalContext((Bar(1),) * (ev.MAX_BARS + 1), (), 0, 2)
        with self.assertRaises(EvalError):
            EvalContext((Bar(1),), (FundingRecord(1, D(1)),) * (ev.MAX_FUNDING_RECORDS + 1), 0, 2)

    def test_error_is_deterministic(self):
        messages = set()
        for _ in range(3):
            try:
                self.build(index=7)
            except EvalError as exc:
                messages.add(str(exc))
        self.assertEqual(len(messages), 1)

    def test_huge_valid_context_evaluates_with_bounded_work(self):
        count = 20_000
        bars = tuple(Bar((i + 1) * STEP, close=D(i % 7)) for i in range(count))
        funding = tuple(FundingRecord(i * 3_600_000, D(1)) for i in range(5_000))
        ctx = EvalContext(bars, funding, count - 1, bars[-1].close_time_ms + 1)
        spec = strategy(entry_long={"gt": [{"stdev": {"of": CLOSE, "window": 200}}, {"funding_rate": {"offset": 199}}]})
        result = evaluate(spec, ctx)
        self.assertLessEqual(result.node_evaluations, spec.node_count * (spec.bar_lookback + 2))


class BoundedWork(unittest.TestCase):
    def test_deep_window_chain_at_limits(self):
        # sma(sma(close, 100), 100): lookback 200, evaluated at index 199 .. 260
        inner = {"sma": {"of": CLOSE, "window": 100}}
        spec = strategy(entry_long={"gt": [{"sma": {"of": inner, "window": 100}}, {"const": 0}]})
        self.assertEqual(spec.bar_lookback, 200)
        bars = bars_of([str(i + 1) for i in range(260)])
        result = evaluate(spec, ctx_for(bars))
        self.assertTrue(result.entry_long)
        self.assertLessEqual(result.node_evaluations, spec.node_count * (spec.bar_lookback + 2))
        self.assertEqual(evaluate(spec, ctx_for(bars, 197)).root_null_count, 1)
        self.assertEqual(evaluate(spec, ctx_for(bars, 198)).root_null_count, 0)

    def test_max_nodes_with_shared_refs_does_not_blow_up(self):
        # a ladder of refs where each level uses the previous one twice: 2**k without memoization
        define = {"l0": {"sma": {"of": CLOSE, "window": 2}}}
        for k in range(1, 12):
            define[f"l{k}"] = {"add": [{"ref": f"l{k - 1}"}, {"ref": f"l{k - 1}"}]}
        spec = strategy(entry_long={"gt": [{"ref": "l11"}, {"const": 0}]}, define=define)
        result = evaluate(spec, ctx_for(bars_of(["1"] * 5)))
        self.assertTrue(result.entry_long)
        self.assertLessEqual(result.node_evaluations, spec.node_count * (spec.bar_lookback + 2))

    def test_atr_at_window_limit(self):
        spec = strategy(entry_long={"gt": [{"atr": {"window": 200}}, {"const": 0}]})
        closes = [str(100 + (i % 5)) for i in range(250)]
        bars = bars_of(closes, high=[str(102 + (i % 5)) for i in range(250)], low=[str(99 + (i % 5)) for i in range(250)])
        self.assertTrue(evaluate(spec, ctx_for(bars)).entry_long)
        self.assertEqual(evaluate(spec, ctx_for(bars, 199)).root_null_count, 1)
        self.assertEqual(evaluate(spec, ctx_for(bars, 200)).root_null_count, 0)


class Hygiene(unittest.TestCase):
    def test_module_is_pure(self):
        import ast
        with open(os.path.join(HERE, "backtest", "evaluator.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, ("eval", "exec", "open", "compile", "__import__", "float"))
        self.assertLessEqual(imported, {"bisect", "dataclasses", "decimal", "typing", "backtest"})


if __name__ == "__main__":
    unittest.main()
