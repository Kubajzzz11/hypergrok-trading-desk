"""Deterministic long-only daily paper simulator.

Rules (see research/DECISIONS.md):
- Decision at close of day t uses only bars dated <= t.
- Orders fill at the open of the next day with bar data (t+1).
- Whole shares, long-only, no leverage, cash never negative.
- Costs: fee_bps on notional, plus adverse (spread_bps/2 + slippage_bps) on price.
- Corporate actions take effect at the start of their date, before fills:
  split first, then dividend (dividend is per post-split share).
- Fractional shares from a split are paid out as cash in lieu at that day's open
  (no costs); positions therefore always stay whole shares.
- A strategy returns weights (a target, rebalanced next open; {} means all cash) or
  None (hold: place no order). Hold is distinct from a target of unchanged weights.
- Missing bar on the fill day: that order is skipped and logged.
All arithmetic is exact Decimal. Synthetic data only.
"""
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, localcontext

BPS = Decimal(10000)
SIM_SCHEMA_VERSION = "paper_sim_v2"  # v2: requested/filled quantities, skip reasons, decision status, snapshots


def D(x):
    return x if isinstance(x, Decimal) else Decimal(str(x))


@dataclass(frozen=True)
class Bar:
    open: Decimal
    close: Decimal
    dividend: Decimal = Decimal(0)  # cash per share, effective on this date (ex-date)
    split: Decimal = Decimal(1)     # new shares per old share, effective on this date

    def __post_init__(self):
        vals = [D(v) for v in (self.open, self.close, self.dividend, self.split)]
        if not all(v.is_finite() for v in vals):
            raise ValueError("bar values must be finite")
        o, c, dv, sp = vals
        if o <= 0 or c <= 0:
            raise ValueError("prices must be positive")
        if dv < 0:
            raise ValueError("dividend must be non-negative")
        if sp <= 0:
            raise ValueError("split ratio must be positive")
        for name, v in zip(("open", "close", "dividend", "split"), vals):
            object.__setattr__(self, name, v)  # normalize to Decimal


@dataclass(frozen=True)
class Costs:
    fee_bps: Decimal = Decimal(0)
    spread_bps: Decimal = Decimal(0)   # full spread; half is paid each side
    slippage_bps: Decimal = Decimal(0)

    def __post_init__(self):
        vals = [D(v) for v in (self.fee_bps, self.spread_bps, self.slippage_bps)]
        if not all(v.is_finite() for v in vals):
            raise ValueError("costs must be finite")
        if any(v < 0 for v in vals):
            raise ValueError("costs must be non-negative")
        if self.price_adj() >= 1:
            raise ValueError("price adjustment (spread/2 + slippage) must be below 100%")
        if D(self.fee_bps) >= BPS:
            raise ValueError("fee_bps must be below 100%")

    def price_adj(self):
        return (D(self.spread_bps) / 2 + D(self.slippage_bps)) / BPS


def make_bars(rows):
    """rows: {symbol: {date: (open, close[, dividend[, split]])}} -> Bar dict."""
    out = {}
    for sym, series in rows.items():
        out[sym] = {}
        for date, r in series.items():
            r = [D(v) for v in r]
            try:
                out[sym][date] = Bar(*r)
            except ValueError as e:
                raise ValueError(f"{sym} {date}: {e}") from None
    return out


def split_adjusted_closes(bars, symbol, upto):
    """Closes up to and including `upto`, divided by later-known split factors."""
    dates = sorted(d for d in bars[symbol] if d <= upto)
    series, factor = [], Decimal(1)
    for d in reversed(dates):
        series.append((d, bars[symbol][d].close / factor))
        factor *= bars[symbol][d].split
    return list(reversed(series))


class _HistoryBuilder:
    """Per-date split-adjusted history, value-identical to `split_adjusted_closes` but incremental.

    A symbol with no split (ratio != 1) dated <= t has an adjustment factor of exactly 1 for every bar, so its
    history is `close / 1` per bar: computed once per bar and appended as dates advance. As soon as such a split
    is dated <= t, that symbol falls back to the reference function, so split handling is never re-implemented.
    Each call returns fresh lists (a strategy cannot corrupt later dates). Must be created inside the run's
    precision context so `close / 1` rounds exactly as the reference would.
    """

    def __init__(self, bars):
        self.bars = bars
        self._dates = {s: sorted(v) for s, v in bars.items()}
        self._ptr = {s: 0 for s in bars}
        self._series = {s: [] for s in bars}
        self._split = {s: False for s in bars}

    def at(self, t):
        out = {}
        for s, dates in self._dates.items():
            i = self._ptr[s]
            while i < len(dates) and dates[i] <= t:
                b = self.bars[s][dates[i]]
                self._split[s] = self._split[s] or b.split != 1
                self._series[s].append((dates[i], b.close / Decimal(1)))
                i += 1
            self._ptr[s] = i
            if i:
                out[s] = split_adjusted_closes(self.bars, s, t) if self._split[s] else list(self._series[s])
        return out


def chronological_split(dates, fractions=(Decimal("0.5"), Decimal("0.25"), Decimal("0.25"))):
    """Contiguous train/validation/holdout date lists, in order, no shuffling."""
    dates = sorted(dates)
    if sum(D(f) for f in fractions) != 1:
        raise ValueError("fractions must sum to 1")
    n, out, start = len(dates), [], 0
    for i, f in enumerate(fractions):
        end = n if i == len(fractions) - 1 else start + int(D(f) * n)
        out.append(dates[start:end])
        start = end
    return out


def canonical_decimal(x):
    """Plain-notation, trailing-zero-free text for a finite Decimal: 1.0 and 1 and 1E+0 all give '1'.

    Exact (no context rounding), so spelling never changes a hash and no digit is ever lost.
    """
    d = D(x)
    if not d.is_finite():
        raise ValueError("cannot canonicalize a non-finite Decimal")
    sign, digits, exp = d.as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exp += 1
    if digits == [0]:
        return "0"
    text = "".join(map(str, digits))
    if exp >= 0:
        text += "0" * exp
    elif -exp >= len(text):
        text = "0." + "0" * (-exp - len(text)) + text
    else:
        text = text[:exp] + "." + text[exp:]
    return ("-" if sign else "") + text


def _canon(obj):
    if isinstance(obj, Decimal):
        return "dec:" + canonical_decimal(obj)
    if isinstance(obj, (bool, int, str)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {str(k): _canon(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_canon(v) for v in obj]
    raise TypeError(f"not canonically hashable: {type(obj).__name__}")  # floats and others are rejected


def log_hash(obj):
    """SHA-256 of a canonical JSON form: sorted keys, canonical Decimals, no floats."""
    text = json.dumps(_canon(obj), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def bars_digest(bars):
    """Digest of ALL supplied bars (sorted symbols and dates; open, close, dividend, split), independent of order."""
    return log_hash({s: [[d, b.open, b.close, b.dividend, b.split] for d, b in sorted(bars[s].items())]
                     for s in sorted(bars)})


def run(bars, strategy, initial_cash, costs, start=None, end=None):
    """Run the simulation. strategy(date, history) -> {symbol: weight} or None (hold).

    history is {symbol: [(date, split_adjusted_close), ...]} with dates <= decision date.
    """
    with localcontext() as ctx:
        ctx.prec = 50
        return _run(bars, strategy, D(initial_cash), costs, start, end)


def _run(bars, strategy, cash, costs, start, end):
    if not cash.is_finite() or cash <= 0:
        raise ValueError("initial_cash must be finite and positive")
    dates = sorted({d for s in bars.values() for d in s})
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    dates = [d for d in dates if (start is None or d >= start) and (end is None or d <= end)]
    if not dates:
        raise ValueError("date range selects no bars")
    symbols = sorted(bars)
    history_builder = _HistoryBuilder(bars)
    adj = costs.price_adj()
    fee = D(costs.fee_bps) / BPS
    shares = {s: Decimal(0) for s in symbols}
    last_close = {}
    pending = None  # (decision_date, weights)
    decisions, fills, events, equity, snapshots = [], [], [], [], []
    initial = cash

    for t in dates:
        # 1. corporate actions at start of day (split, then dividend)
        for s in symbols:
            b = bars[s].get(t)
            if b is None or shares[s] == 0:
                continue
            if b.split != 1:
                new = shares[s] * b.split
                whole = new.to_integral_value(rounding=ROUND_FLOOR)
                lieu = (new - whole) * b.open  # fractional entitlement paid as cash, no costs
                shares[s] = whole
                cash += lieu
                events.append({"date": t, "symbol": s, "event": "split", "ratio": b.split,
                               "shares_after": whole, "cash_in_lieu": lieu})
            if b.dividend and shares[s] > 0:
                amt = shares[s] * b.dividend
                cash += amt
                events.append({"date": t, "symbol": s, "event": "dividend", "amount": amt, "cash_after": cash})
        # 2. fill pending orders at today's open
        if pending is not None:
            dd, weights = pending
            opens = {s: bars[s][t].open for s in symbols if t in bars[s]}
            for s in sorted(set(weights) | {x for x in symbols if shares[x] > 0}):
                if s not in opens and (weights.get(s, 0) > 0 or shares[s] > 0):
                    events.append({"date": t, "symbol": s, "event": "skipped_missing_bar",
                                   "reason": "no_bar_on_fill_date", "requested_shares": None,
                                   "filled_shares": Decimal(0)})
            eq_open = cash + sum(shares[s] * (opens.get(s) or last_close.get(s, 0)) for s in symbols)
            target = {}
            for s in symbols:
                if s in opens:
                    target[s] = int(weights.get(s, Decimal(0)) * eq_open / opens[s])  # floor (non-negative)
            for side in ("sell", "buy"):  # sells first so proceeds fund buys
                for s in sorted(target):
                    delta = Decimal(target[s]) - shares[s]
                    if side == "sell" and delta < 0:
                        n = -delta
                        px = opens[s] * (1 - adj)
                        notional = n * px
                        f = notional * fee
                        cash += notional - f
                        shares[s] -= n
                    elif side == "buy" and delta > 0:
                        px = opens[s] * (1 + adj)
                        n = min(delta, (cash / (px * (1 + fee))).to_integral_value(rounding="ROUND_FLOOR"))
                        if n <= 0:
                            events.append({"date": t, "symbol": s, "event": "buy_unaffordable",
                                           "reason": "insufficient_cash", "requested_shares": delta,
                                           "filled_shares": Decimal(0)})
                            continue
                        notional = n * px
                        f = notional * fee
                        cash -= notional + f
                        shares[s] += n
                    else:
                        continue
                    requested = abs(delta)
                    fills.append({"date": t, "symbol": s, "side": side, "shares": n, "ref_open": opens[s],
                                  "price": px, "fee": f, "cash_after": cash, "decided": dd,
                                  "requested_shares": requested, "filled_shares": n, "partial": n < requested})
            pending = None
        # 3. mark at close, then decide for next day
        for s in symbols:
            if t in bars[s]:
                last_close[s] = bars[s][t].close
        eq = cash + sum(shares[s] * last_close.get(s, 0) for s in symbols)
        equity.append((t, eq))
        snapshots.append(_snapshot(t, cash, shares, last_close, bars, symbols, eq))
        history = history_builder.at(t)
        raw = strategy(t, history)
        final = t == dates[-1]
        if raw is None:  # hold: no order, existing positions untouched
            decisions.append({"date": t, "weights": None,
                              "status": "final_decision_not_filled" if final else "hold",
                              "filled": False if final else None})
            if final:
                events.append({"date": t, "event": "final_decision_not_filled"})
            continue
        weights = {s: D(w) for s, w in raw.items()}
        if not all(w.is_finite() for w in weights.values()):
            raise ValueError("weights must be finite")
        if any(w < 0 for w in weights.values()) or sum(weights.values()) > 1:
            raise ValueError("weights must be non-negative and sum to <= 1 (long-only, no leverage)")
        if any(s not in bars for s in weights):
            raise ValueError("unknown symbol in weights")
        decisions.append({"date": t, "weights": {s: w for s, w in sorted(weights.items())},
                          "status": "final_decision_not_filled" if final else "order_pending",
                          "filled": False if final else None})  # None: fills (if any) are in `fills`
        if final:
            events.append({"date": t, "event": "final_decision_not_filled"})
        else:
            pending = (t, weights)

    return {"schema_version": SIM_SCHEMA_VERSION,
            "costs": {"fee_bps": D(costs.fee_bps), "spread_bps": D(costs.spread_bps),
                      "slippage_bps": D(costs.slippage_bps)},
            "initial_cash": initial, "cash": cash, "shares": shares, "equity": equity,
            "decisions": decisions, "fills": fills, "events": events, "snapshots": snapshots,
            "log_sha256": log_hash([decisions, fills, events, equity, snapshots])}


def _snapshot(t, cash, shares, last_close, bars, symbols, eq):
    """Realised holdings at the close of t. Separate from strategy targets (decisions)."""
    mv = {s: shares[s] * last_close.get(s, 0) for s in symbols}
    return {"date": t, "cash": cash, "shares": {s: shares[s] for s in symbols},
            "close_used": {s: last_close.get(s) for s in symbols}, "market_value": mv, "equity": eq,
            "weights": {s: (mv[s] / eq if eq else None) for s in symbols},
            "cash_weight": cash / eq if eq else None,
            "stale_close": [s for s in symbols if shares[s] > 0 and t not in bars[s]]}


def equal_weight_hold(symbols):
    """True buy-and-hold: equal-weight initial allocation on the first decision, then hold (None).

    Stateful: use a fresh instance per run. If the initial order is skipped (missing bar), it is not retried.
    """
    state = {"done": False}

    def strat(date, history):
        if state["done"]:
            return None
        state["done"] = True
        return {s: Decimal(1) / len(symbols) for s in symbols}
    return strat


def sma_trend(fast, slow, symbols):
    """Long-only trend rule: equal 1/N weight per symbol with fast SMA > slow SMA (split-adjusted closes)."""
    def strat(date, history):
        w = {}
        for s in symbols:
            c = [p for _, p in history.get(s, [])]
            if len(c) >= slow and sum(c[-fast:]) / fast > sum(c[-slow:]) / slow:
                w[s] = Decimal(1) / len(symbols)
        return w
    return strat
