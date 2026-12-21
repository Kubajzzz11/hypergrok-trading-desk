#!/usr/bin/env python3
"""Offline adversarial tests for the Stage 1 verified dataset loader. Synthetic fixtures only.

Bundles are written with the real collector code from injected fixture responses; nothing
here touches the network. The fixtures show parsing. They are not strategies or signals.
"""
import argparse
import ast
import dataclasses
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cli_contract  # noqa: E402
import dataset_core as core  # noqa: E402
from backtest import dataset as ds  # noqa: E402
from backtest.dataset import DatasetError, load_dataset  # noqa: E402
from backtest.evaluator import Bar, EvalContext, FundingRecord  # noqa: E402
from test_research_dataset import (  # noqa: E402
    HOUR, META, START, FixtureReader, bar, complete_reader, parameters, rate, write_bundle,
)


def make(directory, hours=3, funding=False, **overrides):
    p = parameters(hours, with_funding=funding, **overrides)
    return write_bundle(directory, p, complete_reader(hours, funding))


def refuse(test, directory, field, exact=False, **kwargs):
    """Assert the refusal names `field`. An empty expected field is a test bug, never a wildcard."""
    test.assertTrue(field, "refuse() needs the exact expected field or path")
    with test.assertRaises(DatasetError) as caught:
        load_dataset(directory, **kwargs)
    got = caught.exception.field
    test.assertTrue(got == field if exact else got.startswith(field), (got, str(caught.exception)))
    return caught.exception


class AcceptedBundleTest(unittest.TestCase):
    def test_loads_exact_decimals_close_timestamps_and_funding_times(self):
        with tempfile.TemporaryDirectory() as d:
            manifest = make(d, funding=True)
            loaded = load_dataset(d)
        self.assertEqual(len(loaded.bars), 3)
        first = loaded.bars[0]
        self.assertEqual(first.close_time_ms, START + HOUR - 1)  # the candle T, not t + interval
        self.assertEqual(first.close, D("2000.000000000000000002"))
        self.assertEqual(first.volume, D("1.000000000000000009"))
        self.assertEqual([b.close_time_ms for b in loaded.bars], [START + (i + 1) * HOUR - 1 for i in range(3)])
        self.assertEqual([f.time_ms for f in loaded.funding], [START + i * HOUR + 18 + i % 45 for i in range(3)])
        self.assertEqual(loaded.funding[0].rate, D("-0.00001234567890123456789"))
        self.assertTrue(all(type(f.rate) is D for f in loaded.funding))
        self.assertIsInstance(loaded.bars, tuple)
        self.assertIsInstance(loaded.funding, tuple)

    def test_result_is_immutable_and_feeds_the_evaluator_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            make(d, funding=True)
            loaded = load_dataset(d)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            loaded.bars[0].close = D(1)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            loaded.provenance.network = "x"
        index = len(loaded.bars) - 1
        ctx = EvalContext(loaded.bars, loaded.funding, index, loaded.bars[index].close_time_ms + 1)
        self.assertEqual(ctx.index, 2)

    def test_provenance_matches_the_manifest_and_files(self):
        with tempfile.TemporaryDirectory() as d:
            manifest = make(d, funding=True)
            loaded = load_dataset(d)
            raw = (Path(d) / "manifest.json").read_bytes()
        pv = loaded.provenance
        import hashlib
        self.assertEqual(pv.manifest_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual({f.name: (f.sha256, f.bytes) for f in pv.files if f.name != "manifest.json"},
                         {n: (e["sha256"], e["bytes"]) for n, e in manifest["files"].items()})
        self.assertEqual((pv.coin, pv.dex, pv.interval, pv.start_ms, pv.end_ms, pv.as_of_ms),
                         ("ETH", None, "1h", START, START + 3 * HOUR, START + 4 * HOUR))
        self.assertEqual((pv.base_url, pv.network, pv.status), ("https://api.hyperliquid.xyz", "mainnet", "complete"))
        self.assertEqual(pv.retrieved_at_utc, ("2024-01-02T00:00:00.000Z",) * 3)
        self.assertEqual((pv.candles_expected, pv.candles_observed, pv.funding_expected, pv.funding_observed), (3, 3, 3, 3))
        self.assertFalse(pv.is_delisted)
        self.assertEqual(pv.verification, "internal-consistency-only")
        self.assertTrue(any("internal consistency only" in text for text in pv.limitations))

    def test_delisted_flag_and_testnet_identity_are_preserved(self):
        meta = {"universe": [{"name": "ETH", "isDelisted": True}]}
        p = parameters(2, base_url="https://api.hyperliquid-testnet.xyz", network="testnet")
        reader = FixtureReader(meta, [bar(0), bar(1)])
        with tempfile.TemporaryDirectory() as d:
            write_bundle(d, p, reader)
            pv = load_dataset(d).provenance
        self.assertTrue(pv.is_delisted)
        self.assertEqual(pv.network, "testnet")

    def test_funding_absent_is_empty_and_flagged_not_zero_filled(self):
        with tempfile.TemporaryDirectory() as d:
            make(d)
            loaded = load_dataset(d)
            self.assertEqual(loaded.funding, ())
            self.assertFalse(loaded.provenance.funding_requested)
            self.assertIsNone(loaded.provenance.funding_observed)
            exc = refuse(self, d, "manifest.json.parameters.with_funding", require_funding=True)
            self.assertIn("required", str(exc))

    def test_hip3_market_identity(self):
        meta = {"universe": [{"name": "xyz:TSLA"}]}
        p = parameters(2, coin="xyz:TSLA", dex="xyz")
        rows = [bar(i, s="xyz:TSLA") for i in range(2)]
        with tempfile.TemporaryDirectory() as d:
            write_bundle(d, p, FixtureReader(meta, rows))
            pv = load_dataset(d).provenance
        self.assertEqual((pv.coin, pv.dex), ("xyz:TSLA", "xyz"))


class RejectedCoverageTest(unittest.TestCase):
    def test_incomplete_candles_are_refused_not_cropped(self):
        with tempfile.TemporaryDirectory() as d:
            write_bundle(d, parameters(3), FixtureReader(META, [bar(0), bar(2)]))
            exc = refuse(self, d, "manifest.json.result.status")
            self.assertIn("incomplete", str(exc))

    def test_incomplete_funding_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            write_bundle(d, parameters(3, with_funding=True), FixtureReader(META, [bar(i) for i in range(3)], [rate(0), rate(2)]))
            refuse(self, d, "manifest.json.result.status")

    def test_unavailable_source_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            write_bundle(d, parameters(3), FixtureReader(META, core.SourceError("outage")))
            exc = refuse(self, d, "manifest.json.result.status")
            self.assertIn("unavailable", str(exc))

    def test_exhausted_funding_budget_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            rates = [rate(i) for i in range(500)]
            write_bundle(d, parameters(500, with_funding=True, max_pages=1),
                         FixtureReader(META, [bar(i) for i in range(500)], rates))
            refuse(self, d, "manifest.json.result.status")


class TamperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        make(self.dir, funding=True)
        load_dataset(self.dir)  # the untouched bundle loads

    def tearDown(self):
        self.tmp.cleanup()

    def test_edited_candle_file_is_refused(self):
        path = self.dir / "candles.csv"
        path.write_bytes(path.read_bytes().replace(b"2000.000000000000000002", b"2000.000000000000000003", 1))
        refuse(self, self.dir, "candles.csv")

    def test_edited_funding_file_is_refused(self):
        path = self.dir / "funding.csv"
        path.write_bytes(path.read_bytes().replace(b"-0.0000123", b"-0.0000124", 1))
        refuse(self, self.dir, "funding.csv")

    def test_manifest_hash_and_status_edits_are_refused(self):
        path = self.dir / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["files"]["candles.csv"]["sha256"] = "0" * 64
        path.write_bytes(core.json_bytes(manifest))
        refuse(self, self.dir, "manifest.json")

    def test_sources_edit_is_refused(self):
        path = self.dir / "sources.json"
        path.write_bytes(path.read_bytes().replace(b"2024-01-02", b"2024-01-03", 1))
        # sources.json is the replay input, so the replay regenerates exactly the edited bytes
        # and the file cannot disagree with itself. The edit is caught because the manifest
        # records the original sources.json hash, so the refusal names manifest.json.
        exc = refuse(self, self.dir, "manifest.json", exact=True)
        self.assertIn("differs from replayed evidence", str(exc))
        manifest = json.loads((self.dir / "manifest.json").read_bytes())
        recorded = manifest["files"]
        # The only evidence that no longer matches the manifest is sources.json itself.
        for name, entry in recorded.items():
            matches = core.digest((self.dir / name).read_bytes()) == entry["sha256"]
            self.assertEqual(matches, name != "sources.json", name)

    def test_unrelated_edit_does_not_blame_sources(self):
        # Regression for the empty-field wildcard: the named file must be the tampered one.
        path = self.dir / "candles.csv"
        path.write_bytes(path.read_bytes().replace(b"2000.000000000000000002", b"2000.000000000000000003", 1))
        refuse(self, self.dir, "candles.csv", exact=True)
        with self.assertRaises(AssertionError):
            refuse(self, self.dir, "sources.json", exact=True)

    def test_missing_files_are_refused(self):
        # sources.json is read first, so its absence is reported by name; any other missing
        # evidence file is a directory-inventory mismatch.
        expected = {"sources.json": "sources.json", "candles.csv": "directory",
                    "funding.csv": "directory", "manifest.json": "directory"}
        for name, field in expected.items():
            with self.subTest(name=name):
                backup = (self.dir / name).read_bytes()
                (self.dir / name).unlink()
                refuse(self, self.dir, field, exact=True)
                (self.dir / name).write_bytes(backup)
        load_dataset(self.dir)

    def rewrite_sources(self, mutate):
        path = self.dir / "sources.json"
        data = json.loads(path.read_bytes())
        mutate(data)
        path.write_bytes(core.json_bytes(data))

    def test_wrong_requests_type_is_a_bundle_error_naming_sources(self):
        for bad in ({}, "x", None, 5, True):
            with self.subTest(requests=bad):
                backup = (self.dir / "sources.json").read_bytes()
                self.rewrite_sources(lambda d: d.__setitem__("requests", bad))
                refuse(self, self.dir, "sources.json", exact=True)
                (self.dir / "sources.json").write_bytes(backup)
        load_dataset(self.dir)

    def test_invalid_parameter_shape_or_value_is_a_bundle_error_naming_sources(self):
        mutations = {
            "not_a_dict": lambda p: "x",
            "list": lambda p: [],
            "null": lambda p: None,
            "extra_key": lambda p: dict(p, extra=1),
            "missing_key": lambda p: {k: v for k, v in p.items() if k != "coin"},
            "bad_coin": lambda p: dict(p, coin="../etc"),
            "int_coin": lambda p: dict(p, coin=5),
            "bad_interval": lambda p: dict(p, interval="7m"),
            "negative_start": lambda p: dict(p, start_ms=-1),
            "bad_funding_flag": lambda p: dict(p, with_funding="yes"),
            "bad_pages": lambda p: dict(p, max_pages=0),
            "bad_origin": lambda p: dict(p, base_url="https://user:pw@api.hyperliquid.xyz"),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                backup = (self.dir / "sources.json").read_bytes()
                self.rewrite_sources(lambda d: d.__setitem__("parameters", mutate(d["parameters"])))
                refuse(self, self.dir, "sources.json", exact=True)
                (self.dir / "sources.json").write_bytes(backup)
        load_dataset(self.dir)

    def test_core_wraps_malformed_replay_data_and_keeps_bundle_errors(self):
        original = (self.dir / "sources.json").read_bytes()
        self.rewrite_sources(lambda d: d.__setitem__("requests", "x"))
        with self.assertRaises(core.BundleError) as caught:
            core.read_verified_bundle(self.dir)
        self.assertEqual(caught.exception.field, "sources.json")
        (self.dir / "sources.json").write_bytes(original)
        self.rewrite_sources(lambda d: d.__setitem__("requests", d["requests"] + [d["requests"][0]]))
        with self.assertRaises(core.BundleError) as caught:  # an existing BundleError is preserved
            core.read_verified_bundle(self.dir)
        self.assertEqual(caught.exception.field, "sources.json.requests")

    def test_extra_file_is_refused(self):
        (self.dir / "notes.txt").write_text("x")
        refuse(self, self.dir, "directory")

    def test_symlink_is_refused(self):
        target = self.dir / "elsewhere.csv"
        (self.dir / "candles.csv").rename(target)
        os.symlink(target, self.dir / "candles.csv")
        refuse(self, self.dir, "candles.csv")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs mkfifo")
    def test_non_regular_file_is_refused_without_blocking(self):
        (self.dir / "candles.csv").unlink()
        os.mkfifo(self.dir / "candles.csv")
        refuse(self, self.dir, "candles.csv")

    def test_malformed_json_is_refused(self):
        for name in ("manifest.json", "sources.json"):
            with self.subTest(name=name):
                backup = (self.dir / name).read_bytes()
                for junk in (b"{not json", b"[" * 100_000, b"\xff\xfe", b'{"a": NaN}', b""):
                    (self.dir / name).write_bytes(junk)
                    refuse(self, self.dir, name)
                (self.dir / name).write_bytes(backup)

    def test_oversize_files_are_refused_before_a_full_read(self):
        for name in ds.FILE_LIMITS:
            with self.subTest(name=name):
                limits = dict(ds.FILE_LIMITS, **{name: 10})
                with patch.object(ds, "FILE_LIMITS", limits):
                    exc = refuse(self, self.dir, name)
                self.assertIn("limit", str(exc))

    def test_missing_or_non_directory_is_refused(self):
        refuse(self, self.dir / "absent", "directory")
        refuse(self, self.dir / "candles.csv", "directory")

    def test_error_is_deterministic(self):
        (self.dir / "candles.csv").write_bytes(b"junk")
        messages = set()
        for _ in range(3):
            with self.assertRaises(DatasetError) as caught:
                load_dataset(self.dir)
            messages.add(str(caught.exception))
        self.assertEqual(len(messages), 1)

    def test_loader_never_modifies_the_bundle(self):
        before = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        load_dataset(self.dir)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.dir.iterdir()})


class RowValidationTest(unittest.TestCase):
    """The loader's own strict checks, applied to bytes the verifier would otherwise accept."""

    P = {"interval": "1h", "start_ms": START, "end_ms": START + 3 * HOUR, "_coin": "ETH"}

    def candles(self, mutate=lambda rows: rows, count=3):
        rows = [dict(bar(i)) for i in range(count)]
        rows = mutate(rows)
        return core.csv_bytes(rows, core.CANDLE_FIELDS)

    def funding(self, mutate=lambda rows: rows, count=3):
        return core.csv_bytes(mutate([dict(rate(i)) for i in range(count)]), core.FUNDING_FIELDS)

    def bad_bar(self, field, error_field, **change):
        data = self.candles(lambda rows: [rows[0].update(change) or rows[0], *rows[1:]])
        with self.assertRaises(DatasetError) as caught:
            ds._load_bars(data, self.P, 3)
        self.assertEqual(caught.exception.field, error_field, str(caught.exception))

    def test_baseline_parses(self):
        self.assertEqual(len(ds._load_bars(self.candles(), self.P, 3)), 3)
        self.assertEqual(len(ds._load_funding(self.funding(), self.P, 3)), 3)

    def test_invalid_decimals_are_refused_with_the_cell_path(self):
        for bad in ("NaN", "Infinity", "-Infinity", "1_0", " 1", "1 ", "+1", ".5", "1.", "0x10", "", "1e1000000", "1" * 101, "-1", "0"):
            with self.subTest(bad=bad):
                self.bad_bar("o", "candles.csv:2:o", o=bad)

    def test_ohlc_volume_and_count_rules(self):
        self.bad_bar("h", "candles.csv:2", h="1900")  # high below low
        self.bad_bar("v", "candles.csv:2:v", v="-1")
        self.bad_bar("n", "candles.csv:2:n", n="-1")
        self.bad_bar("n", "candles.csv:2:n", n="1.5")

    def test_invalid_candle_timestamps(self):
        for bad in ("-1", "1.0", "abc", "", "1e3", str(2 ** 63), "01", "+5"):
            with self.subTest(bad=bad):
                self.bad_bar("t", "candles.csv:2:t", t=bad)
        self.bad_bar("T", "candles.csv:2", T=str(START + HOUR))  # inferred-from-interval value is wrong
        self.bad_bar("t", "candles.csv:2", t=str(START + 1), T=str(START + HOUR))  # misaligned

    def test_wrong_market_or_interval(self):
        self.bad_bar("s", "candles.csv:2", s="BTC")
        self.bad_bar("i", "candles.csv:2", i="4h")

    def test_order_duplicates_and_gaps_are_refused(self):
        for name, mutate in (("reversed", lambda r: r[::-1]), ("duplicate", lambda r: [r[0], r[0], r[2]]),
                             ("gap", lambda r: [r[0], r[2], r[1]])):
            with self.subTest(name=name):
                with self.assertRaises(DatasetError):
                    ds._load_bars(self.candles(mutate), self.P, 3)

    def test_row_count_must_match_the_requested_range(self):
        with self.assertRaises(DatasetError) as caught:
            ds._load_bars(self.candles(count=2), self.P, 3)
        self.assertEqual(caught.exception.field, "candles.csv")
        with self.assertRaises(DatasetError):
            ds._load_bars(self.candles(count=4), self.P, 3)

    def test_csv_shape_attacks(self):
        good = self.candles().decode()
        for name, text in (("header", good.replace("t,T", "T,t", 1)), ("crlf", good.replace("\n", "\r\n")),
                           ("short", good.replace(",2\n", "\n", 1)), ("extra", good.replace("\n", ",x\n", 2)),
                           ("quote", good.replace("ETH", '"ET\nH', 1)), ("nul", good.replace("ETH", "ET\x00H", 1)),
                           ("empty", ""), ("headeronly", good.splitlines()[0] + "\n")):
            with self.subTest(name=name):
                with self.assertRaises(DatasetError):
                    ds._load_bars(text.encode(), self.P, 3)
        with self.assertRaises(DatasetError):
            ds._load_bars(b"\xff\xfe", self.P, 3)

    def test_row_bound_is_enforced_while_reading(self):
        with patch.object(ds, "MAX_CANDLE_ROWS", 2):
            with self.assertRaises(DatasetError) as caught:
                ds._load_bars(self.candles(), self.P, 3)
        self.assertIn("more than 2", str(caught.exception))

    def bad_rate(self, error_field, **change):
        data = self.funding(lambda rows: [rows[0].update(change) or rows[0], *rows[1:]])
        with self.assertRaises(DatasetError) as caught:
            ds._load_funding(data, self.P, 3)
        self.assertEqual(caught.exception.field, error_field, str(caught.exception))

    def test_funding_cell_validation(self):
        self.bad_rate("funding.csv:2:fundingRate", fundingRate="NaN")
        self.bad_rate("funding.csv:2:fundingRate", fundingRate="1_0")
        self.bad_rate("funding.csv:2:premium", premium="inf")
        self.bad_rate("funding.csv:2:time", time="-5")
        self.bad_rate("funding.csv:2:time", time=str(START - 1))  # before the range
        self.bad_rate("funding.csv:2:time", time=str(START + 3 * HOUR))  # end is exclusive
        self.bad_rate("funding.csv:2:coin", coin="BTC")

    def test_funding_order_duplicates_and_missing_hours_are_refused(self):
        for name, mutate in (("reversed", lambda r: r[::-1]), ("duplicate", lambda r: [r[0], r[0], r[2]]),
                             ("skip", lambda r: [r[0], r[2], r[1]]),
                             ("two_in_hour", lambda r: [r[0], dict(r[0], time=str(int(r[0]["time"]) + 5)), r[2]])):
            with self.subTest(name=name):
                with self.assertRaises(DatasetError):
                    ds._load_funding(self.funding(mutate), self.P, 3)
        with self.assertRaises(DatasetError):
            ds._load_funding(self.funding(count=2), self.P, 3)

    def test_funding_keeps_actual_timestamps_not_hour_buckets(self):
        records = ds._load_funding(self.funding(), self.P, 3)
        self.assertNotEqual(records[0].time_ms % HOUR, 0)
        self.assertEqual(records[0].time_ms, int(rate(0)["time"]))


class BoundsTest(unittest.TestCase):
    def test_limits_match_collector_caps(self):
        self.assertEqual(ds.MAX_CANDLE_ROWS, 5000)
        self.assertLessEqual(ds.MAX_CANDLE_ROWS, ds.MAX_BARS)
        self.assertEqual(set(ds.FILE_LIMITS), set(core.BUNDLE_FILES))

    def test_funding_beyond_the_evaluator_bound_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            make(d, funding=True)
            with patch.object(ds, "MAX_FUNDING_RECORDS", 2):
                refuse(self, d, "manifest.json.parameters")


class OfflineBoundaryTest(unittest.TestCase):
    FORBIDDEN_MODULES = ("socket", "ssl", "http", "http.client", "urllib.request", "urllib.error", "subprocess",
                         "cli_contract", "research_dataset", "requests", "hyperliquid", "eth_account", "web3")

    def test_importing_the_loader_loads_no_network_modules(self):
        code = ("import sys; sys.path.insert(0, %r); import backtest.dataset; "
                "bad = [m for m in %r if m in sys.modules]; "
                "print(','.join(bad)); sys.exit(1 if bad else 0)") % (HERE, self.FORBIDDEN_MODULES)
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_loading_works_with_network_and_processes_blocked(self):
        def blocked(*args, **kwargs):
            raise AssertionError("network or process access attempted")
        with tempfile.TemporaryDirectory() as d:
            make(d, funding=True)
            with patch.object(socket, "socket", blocked), patch.object(socket, "create_connection", blocked), \
                    patch.object(socket, "getaddrinfo", blocked), patch.object(subprocess, "Popen", blocked), \
                    patch.object(os, "system", blocked), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(len(load_dataset(d).bars), 3)

    def test_sources_have_no_forbidden_capabilities(self):
        banned_imports = {"socket", "ssl", "http", "urllib", "urllib.parse", "urllib.request", "urllib.error", "subprocess", "requests",
                          "importlib", "ctypes", "pickle", "marshal", "shelve", "cli_contract", "research_dataset"}
        banned_names = {"eval", "exec", "compile", "__import__", "getenv", "environ", "system", "popen", "float"}
        for rel in ("backtest/dataset.py", "dataset_core.py"):
            tree = ast.parse((Path(HERE) / rel).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module]
                else:
                    names = []
                for name in names:
                    self.assertNotIn(name, banned_imports, rel)
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, banned_names, rel)
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, banned_names - {"float", "compile"}, rel)

    def test_loader_result_has_no_trading_or_pnl_surface(self):
        fields = {f.name for cls in (ds.LoadedDataset, ds.Provenance) for f in dataclasses.fields(cls)}
        for word in ("pnl", "fee", "slippage", "order", "verdict", "size", "approve", "signal"):
            self.assertFalse([f for f in fields if word in f.lower()], word)


class CoreRefactorTest(unittest.TestCase):
    def test_origin_normalization_matches_the_cli_contract(self):
        class Fail(Exception):
            pass

        class Parser:
            @staticmethod
            def error(message):
                raise Fail(message)

        for base in ("https://api.hyperliquid.xyz", "https://API.hyperliquid.xyz:443/", "https://api.hyperliquid-testnet.xyz",
                     "http://localhost:8080", "https://example.com", "https://u:p@example.com", "https://example.com/x",
                     "https://example.com?q=1", "ftp://example.com", "https://example.com:99999", "", "https://",
                     "HTTPS://API.HYPERLIQUID-TESTNET.XYZ", "https://api.hyperliquid.xyz:8443", "http://[::1]:8080",
                     "https://example.com#f", "https://example.com:abc", "https:/example.com",
                     "https://api.hyperliquid.xyz//", "http://api.hyperliquid.xyz"):
            with self.subTest(base=base):
                args = argparse.Namespace(timeout=15.0, base_url=base, testnet=False)
                try:
                    expected = cli_contract.network_settings(args, Parser)
                except Fail as exc:
                    with self.assertRaises(ValueError) as caught:
                        core.normalize_origin(base)
                    self.assertEqual(str(caught.exception), str(exc))
                else:
                    self.assertEqual(core.normalize_origin(base), expected)

    def test_collector_still_exposes_the_shared_verifier(self):
        import research_dataset
        self.assertIs(research_dataset.verify_bundle, core.verify_bundle)
        self.assertIs(research_dataset.collect, core.collect)

    def test_verify_bundle_still_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as d:
            make(d)
            core.verify_bundle(d)
            (Path(d) / "candles.csv").write_bytes(b"x")
            with self.assertRaises(ValueError):
                core.verify_bundle(d)


if __name__ == "__main__":
    unittest.main()
