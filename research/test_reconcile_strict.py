"""Issue #36 step A: reconcile independently replays fills/corporate actions and recomputes equity.

Every case tampers one thing in an otherwise valid result and must be rejected with a specific error.
"""
import copy
import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev  # noqa: E402


def scenario():
    rows = {s: {f"d{i}": (D("33.33") + i + k, D("33.77") + i + k) for i in range(1, 10)} for k, s in enumerate("AB")}
    rows["A"]["d4"] = (20, 21, "0.17", D("1.5"))     # 3-for-2 split with a dividend inside the run
    rows["B"]["d6"] = (40, 41, "0.05")
    bars = ps.make_bars(rows)
    costs = ps.Costs(D("7.7"), D("3.3"), D("1.3"))
    flip = {"d1": {"A": D("0.5"), "B": D("0.4")}, "d5": {"A": D("0.2")}, "d7": {}}
    r = ps.run(bars, lambda d, h: flip.get(d), 5000, costs, start="d1", end="d9")
    return bars, r


class StrictReconcileTests(unittest.TestCase):
    def setUp(self):
        self.bars, self.r = scenario()

    def reject(self, mutate, needle, bars=None):
        r = copy.deepcopy(self.r)
        mutate(r)
        ok, det = ev.reconcile(bars or self.bars, r)
        self.assertFalse(ok, needle)
        self.assertTrue(any(needle in e for e in det["errors"]), (needle, det["errors"]))

    def test_valid_result_passes_with_no_errors(self):
        ok, det = ev.reconcile(self.bars, self.r)
        self.assertTrue(ok)
        self.assertEqual(det["errors"], [])
        self.assertEqual({f["side"] for f in self.r["fills"]}, {"buy", "sell"})   # scenario exercises both sides
        self.assertTrue(any(e["event"] == "split" for e in self.r["events"]))
        self.assertTrue(any(e["event"] == "dividend" for e in self.r["events"]))

    def test_fill_outside_run_dates_rejected(self):
        self.reject(lambda r: r["fills"][0].update(date="d99"), "outside run dates")

    def test_unknown_symbol_rejected(self):
        self.reject(lambda r: r["fills"][0].update(symbol="ZZZ"), "unknown symbol")

    def test_bad_side_rejected(self):
        self.reject(lambda r: r["fills"][0].update(side="short"), "invalid side")

    def test_fill_on_date_without_bar_rejected(self):
        bars = copy.deepcopy(self.bars)
        f = self.r["fills"][0]
        del bars[f["symbol"]][f["date"]]
        self.reject(lambda r: None, "no bar", bars=bars)

    def test_ref_open_must_match_bar(self):
        self.reject(lambda r: r["fills"][0].update(ref_open=r["fills"][0]["ref_open"] + 1), "ref_open")

    def test_price_must_match_open_and_stored_costs(self):
        self.reject(lambda r: r["fills"][0].update(price=r["fills"][0]["price"] + D("0.01")), "price")

    def test_fee_must_match_notional_and_stored_costs(self):
        self.reject(lambda r: r["fills"][0].update(fee=r["fills"][0]["fee"] + 1), "fee")

    def test_tampered_stored_costs_rejected(self):
        self.reject(lambda r: r["costs"].update(slippage_bps=D(0)), "price")

    def test_explicit_costs_must_equal_stored_costs(self):
        ok, det = ev.reconcile(self.bars, self.r, costs=ps.Costs(D("7.7"), D("3.3"), D("1.3")))
        self.assertTrue(ok)
        ok, det = ev.reconcile(self.bars, self.r, costs=ps.Costs())
        self.assertFalse(ok)
        self.assertTrue(any("costs" in e for e in det["errors"]))

    def test_fractional_or_nonpositive_shares_rejected(self):
        self.reject(lambda r: r["fills"][0].update(shares=D("1.5")), "whole")
        self.reject(lambda r: r["fills"][0].update(shares=D(0)), "positive")

    def test_filled_quantity_fields_must_agree(self):
        self.reject(lambda r: r["fills"][0].update(filled_shares=r["fills"][0]["shares"] + 1), "filled_shares")
        self.reject(lambda r: r["fills"][0].update(requested_shares=r["fills"][0]["shares"] - 1), "requested_shares")
        self.reject(lambda r: r["fills"][0].update(partial=not r["fills"][0]["partial"]), "partial")

    def test_decided_date_must_precede_fill_date_and_be_a_run_date(self):
        self.reject(lambda r: r["fills"][0].update(decided=r["fills"][0]["date"]), "decided")
        self.reject(lambda r: r["fills"][0].update(decided="d00"), "decided")

    def test_cash_after_must_match_replay(self):
        self.reject(lambda r: r["fills"][0].update(cash_after=r["fills"][0]["cash_after"] + 1), "cash_after")

    def test_equity_curve_recomputed(self):
        def bump(r):
            d, e = r["equity"][3]
            r["equity"][3] = (d, e + 1)
        self.reject(bump, "equity")

    def test_equity_dates_must_be_the_run_calendar(self):
        self.reject(lambda r: r["equity"].pop(2), "equity")

    def test_ending_cash_and_shares_checked(self):
        self.reject(lambda r: r.update(cash=r["cash"] + 1), "ending cash")
        self.reject(lambda r: r["shares"].update(A=r["shares"]["A"] + 1), "ending shares")

    def test_snapshots_recomputed(self):
        self.reject(lambda r: r["snapshots"][2].update(cash=r["snapshots"][2]["cash"] + 1), "snapshot")
        self.reject(lambda r: r["snapshots"][2]["shares"].update(A=r["snapshots"][2]["shares"]["A"] + 1), "snapshot")

    def test_corporate_action_events_replayed(self):
        def bump(r):
            e = next(e for e in r["events"] if e["event"] == "split")
            e["cash_in_lieu"] += 1
        self.reject(bump, "split event")

        def drop(r):
            r["events"][:] = [e for e in r["events"] if e["event"] != "dividend"]
        self.reject(drop, "dividend event")

    def test_negative_cash_or_shares_rejected(self):
        def over(r):
            f = r["fills"][0]
            f.update(shares=f["shares"] * 1000, filled_shares=f["shares"] * 1000, requested_shares=f["shares"] * 1000)
        ok, det = ev.reconcile(self.bars, self._mut(over))
        self.assertFalse(ok)

    def _mut(self, fn):
        r = copy.deepcopy(self.r)
        fn(r)
        return r


if __name__ == "__main__":
    unittest.main()
