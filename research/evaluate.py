"""Independent evaluation: recomputes state from logs only, never from simulator internals."""
from decimal import Decimal


def reconcile(bars, result):
    """Replay fills + corporate actions from the logs; return (ok, details)."""
    cash, sh = Decimal(result["initial_cash"]), {}
    fills = {}
    for f in result["fills"]:
        fills.setdefault(f["date"], []).append(f)
    for t in sorted({d for s in bars.values() for d in s}):
        for s in sorted(bars):
            b = bars[s].get(t)
            if b and sh.get(s, 0):
                sh[s] *= b.split
                cash += sh[s] * b.dividend
        for f in fills.get(t, []):
            n, gross = f["shares"], f["shares"] * f["price"]
            if f["side"] == "buy":
                cash -= gross + f["fee"]
                sh[f["symbol"]] = sh.get(f["symbol"], 0) + n
            else:
                cash += gross - f["fee"]
                sh[f["symbol"]] = sh.get(f["symbol"], 0) - n
            if cash < 0 or sh[f["symbol"]] < 0:
                return False, {"error": "negative cash or shares", "date": t}
    ok = cash == result["cash"] and all(sh.get(s, 0) == result["shares"][s] for s in result["shares"])
    return ok, {"cash": cash, "shares": sh}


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
