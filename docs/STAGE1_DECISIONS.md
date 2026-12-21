# Stage 1 decisions: Research and Backtesting

Status: planned design record. Implemented so far: the DSL parser (`scripts/backtest/dsl.py`), the pure evaluator (`scripts/backtest/evaluator.py`) and the offline dataset loader (`scripts/backtest/dataset.py`, see section 10). **Everything else described here is not implemented.** No backtest engine, simulator or report exists in this repository. This document does not authorize any exchange action, and it does not change the Risk PASS, exact ticket approval, expiry, single-writer, single-send, secret-store or reconciliation boundaries.

Recorded against `main` at `52d6f60b3ebab1c435d2b96a7b308c14fe026642`. Origin: issue #2.

## 1. Scope

Stage 1 is research-only and offline. The planned engine reads a verified dataset bundle and a declarative strategy document and writes a new run directory. Public-data collection stays in `scripts/research_dataset.py`, is explicitly invoked by a human, and is the only network code.

Prohibited in Stage 1: exchange write calls, wallet or API keys, signing, order placement, testnet or live trading, reading environment variables, subprocesses, any flag or config key that selects a live mode, and any path that lets a result approve or size a trade. A result is evidence only. It is not a Risk PASS or trade approval.

## 2. Decision register

| ID | Decision |
| --- | --- |
| G-1 | A small declarative JSON DSL with the closed vocabulary in section 3. No arbitrary Python or user-defined code. |
| G-2 | Limits in section 4. Over-limit input is rejected, never truncated. Maximum window: **200 bars (approved)**, uniform across all supported intervals. |
| G-3 | No default fees or slippage. Every cost and fill assumption is an explicit input. A missing value gives NO RESULT / INSUFFICIENT DATA. Reports state the fee schedule was not verified. |
| G-4 | Candle open at the funding hour may be used only as a labelled approximation. It caps the verdict at EXPLORATORY and cannot support PASS or a demonstrated edge. |
| G-5 | A local append-only hash-chained ledger and a Git commit practice are audit bookkeeping only. No claim of tamper-proofing or proof of first access. Missing, reset, corrupt or unverifiable history downgrades the result. |
| G-6 | At least 30 completed trades for exploratory reporting. At least 100 completed trades across pooled out-of-sample evaluation for the stronger-evidence threshold. Per-fold counts and performance are reported, concentration is disclosed, and a large fold must not hide a weak or failing fold. Neither threshold proves profitability. |
| G-7 | Each run stores the full strategy, config and dataset inputs, and records the exact engine commit or source hash and the runtime. No engine snapshot in v1. Replay requires the referenced engine source to stay retrievable. Otherwise verification can detect the mismatch but cannot reproduce the run. |
| G-8 | A network-free loader will be extracted. The offline engine's import path will have no module-level `urllib`. Collection stays separate and explicitly invoked. |

## 3. DSL v1 closed vocabulary

Unknown keys, unknown operators and duplicate keys are a parse error. The engine never imports, executes or evaluates strategy content. The document is data interpreted by a fixed dispatch table.

- Bar series: `open`, `high`, `low`, `close`, `volume`, read at a non-negative integer offset `k` in bars back. `k=0` is the last closed bar.
- Funding series: `funding_rate`, read at a non-negative integer offset `k` in **funding records** back, not bars. See section 3.1.
- Indicators: `sma`, `ema` (seeded with an `sma` over `window` bars and counted as lookback `window`), `highest`, `lowest`, `roc`, `atr`, `stdev`.
- Arithmetic: `add`, `sub`, `mul`, `div` (division by zero yields null), `abs`, `neg`.
- Comparison and logic: `gt`, `ge`, `lt`, `le`, `eq`, `and`, `or`, `not`, `cross_above`, `cross_below`.
- State: `in_position`, `bars_in_trade`.
- Named expressions: a directed acyclic graph. No cycles, no recursion.
- Exits and sizing: `stop` (percent or ATR multiple), optional `take_profit`, and one sizing mode (`fixed_notional`, `fixed_fraction_equity`, `risk_to_stop_fraction`). Sizing in a backtest is not the Risk Manager's Risk PASS.
- Absent by design: loops, user functions, strings evaluated as code, file or URL references, forward offsets, position flips and pyramiding.
- Warm-up or null makes a rule false. The count of null evaluations is reported.

Time bounds for bars: a bar is observable at `T + 1`, where `T` is the candle close timestamp in `candles.csv`. A decision at bar `i` sees only bars `0..i` and executes no earlier than the open of bar `i+1`.

### 3.1 `funding_rate` offset semantics

Verified from the current repository (`scripts/research_dataset.py`, `FUNDING_FIELDS`, `collect`; `docs/RESEARCH_DATASETS.md`):

- `funding.csv` rows carry `time`, `coin`, `fundingRate`, `premium`, with the actual millisecond timestamp retained.
- A complete bundle has exactly one record per requested UTC hour. The hour bucket is used only as a coverage check. Records can arrive milliseconds after the hour boundary.
- `docs/RESEARCH_DATASETS.md` says to use the actual timestamp when deciding whether an observation was available to a strategy.
- Funding records have no relationship to the candle interval. Funding is hourly regardless of the bar interval.

Planned rule (recommendation recorded here as design intent):

- `funding_rate` at offset `k` is the `k`-th most recent funding record whose actual `time` is strictly earlier than the decision time. The decision time is `T + 1` of the bar being decided. `k=0` is the latest such record. A record timestamped exactly at `T + 1` is not treated as observable for that decision; it becomes eligible only for a later decision.
- The offset counts funding **records**, not bars. On a 1h interval one record is roughly one bar. On a 4h interval, `k=1` is about one hour back, not four. A strategy author must not assume bar alignment.
- The 200 limit in section 4 bounds `k` for funding records as well. 200 records is about 8.3 days, regardless of bar interval.
- A record outside the bundle (before its start) does not exist for the engine. A `k` that reaches before the first record yields null. During an initial funding-data warm-up, required offsets that are not yet present remain null, count toward null evaluations, and make the dependent rule false; they do not become zero and are never back-filled. The requested scoring interval must begin only after all funding offsets required by the strategy are available. If a required offset is unavailable at any decision within that scoring interval, the run must report NO RESULT / INSUFFICIENT DATA rather than silently treating missing values as valid observations.
- Funding records are never used by `window` indicators in v1. Only direct offset reads are allowed.

UNKNOWN, not decided here and not to be implied by the engine until verified:

1. Whether a record's `time` marks the start or the end of the period its rate applies to, and whether the rate was knowable before `time`. The conservative rule above treats a record as observable only after its actual `time`.
2. Which historical price underlies the payment. The collector has no oracle series (see section 9).
3. The settlement formula and sign convention. This document makes no claim about them.
4. Whether `fundingHistory` records can be revised after publication.

Consequently, a `funding_rate` read supports a signal input only. It does not by itself support any exact funding cost calculation, and v1 does not claim exact historical funding.

## 4. Parser limits

- Document size: 64 KiB maximum.
- Nesting depth: 8 maximum.
- Node count: 64 maximum.
- Window: **200 bars maximum (approved maintainer decision)**. It applies uniformly to every interval, is counted in bars (or records for `funding_rate`), never in time, and bounds each indicator `window`, each series offset, and the cumulative lookback along any path through named expressions.
- Over-limit values are a parse error. They are never clamped or truncated.
- Numbers are JSON integers or decimal strings. Floats, NaN and Infinity are rejected.
- This window limit is independent of the collector's 5000-slot request cap in `scripts/research_dataset.py` (`validate_parameters`). Neither implies the other. If cumulative lookback leaves too few bars to evaluate, the run is NO RESULT / INSUFFICIENT DATA.
- Evaluator cost at the window limit has not been measured. It is UNKNOWN until measured in a later PR.

## 5. Safety boundary

The DSL is restricted by construction. It is not an operating-system sandbox, and v1 must not be described as sandboxed or isolated. Import scans and the exchange write gate are defense-in-depth checks, not a sandbox and not proof of isolation. A bug in the parser, evaluator or loader is a residual risk addressed by review and tests, not by isolation. Arbitrary-code strategies would need a separately designed and verified isolated process or VM and are out of scope.

## 6. Verdicts

Highest v1 engine verdict: **EXPLORATORY**. Allowed engine verdicts: NO RESULT / INSUFFICIENT DATA, EXPLORATORY, REJECTED. **PASS is unavailable in v1.** It requires independently anchored holdout integrity and exact funding data, and Stage 1 has neither. The requirements are not weakened to make PASS reachable. The separate Strategy Lab skill uses a different PASS / WEAK / REJECTED reporting vocabulary; that vocabulary is not the Stage 1 engine verdict enum. No mapping between the two verdict systems is defined here. Stage 1 does not emit WEAK because no distinct WEAK state is defined in this design.

Every report ends: "A backtest describes this data under these assumptions. It does not show future profitability, and it is not a Risk PASS or trade approval."

## 7. Holdout limitations

Statuses: `recorded_unanchored`, `contaminated`, `unverifiable`. The holdout is **not independently anchored**. A local record cannot show that the holdout was never read, copied, reset or replaced. A missing ledger on a first read is `unverifiable`. Git commits of the ledger are an audit practice, not a security guarantee. Each status caps the verdict at EXPLORATORY.

## 8. Liquidation estimate

Stage 1 may report a simplified, approximate margin-risk estimate with `approx_` field names. It does not simulate the exchange's liquidation engine. Omitted mechanics: maintenance-margin rates and tiers, the exact liquidation-price formula, mark or oracle-price triggers, liquidation fees, partial and backstop liquidation, cross-margin interactions, funding-driven margin changes, auto-deleveraging, intrabar order and latency, and historical leverage or tier changes. It never improves a verdict and is not evidence of safe execution or a Risk PASS. Exact exchange liquidation modelling is a later, separately validated scope.

## 9. Open UNKNOWNs (out of scope here)

1. A historical oracle price source.
2. Whether the 5000-candle retention claim holds, and whether candles are revised.
3. Whether `fundingHistory` has its own retention limit, revisions, or gaps for delisted markets.
4. Which price the candle feed is built from (trade, mark or oracle).
5. The funding settlement formula and sign convention, and the start-or-end meaning of a funding record's `time`.
6. The exchange's margin and liquidation rules.
7. A dated historical listing universe and fee history.
8. Measured evaluator cost at the window limit.

## 10. Dataset loader (implemented)

`scripts/backtest/dataset.py` loads an existing bundle for the evaluator (G-8). The network-free format, validation and replay verifier moved unchanged from `scripts/research_dataset.py` into `scripts/dataset_core.py`; the collector CLI and its `urllib` client stay in `research_dataset.py` and re-export the shared names. Neither new module imports `urllib.request`, `urllib.error`, `socket`, `http`, `subprocess` or `cli_contract`. `dataset_core` imports `urllib.parse` only to parse the recorded source origin as a string; tests check that no network module is loaded.

- Accepts only a bundle that replays offline to byte-identical evidence and whose `result.status` is `complete`. Any other state raises `DatasetError` with a field or path (for example `candles.csv:7:o`). The range is never cropped.
- `Bar.close_time_ms` is the candle `T`; `FundingRecord.time_ms` is the actual funding `time`. Values are exact `Decimal`. Funding keeps the collector's one-record-per-UTC-hour rule, and rows must be strictly increasing. Absent funding is an empty tuple with `funding_requested` false, never zero. `require_funding=True` rejects such a bundle.
- Bounds: 5000 candle rows, one funding row per requested hour and at most the evaluator's 100,000 records (a longer request is refused rather than truncated), and file byte limits of 1 MiB manifest, 64 MiB sources, 4 MiB candles and 32 MiB funding.
- `Provenance` exposes the manifest hash, per-file hashes, market, DEX, interval, range, `as_of_ms`, source origin and network, retrieval times, coverage counts, duplicate counts and the delisted flag. It is internal consistency only, not independent provenance.
- The `premium` column is validated and not exposed, because `FundingRecord` has no field for it.
- The result is data only: no orders, PnL, fees, slippage, funding cash flow, verdict or trade authority.
