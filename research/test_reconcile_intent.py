"""Issue #36 follow-up 2: reconcile derives the expected orders from the logged decisions and the replayed state.

Requested quantities, fills, partial fills, unaffordable skips, missing-bar skips and event logs are compared with
what the documented whole-share rule implies from decision weights, open prices and pre-fill holdings
(after that day's corporate actions). Simulator-produced requested quantities are never the source of truth.
"""
import copy
import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev  # noqa: E402
from research.test_reconcile_strict import scenario  # noqa: E402


def partial_unaffordable_scenario():
    """10% fee, cash 1000. A fills fully; B is partly filled (9 requested, 8 affordable); C has no bar on the
    fill date; D (sorted last) is starved of cash and logged as unaffordable."""
    px = {"A": 100, "B": 50, "C": 100, "D": 10}
    rows = {s: {f"d{i}": (px[s], px[s]) for i in range(1, 6)} for s in "ABCD"}
    del rows["C"]["d2"]
    bars = ps.make_bars(rows)
    plan = {"d1": {"A": D("0.5"), "B": D("0.45"), "C": D("0.02"), "D": D("0.03")}}
    return bars, ps.run(bars, lambda d, h: plan.get(d), 1000, ps.Costs(fee_bps=1000))


def finalday_scenario():
    bars = ps.make_bars({"A": {f"d{i}": (100, 100) for i in range(1, 5)}})
    plan = {"d1": {"A": D("0.5")}, "d4": {"A": D("1")}}
    return bars, ps.run(bars, lambda d, h: plan.get(d), 1000, ps.Costs())


class IntentBase(unittest.TestCase):
    bars = result = None

    def reject(self, mutate, needle, bars=None):
        r = copy.deepcopy(self.result)
        mutate(r)
        ok, det = ev.reconcile(bars or self.bars, r)
        self.assertFalse(ok, needle)
        self.assertTrue(any(needle in e for e in det["errors"]), (needle, det["errors"]))


class BuysSellsSplitsDividendsTests(IntentBase):
    def setUp(self):
        self.bars, self.result = scenario()

    def test_valid(self):
        self.assertEqual(ev.reconcile(self.bars, self.result)[1]["errors"], [])
        self.assertTrue(any(f["side"] == "sell" for f in self.result["fills"]))

    def test_decision_weights_tamper_rejected(self):
        def bump(r):
            d = next(x for x in r["decisions"] if x["date"] == "d1")
            d["weights"]["A"] = D("0.45")
        self.reject(bump, "derived orders")

    def test_decision_weights_dropped_or_added_rejected(self):
        self.reject(lambda r: next(x for x in r["decisions"] if x["date"] == "d1").update(weights=None, status="hold"),
                    "derived orders")
        self.reject(lambda r: next(x for x in r["decisions"] if x["date"] == "d2").update(
            weights={"A": D("0.3")}, status="order_pending"), "derived orders")

    def test_invalid_decision_weights_rejected(self):
        self.reject(lambda r: next(x for x in r["decisions"] if x["date"] == "d1")["weights"].update(A=D("0.9")),
                    "decision weights")
        self.reject(lambda r: next(x for x in r["decisions"] if x["date"] == "d1")["weights"].update(A=D("-0.1")),
                    "decision weights")
        self.reject(lambda r: next(x for x in r["decisions"] if x["date"] == "d1")["weights"].update(ZZZ=D("0.1")),
                    "decision weights")

    def test_requested_shares_tamper_rejected_even_if_internally_consistent(self):
        def bump(r):
            f = r["fills"][0]
            f.update(requested_shares=f["requested_shares"] + 5, partial=True)
        self.reject(bump, "derived orders")

    def test_fill_quantity_tamper_with_consistent_fields_rejected(self):
        def bump(r):
            f = r["fills"][0]
            n = f["shares"] - 1
            f.update(shares=n, filled_shares=n, requested_shares=n, fee=n * f["price"] * D("7.7") / 10000)
        self.reject(bump, "derived orders")

    def test_omitted_fill_rejected(self):
        self.reject(lambda r: r["fills"].pop(0), "derived orders")

    def test_extra_or_duplicate_fill_rejected(self):
        self.reject(lambda r: r["fills"].insert(1, copy.deepcopy(r["fills"][0])), "derived orders")
        self.reject(lambda r: r["fills"].append(dict(copy.deepcopy(r["fills"][0]), date="d2", decided="d1")),
                    "derived orders")

    def test_fill_linkage_tamper_rejected(self):
        self.reject(lambda r: r["fills"][0].update(decided="d3"), "derived orders")
        self.reject(lambda r: r["fills"][0].update(symbol="B" if r["fills"][0]["symbol"] == "A" else "A"),
                    "derived orders")
        self.reject(lambda r: r["fills"][0].update(side="sell" if r["fills"][0]["side"] == "buy" else "buy"),
                    "derived orders")

    def test_decision_dates_status_and_count_checked(self):
        self.reject(lambda r: r["decisions"].pop(), "decisions")
        self.reject(lambda r: r["decisions"][2].update(date="d9"), "decisions")
        self.reject(lambda r: r["decisions"][0].update(status="hold"), "decisions")
        self.reject(lambda r: r["decisions"][1].update(filled=True), "decisions")

    def test_unknown_event_type_rejected(self):
        self.reject(lambda r: r["events"].append({"date": "d2", "event": "bonus_cash", "amount": D(1)}), "event")


class PartialUnaffordableMissingBarTests(IntentBase):
    def setUp(self):
        self.bars, self.result = partial_unaffordable_scenario()

    def test_fixture_covers_partial_unaffordable_and_missing_bar(self):
        r = self.result
        self.assertTrue(any(f["partial"] for f in r["fills"]))
        kinds = {e["event"] for e in r["events"]}
        self.assertIn("buy_unaffordable", kinds)
        self.assertIn("skipped_missing_bar", kinds)
        ok, det = ev.reconcile(self.bars, r)
        self.assertEqual(det["errors"], [])

    def test_partial_fill_quantity_cannot_be_inflated_or_hidden(self):
        def full(r):  # claim the order was filled in full
            f = next(x for x in r["fills"] if x["partial"])
            f.update(shares=f["requested_shares"], filled_shares=f["requested_shares"], partial=False)
        self.reject(full, "derived orders")

    def test_unaffordable_skip_tampered_or_removed(self):
        self.reject(lambda r: r["events"].remove(next(e for e in r["events"] if e["event"] == "buy_unaffordable")),
                    "buy_unaffordable")
        self.reject(lambda r: next(e for e in r["events"] if e["event"] == "buy_unaffordable").update(
            requested_shares=D(99)), "buy_unaffordable")
        self.reject(lambda r: r["events"].append(dict(next(e for e in r["events"] if e["event"] == "buy_unaffordable"))),
                    "buy_unaffordable")

    def test_missing_bar_skip_tampered_or_removed(self):
        self.reject(lambda r: r["events"].remove(next(e for e in r["events"] if e["event"] == "skipped_missing_bar")),
                    "skipped_missing_bar")
        self.reject(lambda r: next(e for e in r["events"] if e["event"] == "skipped_missing_bar").update(
            symbol="A"), "skipped_missing_bar")

    def test_fabricated_skip_for_a_symbol_that_filled_rejected(self):
        ev0 = {"date": "d2", "symbol": "A", "event": "buy_unaffordable", "reason": "insufficient_cash",
               "requested_shares": D(1), "filled_shares": D(0)}
        self.reject(lambda r: r["events"].append(ev0), "buy_unaffordable")


class FinalDayTests(IntentBase):
    def setUp(self):
        self.bars, self.result = finalday_scenario()

    def test_valid_and_final_decision_marked_unfilled(self):
        self.assertTrue(ev.reconcile(self.bars, self.result)[0])
        last = self.result["decisions"][-1]
        self.assertEqual((last["status"], last["filled"]), ("final_decision_not_filled", False))

    def test_fill_fabricated_for_final_decision_rejected(self):
        # a fill dated after the last run date is outside the run; a same-day fill cannot follow its own decision
        self.reject(lambda r: r["fills"].append(dict(r["fills"][0], date="d4", decided="d3", shares=D(5),
                    requested_shares=D(5), filled_shares=D(5))), "derived orders")

    def test_final_status_cannot_be_relabelled_pending(self):
        self.reject(lambda r: r["decisions"][-1].update(status="order_pending", filled=None), "decisions")

    def test_final_event_removed_rejected(self):
        self.reject(lambda r: r["events"].remove(next(e for e in r["events"] if e["event"] == "final_decision_not_filled")),
                    "final_decision_not_filled")


class PrecisionAndDeterminismTests(unittest.TestCase):
    def test_reconcile_is_independent_of_ambient_precision_and_rounding(self):
        import decimal
        bars, r = scenario()
        with decimal.localcontext() as c:
            c.prec, c.rounding = 6, decimal.ROUND_DOWN
            self.assertTrue(ev.reconcile(bars, r)[0])


class SchemaVersionTests(unittest.TestCase):
    def test_evaluator_schema_version_bumped_for_intent_derived_checks(self):
        self.assertEqual(ev.EVAL_SCHEMA_VERSION, "evaluate_v3")


if __name__ == "__main__":
    unittest.main()
