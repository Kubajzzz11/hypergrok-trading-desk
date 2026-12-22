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
from unittest import mock
from pathlib import Path

HERE = Path(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(HERE))
import stage3_evidence as ev  # noqa: E402

ROOT = HERE.parent
WORKFLOW = ROOT / ".github/workflows/stage3-evidence.yml"  # the only executable copy; a staged docs copy must not exist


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

    def run_ev(self, fx, confirm="yes"):
        return ev.run_experiment(self.evidence, confirm, {"github_sha": "abc"}, execute=fx, now=lambda: "2026-01-01T00:00:00Z")


class GateTest(Base):
    def test_anything_but_exact_yes_refuses_before_any_command_or_write(self):
        for c in ("no", "", "YES", "yes ", "true", None):
            fx = FakeExec()
            with self.subTest(c=c), self.assertRaises(ev.Refused):
                self.run_ev(fx, confirm=c)
            self.assertEqual(fx.calls, [])
            self.assertFalse(self.evidence.exists())

    def test_existing_evidence_root_is_refused(self):
        self.evidence.mkdir()
        fx = FakeExec()
        with self.assertRaises(ev.Refused):
            self.run_ev(fx)
        self.assertEqual(fx.calls, [])

    def test_cli_refusal_exit_code(self):
        with contextlib.redirect_stderr(io.StringIO()), mock.patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main"}):
            self.assertEqual(ev.main(["run", "--evidence", str(self.evidence), "--confirm", "no"]), 2)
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


class RaisingExec(FakeExec):
    """Raises on the chosen script after the collector has already written the dataset."""
    def __init__(self, boom_on, exc, **kw):
        super().__init__(**kw)
        self.boom_on, self.exc = boom_on, exc

    def __call__(self, cmd):
        name = Path(cmd[1]).name + (" --verify" if "--verify" in cmd else "")
        if name == self.boom_on:
            self.calls.append(cmd)
            raise self.exc
        return super().__call__(cmd)


class ExceptionPreservationTest(Base):
    def assert_preserved(self, code, status, exc_name, stage):
        self.assertEqual((code, status["state"]), (1, "failed_exception"))
        self.assertIn(exc_name, status["failure"])
        self.assertIn(repr(stage), status["failure"])
        self.assertIn("not complete", status["failure"])
        self.assertEqual(ev.verify_manifest(self.evidence), [])
        idx = json.loads((self.evidence / "INDEX.json").read_text())
        self.assertEqual((idx["status"], idx["stage_reached"]), ("failed_exception", stage))
        self.assertTrue((self.evidence / "dataset/manifest.json").exists())  # collected dataset is kept and hashed
        self.assertIn("dataset/manifest.json", {e["path"] for e in ev.build_manifest(self.evidence)["files"]})

    def test_exception_after_collection_preserves_dataset_and_status(self):
        code, status = self.run_ev(RaisingExec("research_dataset.py --verify", OSError("disk on fire")))
        self.assert_preserved(code, status, "OSError", "verify")
        self.assertIn("disk on fire", status["failure"])

    def test_exception_during_runner_invocation_preserves_evidence(self):
        fx = RaisingExec("stage3_run.py", RuntimeError("runner crashed"))
        code, status = self.run_ev(fx)
        self.assert_preserved(code, status, "RuntimeError", "simulate")
        self.assertEqual(status["run_ids"], {})

    def test_malformed_json_after_collection_is_recorded_not_swallowed(self):
        class Bad(FakeExec):
            def __call__(self, cmd):
                rc = super().__call__(cmd)
                if Path(cmd[1]).name == "stage3_run.py":
                    (Path(cmd[cmd.index("--out") + 1]) / "index.json").write_text("{not json")
                return rc
        code, status = self.run_ev(Bad())
        self.assertEqual((code, status["state"]), (1, "failed_run"))
        self.assertEqual(ev.verify_manifest(self.evidence), [])

    def test_cli_exits_nonzero_on_exception(self):
        orig = ev.default_exec
        ev.default_exec = lambda cmd: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = ev.run_experiment(self.evidence, "yes", {}, execute=ev.default_exec)[0]
        finally:
            ev.default_exec = orig
        self.assertEqual(code, 1)
        self.assertEqual(ev.verify_manifest(self.evidence), [])

    def test_finalization_failure_is_loud_and_leaves_no_manifest(self):
        orig = ev.write_manifest
        ev.write_manifest = lambda root: (_ for _ in ()).throw(OSError("cannot write"))
        try:
            with self.assertRaises(ev.FinalizationError) as cm:
                self.run_ev(RaisingExec("stage3_run.py", RuntimeError("runner crashed")))
            self.assertIn("NOT preserved", str(cm.exception))
            self.assertFalse((self.evidence / ev.MANIFEST_NAME).exists())  # workflow upload gate stays closed
        finally:
            ev.write_manifest = orig

    def test_main_maps_finalization_failure_to_exit_3(self):
        def boom(*a, **k):
            raise ev.FinalizationError("x")
        orig = ev.run_experiment
        ev.run_experiment = boom
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err, mock.patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main"}):
                self.assertEqual(ev.main(["run", "--evidence", str(self.evidence), "--confirm", "yes"]), 3)
        finally:
            ev.run_experiment = orig
        self.assertIn("NOT PRESERVED", err.getvalue())

    def test_manifest_write_is_atomic_and_leaves_no_temp_inside_bundle(self):
        (self.evidence).mkdir()
        (self.evidence / "a.txt").write_text("a")
        ev.write_manifest(self.evidence)
        self.assertEqual(sorted(p.name for p in self.evidence.iterdir()), ["MANIFEST.sha256.json", "a.txt"])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["evidence"])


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


class HiddenArchiveTest(Base):
    """Synthetic evidence tree with a real archive-style hidden lock; no network, no collection."""
    LOCK = "archive/.archive.lock"

    def make(self, lock=b""):
        for d in ("archive/objects/sha256/ab", "archive/datasets", "reports"):
            (self.evidence / d).mkdir(parents=True, exist_ok=True)
        (self.evidence / "archive/objects/sha256/ab/obj").write_text("o")
        (self.evidence / "archive/datasets/d.json").write_text("{}")
        (self.evidence / "reports/index.json").write_text("{}")
        if lock is not None:
            (self.evidence / self.LOCK).write_bytes(lock)

    def upload_tree(self, dest):
        """What upload-artifact with include-hidden-files: false carries: everything not hidden, as a ZIP."""
        import zipfile
        zpath = self.dir / "artifact.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            for p in sorted(self.evidence.rglob("*")):
                rel = p.relative_to(self.evidence).as_posix()
                if p.is_file() and not any(x.startswith(".") for x in rel.split("/")):
                    z.write(p, rel)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(dest)
        return zpath

    def test_lock_excluded_truthfully_and_downloaded_zip_verifies(self):
        self.make()
        m = ev.write_manifest(self.evidence)
        self.assertEqual(m["excluded_transient"], [self.LOCK])
        self.assertNotIn(self.LOCK, [e["path"] for e in m["files"]])
        self.assertTrue(all(not e["path"].split("/")[-1].startswith(".") for e in m["files"]))
        self.assertEqual(ev.verify_manifest(self.evidence), [])  # pre-upload, lock present
        out = self.dir / "downloaded"
        self.upload_tree(out)
        self.assertFalse((out / self.LOCK).exists())
        self.assertEqual(ev.verify_manifest(out), [])  # post-download, via the CLI too
        self.assertEqual(ev.main(["verify", str(out)]), 0)

    def test_manifest_deterministic_with_and_without_lock(self):
        self.make()
        a = ev.build_manifest(self.evidence)
        (self.evidence / self.LOCK).unlink()
        b = ev.build_manifest(self.evidence)
        self.assertEqual(a["files"], b["files"])

    def test_downloaded_zip_missing_required_file_fails(self):
        self.make()
        ev.write_manifest(self.evidence)
        out = self.dir / "downloaded"
        self.upload_tree(out)
        (out / "archive/datasets/d.json").unlink()
        self.assertTrue(any("d.json: missing" in p for p in ev.verify_manifest(out)))

    def test_downloaded_zip_with_unexpected_file_fails(self):
        self.make()
        ev.write_manifest(self.evidence)
        out = self.dir / "downloaded"
        self.upload_tree(out)
        (out / "extra.txt").write_text("x")
        self.assertTrue(any("not in manifest" in p for p in ev.verify_manifest(out)))

    def test_nonempty_or_wrong_type_lock_refused(self):
        self.make(lock=b"data")
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)
        (self.evidence / self.LOCK).unlink()
        (self.evidence / self.LOCK).mkdir()
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)

    def test_other_hidden_paths_refused(self):
        self.make()
        for rel in ("archive/.tmp-0123", ".hidden", "reports/.x"):
            with self.subTest(rel=rel):
                (self.evidence / rel).write_text("x")
                with self.assertRaises(ev.Refused):
                    ev.build_manifest(self.evidence)
                (self.evidence / rel).unlink()
        (self.evidence / "archive/.d").mkdir()
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)

    def test_lock_symlink_refused(self):
        self.make(lock=None)
        (self.evidence / self.LOCK).symlink_to(self.dir / "outside")
        with self.assertRaises(ev.Refused):
            ev.build_manifest(self.evidence)

    def test_legacy_manifest_listing_lock_is_reported_not_verified(self):
        """Models the existing run 51106341358 ZIP: manifest lists the lock, the upload lacks it."""
        self.make(lock=None)
        good = ev.build_manifest(self.evidence)
        good["files"].append({"path": self.LOCK, "bytes": 0, "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"})
        good["files"].sort(key=lambda e: e["path"])
        (self.evidence / ev.MANIFEST_NAME).write_text(json.dumps(good))
        problems = ev.verify_manifest(self.evidence)
        self.assertTrue(any(f"{self.LOCK}: missing" in p for p in problems))

    def test_hostile_excluded_transient_rejected(self):
        self.make()
        m = ev.build_manifest(self.evidence)
        m["excluded_transient"] = ["reports/index.json"]
        (self.evidence / ev.MANIFEST_NAME).write_text(json.dumps(m))
        self.assertTrue(any("excluded_transient" in p for p in ev.verify_manifest(self.evidence)))

    def test_workflow_still_drops_hidden_files_so_manifest_must_not_need_them(self):
        t = WORKFLOW.read_text()
        self.assertEqual(re.findall(r"include-hidden-files:\s*(\S+)", t), ["false"])


class RefGuardTest(unittest.TestCase):
    def test_non_main_ref_refused_even_with_yes_and_nothing_written(self):
        import tempfile
        for ref in (None, "", "refs/heads/feature", "refs/heads/main2", "refs/tags/main", "refs/pull/1/merge"):
            with self.subTest(ref=ref), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {}, clear=False):
                if ref is None:
                    os.environ.pop("GITHUB_REF", None)
                else:
                    os.environ["GITHUB_REF"] = ref
                evidence = Path(d) / "ev"
                with mock.patch.object(ev, "run_experiment", side_effect=AssertionError("must not run")):
                    self.assertEqual(ev.main(["run", "--evidence", str(evidence), "--confirm", "yes"]), 2)
                self.assertFalse(evidence.exists())

    def test_main_ref_passes_guard(self):
        ev.check_ref("refs/heads/main")


class WorkflowGuardTest(unittest.TestCase):
    """Text-level guard (stdlib only, no YAML parser) on the installed, executable workflow."""
    def text(self):
        self.assertTrue(WORKFLOW.is_file(), f"{WORKFLOW} must exist: a staged non-executable copy does not count")
        return WORKFLOW.read_text()

    def test_no_staged_duplicate_workflow_exists(self):
        stray = [p for p in (ROOT / "docs").rglob("*") if p.is_file() and "workflow" in p.name and p.suffix in (".yml", ".yaml")]
        self.assertEqual(stray, [])
        self.assertEqual(sorted(p.name for p in (ROOT / ".github/workflows").glob("stage3*")), ["stage3-evidence.yml"])

    def test_only_manual_trigger_and_confirmation_defaults_no(self):
        t = self.text()
        on = re.search(r"^on:\n((?:[ \t]+.*\n|\n)+)", t, re.M).group(1)
        self.assertEqual(re.findall(r"^  (\w+):", on, re.M), ["workflow_dispatch"])
        for bad in ("push", "pull_request", "schedule", "workflow_run", "repository_dispatch", "workflow_call", "pull_request_target"):
            self.assertNotRegex(t, rf"^\s*{bad}\s*:")
        self.assertNotIn("cron", t)
        self.assertEqual(re.findall(r"^      (\w+):\n", on, re.M), ["confirm"])  # the only input
        conf = re.search(r"confirm:\n(?:        .*\n)+", t).group(0)
        self.assertIn("type: choice", conf)
        self.assertIn('default: "no"', conf)
        self.assertIn('options: ["no", "yes"]', conf)
        self.assertNotIn("retention_days", t)
        self.assertNotIn("--retention-days", t)

    def test_permissions_least_privilege_and_no_secrets(self):
        t = self.text()
        self.assertEqual(re.findall(r"^permissions:\n((?:  .*\n)+)", t, re.M), ["  contents: read\n"])
        self.assertNotRegex(t, r"write-all|:\s*write\b|id-token")
        self.assertNotIn("secrets.", t)
        self.assertNotIn("persist-credentials: true", t)
        self.assertIn("persist-credentials: false", t)
        self.assertNotRegex(t, r"^\s*environment:")

    def test_actions_pinned_to_audited_shas_and_retention_is_90(self):
        t = self.text()
        uses = re.findall(r"uses:\s*(\S+)", t)
        self.assertEqual(uses, ["actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                                "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
                                "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"])
        self.assertEqual(re.findall(r"retention-days:\s*(\S+)", t), ["90"])
        self.assertEqual(ev.ARTIFACT_RETENTION_DAYS, 90)

    def test_upload_gated_on_verified_manifest(self):
        t = self.text()
        self.assertRegex(t, r"id: verify")
        self.assertIn("steps.verify.outcome == 'success'", t)
        upload = t[t.index("Upload evidence bundle"):]
        self.assertNotIn("continue-on-error", t)
        self.assertIn("if-no-files-found: error", upload)

    def test_main_only_job_guard_independent_of_confirm(self):
        t = self.text()
        job = t[t.index("  evidence:"):]
        head = job[:job.index("steps:")]
        self.assertRegex(head, r"(?m)^    if: \$\{\{ github\.ref == 'refs/heads/main' \}\}$")
        self.assertNotIn("confirm", head.split("if:")[1].splitlines()[0].lower())
        self.assertIn("GITHUB_REF", Path(ev.__file__).read_text())

    def test_untrusted_inputs_only_via_env(self):
        t = self.text()
        for m in re.finditer(r"run: \|?\n?((?:\s{10,}.*\n)+)", t):
            self.assertNotIn("${{", m.group(1), "expression interpolated into a shell script")

    def test_no_additional_experiments(self):
        t = self.text()
        self.assertNotRegex(t, r"(?m)^[^#\n]*research_dataset\.py")  # collector is reached only through stage3_evidence.py
        self.assertEqual(t.count("stage3_evidence.py run"), 1)


if __name__ == "__main__":
    unittest.main()
