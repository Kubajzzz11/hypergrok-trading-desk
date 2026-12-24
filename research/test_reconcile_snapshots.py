"""Issue #36 follow-up 1: reconcile recomputes the COMPLETE snapshot schema, not only cash/equity/shares/market value.

Every case tampers exactly one recorded snapshot field in an otherwise valid result and must be rejected.
"""
import copy
import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev  # noqa: E402
from research.test_reconcile_strict import scenario  # noqa: E402


def stale_late_scenario():
    """A is held across d4 where it has no bar (stale close); B lists late (no close before d3)."""
    rows = {"A": {d: (100, 100 + i) for i, d in enumerate(["d1", "d2", "d3", "d5", "d6"])},
            "B": {d: (50, 50) for d in ["d3", "d4", "d5", "d6"]}}
    bars = ps.make_bars(rows)
    plan = {"d1": {"A": D("0.5")}, "d3": {"A": D("0.5"), "B": D("0.3")}}
    return bars, ps.run(bars, lambda d, h: plan.get(d), 10000, ps.Costs(D("2"), D("2"), D("1")))


class SnapshotTamperTests(unittest.TestCase):
    def setUp(self):
        self.bars, self.r = stale_late_scenario()

    def reject(self, mutate, bars=None, result=None):
        r = copy.deepcopy(result or self.r)
        mutate(r)
        ok, det = ev.reconcile(bars or self.bars, r)
        self.assertFalse(ok)
        self.assertTrue(any("snapshot" in e for e in det["errors"]), det["errors"])

    def snap(self, r, date):
        return next(s for s in r["snapshots"] if s["date"] == date)

    def test_fixture_exercises_stale_and_null_close(self):
        self.assertTrue(ev.reconcile(self.bars, self.r)[0])
        self.assertEqual(self.snap(self.r, "d4")["stale_close"], ["A"])
        self.assertIsNone(self.snap(self.r, "d1")["close_used"]["B"])

    def test_close_used_tamper_rejected(self):
        self.reject(lambda r: self.snap(r, "d2")["close_used"].update(A=D(1)))

    def test_close_used_null_handling(self):
        self.reject(lambda r: self.snap(r, "d1")["close_used"].update(B=D(0)))
        self.reject(lambda r: self.snap(r, "d3")["close_used"].update(B=None))

    def test_weights_tamper_rejected(self):
        self.reject(lambda r: self.snap(r, "d5")["weights"].update(A=self.snap(r, "d5")["weights"]["A"] + D("0.01")))
        self.reject(lambda r: self.snap(r, "d1")["weights"].update(B=None))  # an unlisted symbol has weight 0, not null

    def test_cash_weight_tamper_rejected(self):
        self.reject(lambda r: self.snap(r, "d5").update(cash_weight=self.snap(r, "d5")["cash_weight"] + D("0.01")))
        self.reject(lambda r: self.snap(r, "d5").update(cash_weight=None))

    def test_stale_close_tamper_rejected(self):
        self.reject(lambda r: self.snap(r, "d4").update(stale_close=[]))
        self.reject(lambda r: self.snap(r, "d5").update(stale_close=["A"]))
        self.reject(lambda r: self.snap(r, "d4").update(stale_close=["A", "B"]))

    def test_missing_or_extra_symbol_keys_rejected(self):
        for field in ("shares", "close_used", "market_value", "weights"):
            self.reject(lambda r, f=field: self.snap(r, "d5")[f].pop("B"))
            self.reject(lambda r, f=field: self.snap(r, "d5")[f].update(ZZZ=D(0)))

    def test_extra_or_missing_top_level_key_rejected(self):
        self.reject(lambda r: self.snap(r, "d5").update(note="x"))
        self.reject(lambda r: self.snap(r, "d5").pop("stale_close"))

    def test_date_mismatch_duplicate_or_reorder_rejected(self):
        self.reject(lambda r: self.snap(r, "d3").update(date="d99"))
        self.reject(lambda r: r["snapshots"].__setitem__(2, copy.deepcopy(r["snapshots"][1])))
        self.reject(lambda r: r["snapshots"].reverse())
        self.reject(lambda r: r["snapshots"].pop())

    def test_untampered_result_with_full_calendar_still_passes(self):
        bars, r = scenario()
        self.assertTrue(ev.reconcile(bars, r)[0])


if __name__ == "__main__":
    unittest.main()
