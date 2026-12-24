# Daily multi-asset paper simulation: decision record (P0 + P1)

Status: synthetic fixtures only. Separate from the ETH engine, Stage 3 and Stage 4. Imports nothing from `scripts/`. Results are accounting demonstrations, not evidence of profitability or readiness.

## P0 decisions

- Universe (future scope only, nothing is collected now): 20 to 30 liquid US-listed ETFs, chosen by a rule fixed before any evaluation (for example average daily dollar volume and minimum listing age). The list is frozen and hashed before scoring.
- Survivorship caveat: a universe chosen from today's listings excludes funds that closed or merged, which biases results upward. A point-in-time universe is needed for any real claim, and it is not available here.
- Chronological evaluation: contiguous train, validation and holdout segments in date order, no shuffling (`chronological_split`). A decision on day t uses bars dated at or before t only.
- Holdout: scored once, after the strategy and costs are frozen. A strategy changed after seeing results is a new experiment with a fresh holdout.
- Costs: explicit `fee_bps` on notional, plus an adverse price adjustment of half the spread and `slippage_bps` on each side. Defaults are zero only in tests. Real runs must state sourced values.
- Execution: close-of-t decision, next-open fill, whole shares, long-only, no leverage, no shorting, no margin.
- Corporate actions: unadjusted prices. A split is applied at the start of its date (shares multiplied), then the dividend per post-split share is paid to cash. Fractional shares from a split are floored to whole shares and the remainder is paid as cash in lieu at that day's open, with no costs (a reverse split can leave zero shares). Taxes are not modelled. Strategies see split-adjusted closes.
- Missing data: a missing fill-day bar skips that order and logs it. Nothing is interpolated, and equity carries the last known close.
- Decision gates before any real-data use: separate maintainer approval for data source and licence, a frozen universe, sourced costs, and an independent review. None is granted here.

## Correctness fix pass (after P0/P1 review)

- Hold semantics: a strategy returns target weights (rebalanced at the next open; `{}` means all cash) or `None` (hold, no order). `equal_weight_hold` allocates once and then returns `None`, so it is true buy-and-hold. It is stateful: use a fresh instance per run. A skipped initial order is not retried.
- `reconcile` replays only the dates in `result["equity"]` (the run's start to end) and uses precision 50 like the simulator.
- Validation: split must be positive, dividend non-negative, all bar values finite, prices positive; costs finite and non-negative, `spread_bps/2 + slippage_bps` below 100%, `fee_bps` below 100%; initial cash and weights finite.

## P1 contents

- `research/paper_sim.py`: exact Decimal simulator, decision, fill and event logs, a SHA-256 over all logs, an equal-weight hold baseline and a long-only SMA trend rule.
- `research/evaluate.py`: reconciliation that replays fills and corporate actions from the logs alone, plus return, close-sampled drawdown and fees.
- `research/test_paper_sim.py`: hand-calculated cases for timing, no look-ahead, costs, splits and dividends, missing data, no leverage, deterministic replay and reconciliation.

## Limitations

- Daily bars only. No intraday gaps, halts, limit-up or limit-down, lot sizes or borrow.
- Open-price fills ignore market impact and queue position.
- Dividends use a single cash amount per share, with no withholding.
- Not registered in `scripts/check.sh`, because that change was not approved. Run with `python3 research/test_paper_sim.py`.
