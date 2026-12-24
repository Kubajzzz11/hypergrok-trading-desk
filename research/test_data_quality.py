"""Issue #36 step C: sessions come from the union calendar, not from bar counts.

On a rebalance a symbol needs a bar on the decision date and every union-calendar session of the 253-session
lookback window; otherwise it is excluded with an explicit reason. Synthetic fixtures only.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import momentum_trend as mt  # noqa: E402
from research.test_momentum_trend import DATES, R1, path, rows  # noqa: E402

I = DATES.index(R1)          # index of the first rebalance with >= 253 sessions
NEED = 253                   # lookback_sessions + 1
UP_A, UP_B = path("0.003", "0.005"), path("0.002", "0.005")


def series(closes, lo=0, hi=None, drop=()):
    """(date, close) pairs for sessions lo..hi (inclusive) of DATES, minus dropped indexes."""
    hi = I if hi is None else hi
    return [(DATES[k], closes[k]) for k in range(lo, hi + 1) if k not in set(drop)]


def decide(a, b):
    s = mt.MomentumTrendV1(["A", "B"])
    out = s(R1, {"A": a, "B": b})
    return s, out


class SessionRequirementTests(unittest.TestCase):
    def test_valid_complete_sequence_is_eligible(self):
        s, out = decide(series(UP_A), series(UP_B))
        self.assertEqual({r["symbol"]: r["reason"] for r in rows(s, R1)}, {"A": "eligible", "B": "eligible"})
        self.assertEqual(set(out), {"A", "B"})
        self.assertEqual(rows(s, R1, "B")[0]["missing_sessions"], 0)

    def test_complete_window_gives_same_features_as_full_history(self):
        s, _ = decide(series(UP_A), series(UP_B))
        full = mt.features([c for _, c in series(UP_B)])
        r = rows(s, R1, "B")[0]
        self.assertEqual((r["momentum"], r["sma"], r["vol"], r["close"]),
                         (full["momentum"], full["sma"], full["vol"], full["close"]))

    def test_stale_last_bar_is_excluded(self):
        s, out = decide(series(UP_A), series(UP_B, hi=I - 1))     # B has no bar on the decision date
        r = rows(s, R1, "B")[0]
        self.assertEqual((r["reason"], r["selected"], r["last_bar_date"]), ("stale_last_bar", False, DATES[I - 1]))
        self.assertNotIn("B", out)
        self.assertEqual(rows(s, R1, "A")[0]["reason"], "eligible")

    def test_missing_session_inside_window_is_excluded_even_with_enough_bars(self):
        b = series(UP_B, drop=[I - 100])
        self.assertGreaterEqual(len(b), NEED)              # 252 bars would have passed the old bar-count rule
        s, out = decide(series(UP_A), b)
        r = rows(s, R1, "B")[0]
        self.assertEqual((r["reason"], r["missing_sessions"]), ("gapped_history", 1))
        self.assertNotIn("B", out)

    def test_window_boundaries(self):
        for k, expected in ((I - 252, "gapped_history"),      # the momentum start close
                            (I - 21, "gapped_history"),       # the momentum end close
                            (I - 1, "gapped_history"),
                            (I - 253, "eligible")):           # one session older than the window: not required
            s, _ = decide(series(UP_A), series(UP_B, drop=[k]))
            self.assertEqual(rows(s, R1, "B")[0]["reason"], expected, k)

    def test_new_listing_needs_a_full_window_of_real_history(self):
        for lo, expected in ((I - 100, "insufficient_history"),
                             (I - 251, "insufficient_history"),     # 252 sessions: one short
                             (I - 252, "eligible")):                # exactly 253 sessions
            s, out = decide(series(UP_A), series(UP_B, lo=lo))
            self.assertEqual(rows(s, R1, "B")[0]["reason"], expected, lo)
            self.assertEqual("B" in out, expected == "eligible")

    def test_gap_after_listing_is_a_gap_not_a_short_history(self):
        s, _ = decide(series(UP_A), series(UP_B, lo=I - 150, drop=[I - 50]))
        self.assertEqual(rows(s, R1, "B")[0]["reason"], "gapped_history")

    def test_short_union_calendar_means_insufficient_for_everyone(self):
        s = mt.MomentumTrendV1(["A", "B"])
        s(R1, {"A": series(UP_A, lo=I - 251), "B": series(UP_B, lo=I - 251)})   # only 252 union sessions
        self.assertEqual({r["reason"] for r in rows(s, R1)}, {"insufficient_history"})

    def test_no_history_symbol_is_unchanged(self):
        s = mt.MomentumTrendV1(["A", "B"])
        s(R1, {"A": series(UP_A)})
        self.assertEqual(rows(s, R1, "B")[0]["reason"], "no_history")

    def test_date_missing_for_every_symbol_is_not_detectable(self):
        # Documented limitation: the calendar is the union of the supplied histories, so a session absent
        # from ALL universe symbols is not a gap. It would need an external exchange calendar.
        s, out = decide(series(UP_A, drop=[I - 100]), series(UP_B, drop=[I - 100]))
        self.assertEqual({r["reason"] for r in rows(s, R1)}, {"eligible"})

    def test_excluded_symbols_never_receive_weight_and_cash_remainder_is_kept(self):
        s, out = decide(series(UP_A), series(UP_B, drop=[I - 5]))
        self.assertEqual(set(out), {"A"})
        self.assertEqual(rows(s, R1, "A")[0]["cash_weight"], 1 - out["A"])


if __name__ == "__main__":
    unittest.main()
