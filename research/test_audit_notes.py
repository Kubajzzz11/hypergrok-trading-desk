"""Issue #36 step E: L3 standalone precision, L4 history construction, L7 mid-month start (L6 is documented)."""
import os
import sys
import unittest
from decimal import Decimal as D, localcontext
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import momentum_trend as mt, paper_sim as ps  # noqa: E402
from research.test_momentum_trend import DATES, R1, R2, path, hist, bars_from, rows  # noqa: E402

REF_SPLIT_ADJUSTED = ps.split_adjusted_closes   # the unmodified reference implementation


class StandalonePrecisionTests(unittest.TestCase):
    def test_diagnostics_do_not_depend_on_the_ambient_decimal_context(self):
        p = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005"), "C": path("0.0015", "0.004"),
             "D": path("-0.002", "0.005")}
        h = hist(p, R1)
        ref = mt.MomentumTrendV1(list(p))
        with localcontext() as ctx:
            ctx.prec = 50
            w_ref = ref(R1, h)
        for prec in (6, 12, 28):
            s = mt.MomentumTrendV1(list(p))
            with localcontext() as ctx:
                ctx.prec = prec
                w = s(R1, h)
            self.assertEqual(w, w_ref, prec)
            self.assertEqual(s.diagnostics, ref.diagnostics, prec)
            self.assertEqual(s.diagnostics_sha256(), ref.diagnostics_sha256(), prec)

    def test_exposure_and_cash_weight_are_exact(self):
        s = mt.MomentumTrendV1(["A", "B", "C"])
        p = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005"), "C": path("0.0015", "0.004")}
        with localcontext() as ctx:
            ctx.prec = 6
            w = s(R1, hist(p, R1))
        r = rows(s, R1, "A")[0]
        self.assertEqual(r["exposure"], sum(w.values(), D(0)))
        self.assertEqual(r["exposure"] + r["cash_weight"], D(1))


class HistoryConstructionTests(unittest.TestCase):
    def _record(self, bars, **kw):
        seen = []

        def strat(date, history):
            seen.append((date, {s: list(v) for s, v in history.items()}))
            return None
        ps.run(bars, strat, 1000, ps.Costs(), **kw)
        return seen

    def _assert_equivalent(self, bars, **kw):
        for date, history in self._record(bars, **kw):
            with localcontext() as ctx:
                ctx.prec = 50                      # the simulator's precision
                expect = {s: REF_SPLIT_ADJUSTED(bars, s, date) for s in bars if any(d <= date for d in bars[s])}
            self.assertEqual(history, expect, date)

    def test_equivalent_to_split_adjusted_closes_with_splits_gaps_and_late_listings(self):
        rows_ = {
            "A": {f"d{i:02d}": (100 + i, 100 + i) for i in range(1, 21)},
            "B": {f"d{i:02d}": (50 + i, 50 + i) for i in range(1, 21) if i not in (4, 9)},     # missing bars
            "C": {f"d{i:02d}": (20 + i, 20 + i) for i in range(8, 21)},                          # late listing
            "E": {f"d{i:02d}": (30 + i, 30 + i) for i in range(1, 6)},                           # ends early
        }
        rows_["A"]["d07"] = (60, 60, 0, 2)          # 2:1 split
        rows_["A"]["d15"] = (30, 31, "0.1", D("1.5"))   # 3:2 split plus dividend
        rows_["B"]["d12"] = (10, 11, 0, D("0.25"))  # reverse split
        rows_["C"]["d10"] = (22, 23, "0.2")         # dividend only
        bars = ps.make_bars(rows_)
        self._assert_equivalent(bars)
        self._assert_equivalent(bars, start="d06", end="d17")       # bars before start still feed history

    def test_split_free_history_does_not_recompute_per_date(self):
        bars = ps.make_bars({s: {f"d{i:02d}": (10 + i, 10 + i) for i in range(1, 15)} for s in "AB"})
        with mock.patch.object(ps, "split_adjusted_closes", wraps=REF_SPLIT_ADJUSTED) as m:
            self._assert_equivalent(bars)
            hist_calls = m.call_count
        # the equivalence check calls the unpatched reference; the mock only sees calls made by the simulator
        self.assertEqual(hist_calls, 0)

    def test_history_lists_are_independent_copies(self):
        bars = ps.make_bars({"A": {f"d{i}": (10, 10) for i in range(1, 5)}})
        seen = []

        def strat(date, history):
            history["A"].append(("junk", D(1)))      # a strategy mutating its input must not corrupt later dates
            seen.append(date)
            return None
        ps.run(bars, strat, 1000, ps.Costs())
        self._assert_equivalent(bars)


class MidMonthStartTests(unittest.TestCase):
    P = {"A": path("0.003", "0.005"), "B": path("0.002", "0.005")}

    def rebalance_dates(self, **kw):
        out = mt.run_candidate(bars_from(self.P), ["A", "B"], 100000, ps.Costs(), **kw)
        return [r["date"] for r in out["diagnostics"] if r["rebalance"] and r["symbol"] == "A"], out

    def test_mid_month_start_with_prior_bars_waits_for_next_first_session(self):
        mid = DATES[DATES.index(R1) + 3]
        full, _ = self.rebalance_dates()
        part, out = self.rebalance_dates(start=mid)
        self.assertNotIn(mid, part)                       # the month's first session lies before `start`
        self.assertEqual(part[0], R2)
        self.assertEqual(part, [d for d in full if d >= mid])   # same rule, no silent change
        self.assertEqual([f for f in out["result"]["fills"] if f["date"] < DATES[DATES.index(R2) + 1]], [])
        self.assertEqual(out["result"]["equity"][0][0], mid)

    def test_start_without_prior_bars_treats_first_available_date_as_first_session(self):
        mid = DATES[DATES.index(R1) + 3]
        bars = bars_from({s: v[DATES.index(mid):] for s, v in self.P.items()}, DATES[DATES.index(mid):])
        out = mt.run_candidate(bars, ["A", "B"], 100000, ps.Costs())
        first = [r for r in out["diagnostics"] if r["date"] == mid and r["rebalance"]]
        self.assertTrue(first)                            # no earlier session exists in the data
        self.assertEqual({r["reason"] for r in first}, {"insufficient_history"})   # so it can only go to cash


if __name__ == "__main__":
    unittest.main()
