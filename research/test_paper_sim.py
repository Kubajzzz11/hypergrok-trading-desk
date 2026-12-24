import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev  # noqa: E402

FREE = ps.Costs()


def hold_all(sym):
    return lambda date, hist: {sym: D(1)}


class SimTests(unittest.TestCase):
    def test_timing_close_decision_next_open_fill(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (102, 105)}})
        r = ps.run(bars, hold_all("A"), 1000, FREE)
        f = r["fills"][0]
        self.assertEqual((f["date"], f["decided"], f["price"], f["shares"]), ("d2", "d1", D(102), D(9)))
        self.assertEqual(r["cash"], D(82))                    # 1000 - 9*102
        self.assertEqual(r["equity"][-1][1], D(1027))         # 82 + 9*105
        self.assertEqual(r["events"][-1]["event"], "final_decision_not_filled")

    def test_no_lookahead(self):
        bars = ps.make_bars({"A": {f"d{i}": (100, 100) for i in range(1, 5)}})
        seen = []

        def strat(date, hist):
            seen.append((date, hist["A"][-1][0], len(hist["A"])))
            return {}
        ps.run(bars, strat, 1000, FREE)
        self.assertEqual(seen, [("d1", "d1", 1), ("d2", "d2", 2), ("d3", "d3", 3), ("d4", "d4", 4)])

    def test_costs_buy_and_sell(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100), "d3": (110, 110)}})
        costs = ps.Costs(fee_bps=10, spread_bps=20, slippage_bps=5)  # adverse 15 bps
        flip = lambda date, h: {"A": D(1)} if date == "d1" else {}
        r = ps.run(bars, flip, 1000, costs)
        buy, sell = r["fills"]
        self.assertEqual(buy["price"], D("100.15"))
        self.assertEqual(buy["shares"], D(9))
        self.assertEqual(buy["fee"], D("0.90135"))
        self.assertEqual(buy["cash_after"], D("97.74865"))
        self.assertEqual(sell["price"], D("109.835"))
        self.assertEqual(sell["fee"], D("0.988515"))
        self.assertEqual(r["cash"], D("1085.275135"))

    def test_split_and_dividend(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100), "d3": (50, 52, "0.5", 2)}})
        r = ps.run(bars, hold_all("A"), 1000, FREE)
        # d2 buy 10 @100 -> cash 0. d3: split -> 20 sh, dividend 0.5*20=10 cash; rebalance buys 0 (10 cash < 50).
        self.assertEqual(r["shares"]["A"], D(20))
        self.assertEqual(r["cash"] - 0, D(10) - sum(f["shares"] * f["price"] for f in r["fills"] if f["date"] == "d3"))
        ev_names = [e["event"] for e in r["events"]]
        self.assertEqual(ev_names.count("split"), 1)
        self.assertEqual(ev_names.count("dividend"), 1)
        self.assertEqual(r["equity"][-1][1], D(20) * 52 + r["cash"])
        # split-adjusted history for strategies: d1,d2 closes halved
        adj = ps.split_adjusted_closes(bars, "A", "d3")
        self.assertEqual([p for _, p in adj], [D(50), D(50), D(52)])

    def test_missing_data_skips_fill(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d3": (100, 100)}, "B": {"d1": (10, 10), "d2": (10, 10), "d3": (10, 10)}})
        r = ps.run(bars, lambda d, h: {"A": D("0.5"), "B": D("0.5")}, 1000, FREE)
        d2 = [e for e in r["events"] if e["date"] == "d2" and e["event"] == "skipped_missing_bar"]
        self.assertEqual([e["symbol"] for e in d2], ["A"])
        self.assertEqual([(f["date"], f["symbol"]) for f in r["fills"] if f["date"] == "d2"], [("d2", "B")])
        self.assertGreaterEqual(r["cash"], 0)

    def test_no_leverage(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100)}})
        with self.assertRaises(ValueError):
            ps.run(bars, lambda d, h: {"A": D("1.01")}, 1000, FREE)
        with self.assertRaises(ValueError):
            ps.run(bars, lambda d, h: {"A": D("-0.1")}, 1000, FREE)
        # high costs never push cash negative
        r = ps.run(bars, hold_all("A"), 1000, ps.Costs(fee_bps=1000))
        self.assertGreaterEqual(r["cash"], 0)

    def test_deterministic_replay_and_reconcile(self):
        rows = {s: {f"d{i:02d}": (100 + i + k, 100 + i + k + (i % 3)) for i in range(1, 31)} for k, s in enumerate("AB")}
        rows["A"]["d20"] = (60, 61, "0.2", 2)
        bars = ps.make_bars(rows)
        costs = ps.Costs(5, 10, 2)
        strat = lambda: ps.sma_trend(2, 5, ["A", "B"])
        r1, r2 = ps.run(bars, strat(), 5000, costs), ps.run(bars, strat(), 5000, costs)
        self.assertEqual(r1["log_sha256"], r2["log_sha256"])
        ok, _ = ev.reconcile(bars, r1)
        self.assertTrue(ok)
        r1["fills"][0]["fee"] += 1  # tampered log must fail independent reconciliation
        self.assertFalse(ev.reconcile(bars, r1)[0])

    def test_baseline_end_to_end_and_metrics(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 110), "d3": (110, 99)}})
        r = ps.run(bars, ps.equal_weight_hold(["A"]), 1000, FREE)
        m = ev.metrics(r)
        # buy 10 @100; d2 equity 1100; d3 close 99 -> 990
        self.assertEqual(r["equity"][-1][1], D(990))
        self.assertEqual(m["total_return"], D("-0.01"))
        self.assertEqual(m["max_drawdown_close_sampled"], D(110) / D(1100))  # 1100 -> 990 = 0.1
        self.assertEqual(m["max_drawdown_close_sampled"], D("0.1"))

    def test_chronological_split(self):
        parts = ps.chronological_split([f"d{i:02d}" for i in range(1, 21)])
        self.assertEqual([len(p) for p in parts], [10, 5, 5])
        self.assertEqual(parts[2][-1], "d20")
        self.assertLess(parts[0][-1], parts[1][0])
        self.assertLess(parts[1][-1], parts[2][0])


if __name__ == "__main__":
    unittest.main()
