#!/usr/bin/env python3
"""R1 evidence: the canonical computation payload P_out of one backtest equals a committed golden, byte for byte.

P_out is the nine `result` fields `verdict`, `reasons`, `decisions`, `simulated_bars`, `trades`, `open_position`, `metrics`,
`counters` and `equity_curve`, encoded by the runstore's own result encoder and canonical JSON writer. Runtime metadata
(`runtime`, `engine_source_*`, the record envelope, `run_id`, `body_sha256`) is not part of P_out and is never compared here.
CI runs this file on Python 3.9 and 3.14; both must reproduce the same golden. Equality is exact with zero tolerance: nothing is
rounded, normalised or ignored, and a mismatch is a finding, not something to waive.

Provenance. Inputs are fully synthetic and offline: 120 hourly ETH candles from integer arithmetic (`rows()` below), written by
the real collector code from injected responses and read back by the real verified loader (test_research_dataset helpers), one
fixed strategy document (`strategy()`) and one fixed RunConfig (`config()`). No exchange data, network, key or clock is used.
The strategy is a mechanics fixture, not a signal. The golden `scripts/golden/pout_r1.json` was generated with

    python3 scripts/test_backtest_pout_golden.py --regenerate

which writes the canonical bytes without a trailing newline. Regenerate only for a deliberate, reviewed engine change, and update
GOLDEN_SHA256 below in the same change.
"""
import hashlib
import json
import os
import subprocess
import sys
import unittest
from decimal import Decimal as D

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import runstore  # noqa: E402
from backtest.engine import RunConfig, run_backtest  # noqa: E402
from test_backtest_engine import doc, load  # noqa: E402
from test_research_dataset import HOUR, START  # noqa: E402

GOLDEN_PATH = os.path.join(HERE, "golden", "pout_r1.json")
GOLDEN_SHA256 = "a3a31ab5e5c9c0e3a8b19cd51da24dace803ef0429f3c044d338b963e9574ce1"
P_OUT_FIELDS = ("verdict", "reasons", "decisions", "simulated_bars", "trades", "open_position", "metrics", "counters", "equity_curve")
BARS = 120


def rows():
    """(open, high, low, close) per bar, integer arithmetic only: a repeating swing with a slow drift."""
    out = []
    previous = 1000
    for i in range(BARS):
        close = 1000 + ((i * 37) % 23) * 5 - ((i * 11) % 7) * 3 + i // 4
        high = max(previous, close) + 2 + i % 5
        low = min(previous, close) - 2 - i % 3
        out.append((previous, high, low, close))
        previous = close
    return out


def strategy():
    close = {"bar": {"field": "close", "offset": 0}}
    prior = {"bar": {"field": "close", "offset": 1}}
    return doc(entry_long={"gt": [close, prior]}, entry_short={"lt": [close, {"const": "990"}]},
               exit={"ge": [{"bars_in_trade": {}}, {"const": "3"}]},
               stop={"percent": "2"}, take_profit={"percent": "3"}, sizing={"fixed_notional": "1000"})


def config():
    return RunConfig(D("10000"), D("10"), D("5"), START + 5 * HOUR, START + (BARS - 1) * HOUR)


def compute_result():
    return run_backtest(strategy(), load(rows()), config())


def p_out_bytes(result) -> bytes:
    encoded = runstore._encode_result(result)
    return runstore._canonical_bytes({name: encoded[name] for name in P_OUT_FIELDS})


def first_difference(expected: bytes, actual: bytes) -> str:
    if expected == actual:
        return "identical"
    at = next((i for i, (a, b) in enumerate(zip(expected, actual)) if a != b), min(len(expected), len(actual)))
    lo = max(0, at - 40)
    return (f"P_out differs: golden {len(expected)} bytes, actual {len(actual)} bytes, first difference at byte {at}\n"
            f"  golden: ...{expected[lo:at + 40]!r}\n  actual: ...{actual[lo:at + 40]!r}")


def read_golden() -> bytes:
    with open(GOLDEN_PATH, "rb") as handle:
        return handle.read()


class PayloadGoldenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = compute_result()
        cls.actual = p_out_bytes(cls.result)
        cls.golden = read_golden()

    def test_p_out_equals_the_committed_golden_exactly(self):
        info = f"python {sys.version.split()[0]} ({sys.implementation.name})"
        self.assertEqual(self.golden, self.actual, f"{info}: {first_difference(self.golden, self.actual)}")

    def test_golden_file_is_pinned_and_canonical(self):
        self.assertEqual(hashlib.sha256(self.golden).hexdigest(), GOLDEN_SHA256, "golden file changed without a reviewed GOLDEN_SHA256 update")
        value = json.loads(self.golden.decode("ascii"))
        self.assertEqual(tuple(value), tuple(sorted(P_OUT_FIELDS)))
        self.assertEqual(runstore._canonical_bytes(value), self.golden)  # already canonical, no trailing newline

    def test_the_fixture_exercises_the_payload(self):
        # A golden of an empty run would prove nothing: it must hold completed trades, metrics, counters and an equity curve.
        self.assertGreaterEqual(len(self.result.trades), 30)
        self.assertEqual(len(self.result.equity_curve), self.result.simulated_bars)
        self.assertTrue(self.result.metrics and self.result.counters)
        self.assertNotIn(self.result.verdict, ("REJECTED",))

    def test_computation_is_repeatable_in_process(self):
        self.assertEqual(self.actual, p_out_bytes(compute_result()))

    def test_runtime_metadata_is_not_in_the_payload(self):
        value = json.loads(self.actual.decode("ascii"))
        for name in ("runtime", "engine_source_files", "engine_source_sha256", "run_id", "body_sha256"):
            self.assertNotIn(name, value)
        text = self.actual.decode("ascii")
        self.assertNotIn(sys.version.split()[0], text)

    def test_one_field_mutation_is_detected_with_a_diagnostic(self):
        value = json.loads(self.actual.decode("ascii"))
        price = value["trades"][0]["entry_price"]["decimal"]
        value["trades"][0]["entry_price"]["decimal"] = price + "1"  # one trade price, one extra digit
        mutated = runstore._canonical_bytes(value)
        self.assertNotEqual(self.golden, mutated)
        self.assertIn("first difference at byte", first_difference(self.golden, mutated))
        with self.assertRaises(AssertionError):
            self.assertEqual(self.golden, mutated)

    def test_one_byte_mutation_and_truncation_are_detected(self):
        flipped = bytearray(self.actual)
        flipped[len(flipped) // 2] ^= 0x01
        self.assertNotEqual(self.golden, bytes(flipped))
        self.assertNotEqual(self.golden, self.actual[:-1])
        self.assertNotEqual(self.golden, self.actual + b"\n")

    def test_a_changed_input_changes_the_payload(self):
        other = run_backtest(strategy(), load(rows()), RunConfig(D("10000"), D("10"), D("6"), START + 5 * HOUR, START + (BARS - 1) * HOUR))
        self.assertNotEqual(self.golden, p_out_bytes(other))


class EnvironmentIndependenceTest(unittest.TestCase):
    def test_hash_seed_locale_and_timezone_do_not_change_p_out(self):
        golden = read_golden()
        for seed, tz, lang in (("0", "UTC", "C"), ("1", "Pacific/Kiritimati", "C.UTF-8"), ("4242", "America/St_Johns", "C")):
            env = dict(os.environ, PYTHONHASHSEED=seed, TZ=tz, LC_ALL=lang, LANG=lang)
            done = subprocess.run([sys.executable, os.path.abspath(__file__), "--emit"], env=env, capture_output=True, timeout=300)
            self.assertEqual(done.returncode, 0, done.stderr.decode(errors="replace"))
            self.assertEqual(golden, done.stdout, f"PYTHONHASHSEED={seed} TZ={tz} LC_ALL={lang}: {first_difference(golden, done.stdout)}")


def main(argv):
    if argv[1:] == ["--emit"]:
        sys.stdout.buffer.write(p_out_bytes(compute_result()))
        return 0
    if argv[1:] == ["--regenerate"]:
        data = p_out_bytes(compute_result())
        with open(GOLDEN_PATH, "wb") as handle:
            handle.write(data)
        print(f"wrote {GOLDEN_PATH}: {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}")
        return 0
    unittest.main(argv=argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
