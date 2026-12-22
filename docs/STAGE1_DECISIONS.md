# Stage 1 decisions: Research and Backtesting

Status: planned design record. Implemented so far: the DSL parser (`scripts/backtest/dsl.py`), the pure evaluator (`scripts/backtest/evaluator.py`) and the offline dataset loader (`scripts/backtest/dataset.py`, see section 10) and the offline execution engine (`scripts/backtest/engine.py`, see section 11). **Everything else described here is not implemented.** No run directory, holdout ledger, fold splitter or collection-to-run pipeline exists in this repository. This document does not authorize any exchange action, and it does not change the Risk PASS, exact ticket approval, expiry, single-writer, single-send, secret-store or reconciliation boundaries.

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
| G-7 | Each run stores the full strategy, config and dataset inputs, and records the exact engine commit or source hash and the runtime. No engine snapshot in v1. Replay requires the referenced engine source to stay retrievable. Otherwise verification can detect the mismatch but cannot reproduce the run. Durable storage: section 11.10; the git commit is recorded as unavailable. |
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

## 11. Backtest execution engine (implemented, Stage 1 PR 5)

Origin: issue #11, maintainer decision set of 2026-12-21. `scripts/backtest/engine.py` (`run_backtest(spec, dataset, config)`) consumes a `StrategySpec`, a `LoadedDataset` and a `RunConfig`, and returns one immutable `BacktestResult`. It imports no network, subprocess or exchange module, reads no environment variable, places no order, and holds all state local to one call. It reuses the evaluator for every rule value (including ATR) and never mutates its inputs. A result is evidence only. It is not a Risk PASS or trade approval.

### 11.1 Required inputs and units (G-3)

`RunConfig` fields are required, with no defaults: `initial_equity` (Decimal, greater than 0), `taker_fee_bps` (Decimal, at least 0, no upper bound: an entry whose notional plus fee exceeds equity is rejected by the funding check in 11.5), `slippage_bps` (Decimal, at least 0 and below 10000; this is the one narrow mathematical bound, because a sell fill is `reference * (1 - s)` and is zero or negative at 10000 bps or more), `score_start_ms` and `score_end_ms` (integers, UTC milliseconds). Decimals must be finite `Decimal` objects: floats, strings, integers and booleans are refused. Zero fees or slippage are allowed only when stated. The fee schedule is not verified. A missing or invalid value gives NO RESULT / INSUFFICIENT DATA with the reasons listed; nothing is defaulted.

With `fee = taker_fee_bps / 10000` and `s = slippage_bps / 10000`, applied on every executed side (entry, signal exit, stop and target; no maker assumption):

- Buy fill (long entry, short exit): `price = reference * (1 + s)`. Sell fill (long exit, short entry): `price = reference * (1 - s)`.
- Fee on a side: `fee * quantity * fill price` (that side's notional at its fill price).
- Trade `gross_pnl`: long `q * (exit - entry)`, short `q * (entry - exit)`, using fill prices. `net_pnl = gross_pnl - entry_fee - exit_fee`. Slippage is already inside the fill prices; the report also shows its cost separately.
- All arithmetic is exact `Decimal` in the evaluator's local context (50 digits, half-even). There is no lot or tick rounding. An arithmetic failure gives NO RESULT.

### 11.2 Scoring interval and timing

- Decision time of bar `i` is `D_i = close_time_ms[i] + 1`. A decision is made at bar `i` iff `score_start_ms <= D_i < score_end_ms` (start inclusive, end exclusive). It sees bars `0..i` only and executes no earlier than the open of bar `i+1`. A bar `k` is simulated iff the decision time of bar `k-1`, which is bar `k`'s open time, lies in the interval. Open times are taken only from the previous bar's close plus one. Bar 0 has no known open and is never executed on.
- The interval must satisfy: `start < end`; `start >= D_0`; `end <= D_last`; the first decision bar index is at least `bar_lookback`; and, if the strategy reads `funding_rate` at any reachable node, at least `max offset + 1` funding records have `time < D_first`; and, for a `funding_rate` read under `cross_above` or `cross_below` (including through `ref`), at least `offset + 1` records have `time < D_(first-1)`, because a cross also reads the previous decision. Otherwise NO RESULT / INSUFFICIENT DATA. A strategy that reads funding on a bundle that did not request it is NO RESULT. Nothing is back-filled or zero-filled. The first decision with no earlier bar has no previous decision, so a funding cross there is NO RESULT.
- Funding schedule (fail closed, independent of the loader, checked only when a reachable node reads `funding_rate`): the engine accepts a caller-supplied `LoadedDataset`, so it verifies that provenance says funding was requested; that `funding_expected`, `funding_observed` and the tuple length all equal `(end_ms - start_ms) / 1 hour` (coverage must be a whole number of UTC hours); that record `i` falls in UTC hour `start_ms + i * 1 hour`; and that every record has a rate. Any gap anywhere in the dataset, doubled or misaligned hour, or count disagreement gives NO RESULT / INSUFFICIENT DATA before any decision is evaluated, never a false rule or a silent null. A strategy that does not read funding is not subject to this check.
- The engine is flat at `score_start_ms` with `initial_equity`. Earlier bars are warm-up history only. The evaluator sees `in_position = false, bars_in_trade = 0` for them.

### 11.3 Entry and signal exit

- Flat, exactly one of `entry_long` and `entry_short` true: an order is pending and fills at the open of bar `i+1`, adverse slippage applied. Both true: no entry, and the conflict is counted. Neither: nothing.
- In a position: entry signals are ignored (counted); no flip, pyramiding or overlap. `exit` true schedules a close at the open of bar `i+1`, adverse slippage applied. When `exit` and an entry signal are both true in a position, exit wins. `exit` while flat has no effect and is counted.
- A signal exit fills at the next open, before that bar's stop and target are evaluated.

### 11.4 Stops and targets

Let `F` be the actual entry fill price and `p` the percent or `m * ATR` distance. ATR comes from the evaluator at the decision bar (the value available then), is frozen at entry and is never recomputed. Stop distance `d_s` is `F * percent / 100` or `multiple * ATR(window)`; target distance `d_t` likewise. A zero or negative distance, a non-positive level or a null ATR rejects the entry (counted, with the reason).

| | Long | Short |
| --- | --- | --- |
| stop level | `F - d_s` | `F + d_s` |
| target level | `F + d_t` | `F - d_t` |
| stop triggers when | `low <= stop` | `high >= stop` |
| target triggers when | `high >= target` | `low <= target` |
| stop reference | `min(stop, open)` | `max(stop, open)` |
| target reference | `target` | `target` |

The fill is the reference with adverse slippage. A stop gap therefore fills at the worse of the stop level and the bar open, and a target gap gets no price improvement. Triggers are evaluated intrabar on the execution bar's high and low, including the entry bar after its open fill. If one bar triggers both, the stop wins, and this is counted and labelled OHLC ambiguity: candles cannot show which came first. A stop or target exit has no known time inside its bar; the trade records the exit bar and that bar's close time.

### 11.5 Sizing and funding the position (no leverage)

- `fixed_notional`: notional = the configured value. `fixed_fraction_equity`: notional = equity * fraction. `risk_to_stop_fraction`: notional = equity * risk fraction / stop-distance fraction, where stop-distance fraction = `d_s / F` for both sides, where `F` is the actual slipped entry fill price (the same `F` that references the stop in 11.4), not the raw bar open; equivalently quantity = equity * risk fraction / `d_s`. Equity is realised cash equity at the decision bar's close; the engine is flat, so it is unchanged at the fill. Quantity = notional / `F`.
- Reject, and never clamp or resize, when notional is not positive or `notional * (1 + fee) > equity` (the entry fee must be fundable from equity). Rejections are counted with their reasons. No leverage cap is needed. A short can still lose more than its notional on a gap. Equity at or below zero then rejects every later entry, and the result shows the negative equity.
- No lot-size rounding in v1.

### 11.6 State seen by the evaluator

At the decision of bar `i`, after bar `i`'s fills and stop or target checks: `in_position` is true iff a position is open. `bars_in_trade` is 0 when flat. When open, it is the number of completed bars since the entry fill, so it is 1 at the decision of the bar whose open filled the entry and increases by 1 for each later completed bar. The state observed at each decision is stored and supplied for earlier bars (for example inside `cross_above`).

### 11.7 End of data and funding

- A position open when the last simulated bar ends is not force-closed. It is marked at that bar's close, shown as `unrealised_mtm_pnl` (gross of exit fee and slippage, long `q * (close - F)`, short `q * (F - close)`), and excluded from completed-trade counts, win rate and realised PnL. Its entry fee, already paid, is reported separately as `open_position_entry_fee`.
- Funding cash flow is excluded from PnL entirely. `funding_rate` is a signal input only. Every report states "funding cash flow not modelled".

### 11.8 Verdicts and metrics

- Precedence: a missing or invalid required `RunConfig` input is always NO RESULT / INSUFFICIENT DATA (issue #11 item 1), never REJECTED. REJECTED covers only an invalid strategy or an inconsistent dataset, and is checked first when both are wrong.
- NO RESULT / INSUFFICIENT DATA: invalid or missing config, insufficient bars or funding in the interval (including an incomplete funding schedule, 11.2), an arithmetic or evaluator failure, an unreadable engine source, or fewer than 30 completed trades.
- REJECTED: only a strategy that is not a `StrategySpec`, or a dataset that is not a consistent `LoadedDataset` (non-OHLC-consistent or non-increasing bars; funding records present although provenance says funding was not requested; bars that do not match the declared candle timeline: the interval must be a supported candle interval, `start_ms` and `end_ms` aligned increasing boundaries with `end_ms` exclusive, `candles_expected` = `candles_observed` = number of bars = `(end_ms - start_ms) / step`, and bar `i` closing at `start_ms + (i + 1) * step - 1`, as in the loader; malformed funding metadata: `funding_requested` must be exactly a bool, `funding_expected` and `funding_observed` must be non-negative integers (not bool) when funding was requested and exactly `None` when it was not). Funding requested but absent or incomplete is not REJECTED: it is NO RESULT when the strategy reads `funding_rate` (11.2). Negative performance is never REJECTED.
- EXPLORATORY: 30 or more completed trades, whatever the sign of PnL. PASS is unavailable. The 100 completed out-of-sample trades threshold (G-6) is not evaluated, because PR 5 has no holdout or folds.
- Reported: completed trades, wins and losses (win means net PnL above 0), win rate, realised net PnL after fees and slippage, total fees, total slippage cost, unrealised mark-to-market PnL, ending cash and marked equity, max drawdown (absolute and fraction of the running peak, sampled at each simulated bar close on marked equity, so intrabar drawdown is not seen), exit reasons, signal and rejection counters, and concentration (largest winning trade as a share of gross profit). The whole interval is a single fold; no per-fold split exists.

### 11.9 Run evidence (G-7) and what is not claimed

The result carries the full effective config (every value as its complete `str()`, never shortened) and its hash over those same values, the strategy name, canonical content and hash, the dataset manifest hash and per-file hashes, the engine source identity (a domain-separated SHA-256 over an explicit manifest of the files in the engine's import closure, including `scripts/dataset_core.py`; section 11.11, which supersedes the earlier four-file hash), Python runtime identity and the limitations. No git commit is recorded, because no child process is allowed. Recording this identity needs `sys` and a read of the explicitly listed source files under `scripts/` (no directory scan), so `test_backtest_dsl.py` carries one narrow exception, keyed to the canonical path `scripts/backtest/engine.py` (not the basename, so a nested or vendored `engine.py` gets none), enforced by AST rules and negative tests: `sys` only as `sys.version` and `sys.implementation`; `pathlib` only as `from pathlib import Path` called on `__file__`; `/` may join only a name; `read_bytes` is allowed, while write, delete, rename, `.open(...)` and similar path methods are rejected. This is defense in depth, not a sandbox. Every other module in the package keeps the strict import and attribute guards.

**G-7 is not fully satisfied by PR 5.** The evidence is returned in memory. Durable storage is added by section 11.10; the engine commit stays unavailable. The engine does not model exact funding PnL, exchange liquidation, margin, queue position, partial fills, spreads or liquidity, and does not claim realistic fills. Candle prices have an UNKNOWN underlying price type (section 9).

### 11.10 Durable run storage (G-7, `scripts/backtest/runstore.py`)

Maintainer-approved decisions (issue 13): storage lives in `scripts/backtest/runstore.py`; git identity is source-hash evidence only; the record is versioned canonical JSON; there is no CLI. API: `save_run(root, result) -> run_id`, `load_run(root, run_id) -> StoredRun`, `decode_record(bytes)`. The engine API and `G7_STATUS` text are unchanged, so an in-memory result still says storage is a follow-up. `BacktestResult.g7_status` is the computation-time engine statement and is stored unchanged; it is never rewritten to imply storage happened during the backtest.

**Storage status (separate from `g7_status`).** The persisted body carries `storage_status: {status: "pending_publication", ...}`: a record is written before publication, so it cannot attest its own publication or durability, and a loader rejects any other value. `StoredRun.storage_status` is set by the code path that has the evidence: `decode_record` gives `unverified_bytes`; `load_run` gives `published` (read from a regular file and verified, durability not asserted); only `store_run` (which `save_run` wraps) gives `durably_stored`, after the link, the root fsync and a successful read-back. A failure at any step raises and yields no status.

**Layout.** `<root>/run-<32 hex>.json`, one file per run. `root` must already exist and is never created. `.tmp-*` names are unpublished temporaries: never loaded, never deleted by this module.

**Record (format_version 1 as originally written; see 11.11 for version 2).** Canonical JSON (sorted keys, compact separators, ASCII, no floats; Decimals as `{"decimal": "<exact str>"}`, ints exact) of `{format_version, run_id, body_sha256, body}`. `body` holds `record_kind`, every `BacktestResult` field (full config, strategy content, all hashes, dataset file hashes, engine source file hashes, runtime, trades, open position, metrics, counters, equity curve, limitations, G-7 status), `git_commit`, `source_evidence` and `storage_limitations`. `body_sha256` is SHA-256 of the canonical body and `run_id = "run-" + body_sha256[:32]`, so the identity has no circular field and the same result always gets the same id. No wall-clock time is stored, and nothing is invented. `git_commit` is always `{"status": "unavailable", "reason": "child processes are prohibited in Stage 1, ..."}`: a caller-asserted commit is not accepted and `.git` is not read. The source evidence states `source_hashes_only`, `complete_source_snapshot: false`, `dataset_bytes_stored: false`, `replayable_from_record_alone: false`. Format version 1 hashed only four engine files. Records written after source identity v2 were format_version 2 (section 11.11); the default writer is now format_version 3 (section 12). Version 1 and 2 records still decode exactly as written.

**Publication, with no overwrite.** `rename(2)` is not used: it replaces an empty destination directory (tested, `test_platform_evidence_rename_replaces_an_empty_directory_but_link_does_not`). Instead: (1) open the root with `O_DIRECTORY|O_NOFOLLOW`; every later operation is relative to that descriptor; (2) create a fresh `.tmp-<random>` with `O_CREAT|O_EXCL|O_NOFOLLOW`, mode 0600, write the whole record, `fsync`; (3) `link(tmp, final)` without following symlinks. `link(2)` fails with `EEXIST` if the destination is any existing entry: a file, an empty or non-empty directory, or a symlink, even a dangling one. It is a single kernel operation, so of any number of concurrent writers of one run exactly one wins and the rest get `RunExistsError`; (4) unlink the temp name, `fsync` the root, then re-read and verify the published file. A reservation directory plus completion marker was evaluated and rejected: it makes an incomplete state visible under the final name, which every loader would then have to reject.

**Interruption.** Before step 3 completes nothing exists under the final name, and a half-written temp file is ignored. After step 3 the final name holds a complete, fsynced record, with at worst an orphan complete `.tmp-*`. A final-named file that is not a complete valid record (for example from outside this protocol, or media corruption) fails verification. A failed directory fsync after publication is reported as "durability unconfirmed".

**Platforms.** Supported and tested: Linux on a local filesystem with hard links (the CI Ubuntu jobs). The code requires `dir_fd` support for open, link and unlink, `link` without following symlinks, and `O_DIRECTORY`/`O_NOFOLLOW`. If any is missing, or the filesystem refuses hard links, it raises `RunUnsupportedError` and stores nothing; there is no fallback to rename. macOS has the same POSIX `linkat` semantics but is not tested here, so no claim is made. Windows is unsupported. Network or FUSE filesystems with weaker hard-link or `O_EXCL` semantics are not claimed.

**Loading.** Fail closed with deterministic `<field path>: <reason>` errors that contain no absolute path: symlink, non-regular file (FIFO opened with `O_NONBLOCK`, never blocks), size over 64 MiB (checked on `fstat` and while reading), invalid UTF-8 or JSON, duplicate keys, floats, `NaN`, deep nesting, an unknown `format_version` (reported as unsupported before any other shape check), missing or unknown fields, wrong types, non-canonical Decimals, a hash or run id that does not match, bytes that are not canonical, and `strategy_sha256`, `config_sha256` or `engine_source_sha256` that do not match the stored values they cover. No pickle, eval, import or code runs on load.

**What this does not protect against.** Anyone who can write the directory can delete a run or replace it with a rewritten record whose hashes are recomputed, and the loader will accept it (tested as a documented limit). Append-only is not enforceable and only accidental overwrite is refused. No first-read provenance is established (G-5). Parent directories of `root` are not checked for symlinks, and permissions, ownership and hard-link counts are not verified. A stored run is not replayable from the record alone: the dataset bytes and the engine source are not stored. A stored run is not a Risk PASS, not trade approval and does not show future profitability.

The AST guard exception for this module (`test_backtest_dsl.py`) is keyed to the canonical path `scripts/backtest/runstore.py`, allows only `os`, `errno` and `stat` used as `os.<allowed name>`, and requires `os.link` and `os.unlink` to be `dir_fd`-relative. Everything else stays blocked, including environment, network, process, dynamic code, pickle, `sys.modules` and unrelated filesystem calls.

### 11.11 Source identity v2 (issue 2 follow-up)

Maintainer-approved. Source identity is **not** replayability: a hash is not a source snapshot, and neither the engine source nor the dataset bytes are stored. It is not tamper-proof: a writer can recompute every hash.

**Three separate identities, plus runtime metadata.** Paths are canonical POSIX paths relative to `scripts/`, sorted by byte order.

| Identity | Manifest (`backtest/engine.py` constants) | Why |
| --- | --- | --- |
| Engine (computation) | `ENGINE_SOURCE_PATHS`: `backtest/__init__.py`, `backtest/dataset.py`, `backtest/dsl.py`, `backtest/engine.py`, `backtest/evaluator.py`, `dataset_core.py` | The import closure of `backtest.engine`. `dataset_core.py` decides which bundles are accepted and how candles and funding are normalised, so it can change results. |
| Dataset loader | `LOADER_SOURCE_PATHS`: `backtest/dataset.py`, `dataset_core.py` (a subset of the engine entries) | Tells "same evaluator, different loader" apart from the reverse. |
| Storage | `STORAGE_SOURCE_PATHS`: `backtest/runstore.py` | Defines persisted evidence but changes no computed number, so a storage-only edit moves this identity and not the engine identity. |
| Runtime (metadata, not source) | Python version and implementation, Decimal precision and rounding | Recorded in `runtime`. Platform and Decimal backend are not recorded and are UNKNOWN as sources of variation. |

Not hashed: tests, docs, hooks, `research_dataset.py` (network collector, never imported by the engine), `hg_math.py` (not imported by the engine), the interpreter and the standard library.

**Digest.** `sha256` of UTF-8 text: the scheme tag and a newline, then per entry `<len(path)>:<path> <file sha256 hex>\n`. Schemes: `hypergrok.engine-source.v2`, `hypergrok.dataset-loader.v1`, `hypergrok.storage-source.v1`. The tag is part of the preimage, so schemes never collide, and the manifest never contains its own digest. Entries are validated and never normalised: a non-canonical, duplicate, unsorted or non-ASCII path, or a bad hash, is refused. Files are read from the explicit list only, and a missing, unreadable, symlinked or non-canonical path fails closed (no source identity; the run is NO RESULT).

**Record (format_version 2).** `body.result.engine_source_files` and `engine_source_sha256` hold the engine manifest, and the new `body.source_identity` holds `{scheme, components: {dataset_loader, storage}}`, each component `{scheme, files, sha256}`. Decoding recomputes every digest, requires the loader entries to be entries of the engine manifest, keeps storage files out of the engine manifest, and requires null components exactly when the engine identity is absent. Saving also requires the manifest to be the current `ENGINE_SOURCE_PATHS` and refuses to store when `runstore.py` cannot be hashed. An unknown scheme is reported as unsupported.

**Version 1 compatibility.** A record without `source_identity` is `format_version` 1 and keeps its original rules: four basenames in stored order, the original `name NUL hash newline` formula, and the original evidence statement. It is never given a v2 digest, rewritten or reordered, and v1 and v2 digests are never compared. `StoredRun.source_scheme` is `legacy-v1` for such records. A byte-exact v1 record from the earlier code is a fixture in `test_backtest_runstore.py`.

**Local comparison.** `runstore.compare_local_source(stored)` lists which recorded paths differ from the local files now. A difference means the local source is not the source that produced the run. It does not invalidate the record.

**Decode, save and local comparison (corrections).** Three separate operations. *Decode* is pure and reads no local file: the loader manifest must equal, entry for entry (path and digest), the engine entries at the declared loader paths (`dataset.py`, `dataset_core.py`); the storage manifest must be exactly the declared storage paths and share no path with the engine; a missing, extra, duplicate, reordered or digest-mismatched entry is refused. The declared path lists are part of the scheme, so changing one needs a new scheme tag. *Save* builds every manifest from the current declared lists and refuses to store otherwise. *Local comparison* reads the current declared files and reports, per path, anything missing from or extra in the record, unreadable locally, or changed. Source reads refuse symlinks (including a symlinked path component) and any non-regular file before reading, so a FIFO is never opened. The check and read are separate calls (TOCTOU), and none of this is tamper-proofing.

**Dependency guard and its limits.** `test_backtest_engine.SourceIdentityTest` walks the local imports from `backtest/engine.py` and `backtest/runstore.py` by AST and requires the closure to equal the manifest, so a new local import fails the test until the manifest is updated. It does not see dynamic imports, which the package AST guards ban separately, nor code reached any other way. It is a drift check, not proof of completeness and not a sandbox. The hash is of the files read from disk at run time, not necessarily the bytes the interpreter imported earlier.

**Not done.** No source snapshot, dataset archive or replay bundle. Replay still needs the matching engine source and dataset bundle to be retrievable.

## 12. Stage 2 R3: reproducibility record v3 (`scripts/backtest/runstore.py`, `scripts/backtest_repro.py`)

**Maintainer decision (issue 24).** The maintainer explicitly approved switching the default `FORMAT_VERSION` from 2 to 3 for newly written records, conditional on independent audit and approval before merge. That approval does not authorize a merge and is not a Risk PASS or trade approval.

**What v3 adds.** One strict `body.reproducibility` block (scheme `hypergrok.reproducibility.v3`), validated with its own exact key sets, constants, evidence statement (`SOURCE_EVIDENCE_V3`) and limitations (`STORAGE_LIMITATIONS_V3`). Unknown or missing keys fail closed. It holds:

- `runtime`: Python version and implementation, Decimal backend (`libmpdec` or `pydecimal`) and the full evaluator Decimal context (precision, rounding, Emin, Emax, capitals, clamp, enabled traps). `informational`: OS and architecture, informational only. Both are collected in `backtest_repro.py`, outside `engine.py` and outside the engine source closure, so `ENGINE_VERSION` and the engine identity do not change. The decoder requires the Python and precision/rounding fields to agree with `result.runtime`; the writer requires `result.runtime` to equal the interpreter and Decimal context in use now. Only those four are bound to the run; the rest is `observed_at_write_only` (see "Runtime binding").
- `source_archive`: the engine, dataset-loader and storage manifest digests with their schemes, which stay the three separate identities already in the record, and the R2 object scheme. The files themselves are the `(path, sha256)` entries already in the record and are looked up as R2 objects.
- `dataset_archive`: R2 dataset scheme `hypergrok.archive.dataset.v1`, the bundle `manifest.json` SHA-256 (it must equal `result.manifest_sha256`), `with_funding`, the exact inventory `(path, size, sha256)` and its R2 `entries_digest`. The inventory must match `result.dataset_files` file for file.
- `replay`: `{"status": "not_attempted"}`, the only status v3 may carry.

**Verifiable without inventing anything.** The current R2 API was sufficient: `verify_sources` re-hashes the objects of each manifest, `verify_dataset` and `read_dataset_files` re-verify the bundle archive manifest and every object, and `entries_digest` is the published digest formula. No R2 format change was needed and none was made. The v3 reference names no archive path: the archive root is a deployment detail, not evidence.

**Writer, fail closed.** `backtest_repro.store_run(root, result, archive_root)` collects the runtime, re-verifies all three source manifests and the dataset bundle against the archive, and only then calls `runstore.store_run`. Missing, corrupt or unsafe objects, a wrong bundle, a source closure that differs from the record, a runtime mismatch, no archive root, or a result with no engine identity or dataset bundle all raise before anything is written. `runstore.store_run` on its own defaults to v3 and refuses without an issued evidence object. `format_version=2` stays available explicitly. Decoding (`decode_record`, `load_run`) is pure and reads no archive; `backtest_repro.classify_run` re-verifies a record against an archive on request.

**Why two modules.** `runstore.py` is under the strict AST allowlist in `test_backtest_dsl.py` (no `sys`, no `os.uname`, no import of other local modules). That guard was not loosened. Runtime collection and archive verification live in `backtest_repro.py`, outside the guarded package like `backtest_archive.py`. Consequence: `runstore.py` cannot itself re-verify the archive. The supported write path is therefore gated instead: `runstore.Reproducibility` refuses public construction (a private issuing token), `runstore.store_run` for v3 accepts only an issued object (exact type, immutable), and the only issuer is `backtest_repro.build_reproducibility`, which verifies the archive first. A hand-built or duck-typed block, a subclass, or a guessed token raises before anything is written (regression test `test_forged_reproducibility_cannot_create_an_archive_verified_record_without_an_archive`). This is enforcement for callers of the supported API, not a security boundary: code that calls the module-private `_issue_reproducibility`, or writes record bytes directly into the directory with consistent hashes, can still produce a v3 file that decodes. `classify_run` with the archive re-verifies such a record on request. If the maintainer wants `runstore` itself to read the archive, that needs a narrow AST-guard exception and is a separate decision; it was not taken here.

**Runtime binding (what the record knows).** `result.runtime` is computed by the engine and carries only four pairs: Python version, implementation, Decimal precision and rounding. Those four are bound to the run, and the decoder requires the block to agree with them. The Decimal backend, Emin, Emax, capitals, clamp and traps are collected by `backtest_repro` when the record is written, are not in the result, and are not bound to the process that computed it. The block lists them in `runtime.observed_at_write_only` (an exact, checked value) and the v3 limitations say so. The writer also refuses to store if the evaluator Decimal context changed after `backtest_repro` was imported (tests mutate Emax, Emin, capitals, clamp and traps), so a change within one process is caught when the module was imported before it. A result handed to another process, or one computed before import, cannot be told apart by the writer: the other fields are then the writer's, and are labelled so. Binding them to the run would need an engine/result schema change and a new engine identity, which is outside R3 and was not done.

**Compatibility.** Version dispatch is strict: version 1, 2 and 3 each have their own exact key sets. A v3 body labelled v2 (or the reverse) is rejected. A reader without v3 support answers a v3 record with `RunUnsupportedError`. Version 1 and 2 records are never rewritten, migrated, re-hashed or reclassified, and no key, constant or runtime pair was added to them. The committed v1 and the newly committed v2 fixture decode to the same values, ids, body hashes and canonical bytes as before.

**Old records.** `classify_run` reports a v1 or v2 record as `identity_only`. If an archive is supplied and every source object and the dataset bundle the record names hash-verify, it reports the limited `supplied_artifacts_hash_verified` state; the record is not modified, and it is never called replayable from the record bytes alone. A v3 record is `archive_referenced_not_reverified` until an archive is supplied and `archive_verified_l1` after it re-verifies.

**What v3 does not imply.** No replay was attempted (R4 is separate), so there is no L2 or L3 claim. SHA-256 consistency is not authenticity or tamper-proofing. Nothing is signed or externally timestamped, and archive availability is not proof the data is authentic. `backtest_archive.py` and `backtest_repro.py` are in no source manifest. The git commit stays unavailable. A v3 record is not a Risk PASS, trade approval, or evidence of profitability.

**Unresolved.** The Decimal backend and OS are recorded but their effect on results is not shown to be nil; replay (R4) is what would test that. The archive store is local and Linux-only (R2). The record does not name where the archive lives.
