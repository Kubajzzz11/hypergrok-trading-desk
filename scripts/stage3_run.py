#!/usr/bin/env python3
"""Thin offline runner for the Stage 3 historical simulation. Reporting wrapper only.

It calls the existing public APIs (offline dataset loader, parse_strategy, run_backtest, the R2 archive and the R3 v3
run store) and writes a chronological trade log, an equity curve, a text report and a summary per slippage case.
It contains no trading logic, no network access, no subprocess and no defaults: every input is an argument.
The output directories must not exist yet. Nothing is ever sent anywhere. This is not a trade approval or a Risk PASS,
and a result here shows nothing about future profitability.
"""
import argparse
import csv
import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest_archive as arc  # noqa: E402
import backtest_repro as repro  # noqa: E402
from backtest.dataset import load_dataset  # noqa: E402
from backtest.dsl import parse_strategy  # noqa: E402
from backtest.engine import RunConfig, render_report, run_backtest  # noqa: E402

EXTRA_LIMITATIONS = (
    "Funding cash flow is not modelled and no funding series was collected; net PnL excludes funding.",
    "Fee and slippage are provisional assumptions, not measured or verified against historical tiers.",
    "The DSL ema is one bounded smoothing step from an SMA seed, not a recursive charting-platform EMA.",
    "No holdout exists, so this is not out-of-sample evidence.",
    "Initial equity is hypothetical accounting only, not real capital.",
)
# The engine's Stage 1 text (engine.LIMITATIONS and engine.G7_STATUS) is written before any storage happens and is kept
# unchanged in the run record. Stage 3 reports a stored and read-back run, so those two stale statements are replaced here,
# in generated reports only. The engine, its source hash and the stored run records are not touched.
STALE_G7_MARKERS = ("G-7 is not fully satisfied", "G-7: run evidence returned in memory only")
STAGE3_G7_LIMITATIONS = (
    "Hashes show internal consistency only.",
    "durably_stored means only that this run record was published, fsynced and read back in the CI runner's local directory. "
    "It is not long-term retention, an independent copy, tamper resistance or replayability.",
    "archive_verified_l1 means only that the source and dataset objects named by the record were re-hashed in the supplied "
    "archive and matched (L1). No replay was attempted, hashes do not establish authenticity, and there is no signature or "
    "external timestamp.",
    "The run record does not contain a verified Git commit identity. status.json github_sha, where present, is "
    "environment-supplied; it is not bound to the run record and not verified against the checked-out tree.",
    "The GitHub Actions artifact is retained for 90 days, not permanently.",
)
G7_REPORT_LINE = ("G-7 (Stage 3 evidence status): run record stored locally and read back (local scope only); archive "
                  "references re-hashed at L1 only; not replayed, not authenticated, no Git commit in the record; the "
                  "Actions artifact is retained for 90 days. See the Stage 3 evidence limitation lines above.")
TRADE_FIELDS = ("n", "side", "entry_decision_bar", "entry_bar_open_time_ms", "entry_reference", "entry_fill", "quantity",
                "notional", "stop_level", "exit_bar_close_time_ms", "exit_reason", "exit_reference", "exit_fill",
                "entry_fee", "exit_fee", "total_fees", "slippage_cost", "gross_pnl", "net_pnl", "bars_held", "stop_gap",
                "equity_after")


def _decimal(text):
    return Decimal(text)


def stage3_limitations(result):
    """Engine limitations without the stale G-7 sentence, plus the Stage 3 evidence statements."""
    kept = [x for x in result.limitations if STALE_G7_MARKERS[0] not in x]
    return kept + list(STAGE3_G7_LIMITATIONS) + list(EXTRA_LIMITATIONS)


def stage3_report_text(result):
    lines = [x for x in render_report(result).split("\n") if not any(m in x for m in STALE_G7_MARKERS)]
    footer = lines.pop()  # the engine's fixed closing disclaimer stays last among engine lines
    lines += [f"Stage 3 evidence limitation: {x}" for x in STAGE3_G7_LIMITATIONS]
    lines += [G7_REPORT_LINE, footer]
    return "\n".join(lines) + "\n" + "\n".join(f"Stage 3 limitation: {x}" for x in EXTRA_LIMITATIONS)


def write_case(out_dir, result, stored):
    out_dir.mkdir(parents=True)
    equity = Decimal(dict(result.config)["initial_equity"])
    rows = []
    for n, t in enumerate(result.trades, 1):
        equity += t.net_pnl
        rows.append({"n": n, "side": t.side, "entry_decision_bar": t.decision_index, "entry_bar_open_time_ms": t.entry_open_time_ms,
                     "entry_reference": t.entry_reference, "entry_fill": t.entry_price, "quantity": t.quantity,
                     "notional": t.notional, "stop_level": t.stop_level, "exit_bar_close_time_ms": t.exit_bar_close_time_ms,
                     "exit_reason": t.exit_reason, "exit_reference": t.exit_reference, "exit_fill": t.exit_price,
                     "entry_fee": t.entry_fee, "exit_fee": t.exit_fee, "total_fees": t.entry_fee + t.exit_fee,
                     "slippage_cost": t.slippage_cost, "gross_pnl": t.gross_pnl, "net_pnl": t.net_pnl,
                     "bars_held": t.bars_held, "stop_gap": t.stop_gap, "equity_after": equity})
    with open(out_dir / "trades.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, TRADE_FIELDS)
        w.writeheader()
        w.writerows(rows)
    with open(out_dir / "equity_curve.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(("bar_close_time_ms", "marked_equity"))
        w.writerows(result.equity_curve)
    op = result.open_position
    summary = {
        "run_id": stored.run_id, "storage_status": stored.storage_status, "format_version": stored.format_version,
        "verdict": result.verdict, "reasons": list(result.reasons),
        "config": dict(result.config), "config_sha256": result.config_sha256,
        "strategy_sha256": result.strategy_sha256, "dataset_manifest_sha256": result.manifest_sha256,
        "engine_source_sha256": result.engine_source_sha256, "runtime": dict(result.runtime),
        "decisions": result.decisions, "simulated_bars": result.simulated_bars,
        "completed_trades": len(result.trades), "open_position": None if op is None else {k: str(v) for k, v in vars(op).items()},
        "metrics": {k: str(v) for k, v in result.metrics}, "counters": dict(result.counters),
        "total_fees": str(sum((t.entry_fee + t.exit_fee for t in result.trades), Decimal(0))),
        "slippage_cost_completed_trades": str(sum((t.slippage_cost for t in result.trades), Decimal(0))),
        "losing_streak_longest": _longest_losing_streak(result.trades),
        "limitations": stage3_limitations(result),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    text = stage3_report_text(result)
    text += f"\nRun record: {stored.run_id} ({stored.storage_status}, format_version {stored.format_version})\n"
    (out_dir / "report.txt").write_text(text)
    return summary


def _longest_losing_streak(trades):
    best = run = 0
    for t in trades:
        run = run + 1 if t.net_pnl < 0 else 0
        best = max(best, run)
    return best


def identity_mismatches(prov, a):
    """Compare the bundle's recorded identity with the approved identity. The loader only checks a bundle against its own
    manifest, so this is the check that the bundle is the approved one. Runs before any archive, run-store or output write."""
    checks = (("coin", prov.coin, a.expect_coin), ("dex", prov.dex, None), ("network", prov.network, a.expect_network),
              ("interval", prov.interval, a.expect_interval), ("start_ms", prov.start_ms, a.expect_start_ms),
              ("end_ms", prov.end_ms, a.expect_end_ms),
              ("funding_requested", prov.funding_requested, a.expect_funding_requested == "true"))
    return [f"{name} is {got!r}, approved {want!r}" for name, got, want in checks if got != want]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundle", type=Path, required=True, help="saved dataset bundle from scripts/research_dataset.py")
    p.add_argument("--strategy", type=Path, required=True, help="DSL strategy JSON file")
    p.add_argument("--archive", type=Path, required=True, help="existing empty or reused local archive directory")
    p.add_argument("--run-root", type=Path, required=True, help="existing local directory for v3 run records")
    p.add_argument("--out", type=Path, required=True, help="new directory for reports; must not exist")
    p.add_argument("--initial-equity", type=_decimal, required=True)
    p.add_argument("--taker-fee-bps", type=_decimal, required=True)
    p.add_argument("--slippage-bps", type=_decimal, action="append", required=True, help="repeat once per case")
    p.add_argument("--score-start-ms", type=int, required=True)
    p.add_argument("--score-end-ms", type=int, required=True)
    p.add_argument("--expect-candles", type=int, required=True)
    p.add_argument("--expect-coin", required=True, help="approved canonical market, e.g. ETH")
    p.add_argument("--expect-network", required=True, help="approved network, e.g. mainnet")
    p.add_argument("--expect-interval", required=True, help="approved interval, e.g. 1h")
    p.add_argument("--expect-start-ms", type=int, required=True, help="approved range start (inclusive)")
    p.add_argument("--expect-end-ms", type=int, required=True, help="approved range end (exclusive)")
    p.add_argument("--expect-funding-requested", choices=("true", "false"), required=True)
    a = p.parse_args(argv)

    dataset = load_dataset(a.bundle)
    prov = dataset.provenance
    if prov.status != "complete" or prov.candles_observed != a.expect_candles or len(dataset.bars) != a.expect_candles:
        print(f"NO RUN: dataset status {prov.status}, candles {prov.candles_observed}, expected {a.expect_candles}", file=sys.stderr)
        return 2
    mismatches = identity_mismatches(prov, a)
    if mismatches:
        print("NO RUN: dataset identity differs from the approved experiment: " + "; ".join(mismatches), file=sys.stderr)
        return 2
    spec = parse_strategy(a.strategy.read_bytes())
    if a.out.exists():
        raise FileExistsError(str(a.out))
    arc.store_sources(a.archive)
    arc.store_dataset(a.archive, a.bundle)
    a.out.mkdir(parents=True)
    index = {"coin": prov.coin, "interval": prov.interval, "start_ms": prov.start_ms, "end_ms": prov.end_ms,
             "as_of_ms": prov.as_of_ms, "candles": prov.candles_observed, "bundle_manifest_sha256": prov.manifest_sha256,
             "funding_requested": prov.funding_requested, "cases": {}}
    for slip in a.slippage_bps:
        config = RunConfig(initial_equity=a.initial_equity, taker_fee_bps=a.taker_fee_bps, slippage_bps=slip,
                           score_start_ms=a.score_start_ms, score_end_ms=a.score_end_ms)
        result = run_backtest(spec, dataset, config)
        stored = repro.store_run(a.run_root, result, a.archive)
        summary = write_case(a.out / f"slippage_{slip}bps", result, stored)
        index["cases"][str(slip)] = {"run_id": stored.run_id, "verdict": result.verdict, "completed_trades": summary["completed_trades"],
                                     "archive_classification": repro.classify_run(stored, a.archive).level}
    (a.out / "index.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
    print(json.dumps(index, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
