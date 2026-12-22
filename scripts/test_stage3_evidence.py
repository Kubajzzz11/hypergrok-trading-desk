#!/usr/bin/env python3
"""Offline tests for the Stage 3 evidence driver and its workflow guard. Synthetic only: the collector and runner are
replaced by fakes, so no network, market data or simulation ever runs here. Remote upload integrity is NOT tested."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(HERE))
import stage3_evidence as ev  # noqa: E402

ROOT = HERE.parent
WORKFLOWS = [ROOT / ".github/workflows/stage3-evidence.yml", ROOT / "docs/stage3/stage3-evidence.workflow.yml"]


def good_manifest(**over):
    p = {"coin": "ETH", "network": "mainnet", "interval": "1h", "start_ms": ev.PINNED["start_ms"],
         "end_ms": ev.PINNED["end_ms"], "with_funding": False, "as_of_ms": 1797940000000}
    p.update(over.pop("params", {}))
    r = {"status": "complete", "coverage": {"candles": {"observed": 4320, "expected": 4320}}}
    r.update(over)
    return {"parameters": p, "result": r}


class FakeExec:
    """Stands in for the collector, verifier and runner; records every command."""
    def __init__(self, manifest=None, collect_rc=0, verify_rc=0, run_rc=0, cases=None):
        self.calls, self.manifest = [], manifest or good_manifest()
        self.collect_rc, self.verify_rc, self.run_rc = collect_rc, verify_rc, run_rc
        self.cases = cases or {s: {"run_id": f"run-{s}", "verdict": "NO RESULT"} for s in ev.PINNED["slippage_bps"]}

    def __call__(self, cmd):
        self.calls.append(cmd)
        script = Path(cmd[1]).name
        if script == "research_dataset.py" and "--verify" in cmd:
            return self.verify_rc, "{}", ""
        if script == "research_dataset.py":
            if self.collect_rc == 0:
                b = Path(cmd[cmd.index("--output") + 1])
                b.mkdir()
                (b / "manifest.json").write_text(json.dumps(self.manifest))
                (b / "candles.csv").write_text("t\n")
            return self.collect_rc, "", "collector said no" if self.collect_rc else ""
        out = Path(cmd[cmd.index("--out") + 1])
        if self.run_rc == 0:
            for s in self.cases:
                (out / f"slippage_{s}bps").mkdir(parents=True)
                for n in ("trades.csv", "equity_curve.csv", "report.txt", "summary.json"):
                    (out / f"slippage_{s}bps" / n).write_text(n)
            (out / "index.json").write_text(json.dumps({"cases": self.cases}))
        else:
            out.mkdir()
            (out / "partial.txt").write_text("partial")
        return self.run_rc, "ok", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.evidence = self.dir / "evidence"

    def run_ev(self, fx, confirm="yes", retention="30"):
        return ev.run_experiment(self.evidence, confirm, retention, {"github_sha": "abc"}, execute=fx, now=lambda: "2026-01-01T00:00:00Z")


class GateTest(Base):
    def test_anything_but_exact_yes_refuses_before_any_command_or_write(self):
        for c in ("no", "", "YES", "yes ", "true", None):
            fx = FakeExec()
            with self.subTest(c=c), self.assertRaises(ev.Refused):
                self.run_ev(fx, confirm=c)
            self.assertEqual(fx.calls, [])
            self.assertFalse(self.evidence.exists())

    def test_retention_must_be_explicit_and_nonzero(self):
        for r in ("", "0", "-1", "abc", "1.5", "99999", None, "030"):
            fx = FakeExec()
            with self.subTest(r=r), self.assertRaises(ev.Refused):
                self.run_ev(fx, retention=r)
            self.assertEqual(fx.calls, [])
            self.assertFalse(self.evidence.exists())

    def test_existing_evidence_root_is_refused(self):
        self.evidence.mkdir()
        fx = FakeExec()
        with self.assertRaises(ev.Refused):
            self.run_ev(fx)
        self.assertEqual(fx.calls, [])

    def test_cli_refusal_exit_code(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ev.main(["run", "--evidence", str(self.evidence), "--confirm", "no", "--retention-days", "30"]), 2)
        self.assertFalse(self.evidence.exists())


class PinnedTest(unittest.TestCase):
    def test_pinned_identity_is_exactly_the_approved_experiment(self):
        P = ev.PINNED
        self.assertEqual((P["start_utc"], P["end_utc"]), ("2026-06-25T11:00:00Z", "2026-12-22T11:00:00Z"))
        self.assertEqual((P["start_ms"], P["end_ms"], P["score_start_ms"], P["score_end_ms"]),
                         (1782385200000, 1797937200000, 1782572400000, 1797937200000))
        self.assertEqual((P["coin"], P["network"], P["interval"], P["expected_candles"], P["with_funding"]), ("ETH", "mainnet", "1h", 4320, False))
        self.assertEqual((P["initial_equity"], P["taker_fee_bps"], P["slippage_bps"]), ("10000", "4.5", ["5", "10", "20"]))
        self.assertEqual((P["end_ms"] - P["start_ms"]) // 3_600_000, 4320)
        self.assertEqual(ev.STRATEGY["stop"], {"percent": 5})
        self.assertEqual(ev.STRATEGY["sizing"], {"fixed_fraction_equity": "0.5"})
        self.assertEqual([x["ema"]["window"] for x in ev.STRATEGY["entry_long"]["cross_above"]], [20, 50])
        self.assertNotIn("entry_short", ev.STRATEGY)

    def test_command_construction(self):
        c = ev.collector_command(Path("/b"))
        self.assertEqual(c[2:], ["--coin", "ETH", "--interval", "1h", "--start", "2026-06-25T11:00:00Z", "--end", "2026-12-22T11:00:00Z", "--output", "/b", "--json"])
        self.assertNotIn("--with-funding", c)
        r = ev.runner_command(Path("/b"), Path("/s"), Path("/a"), Path("/r"), Path("/o"))
        self.assertEqual([r[i + 1] for i, x in enumerate(r) if x == "--slippage-bps"], ["5", "10", "20"])
        for flag, val in (("--score-start-ms", "1782572400000"), ("--score-end-ms", "1797937200000"), ("--expect-candles", "4320"),
                          ("--expect-start-ms", "1782385200000"), ("--expect-end-ms", "1797937200000"),
                          ("--expect-funding-requested", "false"), ("--taker-fee-bps", "4.5"), ("--initial-equity", "10000")):
            self.assertEqual(r[r.index(flag) + 1], val)


class SequenceTest(Base):
    def test_complete_run_preserves_everything_and_verifies(self):
        fx = FakeExec()
        code, status = self.run_ev(fx)
        self.assertEqual((code, status["state"]), (0, "complete"))
        self.assertEqual([Path(c[1]).name for c in fx.calls], ["research_dataset.py", "research_dataset.py", "stage3_run.py"])
        self.assertEqual(sorted(status["run_ids"]), ["10", "20", "5"])
        self.assertEqual(len(set(status["run_ids"].values())), 3)
        names = {e["path"] for e in ev.build_manifest(self.evidence)["files"]}
        for want in ("dataset/manifest.json", "config/strategy.json", "config/effective_config.json", "reports/index.json",
                     "reports/slippage_5bps/trades.csv", "reports/slippage_20bps/equity_curve.csv", "reports/slippage_10bps/summary.json",
                     "reports/slippage_10bps/report.txt", "INDEX.json", "README.md", "status.json", "collector.log", "runner.log"):
            self.assertIn(want, names)
        self.assertEqual(ev.verify_manifest(self.evidence), [])
        index = json.loads((self.evidence / "INDEX.json").read_text())
        self.assertEqual(index["replay_status"], "not_attempted")
        self.assertEqual(index["collector_as_of_ms"], 1797940000000)
        self.assertEqual(index["context"], {"github_sha": "abc"})
        self.assertTrue(index["dataset_bundle_manifest_sha256"])

    def test_no_result_verdicts_are_preserved_not_filtered(self):
        fx = FakeExec(cases={s: {"run_id": f"r{s}", "verdict": "NO RESULT"} for s in ev.PINNED["slippage_bps"]})
        code, status = self.run_ev(fx)
        self.assertEqual(code, 0)
        self.assertEqual(set(status["verdicts"].values()), {"NO RESULT"})

    def test_preflight_failures_never_run_the_simulation(self):
        bad = {
            "incomplete": good_manifest(status="incomplete"),
            "missing candle": good_manifest(coverage={"candles": {"observed": 4319, "expected": 4320}}),
            "wrong count": good_manifest(coverage={"candles": {"observed": 4321, "expected": 4321}}),
            "coin": good_manifest(params={"coin": "BTC"}), "network": good_manifest(params={"network": "testnet"}),
            "interval": good_manifest(params={"interval": "4h"}), "start": good_manifest(params={"start_ms": ev.PINNED["start_ms"] + 3600000}),
            "end": good_manifest(params={"end_ms": ev.PINNED["end_ms"] - 3600000}), "funding": good_manifest(params={"with_funding": True}),
        }
        for name, m in bad.items():
            with self.subTest(name):
                self.tearDown_dir()
                fx = FakeExec(manifest=m)
                code, status = self.run_ev(fx)
                self.assertEqual((code, status["state"]), (1, "failed_preflight"))
                self.assertNotIn("stage3_run.py", [Path(c[1]).name for c in fx.calls])
                self.assertFalse((self.evidence / "reports").exists())
                self.assertEqual(ev.verify_manifest(self.evidence), [])  # diagnostics still hashed
                self.assertEqual(json.loads((self.evidence / "INDEX.json").read_text())["status"], "failed_preflight")

    def tearDown_dir(self):
        import shutil
        shutil.rmtree(self.evidence, ignore_errors=True)

    def test_collector_and_verify_failures_stop_before_simulation(self):
        for kw, state in (({"collect_rc": 1}, "failed_collection"), ({"verify_rc": 1}, "failed_verification")):
            with self.subTest(state):
                self.tearDown_dir()
                fx = FakeExec(**kw)
                code, status = self.run_ev(fx)
                self.assertEqual((code, status["state"]), (1, state))
                self.assertNotIn("stage3_run.py", [Path(c[1]).name for c in fx.calls])
                self.assertEqual(len(fx.calls), 1 if state == "failed_collection" else 2)
                self.assertEqual(ev.verify_manifest(self.evidence), [])

    def test_runner_failure_keeps_diagnostics_and_never_reports_complete(self):
        code, status = self.run_ev(FakeExec(run_rc=2))
        self.assertEqual((code, status["state"]), (1, "failed_run"))
        self.assertTrue((self.evidence / "reports/partial.txt").exists())
        self.assertTrue((self.evidence / "dataset/manifest.json").exists())
        self.assertEqual(ev.verify_manifest(self.evidence), [])

    def test_inconsistent_runner_output_is_failure(self):
        code, status = self.run_ev(FakeExec(cases={"5": {"run_id": "x", "verdict": "v"}}))
        self.assertEqual((code, status["state"]), (1, "failed_run"))
        code2, _ = (None, None)
        self.tearDown_dir()
        same = {s: {"run_id": "same", "verdict": "v"} for s in ev.PINNED["slippage_bps"]}
        code, status = self.run_ev(FakeExec(cases=same))
        self.assertEqual((code, status["state"]), (1, "failed_run"))


class ManifestTest(Base):
    def make(self):
        (self.evidence / "a").mkdir(parents=True)
        (self.evidence / "a" / "x.txt").write_text("x")
        (self.evidence / "y.txt").write_text("y")

    def test_deterministic_and_self_excluding(self):
        self.make()
        m1 = ev.write_manifest(self.evidence)
        first = (self.evidence / ev.MANIFEST_NAME).read_bytes()
        m2 = ev.write_manifest(self.evidence)
        self.assertEqual(m1, m2)
        self.assertEqual(first, (self.evidence / ev.MANIFEST_NAME).read_bytes())
        self.assertEqual([e["path"] for e in m1["files"]], ["a/x.txt", "y.txt"])
        self.assertEqual(ev.verify_manifest(self.evidence), [])

    def test_tamper_missing_and_extra_files_detected(self):
        self.make()
        ev.write_manifest(self.evidence)
        (self.evidence / "y.txt").write_text("Y")
        self.assertTrue(any("mismatch" in p for p in ev.verify_manifest(self.evidence)))
        (self.evidence / "y.txt").write_text("y")
        (self.evidence / "extra.txt").write_text("e")
        self.assertTrue(any("not in manifest" in p for p in ev.verify_manifest(self.evidence)))
        (self.evidence / "extra.txt").unlink()
        (self.evidence / "a" / "x.txt").unlink()
        self.assertTrue(any("missing" in p for p in ev.verify_manifest(self.evidence)))

    def test_symlinks_rejected_at_build_and_verify(self):
        self.make()
        (self.evidence / "link").symlink_to(self.dir)
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)
        (self.evidence / "link").unlink()
        (self.evidence / "flink").symlink_to(self.evidence / "y.txt")
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)
        (self.evidence / "flink").unlink()
        ev.write_manifest(self.evidence)
        (self.evidence / "y.txt").unlink()
        (self.evidence / "y.txt").symlink_to(self.dir / "outside")
        self.assertTrue(ev.verify_manifest(self.evidence))

    def test_hostile_manifests_rejected(self):
        self.make()
        good = ev.build_manifest(self.evidence)["files"][0]
        for path in ("../outside", "/etc/passwd", "a/../y.txt", "a//x.txt", "./y.txt", "a\\x.txt", "C:/x", ""):
            with self.subTest(path=path):
                m = {"manifest_version": 1, "algorithm": "sha256", "files": [dict(good, path=path)]}
                (self.evidence / ev.MANIFEST_NAME).write_text(json.dumps(m))
                self.assertTrue(any("unsafe" in p for p in ev.verify_manifest(self.evidence)))
        m = {"manifest_version": 1, "algorithm": "sha256", "files": [good, good]}
        (self.evidence / ev.MANIFEST_NAME).write_text(json.dumps(m))
        self.assertTrue(any("duplicate" in p for p in ev.verify_manifest(self.evidence)))
        (self.evidence / ev.MANIFEST_NAME).write_text("not json")
        self.assertTrue(ev.verify_manifest(self.evidence))

    def test_missing_manifest_fails(self):
        self.make()
        self.assertTrue(ev.verify_manifest(self.evidence))


class WorkflowGuardTest(unittest.TestCase):
    """Text-level guard (stdlib only, no YAML parser). Applies to the installed workflow and to the staged copy."""
    def files(self):
        found = [p for p in WORKFLOWS if p.exists()]
        self.assertTrue(found, "no stage3 workflow found")
        return found

    def test_only_manual_trigger_and_confirmation_defaults_no(self):
        for p in self.files():
            t = p.read_text()
            on = re.search(r"^on:\n((?:[ \t]+.*\n|\n)+)", t, re.M).group(1)
            self.assertEqual(re.findall(r"^  (\w+):", on, re.M), ["workflow_dispatch"], p)
            for bad in ("push", "pull_request", "schedule", "workflow_run", "repository_dispatch", "workflow_call", "pull_request_target"):
                self.assertNotRegex(t, rf"^\s*{bad}\s*:", p)
            self.assertNotIn("cron", t)
            conf = re.search(r"confirm:\n(?:        .*\n)+", t).group(0)
            self.assertIn("type: choice", conf)
            self.assertIn('default: "no"', conf)
            self.assertIn('options: ["no", "yes"]', conf)
            retention = re.search(r"retention_days:\n(?:        .*\n)+", t).group(0)
            self.assertNotRegex(retention, r"(?m)^\s+default:")

    def test_permissions_least_privilege_and_no_secrets(self):
        for p in self.files():
            t = p.read_text()
            self.assertEqual(re.findall(r"^permissions:\n((?:  .*\n)+)", t, re.M), ["  contents: read\n"], p)
            self.assertNotRegex(t, r"write-all|:\s*write\b|id-token")
            self.assertNotIn("secrets.", t)
            self.assertNotIn("persist-credentials: true", t)
            self.assertIn("persist-credentials: false", t)
            self.assertNotRegex(t, r"^\s*environment:")

    def test_actions_pinned_to_full_sha_and_retention_not_hardcoded(self):
        for p in self.files():
            t = p.read_text()
            uses = re.findall(r"uses:\s*(\S+)", t)
            self.assertEqual(len(uses), 3, uses)
            for u in uses:
                self.assertRegex(u, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
            self.assertRegex(t, r"retention-days:\s*\$\{\{ inputs\.retention_days \}\}")
            self.assertNotRegex(t, r"retention-days:\s*\d")

    def test_untrusted_inputs_only_via_env(self):
        for p in self.files():
            t = p.read_text()
            for m in re.finditer(r"run: \|?\n?((?:\s{10,}.*\n)+)", t):
                self.assertNotIn("${{", m.group(1), "expression interpolated into a shell script")

    def test_no_additional_experiments_and_upload_failure_is_visible(self):
        for p in self.files():
            t = p.read_text()
            self.assertNotRegex(t, r"(?m)^[^#\n]*research_dataset\.py")  # collector is reached only through stage3_evidence.py
            self.assertEqual(t.count("stage3_evidence.py run"), 1)
            self.assertIn("if-no-files-found: error", t)
            self.assertNotIn("continue-on-error", t)


if __name__ == "__main__":
    unittest.main()
