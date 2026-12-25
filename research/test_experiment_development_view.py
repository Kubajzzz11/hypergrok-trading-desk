"""The whole development_view must be independent of holdout bars; full identity stays in the full report."""
import os
import sys
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import experiment as ex  # noqa: E402
from research.test_experiment_harness import BARS, ZERO, NONZERO, go  # noqa: E402
from research.test_experiment_partitions import FR, shifted_holdout  # noqa: E402


class DevelopmentViewHoldoutIndependenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sc = {"zero": ZERO, "synthetic_nonzero": NONZERO}
        cls.res = go(scenarios=sc, partition_fractions=FR)
        val_end = cls.res["partitions"]["validation"]["last"]
        cls.chg = go(bars=shifted_holdout(BARS, val_end, D("1.7")), scenarios=sc, partition_fractions=FR)

    def test_entire_development_view_is_unchanged_by_holdout_bars(self):
        self.assertEqual(ex.development_view(self.res), ex.development_view(self.chg))

    def test_full_report_identity_still_changes_with_holdout_bars(self):
        self.assertNotEqual(self.res["experiment_sha256"], self.chg["experiment_sha256"])
        self.assertNotEqual([r["run_sha256"] for r in self.res["runs"]],
                            [r["run_sha256"] for r in self.chg["runs"]])

    def test_view_carries_no_full_run_identifiers(self):
        view = ex.development_view(self.res)
        for r in view["runs"]:
            self.assertEqual(set(r), {"strategy_id", "strategy_version", "cost_scenario", "reconciled", "development"})
        text = repr(view)
        for r in self.res["runs"]:
            for k in ("run_sha256", "bars_sha256", "diagnostics_sha256", "simulator_log_sha256"):
                if r[k] is not None:
                    self.assertNotIn(r[k], text)
        self.assertNotIn(self.res["experiment_sha256"], text)
        for word in ("sha256", "identity"):
            self.assertNotIn(word, text)

    def test_full_report_keeps_full_identity(self):
        for r in self.res["runs"]:
            for k in ("run_sha256", "bars_sha256", "diagnostics_sha256", "simulator_log_sha256", "report_only"):
                self.assertIn(k, r)
        self.assertIn("identity", self.res)
        self.assertIn("experiment_sha256", self.res)


if __name__ == "__main__":
    unittest.main()
