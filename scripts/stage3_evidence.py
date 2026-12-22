#!/usr/bin/env python3
"""Stage 3 evidence-preservation driver. Orchestration only: no trading logic, no engine changes, no credentials.

`run` validates the confirmation and the pinned experiment, then (and only then) calls the existing collector, verifies
the saved bundle offline, calls the existing Stage 3 runner, and writes an index, a README and a SHA-256 manifest over
everything under the evidence root. Any failure after collection still writes status, index and manifest so the
diagnostics can be uploaded; it never reports a failed or partial run as complete.
`manifest` and `verify` are offline helpers for the manifest. SHA-256 is an integrity check, not authenticity.
Nothing here authorizes a trade, a Risk PASS or a claim about profitability.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST_NAME = "MANIFEST.sha256.json"
MANIFEST_VERSION = 1
# The only hidden path allowed under the evidence root: the archive store's flock handle (backtest_archive._LOCK_NAME). It
# is created empty on the first archive write, is never read by archive verification (which reads only objects/ and
# datasets/), and carries no evidence. It is excluded from the manifest, recorded in `excluded_transient`, and must be an
# empty regular file if present. Any other hidden path (e.g. an orphan `.tmp-*`) makes manifest generation fail closed,
# because the upload runs with include-hidden-files: false and would silently drop it.
TRANSIENT_CONTROL_FILES = ("archive/.archive.lock",)

# The approved Stage 3 experiment (Issue #26). Changing any value is a new experiment decision, not an edit.
PINNED = {
    "coin": "ETH", "network": "mainnet", "interval": "1h",
    "start_utc": "2026-06-25T11:00:00Z", "end_utc": "2026-12-22T11:00:00Z",
    "start_ms": 1782385200000, "end_ms": 1797937200000,
    "score_start_ms": 1782572400000, "score_end_ms": 1797937200000,
    "expected_candles": 4320, "with_funding": False,
    "initial_equity": "10000", "taker_fee_bps": "4.5", "slippage_bps": ["5", "10", "20"],
}
STRATEGY = {
    "dsl_version": 1, "name": "EMA 20-50 long-flat baseline",
    "entry_long": {"cross_above": [{"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 20}},
                                   {"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 50}}]},
    "exit": {"cross_below": [{"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 20}},
                             {"ema": {"of": {"bar": {"field": "close", "offset": 0}}, "window": 50}}]},
    "stop": {"percent": 5}, "sizing": {"fixed_fraction_equity": "0.5"},
}
LIMITATIONS = (
    "Funding is excluded: no funding series was collected and net PnL does not include funding cash flow.",
    "Fee (4.5 bps taker) and slippage (5/10/20 bps) are provisional assumptions, unverified against historical tiers.",
    "Historical candles do not model spreads, liquidity, queue position or latency.",
    "There is no liquidation or margin model.",
    "One historical window, no holdout: this is not out-of-sample evidence and not proof of profitability.",
    "The DSL ema is one bounded smoothing step from an SMA seed, not a recursive charting-platform EMA.",
    "SHA-256 hashes are integrity checks, not authenticity or tamper-proofing.",
    "Replay status remains not_attempted. GitHub Actions artifacts are time-limited storage, not permanent archival.",
)
# Maintainer decision: 90 days. The workflow pins `retention-days: 90` literally; there is no input to override it. The
# upload-artifact action documents 90 as its maximum unless the repository setting changes it, so a lower repository
# policy may reject the upload. The upload then fails visibly; retention is never silently downgraded.
ARTIFACT_RETENTION_DAYS = 90


class Refused(Exception):
    """A gate failed; nothing past it ran."""


class FinalizationError(Exception):
    """Failure status, index or manifest could not be written: evidence is NOT preserved and must not be uploaded."""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


REQUIRED_REF = "refs/heads/main"


def check_ref(ref):
    """Main-only guard, independent of the confirmation. A dispatch on any other ref could run a modified copy of this code."""
    if ref != REQUIRED_REF:
        raise Refused(f"ref is {ref!r}, not {REQUIRED_REF!r}; dispatch this workflow on main only. No network access or writes were attempted")


def check_confirmation(confirm):
    if confirm != "yes":
        raise Refused(f"confirmation is {confirm!r}, not exactly 'yes'; no network access or writes were attempted")


# ---------------------------------------------------------------- manifest

def _hidden(rel):
    return any(part.startswith(".") for part in rel.split("/"))


def build_manifest(root):
    """Deterministic manifest of every regular file under root except the manifest itself. Fails closed on symlinks
    and non-regular entries."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise Refused(f"{root}: evidence root must be a real directory")
    entries, excluded = [], []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                raise Refused(f"{p.relative_to(root)}: symlinks are not allowed in the evidence bundle")
            if name in dirnames and name.startswith("."):
                raise Refused(f"{p.relative_to(root).as_posix()}: hidden directories are not allowed in the evidence bundle")
        for name in filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if rel == MANIFEST_NAME:
                continue
            if not p.is_file():
                raise Refused(f"{rel}: not a regular file")
            if rel in TRANSIENT_CONTROL_FILES:
                if p.stat().st_size != 0:
                    raise Refused(f"{rel}: transient lock file is not empty; refusing to drop it silently")
                excluded.append(rel)
                continue
            if _hidden(rel):
                raise Refused(f"{rel}: hidden file is neither evidence nor an allowed transient lock; upload drops hidden files")
            entries.append({"path": rel, "bytes": p.stat().st_size, "sha256": _sha256(p)})
    entries.sort(key=lambda e: e["path"])
    return {"manifest_version": MANIFEST_VERSION, "algorithm": "sha256",
            "note": "Integrity check only; not authenticity or tamper-proofing. This file is excluded from its own list.",
            "excluded_transient": sorted(excluded), "files": entries}


def write_manifest(root):
    data = build_manifest(root)
    root = Path(root)
    tmp = root.parent / (root.name + ".manifest.tmp")  # outside the bundle, so a crash never leaves a stray file inside it
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, root / MANIFEST_NAME)  # atomic: the manifest either exists complete or not at all
    return data


def verify_manifest(root):
    """Return a list of problems (empty means every file matches and nothing extra exists)."""
    root = Path(root)
    mpath = root / MANIFEST_NAME
    if mpath.is_symlink() or not mpath.is_file():
        return [f"{MANIFEST_NAME} missing or not a regular file"]
    try:
        m = json.loads(mpath.read_text())
        files = m["files"]
        if m.get("manifest_version") != MANIFEST_VERSION or m.get("algorithm") != "sha256" or not isinstance(files, list):
            return ["unsupported manifest format"]
    except (ValueError, KeyError, TypeError) as exc:
        return [f"manifest unreadable: {exc}"]
    problems, seen = [], set()
    if m.get("excluded_transient", []) not in ([], list(TRANSIENT_CONTROL_FILES)):
        problems.append(f"excluded_transient is not an allowed list: {m.get('excluded_transient')!r}")
    for e in files:
        try:
            rel, size, digest = e["path"], e["bytes"], e["sha256"]
        except (KeyError, TypeError):
            problems.append("malformed manifest entry")
            continue
        parts = rel.split("/") if isinstance(rel, str) else []
        if (not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel
                or any(x in ("", ".", "..") for x in parts) or re.match(r"^[A-Za-z]:", rel)):
            problems.append(f"unsafe path in manifest: {rel!r}")
            continue
        if rel in seen:
            problems.append(f"duplicate path in manifest: {rel}")
            continue
        seen.add(rel)
        if rel == MANIFEST_NAME:
            problems.append("manifest lists itself")
            continue
        if _hidden(rel):
            problems.append(f"{rel}: hidden path listed in manifest; it is not carried by the upload (legacy manifest or unsafe)")
        p = root.joinpath(*parts)
        if any(root.joinpath(*parts[:i]).is_symlink() for i in range(1, len(parts) + 1)):
            problems.append(f"{rel}: symlink")
        elif not p.is_file():
            problems.append(f"{rel}: missing")
        elif p.stat().st_size != size or _sha256(p) != digest:
            problems.append(f"{rel}: size or sha256 mismatch")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                problems.append(f"{rel}: symlink present")
            elif name in filenames and rel in TRANSIENT_CONTROL_FILES and rel not in seen:
                if p.stat().st_size != 0:
                    problems.append(f"{rel}: transient lock file is not empty")
            elif name in filenames and rel != MANIFEST_NAME and rel not in seen:
                problems.append(f"{rel}: present but not in manifest")
    return problems


# ---------------------------------------------------------------- orchestration

def collector_command(bundle):
    return [sys.executable, str(HERE / "research_dataset.py"), "--coin", PINNED["coin"], "--interval", PINNED["interval"],
            "--start", PINNED["start_utc"], "--end", PINNED["end_utc"], "--output", str(bundle), "--json"]


def verify_command(bundle):
    return [sys.executable, str(HERE / "research_dataset.py"), "--verify", str(bundle), "--json"]


def runner_command(bundle, strategy, archive, runs, out):
    cmd = [sys.executable, str(HERE / "stage3_run.py"), "--bundle", str(bundle), "--strategy", str(strategy),
           "--archive", str(archive), "--run-root", str(runs), "--out", str(out),
           "--initial-equity", PINNED["initial_equity"], "--taker-fee-bps", PINNED["taker_fee_bps"],
           "--score-start-ms", str(PINNED["score_start_ms"]), "--score-end-ms", str(PINNED["score_end_ms"]),
           "--expect-candles", str(PINNED["expected_candles"]), "--expect-coin", PINNED["coin"],
           "--expect-network", PINNED["network"], "--expect-interval", PINNED["interval"],
           "--expect-start-ms", str(PINNED["start_ms"]), "--expect-end-ms", str(PINNED["end_ms"]),
           "--expect-funding-requested", "false"]
    for s in PINNED["slippage_bps"]:
        cmd += ["--slippage-bps", s]
    return cmd


def default_exec(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout, p.stderr


def check_bundle_manifest(manifest):
    """Offline provenance gate on the verified manifest; mirrors the approved identity."""
    p, r = manifest["parameters"], manifest["result"]
    want = {"coin": PINNED["coin"], "network": PINNED["network"], "interval": PINNED["interval"],
            "start_ms": PINNED["start_ms"], "end_ms": PINNED["end_ms"], "with_funding": False}
    bad = [f"{k} is {p.get(k)!r}, approved {v!r}" for k, v in want.items() if p.get(k) != v]
    if r.get("status") != "complete":
        bad.append(f"status is {r.get('status')!r}")
    c = (r.get("coverage") or {}).get("candles") or {}
    if c.get("observed") != PINNED["expected_candles"] or c.get("expected") != PINNED["expected_candles"]:
        bad.append(f"candles observed/expected {c.get('observed')}/{c.get('expected')}, approved {PINNED['expected_candles']}")
    return bad


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def run_experiment(evidence, confirm, context, execute=default_exec, now=utc_now):
    """Returns (exit_code, status). Raises Refused before any write if the confirmation gate fails, and FinalizationError
    if a failure could not even be recorded."""
    check_confirmation(confirm)
    evidence = Path(evidence)
    if evidence.exists():
        raise Refused(f"{evidence} already exists; the evidence root must be new")
    evidence.mkdir(parents=True)
    cfg, bundle, archive, runs, reports = (evidence / "config", evidence / "dataset", evidence / "archive",
                                           evidence / "runs", evidence / "reports")
    status = {"state": "started", "stage": "setup", "failure": None, "collection_started_utc": now(), "context": context,
              "collector_as_of_ms": None, "run_ids": {}, "verdicts": {}}

    def finish(code, state, failure=None):
        status.update(state=state, failure=failure, finished_utc=now())
        write_json(evidence / "status.json", status)
        write_index(evidence, status)
        write_manifest(evidence)
        return code, status

    def log(name, rc, out, err):
        (evidence / f"{name}.log").write_text(f"exit_code: {rc}\n--- stdout ---\n{out}\n--- stderr ---\n{err}\n")

    try:
        return _orchestrate(evidence, cfg, bundle, archive, runs, reports, status, finish, log, execute, now)
    except Exception as exc:  # noqa: BLE001 - recorded, never swallowed: the job still fails (exit 1)
        failure = f"unexpected {type(exc).__name__} during stage {status['stage']!r}: {exc}; run is not complete"
        try:
            if (evidence / MANIFEST_NAME).exists():
                (evidence / MANIFEST_NAME).unlink()  # a manifest from a half-finished finalization must not gate an upload
            return finish(1, "failed_exception", failure)
        except Exception as fin:  # noqa: BLE001
            raise FinalizationError(f"{failure}; additionally could not write status/index/manifest "
                                    f"({type(fin).__name__}: {fin}); evidence is NOT preserved") from exc


def _orchestrate(evidence, cfg, bundle, archive, runs, reports, status, finish, log, execute, now):
    cfg.mkdir()
    archive.mkdir()
    runs.mkdir()
    write_json(cfg / "strategy.json", STRATEGY)
    write_json(cfg / "effective_config.json", {"pinned": PINNED, "strategy_file": "config/strategy.json",
                                               "strategy_sha256": _sha256(cfg / "strategy.json"),
                                               "ema_semantics": "DSL ema: one bounded smoothing step from an SMA seed; not recursive EMA",
                                               "artifact_retention_days": ARTIFACT_RETENTION_DAYS})
    status["stage"] = "collect"
    rc, out, err = execute(collector_command(bundle))
    log("collector", rc, out, err)
    if rc != 0:
        return finish(1, "failed_collection", f"collector exited {rc}; no simulation was run")
    status["stage"] = "verify"
    rc, out, err = execute(verify_command(bundle))
    log("verify", rc, out, err)
    if rc != 0:
        return finish(1, "failed_verification", f"offline bundle verification exited {rc}; no simulation was run")
    try:
        manifest = json.loads((bundle / "manifest.json").read_text())
        bad = check_bundle_manifest(manifest)
        status["collector_as_of_ms"] = manifest["parameters"].get("as_of_ms")
        status["bundle_manifest_sha256"] = _sha256(bundle / "manifest.json")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        bad = [f"manifest unreadable: {exc}"]
    if bad:
        return finish(1, "failed_preflight", "dataset does not match the approved experiment: " + "; ".join(bad) + "; no simulation was run")
    status["stage"] = "simulate"
    rc, out, err = execute(runner_command(bundle, cfg / "strategy.json", archive, runs, reports))
    log("runner", rc, out, err)
    if rc != 0:
        return finish(1, "failed_run", f"stage3 runner exited {rc}; diagnostics preserved, run is not complete")
    try:
        idx = json.loads((reports / "index.json").read_text())
        cases = idx["cases"]
        if sorted(cases) != sorted(PINNED["slippage_bps"]):
            raise ValueError(f"cases {sorted(cases)} differ from the approved slippage cases")
        status["run_ids"] = {k: v["run_id"] for k, v in cases.items()}
        status["verdicts"] = {k: v["verdict"] for k, v in cases.items()}
        if len(set(status["run_ids"].values())) != len(cases):
            raise ValueError("run ids are not unique")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return finish(1, "failed_run", f"runner output unreadable or inconsistent: {exc}")
    return finish(0, "complete")


def write_index(evidence, status):
    index = {"index_version": 1, "status": status["state"], "failure": status["failure"], "stage_reached": status["stage"],
             "pinned_experiment": PINNED, "context": status["context"],
             "collection_started_utc": status["collection_started_utc"], "collector_as_of_ms": status.get("collector_as_of_ms"),
             "dataset_bundle_manifest_sha256": status.get("bundle_manifest_sha256"),
             "run_ids": status["run_ids"], "verdicts": status["verdicts"],
             "strategy_sha256": _sha256(evidence / "config" / "strategy.json") if (evidence / "config" / "strategy.json").is_file() else None,
             "replay_status": "not_attempted", "limitations": list(LIMITATIONS),
             "layout": {"dataset/": "verified bundle exactly as collected", "archive/": "R2 source and dataset archive objects and manifests",
                        "runs/": "v3 run records, one per slippage case", "reports/": "per-case trades.csv, equity_curve.csv, report.txt, summary.json and index.json",
                        "config/": "strategy and effective config", "*.log": "collector, verify and runner output",
                        "status.json": "final state", MANIFEST_NAME: "SHA-256 of every other file; hidden transient lock files are excluded and listed in excluded_transient"}}
    write_json(evidence / "INDEX.json", index)
    readme = [f"# Stage 3 evidence bundle: {status['state']}", "",
              "Historical simulation evidence only. Not a trade approval, not a Risk PASS, not a profitability claim.", "",
              f"Status: {status['state']}" + (f" ({status['failure']})" if status["failure"] else ""), "",
              "Window: [%s, %s) ETH mainnet perpetual, 1h, %d candles." % (PINNED["start_utc"], PINNED["end_utc"], PINNED["expected_candles"]),
              "Verify after download: `python3 scripts/stage3_evidence.py verify <downloaded-dir>`.", "", "Limitations:"]
    readme += [f"- {x}" for x in LIMITATIONS]
    (evidence / "README.md").write_text("\n".join(readme) + "\n")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="gate, collect, verify, simulate and write the evidence bundle")
    r.add_argument("--evidence", type=Path, required=True, help="new evidence root; must not exist")
    r.add_argument("--confirm", required=True, help="must be exactly 'yes'")
    r.add_argument("--from-github-env", action="store_true", help="record GITHUB_SHA, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT and GITHUB_WORKFLOW")
    m = sub.add_parser("manifest", help="write the SHA-256 manifest for a directory")
    m.add_argument("root", type=Path)
    v = sub.add_parser("verify", help="verify a downloaded bundle against its manifest")
    v.add_argument("root", type=Path)
    a = p.parse_args(argv)
    try:
        if a.cmd == "run":
            check_ref(os.environ.get("GITHUB_REF"))  # before the confirmation, any write, or any network access
            context = {}
            if a.from_github_env:
                context = {k.lower(): os.environ.get(k) for k in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_WORKFLOW")}
            code, status = run_experiment(a.evidence, a.confirm, context)
            print(f"stage3 evidence: {status['state']}" + (f": {status['failure']}" if status["failure"] else ""))
            return code
        if a.cmd == "manifest":
            data = write_manifest(a.root)
            print(f"wrote {MANIFEST_NAME}: {len(data['files'])} files")
            return 0
        problems = verify_manifest(a.root)
        print("\n".join(problems) if problems else "verified: every file matches the manifest")
        return 1 if problems else 0
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except FinalizationError as exc:
        print(f"FAILED, EVIDENCE NOT PRESERVED: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
