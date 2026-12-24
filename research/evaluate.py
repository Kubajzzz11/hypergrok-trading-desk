"""Independent evaluation: recomputes state from logs only, never from simulator internals."""
from decimal import (Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_FLOOR, ROUND_HALF_EVEN,
                     localcontext)


EVAL_SCHEMA_VERSION = "evaluate_v3"  # v3: orders derived from decisions, full snapshot schema recompute (v2: strict reconcile)
BPS = Decimal(10000)


def reconcile(bars, result, costs=None):
    """Independently replay decisions, orders and corporate actions from the logs and the bars; return (ok, details).

    details["errors"] lists every mismatch. For each run date the pending order set is DERIVED, not trusted: the
    previous decision's weights, that day's corporate actions applied to the replayed holdings, the open prices and
    the whole-share rule give the expected sells, buys, requested quantities, partial fills, unaffordable skips and
    missing-bar skips; the logged fills and events must equal them exactly (no extra, omitted or duplicate rows).
    Also checked: decision log shape/status/weights, fill price/fee/ref_open against the bars and the costs stored in
    the result (an explicit `costs` must equal them), the full close equity curve, the complete snapshot schema, and
    ending cash/shares. Deterministic: a fixed precision-50 context, whatever the ambient one.
    Not verified: decision weights themselves (strategy intent) can only be checked for consistency with the orders;
    the digest of the log (`log_sha256`) and the stored costs are bound by the candidate identity, not here.
    """
    ctx = Context(prec=50, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                  traps=[InvalidOperation, DivisionByZero, Overflow])  # fixed: independent of the ambient context
    with localcontext(ctx):
        try:
            return _reconcile(bars, result, costs)
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError, IndexError) as exc:
            return False, {"cash": None, "shares": {}, "errors": [f"malformed result: {type(exc).__name__}: {exc}"]}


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


DECISION_KEYS = {"date", "weights", "status", "filled"}


def _check_decisions(decisions, run_dates, bars, errors):
    """Validate the decision log against the run calendar; return the usable pending weights per run date.

    Result[i] is the validated weights dict if the decision on run_dates[i] is a non-final `order_pending`, else None.
    """
    pend = [None] * len(run_dates)
    if not isinstance(decisions, list) or len(decisions) != len(run_dates):
        errors.append("decisions: one decision per run date is required")
        return pend
    for i, (t, d) in enumerate(zip(run_dates, decisions)):
        final = i == len(run_dates) - 1
        tag = f"decisions: {t}"
        if not isinstance(d, dict) or set(d) != DECISION_KEYS:
            errors.append(f"{tag}: record must have exactly the keys {sorted(DECISION_KEYS)}"); continue
        if d["date"] != t:
            errors.append(f"{tag}: decision date does not match the run date"); continue
        w = d["weights"]
        status = "final_decision_not_filled" if final else ("hold" if w is None else "order_pending")
        if d["status"] != status or d["filled"] != (False if final else None):
            errors.append(f"{tag}: status/filled must be {status!r}/{False if final else None!r}"); continue
        if w is None:
            continue
        bad = (not isinstance(w, dict) or any(s not in bars for s in w)
               or any(not isinstance(v, Decimal) or not v.is_finite() or v < 0 for v in w.values())
               or sum(w.values(), Decimal(0)) > 1)
        if bad:
            errors.append(f"{tag}: invalid decision weights (known symbols, finite Decimal >= 0, sum <= 1)")
            continue
        if not final:
            pend[i] = w
    return pend


def _derive_orders(t, weights, dd, bars, symbols, cash, sh, last_close, fee, adj):
    """Expected fills/events on `t` for the previous decision `weights` (decided on `dd`), from the replayed state.

    Returns (cash, fills, skipped, unaffordable); mutates `sh`. Mirrors the documented whole-share rule: target shares
    = floor(weight * open equity / open); sells first, then buys capped by cash; sorted symbols.
    """
    opens = {s: bars[s][t].open for s in symbols if t in bars[s]}
    skipped = [{"date": t, "symbol": s, "event": "skipped_missing_bar", "reason": "no_bar_on_fill_date",
                "requested_shares": None, "filled_shares": Decimal(0)}
               for s in sorted(set(weights) | {x for x in symbols if sh.get(x, 0) > 0})
               if s not in opens and (weights.get(s, 0) > 0 or sh.get(s, 0) > 0)]
    eq_open = cash + sum((sh.get(s, 0) * (opens.get(s) or last_close.get(s, 0)) for s in symbols), Decimal(0))
    target = {s: (weights.get(s, Decimal(0)) * eq_open / opens[s]).to_integral_value(rounding=ROUND_FLOOR)
              for s in symbols if s in opens}
    fills, unaffordable = [], []
    for side in ("sell", "buy"):
        for s in sorted(target):
            delta = target[s] - sh.get(s, 0)
            if side == "sell" and delta < 0:
                n = requested = -delta
                px = opens[s] * (1 - adj)
                f = n * px * fee
                cash += n * px - f
                sh[s] = sh.get(s, 0) - n
            elif side == "buy" and delta > 0:
                px = opens[s] * (1 + adj)
                requested = delta
                n = min(delta, (cash / (px * (1 + fee))).to_integral_value(rounding=ROUND_FLOOR))
                if n <= 0:
                    unaffordable.append({"date": t, "symbol": s, "event": "buy_unaffordable",
                                         "reason": "insufficient_cash", "requested_shares": delta,
                                         "filled_shares": Decimal(0)})
                    continue
                f = n * px * fee
                cash -= n * px + f
                sh[s] = sh.get(s, 0) + n
            else:
                continue
            fills.append({"date": t, "symbol": s, "side": side, "shares": n, "ref_open": opens[s], "price": px,
                          "fee": f, "cash_after": cash, "decided": dd, "requested_shares": requested,
                          "filled_shares": n, "partial": n < requested})
    return cash, fills, skipped, unaffordable


def _reconcile(bars, result, costs):
    errors = []
    rates = _costs(result, costs, errors)
    fee_rate, adj = rates if rates else (Decimal(0), Decimal(0))
    run_dates = [d for d, _ in result["equity"]]
    run_set = set(run_dates)
    if not run_dates:
        return False, {"errors": errors + ["empty equity curve"], "cash": None, "shares": {}}
    symbols = sorted(bars)
    calendar = sorted({d for s in bars.values() for d in s if run_dates[0] <= d <= run_dates[-1]})
    if run_dates != calendar:
        errors.append("equity dates are not the run calendar of the bars")
    cash, sh, last_close = Decimal(result["initial_cash"]), {}, {}
    logged = {}
    for f in result["fills"]:
        _check_fill(f, bars, run_set, fee_rate, adj, errors)  # field-level diagnostics; state comes from derivation
        logged.setdefault(f.get("date"), []).append(f)
    for d in sorted(set(logged) - run_set, key=str):
        errors.append(f"fills dated {d} are outside the run and do not match derived orders")
    snaps = result.get("snapshots", [])
    if [x.get("date") for x in snaps] != run_dates:
        errors.append("snapshot dates are not the run dates in order")
    pend = _check_decisions(result.get("decisions"), run_dates, bars, errors)
    exp = {k: [] for k in ("split", "dividend", "skipped_missing_bar", "buy_unaffordable",
                           "final_decision_not_filled")}
    for i, t in enumerate(run_dates):
        for s in symbols:
            b = bars[s].get(t)
            if b and sh.get(s, 0):
                if b.split != 1:
                    new = sh[s] * b.split
                    whole = new.to_integral_value(rounding=ROUND_FLOOR)
                    lieu = (new - whole) * b.open
                    cash += lieu
                    sh[s] = whole
                    exp["split"].append({"date": t, "symbol": s, "event": "split", "ratio": b.split,
                                         "shares_after": whole, "cash_in_lieu": lieu})
                if b.dividend and sh[s] > 0:
                    amt = sh[s] * b.dividend
                    cash += amt
                    exp["dividend"].append({"date": t, "symbol": s, "event": "dividend", "amount": amt,
                                            "cash_after": cash})
        want = []
        if i > 0 and pend[i - 1] is not None:
            cash, want, skipped, unaff = _derive_orders(t, pend[i - 1], run_dates[i - 1], bars, symbols, cash, sh,
                                                        last_close, fee_rate, adj)
            exp["skipped_missing_bar"] += skipped
            exp["buy_unaffordable"] += unaff
        got = logged.get(t, [])
        if got != want:
            errors.append(f"fills on {t} do not match derived orders "
                          f"(expected {[(f['symbol'], f['side'], str(f['shares']), str(f['requested_shares'])) for f in want]})")
        if len(got) == len(want) and any(g.get("cash_after") != w["cash_after"] for g, w in zip(got, want)):
            errors.append(f"fills on {t}: cash_after does not match replay")
        if cash < 0 or any(v < 0 for v in sh.values()):
            errors.append(f"negative cash or shares on {t}")
        for s in symbols:
            if t in bars[s]:
                last_close[s] = bars[s][t].close
        eq = cash + sum((sh.get(s, 0) * last_close.get(s, 0) for s in symbols), Decimal(0))
        if result["equity"][i][1] != eq:
            errors.append(f"equity on {t} does not match recomputed equity")
        if i < len(snaps) and snaps[i] != _expected_snapshot(t, bars, cash, sh, last_close, eq):
            errors.append(f"snapshot on {t} does not match replay (full schema recomputed)")
        if i == len(run_dates) - 1:
            exp["final_decision_not_filled"].append({"date": t, "event": "final_decision_not_filled"})
    got_ev = {k: [] for k in exp}
    for e in result["events"]:
        if e.get("event") in got_ev:
            got_ev[e["event"]].append(e)
        else:
            errors.append(f"unknown event type in the event log: {e.get('event')!r}")
    for k, label in (("split", "replayed splits"), ("dividend", "replayed dividends")):
        if got_ev[k] != exp[k]:
            errors.append(f"{k} event log does not match {label}")
    for k in ("skipped_missing_bar", "buy_unaffordable", "final_decision_not_filled"):
        if got_ev[k] != exp[k]:
            errors.append(f"{k} event log does not match derived orders")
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
