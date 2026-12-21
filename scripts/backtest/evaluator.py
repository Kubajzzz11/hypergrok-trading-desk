"""Pure Strategy Evaluator for the Stage 1 DSL v1.

Contract: docs/STAGE1_DECISIONS.md sections 1, 3, 3.1, 4 and 5, applied to the trees
produced by `backtest.dsl.parse_strategy`. The evaluator reads only the observations the
caller supplies in an `EvalContext`. It loads no dataset and does no I/O. It does not
simulate orders, apply stops or take-profits, size positions, compute PnL or decide a run
verdict. Its output is evidence about expression values, not a signal or trade approval.

Pure and offline: no filesystem, environment, network or process access, and no eval,
exec or dynamic import. The strategy is data walked by a fixed dispatch. This is
restriction by construction, not an operating-system sandbox.

Numbers: every value is a `decimal.Decimal` computed in one local context (precision 50,
ROUND_HALF_EVEN, Emin/Emax +-999999) that is never the global context. Binary floats are
never used. Overflow, invalid operations and non-finite results yield null (None).
Null means "unknown". Nothing is skipped, back-filled or replaced by zero.

DSL v1 definitions (i is the bar being evaluated, x the input series):

  sma(x, n)      mean of x[i-n+1 .. i]. Null if i-n+1 < 0 or any value is null.
  ema(x, n)      seed = sma of x[i-n .. i-1]; alpha = 2 / (n + 1);
                 ema = alpha * x[i] + (1 - alpha) * seed. One bounded update, so it reads
                 n bars back plus the current bar, matching the parser's lookback of n.
                 Null if any of those n+1 values is null or missing. It never restarts
                 after a gap and does not depend on where the dataset starts.
  highest/lowest max/min of x[i-n+1 .. i]. Null if any value is null or missing.
  roc(x, n)      ((x[i] - x[i-n]) / x[i-n]) * 100. Null if either endpoint is null or
                 x[i-n] is zero. Values between the endpoints are not read.
  stdev(x, n)    population standard deviation (divide by n) of x[i-n+1 .. i]. The square
                 root is Decimal.sqrt() in the local context. Null if any input is null.
  atr(n)         true range at m is max(high-low, |high-close[m-1]|, |low-close[m-1]|).
                 It is null at m = 0 and wherever an input is null. ATR is the mean of
                 the true ranges at i-n+1 .. i, so it is null until n valid ones exist.
  div(a, b)      null if b is zero or either operand is null. add, sub, mul, abs, neg
                 propagate null.
  gt ge lt le eq null if either operand is null; otherwise exact Decimal comparison.
  and / or       three-valued: false dominates and, true dominates or; otherwise any
                 null operand gives null. not(null) is null. All operands are evaluated.
  cross_above    a[i] > b[i] and a[i-1] <= b[i-1]; cross_below: a[i] < b[i] and
                 a[i-1] >= b[i-1]. Null if any of the four values is null (including
                 i = 0, where i-1 does not exist). Bar i-1 is evaluated as bar i-1, with
                 its own decision timestamp.
  bar            field at bar i-offset; null before the first bar or when the field is
                 null. Nothing after bar i is ever read.
  funding_rate   the offset-th most recent record whose actual time_ms is strictly less
                 than the decision time of the bar being evaluated, where the decision
                 time of bar j is close_time_ms[j] + 1. Offsets count records. Null when
                 offset reaches before the first record.
  in_position / bars_in_trade
                 read from the caller's state observation for bar i; null if the caller
                 supplied none (or none for that field). Never inferred or mutated.
  ref            value of the named definition at the same bar.

Roots: a root whose value is null is false in `Evaluation.entry_long`, `entry_short`
and `exit`. The raw three-valued results and null counts are reported alongside.

Cost: results are memoized per (node, bar), so one evaluation visits at most
node_count * (lookback + 2) node-bar pairs plus one true range per bar, bounded by the
parser limits (64 nodes, 200 bars). Recursion depth is guarded at MAX_EVAL_DEPTH.
"""
from bisect import bisect_left
from dataclasses import dataclass, field
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from typing import Dict, Optional, Tuple, Union

from backtest.dsl import BAR_FIELDS, MAX_WINDOW, Node, StrategySpec

MAX_BARS = 100_000
MAX_FUNDING_RECORDS = 100_000
MAX_EVAL_DEPTH = 200
MAX_MS = 2 ** 63 - 1

Value = Union[Decimal, bool, None]

DECIMAL_CONTEXT = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
    capitals=1,
    clamp=0,
    flags=[],
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_C = DECIMAL_CONTEXT

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)


class EvalError(ValueError):
    """The caller's context or the strategy tree is malformed. The message names the field."""

    def __init__(self, field_name: str, message: str):
        self.field = field_name
        self.message = message
        super().__init__(f"{field_name}: {message}")


# ---- Caller-supplied observations ---------------------------------------------------


@dataclass(frozen=True)
class Bar:
    """One closed bar. Prices and volume are Decimal or None (missing)."""

    close_time_ms: int
    open: Optional[Decimal] = None
    high: Optional[Decimal] = None
    low: Optional[Decimal] = None
    close: Optional[Decimal] = None
    volume: Optional[Decimal] = None


@dataclass(frozen=True)
class FundingRecord:
    time_ms: int  # the actual record timestamp, integer UTC milliseconds
    rate: Decimal


@dataclass(frozen=True)
class StateObs:
    """A read-only observation of position state at one bar, supplied by the caller."""

    in_position: Optional[bool] = None
    bars_in_trade: Optional[Union[int, Decimal]] = None


_BAR_FIELD = {
    "open": lambda b: b.open,
    "high": lambda b: b.high,
    "low": lambda b: b.low,
    "close": lambda b: b.close,
    "volume": lambda b: b.volume,
}


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_ms(value, name: str) -> None:
    if not _is_int(value) or value < 0 or value > MAX_MS:
        raise EvalError(name, "must be a non-negative integer of UTC milliseconds")


def _check_decimal(value, name: str, optional: bool) -> None:
    if value is None and optional:
        return
    if not isinstance(value, Decimal) or not value.is_finite():
        raise EvalError(name, "must be a finite Decimal" + (" or None" if optional else ""))


@dataclass(frozen=True)
class EvalContext:
    """Everything an evaluation may read. Validated on construction; immutable after.

    bars        chronological, strictly increasing close_time_ms; a tuple of Bar
    funding     a tuple of FundingRecord in any order; sorted internally, duplicate
                timestamps rejected
    index       the current bar index into bars
    decision_time_ms  must equal bars[index].close_time_ms + 1
    states      () when no state is available, else a tuple with one StateObs or None
                per bar
    """

    bars: Tuple[Bar, ...]
    funding: Tuple[FundingRecord, ...]
    index: int
    decision_time_ms: int
    states: Tuple[Optional[StateObs], ...] = ()
    _funding_times: Tuple[int, ...] = field(default=(), init=False, repr=False, compare=False)

    def __post_init__(self):
        if not isinstance(self.bars, tuple):
            raise EvalError("bars", "must be a tuple of Bar")
        if len(self.bars) > MAX_BARS:
            raise EvalError("bars", f"has {len(self.bars)} entries; the maximum is {MAX_BARS}")
        previous = None
        for i, bar in enumerate(self.bars):
            if not isinstance(bar, Bar):
                raise EvalError(f"bars[{i}]", "must be a Bar")
            _check_ms(bar.close_time_ms, f"bars[{i}].close_time_ms")
            if previous is not None and bar.close_time_ms <= previous:
                raise EvalError(f"bars[{i}].close_time_ms", "must be strictly greater than the previous bar")
            previous = bar.close_time_ms
            for name in BAR_FIELDS:
                _check_decimal(_BAR_FIELD[name](bar), f"bars[{i}].{name}", True)

        if not isinstance(self.funding, tuple):
            raise EvalError("funding", "must be a tuple of FundingRecord")
        if len(self.funding) > MAX_FUNDING_RECORDS:
            raise EvalError("funding", f"has {len(self.funding)} entries; the maximum is {MAX_FUNDING_RECORDS}")
        for i, record in enumerate(self.funding):
            if not isinstance(record, FundingRecord):
                raise EvalError(f"funding[{i}]", "must be a FundingRecord")
            _check_ms(record.time_ms, f"funding[{i}].time_ms")
            _check_decimal(record.rate, f"funding[{i}].rate", False)
        ordered = tuple(sorted(self.funding, key=lambda r: r.time_ms))
        for a, b in zip(ordered, ordered[1:]):
            if a.time_ms == b.time_ms:
                raise EvalError("funding", f"duplicate record timestamp {a.time_ms}")
        object.__setattr__(self, "funding", ordered)
        object.__setattr__(self, "_funding_times", tuple(r.time_ms for r in ordered))

        if not _is_int(self.index) or self.index < 0 or self.index >= len(self.bars):
            raise EvalError("index", "must be an integer index into bars")
        _check_ms(self.decision_time_ms, "decision_time_ms")
        expected = self.bars[self.index].close_time_ms + 1
        if self.decision_time_ms != expected:
            raise EvalError("decision_time_ms", f"must equal bars[{self.index}].close_time_ms + 1 = {expected}")

        if not isinstance(self.states, tuple):
            raise EvalError("states", "must be a tuple")
        if self.states and len(self.states) != len(self.bars):
            raise EvalError("states", "must be empty or have exactly one entry per bar")
        for i, obs in enumerate(self.states):
            if obs is None:
                continue
            if not isinstance(obs, StateObs):
                raise EvalError(f"states[{i}]", "must be a StateObs or None")
            if obs.in_position is not None and not isinstance(obs.in_position, bool):
                raise EvalError(f"states[{i}].in_position", "must be a bool or None")
            held = obs.bars_in_trade
            if held is not None:
                if isinstance(held, bool) or not isinstance(held, (int, Decimal)):
                    raise EvalError(f"states[{i}].bars_in_trade", "must be a non-negative int, Decimal or None")
                if isinstance(held, Decimal) and not held.is_finite():
                    raise EvalError(f"states[{i}].bars_in_trade", "must be finite")
                if held < 0:
                    raise EvalError(f"states[{i}].bars_in_trade", "must not be negative")


@dataclass(frozen=True)
class Evaluation:
    """Root rule outcomes at one bar. No trade action has been taken or implied.

    entry_long, entry_short, exit  the rule outcome with null treated as false; a rule
                                   the strategy does not define is false
    raw_*                          the three-valued result: True, False, None (unknown),
                                   or None for an undefined rule (see `defined`)
    defined                        names of the roots the strategy defines
    root_null_count                defined roots whose raw result is null
    null_evaluations               memoized (node, bar) evaluations that were null
    node_evaluations               memoized (node, bar) evaluations performed
    """

    index: int
    decision_time_ms: int
    entry_long: bool
    entry_short: bool
    exit: bool
    raw_entry_long: Optional[bool]
    raw_entry_short: Optional[bool]
    raw_exit: Optional[bool]
    defined: Tuple[str, ...]
    root_null_count: int
    null_evaluations: int
    node_evaluations: int


# ---- Decimal helpers: every failure becomes null ------------------------------------


def _safe(fn, *args) -> Optional[Decimal]:
    if any(a is None for a in args):
        return None
    try:
        result = fn(*args)
    except ArithmeticError:
        return None
    return result if result.is_finite() else None


def _add(a, b):
    return _safe(_C.add, a, b)


def _sub(a, b):
    return _safe(_C.subtract, a, b)


def _mul(a, b):
    return _safe(_C.multiply, a, b)


def _div(a, b):
    if a is None or b is None or b == 0:
        return None
    return _safe(_C.divide, a, b)


def _abs(a):
    return _safe(_C.abs, a)


def _neg(a):
    return _safe(_C.minus, a)


def _mean(values) -> Optional[Decimal]:
    total = _ZERO
    for v in values:
        total = _add(total, v)
        if total is None:
            return None
    return _div(total, Decimal(len(values)))


def _tri_and(values) -> Optional[bool]:
    if any(v is False for v in values):
        return False
    return None if any(v is None for v in values) else True


def _tri_or(values) -> Optional[bool]:
    if any(v is True for v in values):
        return True
    return None if any(v is None for v in values) else False


# ---- Evaluation ---------------------------------------------------------------------


def _param(node: Node, name: str):
    for key, value in node.params:
        if key == name:
            return value
    raise EvalError(node.path or "$", f"operator {node.op!r} is missing parameter {name!r}")


def _count(node: Node, name: str, low: int) -> int:
    value = _param(node, name)
    if not _is_int(value) or value < low or value > MAX_WINDOW:
        raise EvalError(node.path or "$", f"{name} must be an integer between {low} and {MAX_WINDOW}")
    return value


class _Run:
    def __init__(self, spec: StrategySpec, ctx: EvalContext):
        self.ctx = ctx
        self.defs: Dict[str, Node] = dict(spec.definitions)
        self.memo: Dict[Tuple[int, int], Value] = {}
        self.tr: Dict[int, Optional[Decimal]] = {}

    def value(self, node: Node, j: int, depth: int = 0) -> Value:
        if not isinstance(node, Node):
            raise EvalError("$", "expression must be a Node")
        if depth > MAX_EVAL_DEPTH:
            raise EvalError(node.path or "$", f"expression nesting exceeds depth {MAX_EVAL_DEPTH}")
        key = (id(node), j)
        if key not in self.memo:
            self.memo[key] = self._compute(node, j, depth)
        return self.memo[key]

    def _series(self, node: Node, first: int, last: int, depth: int):
        """Values of node at bars first..last, or None if any is missing or null."""
        if first < 0:
            return None
        values = []
        for m in range(first, last + 1):
            v = self.value(node, m, depth + 1)
            if v is None:
                return None
            values.append(v)
        return values

    def _true_range(self, m: int) -> Optional[Decimal]:
        if m not in self.tr:
            result = None
            if m >= 1:
                bars = self.ctx.bars
                high, low, prev = bars[m].high, bars[m].low, bars[m - 1].close
                spread = _sub(high, low)
                up = _abs(_sub(high, prev))
                down = _abs(_sub(low, prev))
                if spread is not None and up is not None and down is not None:
                    result = max(spread, up, down)
            self.tr[m] = result
        return self.tr[m]

    def _compute(self, node: Node, j: int, depth: int) -> Value:
        op = node.op
        ctx = self.ctx
        if op == "const":
            value = _param(node, "value")
            if not isinstance(value, Decimal) or not value.is_finite():
                raise EvalError(node.path or "$", "const must be a finite Decimal")
            return value
        if op == "bar":
            name = _param(node, "field")
            offset = _param(node, "offset")
            if name not in BAR_FIELDS:
                raise EvalError(node.path or "$", "unknown bar field")
            if not _is_int(offset) or offset < 0:
                raise EvalError(node.path or "$", "bar offset must be a non-negative integer")
            m = j - offset
            return _BAR_FIELD[name](ctx.bars[m]) if m >= 0 else None
        if op == "funding_rate":
            offset = _param(node, "offset")
            if not _is_int(offset) or offset < 0:
                raise EvalError(node.path or "$", "funding offset must be a non-negative integer")
            decision = ctx.bars[j].close_time_ms + 1
            position = bisect_left(ctx._funding_times, decision) - 1 - offset
            return ctx.funding[position].rate if position >= 0 else None
        if op in ("in_position", "bars_in_trade"):
            obs = ctx.states[j] if ctx.states else None
            if obs is None:
                return None
            if op == "in_position":
                return obs.in_position
            held = obs.bars_in_trade
            return None if held is None else Decimal(held)
        if op == "ref":
            name = _param(node, "name")
            if name not in self.defs:
                raise EvalError(node.path or "$", f"unknown named expression {name!r}")
            return self.value(self.defs[name], j, depth + 1)
        if op == "atr":
            n = _count(node, "window", 1)
            if j - n + 1 < 1:
                return None
            return _mean_or_none([self._true_range(m) for m in range(j - n + 1, j + 1)])

        if op in ("sma", "ema", "highest", "lowest", "roc", "stdev"):
            return self._indicator(node, op, j, depth)

        args = [self.value(child, j, depth + 1) for child in node.operands]
        if op in ("cross_above", "cross_below"):
            if len(args) != 2:
                raise EvalError(node.path or "$", f"{op} takes two operands")
            if j < 1:
                return None
            prev = [self.value(child, j - 1, depth + 1) for child in node.operands]
            if any(v is None for v in args + prev):
                return None
            if op == "cross_above":
                return args[0] > args[1] and prev[0] <= prev[1]
            return args[0] < args[1] and prev[0] >= prev[1]
        if op in ("and", "or"):
            if len(args) < 2:
                raise EvalError(node.path or "$", f"{op} takes at least two operands")
            return _tri_and(args) if op == "and" else _tri_or(args)
        if op == "not":
            if len(args) != 1:
                raise EvalError(node.path or "$", "not takes one operand")
            return None if args[0] is None else not args[0]
        if op in ("abs", "neg"):
            if len(args) != 1:
                raise EvalError(node.path or "$", f"{op} takes one operand")
            return _abs(args[0]) if op == "abs" else _neg(args[0])
        if op in ("add", "sub", "mul", "div", "gt", "ge", "lt", "le", "eq"):
            if len(args) != 2:
                raise EvalError(node.path or "$", f"{op} takes two operands")
            a, b = args
            if op in ("add", "sub", "mul", "div"):
                return {"add": _add, "sub": _sub, "mul": _mul, "div": _div}[op](a, b)
            if a is None or b is None:
                return None
            return {
                "gt": a > b,
                "ge": a >= b,
                "lt": a < b,
                "le": a <= b,
                "eq": a == b,
            }[op]
        raise EvalError(node.path or "$", f"unknown operator {op!r}")

    def _indicator(self, node: Node, op: str, j: int, depth: int) -> Value:
        n = _count(node, "window", 2 if op == "stdev" else 1)
        if len(node.operands) != 1:
            raise EvalError(node.path or "$", f"{op} takes one input")
        child = node.operands[0]
        if op == "ema":
            xs = self._series(child, j - n, j, depth)
            if xs is None:
                return None
            seed = _mean(xs[:-1])
            alpha = _div(Decimal(2), Decimal(n + 1))
            return _add(_mul(alpha, xs[-1]), _mul(_sub(_ONE, alpha), seed))
        if op == "roc":
            if j - n < 0:
                return None
            now = self.value(child, j, depth + 1)
            then = self.value(child, j - n, depth + 1)
            return _mul(_div(_sub(now, then), then), _HUNDRED)
        xs = self._series(child, j - n + 1, j, depth)
        if xs is None:
            return None
        if op == "sma":
            return _mean(xs)
        if op == "highest":
            return max(xs)
        if op == "lowest":
            return min(xs)
        mean = _mean(xs)
        squares = [_mul(_sub(x, mean), _sub(x, mean)) for x in xs]
        variance = _mean(squares)
        return _safe(_C.sqrt, variance)


def _mean_or_none(values) -> Optional[Decimal]:
    if any(v is None for v in values):
        return None
    return _mean(values)


def _check_spec(spec) -> None:
    if not isinstance(spec, StrategySpec):
        raise EvalError("spec", "must be a StrategySpec produced by parse_strategy")


def evaluate_value(spec: StrategySpec, node: Node, ctx: EvalContext) -> Value:
    """Value of one expression at ctx.index: Decimal, bool or None (unknown)."""
    _check_spec(spec)
    if not isinstance(ctx, EvalContext):
        raise EvalError("ctx", "must be an EvalContext")
    return _Run(spec, ctx).value(node, ctx.index)


def evaluate(spec: StrategySpec, ctx: EvalContext) -> Evaluation:
    """Evaluate the entry_long, entry_short and exit roots at ctx.index. Pure and repeatable."""
    _check_spec(spec)
    if not isinstance(ctx, EvalContext):
        raise EvalError("ctx", "must be an EvalContext")
    run = _Run(spec, ctx)
    raw: Dict[str, Optional[bool]] = {}
    defined = []
    for name, node in (("entry_long", spec.entry_long), ("entry_short", spec.entry_short), ("exit", spec.exit)):
        raw[name] = None
        if node is not None:
            defined.append(name)
            result = run.value(node, ctx.index)
            if result is not None and not isinstance(result, bool):
                raise EvalError(name, "root must evaluate to a bool or null")
            raw[name] = result
    return Evaluation(
        index=ctx.index,
        decision_time_ms=ctx.decision_time_ms,
        entry_long=raw["entry_long"] is True,
        entry_short=raw["entry_short"] is True,
        exit=raw["exit"] is True,
        raw_entry_long=raw["entry_long"],
        raw_entry_short=raw["entry_short"],
        raw_exit=raw["exit"],
        defined=tuple(defined),
        root_null_count=sum(1 for name in defined if raw[name] is None),
        null_evaluations=sum(1 for v in run.memo.values() if v is None),
        node_evaluations=len(run.memo),
    )
