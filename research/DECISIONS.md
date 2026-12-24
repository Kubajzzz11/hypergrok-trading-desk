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
- Research tests now run in the repository check: `scripts/check.sh` (the command CI runs) executes `python3 -m unittest discover -s research -p 'test_*.py'`. `.github/workflows/ci.yml` is unchanged. Registration is guarded by `research/test_ci_registration.py`.

## Issue #36 research-integrity pass (simulator `paper_sim_v2`, evaluator `evaluate_v3`, candidate `momentum_trend_v1.1`)

Synthetic fixtures only. No data, network, broker or credential was used. Every change below was made test-first.

### Execution truth (H1, M1, L8)
- Targets (strategy intent, `decisions`, diagnostics) are separate from realised holdings (`fills`, `snapshots`). Fills are never fed back into the strategy.
- Every fill logs `requested_shares`, `filled_shares` (equal to `shares`) and `partial`. An unaffordable buy is a `buy_unaffordable` event with `requested_shares`, `filled_shares` 0 and `reason`. A missing fill-day bar is a `skipped_missing_bar` event with `reason` and `filled_shares` 0. Sorted symbol order can still starve a later symbol of cash. That is logged, not hidden.
- `snapshots`: one per session, after the close mark: cash, shares, close used, market value, equity, realised weights, cash weight and `stale_close` symbols. They are part of `log_sha256`.
- Each decision has a `status`: `hold`, `order_pending` or `final_decision_not_filled`. A decision on the last run date can never fill (`filled: False`, plus the `final_decision_not_filled` event).
- `evaluate.reconcile(bars, result, costs=None)` rebuilds state from the bars, the logged decisions and the costs stored in the result, in a fixed precision-50 context (`evaluate_v3`). For each run date it derives the expected orders: the previous non-final `order_pending` decision's weights, that day's splits and dividends applied to the replayed holdings, open prices and open equity, and the whole-share rule (target shares = floor(weight x open equity / open); sells first, then buys capped by cash, sorted symbols). Logged fills (symbol, side, shares, requested and filled quantities, partial flag, `decided` link, price, fee, `cash_after`) and the `skipped_missing_bar`, `buy_unaffordable`, split, dividend and `final_decision_not_filled` events must equal that derivation exactly. Omitted, extra, duplicate or relabelled rows are rejected, as are unknown event types. Decisions must be one per run date with the exact keys, status and `filled` value, and valid weights (known symbols, finite, non-negative, sum <= 1). It also rejects a tampered equity curve, wrong ending cash or shares, and any snapshot whose full schema (exact keys, `close_used` incl. nulls, market value, `weights`, `cash_weight`, `stale_close`, date and order) differs from the recomputation. An explicit `costs` argument must equal the stored costs. A malformed result is rejected, not crashed on.
- Remaining limits of `reconcile`: decision weights are strategy intent and are only checked for validity and for consistency with the orders; a result whose weights AND all dependent fills, events, equity and snapshots were rewritten consistently passes reconcile and is caught only by comparing `log_sha256`/`candidate_sha256` with a trusted record. Stored costs and `initial_cash` are trusted unless an explicit `costs` is supplied or the identity is compared. The rule mirrors the simulator's documented rule, so a shared misreading of that rule would not be detected. No log schema change was needed (`paper_sim_v2` is unchanged).

### Run identity (H2, L5)
- `log_hash` canonicalises JSON (sorted keys, Decimals as exact plain text with trailing zeros removed, so `1.0` equals `1`) and rejects floats and unknown types.
- `candidate_sha256` is the hash of an `identity` record: bars digest (all supplied bars, sorted, all of open/close/dividend/split), sorted universe, costs, initial cash, requested and effective date range, strategy id/version/parameters, simulator and evaluator schema versions, diagnostics digest and simulator log digest.
- `momentum_trend_v1.1` is a semantic version bump over the code at 7b00e66 (action labels) and also covers every later change on this branch. Hashes from the Issue #35 branches are not reproducible. Parameters are unchanged from v1.

### Data quality (M4, M5)
- Sessions come from the union calendar of the universe's histories. On a rebalance a symbol needs a bar on the decision date and on every session of the last 253 union sessions. Otherwise it is excluded with `stale_last_bar`, `gapped_history`, or `insufficient_history` (short or new listing). A symbol becomes eligible only after a full window of real history.
- Limit: a session missing for every symbol in the universe is not in the union, so it is undetectable without an external exchange calendar. Not solved here, because that needs a data and licence decision.
- Universe: the fixed ETF list is a pre-registered research universe. It is not survivorship-free and not point-in-time. Listing-history and membership limits remain. Nothing here claims otherwise.

### Diagnostic semantics (M2, M3)
- Non-rebalance dates write one `NO_ORDER` row. `HOLD`, `BUY`, `SELL` and `NO_TRADE` appear only on rebalance rows, with `change_type` in `open | increase | reduce | close | unchanged`.
- BUY/SELL give the direction of the target weight only. They never prove a fill. The simulator restores target shares each rebalance, so a symbol with an unchanged target can trade after price drift (tested). The wording is in `momentum_trend.ACTION_SEMANTICS` and is hashed with the diagnostics.

### Remaining audit notes (L3, L4, L6, L7)
- L3: the strategy runs at precision 50 even when called outside `paper_sim.run`.
- L4: split-free symbols build history incrementally, value-identical to `split_adjusted_closes` (equivalence test with splits, gaps, late listings and a start date). A symbol with a split falls back to the reference function.
- L6: dividends are price-only for signals and paid to cash by the simulator, so signal returns understate total return. A total-return signal would be a new strategy version.
- L7: a start date in mid-month, with earlier bars supplied, does not rebalance on that date. The first rebalance is the next month's first session, because history before `start` still counts for the first-session rule. Without earlier bars, the first date counts as a first session (insufficient history, so all cash).
