"""Chronological fold runner for the Stage 1 backtest engine (in memory only).

Contract: docs/STAGE1_DECISIONS.md section 12. It splits one verified dataset into caller-supplied,
ordered, contiguous scoring segments, runs the unchanged `run_backtest` once per segment with the same
strategy, dataset and cost assumptions (only `score_start_ms` / `score_end_ms` change), and returns a
deterministic aggregate that always keeps the per-segment breakdown next to the pooled figures.

Offline by construction: it imports only `backtest.engine` / `backtest.evaluator` and the standard library
(`dataclasses`, `decimal`, `json`, `typing`). No network, file, environment, process, exchange or key access.
It places no order. Nothing is persisted: the run store format and the source identity manifests are
untouched. A result is evidence only, not a Risk PASS, trade approval or sizing authority.

What it does not claim: segments are chronological, not out-of-sample (no holdout or fitting control exists
here), not independent statistical samples, and the 100-trade indicator is a count, not evidence of an edge.
No parameter fitting, bootstrap, baseline, funding cash flow or holdout ledger exists in this module.
"""
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from backtest.dataset import LoadedDataset
from backtest.engine import (
    MIN_COMPLETED_TRADES,
    OOS_EVIDENCE_TRADES,
    REPORT_FOOTER,
    VERDICT_EXPLORATORY,
    VERDICT_NO_RESULT,
    VERDICT_REJECTED,
    BacktestResult,
    RunConfig,
    run_backtest,
)
from backtest.evaluator import DECIMAL_CONTEXT as _C, MAX_MS

FOLD_VERSION = "stage1-folds-v1"
HUNDRED_TRADE_NOTE = ("Pooled chronological completed-trade count against the 100-trade indicator. This is a count only: "
                      "it is not out-of-sample evidence, the segments are not independent samples, and it does not "
                      "show an edge.")
LIMITATIONS = (
    "Segments are chronological slices scored with fixed strategy and costs. They are not out-of-sample: no holdout, fitting or selection control exists in this module.",
    "Segments are not independent statistical samples. No uncertainty interval, baseline or multiple-testing correction is computed.",
    "Each segment starts flat with the base initial_equity. Nothing carries across segments, equity is not compounded, and no pooled drawdown is computed.",
    "A position still open at a segment end is not force-closed or counted as a completed trade. It is disclosed per segment as a mark-to-market state, so a trade that straddles a boundary is excluded from both neighbours.",
    "Each segment's simulation covers one bar past its last decision (the bar whose close is the next segment's first decision). That bar is used only for fills and marking, never for a signal.",
    "Funding cash flow is not modelled by the engine, so pooled PnL excludes it.",
    "Weak segment: fewer than 30 completed trades or realised net PnL at or below 0. A strong segment never hides a weak one.",
    "Positive PnL in every segment is not an edge. PASS is unavailable in v1.",
)

_ZERO = Decimal(0)


class FoldPlanError(ValueError):
    """The caller-supplied boundaries are invalid. They are never repaired, sorted or clipped."""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_fold_plan(boundaries, dataset=None) -> Tuple[Tuple[int, int], ...]:
    """Return the plan as a tuple of (start_ms, end_ms) half-open decision-time intervals, or raise FoldPlanError.

    Required: at least one segment; each a pair of non-bool integers with 0 <= start < end <= MAX_MS; segments
    in order with each start equal to the previous end (a gap, an overlap or an unsorted order is an error).
    When `dataset` is a usable LoadedDataset the plan must also lie inside the engine's scoring range
    [D_0, D_last], D_i = close_time_ms[i] + 1 (engine 11.2). Otherwise the range is left to the engine.
    """
    if not isinstance(boundaries, (tuple, list)) or not boundaries:
        raise FoldPlanError("fold boundaries must be a non-empty list of (start_ms, end_ms) pairs")
    plan = []
    for index, pair in enumerate(boundaries):
        if not (isinstance(pair, (tuple, list)) and len(pair) == 2 and all(_is_int(x) for x in pair)):
            raise FoldPlanError(f"segment {index}: must be a (start_ms, end_ms) pair of integers")
        start, end = pair
        if start < 0 or end > MAX_MS:
            raise FoldPlanError(f"segment {index}: boundaries must be UTC milliseconds between 0 and {MAX_MS}")
        if start >= end:
            raise FoldPlanError(f"segment {index}: empty or reversed ({start} >= {end}); intervals are [start_ms, end_ms)")
        plan.append((start, end))
    for index in range(1, len(plan)):
        previous_end, start = plan[index - 1][1], plan[index][0]
        if start < previous_end:
            raise FoldPlanError(f"segment {index}: overlaps or is not after segment {index - 1} ({start} < {previous_end})")
        if start > previous_end:
            raise FoldPlanError(f"segment {index}: leaves a gap after segment {index - 1} ({previous_end} to {start})")
    bars = dataset.bars if isinstance(dataset, LoadedDataset) else None
    if isinstance(bars, tuple) and len(bars) >= 2:
        low, high = bars[0].close_time_ms + 1, bars[-1].close_time_ms + 1
        if plan[0][0] < low:
            raise FoldPlanError(f"segment 0 starts at {plan[0][0]}, before the first observable decision time {low}")
        if plan[-1][1] > high:
            raise FoldPlanError(f"segment {len(plan) - 1} ends at {plan[-1][1]}, after the last observable decision time {high}")
    return tuple(plan)


@dataclass(frozen=True)
class SegmentReport:
    index: int
    start_ms: int
    end_ms: int
    verdict: str
    reasons: Tuple[str, ...]
    simulated: bool  # False when the engine could not run this segment (invalid input or insufficient data)
    completed_trades: int
    wins: int
    realised_net_pnl: Optional[Decimal]
    max_drawdown_abs: Optional[Decimal]
    max_drawdown_fraction: Optional[Decimal]
    decisions: int
    simulated_bars: int
    weak: bool
    weak_reasons: Tuple[str, ...]
    open_position_at_end: bool
    open_position: Tuple[Tuple[str, str], ...]  # disclosure pairs, empty when flat
    unrealised_mtm_pnl: Optional[Decimal]
    open_position_entry_fee: Optional[Decimal]
    config_sha256: Optional[str]
    engine_source_sha256: Optional[str]
    result: BacktestResult


@dataclass(frozen=True)
class FoldAggregate:
    fold_version: str
    verdict: str
    reasons: Tuple[str, ...]
    segments: Tuple[SegmentReport, ...]  # always present, never summarised away
    segments_total: int
    segments_simulated: int
    segments_weak: int
    segments_with_open_position: int
    verdict_counts: Tuple[Tuple[str, int], ...]
    pooled_completed_trades: int
    pooled_realised_net_pnl: Optional[Decimal]
    reaches_100_pooled_trades: bool
    hundred_trade_note: str
    limitations: Tuple[str, ...]


def _open_disclosure(result: BacktestResult) -> Tuple[Tuple[str, str], ...]:
    pos = result.open_position
    if pos is None:
        return ()
    return (("side", pos.side), ("entry_bar_index", str(pos.entry_bar_index)), ("entry_price", str(pos.entry_price)),
            ("quantity", str(pos.quantity)), ("notional", str(pos.notional)), ("stop_level", str(pos.stop_level)),
            ("target_level", "None" if pos.target_level is None else str(pos.target_level)),
            ("mark_price", str(pos.mark_price)), ("unrealised_mtm_pnl", str(pos.unrealised_mtm_pnl)),
            ("entry_fee", str(pos.entry_fee)), ("status", "mark-to-market at the last simulated close; not closed, not a completed trade"))


def _segment(index: int, start: int, end: int, result: BacktestResult) -> SegmentReport:
    simulated = bool(result.metrics)
    metrics = dict(result.metrics)
    completed = metrics["completed_trades"] if simulated else 0
    realised = metrics["realised_net_pnl"] if simulated else None
    weak_reasons: List[str] = []
    if not simulated:
        weak_reasons.append(f"not simulated ({result.verdict}); no metrics exist")
    else:
        if completed < MIN_COMPLETED_TRADES:
            weak_reasons.append(f"{completed} completed trades, fewer than {MIN_COMPLETED_TRADES}")
        if realised <= 0:
            weak_reasons.append(f"realised net PnL {realised} is at or below 0")
    return SegmentReport(
        index=index, start_ms=start, end_ms=end, verdict=result.verdict, reasons=result.reasons, simulated=simulated,
        completed_trades=completed, wins=metrics["wins"] if simulated else 0, realised_net_pnl=realised,
        max_drawdown_abs=metrics["max_drawdown_abs"] if simulated else None,
        max_drawdown_fraction=metrics["max_drawdown_fraction"] if simulated else None,
        decisions=result.decisions, simulated_bars=result.simulated_bars, weak=bool(weak_reasons),
        weak_reasons=tuple(weak_reasons), open_position_at_end=result.open_position is not None,
        open_position=_open_disclosure(result),
        unrealised_mtm_pnl=metrics["unrealised_mtm_pnl"] if simulated else None,
        open_position_entry_fee=metrics["open_position_entry_fee"] if simulated else None,
        config_sha256=result.config_sha256, engine_source_sha256=result.engine_source_sha256, result=result)


def _pool(segments: Tuple[SegmentReport, ...], extra_reasons: List[str]) -> FoldAggregate:
    simulated = [s for s in segments if s.simulated]
    pooled_trades = sum(s.completed_trades for s in simulated)
    pooled_pnl = _C.add(_ZERO, _ZERO)
    for s in simulated:
        pooled_pnl = _C.add(pooled_pnl, s.realised_net_pnl)
    reasons = list(extra_reasons)
    for s in segments:
        if not s.simulated:
            reasons.append(f"segment {s.index} [{s.start_ms}, {s.end_ms}) is {s.verdict}: "
                           + "; ".join(s.reasons[:3]))
    if pooled_trades < MIN_COMPLETED_TRADES:
        reasons.append(f"{pooled_trades} pooled completed trades; at least {MIN_COMPLETED_TRADES} are required (G-6)")
    if reasons:
        verdict = VERDICT_NO_RESULT
    else:
        verdict = VERDICT_EXPLORATORY
        reasons.append(f"{pooled_trades} pooled chronological completed trades; PASS is unavailable in v1 and no out-of-sample claim is made")
    counts: Dict[str, int] = {VERDICT_EXPLORATORY: 0, VERDICT_NO_RESULT: 0, VERDICT_REJECTED: 0}
    for s in segments:
        counts[s.verdict] = counts.get(s.verdict, 0) + 1
    return FoldAggregate(
        fold_version=FOLD_VERSION, verdict=verdict, reasons=tuple(reasons), segments=segments,
        segments_total=len(segments), segments_simulated=len(simulated),
        segments_weak=sum(1 for s in segments if s.weak), segments_with_open_position=sum(1 for s in segments if s.open_position_at_end),
        verdict_counts=tuple(sorted(counts.items())), pooled_completed_trades=pooled_trades,
        pooled_realised_net_pnl=pooled_pnl if simulated else None,
        reaches_100_pooled_trades=pooled_trades >= OOS_EVIDENCE_TRADES, hundred_trade_note=HUNDRED_TRADE_NOTE,
        limitations=LIMITATIONS)


def run_folds(spec, dataset, base_config, boundaries) -> FoldAggregate:
    """Run the engine once per explicit segment and aggregate transparently.

    Raises FoldPlanError for invalid boundaries only. Every other problem (missing or invalid config, dataset or
    strategy, insufficient warm-up or funding) is the engine's NO RESULT / REJECTED for that segment and makes the
    pooled verdict NO RESULT. Nothing is coerced to zero.
    """
    plan = validate_fold_plan(boundaries, dataset)
    if not isinstance(base_config, RunConfig):
        return _pool((), ["base config must be a RunConfig; no segment was run"])
    segments = []
    for index, (start, end) in enumerate(plan):
        config = replace(base_config, score_start_ms=start, score_end_ms=end)
        segments.append(_segment(index, start, end, run_backtest(spec, dataset, config)))
    return _pool(tuple(segments), [])


# ---- Output -------------------------------------------------------------------------


def _text(value):
    return None if value is None else str(value)


def canonical_dict(aggregate: FoldAggregate) -> dict:
    """A JSON-able form with every Decimal as a string. Identical inputs in the same runtime give identical bytes."""
    segments = []
    for s in aggregate.segments:
        segments.append({
            "index": s.index, "start_ms": s.start_ms, "end_ms": s.end_ms, "verdict": s.verdict, "reasons": list(s.reasons),
            "simulated": s.simulated, "completed_trades": s.completed_trades, "wins": s.wins,
            "realised_net_pnl": _text(s.realised_net_pnl), "max_drawdown_abs": _text(s.max_drawdown_abs),
            "max_drawdown_fraction": _text(s.max_drawdown_fraction), "decisions": s.decisions,
            "simulated_bars": s.simulated_bars, "weak": s.weak, "weak_reasons": list(s.weak_reasons),
            "open_position_at_end": s.open_position_at_end, "open_position": [list(p) for p in s.open_position],
            "unrealised_mtm_pnl": _text(s.unrealised_mtm_pnl), "open_position_entry_fee": _text(s.open_position_entry_fee),
            "config_sha256": s.config_sha256, "engine_source_sha256": s.engine_source_sha256,
            "strategy_sha256": s.result.strategy_sha256, "manifest_sha256": s.result.manifest_sha256,
        })
    return {
        "fold_version": aggregate.fold_version, "mode": "read-only", "verdict": aggregate.verdict,
        "reasons": list(aggregate.reasons), "segments": segments, "segments_total": aggregate.segments_total,
        "segments_simulated": aggregate.segments_simulated, "segments_weak": aggregate.segments_weak,
        "segments_with_open_position": aggregate.segments_with_open_position,
        "verdict_counts": [list(p) for p in aggregate.verdict_counts],
        "pooled_completed_trades": aggregate.pooled_completed_trades,
        "pooled_realised_net_pnl": _text(aggregate.pooled_realised_net_pnl),
        "reaches_100_pooled_trades": aggregate.reaches_100_pooled_trades,
        "hundred_trade_note": aggregate.hundred_trade_note, "limitations": list(aggregate.limitations),
        "footer": REPORT_FOOTER,
    }


def canonical_json(aggregate: FoldAggregate) -> str:
    return json.dumps(canonical_dict(aggregate), sort_keys=True, separators=(",", ":"), allow_nan=False)


def render_fold_report(aggregate: FoldAggregate) -> str:
    """Plain text. The per-segment table always precedes the pooled figures, and the footer always ends it."""
    lines = [f"Fold runner {aggregate.fold_version}: chronological segments, not out-of-sample, not independent samples"]
    for s in aggregate.segments:
        lines.append(f"Segment {s.index} [{s.start_ms}, {s.end_ms}): verdict {s.verdict}; simulated {s.simulated}; "
                     f"completed trades {s.completed_trades}; realised net PnL {s.realised_net_pnl}; "
                     f"max drawdown {s.max_drawdown_abs} ({s.max_drawdown_fraction}); WEAK {s.weak}"
                     + (f" ({'; '.join(s.weak_reasons)})" if s.weak else ""))
        if s.open_position_at_end:
            lines.append(f"  Open at segment end (not a completed trade): unrealised mtm PnL {s.unrealised_mtm_pnl}; "
                         f"entry fee already paid {s.open_position_entry_fee}")
    lines += [f"Pooled verdict: {aggregate.verdict}"]
    lines += [f"Reason: {r}" for r in aggregate.reasons]
    lines += [f"Pooled completed trades: {aggregate.pooled_completed_trades}; pooled realised net PnL: {aggregate.pooled_realised_net_pnl}",
              f"Segments: {aggregate.segments_total} total, {aggregate.segments_simulated} simulated, {aggregate.segments_weak} weak, "
              f"{aggregate.segments_with_open_position} with an open position at the end",
              "Verdict counts: " + ", ".join(f"{k}={v}" for k, v in aggregate.verdict_counts),
              f"Reaches 100 pooled chronological trades: {aggregate.reaches_100_pooled_trades}. {aggregate.hundred_trade_note}"]
    lines += [f"Limitation: {x}" for x in aggregate.limitations]
    lines.append(REPORT_FOOTER)
    return "\n".join(lines)
