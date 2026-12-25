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

## Experiment protocol: benchmark and ablation harness (`research/experiment.py`, `experiment_v1`)

Preparation only. Synthetic fixtures validate mechanics (fairness, reconciliation, identity, holdout handling). They say nothing about profitability, and no number the harness prints is evidence of an edge. No data, network, broker or credential was used, and nothing is tuned, searched or ranked.

### Predeclared strategies (fixed order, fixed ids and versions)
1. `equal_weight_hold` / `equal_weight_hold_v1`: the existing `paper_sim.equal_weight_hold`, 1/N on the first decision, then no order.
2. `momentum_top3_equal_nofilter` / `..._v1` (new): 12-1 momentum, long-only, top 3, no SMA filter.
3. `momentum_top3_equal_sma200` / `..._v1` (new): the same plus the SMA200 trend filter.
4. `momentum_trend_v1` / `momentum_trend_v1.1`: the frozen candidate, unmodified (inverse-vol sizing, 40% per-asset cap). A test checks that its log and diagnostics digests equal `momentum_trend.run_candidate`.

Strategies 2 and 3 reuse `momentum_trend.features`, `data_quality` and `is_first_session` and the candidate's frozen parameters (253-close window, monthly first-session rebalance, 3 positions). Eligibility: complete data window and momentum > 0. Strategy 3 also needs close > SMA200. Weights: every selected symbol gets floor(1/3, 1e-8) = 0.33333333, and with fewer than three qualifiers the remainder stays cash (not redistributed), as in v1.1. The volatility requirement is not applied because volatility is not used for sizing. So 2 vs 3 isolates the SMA filter, and 3 vs 4 isolates the sizing rule (equal 1/3 vs inverse-vol with cap), apart from the v1.1 `vol_zero` exclusion. Strategy 1 is a different kind of baseline (no signal, no rebalance). Comparisons are descriptive; no strategy is a tuned variant of another.

### Fairness guarantees
- One shared `bars`, sorted universe, initial cash, optional start/end and caller-supplied cost ladder for every run. The harness recomputes the expected calendar from the bars and rejects (`FairnessError`) any run whose dates, initial cash or stored costs differ, and any run during which the input bars changed (bars digest before and after).
- The cost ladder is an explicit `{name: Costs}` argument. Nothing is assumed about realistic costs. Tests use a zero and a nonzero synthetic scenario only.
- Every run goes through `evaluate.reconcile(bars, result, costs)` (`evaluate_v3`). One failure raises `ReconcileError` and no result is returned (fail closed).
- Ordering never matters: bars, scenarios and specs are sorted. Results are ordered by (strategy id, scenario name), never by performance.

### Metrics (`period_metrics`, all from the simulator logs, Decimal)
- `net_return` = equity(last)/reference - 1, after fees, spread and slippage. `max_drawdown_close_sampled`: running peak starts at the reference equity, sampled at closes.
- `fees_paid` = sum of explicit fees. `price_impact_cost` = sum(shares x |fill price - ref_open|), the spread and slippage paid versus the open (exact from the log).
- `fills`, `buys`, `sells`, `partial_fills`, `buy_unaffordable`, `skipped_missing_bar`, `final_decisions_not_filled`.
- `notional_traded` = sum(shares x fill price), both sides. `turnover_two_sided_vs_mean_equity` = notional / mean close equity of the period (halve for one-way).
- Exposure = 1 - cash_weight per close snapshot: mean, min, max, sessions fully in cash; holdings count mean and max. If a snapshot has a null cash weight these are `None` with a reason, not approximated.
- Not computed, and labelled in `unavailable_metrics`: `gross_return`, `annualized_return`, `risk_adjusted_ratios`, `benchmark_relative` (per run; see Paired comparisons for the period differences), `per_trade_pnl`, `intraday_drawdown`, `total_return_with_dividend_signals`. Reason: the logs or conventions needed do not exist, and no proxy was invented.

### Partitions and holdout safeguards
- Chronological, contiguous train / validation / holdout blocks of the effective run calendar (default 0.5 / 0.25 / 0.25, caller-overridable, never shuffled, each non-empty). Each (strategy, scenario) is one continuous run. A period's metrics are a slice of it, starting from the prior period's closing equity, so the period returns chain to the full-range return (tested).
- Results put train and validation under `development`, and the holdout and full range under `report_only`. `development_view(result)` drops everything holdout-dependent, including every run, bars, log and experiment digest (`run_sha256` binds full-range bars and logs, so it changes with the holdout); the whole view is tested equal under holdout price changes. Full identities stay in the full report. The module has no ranking, selection, tuning or optimisation function (a test inspects its public names and the `run_experiment` signature), and strategy specs are fixed inputs that nothing feeds back into.
- Development metrics do not depend on holdout bars (tested by rewriting every holdout price and comparing). The holdout bars change the experiment identity, not the development numbers.
- Point-in-time: every strategy call goes through a guard that rejects any history that is not strictly ascending and dated at or before the decision date (`LookAheadError`). Automatically, for each strategy, the decisions through the validation end are re-run on bars truncated there and must be identical. Limits: the guard and truncation check see the simulator's inputs only. A strategy that reads data through a global or closure is not detectable here. A one-session value leak shows only in decisions within that horizon of the cut (a rebalance date for the monthly rules). Predeclared strategies are reviewed code, and `test_experiment_partitions.py` also checks each of them against truncated bars directly.

### Identity
`experiment_sha256` = canonical hash of: simulator, evaluator and experiment schema versions, bars digest, sorted universe, initial cash, requested and effective range, partition fractions and period bounds, cost ladder, strategy ids/versions/parameters, and every run's `run_sha256`. Each `run_sha256` binds the same inputs plus that run's diagnostics digest and simulator log digest. Decimal spelling and input ordering do not change it (tested), and any change to a bar (including an unheld dividend), cash, a cost, a name, a range, a partition, a version or a parameter does.

### Limitations
- Synthetic fixtures only. Real-data behaviour, costs, survivorship and listing-history limits (see Data quality above) are unchanged and unresolved.
- Period metrics from a single continuous run depend on the path before the period (positions carry over). They are not independent samples.
- With the default fractions and a short calendar the train block can be entirely warm-up (all cash). That is a property of the 253-close window, not a result.
- No annualisation or risk-adjusted figure exists. The paired comparisons below report differences only; judging them needs the pre-registered decision rule template below, whose thresholds are not set.
- The harness does not prove the evaluator's own rule is right (see the `reconcile` limits above).

### Paired comparisons (`comparisons` in the result)
Predeclared (candidate vs baseline) pairs, in `COMPARISON_PAIRS`: `momentum_top3_equal_nofilter`, `momentum_top3_equal_sma200` and `momentum_trend_v1` each vs `equal_weight_hold`, and `momentum_top3_equal_sma200` vs `momentum_top3_equal_nofilter` (isolates the SMA filter). For every cost scenario and each period (train, validation, holdout, full range), both runs come from the same scenario, bars and period dates (`ComparisonError` otherwise; there is no cross-scenario comparison). Differences are always candidate minus baseline:
- `net_return_diff_pp` = (net_return_c - net_return_b) x 100 (percentage points); `end_equity_diff` in currency; `max_drawdown_diff_pp` = (mdd_c - mdd_b) x 100 (positive = deeper close-sampled drawdown); `fees_diff`; `turnover_diff` (two-sided notional / mean equity, as defined above); `exposure_mean_diff_pp` = (exposure_mean_c - exposure_mean_b) x 100.
- Each run keeps its own path-continuous start equity for a period (prior period's closing equity), and both are reported (`candidate_start_equity`, `baseline_start_equity`). Return differences are per period; for validation and holdout `end_equity_diff` therefore also carries the earlier path. Period results are not independent samples.
- A difference is `None` with a reason in `unavailable` if either input is `None` (for example exposure with a null cash weight, or turnover with zero mean equity). Nothing is approximated.
- If a pair's candidate is in the experiment but its baseline is not, the pair is listed in `comparisons_unavailable` with a reason; no baseline is substituted. A pair whose candidate is absent is not reported.
- Output is sorted by (candidate, baseline, scenario), never by performance. There is no ranking, winner, selection or tuning API (a test inspects the public names and output text). Every entry has a `comparison_sha256`, and all of them are bound into `experiment_sha256` through `identity.comparisons`.
- Holdout discipline: train and validation comparisons sit under `development`, holdout and full range under `report_only`. `development_view` includes only the development comparisons. Tests rewrite holdout bars: development comparisons stay identical, while holdout comparisons and the experiment identity change.

### Pre-registration template for real historical results (not yet filled in; no real data exists)
A maintainer must fill and freeze this before any real-data run. Every threshold below is a placeholder and no pass or fail may be claimed without it.
- Data source, licence basis (free-only), universe and its survivorship limits, cost ladder (transparent, caller-supplied), date range, partition fractions and cost scenarios: `TBD — maintainer pre-registration required`.
- Primary comparison: net return vs equal-weight buy-and-hold (`equal_weight_hold`) after the same cost assumptions, for `momentum_trend_v1` and the other momentum variants, per cost scenario.
- Secondary comparisons: SMA filter ablation (`sma200` vs `nofilter`), max drawdown, turnover, exposure, fees, and stability across time blocks and across cost scenarios.
- Required evidence before any positive conclusion: the holdout is opened exactly once, only after every decision, parameter and threshold is frozen; enough observations and trades (minimum count: `TBD — maintainer pre-registration required`); robustness across periods and assets (not one asset or one block); sensitivity across a transparent cost ladder.
- Explicit reject conditions (each threshold `TBD — maintainer pre-registration required`): material underperformance vs the passive baseline; excessive drawdown; excessive turnover; unstable results across blocks or assets; performance that disappears under modest costs.
- Thresholds: net-return margin, drawdown limit, turnover limit, minimum trades, stability criterion, cost-ladder levels: all `TBD — maintainer pre-registration required`.
- Synthetic tests validate mechanics only. They cannot establish a strategy edge, and no output of this repository so far is evidence of profitability.
