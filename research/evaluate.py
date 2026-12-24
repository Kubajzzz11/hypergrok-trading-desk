"""Independent evaluation: recomputes state from logs only, never from simulator internals."""
from decimal import Decimal, ROUND_FLOOR, localcontext


EVAL_SCHEMA_VERSION = "evaluate_v2"  # v2: strict reconcile (fills vs bars and stored costs, equity/snapshot recompute)
BPS = Decimal(10000)


def reconcile(bars, result, costs=None):
    """Independently replay fills + corporate actions from the logs and the bars; return (ok, details).

    details["errors"] lists every mismatch. Checks: each fill's date/symbol/side/bar/ref_open/price/fee/quantities
    against the bars and the costs stored in the result (an explicit `costs` must equal them), corporate-action
    events, cash_after, the full close equity curve, per-session snapshots and the ending cash/shares.
    Bounded to the dates in result["equity"] and uses the simulator's precision (50).
    Not verified: that requested_shares equals the target implied by the strategy weights (only internal consistency).
    """
    with localcontext() as ctx:
        ctx.prec = 50
        return _reconcile(bars, result, costs)


def _costs(result, costs, errors):
    stored = result.get("costs")
    if not stored:
        errors.append("result has no stored costs")
        return None
    fee, spread, slip = (Decimal(stored[k]) for k in ("fee_bps", "spread_bps", "slippage_bps"))
    if costs is not None and (Decimal(costs.fee_bps), Decimal(costs.spread_bps), Decimal(costs.slippage_bps)) != (fee, spread, slip):
        errors.append("costs differ from the costs stored in the result")
    return fee / BPS, (spread / 2 + slip) / BPS


def _check_fill(f, bars, run_set, fee_rate, adj, errors):
    """Validate one fill record; return True if it can be replayed."""
    tag = f"fill {f.get('date')} {f.get('symbol')} {f.get('side')}"
    ok = True
    if f.get("date") not in run_set:
        errors.append(f"{tag}: date outside run dates"); ok = False
    if f.get("symbol") not in bars:
        errors.append(f"{tag}: unknown symbol"); ok = False
    if f.get("side") not in ("buy", "sell"):
        errors.append(f"{tag}: invalid side"); ok = False
    if not ok:
        return False
    b = bars[f["symbol"]].get(f["date"])
    if b is None:
        errors.append(f"{tag}: no bar on the fill date"); return False
    n = f["shares"]
    if n <= 0:
        errors.append(f"{tag}: shares must be positive")
    elif n != n.to_integral_value():
        errors.append(f"{tag}: shares must be whole")
    if f["ref_open"] != b.open:
        errors.append(f"{tag}: ref_open does not match the bar open")
    px = b.open * (1 + adj) if f["side"] == "buy" else b.open * (1 - adj)
    if f["price"] != px:
        errors.append(f"{tag}: price does not match open and stored costs")
    if f["fee"] != n * f["price"] * fee_rate:
        errors.append(f"{tag}: fee does not match notional and stored costs")
    if f.get("filled_shares") != n:
        errors.append(f"{tag}: filled_shares must equal shares")
    req = f.get("requested_shares")
    if req is None or req < n:
        errors.append(f"{tag}: requested_shares must be at least the filled shares")
    elif f.get("partial") != (n < req):
        errors.append(f"{tag}: partial flag inconsistent with requested_shares and shares")
    if f.get("decided") not in run_set or f.get("decided") >= f["date"]:
        errors.append(f"{tag}: decided date must be an earlier run date")
    return True


def _expected_snapshot(t, bars, cash, sh, last_close, eq):
    """The full snapshot schema from replayed state and the bars only: exact keys, nulls and stale list included."""
    syms = sorted(bars)
    mv = {s: sh.get(s, 0) * last_close.get(s, 0) for s in syms}
    return {"date": t, "cash": cash, "shares": {s: sh.get(s, 0) for s in syms},
            "close_used": {s: last_close.get(s) for s in syms}, "market_value": mv, "equity": eq,
            "weights": {s: (mv[s] / eq if eq else None) for s in syms},
            "cash_weight": cash / eq if eq else None,
            "stale_close": [s for s in syms if sh.get(s, 0) > 0 and t not in bars[s]]}


def _reconcile(bars, result, costs):
    errors = []
    rates = _costs(result, costs, errors)
    fee_rate, adj = rates if rates else (Decimal(0), Decimal(0))
    run_dates = [d for d, _ in result["equity"]]
    run_set = set(run_dates)
    if not run_dates:
        return False, {"errors": errors + ["empty equity curve"], "cash": None, "shares": {}}
    calendar = sorted({d for s in bars.values() for d in s if run_dates[0] <= d <= run_dates[-1]})
    if run_dates != calendar:
        errors.append("equity dates are not the run calendar of the bars")
    cash, sh, last_close = Decimal(result["initial_cash"]), {}, {}
    fills = {}
    for f in result["fills"]:
        if _check_fill(f, bars, run_set, fee_rate, adj, errors):
            fills.setdefault(f["date"], []).append(f)
    snaps = result.get("snapshots", [])
    if [x.get("date") for x in snaps] != run_dates:
        errors.append("snapshot dates are not the run dates in order")
    ev_split, ev_div, got_split, got_div = [], [], [], []
    for e in result["events"]:
        if e.get("event") == "split":
            got_split.append((e["date"], e["symbol"], e["ratio"], e["shares_after"], e["cash_in_lieu"]))
        elif e.get("event") == "dividend":
            got_div.append((e["date"], e["symbol"], e["amount"], e["cash_after"]))
    for i, t in enumerate(run_dates):
        for s in sorted(bars):
            b = bars[s].get(t)
            if b and sh.get(s, 0):
                if b.split != 1:
                    new = sh[s] * b.split
                    whole = new.to_integral_value(rounding=ROUND_FLOOR)
                    lieu = (new - whole) * b.open
                    cash += lieu
                    sh[s] = whole
                    ev_split.append((t, s, b.split, whole, lieu))
                if b.dividend and sh[s] > 0:
                    amt = sh[s] * b.dividend
                    cash += amt
                    ev_div.append((t, s, amt, cash))
        for f in fills.get(t, []):
            n, gross = f["shares"], f["shares"] * f["price"]
            if f["side"] == "buy":
                cash -= gross + f["fee"]
                sh[f["symbol"]] = sh.get(f["symbol"], 0) + n
            else:
                cash += gross - f["fee"]
                sh[f["symbol"]] = sh.get(f["symbol"], 0) - n
            if cash < 0 or sh[f["symbol"]] < 0:
                errors.append(f"negative cash or shares on {t}")
            if f["cash_after"] != cash:
                errors.append(f"fill {t} {f['symbol']}: cash_after does not match replay")
        for s in bars:
            if t in bars[s]:
                last_close[s] = bars[s][t].close
        eq = cash + sum((sh.get(s, 0) * last_close.get(s, 0) for s in sorted(bars)), Decimal(0))
        if result["equity"][i][1] != eq:
            errors.append(f"equity on {t} does not match recomputed equity")
        if i < len(snaps) and snaps[i] != _expected_snapshot(t, bars, cash, sh, last_close, eq):
            errors.append(f"snapshot on {t} does not match replay (full schema recomputed)")
    if ev_split != got_split:
        errors.append("split event log does not match replayed splits")
    if ev_div != got_div:
        errors.append("dividend event log does not match replayed dividends")
    if cash != result["cash"]:
        errors.append("ending cash does not match replay")
    if any(sh.get(s, 0) != result["shares"].get(s, 0) for s in set(sh) | set(result["shares"])):
        errors.append("ending shares do not match replay")
    return not errors, {"cash": cash, "shares": sh, "errors": errors}


def metrics(result):
    eq = [e for _, e in result["equity"]]
    peak, mdd = result["initial_cash"], Decimal(0)
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak)
    return {
        "total_return": eq[-1] / result["initial_cash"] - 1,
        "max_drawdown_close_sampled": mdd,
        "fees_paid": sum((f["fee"] for f in result["fills"]), Decimal(0)),
        "fills": len(result["fills"]),
        "note": "synthetic result; not evidence of profitability",
    }
