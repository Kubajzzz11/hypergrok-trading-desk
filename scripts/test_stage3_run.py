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
        self.assertLess(pnl["10"], pnl["5"])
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
        self.assertEqual(Decimal(b["quantity"]), 50)  # 50% of 10000 = 5000 notional at 100
        self.assertEqual(Decimal(b["net_pnl"]), 50)  # 50 x (101 - 100); the outer bars are not used
        self.assertEqual(Decimal(b["return"]), Decimal("0.005"))
        self.assertEqual(b["exposure_fraction_of_initial_equity"], "0.5")
        # marks 5000 + 50 x close: 10100, 9950, then liquidated 10050: peak 10100, trough 9950
        self.assertEqual(Decimal(b["max_drawdown_fraction"]), stage3_run._C.divide(Decimal(150), Decimal(10100)))

    def test_full_exposure_is_available_and_explicit(self):
        result, bars = self.make("10000", "0", "0", [("1", "1"), ("100", "102"), ("101", "101"), ("1", "1")])
        b = stage3_run.buy_and_hold_benchmark(result, bars, Decimal(1))
        self.assertEqual(Decimal(b["quantity"]), 100)
        self.assertEqual(Decimal(b["net_pnl"]), 100)
        self.assertEqual(b["exposure_fraction_of_initial_equity"], "1")

    def test_fee_charged_on_both_legs_on_top_of_notional(self):
        result, bars = self.make("10000", "100", "0", [("1", "1"), ("100", "105"), ("100", "110"), ("1", "1")])
        b = stage3_run.buy_and_hold_benchmark(result, bars)
        self.assertEqual(Decimal(b["quantity"]), 50)  # notional 5000 at 100
        self.assertEqual(Decimal(b["total_fees"]), 105)  # 50 on entry + 55 on exit (5500 x 1%)
        self.assertEqual(Decimal(b["ending_equity"]), 10395)
        self.assertEqual(Decimal(b["net_pnl"]), 395)

    def test_slippage_is_adverse_on_both_legs(self):
        result, bars = self.make("11000", "0", "1000", [("1", "1"), ("100", "100"), ("1", "1")])
        b = stage3_run.buy_and_hold_benchmark(result, bars)
        self.assertEqual(Decimal(b["entry_fill"]), 110)
        self.assertEqual(Decimal(b["exit_fill"]), 90)
        self.assertEqual(Decimal(b["quantity"]), 50)
        self.assertEqual(Decimal(b["net_pnl"]), -1000)  # 50 x (90 - 110)

    def test_no_simulated_bars_gives_no_benchmark_and_convention_is_explicit(self):
        from types import SimpleNamespace as NS
        self.assertIsNone(stage3_run.buy_and_hold_benchmark(NS(config=(), equity_curve=()), []))
        for word in ("Spread", "funding", "liquidity", "50%", "not a realistic benchmark"):
            self.assertIn(word, stage3_run.BENCHMARK_CONVENTION)

    def test_boundary_inputs_fail_clearly(self):
        from types import SimpleNamespace as NS
        oc = [("1", "1"), ("100", "102"), ("101", "99"), ("1", "1")]
        for args, msg in ((("0", "0", "0"), "initial_equity"), (("-5", "0", "0"), "initial_equity"),
                          (("100", "-1", "0"), "taker_fee_bps"), (("100", "0", "-1"), "slippage_bps"),
                          (("100", "0", "10000"), "slippage_bps"), (("100", "NaN", "0"), "not finite"),
                          (("100", "abc", "0"), "not a decimal"), (("100", "0", "Infinity"), "not finite")):
            result, bars = self.make(*args, oc)
            with self.assertRaisesRegex(ValueError, msg):
                stage3_run.buy_and_hold_benchmark(result, bars)
        result, bars = self.make("100", "0", "0", oc)
        result.config = (("initial_equity", "100"), ("taker_fee_bps", "0"))  # slippage key missing
        with self.assertRaisesRegex(ValueError, "slippage_bps"):
            stage3_run.buy_and_hold_benchmark(result, bars)
        for frac in (Decimal(0), Decimal("1.5"), Decimal(-1)):
            result, bars = self.make("100", "0", "0", oc)
            with self.assertRaisesRegex(ValueError, "exposure_fraction"):
                stage3_run.buy_and_hold_benchmark(result, bars, frac)
        # duplicate bar close timestamps
        result, bars = self.make("100", "0", "0", oc)
        bars[2].close_time_ms = bars[1].close_time_ms
        with self.assertRaisesRegex(ValueError, "duplicate"):
            stage3_run.buy_and_hold_benchmark(result, bars)
        # simulated timestamps absent from the bars
        result, bars = self.make("100", "0", "0", oc)
        with self.assertRaisesRegex(ValueError, "not in the dataset"):
            stage3_run.buy_and_hold_benchmark(NS(config=result.config, equity_curve=((424242, Decimal(0)),)), bars)
        with self.assertRaisesRegex(ValueError, "not in the dataset"):
            stage3_run.buy_and_hold_benchmark(result, [])
        # curve length that does not match the contiguous bar window (a missing bar)
        result, bars = self.make("100", "0", "0", [("1", "1"), ("100", "102"), ("101", "99"), ("99", "101"), ("1", "1")])
        del bars[2]
        with self.assertRaisesRegex(ValueError, "does not match"):
            stage3_run.buy_and_hold_benchmark(result, bars)
        # reversed curve order
        result, bars = self.make("100", "0", "0", oc)
        result.equity_curve = tuple(reversed(result.equity_curve))
        with self.assertRaisesRegex(ValueError, "does not match"):
            stage3_run.buy_and_hold_benchmark(result, bars)
        # non-positive prices
        for idx, field in ((1, "open"), (2, "close")):
            result, bars = self.make("100", "0", "0", oc)
            setattr(bars[idx], field, Decimal(0))
            with self.assertRaisesRegex(ValueError, "non-positive"):
                stage3_run.buy_and_hold_benchmark(result, bars)


def _fake_result(equity="10000", fee="0", slip="0", curve_bars=()):
    from types import SimpleNamespace as NS
    trade = NS(side="long", decision_index=1, entry_open_time_ms=1000, entry_reference=Decimal(100), entry_price=Decimal(100),
               quantity=Decimal(50), notional=Decimal(5000), stop_level=Decimal(95), exit_bar_close_time_ms=2999,
               exit_reason="signal", exit_reference=Decimal(101), exit_price=Decimal(101), entry_fee=Decimal(0),
               exit_fee=Decimal(0), slippage_cost=Decimal(0), gross_pnl=Decimal(50), net_pnl=Decimal(50), bars_held=2,
               stop_gap=False)
    return NS(config=(("initial_equity", equity), ("taker_fee_bps", fee), ("slippage_bps", slip)), trades=[trade],
              equity_curve=tuple((b.close_time_ms, Decimal(0)) for b in curve_bars), open_position=None, verdict="EXPLORATORY",
              reasons=["synthetic"], config_sha256="c" * 64, strategy_sha256="s" * 64, manifest_sha256="m" * 64,
              engine_source_sha256="e" * 64, runtime=(("python", "x"),), decisions=2, simulated_bars=len(curve_bars),
              metrics=(("completed_trades", 1),), counters=(("entries_rejected", 0),), limitations=["engine limitation"])


def _synthetic_bars():
    from types import SimpleNamespace as NS
    oc = [("1", "1"), ("100", "102"), ("101", "101"), ("1", "1")]
    return [NS(close_time_ms=1000 * (i + 1) - 1, open=Decimal(o), close=Decimal(c)) for i, (o, c) in enumerate(oc)]


STUB_REPORT = "Verdict: EXPLORATORY\nstub engine line\nA backtest describes this data under these assumptions."


class BenchmarkIntegrationTest(unittest.TestCase):
    """write_case and main() wiring with mocks only: no engine, no dataset, no archive, no run store, no network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        from types import SimpleNamespace as NS
        self.stored = NS(run_id="r" * 64, storage_status="durably_stored", format_version=3)

    def write(self, name, result, bars):
        from unittest import mock
        with mock.patch.object(stage3_run, "render_report", return_value=STUB_REPORT):
            return stage3_run.write_case(self.root / name, result, self.stored, bars)

    def test_write_case_emits_benchmark_in_summary_and_report(self):
        bars = _synthetic_bars()
        summary = self.write("with", _fake_result(curve_bars=bars[1:3]), bars)
        on_disk = json.loads((self.root / "with" / "summary.json").read_text())
        self.assertEqual(on_disk["benchmark_buy_and_hold"], summary["benchmark_buy_and_hold"])
        bench = on_disk["benchmark_buy_and_hold"]
        self.assertEqual(bench["exposure_fraction_of_initial_equity"], "0.5")
        self.assertEqual(Decimal(bench["net_pnl"]), 50)  # 50 x (101 - 100)
        self.assertEqual(bench["convention"], stage3_run.BENCHMARK_CONVENTION)
        text = (self.root / "with" / "report.txt").read_text()
        self.assertIn("Benchmark buy-and-hold (50% of initial equity", text)
        self.assertIn("not a realistic benchmark", text)
        self.assertIn(f"net PnL {bench['net_pnl']}", text)
        self.assertIn("Benchmark convention: ", text)
        self.assertIn("Run record: " + "r" * 64, text)

    def test_write_case_without_bars_has_no_benchmark(self):
        bars = _synthetic_bars()
        self.write("without", _fake_result(curve_bars=bars[1:3]), None)
        on_disk = json.loads((self.root / "without" / "summary.json").read_text())
        self.assertNotIn("benchmark_buy_and_hold", on_disk)
        self.assertNotIn("Benchmark", (self.root / "without" / "report.txt").read_text())

    def test_write_case_with_empty_curve_has_no_benchmark(self):
        self.write("empty", _fake_result(curve_bars=()), _synthetic_bars())
        self.assertNotIn("benchmark_buy_and_hold", json.loads((self.root / "empty" / "summary.json").read_text()))

    def test_write_case_propagates_benchmark_error(self):
        bars = _synthetic_bars()
        with self.assertRaisesRegex(ValueError, "initial_equity"):
            self.write("bad", _fake_result(equity="0", curve_bars=bars[1:3]), bars)

    def test_main_passes_dataset_bars_to_write_case(self):
        from unittest import mock
        from types import SimpleNamespace as NS
        bars = _synthetic_bars()
        prov = NS(status="complete", candles_observed=4, coin="ETH", dex=None, network="mainnet", interval="1h", start_ms=0,
                  end_ms=4000, funding_requested=False, as_of_ms=1, manifest_sha256="m" * 64)
        dataset = NS(provenance=prov, bars=bars)
        (self.root / "strategy.json").write_text("{}")
        seen = []

        def fake_run(spec, ds, cfg):
            seen.append(dict(cfg.__dict__) if hasattr(cfg, "__dict__") else cfg)
            return _fake_result(slip=str(cfg.slippage_bps), curve_bars=bars[1:3])

        argv = ["--bundle", "b", "--strategy", str(self.root / "strategy.json"), "--archive", "a", "--run-root", "r",
                "--out", str(self.root / "out"), "--initial-equity", "10000", "--taker-fee-bps", "0",
                "--slippage-bps", "5", "--slippage-bps", "10", "--score-start-ms", "1", "--score-end-ms", "2",
                "--expect-candles", "4", "--expect-coin", "ETH", "--expect-network", "mainnet", "--expect-interval", "1h",
                "--expect-start-ms", "0", "--expect-end-ms", "4000", "--expect-funding-requested", "false"]
        with mock.patch.object(stage3_run, "load_dataset", return_value=dataset), \
                mock.patch.object(stage3_run, "parse_strategy", return_value=object()), \
                mock.patch.object(stage3_run, "run_backtest", side_effect=fake_run), \
                mock.patch.object(stage3_run, "render_report", return_value=STUB_REPORT), \
                mock.patch.object(stage3_run.arc, "store_sources"), mock.patch.object(stage3_run.arc, "store_dataset"), \
                mock.patch.object(stage3_run.repro, "store_run", return_value=self.stored), \
                mock.patch.object(stage3_run.repro, "classify_run", return_value=NS(level="L1")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stage3_run.main(argv), 0)
        self.assertEqual(len(seen), 2)
        pnl = {}
        for slip in ("5", "10"):
            d = self.root / "out" / f"slippage_{slip}bps"
            bench = json.loads((d / "summary.json").read_text())["benchmark_buy_and_hold"]
            pnl[slip] = Decimal(bench["net_pnl"])
            self.assertLess(pnl[slip], 50)  # each case's own slippage reaches the benchmark
            self.assertIn("Benchmark buy-and-hold", (d / "report.txt").read_text())
        self.assertLess(pnl["10"], pnl["5"])
        index = json.loads((self.root / "out" / "index.json").read_text())
        self.assertEqual(sorted(index["cases"]), ["10", "5"])


if __name__ == "__main__":
    unittest.main()
