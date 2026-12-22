"""Deterministic offline backtest execution engine for the Stage 1 DSL v1.

Contract: docs/STAGE1_DECISIONS.md section 11 (and G-3, G-6, G-7, sections 3, 3.1, 6). It joins a
`StrategySpec` (backtest.dsl), the pure evaluator (backtest.evaluator) and a `LoadedDataset`
(backtest.dataset) with an explicit `RunConfig`, and returns one immutable `BacktestResult`.

Offline by construction: no network, exchange SDK, child process, credential or environment read,
and no eval or dynamic import. Its only file access is reading the explicitly listed source files under scripts/ (ENGINE_SOURCE_PATHS and
the storage module) to record their hash. It places no order, and a result is evidence only: it is not a Risk PASS or trade
approval. All run state is local to one call. Inputs are frozen and never mutated.

Nothing is invented: a missing or invalid required input gives NO RESULT / INSUFFICIENT DATA, and
no price, fee, slippage, funding or fill is defaulted or fabricated. Funding cash flow is not
modelled. Candles cannot show intrabar order, so a bar that touches both a stop and a target is
resolved to the stop and counted.
"""
import hashlib
import json
import re
import sys
from bisect import bisect_left
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from backtest.dataset import LoadedDataset, Provenance, core as _core
from backtest.dsl import ExitRule, Node, StrategySpec
from backtest.evaluator import (
    DECIMAL_CONTEXT as _C,
    MAX_MS,
    Bar,
    EvalContext,
    EvalError,
    FundingRecord,
    StateObs,
    evaluate,
    evaluate_value,
)

ENGINE_VERSION = "stage1-source-identity-v2"
MIN_COMPLETED_TRADES = 30  # G-6 exploratory threshold
OOS_EVIDENCE_TRADES = 100  # G-6 stronger-evidence threshold; not evaluable without folds

# ---- Source identity (docs/STAGE1_DECISIONS.md 11.9, 11.11) ----------------------------------------
# Paths are canonical POSIX paths relative to the `scripts/` directory. Three separate identities, each
# hashed over its own explicit manifest. Source identity is not replayability: a hash is not a snapshot.
#   engine  : every local module that can change a computed result (import closure of this module,
#             excluding the storage module)
#   loader  : the subset that loads, validates and normalises a dataset bundle
#   storage : the run store, which defines persisted evidence but changes no computed number
# tests (test_backtest_engine.SourceIdentityTest) check the engine manifest against the real import closure.
LEGACY_SOURCE_FILES = ("engine.py", "evaluator.py", "dsl.py", "dataset.py")  # format_version 1 records. Never edit.
ENGINE_SCHEME = "hypergrok.engine-source.v2"
LOADER_SCHEME = "hypergrok.dataset-loader.v1"
STORAGE_SCHEME = "hypergrok.storage-source.v1"
ENGINE_SOURCE_PATHS = ("backtest/__init__.py", "backtest/dataset.py", "backtest/dsl.py", "backtest/engine.py",
                       "backtest/evaluator.py", "dataset_core.py")
LOADER_SOURCE_PATHS = ("backtest/dataset.py", "dataset_core.py")
STORAGE_SOURCE_PATHS = ("backtest/runstore.py",)
_PATH_RE = re.compile(r"^(?:[a-z0-9_]+/)*[a-z0-9_]+\.py$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

VERDICT_NO_RESULT = "NO RESULT / INSUFFICIENT DATA"
VERDICT_EXPLORATORY = "EXPLORATORY"
VERDICT_REJECTED = "REJECTED"

REPORT_FOOTER = ("A backtest describes this data under these assumptions. It does not show future "
                 "profitability, and it is not a Risk PASS or trade approval.")

LIMITATIONS = (
    "Funding cash flow not modelled; funding_rate is a signal input only (docs/STAGE1_DECISIONS.md 3.1).",
    "Fee schedule and slippage are the explicit inputs given; neither is verified against any exchange.",
    "OHLC ambiguity: when one bar touches both stop and target the stop is assumed first. Stop and target fills have no known time inside their bar.",
    "Candles do not reconstruct spreads, liquidity, queue position, partial fills or latency. Fills are not claimed to be realistic.",
    "No exchange liquidation, margin or leverage is modelled. Entries that cannot be funded from realised equity are rejected.",
    "No lot-size or tick rounding. Decimal arithmetic uses the evaluator's 50-digit context.",
    "Max drawdown is sampled at simulated bar closes on marked equity; intrabar drawdown is not seen.",
    "A position open at the end of the scoring interval is marked at the last simulated close, not closed, and is excluded from completed-trade statistics.",
    "The whole scoring interval is a single fold. No holdout or out-of-sample split exists, so the 100-trade threshold is not evaluated and the highest verdict is EXPLORATORY.",
    "Hashes show internal consistency only. G-7 is not fully satisfied: results are not durably stored and no git commit is recorded (follow-up requirement).",
    "A backtest describes this data under these assumptions. It does not show future profitability.",
)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TEN_THOUSAND = Decimal(10000)
_HUNDRED = Decimal(100)
_HOUR_MS = 3_600_000


# ---- Inputs -------------------------------------------------------------------------


@dataclass(frozen=True)
class RunConfig:
    """Explicit run inputs. Every field is required; there are no defaults."""

    initial_equity: Decimal
    taker_fee_bps: Decimal
    slippage_bps: Decimal
    score_start_ms: int
    score_end_ms: int


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _config_problems(config) -> List[str]:
    if not isinstance(config, RunConfig):
        return ["config must be a RunConfig"]
    problems = []
    decimals = (("initial_equity", config.initial_equity, None), ("taker_fee_bps", config.taker_fee_bps, _ZERO),
                ("slippage_bps", config.slippage_bps, _ZERO))
    for name, value, low in decimals:
        if not isinstance(value, Decimal) or not value.is_finite():
            problems.append(f"{name} must be a finite Decimal")
        elif name == "initial_equity" and value <= 0:
            problems.append("initial_equity must be greater than 0")
        elif name == "taker_fee_bps" and value < 0:
            # No upper bound: an entry whose notional plus fee exceeds equity is rejected by the funding check.
            problems.append("taker_fee_bps must be at least 0")
        elif name == "slippage_bps" and not (0 <= value < _TEN_THOUSAND):
            # Narrow mathematical bound: a sell fill is reference * (1 - s), which is zero or negative at 10000 bps or more.
            problems.append("slippage_bps must be at least 0 and below 10000 (a sell fill at or above 100% slippage would be zero or negative)")
    for name, value in (("score_start_ms", config.score_start_ms), ("score_end_ms", config.score_end_ms)):
        if not _is_int(value) or value < 0 or value > MAX_MS:
            problems.append(f"{name} must be a non-negative integer of UTC milliseconds")
    if not problems and config.score_start_ms >= config.score_end_ms:
        problems.append("score_start_ms must be less than score_end_ms")
    return problems


# ---- Outputs ------------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    """One completed trade. Times: the entry open time, and the exit bar (not a known intrabar time)."""

    side: str  # long | short
    decision_index: int
    entry_bar_index: int
    entry_open_time_ms: int
    entry_reference: Decimal  # the bar open
    entry_price: Decimal  # after adverse slippage
    quantity: Decimal
    notional: Decimal  # quantity * entry_price
    stop_level: Decimal
    target_level: Optional[Decimal]
    exit_bar_index: int
    exit_bar_close_time_ms: int
    exit_reason: str  # signal | stop | target
    exit_reference: Decimal
    exit_price: Decimal
    entry_fee: Decimal
    exit_fee: Decimal
    slippage_cost: Decimal
    gross_pnl: Decimal
    net_pnl: Decimal
    bars_held: int
    stop_gap: bool
    same_bar_stop_and_target: bool


@dataclass(frozen=True)
class OpenPosition:
    side: str
    entry_bar_index: int
    entry_price: Decimal
    quantity: Decimal
    notional: Decimal
    stop_level: Decimal
    target_level: Optional[Decimal]
    mark_price: Decimal  # close of the last simulated bar
    unrealised_mtm_pnl: Decimal  # gross of exit fee and slippage
    entry_fee: Decimal


@dataclass(frozen=True)
class BacktestResult:
    verdict: str
    reasons: Tuple[str, ...]
    engine_version: str
    # Identity and evidence (G-7)
    config: Tuple[Tuple[str, str], ...]
    config_sha256: Optional[str]
    strategy_name: Optional[str]
    strategy_content: Optional[str]
    strategy_sha256: Optional[str]
    manifest_sha256: Optional[str]
    dataset_files: Tuple[Tuple[str, str], ...]
    engine_source_files: Tuple[Tuple[str, str], ...]
    engine_source_sha256: Optional[str]
    runtime: Tuple[Tuple[str, str], ...]
    # Run facts (None / empty when the run was not simulated)
    decisions: int
    simulated_bars: int
    trades: Tuple[Trade, ...]
    open_position: Optional[OpenPosition]
    metrics: Tuple[Tuple[str, object], ...]
    counters: Tuple[Tuple[str, int], ...]
    equity_curve: Tuple[Tuple[int, Decimal], ...]  # (bar close time ms, marked equity)
    limitations: Tuple[str, ...]
    g7_status: str

    def metric(self, name: str):
        return dict(self.metrics)[name]

    def counter(self, name: str) -> int:
        return dict(self.counters)[name]


G7_STATUS = "run evidence returned in memory only; durable run-directory storage and the engine git commit are a follow-up requirement"


# ---- Identity -----------------------------------------------------------------------


def _canonical(value):
    """A deterministic, JSON-able form of the strategy tree. Node.path is excluded."""
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items() if not ("op" in value and k == "path")}
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, (tuple, list)):
        return [_canonical(v) for v in value]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    raise TypeError(f"cannot canonicalise {type(value).__name__}")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_source_entries(entries) -> Tuple[Tuple[str, str], ...]:
    """Validate manifest entries and return them as a tuple. Raises ValueError, never normalises.

    Each entry is (canonical path, 64 lowercase hex SHA-256). Paths are sorted by byte order and unique:
    a missing, duplicate, unsorted, absolute, backslashed, dotted, non-ASCII or upper-case path is refused.
    """
    out = []
    for entry in entries:
        if not (isinstance(entry, (tuple, list)) and len(entry) == 2 and all(isinstance(x, str) for x in entry)):
            raise ValueError("source entry must be a (path, sha256) pair of strings")
        path, digest = entry
        if not _PATH_RE.match(path) or not path.isascii():
            raise ValueError(f"source path is not canonical: {path!r}")
        if not _HEX64_RE.match(digest):
            raise ValueError(f"source hash is not 64 lowercase hex digits: {path}")
        out.append((path, digest))
    paths = [p for p, _ in out]
    if len(set(paths)) != len(paths):
        raise ValueError("duplicate source path")
    if paths != sorted(paths):
        raise ValueError("source paths must be sorted")
    return tuple(out)


def source_manifest_digest(scheme: str, entries) -> str:
    """SHA-256 of a domain-separated, length-prefixed manifest. The scheme tag is part of the preimage and the
    manifest never contains its own digest."""
    parts = [scheme + "\n"] + [f"{len(p)}:{p} {h}\n" for p, h in check_source_entries(entries)]
    return _sha256("".join(parts))


def legacy_source_digest(entries) -> str:
    """The format_version 1 formula, kept exactly: no domain tag, entries in the stored order."""
    return _sha256("".join(f"{n}\0{h}\n" for n, h in entries))


def read_source_entries(paths) -> Tuple[Tuple[str, str], ...]:
    """Hash the exact bytes of each listed file under scripts/. Raises OSError (fail closed) when a path is
    missing, unreadable, not a regular file, or is or reaches its bytes through a symlink. Only the explicit
    list is read, never a scan. Messages name the manifest path only, never an absolute local path.

    Order: reject a symlink or non-regular file BEFORE reading, so a FIFO or device is never opened (a read
    would block). The check and the read are separate calls, so a file swapped in between is a TOCTOU gap that
    this does not close; the hash is bookkeeping about the files seen, not proof of what was imported.
    """
    root = Path(__file__).resolve().parent.parent
    entries = []
    for rel in sorted(paths):
        if not isinstance(rel, str) or not _PATH_RE.match(rel) or not rel.isascii():
            raise OSError("source path is not canonical")
        target = root / rel
        if target.is_symlink() or target.resolve() != target:
            raise OSError(f"{rel}: is a symlink or reaches its bytes through one")
        if not target.is_file():
            raise OSError(f"{rel}: not a regular file")
        try:
            data = target.read_bytes()
        except OSError:
            raise OSError(f"{rel}: unreadable") from None
        entries.append((rel, hashlib.sha256(data).hexdigest()))
    return check_source_entries(entries)


def _engine_sources() -> Tuple[Tuple[Tuple[str, str], ...], str]:
    entries = read_source_entries(ENGINE_SOURCE_PATHS)
    return entries, source_manifest_digest(ENGINE_SCHEME, entries)


def loader_sources(engine_entries) -> Tuple[Tuple[Tuple[str, str], ...], str]:
    """The dataset-loader component: the engine entries whose path is in LOADER_SOURCE_PATHS."""
    entries = tuple(e for e in engine_entries if e[0] in LOADER_SOURCE_PATHS)
    return entries, source_manifest_digest(LOADER_SCHEME, entries)


def storage_sources() -> Tuple[Tuple[Tuple[str, str], ...], str]:
    """The storage identity (backtest/runstore.py), kept apart from the computation identity."""
    entries = read_source_entries(STORAGE_SOURCE_PATHS)
    return entries, source_manifest_digest(STORAGE_SCHEME, entries)


def _runtime() -> Tuple[Tuple[str, str], ...]:
    return (("python_version", sys.version.split()[0]), ("python_implementation", sys.implementation.name),
            ("decimal_precision", str(_C.prec)), ("decimal_rounding", str(_C.rounding)))


# ---- Strategy inspection ------------------------------------------------------------


def _funding_needs(spec: StrategySpec) -> Tuple[Optional[int], Optional[int]]:
    """(largest funding_rate offset, largest offset read under a cross) reachable from a root.

    The evaluator also evaluates both operands of cross_above / cross_below at the previous
    decision, so an offset read under a cross needs its records at the previous decision too.
    """
    defs: Dict[str, Node] = dict(spec.definitions)
    seen = set()
    best: List[Optional[int]] = [None, None]

    def walk(node: Node, under_cross: bool) -> None:
        key = (id(node), under_cross)
        if key in seen:
            return
        seen.add(key)
        if node.op == "funding_rate":
            offset = dict(node.params)["offset"]
            best[0] = offset if best[0] is None else max(best[0], offset)
            if under_cross:
                best[1] = offset if best[1] is None else max(best[1], offset)
        if node.op == "ref":
            walk(defs[dict(node.params)["name"]], under_cross)
        crossing = under_cross or node.op in ("cross_above", "cross_below")
        for child in node.operands:
            walk(child, crossing)

    for root in (spec.entry_long, spec.entry_short, spec.exit):
        if root is not None:
            walk(root, False)
    return best[0], best[1]


def _dataset_problems(dataset) -> List[str]:
    if not isinstance(dataset, LoadedDataset) or not isinstance(dataset.provenance, Provenance):
        return ["dataset must be a LoadedDataset from the verified loader"]
    bars, funding, prov = dataset.bars, dataset.funding, dataset.provenance
    if not isinstance(bars, tuple) or len(bars) < 2:
        return ["dataset needs at least two bars"]
    if not isinstance(funding, tuple):
        return ["dataset funding must be a tuple"]
    problems = []
    try:
        EvalContext(bars=bars, funding=funding, index=0, decision_time_ms=bars[0].close_time_ms + 1)
    except EvalError as exc:
        return [f"dataset observations are invalid: {exc}"]
    for i, bar in enumerate(bars):
        if None in (bar.open, bar.high, bar.low, bar.close):
            problems.append(f"bars[{i}] lacks an open, high, low or close")
        elif not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            problems.append(f"bars[{i}] OHLC prices are not positive and consistent")
        if len(problems) >= 5:
            break
    if prov.status != "complete":
        problems.append("dataset provenance status is not complete")
    # Funding present although provenance says it was not requested is contradictory. Funding requested
    # but empty is a missing observation, not an inconsistent object: it is NO RESULT when the strategy
    # reads funding_rate (funding_schedule_problem) and irrelevant when it does not.
    # The funding metadata types must be the loader's own: a truthy string or int is not a bool, a bool
    # is not a count (True == 1 in Python), and an absent series has None counts. Malformed metadata is
    # an inconsistent dataset (REJECTED), whatever the strategy reads; wrong but well-typed counts stay
    # NO RESULT in funding_schedule_problem.
    requested, counts = prov.funding_requested, (prov.funding_expected, prov.funding_observed)
    if type(requested) is not bool:
        problems.append("provenance funding_requested must be a bool")
    elif requested:
        if not all(_is_int(c) and c >= 0 for c in counts):
            problems.append("provenance funding_expected and funding_observed must be non-negative integers when funding was requested")
    else:
        if counts != (None, None):
            problems.append("provenance funding_expected and funding_observed must be None when funding was not requested")
        if funding:
            problems.append("dataset holds funding records although its provenance says funding was not requested")
    problems += _timeline_problems(bars, prov)
    return problems


def _timeline_problems(bars, prov) -> List[str]:
    """The bars must be exactly the candle timeline the provenance declares (interval, range, counts).

    Interval semantics follow the verified loader (dataset.py `_load_bars`): `start_ms` and `end_ms`
    are aligned candle boundaries with `end_ms` exclusive, there are `(end - start) / step` candles,
    and bar `i` closes at `start + (i + 1) * step - 1`.
    """
    interval, start, end = prov.interval, prov.start_ms, prov.end_ms
    step = _core.INTERVALS.get(interval) if isinstance(interval, str) else None
    if step is None:
        return ["provenance interval is not a supported candle interval"]
    if not (_is_int(start) and _is_int(end)) or start < 0 or end <= start or start % step or end % step:
        return ["provenance start_ms and end_ms are not increasing candle boundaries of the declared interval"]
    expected = (end - start) // step
    if not (_is_int(prov.candles_expected) and _is_int(prov.candles_observed)
            and prov.candles_expected == expected == prov.candles_observed == len(bars)):
        return [f"candle counts disagree: the declared range needs {expected}, provenance says expected "
                f"{prov.candles_expected} and observed {prov.candles_observed}, the dataset holds {len(bars)}"]
    for index, bar in enumerate(bars):
        if bar.close_time_ms != start + (index + 1) * step - 1:
            return [f"bars[{index}] closes at {bar.close_time_ms}, not the declared slot close {start + (index + 1) * step - 1}; "
                    "a bar is shifted, missing, duplicated or outside the declared range"]
    return []


# ---- Simulation ---------------------------------------------------------------------


def _mul(*values) -> Decimal:
    result = values[0]
    for v in values[1:]:
        result = _C.multiply(result, v)
    return result


def _div(a: Decimal, b: Decimal) -> Decimal:
    return _C.divide(a, b)


def _add(*values) -> Decimal:
    result = values[0]
    for v in values[1:]:
        result = _C.add(result, v)
    return result


def _sub(a: Decimal, b: Decimal) -> Decimal:
    return _C.subtract(a, b)


def _sum(values) -> Decimal:
    return _add(_ZERO, *values)


class _Position:
    __slots__ = ("side", "decision_index", "entry_bar", "entry_open_time", "entry_ref", "entry_price", "qty",
                 "notional", "stop", "target", "entry_fee", "bars")

    def __init__(self, side, decision_index, entry_bar, entry_open_time, entry_ref, entry_price, qty, notional,
                 stop, target, entry_fee):
        self.side, self.decision_index, self.entry_bar, self.entry_open_time = side, decision_index, entry_bar, entry_open_time
        self.entry_ref, self.entry_price, self.qty, self.notional = entry_ref, entry_price, qty, notional
        self.stop, self.target, self.entry_fee = stop, target, entry_fee
        self.bars = 0


class _Pending:
    __slots__ = ("kind", "side", "decision_index", "equity", "stop_atr", "target_atr")

    def __init__(self, kind, side, decision_index, equity=None, stop_atr=None, target_atr=None):
        self.kind, self.side, self.decision_index = kind, side, decision_index
        self.equity, self.stop_atr, self.target_atr = equity, stop_atr, target_atr


class _Sim:
    def __init__(self, spec: StrategySpec, dataset: LoadedDataset, config: RunConfig):
        self.spec, self.config = spec, config
        self.bars: Tuple[Bar, ...] = dataset.bars
        self.funding: Tuple[FundingRecord, ...] = tuple(sorted(dataset.funding, key=lambda r: r.time_ms))
        self.provenance = dataset.provenance
        self.times = tuple(r.time_ms for r in self.funding)
        self.fee = _div(config.taker_fee_bps, _TEN_THOUSAND)
        self.slip = _div(config.slippage_bps, _TEN_THOUSAND)
        self.max_funding_offset, self.max_cross_funding_offset = _funding_needs(spec)
        self.cash = config.initial_equity
        self.pos: Optional[_Position] = None
        self.pending: Optional[_Pending] = None
        self.trades: List[Trade] = []
        self.curve: List[Tuple[int, Decimal]] = []
        self.counters: Dict[str, int] = {name: 0 for name in (
            "decisions", "simulated_bars", "entry_conflicts", "entry_signals_ignored_in_position",
            "exit_signals_while_flat", "entries_rejected", "entries_filled", "exits_signal", "exits_stop",
            "exits_target", "stop_gap_fills", "same_bar_stop_and_target", "null_root_evaluations", "null_evaluations")}
        self.rejections: List[str] = []
        self.states: List[StateObs] = []
        self.flat = StateObs(False, 0)
        self.last_bar = 0

    # -- pricing helpers
    def buy(self, ref: Decimal) -> Decimal:
        return _mul(ref, _add(_ONE, self.slip))

    def sell(self, ref: Decimal) -> Decimal:
        return _mul(ref, _sub(_ONE, self.slip))

    def decision_time(self, i: int) -> int:
        return self.bars[i].close_time_ms + 1

    def funding_schedule_problem(self) -> Optional[str]:
        """Fail closed unless funding is the complete hourly sequence for [start_ms, end_ms).

        Checked independently of the loader, only when the strategy reads funding_rate, because the
        engine accepts a caller-supplied LoadedDataset. Any gap or misalignment gives NO RESULT, so a
        missing observation is never evaluated as a false rule or a silent null.
        """
        prov, funding = self.provenance, self.funding
        if not prov.funding_requested:
            return "the strategy reads funding_rate but the dataset did not request funding (no zero-fill)"
        start, end = prov.start_ms, prov.end_ms
        if not (_is_int(start) and _is_int(end)) or end <= start or (end - start) % _HOUR_MS:
            return "dataset coverage [start_ms, end_ms) is not a whole number of UTC hours; funding completeness cannot be verified"
        expected = (end - start) // _HOUR_MS
        if not (prov.funding_expected == expected == prov.funding_observed == len(funding)):
            return (f"funding counts disagree: coverage needs {expected} hourly records, provenance says expected "
                    f"{prov.funding_expected} and observed {prov.funding_observed}, the dataset holds {len(funding)} (no zero-fill)")
        for index, record in enumerate(funding):
            if record.time_ms // _HOUR_MS * _HOUR_MS != start + index * _HOUR_MS:
                return f"funding record {index} is not in UTC hour {index} of the dataset coverage; an hour is missing, doubled or misaligned (no zero-fill)"
            if record.rate is None:
                return f"funding record {index} has no rate (no zero-fill)"
        return None

    def window(self) -> Tuple[int, int]:
        """First and last decision bar indices inside [start, end), or raise ValueError with reasons."""
        c, bars = self.config, self.bars
        n = len(bars)
        d0, dlast = self.decision_time(0), self.decision_time(n - 1)
        reasons = []
        if c.score_start_ms < d0:
            reasons.append("score_start_ms is before the first observable decision time of the dataset")
        if c.score_end_ms > dlast:
            reasons.append("score_end_ms is after the last observable decision time of the dataset")
        if reasons:
            raise ValueError("; ".join(reasons))
        decisions = [i for i in range(n - 1) if c.score_start_ms <= self.decision_time(i) < c.score_end_ms]
        if not decisions:
            raise ValueError("the scoring interval contains no decision")
        first, last = decisions[0], decisions[-1]
        if first < self.spec.bar_lookback:
            raise ValueError(f"the first decision is bar {first}; the strategy needs {self.spec.bar_lookback} earlier bars (warm-up). Start the scoring interval later")
        if self.max_funding_offset is not None:
            problem = self.funding_schedule_problem()
            if problem:
                raise ValueError(problem)
            needed = self.max_funding_offset + 1
            available = bisect_left(self.times, self.decision_time(first))
            if available < needed:
                raise ValueError(f"the strategy reads funding_rate at offset {self.max_funding_offset} but only {available} funding records precede the first decision (need {needed}, no zero-fill)")
        if self.max_cross_funding_offset is not None:
            needed = self.max_cross_funding_offset + 1
            # With no earlier bar there is no previous decision at all: nothing is available (never index -1).
            available = bisect_left(self.times, self.decision_time(first - 1)) if first > 0 else 0
            if available < needed:
                raise ValueError(f"the strategy compares funding_rate at offset {self.max_cross_funding_offset} in a cross, which also reads the previous decision, but only {available} funding records precede it (need {needed}, no zero-fill)")
        return first, last

    # -- evaluator access
    def context(self, i: int) -> EvalContext:
        start = max(0, i - self.spec.bar_lookback - 1)
        bars = self.bars[start:i + 1]
        funding: Tuple[FundingRecord, ...] = ()
        if self.max_funding_offset is not None:
            hi = bisect_left(self.times, self.decision_time(i))
            lo = max(0, bisect_left(self.times, self.decision_time(start)) - 1 - self.max_funding_offset)
            funding = self.funding[lo:hi]
        return EvalContext(bars=bars, funding=funding, index=i - start, decision_time_ms=self.decision_time(i),
                           states=tuple(self.states[start:i + 1]))

    def atr(self, rule: Optional[ExitRule], ctx: EvalContext) -> Optional[Decimal]:
        if rule is None or rule.kind != "atr_multiple":
            return None
        value = evaluate_value(self.spec, Node("atr", params=(("window", rule.window),)), ctx)
        return value if isinstance(value, Decimal) else None

    # -- order handling
    def reject(self, pending: _Pending, reason: str) -> None:
        self.counters["entries_rejected"] += 1
        self.rejections.append(f"decision bar {pending.decision_index}: {reason}")

    def distance(self, rule: ExitRule, fill: Decimal, atr: Optional[Decimal]) -> Optional[Decimal]:
        if rule.kind == "percent":
            return _div(_mul(fill, rule.value), _HUNDRED)
        return None if atr is None else _mul(rule.value, atr)

    def open_position(self, k: int, pending: _Pending) -> None:
        bar, spec, long = self.bars[k], self.spec, pending.side == "long"
        ref = bar.open
        fill = self.buy(ref) if long else self.sell(ref)
        stop_dist = self.distance(spec.stop, fill, pending.stop_atr)
        if stop_dist is None or stop_dist <= 0:
            return self.reject(pending, "stop distance is unavailable or not positive")
        stop = _sub(fill, stop_dist) if long else _add(fill, stop_dist)
        if stop <= 0:
            return self.reject(pending, "stop level is not positive")
        target = None
        if spec.take_profit is not None:
            target_dist = self.distance(spec.take_profit, fill, pending.target_atr)
            if target_dist is None or target_dist <= 0:
                return self.reject(pending, "take-profit distance is unavailable or not positive")
            target = _add(fill, target_dist) if long else _sub(fill, target_dist)
            if target <= 0:
                return self.reject(pending, "take-profit level is not positive")
        sizing, equity = spec.sizing, pending.equity
        if sizing.mode == "fixed_notional":
            notional = sizing.value
        elif sizing.mode == "fixed_fraction_equity":
            notional = _mul(equity, sizing.value)
        else:
            notional = _div(_mul(equity, sizing.value), _div(stop_dist, fill))
        if notional <= 0:
            return self.reject(pending, "requested notional is not positive (equity exhausted)")
        entry_fee = _mul(notional, self.fee)
        if _add(notional, entry_fee) > equity:
            return self.reject(pending, f"requested notional {notional} plus entry fee {entry_fee} exceeds realised equity {equity}; no leverage and no resizing")
        self.cash = _sub(self.cash, entry_fee)
        self.counters["entries_filled"] += 1
        self.pos = _Position(side=pending.side, decision_index=pending.decision_index, entry_bar=k,
                             entry_open_time=self.decision_time(k - 1), entry_ref=ref, entry_price=fill,
                             qty=_div(notional, fill), notional=notional, stop=stop, target=target, entry_fee=entry_fee)

    def close_position(self, k: int, reason: str, ref: Decimal, gap: bool = False, both: bool = False) -> None:
        pos = self.pos
        long = pos.side == "long"
        exit_price = self.sell(ref) if long else self.buy(ref)
        exit_fee = _mul(pos.qty, exit_price, self.fee)
        gross = _mul(pos.qty, _sub(exit_price, pos.entry_price)) if long else _mul(pos.qty, _sub(pos.entry_price, exit_price))
        slippage = _add(_mul(pos.qty, _C.abs(_sub(pos.entry_price, pos.entry_ref))), _mul(pos.qty, _C.abs(_sub(exit_price, ref))))
        self.cash = _add(self.cash, _sub(gross, exit_fee))
        self.counters[f"exits_{reason}"] += 1
        if gap:
            self.counters["stop_gap_fills"] += 1
        self.trades.append(Trade(
            side=pos.side, decision_index=pos.decision_index, entry_bar_index=pos.entry_bar,
            entry_open_time_ms=pos.entry_open_time, entry_reference=pos.entry_ref, entry_price=pos.entry_price,
            quantity=pos.qty, notional=pos.notional, stop_level=pos.stop, target_level=pos.target,
            exit_bar_index=k, exit_bar_close_time_ms=self.bars[k].close_time_ms, exit_reason=reason,
            exit_reference=ref, exit_price=exit_price, entry_fee=pos.entry_fee, exit_fee=exit_fee,
            slippage_cost=slippage, gross_pnl=gross, net_pnl=_sub(_sub(gross, pos.entry_fee), exit_fee),
            bars_held=pos.bars + 1, stop_gap=gap, same_bar_stop_and_target=both))
        self.pos = None

    def check_levels(self, k: int) -> None:
        pos, bar = self.pos, self.bars[k]
        long = pos.side == "long"
        stop_hit = bar.low <= pos.stop if long else bar.high >= pos.stop
        target_hit = pos.target is not None and (bar.high >= pos.target if long else bar.low <= pos.target)
        if stop_hit:
            if target_hit:
                self.counters["same_bar_stop_and_target"] += 1
            ref = min(pos.stop, bar.open) if long else max(pos.stop, bar.open)
            self.close_position(k, "stop", ref, gap=ref != pos.stop, both=bool(target_hit))
        elif target_hit:
            self.close_position(k, "target", pos.target)

    def mark(self, k: int) -> Decimal:
        equity = self.cash
        if self.pos is not None:
            close, pos = self.bars[k].close, self.pos
            equity = _add(equity, _mul(pos.qty, _sub(close, pos.entry_price)) if pos.side == "long" else _mul(pos.qty, _sub(pos.entry_price, close)))
        return equity

    def simulate_bar(self, k: int) -> None:
        self.counters["simulated_bars"] += 1
        pending, self.pending = self.pending, None
        if pending is not None:
            if pending.kind == "exit":
                if self.pos is not None:
                    self.close_position(k, "signal", self.bars[k].open)
            elif self.pos is None:
                self.open_position(k, pending)
        if self.pos is not None:
            self.check_levels(k)
        if self.pos is not None:
            self.pos.bars += 1
        self.curve.append((self.bars[k].close_time_ms, self.mark(k)))

    def decide(self, i: int) -> None:
        self.counters["decisions"] += 1
        pos = self.pos
        self.states.append(StateObs(pos is not None, pos.bars if pos else 0))
        ctx = self.context(i)
        ev = evaluate(self.spec, ctx)
        self.counters["null_root_evaluations"] += ev.root_null_count
        self.counters["null_evaluations"] += ev.null_evaluations
        if pos is not None:
            if ev.exit:
                self.pending = _Pending("exit", pos.side, i)
            elif ev.entry_long or ev.entry_short:
                self.counters["entry_signals_ignored_in_position"] += 1
            return
        if ev.exit:
            self.counters["exit_signals_while_flat"] += 1
        if ev.entry_long and ev.entry_short:
            self.counters["entry_conflicts"] += 1
        elif ev.entry_long or ev.entry_short:
            self.pending = _Pending("entry", "long" if ev.entry_long else "short", i, equity=self.cash,
                                    stop_atr=self.atr(self.spec.stop, ctx), target_atr=self.atr(self.spec.take_profit, ctx))

    def run(self, first: int, last: int) -> None:
        self.states = [self.flat] * first  # flat before the scoring interval
        for k in range(first, last + 2):
            if k > first:
                self.simulate_bar(k)
            if k <= last:
                self.decide(k)


# ---- Reporting ----------------------------------------------------------------------


def _metrics(sim: _Sim) -> Tuple[Tuple[Tuple[str, object], ...], Optional[OpenPosition]]:
    cfg, trades = sim.config, sim.trades
    wins = [t for t in trades if t.net_pnl > 0]
    realised = _sum(t.net_pnl for t in trades)
    gross_profit = _sum(t.net_pnl for t in wins)
    largest = max(trades, key=lambda t: t.net_pnl).net_pnl if trades else None
    open_pos = None
    unrealised = _ZERO
    entry_fee_open = _ZERO
    pos = sim.pos
    if pos is not None:
        k = sim.last_bar
        close = sim.bars[k].close
        unrealised = _mul(pos.qty, _sub(close, pos.entry_price)) if pos.side == "long" else _mul(pos.qty, _sub(pos.entry_price, close))
        entry_fee_open = pos.entry_fee
        open_pos = OpenPosition(pos.side, pos.entry_bar, pos.entry_price, pos.qty, pos.notional, pos.stop, pos.target,
                                close, unrealised, pos.entry_fee)
    peak, drawdown, drawdown_fraction = cfg.initial_equity, _ZERO, _ZERO
    for _, equity in sim.curve:
        peak = max(peak, equity)
        gap = _sub(peak, equity)
        if gap > drawdown:
            drawdown = gap
        if peak > 0:
            drawdown_fraction = max(drawdown_fraction, _div(gap, peak))
    metrics = (
        ("completed_trades", len(trades)),
        ("wins", len(wins)),
        ("losses_or_flat", len(trades) - len(wins)),
        ("win_rate", _div(Decimal(len(wins)), Decimal(len(trades))) if trades else None),
        ("realised_net_pnl", realised),
        ("total_fees_completed", _sum(_add(t.entry_fee, t.exit_fee) for t in trades)),
        ("total_slippage_cost_completed", _sum(t.slippage_cost for t in trades)),
        ("open_position_entry_fee", entry_fee_open),
        ("unrealised_mtm_pnl", unrealised),
        ("ending_cash_equity", sim.cash),
        ("ending_marked_equity", sim.curve[-1][1] if sim.curve else cfg.initial_equity),
        ("max_drawdown_abs", drawdown),
        ("max_drawdown_fraction", drawdown_fraction),
        ("largest_trade_net_pnl", largest),
        ("gross_profit", gross_profit),
        ("largest_win_share_of_gross_profit", _div(largest, gross_profit) if wins and largest > 0 else None),
        ("folds", 1),
        ("oos_100_trade_threshold_evaluated", False),
        ("funding_cash_flow", "not modelled"),
    )
    return metrics, open_pos


def _result(*, verdict, reasons, spec=None, dataset=None, config=None, sim=None) -> BacktestResult:
    sources, source_hash, source_problem = (), None, None
    try:
        sources, source_hash = _engine_sources()
    except OSError as exc:
        source_problem = f"engine source files are unreadable ({type(exc).__name__}); G-7 identity cannot be recorded"
    reasons = list(reasons) + ([source_problem] if source_problem else [])
    if source_problem and verdict == VERDICT_EXPLORATORY:
        verdict = VERDICT_NO_RESULT

    cfg_pairs: Tuple[Tuple[str, str], ...] = ()
    cfg_hash = None
    if isinstance(config, RunConfig):
        full_pairs = tuple((name, str(value)) for name, value in (
            ("initial_equity", config.initial_equity), ("taker_fee_bps", config.taker_fee_bps),
            ("slippage_bps", config.slippage_bps), ("score_start_ms", config.score_start_ms),
            ("score_end_ms", config.score_end_ms)))
        cfg_pairs = full_pairs  # the full effective config, never shortened (issue #11 item 9)
        if not _config_problems(config):
            cfg_hash = _sha256(json.dumps(full_pairs, separators=(",", ":")))  # complete values, never shortened
    name = content = spec_hash = None
    if isinstance(spec, StrategySpec):
        name = spec.name
        content = json.dumps(_canonical(spec), sort_keys=True, separators=(",", ":"))
        spec_hash = _sha256(content)
    manifest, files = None, ()
    if isinstance(dataset, LoadedDataset) and isinstance(dataset.provenance, Provenance):
        manifest = dataset.provenance.manifest_sha256
        files = tuple((f.name, f.sha256) for f in dataset.provenance.files)

    metrics: Tuple[Tuple[str, object], ...] = ()
    counters: Tuple[Tuple[str, int], ...] = ()
    trades: Tuple[Trade, ...] = ()
    open_pos = None
    curve: Tuple[Tuple[int, Decimal], ...] = ()
    decisions = bars = 0
    if sim is not None:
        metrics, open_pos = _metrics(sim)
        counters = tuple(sorted(sim.counters.items())) + (("rejection_reasons_recorded", len(sim.rejections)),)
        trades, curve = tuple(sim.trades), tuple(sim.curve)
        decisions, bars = sim.counters["decisions"], sim.counters["simulated_bars"]
        reasons += sim.rejections[:20]
    return BacktestResult(
        verdict=verdict, reasons=tuple(reasons), engine_version=ENGINE_VERSION, config=cfg_pairs, config_sha256=cfg_hash,
        strategy_name=name, strategy_content=content, strategy_sha256=spec_hash, manifest_sha256=manifest,
        dataset_files=files, engine_source_files=sources, engine_source_sha256=source_hash, runtime=_runtime(),
        decisions=decisions, simulated_bars=bars, trades=trades, open_position=open_pos, metrics=metrics,
        counters=counters, equity_curve=curve, limitations=LIMITATIONS, g7_status=G7_STATUS)


def run_backtest(spec, dataset, config) -> BacktestResult:
    """Run one deterministic offline backtest. Never raises for input problems; see the verdict and reasons."""
    if not isinstance(spec, StrategySpec):
        return _result(verdict=VERDICT_REJECTED, reasons=["strategy must be a StrategySpec produced by parse_strategy"], config=config)
    problems = _dataset_problems(dataset)
    if problems:
        return _result(verdict=VERDICT_REJECTED, reasons=problems, spec=spec, config=config)
    config_problems = _config_problems(config)
    if config_problems:
        return _result(verdict=VERDICT_NO_RESULT, reasons=config_problems, spec=spec, dataset=dataset, config=config)

    sim = _Sim(spec, dataset, config)
    try:
        first, last = sim.window()
    except ValueError as exc:
        return _result(verdict=VERDICT_NO_RESULT, reasons=[str(exc)], spec=spec, dataset=dataset, config=config)
    try:
        sim.last_bar = last + 1
        sim.run(first, last)
    except (EvalError, ArithmeticError) as exc:
        return _result(verdict=VERDICT_NO_RESULT, reasons=[f"simulation failed closed: {type(exc).__name__}: {exc}"],
                       spec=spec, dataset=dataset, config=config)
    completed = len(sim.trades)
    if completed < MIN_COMPLETED_TRADES:
        verdict = VERDICT_NO_RESULT
        reasons = [f"{completed} completed trades; at least {MIN_COMPLETED_TRADES} are required (G-6). Metrics are shown for transparency only"]
    else:
        verdict = VERDICT_EXPLORATORY
        reasons = [f"{completed} completed trades; PASS is unavailable in v1 and no out-of-sample split was evaluated"]
    return _result(verdict=verdict, reasons=reasons, spec=spec, dataset=dataset, config=config, sim=sim)


def render_report(result: BacktestResult) -> str:
    """A plain-text report. It always ends with the required footer."""
    lines = [f"Verdict: {result.verdict}"]
    lines += [f"Reason: {r}" for r in result.reasons]
    lines += [f"Strategy: {result.strategy_name} sha256 {result.strategy_sha256}",
              f"Dataset manifest sha256: {result.manifest_sha256}",
              f"Engine {result.engine_version} source sha256: {result.engine_source_sha256}",
              f"Config sha256: {result.config_sha256}"]
    lines += [f"Config {k}: {v}" for k, v in result.config]
    lines += [f"{k}: {v}" for k, v in result.metrics]
    lines += [f"Counter {k}: {v}" for k, v in result.counters]
    lines += [f"Limitation: {x}" for x in result.limitations]
    lines += [f"G-7: {result.g7_status}", REPORT_FOOTER]
    return "\n".join(lines)
