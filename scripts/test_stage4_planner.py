#!/usr/bin/env python3
"""Offline synthetic tests for scripts/stage4_planner.py. Hand-built intervals only; no engine, data or network."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stage4_planner as pl  # noqa: E402

S, E = 1782385200000, 1797937200000
H = 3600000


def sl(i, a, b):
    return {"slice_id": f"sl{i}", "start_ms": a, "end_ms": b}


class PlannerTest(unittest.TestCase):
    def test_spent_constant(self):
        self.assertEqual(pl.SPENT_STAGE3, (S, E))

    def test_valid_after_spent_and_touching(self):
        r = pl.plan_slices([sl(1, E, E + 10 * H), sl(2, E + 10 * H, E + 20 * H)], interval_ms=H)
        self.assertTrue(r["ok"]); self.assertEqual(r["codes"], []); self.assertEqual(len(r["slices"]), 2)

    def test_valid_before_spent_touching_start(self):
        self.assertTrue(pl.plan_slices([sl(1, S - 5 * H, S)])["ok"])

    def test_overlap_variants(self):
        for a, b in ((S - H, S + H), (E - H, E + H), (S + H, E - H), (S - H, E + H), (S, E)):
            r = pl.plan_slices([sl(1, a, b)])
            self.assertFalse(r["ok"]); self.assertEqual(r["codes"], ["spent_overlap"]); self.assertEqual(r["slices"], [])

    def test_overlap_in_later_slice(self):
        r = pl.plan_slices([sl(1, S - 2 * H, S - H), sl(2, S - H, S + H)])
        self.assertEqual(r["codes"], ["spent_overlap"])

    def test_chronology_and_boundaries(self):
        bad = [
            [sl(1, E + H, E + H)],                                  # zero duration
            [sl(1, E + 2 * H, E + H)],                              # negative
            [sl(1, E, E + 2 * H), sl(2, E + H, E + 3 * H)],         # overlap between slices
            [sl(2, E + H, E + 2 * H), sl(1, E, E + H)],             # unsorted
            [sl(1, E, E + H), sl(1, E + H, E + 2 * H)],             # duplicate id
        ]
        for case in bad:
            r = pl.plan_slices(case)
            self.assertFalse(r["ok"]); self.assertIn("schema_violation", r["codes"])

    def test_chronological_gap_is_accepted(self):
        r = pl.plan_slices([sl(1, E, E + H), sl(2, E + 2 * H, E + 3 * H)])
        self.assertTrue(r["ok"]); self.assertEqual(r["codes"], []); self.assertEqual(len(r["slices"]), 2)
        r = pl.plan_slices([sl(1, E, E + H), sl(2, E + H, E + 2 * H)])      # touching still fine
        self.assertTrue(r["ok"])

    def test_malformed_inputs_fail_closed(self):
        bad = [None, [], "x", [None], [{}], [{"slice_id": "bad", "start_ms": E, "end_ms": E + H}],
               [{"slice_id": "sl1", "start_ms": True, "end_ms": E + H}],
               [{"slice_id": "sl1", "start_ms": 1.5, "end_ms": E + H}],
               [{"slice_id": "sl1", "start_ms": "1", "end_ms": E + H}],
               [{"slice_id": "sl1", "start_ms": E, "end_ms": E + H, "x": 1}],
               [{"slice_id": ["sl1"], "start_ms": E, "end_ms": E + H}]]
        for case in bad:
            r = pl.plan_slices(case)
            self.assertFalse(r["ok"]); self.assertEqual(r["codes"], ["schema_violation"]); self.assertEqual(r["slices"], [])

    def test_alignment_only_when_interval_given(self):
        self.assertTrue(pl.plan_slices([sl(1, E + 1, E + 2)])["ok"])
        self.assertEqual(pl.plan_slices([sl(1, E + 1, E + H)], interval_ms=H)["codes"], ["schema_violation"])
        for im in (0, -1, True, 1.5, "1"):
            self.assertEqual(pl.plan_slices([sl(1, E, E + H)], interval_ms=im)["codes"], ["schema_violation"])

    def test_spent_list_validation(self):
        ok = [(S, E), (E + 100 * H, E + 200 * H)]
        self.assertEqual(pl.plan_slices([sl(1, E + 120 * H, E + 130 * H)], ok)["codes"], ["spent_overlap"])
        self.assertTrue(pl.plan_slices([sl(1, E + 10 * H, E + 20 * H)], ok)["ok"])
        for bad in ([], "x", [(S, E, 1)], [(E, S)], [(S, E), (1.0, 2)], [(S + H, E)]):   # last omits full Stage 3 window
            self.assertEqual(pl.plan_slices([sl(1, E + H, E + 2 * H)], bad)["codes"], ["schema_violation"])

    def test_codes_are_existing_and_deterministic(self):
        import stage4_schema as sch
        r1 = pl.plan_slices([sl(1, S, S + H), sl(2, S + 2 * H, S + 3 * H)])
        self.assertEqual(r1, pl.plan_slices([sl(1, S, S + H), sl(2, S + 2 * H, S + 3 * H)]))
        for c in r1["codes"]:
            self.assertIn(c, sch.CODE_SCOPES["INVALID"])

    def test_input_not_mutated(self):
        s = [sl(1, E, E + H)]
        pl.plan_slices(s)
        self.assertEqual(s, [sl(1, E, E + H)])

    def test_no_engine_imports(self):
        with open(os.path.join(HERE, "stage4_planner.py"), encoding="utf-8") as f:
            src = f.read()
        for bad in ("import backtest", "from backtest", "import engine", "import stage3", "from stage3", "import os", "import socket"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
