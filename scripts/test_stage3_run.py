#!/usr/bin/env python3
"""Offline test for the Stage 3 runner wrapper. Synthetic data only; no network, no trading signal claim."""
import contextlib
import csv
import io
import json
import math
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stage3_run  # noqa: E402
from test_research_dataset import META, FixtureReader, bar, parameters, write_bundle  # noqa: E402

N = 400
STRATEGY = {"dsl_version": 1, "name": "ema cross fixture",
            "entry_long": {"cross_above": [{"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 5}},
                                           {"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 12}}]},
            "exit": {"cross_below": [{"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 5}},
                                     {"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 12}}]},
            "stop": {"percent": 5}, "sizing": {"fixed_fraction_equity": "0.5"}}


def wave_bar(i):
    c = 2000 + 80 * math.sin(i / 9)
    o = 2000 + 80 * math.sin((i - 1) / 9)
    return bar(i, o=f"{o:.4f}", h=f"{max(o, c) + 2:.4f}", l=f"{min(o, c) - 2:.4f}", c=f"{c:.4f}")


class Stage3RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        write_bundle(self.bundle, parameters(hours=N), FixtureReader(META, [wave_bar(i) for i in range(N)]))
        (self.root / "strategy.json").write_text(json.dumps(STRATEGY))
        for d in ("archive", "runs"):
            (self.root / d).mkdir()

    def args(self, **over):
        a = {"--bundle": self.bundle, "--strategy": self.root / "strategy.json", "--archive": self.root / "archive",
             "--run-root": self.root / "runs", "--out": self.root / "out", "--initial-equity": "10000",
             "--taker-fee-bps": "4.5", "--score-start-ms": str(parameters(hours=N)["start_ms"] + 60 * 3_600_000), "--score-end-ms": str(parameters(hours=N)["end_ms"]),
             "--expect-candles": str(N), "--expect-coin": "ETH", "--expect-network": "mainnet",
             "--expect-interval": "1h", "--expect-start-ms": str(parameters(hours=N)["start_ms"]),
             "--expect-end-ms": str(parameters(hours=N)["end_ms"]), "--expect-funding-requested": "false"}
        a.update(over)
        out = []
        for k, v in a.items():
            out += [k, str(v)]
        for s in ("5", "10", "20"):
            out += ["--slippage-bps", s]
        return out

    def test_three_cases_write_artifacts_and_verified_v3_records(self):
        self.assertEqual(stage3_run.main(self.args()), 0)
        index = json.loads((self.root / "out" / "index.json").read_text())
        self.assertEqual(sorted(index["cases"]), ["10", "20", "5"])
        for slip, case in index["cases"].items():
            self.assertEqual(case["archive_classification"], "archive_verified_l1")
            d = self.root / "out" / f"slippage_{slip}bps"
            summary = json.loads((d / "summary.json").read_text())
            self.assertEqual(summary["format_version"], 3)
            self.assertEqual(summary["storage_status"], "durably_stored")
            self.assertIn("Funding cash flow is not modelled", " ".join(summary["limitations"]))
            with open(d / "trades.csv") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), summary["completed_trades"])
            self.assertGreater(len(rows), 0)
            self.assertTrue((d / "equity_curve.csv").read_text().startswith("bar_close_time_ms,marked_equity"))
            self.assertIn("does not show future", (d / "report.txt").read_text())

    def test_g7_wording_is_corrected_and_stale_text_absent(self):
        self.assertEqual(stage3_run.main(self.args()), 0)
        for slip in ("5", "10", "20"):
            d = self.root / "out" / f"slippage_{slip}bps"
            summary = json.loads((d / "summary.json").read_text())
            limits = " ".join(summary["limitations"])
            report = (d / "report.txt").read_text()
            for text in (limits, report):
                for stale in ("G-7 is not fully satisfied", "results are not durably stored",
                              "returned in memory only", "follow-up requirement"):
                    self.assertNotIn(stale, text)
                self.assertIn("published, fsynced and read back in the CI runner's local directory", text)
                self.assertIn("not long-term retention, an independent copy, tamper resistance or replayability", text)
                self.assertIn("archive_verified_l1 means only", text)
                self.assertIn("No replay was attempted", text)
                self.assertIn("no signature or external timestamp", text)
                self.assertIn("does not contain a verified Git commit identity", text)
                self.assertIn("environment-supplied", text)
                self.assertIn("not bound to the run record and not verified against the checked-out tree", text)
                self.assertIn("retained for 90 days, not permanently", text)
            self.assertIn("G-7 (Stage 3 evidence status):", report)
            self.assertNotIn("\nG-7: ", report)

    def test_engine_text_and_stored_record_are_unchanged(self):
        from backtest import engine
        self.assertIn("G-7 is not fully satisfied", " ".join(engine.LIMITATIONS))
        self.assertIn("in memory only", engine.G7_STATUS)
        self.assertEqual(stage3_run.main(self.args()), 0)
        stored = "".join(p.read_text() for p in (self.root / "runs").glob("*.json"))
        self.assertIn("G-7 is not fully satisfied", stored)

    def test_candle_count_mismatch_is_no_run(self):
        self.assertEqual(stage3_run.main(self.args(**{"--expect-candles": N + 1})), 2)
        self.assertFalse((self.root / "out").exists())

    def assert_rejected_without_side_effects(self, **over):
        self.assertEqual(stage3_run.main(self.args(**over)), 2)
        self.assertFalse((self.root / "out").exists())
        self.assertEqual(list((self.root / "archive").iterdir()), [])
        self.assertEqual(list((self.root / "runs").iterdir()), [])

    def test_wrong_approved_identity_is_no_run_with_no_side_effects(self):
        start = parameters(hours=N)["start_ms"]
        end = parameters(hours=N)["end_ms"]
        for over in ({"--expect-coin": "BTC"}, {"--expect-network": "testnet"}, {"--expect-interval": "4h"},
                     {"--expect-start-ms": start + 3_600_000}, {"--expect-end-ms": end - 3_600_000},
                     {"--expect-funding-requested": "true"}):
            with self.subTest(**over):
                self.assert_rejected_without_side_effects(**over)

    def test_complete_same_count_bundles_with_wrong_actual_identity_are_rejected(self):
        """Each bundle is complete, has N candles and passes the loader; only its recorded provenance differs."""
        from test_research_dataset import HOUR
        base = parameters(hours=N)
        cases = {
            "coin": (parameters(hours=N, coin="BTC"), {"universe": [{"name": "BTC"}]},
                     [wave_bar(i) for i in range(N)], "s", "BTC"),
            "interval": (parameters(hours=N, interval="4h", end_ms=base["start_ms"] + 4 * N * HOUR,
                                    as_of_ms=base["start_ms"] + (4 * N + 1) * HOUR), META,
                         [bar(i, t=base["start_ms"] + 4 * i * HOUR, T=base["start_ms"] + 4 * (i + 1) * HOUR - 1, i="4h",
                              o="2000", h="2002", l="1998", c="2000") for i in range(N)], None, None),
            # With 1h bars a same-count window cannot move only one boundary, so these shift the whole window.
            "start_ms": (parameters(hours=N, start_ms=base["start_ms"] + HOUR, end_ms=base["end_ms"] + HOUR,
                                    as_of_ms=base["as_of_ms"] + HOUR), META, [wave_bar(i + 1) for i in range(N)], None, None),
            "end_ms": (parameters(hours=N, start_ms=base["start_ms"] - HOUR, end_ms=base["end_ms"] - HOUR), META,
                       [wave_bar(i - 1) for i in range(N)], None, None),
        }
        for field, (params, meta, bars, key, val) in cases.items():
            with self.subTest(field=field):
                if key:
                    bars = [dict(b, **{key: val}) for b in bars]
                other = self.root / f"wrong_{field}_bundle"
                other.mkdir()
                write_bundle(other, params, FixtureReader(meta, bars))
                self.bundle = other
                # Approved identity arguments are unchanged defaults: ETH, mainnet, 1h, original start/end, no funding.
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assert_rejected_without_side_effects()
                self.assertIn("dataset identity differs", err.getvalue())
                self.assertIn(f"{field} is", err.getvalue())

    def test_complete_same_count_bundle_from_wrong_network_is_rejected(self):
        other = self.root / "testnet_bundle"
        other.mkdir()
        write_bundle(other, parameters(hours=N, network="testnet", base_url="https://api.hyperliquid-testnet.xyz"),
                     FixtureReader(META, [wave_bar(i) for i in range(N)]))
        self.bundle = other
        self.assert_rejected_without_side_effects()

    def test_complete_same_count_bundle_with_funding_is_rejected(self):
        from test_research_dataset import rate
        other = self.root / "funding_bundle"
        other.mkdir()
        write_bundle(other, parameters(hours=N, with_funding=True),
                     FixtureReader(META, [wave_bar(i) for i in range(N)], [rate(i) for i in range(N)]))
        self.bundle = other
        self.assert_rejected_without_side_effects()

    def test_existing_output_directory_is_never_overwritten(self):
        (self.root / "out").mkdir()
        with self.assertRaises(FileExistsError):
            stage3_run.main(self.args())

    def test_missing_input_has_no_default(self):
        with self.assertRaises(SystemExit):
            stage3_run.main(["--bundle", str(self.bundle)])


class BenchmarkTest(unittest.TestCase):
    """Hand-computed buy-and-hold cases on tiny synthetic bars; no engine run, no data."""

    @staticmethod
    def make(equity, fee_bps, slip_bps, opens_closes, margin=1):
        from types import SimpleNamespace as NS
        bars = [NS(close_time_ms=1000 * (i + 1) - 1, open=Decimal(o), close=Decimal(c)) for i, (o, c) in enumerate(opens_closes)]
        sim = bars[margin:len(bars) - margin]  # the engine simulates an inner window; outer bars must be ignored
        result = NS(config=(("initial_equity", equity), ("taker_fee_bps", fee_bps), ("slippage_bps", slip_bps)),
                    equity_curve=tuple((b.close_time_ms, Decimal(0)) for b in sim))
        return result, bars

    def test_zero_cost_window_curve_and_drawdown(self):
        result, bars = self.make("10000", "0", "0", [("1", "1"), ("100", "102"), ("101", "99"), ("99", "101"), ("500", "500")])
        b = stage3_run.buy_and_hold_benchmark(result, bars)
        self.assertEqual(b["simulated_bars"], 3)
        self.assertEqual(Decimal(b["quantity"]), 100)
        self.assertEqual(Decimal(b["net_pnl"]), 100)  # 100 x (101 - 100); the outer bars are not used
        self.assertEqual(Decimal(b["return"]), Decimal("0.01"))
        # marks 10200, 9900, then liquidated 10100: peak 10200, trough 9900
        self.assertEqual(Decimal(b["max_drawdown_fraction"]), stage3_run._C.divide(Decimal(300), Decimal(10200)))

    def test_fee_charged_on_both_legs(self):
        result, bars = self.make("10100", "100", "0", [("1", "1"), ("100", "105"), ("100", "110"), ("1", "1")])
        b = stage3_run.buy_and_hold_benchmark(result, bars)
        self.assertEqual(Decimal(b["quantity"]), 100)  # 10100 / (100 x 1.01)
        self.assertEqual(Decimal(b["total_fees"]), 210)  # 100 on entry + 110 on exit
        self.assertEqual(Decimal(b["ending_equity"]), 10890)
        self.assertEqual(Decimal(b["net_pnl"]), 790)

    def test_slippage_is_adverse_on_both_legs(self):
        result, bars = self.make("11000", "0", "1000", [("1", "1"), ("100", "100"), ("1", "1")])
        b = stage3_run.buy_and_hold_benchmark(result, bars)
        self.assertEqual(Decimal(b["entry_fill"]), 110)
        self.assertEqual(Decimal(b["exit_fill"]), 90)
        self.assertEqual(Decimal(b["net_pnl"]), -2000)  # 100 x (90 - 110)

    def test_no_simulated_bars_gives_no_benchmark_and_convention_is_explicit(self):
        from types import SimpleNamespace as NS
        self.assertIsNone(stage3_run.buy_and_hold_benchmark(NS(config=(), equity_curve=()), []))
        for word in ("Spread", "funding", "liquidity"):
            self.assertIn(word, stage3_run.BENCHMARK_CONVENTION)


if __name__ == "__main__":
    unittest.main()
