"""Synthetic-only tests for momentum_trend_v1. They check logic, not profitability."""
import os
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal as D, localcontext

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev, momentum_trend as mt  # noqa: E402


def weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


DATES = weekdays(date(2020, 1, 1), 320)


def path(g, a, n=320, base=100):
    """Deterministic closes: base*(1+g)^k*(1+a*(-1)^k). g = drift, a = alternating noise (gives volatility)."""
    with localcontext() as ctx:
        ctx.prec = 50
        return [D(base) * (1 + D(str(g))) ** k * (1 + D(str(a)) * (-1) ** k) for k in range(n)]


def hist(paths, upto, dates=DATES):
    return {s: [(d, c) for d, c in zip(dates, cl) if d <= upto] for s, cl in paths.items()}


def first_sessions(dates):
    return [d for i, d in enumerate(dates) if i == 0 or d[:7] != dates[i - 1][:7]]


# First month-start session with >= 253 sessions of history.
R1 = next(d for d in first_sessions(DATES) if DATES.index(d) >= 252)
R2 = first_sessions(DATES)[first_sessions(DATES).index(R1) + 1]
NON_REB = DATES[DATES.index(R1) + 1]


def bars_from(paths, dates=DATES, extra=None):
    rows = {}
    for s, cl in paths.items():
        rows[s] = {d: (c, c) + tuple((extra or {}).get((s, d), ())) for d, c in zip(dates, cl)}
    return ps.make_bars(rows)


def rows(strat, date_, symbol=None):
    return [r for r in strat.diagnostics if r["date"] == date_ and (symbol is None or r["symbol"] == symbol)]


class FeatureTests(unittest.TestCase):
    def test_exact_lookback_and_skip_boundaries(self):
        c = [D(100)] * 253
        self.assertEqual(mt.features(c[:252])["momentum"], None)       # one session short
        self.assertEqual(mt.classify(mt.features(c[:252])), "insufficient_history")
        c[0], c[252 - 21] = D(100), D(125)                            # start = idx 0, end = idx n-1-21 = 231
        self.assertEqual(mt.features(c)["momentum"], D("0.25"))
        c2 = list(c)
        c2[252 - 20] = D(1000)                                        # inside the skip window: ignored
        c2[252] = D(1)
        self.assertEqual(mt.features(c2)["momentum"], D("0.25"))
        c3 = list(c)
        c3[252 - 22] = D(1)                                           # older than end, newer than start: ignored
        self.assertEqual(mt.features(c3)["momentum"], D("0.25"))
        c4 = list(c)
        c4[1] = D(1)                                                  # one session after the start: ignored
        self.assertEqual(mt.features(c4)["momentum"], D("0.25"))
        c5 = list(c)
        c5[0] = D(50)                                                 # the start close itself matters
        self.assertEqual(mt.features(c5)["momentum"], D("1.5"))

    def test_sma_window_includes_decision_close_and_exactly_200(self):
        c = [D(100)] * 253
        c[231] = D(125)                                               # inside last 200 (idx 53..252)
        f = mt.features(c)
        self.assertEqual(f["sma"], D("100.125"))
        self.assertFalse(f["trend_ok"])                               # close 100 < 100.125
        c[252] = D(101)
        self.assertEqual(mt.features(c)["sma"], D("100.130"))
        self.assertTrue(mt.features(c)["trend_ok"])                   # 101 > 100.13, includes decision close
        c[52] = D(5000)                                               # just outside the window
        self.assertEqual(mt.features(c)["sma"], D("100.130"))
        c[53] = D(5000)                                               # first index inside the window
        self.assertNotEqual(mt.features(c)["sma"], D("100.130"))

    def test_vol_uses_exactly_last_20_returns(self):
        c = [D(100)] * 253
        base = mt.features(c)["vol"]
        self.assertEqual(base, 0)
        c[232] = D(101)                                               # idx 232 = n-21: first close of the 21 used
        self.assertGreater(mt.features(c)["vol"], 0)
        c = [D(100)] * 253
        c[231] = D(101)                                               # idx 231 = n-22: not used
        self.assertEqual(mt.features(c)["vol"], 0)
        # alternating +1% / -1% returns: mean 0, sample var = 20*0.0001/19
        c = [D(100)] * 253
        for i in range(232, 253):
            c[i] = c[i - 1] * (D("1.01") if (i - 232) % 2 == 0 else D("0.99"))
        v = mt.features(c)["vol"]
        with localcontext() as ctx:
            ctx.prec = 50
            rets = [c[i] / c[i - 1] - 1 for i in range(233, 253)]
            m = sum(rets) / 20
            expected = (sum((r - m) ** 2 for r in rets) / 19).sqrt()
        self.assertEqual(v, expected)
        self.assertGreater(v, D("0.0100"))

    def test_classify_priority(self):
        ok = {"momentum": D("0.1"), "trend_ok": True, "vol": D("0.01")}
        self.assertEqual(mt.classify(ok), "eligible")
        self.assertEqual(mt.classify({**ok, "momentum": None}), "insufficient_history")
        self.assertEqual(mt.classify({**ok, "momentum": D(0), "trend_ok": False}), "momentum_not_positive")
        self.assertEqual(mt.classify({**ok, "trend_ok": False}), "below_trend")
        self.assertEqual(mt.classify({**ok, "vol": D(0)}), "vol_zero")

    def test_params_frozen(self):
        with self.assertRaises(TypeError):
            mt.PARAMS["max_positions"] = 5
        self.assertEqual((mt.PARAMS["lookback_sessions"], mt.PARAMS["skip_sessions"], mt.PARAMS["sma_sessions"],
                          mt.PARAMS["vol_sessions"], mt.PARAMS["max_positions"], mt.PARAMS["per_asset_cap"]),
                         (252, 21, 200, 20, 3, D("0.40")))


class SizingTests(unittest.TestCase):
    def test_inverse_vol_cap_and_cash_remainder(self):
        w = mt.size_weights({"A": D("0.01"), "B": D("0.02"), "C": D("0.04")})
        # inverse vols 100:50:25 -> 4/7, 2/7, 1/7; 4/7 capped to 0.40 (excess stays cash, not redistributed)
        self.assertEqual(w, {"A": D("0.4"), "B": D("0.28571428"), "C": D("0.14285714")})
        self.assertEqual(sum(w.values()), D("0.82857142"))

    def test_equal_vol_three_assets_sum_below_one(self):
        w = mt.size_weights({"A": D("0.02"), "B": D("0.02"), "C": D("0.02")})
        self.assertEqual(set(w.values()), {D("0.33333333")})
        self.assertLess(sum(w.values()), 1)

    def test_single_and_pair_use_cap(self):
        self.assertEqual(mt.size_weights({"A": D("0.02")}), {"A": D("0.4")})
        self.assertEqual(mt.size_weights({"A": D("0.02"), "B": D("0.02")}), {"A": D("0.4"), "B": D("0.4")})
        self.assertEqual(mt.size_weights({}), {})


class TimingTests(unittest.TestCase):
    def test_first_session_with_missing_sessions_and_month_transitions(self):
        h = {"A": [("2021-02-26", 1), ("2021-03-02", 1)]}
        self.assertTrue(mt.is_first_session("2021-03-02", h))          # 03-01 missing for everyone
        h["B"] = [("2021-03-01", 1)]
        self.assertFalse(mt.is_first_session("2021-03-02", h))         # B has an earlier March session
        self.assertTrue(mt.is_first_session("2021-03-01", {"B": h["B"]}))
        self.assertTrue(mt.is_first_session("2021-01-04", {"A": [("2020-12-31", 1), ("2021-01-04", 1)]}))
        self.assertTrue(mt.is_first_session("2021-01-04", {"A": [("2020-01-05", 1), ("2021-01-04", 1)]}))  # same month, other year
        with self.assertRaises(ValueError):
            mt.is_first_session("d1", {})

    def test_rebalance_dates_follow_union_calendar(self):
        paths = {"A": path("0.002", "0.005"), "B": path("0.001", "0.005")}
        feb, i = R2, DATES.index(R2)

        def drive(missing):  # missing: {symbol: set(dates absent for that symbol)}
            s = mt.MomentumTrendV1(["A", "B"])
            for d in DATES[i - 2:i + 3]:
                if all(d in missing.get(k, ()) for k in paths):
                    continue  # not a session for any symbol: the sim would never call the strategy
                s(d, {k: [(x, c) for x, c in zip(DATES, paths[k]) if x <= d and x not in missing.get(k, ())]
                      for k in paths})
            return s
        # A missing the first Feb session, B present: rebalance still on that date
        s = drive({"A": {feb}})
        self.assertEqual([r["date"] for r in s.diagnostics if r["rebalance"] and r["symbol"] == "A"], [feb])
        # both missing it: rebalance moves to the next available session, exactly once
        s2 = drive({"A": {feb}, "B": {feb}})
        nxt = DATES[i + 1]
        self.assertEqual(sorted({r["date"] for r in s2.diagnostics if r["rebalance"]}), [nxt])
        self.assertFalse(any(r["rebalance"] for r in s2.diagnostics if r["date"] > nxt))

    def test_non_rebalance_day_is_no_order_none(self):
        s = mt.MomentumTrendV1(["A"])
        p = {"A": path("0.002", "0.005")}
        self.assertIsNotNone(s(R1, hist(p, R1)))
        self.assertIsNone(s(NON_REB, hist(p, NON_REB)))
        r = rows(s, NON_REB)
        self.assertEqual((len(r), r[0]["action"], r[0]["rebalance"], r[0]["symbol"]), (1, "NO_ORDER", False, None))


class DecisionTests(unittest.TestCase):
    def test_buy_hold_sell_no_trade_and_all_cash(self):
        up = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005"), "C": path("-0.002", "0.005")}
        s = mt.MomentumTrendV1(["A", "B", "C"])
        w1 = s(R1, hist(up, R1))
        self.assertEqual(set(w1), {"A", "B"})
        act = {r["symbol"]: r["action"] for r in rows(s, R1)}
        self.assertEqual(act, {"A": "BUY", "B": "BUY", "C": "NO_TRADE"})
        self.assertEqual(rows(s, R1, "C")[0]["reason"], "momentum_not_positive")
        # next rebalance: A still qualifies (HOLD), B now a decaying path (SELL), C still out
        nxt = {"A": up["A"], "B": path("-0.002", "0.005"), "C": up["C"]}
        w2 = s(R2, hist(nxt, R2))
        self.assertEqual(set(w2), {"A"})
        act = {r["symbol"]: r["action"] for r in rows(s, R2)}
        self.assertEqual(act, {"A": "HOLD", "B": "SELL", "C": "NO_TRADE"})
        self.assertEqual(rows(s, R2, "A")[0]["target_weight"], D("0.4"))
        self.assertEqual(rows(s, R2, "B")[0]["prev_weight"] > 0, True)
        # all candidates fail -> explicit all-cash target {} (not None), A is sold
        down = {k: path("-0.002", "0.005") for k in "ABC"}
        s3 = mt.MomentumTrendV1(["A", "B", "C"])
        s3(R1, hist(up, R1))
        w3 = s3(R2, hist(down, R2))
        self.assertEqual(w3, {})
        self.assertEqual({r["symbol"]: r["action"] for r in rows(s3, R2)}, {"A": "SELL", "B": "SELL", "C": "NO_TRADE"})
        self.assertTrue(all(r["cash_weight"] == 1 and r["exposure"] == 0 for r in rows(s3, R2)))
        # never-held symbols with nothing qualifying: pure NO_TRADE, all cash
        s4 = mt.MomentumTrendV1(["A", "B", "C"])
        self.assertEqual(s4(R1, hist(down, R1)), {})
        self.assertEqual({r["action"] for r in rows(s4, R1)}, {"NO_TRADE"})

    def test_action_semantics_against_previous_target_weight(self):
        up = {"A": path("0.003", "0.005"), "C": path("-0.002", "0.005")}
        probe = mt.MomentumTrendV1(["A", "C"])
        w = probe(R1, hist(up, R1))["A"]
        self.assertGreater(w, 0)

        def act(prev_a, data=up):
            s = mt.MomentumTrendV1(["A", "C"])
            s._prev = {"A": D(prev_a), "C": D(0)}   # synthetic previous target
            s(R1, hist(data, R1))
            return {r["symbol"]: r["action"] for r in rows(s, R1)}

        self.assertEqual(act(0)["A"], "BUY")                      # open
        self.assertEqual(act(w / 2)["A"], "BUY")                  # increase
        self.assertEqual(act(w + D("0.1"))["A"], "SELL")          # decrease
        self.assertEqual(act(w)["A"], "HOLD")                     # unchanged and held
        down = {"A": path("-0.002", "0.005"), "C": up["C"]}
        self.assertEqual(act(w, down)["A"], "SELL")               # close
        self.assertEqual(act(0, down), {"A": "NO_TRADE", "C": "NO_TRADE"})  # never held, unselected
        self.assertEqual(act(w)["C"], "NO_TRADE")                 # unselected, zero before and now

    def test_insufficient_history_and_missing_symbol(self):
        d = DATES[251]                                                   # only 252 sessions of history
        s = mt.MomentumTrendV1(["A"])
        short = {"A": [(x, c) for x, c in zip(DATES, path("0.002", "0.005")) if x <= d]}
        self.assertEqual(len(short["A"]), 252)
        out = s(first_sessions(DATES)[-4], {"A": short["A"]})            # a rebalance date with < 253 sessions
        self.assertEqual(out, {})
        self.assertEqual(rows(s, first_sessions(DATES)[-4], "A")[0]["reason"], "insufficient_history")
        full = {"A": path("0.002", "0.005")}
        s2 = mt.MomentumTrendV1(["A", "B"])
        s2(R1, hist(full, R1))
        self.assertEqual(rows(s2, R1, "B")[0]["reason"], "no_history")

    def test_top3_selection_rank_and_deterministic_ties(self):
        gs = ["0.004", "0.003", "0.002", "0.001", "0.0005"]
        p = {f"S{i + 1}": path(g, "0.005") for i, g in enumerate(gs)}
        s = mt.MomentumTrendV1(list(p))
        w = s(R1, hist(p, R1))
        self.assertEqual(set(w), {"S1", "S2", "S3"})
        self.assertEqual({r["symbol"]: r["rank"] for r in rows(s, R1)}, {"S1": 1, "S2": 2, "S3": 3, "S4": 4, "S5": 5})
        self.assertEqual({r["symbol"] for r in rows(s, R1) if r["selected"]}, {"S1", "S2", "S3"})
        self.assertTrue(all(r["reason"] == "eligible" for r in rows(s, R1)))
        self.assertLessEqual(sum(w.values()), 1)
        self.assertTrue(all(v <= D("0.4") for v in w.values()))
        # exact ties: identical paths -> symbol order decides, regardless of constructor order
        same = {k: path("0.002", "0.005") for k in "DCBA"}
        s2 = mt.MomentumTrendV1(["D", "C", "B", "A"])
        w2 = s2(R1, hist(same, R1))
        self.assertEqual(set(w2), {"A", "B", "C"})
        self.assertEqual(set(w2.values()), {D("0.33333333")})
        self.assertEqual({r["symbol"]: r["rank"] for r in rows(s2, R1)}, {"A": 1, "B": 2, "C": 3, "D": 4})

    def test_rebalance_weights_follow_inverse_vol(self):
        p = {"A": path("0.002", "0.002"), "B": path("0.002", "0.004")}   # B is noisier
        s = mt.MomentumTrendV1(["A", "B"])
        s(R1, hist(p, R1))
        va, vb = rows(s, R1, "A")[0]["vol"], rows(s, R1, "B")[0]["vol"]
        self.assertLess(va, vb)
        wa, wb = rows(s, R1, "A")[0]["target_weight"], rows(s, R1, "B")[0]["target_weight"]
        self.assertGreaterEqual(wa, wb)                                  # lower vol never gets less weight


class PointInTimeTests(unittest.TestCase):
    PATHS = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005"), "C": path("-0.001", "0.005")}
    END = R2

    def test_future_bars_do_not_change_earlier_diagnostics(self):
        full = mt.run_candidate(bars_from(self.PATHS), list(self.PATHS), 100000, ps.Costs())
        cut_i = DATES.index(self.END)
        # truncate the data after END; and separately replace every later bar with wild values
        short = {k: v[:cut_i + 1] for k, v in self.PATHS.items()}
        a = mt.run_candidate(bars_from(short, DATES[:cut_i + 1]), list(self.PATHS), 100000, ps.Costs())
        wild = {k: v[:cut_i + 1] + [D(1)] * (len(v) - cut_i - 1) for k, v in self.PATHS.items()}
        b = mt.run_candidate(bars_from(wild), list(self.PATHS), 100000, ps.Costs())
        pick = lambda r: [x for x in r["diagnostics"] if x["date"] <= self.END]
        self.assertEqual(pick(a), pick(full))
        self.assertEqual(pick(b), pick(full))

    def test_no_future_split_leakage(self):
        base = path("0.002", "0.005")
        sd = DATES[300]
        # Raw series halves at index 300 with a 2:1 split on that date.
        raw = base[:300] + [c / 2 for c in base[300:]]
        extra = {("A", sd): (2,)}
        # open = close here, so extra supplies dividend=? -> fix tuple: (dividend, split)
        extra = {("A", sd): (0, 2)}
        bars = bars_from({"A": raw}, extra=extra)
        before = DATES[299]
        h_before = ps.split_adjusted_closes(bars, "A", before)
        no_split = ps.split_adjusted_closes(bars_from({"A": base[:300] + base[300:]}), "A", before)
        self.assertEqual([c for _, c in h_before], [c for _, c in no_split])     # split on d300 unknown at d299
        h_on = ps.split_adjusted_closes(bars, "A", sd)
        self.assertEqual(h_on[0][1], base[0] / 2)                                # known from its own date on
        self.assertEqual(h_on[-1][1], raw[300])
        # strategy features at d299 are identical whether or not the future split exists in the data
        f1 = mt.features([c for _, c in h_before])
        f2 = mt.features([c for _, c in no_split])
        self.assertEqual(f1, f2)
        # after the split date, momentum is continuous (no fake crash from the halved price)
        f3 = mt.features([c for _, c in ps.split_adjusted_closes(bars, "A", sd)])
        self.assertGreater(f3["momentum"], 0)

    def test_dividends_do_not_enter_signals_only_cash(self):
        p = {"A": path("0.003", "0.005")}
        plain = mt.run_candidate(bars_from(p), ["A"], 100000, ps.Costs())
        div = mt.run_candidate(bars_from(p, extra={("A", DATES[290]): (D("0.5"),)}), ["A"], 100000, ps.Costs())
        self.assertEqual(plain["diagnostics_sha256"], div["diagnostics_sha256"])   # signals are price-only
        self.assertTrue(any(e.get("event") == "dividend" for e in div["result"]["events"]))
        self.assertNotEqual(plain["result"]["log_sha256"], div["result"]["log_sha256"])


class EndToEndTests(unittest.TestCase):
    PATHS = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005"), "C": path("-0.001", "0.005")}

    def test_orders_only_after_rebalance_dates_and_invariants(self):
        out = mt.run_candidate(bars_from(self.PATHS), list(self.PATHS), 100000, ps.Costs(fee_bps=5, slippage_bps=5))
        res = out["result"]
        reb = {r["date"] for r in out["diagnostics"] if r["rebalance"]}
        self.assertTrue(reb)
        for d in res["decisions"]:
            if d["date"] in reb:
                self.assertIsNotNone(d["weights"])
            else:
                self.assertIsNone(d["weights"])                              # explicit HOLD
        nxt = {DATES[DATES.index(d) + 1] for d in reb if DATES.index(d) + 1 < len(DATES)}
        self.assertTrue(res["fills"])
        self.assertTrue(all(f["date"] in nxt and f["decided"] in reb for f in res["fills"]))
        self.assertEqual([f for f in res["fills"] if f["date"] < DATES[253]], [])  # nothing during warm-up
        self.assertTrue(res["cash"] >= 0 and all(v >= 0 for v in res["shares"].values()))
        ok, _ = ev.reconcile(bars_from(self.PATHS), res)
        self.assertTrue(ok)

    def test_deterministic_and_diag_hash_bound_to_sim_log(self):
        a = mt.run_candidate(bars_from(self.PATHS), list(self.PATHS), 100000, ps.Costs())
        b = mt.run_candidate(bars_from(self.PATHS), list(self.PATHS), 100000, ps.Costs())
        self.assertEqual((a["diagnostics_sha256"], a["candidate_sha256"], a["result"]["log_sha256"]),
                         (b["diagnostics_sha256"], b["candidate_sha256"], b["result"]["log_sha256"]))
        self.assertNotEqual(a["candidate_sha256"], a["result"]["log_sha256"])
        c = mt.run_candidate(bars_from(self.PATHS), list(self.PATHS), 100001, ps.Costs())
        self.assertNotEqual(a["candidate_sha256"], c["candidate_sha256"])
        # existing simulator API unchanged: plain run() on the same strategy gives the same sim log
        plain = ps.run(bars_from(self.PATHS), mt.MomentumTrendV1(list(self.PATHS)), 100000, ps.Costs())
        self.assertEqual(plain["log_sha256"], a["result"]["log_sha256"])


if __name__ == "__main__":
    unittest.main()
