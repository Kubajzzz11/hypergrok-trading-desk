# momentum_trend_v1: candidate strategy spec

Status: research candidate. Synthetic fixtures only. It is NOT a proven or profitable model, and nothing here is evidence of an edge. No real data was used, no parameter was searched or tuned, and no backtest is claimed. Code: `research/momentum_trend.py`. Tests: `research/test_momentum_trend.py`.

## Rationale

Cross-sectional 12-1 momentum with an absolute trend filter and volatility-aware sizing is a widely described rule family. It is chosen here for transparency and because it fits the simulator interface. Whether it works on any real universe is unknown and untested.

## Interface and timing

`strategy(date, history) -> {symbol: weight} | None`, called by `paper_sim.run` after each close. Orders fill at the next session's open (unchanged simulator). `None` means HOLD (no order). `{}` means all cash.

Inputs are split-adjusted closes dated at or before the decision date, for a universe fixed at construction. No later bar, universe change or corporate action is read.

## Rebalance rule

Rebalance on the first session of each calendar month, where "session" is any date present for at least one universe symbol. A date is the first session if no earlier date in the same `YYYY-MM` exists in the union of histories. Missing sessions move the rebalance to the next available date. On every other date the strategy returns `None`. Dates must be ISO `YYYY-MM-DD`.

## Features (n = number of closes up to and including the decision close c[n-1])

- Momentum = c[n-1-21] / c[n-1-252] - 1. Needs n >= 253. The last 21 sessions are skipped.
- Trend: c[n-1] > mean(c[n-200 .. n-1]) (200 sessions, including the decision close).
- Volatility: sample standard deviation (divisor 19) of the last 20 simple daily returns c[i]/c[i-1] - 1.

## Eligibility, selection, sizing

- Eligible if momentum > 0, trend holds and volatility > 0. Reasons, in priority order: `no_history`, `insufficient_history`, `momentum_not_positive`, `below_trend`, `vol_zero`, `eligible`.
- Rank eligible symbols by momentum descending, ties by symbol ascending. Hold at most 3.
- Weight of each selected symbol = min(0.40, (1/vol_i) / sum_j(1/vol_j)), rounded DOWN to 1e-8. Capped excess is not redistributed. It stays in cash, as does any rounding remainder. One qualifier therefore gets 0.40 and 60% cash. No qualifiers means all cash.

## Frozen parameters (version 1)

lookback 252, skip 21, SMA 200, vol window 20, max positions 3, per-asset cap 0.40, weight quantum 1e-8. They were chosen before any evaluation and are not tuned to fixtures. Any change creates `momentum_trend_v2`.

## Diagnostics and hashes

Each rebalance writes one row per universe symbol: date, symbol, momentum, close, SMA, trend status, volatility, eligibility reason, rank, selected, previous and target weight, action, exposure and cash weight. Each non-rebalance date writes one `HOLD` row (`non_rebalance_day`).

Actions compare the new target weight with the strategy's own previous target weight: BUY when target > previous (opening or increasing), SELL when target < previous (reducing or closing), HOLD when target == previous > 0, NO_TRADE when both are zero. A non-rebalance date writes a single HOLD row (no order, `None`). They are not realised fills. A skipped or unaffordable fill can make realised holdings differ.

`diagnostics_sha256` hashes the strategy id, parameters and all rows. `candidate_sha256` binds it to the simulator's `log_sha256`. The simulator's own API and log hash are unchanged.

## Corporate actions

- Splits: `split_adjusted_closes(bars, s, t)` only divides earlier closes by splits dated at or before `t`. It does not use later bars, so there is no future split leakage (tested). A split dated on the decision date is known on that date and is applied.
- Adjusted history for a given date can differ between decision dates after a split. That is expected and point-in-time correct.
- Dividends: signals are price-only (no dividend adjustment). The simulator still pays dividends to cash. Momentum therefore ignores dividend yield.

## Known failure modes and limits

- Momentum crashes and sharp reversals, whipsaw around the SMA, and monthly rebalancing lag.
- Inverse-vol sizing uses a short 20-day window and can overweight assets that are calm just before a shock.
- The 252-session lookback needs over a year of history before any decision.
- A universe chosen from today's listings has survivorship bias (see `DECISIONS.md`).
- Daily bars, open fills, whole shares, no taxes, no market impact, no halts.
- Passing synthetic tests shows the code does what this spec says, not that the rule makes money.

## Before any real-data use

Separate maintainer approval for data source and licence, a frozen point-in-time universe, sourced costs, a chronological train/validation/holdout split, and independent review. None is granted here.
