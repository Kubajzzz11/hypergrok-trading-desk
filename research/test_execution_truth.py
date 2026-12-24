"""Issue #36 step A: execution truth. Requested vs filled quantities, skipped orders, realised-holdings snapshots.

Synthetic fixtures only. Targets (decisions) stay separate from realised holdings (fills, snapshots).
"""
import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps  # noqa: E402

FREE = ps.Costs()


def flat(n, price=100, symbols="A"):
    return ps.make_bars({s: {f"d{i}": (price, price) for i in range(1, n + 1)} for s in symbols})


class RequestedVersusFilledTests(unittest.TestCase):
    def test_partial_buy_logs_requested_filled_and_partial(self):
        # target 10 shares at 100 (cash 1000), but a 10% fee makes only 9 affordable
        r = ps.run(flat(3), lambda d, h: {"A": D(1)} if d == "d1" else None, 1000, ps.Costs(fee_bps=1000))
        f = r["fills"][0]
        self.assertEqual((f["requested_shares"], f["filled_shares"], f["shares"], f["partial"]),
                         (D(10), D(9), D(9), True))

    def test_full_fill_is_not_partial(self):
        r = ps.run(flat(3), lambda d, h: {"A": D(1)} if d == "d1" else None, 1000, FREE)
        f = r["fills"][0]
        self.assertEqual((f["requested_shares"], f["filled_shares"], f["partial"]), (D(10), D(10), False))

    def test_unaffordable_buy_is_logged_as_skipped_with_requested_quantity(self):
        bars = flat(3, symbols="AB")
        r = ps.run(bars, lambda d, h: {"A": D("0.9"), "B": D("0.1")} if d == "d1" else None, 1000,
                   ps.Costs(fee_bps=1000))
        sk = [e for e in r["events"] if e["event"] == "buy_unaffordable"]
        self.assertEqual(len(sk), 1)
        self.assertEqual((sk[0]["symbol"], sk[0]["requested_shares"], sk[0]["filled_shares"]),
                         ("B", D(1), D(0)))
        self.assertEqual(sk[0]["reason"], "insufficient_cash")
        # the later symbol was starved by the earlier one; it is visible, not silent
        self.assertEqual([f["symbol"] for f in r["fills"]], ["A"])

    def test_missing_bar_skip_has_reason_and_zero_filled(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d3": (100, 100)}, "B": {f"d{i}": (10, 10) for i in (1, 2, 3)}})
        r = ps.run(bars, lambda d, h: {"A": D("0.5"), "B": D("0.5")} if d == "d1" else None, 1000, FREE)
        sk = [e for e in r["events"] if e["event"] == "skipped_missing_bar"]
        self.assertEqual([(e["symbol"], e["filled_shares"], e["reason"]) for e in sk],
                         [("A", D(0), "no_bar_on_fill_date")])

    def test_schema_and_costs_are_recorded_in_the_result(self):
        costs = ps.Costs(fee_bps=5, spread_bps=10, slippage_bps=2)
        r = ps.run(flat(2), lambda d, h: {}, 1000, costs)
        self.assertEqual(r["schema_version"], ps.SIM_SCHEMA_VERSION)
        self.assertEqual(r["costs"], {"fee_bps": D(5), "spread_bps": D(10), "slippage_bps": D(2)})


class DecisionStatusTests(unittest.TestCase):
    def test_final_day_decision_is_marked_not_filled(self):
        r = ps.run(flat(3), lambda d, h: {"A": D(1)}, 1000, FREE)
        st = [(d["date"], d["status"]) for d in r["decisions"]]
        self.assertEqual(st, [("d1", "order_pending"), ("d2", "order_pending"), ("d3", "final_decision_not_filled")])
        self.assertEqual(r["decisions"][-1]["filled"], False)
        self.assertTrue(all(f["date"] != "d4" for f in r["fills"]))
        self.assertEqual(r["events"][-1]["event"], "final_decision_not_filled")

    def test_hold_status(self):
        r = ps.run(flat(3), lambda d, h: {"A": D(1)} if d == "d1" else None, 1000, FREE)
        self.assertEqual([d["status"] for d in r["decisions"]], ["order_pending", "hold", "final_decision_not_filled"])


class SnapshotTests(unittest.TestCase):
    def test_snapshot_per_session_matches_equity_and_sums_to_one(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 110), "d3": (120, 130)},
                             "B": {"d1": (50, 50), "d2": (50, 45), "d3": (40, 30)}})
        r = ps.run(bars, lambda d, h: {"A": D("0.5"), "B": D("0.25")} if d == "d1" else None, 1000, FREE)
        snaps = r["snapshots"]
        self.assertEqual([s["date"] for s in snaps], [d for d, _ in r["equity"]])
        for s, (_, eq) in zip(snaps, r["equity"]):
            self.assertEqual(s["equity"], eq)
            self.assertEqual(sum(s["market_value"].values(), D(0)) + s["cash"], eq)
            self.assertEqual(sum(s["weights"].values(), D(0)) + s["cash_weight"], D(1))
        # d2: bought 5 A @100 and 5 B @50 -> cash 250; closes A 110, B 45
        s2 = snaps[1]
        self.assertEqual((s2["shares"], s2["cash"]), ({"A": D(5), "B": D(5)}, D(250)))
        self.assertEqual(s2["market_value"], {"A": D(550), "B": D(225)})
        self.assertEqual(s2["equity"], D(1025))

    def test_snapshot_realised_weight_differs_from_target_weight(self):
        r = ps.run(flat(3, symbols="A"), lambda d, h: {"A": D("0.55")} if d == "d1" else None, 1000, FREE)
        self.assertEqual(r["decisions"][0]["weights"], {"A": D("0.55")})
        self.assertEqual(r["snapshots"][1]["weights"]["A"], D("0.5"))   # whole shares: 5 of a 5.5 target
        self.assertEqual(r["snapshots"][1]["cash_weight"], D("0.5"))

    def test_snapshot_flags_stale_close_when_bar_missing(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100), "d4": (100, 100)},
                             "B": {f"d{i}": (10, 10) for i in range(1, 5)}})
        r = ps.run(bars, lambda d, h: {"A": D("0.5")} if d == "d1" else None, 1000, FREE)
        by = {s["date"]: s for s in r["snapshots"]}
        self.assertEqual(by["d3"]["stale_close"], ["A"])
        self.assertEqual(by["d2"]["stale_close"], [])

    def test_snapshots_are_in_the_log_hash_and_deterministic(self):
        a = ps.run(flat(4), lambda d, h: {"A": D(1)} if d == "d1" else None, 1000, FREE)
        b = ps.run(flat(4), lambda d, h: {"A": D(1)} if d == "d1" else None, 1000, FREE)
        self.assertEqual(a["log_sha256"], b["log_sha256"])
        self.assertEqual(a["log_sha256"], ps.log_hash([a["decisions"], a["fills"], a["events"], a["equity"],
                                                       a["snapshots"]]))


if __name__ == "__main__":
    unittest.main()
