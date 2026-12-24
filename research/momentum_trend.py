"""momentum_trend_v1: a transparent, deterministic CANDIDATE strategy (research only).

Not a proven or profitable model. Synthetic fixtures only. See research/STRATEGY_momentum_trend_v1.md.

Interface: strategy(date, history) -> {symbol: weight} | None, as required by paper_sim.run.
`history` holds split-adjusted closes dated <= date only. Nothing here reads bars, universe members
or corporate actions that are dated after the decision date.
"""
import re
from decimal import Decimal, ROUND_DOWN, localcontext
from types import MappingProxyType

from . import evaluate as ev
from . import paper_sim as ps

STRATEGY_ID = "momentum_trend_v1"
# Semantic version of the candidate's observable behaviour. Parameters are frozen at v1; 1.1 covers the action-label
# change (7b00e66) and every diagnostic/eligibility change on the issue-36 branch. It is part of the run identity.
STRATEGY_VERSION = "momentum_trend_v1.1"

# Frozen, versioned parameters. Any change is a new strategy version (momentum_trend_v2), not an edit.
PARAMS = MappingProxyType({
    "lookback_sessions": 252,       # momentum start = close 252 sessions before the decision close
    "skip_sessions": 21,            # momentum end   = close 21 sessions before the decision close
    "sma_sessions": 200,            # trend filter: close > mean of last 200 closes (incl. decision close)
    "vol_sessions": 20,             # sample stdev of the last 20 simple daily returns
    "max_positions": 3,
    "per_asset_cap": Decimal("0.40"),
    "weight_quantum": Decimal("1E-8"),  # weights rounded DOWN to this, so the sum can never exceed 1
})

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def features(closes, p=PARAMS):
    """Point-in-time features from split-adjusted closes ordered oldest..newest (last = decision close).

    momentum = closes[n-1-skip] / closes[n-1-lookback] - 1      (needs n >= lookback + 1 = 253)
    sma      = mean(closes[n-sma:])                              (includes the decision close)
    trend_ok = closes[n-1] > sma
    vol      = sample stdev (n-1 divisor) of simple returns c[i]/c[i-1]-1 for the last vol_sessions returns
    """
    with localcontext() as ctx:
        ctx.prec = 50
        c = [ps.D(x) for x in closes]
        n = len(c)
        out = {"n": n, "close": c[-1] if n else None, "momentum": None, "sma": None,
               "trend_ok": False, "vol": None}
        lb, sk, sw, vw = p["lookback_sessions"], p["skip_sessions"], p["sma_sessions"], p["vol_sessions"]
        if n >= lb + 1:
            out["momentum"] = c[n - 1 - sk] / c[n - 1 - lb] - 1
            out["sma"] = sum(c[n - sw:], Decimal(0)) / sw
            out["trend_ok"] = c[-1] > out["sma"]
            rets = [c[i] / c[i - 1] - 1 for i in range(n - vw, n)]
            mean = sum(rets, Decimal(0)) / vw
            var = sum(((r - mean) ** 2 for r in rets), Decimal(0)) / (vw - 1)
            out["vol"] = var.sqrt()
        return out


def classify(f):
    """Eligibility reason for a feature dict ('eligible' or why not). Priority order is fixed."""
    if f["momentum"] is None:
        return "insufficient_history"
    if f["momentum"] <= 0:
        return "momentum_not_positive"
    if not f["trend_ok"]:
        return "below_trend"
    if f["vol"] is None or f["vol"] == 0:
        return "vol_zero"
    return "eligible"


def size_weights(vols, p=PARAMS):
    """Inverse-volatility weights for the selected symbols {symbol: vol}, capped, remainder is cash.

    w_i = min(cap, (1/vol_i) / sum_j(1/vol_j)), rounded DOWN to the quantum. Capped excess is NOT
    redistributed: it stays in cash. With one qualifier the weight is the cap.
    """
    with localcontext() as ctx:
        ctx.prec = 50
        if not vols:
            return {}
        inv = {s: 1 / ps.D(v) for s, v in vols.items()}
        total = sum(inv.values(), Decimal(0))
        return {s: min(p["per_asset_cap"], inv[s] / total).quantize(p["weight_quantum"], rounding=ROUND_DOWN)
                for s in sorted(inv)}


def is_first_session(date, history):
    """True if no session in the union of the given histories earlier than `date` falls in date's month.

    Uses only dates <= date, so it is point-in-time. Missing sessions simply move the rebalance to the
    first date that exists for any symbol.
    """
    if not _DATE_RE.match(date):
        raise ValueError(f"date must be ISO YYYY-MM-DD: {date!r}")
    month = date[:7]
    return not any(d < date and d[:7] == month for series in history.values() for d, _ in series)


class MomentumTrendV1:
    """Stateful (remembers its previous target to classify actions): use a fresh instance per run.

    Actions are relative to the strategy's own previous TARGET, not to realised fills. If the simulator
    skips or partially fills an order, realised holdings can differ from the intended target.
    """

    def __init__(self, symbols):
        self.symbols = sorted(set(symbols))
        if not self.symbols:
            raise ValueError("symbols must not be empty")
        self.diagnostics = []
        self._prev = {s: Decimal(0) for s in self.symbols}

    def __call__(self, date, history):
        hist = {s: history[s] for s in self.symbols if s in history}
        if not is_first_session(date, hist):
            self.diagnostics.append({
                "strategy": STRATEGY_ID, "strategy_version": STRATEGY_VERSION, "date": date, "rebalance": False, "symbol": None,
                "action": "HOLD", "reason": "non_rebalance_day"})
            return None
        feats = {s: features([c for _, c in hist[s]]) if s in hist else None for s in self.symbols}
        reasons = {s: (classify(f) if f else "no_history") for s, f in feats.items()}
        eligible = sorted((s for s in self.symbols if reasons[s] == "eligible"),
                          key=lambda s: (-feats[s]["momentum"], s))
        rank = {s: i + 1 for i, s in enumerate(eligible)}
        chosen = eligible[:PARAMS["max_positions"]]
        weights = size_weights({s: feats[s]["vol"] for s in chosen})
        exposure = sum(weights.values(), Decimal(0))
        for s in self.symbols:
            w, prev, f = weights.get(s, Decimal(0)), self._prev[s], feats[s]
            if w > prev:
                action = "BUY"       # opening or increasing the target weight
            elif w < prev:
                action = "SELL"      # reducing or closing the target weight
            elif w > 0:
                action = "HOLD"      # target weight unchanged and held
            else:
                action = "NO_TRADE"  # zero before and zero now
            self.diagnostics.append({
                "strategy": STRATEGY_ID, "strategy_version": STRATEGY_VERSION, "date": date, "rebalance": True, "symbol": s,
                "momentum": f and f["momentum"], "close": f and f["close"], "sma": f and f["sma"],
                "trend_ok": f and f["trend_ok"], "vol": f and f["vol"], "reason": reasons[s],
                "rank": rank.get(s), "selected": s in weights, "prev_weight": prev, "target_weight": w,
                "action": action, "exposure": exposure, "cash_weight": 1 - exposure})
        self._prev = {s: weights.get(s, Decimal(0)) for s in self.symbols}
        return {s: w for s, w in weights.items() if w > 0}  # {} = all cash

    def diagnostics_sha256(self):
        return ps.log_hash([STRATEGY_ID, STRATEGY_VERSION, dict(PARAMS), self.diagnostics])


def run_candidate(bars, symbols, initial_cash, costs, start=None, end=None):
    """Run the candidate through the simulator and return its full, hashed identity.

    candidate_sha256 = hash(identity), where identity binds: a digest of ALL supplied bars, the sorted universe,
    costs, initial cash, requested and effective date range, strategy id/version/parameters, simulator and evaluator
    schema versions, the diagnostics digest and the simulator log digest. Decimals are canonicalised.
    """
    strat = MomentumTrendV1(symbols)
    result = ps.run(bars, strat, initial_cash, costs, start, end)
    dh = strat.diagnostics_sha256()
    eq_dates = [d for d, _ in result["equity"]]
    identity = {
        "strategy": {"id": STRATEGY_ID, "version": STRATEGY_VERSION, "params": dict(PARAMS)},
        "sim_schema_version": ps.SIM_SCHEMA_VERSION,
        "eval_schema_version": ev.EVAL_SCHEMA_VERSION,
        "bars_sha256": ps.bars_digest(bars),
        "universe": list(strat.symbols),
        "costs": dict(result["costs"]),
        "initial_cash": result["initial_cash"],
        "range": {"requested": {"start": start, "end": end},
                  "effective": {"first": eq_dates[0], "last": eq_dates[-1], "sessions": len(eq_dates)}},
        "diagnostics_sha256": dh,
        "simulator_log_sha256": result["log_sha256"],
    }
    return {"result": result, "diagnostics": strat.diagnostics, "diagnostics_sha256": dh,
            "identity": identity, "candidate_sha256": ps.log_hash(identity)}
