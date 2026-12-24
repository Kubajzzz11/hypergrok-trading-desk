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

    def test_true_buy_and_hold_multi_asset(self):
        bars = ps.make_bars({
            "A": {"d1": (100, 100), "d2": (100, 110), "d3": (120, 130), "d4": (150, 140), "d5": (90, 95)},
            "B": {"d1": (50, 50), "d2": (50, 45), "d3": (40, 30, 1), "d4": (25, 28), "d5": (80, 70, "0.5")},
        })
        r = ps.run(bars, ps.equal_weight_hold(["A", "B"]), 1000, FREE)
        self.assertEqual([(f["date"], f["symbol"], f["side"], f["shares"]) for f in r["fills"]],
                         [("d2", "A", "buy", D(5)), ("d2", "B", "buy", D(10))])  # initial allocation only
        self.assertEqual(r["decisions"][0]["weights"], {"A": D("0.5"), "B": D("0.5")})
        self.assertTrue(all(d["weights"] is None for d in r["decisions"][1:]))  # hold, not target weights
        self.assertEqual(r["shares"], {"A": D(5), "B": D(10)})
        self.assertEqual(r["cash"], D(15))                       # dividends only: 10*1 + 10*0.5
        self.assertEqual(r["equity"][-1][1], D(1190))            # 15 + 5*95 + 10*70
        self.assertFalse([e for e in r["events"] if e["event"] == "buy_unaffordable"])
        self.assertTrue(ev.reconcile(bars, r)[0])

    def test_hold_is_distinct_from_empty_target(self):
        bars = ps.make_bars({"A": {f"d{i}": (100, 100) for i in range(1, 5)}})
        plan = {"d1": {"A": D(1)}, "d2": None, "d3": {}, "d4": None}
        r = ps.run(bars, lambda d, h: plan[d], 1000, FREE)
        self.assertEqual([(f["date"], f["side"]) for f in r["fills"]], [("d2", "buy"), ("d4", "sell")])
        self.assertEqual(r["shares"]["A"], 0)

    def test_reconcile_is_bounded_to_run_dates(self):
        rows = {"A": {f"d{i}": (100, 100) for i in range(1, 8)}}
        rows["A"]["d1"] = (100, 100, "1", 2)      # before start
        rows["A"]["d6"] = (100, 100, "1", 2)      # after end
        rows["A"]["d7"] = (100, 100, "1")
        bars = ps.make_bars(rows)
        r = ps.run(bars, ps.equal_weight_hold(["A"]), 1000, FREE, start="d2", end="d5")
        self.assertEqual([d for d, _ in r["equity"]], ["d2", "d3", "d4", "d5"])
        self.assertEqual(r["shares"]["A"], D(10))
        self.assertTrue(ev.reconcile(bars, r)[0])  # unbounded replay would apply the d6 split and fail

    def test_reconcile_start_end_with_actions_and_fractional_costs(self):
        rows = {s: {f"d{i}": (D("33.33") + i + k, D("33.77") + i + k) for i in range(1, 9)} for k, s in enumerate("AB")}
        rows["A"]["d4"] = (20, 21, "0.17", D("1.5"))   # 3-for-2 inside the window
        rows["A"]["d9"] = (20, 21, "1", 2)
        bars = ps.make_bars(rows)
        costs = ps.Costs(D("7.7"), D("3.3"), D("1.3"))
        strat = ps.sma_trend(1, 2, ["A", "B"])
        r = ps.run(bars, strat, 5000, costs, start="d2", end="d8")
        self.assertTrue(r["fills"])
        self.assertTrue(ev.reconcile(bars, r)[0])

    def test_reconcile_precision_matches_simulator(self):
        # exact products exceed 28 digits; default-precision replay would round and disagree
        bars = ps.make_bars({"A": {"d1": ("123456789.123456789", 1), "d2": ("123456789.123456789", 1)}})
        costs = ps.Costs(D("7.77"), D("3.01"), D("1.5"))
        r = ps.run(bars, ps.equal_weight_hold(["A"]), D("10") ** 12, costs)
        self.assertTrue(r["fills"])
        self.assertGreater(len(str(r["fills"][0]["fee"]).replace(".", "")), 28)
        self.assertTrue(ev.reconcile(bars, r)[0])

    def test_fractional_split_cash_in_lieu(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100), "d3": (40, 40, "1", "1.5")}})
        r = ps.run(bars, lambda d, h: {"A": D(1)} if d == "d1" else None, 500, FREE)
        # d2 buy 5 @100; d3: 7.5 sh -> 7 whole + 0.5*40 = 20 cash in lieu; dividend 7*1
        self.assertEqual(r["shares"]["A"], D(7))
        self.assertEqual(r["cash"], D(27))
        sp = [e for e in r["events"] if e["event"] == "split"][0]
        self.assertEqual((sp["shares_after"], sp["cash_in_lieu"]), (D(7), D(20)))
        self.assertTrue(ev.reconcile(bars, r)[0])

    def test_reverse_split_can_leave_zero_shares(self):
        bars = ps.make_bars({"A": {"d1": (10, 10), "d2": (10, 10), "d3": (20, 20, "1", "0.05")}})
        r = ps.run(bars, lambda d, h: {"A": D("0.1")} if d == "d1" else None, 100, FREE)
        self.assertEqual(r["shares"]["A"], D(0))
        self.assertGreaterEqual(r["cash"], 0)
        self.assertTrue(ev.reconcile(bars, r)[0])

    def test_invalid_inputs_rejected(self):
        bad_rows = [(100, 100, 0, 0), (100, 100, 0, -1), (100, 100, -1, 1),
                    (100, 100, "NaN", 1), (100, 100, "Infinity", 1), (100, 100, 0, "NaN"),
                    (100, 100, 0, "Infinity"), ("NaN", 100), (100, "Infinity"), (0, 100), (100, -1)]
        for row in bad_rows:
            with self.assertRaises(ValueError, msg=str(row)):
                ps.make_bars({"A": {"d1": row}})
        with self.assertRaises(ValueError):
            ps.Bar(D(1), D(1), D(0), D(0))
        for kw in ({"spread_bps": 20000}, {"slippage_bps": 10000}, {"spread_bps": 10000, "slippage_bps": 5000},
                   {"fee_bps": "NaN"}, {"slippage_bps": "Infinity"}, {"fee_bps": -1}, {"fee_bps": 10000}):
            with self.assertRaises(ValueError, msg=str(kw)):
                ps.Costs(**{k: D(v) for k, v in kw.items()})
        ps.Costs(spread_bps=D("19998"), slippage_bps=D(0))  # adj 0.9999 still allowed
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100)}})
        for cash in ("NaN", "Infinity", 0, -5):
            with self.assertRaises(ValueError):
                ps.run(bars, hold_all("A"), D(cash), FREE)
        with self.assertRaises(ValueError):
            ps.run(bars, lambda d, h: {"A": D("NaN")}, 1000, FREE)

    def test_bar_normalizes_to_decimal(self):
        b = ps.Bar(100, "101.5", 1, 2)
        for v in (b.open, b.close, b.dividend, b.split):
            self.assertIsInstance(v, D)
        self.assertEqual(b.close, D("101.5"))
        self.assertEqual(ps.Bar(1, 1).dividend, D(0))

    def test_empty_or_reversed_date_range_rejected(self):
        bars = ps.make_bars({"A": {"d1": (100, 100), "d2": (100, 100)}})
        with self.assertRaises(ValueError):
            ps.run(bars, hold_all("A"), 1000, FREE, start="d2", end="d1")
        with self.assertRaises(ValueError):
            ps.run(bars, hold_all("A"), 1000, FREE, start="d9")
        with self.assertRaises(ValueError):
            ps.run({}, hold_all("A"), 1000, FREE)
        ps.run(bars, hold_all("A"), 1000, FREE, start="d1", end="d2")


if __name__ == "__main__":
    unittest.main()
