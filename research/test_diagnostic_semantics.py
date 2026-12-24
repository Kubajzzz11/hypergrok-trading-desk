"""Issue #36 step D: diagnostic labels describe TARGET weights, never fills.

NO_ORDER = non-rebalance day. BUY/SELL/HOLD/NO_TRADE = target-weight direction for one symbol on a rebalance.
change_type = open | increase | reduce | close | unchanged. Synthetic fixtures only.
"""
import os
import sys
import unittest
from decimal import Decimal as D
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import momentum_trend as mt, paper_sim as ps  # noqa: E402
from research.test_momentum_trend import DATES, R1, R2, NON_REB, path, hist, rows, bars_from  # noqa: E402

UP = {"A": path("0.003", "0.005"), "C": path("-0.002", "0.005")}


def change(prev_a, data=UP):
    s = mt.MomentumTrendV1(["A", "C"])
    s._prev = {"A": D(prev_a), "C": D(0)}
    s(R1, hist(data, R1))
    return {r["symbol"]: (r["action"], r["change_type"]) for r in rows(s, R1)}


class ChangeTypeTests(unittest.TestCase):
    def test_enum_is_documented_in_code(self):
        self.assertEqual(mt.CHANGE_TYPES, ("open", "increase", "reduce", "close", "unchanged"))

    def test_each_change_type_and_its_action(self):
        w = mt.MomentumTrendV1(["A", "C"])(R1, hist(UP, R1))["A"]
        self.assertEqual(change(0)["A"], ("BUY", "open"))
        self.assertEqual(change(w / 2)["A"], ("BUY", "increase"))
        self.assertEqual(change(w + D("0.1"))["A"], ("SELL", "reduce"))
        self.assertEqual(change(w)["A"], ("HOLD", "unchanged"))
        down = {"A": path("-0.002", "0.005"), "C": UP["C"]}
        self.assertEqual(change(w, down)["A"], ("SELL", "close"))
        self.assertEqual(change(0, down)["A"], ("NO_TRADE", "unchanged"))     # zero before and after
        self.assertEqual(change(w)["C"], ("NO_TRADE", "unchanged"))

    def test_buy_sell_are_direction_of_target_weight_only(self):
        for prev in (0, D("0.1"), D("0.4"), D("0.7")):
            for act, ct in change(prev).values():
                self.assertEqual(act in ("BUY",), ct in ("open", "increase"))
                self.assertEqual(act in ("SELL",), ct in ("reduce", "close"))

    def test_action_semantics_are_part_of_the_diagnostics_hash(self):
        s = mt.MomentumTrendV1(["A"])
        s(R1, hist({"A": UP["A"]}, R1))
        base = s.diagnostics_sha256()
        with mock.patch.object(mt, "ACTION_SEMANTICS", "changed"):
            self.assertNotEqual(s.diagnostics_sha256(), base)
        self.assertIn("never", mt.ACTION_SEMANTICS.lower())
        self.assertIn("fill", mt.ACTION_SEMANTICS.lower())


class NoOrderTests(unittest.TestCase):
    def test_non_rebalance_row_is_no_order_not_symbol_hold(self):
        s = mt.MomentumTrendV1(["A"])
        p = {"A": UP["A"]}
        self.assertIsNotNone(s(R1, hist(p, R1)))
        self.assertIsNone(s(NON_REB, hist(p, NON_REB)))
        r = rows(s, NON_REB)
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["action"], r[0]["rebalance"], r[0]["symbol"], r[0]["reason"], r[0]["change_type"]),
                         ("NO_ORDER", False, None, "non_rebalance_day", None))
        # a symbol-level HOLD can only appear on a rebalance row
        self.assertTrue(all(x["rebalance"] for x in s.diagnostics if x["action"] in ("HOLD", "BUY", "SELL", "NO_TRADE")))

    def test_simulator_places_no_order_on_no_order_days(self):
        out = mt.run_candidate(bars_from(UP), ["A", "C"], 100000, ps.Costs())
        no_order = {r["date"] for r in out["diagnostics"] if r["action"] == "NO_ORDER"}
        decided_none = {d["date"] for d in out["result"]["decisions"] if d["weights"] is None}
        self.assertEqual(no_order, decided_none)


class DriftTradeTests(unittest.TestCase):
    def test_unchanged_target_weight_can_still_trade(self):
        out = mt.run_candidate(bars_from({"A": UP["A"]}), ["A"], 100000, ps.Costs())
        row = rows_for(out, R2)
        self.assertEqual((row["prev_weight"], row["target_weight"], row["change_type"], row["action"]),
                         (D("0.4"), D("0.4"), "unchanged", "HOLD"))
        nxt = DATES[DATES.index(R2) + 1]
        fills = [f for f in out["result"]["fills"] if f["date"] == nxt and f["decided"] == R2]
        self.assertTrue(fills, "drift rebalancing trades although the target weight did not change")
        self.assertEqual(fills[0]["side"], "sell")                           # a rising price drifts above 40%

    def test_decision_on_the_last_date_is_a_target_not_a_trade(self):
        out = mt.run_candidate(bars_from({"A": UP["A"]}), ["A"], 100000, ps.Costs(), end=R1)
        self.assertEqual(rows_for(out, R1)["action"], "BUY")
        self.assertEqual(out["result"]["fills"], [])
        self.assertEqual(out["result"]["decisions"][-1]["status"], "final_decision_not_filled")
        self.assertEqual(out["result"]["decisions"][-1]["filled"], False)
        self.assertEqual(out["result"]["events"][-1]["event"], "final_decision_not_filled")


def rows_for(out, date, symbol="A"):
    return next(r for r in out["diagnostics"] if r["date"] == date and r["symbol"] == symbol)


if __name__ == "__main__":
    unittest.main()
