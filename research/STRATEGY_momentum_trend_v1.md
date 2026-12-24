# momentum_trend_v1: candidate strategy spec

Version: `momentum_trend_v1.1` (parameters frozen at v1; 1.1 is the behavioural/diagnostic version, see Diagnostics and hashes). Status: research candidate. Synthetic fixtures only. It is NOT a proven or profitable model, and nothing here is evidence of an edge. No real data was used, no parameter was searched or tuned, and no backtest is claimed. Code: `research/momentum_trend.py`. Tests: `research/test_momentum_trend.py`.

## Rationale

Cross-sectional 12-1 momentum with an absolute trend filter and volatility-aware sizing is a widely described rule family. It is chosen here for transparency and because it fits the simulator interface. Whether it works on any real universe is unknown and untested.

## Interface and timing

`strategy(date, history) -> {symbol: weight} | None`, called by `paper_sim.run` after each close. Orders fill at the next session's open (unchanged simulator). `None` means HOLD (no order). `{}` means all cash.

Inputs are split-adjusted closes dated at or before the decision date, for a universe fixed at construction. No later bar, universe change or corporate action is read.

## Rebalance rule

Rebalance on the first session of each calendar month, where "session" is any date present for at least one universe symbol. A date is the first session if no earlier date in the same `YYYY-MM` exists in the union of histories. Missing sessions move the rebalance to the next available date. On every other date the strategy returns `None`. A run that starts mid-month (earlier bars supplied) does not rebalance on its first date: history before `start` counts, so the first rebalance is the next month's first session. With no earlier bars, the first date is a first session. Dates must be ISO `YYYY-MM-DD`.

## Features (n = number of closes up to and including the decision close c[n-1])

- Momentum = c[n-1-21] / c[n-1-252] - 1. Needs n >= 253. The last 21 sessions are skipped.
- Trend: c[n-1] > mean(c[n-200 .. n-1]) (200 sessions, including the decision close).
- Volatility: sample standard deviation (divisor 19) of the last 20 simple daily returns c[i]/c[i-1] - 1.

## Eligibility, selection, sizing

- Data quality first. The calendar is the union of session dates in the universe's histories. The lookback window is the last 253 union sessions. A symbol needs a bar on every one, including the decision date. Reasons: `no_history`, `insufficient_history` (union calendar too short, or sessions missing only before the symbol's first bar), `stale_last_bar` (no bar on the decision date), `gapped_history` (a missing session after its first bar). A session missing for every symbol cannot be detected.
- Then eligible if momentum > 0, trend holds and volatility > 0. Full reason order: `no_history`, `insufficient_history`, `stale_last_bar`, `gapped_history`, `momentum_not_positive`, `below_trend`, `vol_zero`, `eligible`.
- Rank eligible symbols by momentum descending, ties by symbol ascending. Hold at most 3.
- Weight of each selected symbol = min(0.40, (1/vol_i) / sum_j(1/vol_j)), rounded DOWN to 1e-8. Capped excess is not redistributed. It stays in cash, as does any rounding remainder. One qualifier therefore gets 0.40 and 60% cash. No qualifiers means all cash.

## Frozen parameters (version 1)

lookback 252, skip 21, SMA 200, vol window 20, max positions 3, per-asset cap 0.40, weight quantum 1e-8. They were chosen before any evaluation and are not tuned to fixtures. Any change creates `momentum_trend_v2`.

## Diagnostics and hashes

Each rebalance writes one row per universe symbol: date, symbol, momentum, close, SMA, trend status, volatility, eligibility reason, last bar date, missing sessions, rank, selected, previous and target weight, `action`, `change_type`, exposure and cash weight. Each non-rebalance date writes one `NO_ORDER` row (`non_rebalance_day`, no symbol).

`action` compares the new target weight with the strategy's own previous target: BUY when higher, SELL when lower, HOLD when equal and above zero, NO_TRADE when both are zero. `change_type` is `open`, `increase`, `reduce`, `close` or `unchanged`. These describe the target weight only and never prove a fill. Orders fill at the next open and can be partial or skipped. The simulator also restores target shares after price drift, so a symbol with an unchanged target can still trade. A decision on the last run date is never filled. Realised holdings are in the simulator `fills` and `snapshots`.

`diagnostics_sha256` hashes strategy id, version, parameters, the action semantics text and all rows. `candidate_sha256` hashes an `identity` record that binds the digest of all supplied bars, the sorted universe, costs, initial cash, requested and effective date range, strategy id/version/parameters, simulator and evaluator schema versions, the diagnostics digest and the simulator log digest. Decimals are canonicalised (`1.0` equals `1`). `momentum_trend_v1.1` replaces the action semantics of 7b00e66 and includes the later eligibility and diagnostic changes on this branch.

## Corporate actions

- Splits: `split_adjusted_closes(bars, s, t)` only divides earlier closes by splits dated at or before `t`. It does not use later bars, so there is no future split leakage (tested). A split dated on the decision date is known on that date and is applied.
- Adjusted history for a given date can differ between decision dates after a split. That is expected and point-in-time correct.
- Dividends: signals are price-only (no dividend adjustment). The simulator still pays dividends to cash. Momentum and the trend filter therefore ignore dividend yield, which understates the total return of high-yield ETFs in the signal. This is intentional for v1.x. A total-return signal needs a new strategy version.

## Known failure modes and limits

- Momentum crashes and sharp reversals, whipsaw around the SMA, and monthly rebalancing lag.
- Inverse-vol sizing uses a short 20-day window and can overweight assets that are calm just before a shock.
- The 252-session lookback needs over a year of history before any decision.
- The universe fixed at construction (20 to 30 liquid ETFs per `DECISIONS.md`; no list is frozen in this repository) is a pre-registered research universe, not a survivorship-free or point-in-time one. It carries survivorship and listing-history bias (see `DECISIONS.md`). A symbol is eligible only after a full window of real sessions.
- Daily bars, open fills, whole shares, no taxes, no market impact, no halts.
- Passing synthetic tests shows the code does what this spec says, not that the rule makes money.

## Before any real-data use

Separate maintainer approval for data source and licence, a frozen point-in-time universe, sourced costs, a chronological train/validation/holdout split, and independent review. None is granted here.
