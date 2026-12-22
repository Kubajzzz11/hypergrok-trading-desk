"""Offline chronological segment runner for the Stage 1 engine (docs/STAGE1_DECISIONS.md section 12).

It accepts a `LoadedDataset`, a parsed `StrategySpec`, a base `RunConfig` and explicit half-open
segments `[start_ms, end_ms)`, calls `run_backtest` once per segment, and returns an in-memory
`FoldAggregate`. It changes no engine calculation and never alters its inputs, apart from the two
scoring-interval fields of the per-segment `RunConfig`. It makes no network call, reads no file and
persists nothing (the run-store format and the source identity manifests are unchanged).

These are chronological segments of one dataset. They are not independent statistical samples, and
they are not an out-of-sample or holdout evaluation. Reaching 100 pooled trades is a count
indicator only and does not show an edge. A result is evidence only: it is never a Risk PASS or
trade approval.
"""
import json
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from backtest.dataset import LoadedDataset
from backtest.engine import (
    MIN_COMPLETED_TRADES,
    OOS_EVIDENCE_TRADES,
    VERDICT_EXPLORATORY,
    VERDICT_NO_RESULT,
    VERDICT_REJECTED,
    BacktestResult,
    OpenPosition,
    RunConfig,
    run_backtest,
)
from backtest.evaluator import DECIMAL_CONTEXT, MAX_MS

FOLDS_VERSION = "stage1-chronological-segments-v1"
WEAK_MIN_TRADES = MIN_COMPLETED_TRADES  # a segment with fewer completed trades is weak
POOLED_TRADE_INDICATOR = OOS_EVIDENCE_TRADES  # count indicator only, never an out-of-sample claim

INDICATOR_WORDING = (
    "Pooled chronological trade count indicator only. These segments are not independent samples and this is not "
    "out-of-sample evidence. Reaching the count does not prove an edge."
)
BOUNDARY_NOTE = (
    "Positions do not carry across segments. A trade still open at the end of a segment is not force-closed and is not a "
    "completed trade; it is shown only as the engine's mark-to-market state at that segment's last simulated close."
)
LIMITATIONS = (
    "Segments are chronological parts of one dataset, not independent statistical samples.",
    "No out-of-sample or holdout evaluation exists. The 100-trade figure is a count indicator, not evidence of an edge.",
    "Each segment starts flat with the initial equity of the base config; equity and positions do not carry across segments.",
    "Pooled PnL is the plain sum of per-segment realised net PnL. It is not a compounded or continuous equity curve, and drawdown is not pooled.",
    "Funding cash flow is not modelled, and every engine limitation applies to each segment.",
    "A pooled verdict is at most EXPLORATORY. PASS and any profitability claim are unavailable, and this is not a Risk PASS or trade approval.",
)


class FoldError(ValueError):
    """Explicit segment boundaries are invalid. Nothing is repaired or defaulted."""


@dataclass(frozen=True)
class SegmentReport:
    index: int
    start_ms: int
    end_ms: int
    verdict: str
    reasons: Tuple[str, ...]
    has_result: bool  # False when the engine produced no simulation: a data or input failure, never zero
    completed_trades: Optional[int]
    realised_net_pnl: Optional[Decimal]
    max_drawdown_abs: Optional[Decimal]
    max_drawdown_fraction: Optional[Decimal]
    weak: bool
    weak_reasons: Tuple[str, ...]
    open_position: Optional[OpenPosition]
    unrealised_mtm_pnl: Optional[Decimal]
    boundary_note: str
    result: BacktestResult  # the complete existing engine result for this segment


@dataclass(frozen=True)
class FoldAggregate:
    folds_version: str
    verdict: str
    reasons: Tuple[str, ...]
    segments: Tuple[SegmentReport, ...]
    pooled_completed_trades: Optional[int]  # None unless every segment produced a simulation
    pooled_realised_net_pnl: Optional[Decimal]
    reaches_pooled_trade_indicator: Optional[bool]
    pooled_trade_indicator_threshold: int
    indicator_wording: str
    verdict_counts: Tuple[Tuple[str, int], ...]
    weak_segment_count: int
    segments_without_result: int
    segments_with_open_position: int
    limitations: Tuple[str, ...]


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_segments(segments, dataset=None) -> Tuple[Tuple[int, int], ...]:
    """Strictly validate explicit half-open segments. Raises FoldError; never sorts, merges or clips.

    Adjacent segments must meet exactly (end of one equals start of the next). A gap or an overlap is
    refused. When the dataset is a usable `LoadedDataset`, every segment must lie inside the engine's
    valid scoring range [first decision time, last decision time].
    """
    if isinstance(segments, (str, bytes)) or not isinstance(segments, (list, tuple)):
        raise FoldError("segments must be a list or tuple of (start_ms, end_ms) pairs")
    if not segments:
        raise FoldError("segments must not be empty")
    clean: List[Tuple[int, int]] = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, (list, tuple)) or len(seg) != 2:
            raise FoldError(f"segment {i} must be a (start_ms, end_ms) pair")
        start, end = seg
        for name, value in (("start_ms", start), ("end_ms", end)):
            if not _is_int(value) or value < 0 or value > MAX_MS:
                raise FoldError(f"segment {i} {name} must be a non-negative integer of UTC milliseconds")
        if start >= end:
            raise FoldError(f"segment {i} is empty or reversed: start_ms {start} must be less than end_ms {end}")
        clean.append((start, end))
    for i in range(1, len(clean)):
        prev_end, start = clean[i - 1][1], clean[i][0]
        if start < prev_end:
            raise FoldError(f"segment {i} starts at {start}, before segment {i - 1} ends at {prev_end}: unsorted or overlapping")
        if start > prev_end:
            raise FoldError(f"segment {i} starts at {start}, after segment {i - 1} ends at {prev_end}: a gap is not allowed")
    try:
        bars = dataset.bars if isinstance(dataset, LoadedDataset) else None
        low, high = bars[0].close_time_ms + 1, bars[-1].close_time_ms + 1  # the engine's first and last decision times
        decisions = [b.close_time_ms + 1 for b in bars[:-1]]  # the last bar is never a decision: nothing follows it
        usable = isinstance(bars, tuple) and len(bars) >= 2
    except (AttributeError, IndexError, TypeError):
        usable = False  # an unusable dataset is refused by the engine per segment (REJECTED), never repaired here
    if usable:
        if clean[0][0] < low or clean[-1][1] > high:
            raise FoldError(f"segments span [{clean[0][0]}, {clean[-1][1]}) but the dataset's valid scoring range is [{low}, {high}]")
        for i, (start, end) in enumerate(clean):
            if not any(start <= t < end for t in decisions):
                raise FoldError(f"segment {i} [{start}, {end}) contains no decision time")
    return tuple(clean)


def _segment_report(index: int, start: int, end: int, result: BacktestResult) -> SegmentReport:
    has_result = bool(result.metrics)
    weak_reasons: List[str] = []
    trades = pnl = dd_abs = dd_frac = mtm = None
    if has_result:
        trades = result.metric("completed_trades")
        pnl = result.metric("realised_net_pnl")
        dd_abs = result.metric("max_drawdown_abs")
        dd_frac = result.metric("max_drawdown_fraction")
        mtm = result.metric("unrealised_mtm_pnl") if result.open_position is not None else None
        if trades < WEAK_MIN_TRADES:
            weak_reasons.append(f"{trades} completed trades is below {WEAK_MIN_TRADES}")
        if pnl <= 0:
            weak_reasons.append(f"realised net PnL {pnl} is not above 0")
    else:
        weak_reasons.append("no result: the engine did not simulate this segment")
    return SegmentReport(
        index=index, start_ms=start, end_ms=end, verdict=result.verdict, reasons=result.reasons, has_result=has_result,
        completed_trades=trades, realised_net_pnl=pnl, max_drawdown_abs=dd_abs, max_drawdown_fraction=dd_frac,
        weak=bool(weak_reasons), weak_reasons=tuple(weak_reasons), open_position=result.open_position,
        unrealised_mtm_pnl=mtm, boundary_note=BOUNDARY_NOTE, result=result)


def run_chronological_segments(spec, dataset, config, segments) -> FoldAggregate:
    """Run each explicit segment independently through `run_backtest` and aggregate transparently.

    Raises FoldError for invalid boundaries. Every data or input problem stays a per-segment engine
    verdict and makes the pooled verdict NO RESULT; nothing is coerced to zero.
    """
    bounds = validate_segments(segments, dataset)
    if not isinstance(config, RunConfig):
        raise FoldError("config must be a RunConfig")
    reports = []
    for i, (start, end) in enumerate(bounds):
        result = run_backtest(spec, dataset, replace(config, score_start_ms=start, score_end_ms=end))
        reports.append(_segment_report(i, start, end, result))

    counts: Dict[str, int] = {VERDICT_EXPLORATORY: 0, VERDICT_NO_RESULT: 0, VERDICT_REJECTED: 0}
    for r in reports:
        counts[r.verdict] = counts.get(r.verdict, 0) + 1
    missing = [r for r in reports if not r.has_result]
    weak = sum(1 for r in reports if r.weak)
    pooled_trades = pooled_pnl = reaches = None
    reasons: List[str] = []
    if missing:
        verdict = VERDICT_NO_RESULT
        reasons.append("segments without a simulated result (data or input problem): "
                       + ", ".join(f"{r.index} ({r.verdict})" for r in missing) + "; pooled figures are not computed and nothing is treated as zero")
    else:
        pooled_trades = sum(r.completed_trades for r in reports)
        pooled_pnl = Decimal(0)
        for r in reports:
            pooled_pnl = DECIMAL_CONTEXT.add(pooled_pnl, r.realised_net_pnl)  # the engine's own 50-digit arithmetic
        reaches = pooled_trades >= POOLED_TRADE_INDICATOR
        if pooled_trades < MIN_COMPLETED_TRADES:
            verdict = VERDICT_NO_RESULT
            reasons.append(f"{pooled_trades} pooled completed trades; at least {MIN_COMPLETED_TRADES} are required")
        else:
            verdict = VERDICT_EXPLORATORY
            reasons.append(f"{pooled_trades} pooled completed trades; PASS is unavailable and no out-of-sample split was evaluated")
    if weak:
        reasons.append(f"{weak} of {len(reports)} segments are weak (fewer than {WEAK_MIN_TRADES} completed trades, or realised net PnL not above 0); "
                       "pooled figures do not offset them")
    return FoldAggregate(
        folds_version=FOLDS_VERSION, verdict=verdict, reasons=tuple(reasons), segments=tuple(reports),
        pooled_completed_trades=pooled_trades, pooled_realised_net_pnl=pooled_pnl, reaches_pooled_trade_indicator=reaches,
        pooled_trade_indicator_threshold=POOLED_TRADE_INDICATOR, indicator_wording=INDICATOR_WORDING,
        verdict_counts=tuple(sorted(counts.items())), weak_segment_count=weak, segments_without_result=len(missing),
        segments_with_open_position=sum(1 for r in reports if r.open_position is not None), limitations=LIMITATIONS)


def _plain(value):
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if isinstance(value, OpenPosition):
        return {name: _plain(item) for name, item in asdict(value).items()}
    return value


def canonical_json(aggregate: FoldAggregate) -> str:
    """Deterministic canonical JSON of the aggregate (sorted keys, compact, ASCII, Decimals exact).

    Each segment carries its engine summary (metrics, counters) and identity hashes. Trades and equity
    curves stay on the in-memory `SegmentReport.result`.
    """
    segments = []
    for r in aggregate.segments:
        res = r.result
        segments.append({
            "index": r.index, "start_ms": r.start_ms, "end_ms": r.end_ms, "interval": "[start_ms, end_ms)",
            "verdict": r.verdict, "reasons": list(r.reasons), "has_result": r.has_result,
            "completed_trades": r.completed_trades, "realised_net_pnl": _plain(r.realised_net_pnl),
            "max_drawdown_abs": _plain(r.max_drawdown_abs), "max_drawdown_fraction": _plain(r.max_drawdown_fraction),
            "weak": r.weak, "weak_reasons": list(r.weak_reasons), "open_position": _plain(r.open_position),
            "unrealised_mtm_pnl": _plain(r.unrealised_mtm_pnl), "boundary_note": r.boundary_note,
            "engine_metrics": [[k, _plain(v)] for k, v in res.metrics], "engine_counters": [list(p) for p in res.counters],
            "config_sha256": res.config_sha256, "strategy_sha256": res.strategy_sha256, "manifest_sha256": res.manifest_sha256,
            "engine_version": res.engine_version, "engine_source_sha256": res.engine_source_sha256,
        })
    body = {
        "folds_version": aggregate.folds_version, "verdict": aggregate.verdict, "reasons": list(aggregate.reasons),
        "pooled_completed_trades": aggregate.pooled_completed_trades,
        "pooled_realised_net_pnl": _plain(aggregate.pooled_realised_net_pnl),
        "reaches_pooled_trade_indicator": aggregate.reaches_pooled_trade_indicator,
        "pooled_trade_indicator_threshold": aggregate.pooled_trade_indicator_threshold,
        "indicator_wording": aggregate.indicator_wording, "verdict_counts": [list(p) for p in aggregate.verdict_counts],
        "weak_segment_count": aggregate.weak_segment_count, "segments_without_result": aggregate.segments_without_result,
        "segments_with_open_position": aggregate.segments_with_open_position, "segments": segments,
        "limitations": list(aggregate.limitations),
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def render_fold_report(aggregate: FoldAggregate) -> str:
    """Plain text. The per-segment breakdown is always printed next to the pooled figures."""
    lines = [f"Pooled verdict: {aggregate.verdict}"]
    lines += [f"Reason: {r}" for r in aggregate.reasons]
    lines += [f"Pooled completed trades: {aggregate.pooled_completed_trades if aggregate.pooled_completed_trades is not None else 'not computed'}",
              f"Pooled realised net PnL (plain sum): {aggregate.pooled_realised_net_pnl if aggregate.pooled_realised_net_pnl is not None else 'not computed'}",
              f"Pooled trade count reaches {aggregate.pooled_trade_indicator_threshold}: {aggregate.reaches_pooled_trade_indicator}. {aggregate.indicator_wording}",
              "Verdict counts: " + ", ".join(f"{k}={v}" for k, v in aggregate.verdict_counts),
              f"Weak segments: {aggregate.weak_segment_count} of {len(aggregate.segments)}",
              f"Segments with an unfinished position: {aggregate.segments_with_open_position}"]
    for r in aggregate.segments:
        lines.append(f"Segment {r.index} [{r.start_ms}, {r.end_ms}): {r.verdict}; completed trades {r.completed_trades}; "
                     f"realised net PnL {r.realised_net_pnl}; max drawdown {r.max_drawdown_abs} ({r.max_drawdown_fraction}); "
                     f"weak {r.weak}" + (f" ({'; '.join(r.weak_reasons)})" if r.weak else ""))
        if r.open_position is not None:
            p = r.open_position
            lines.append(f"  Unfinished {p.side} position, not a completed trade: mark {p.mark_price}, unrealised mark-to-market PnL {p.unrealised_mtm_pnl} "
                         "(gross of exit fee and slippage)")
        lines.append(f"  {r.boundary_note}")
    lines += [f"Limitation: {x}" for x in aggregate.limitations]
    return "\n".join(lines)
