# Stage 4 decisions

This is the S4-0 decision record for the Stage 4 design discussed in issue #35. It records decisions as they were made in that thread. It adds no decision and rewrites no history. Decision IDs keep the meaning they had in the thread.

Stage 4 is a descriptive-only, preregistered, offline evaluation protocol. It makes no inference, no profitability claim, no execution-realism claim and no trade-readiness claim. This document authorizes no implementation beyond S4-0 and S4-1, no data collection, no replay, no backtest, no simulation and no trading.

Baseline when written: `main` at `5bed20f04e039b7cad89801e2cb7e5bb6d829a31`.

## 1. Decisions made by the maintainer

| ID | Decision | Source in issue #35 |
| --- | --- | --- |
| Option A (D26) | Stage 4 is descriptive-only. No p-values, intervals, bootstrap, significance language or inferential tokens, and no reserved placeholder for them. A future inferential proposal needs a new issue. | Rev 6 direction accepted in the Rev 7 request |
| D38 | Anchors stay disabled. `ANCHOR_ENABLED=false`. Only an absent anchor or a `pending` anchor is accepted. Any other anchor verification result is `S4_INVALID` with code `anchor_disabled`. | Maintainer comment approving D42 |
| D27 / D31 | `flat_segments.v1` stays deferred. It is refused at preregistration, not reported as a result token. | Same comment |
| D42 = R-A | A retrospective production report is Layer 1 only. Layer 2 is unavailable, with code `retrospective_layer2_disabled`. | Same comment |
| D43 | Engine verdict `REJECTED` maps to `S4_INSUFFICIENT_DATA` with code `engine_no_exploratory_result`. `S4_INVALID` is reserved for protocol, integrity or security violations. A preregistration mismatch is still `S4_INVALID` and is evaluated first. | Maintainer decision D43 comment |
| Q1 | Two modules: `scripts/stage4_schema.py` and `scripts/stage4_lint.py`. | Approval of S4-0 and S4-1 |
| Q2 | Tests do not execute engine code. They use static checks and hand-built synthetic fixtures only. | Same approval |
| Q3 | This file is `docs/STAGE4_DECISIONS.md`. Existing decision IDs keep their meaning. | Same approval |
| Registration | Only `scripts/check.sh` is edited, to register the two S4-1 test files. `scripts/check_npm_package.py` and `scripts/check_manifests.py` are not edited. | Registration approval and G0 feedback |

## 2. Decisions still open

These are recommendations from the thread, not decisions. Nothing here is enabled.

| ID | Open question | Recommended default |
| --- | --- | --- |
| D1, D3, D4, D8 | Carried from earlier revisions, reworded for descriptive-only | Open |
| D5 | Retention location and owner, and who copies Stage 3 artifacts before the 90-day expiry | Open. Copying is a separate approved action |
| D6 | Reconfirm the documented candle-retention limit before forward planning | Required before any plan relies on it |
| D7 | Whether to run DSL-EMA20/50 forward at all | Treat it as a known loser and spend forward data on a new, pre-justified hypothesis. If it is run, notice N5 and the trial table are mandatory |
| D18 | Funding evidence dossier | Only if a funding-applied scenario column is wanted. It changes no claim |
| D28 | Token set, forbidden list and footer exception | Approve as written in the thread |
| D29 | G-6 unchanged; label-only `n_slice_min` | Keep G-6 |
| D30 | Third-party timestamp for an anchored label | Optional. Tied to D38, so disabled |
| D32 | Stage 4 puts the footer last, unlike Stage 3 | Stage 4 only. Stage 3 stays untouched |
| D34 | Ban the word "net" in Stage 4-authored text | Yes |
| D35 | Filter both stale G-7 markers as Stage 3 does | Yes |
| D36 | Replay results live in a separate `s4.replay.v1` record | Yes |
| D37 | Whether `stage4_record_unanchored` may exist | Internal bookkeeping only, never cited externally |
| D39 | Real-data Layer 2 requires replay equality | Yes |
| D40 | Synthetic persistence | None |
| D41 | Adopt the Rev 10 errata as normative | Yes |

The thread also uses placeholder numbers (for example `n_slice_min`). They stay placeholders until decided.

## 3. Scope

In scope: S4-0 (this record) and S4-1 (pure, offline, stdlib-only schema, closed-world validation and report lint, with synthetic tests).

Out of scope until separately approved:

+ S4-2 and later: planner, replay verifier, metrics, runner, holdout guard, retention.
+ Any edit to `scripts/backtest/*`, Stage 3 files, golden fixtures or workflows.
+ Release, version, template or hash changes.
+ B4: comparing the actual Stage 3 run record with `PINNED`. Not authorized and not performed.
+ B5: production enablement, non-spent forward data, replay verifier registration.
+ B7: external verification of fee tiers, funding basis, rate limits and the live retention limit.
+ Live APIs, credentials, wallets, orders and trading.

No production state other than `S4_INVALID` is reachable today.

## 4. Spent-history register

The Stage 3 window is spent. It can never be a fold, a holdout or Stage 4 evidence. The planner must refuse any overlap.

The source for the boundaries is the `PINNED` constants in `scripts/stage3_evidence.py` (lines 32-39 at the baseline):

| Constant | Value |
| --- | --- |
| `start_ms` | 1782385200000 (2026-06-25T11:00:00Z) |
| `end_ms` | 1797937200000 (2026-12-22T11:00:00Z) |
| `score_start_ms` | 1782572400000 (2026-06-27T15:00:00Z) |
| `score_end_ms` | 1797937200000 |
| `expected_candles` | 4320 |

The spent interval is the collected half-open window `[1782385200000, 1797937200000)`, labelled `stage3_window`. That window holds 4,320 hourly bars. The scored window holds 4,268, so 52 bars are warm-up.

`PINNED` is the approved plan. The actual Stage 3 run record has not been read or compared with it, so the actual run window is not verified. If a later, separately approved comparison shows a difference, the spent interval widens to the union.

Stage 3 trade-rate context, as a cautious bound only: 51 trades over 4,268 scored bars is 0.0119 per bar. Thirty trades would need about 2,511 bars and 100 trades about 8,369 bars at that rate. This is a bound from a spent sample. It is never an estimate and never a pass condition for a plan.

## 5. Stage 3 facts, stated exactly

+ Stage 3 results are historical, exploratory and not replay-verified. Run records carry `replay: not_attempted`.
+ Run 51106341358 predates the future-run packaging fix. Its manifest lists the transient, empty `archive/.archive.lock`. According to `docs/stage3/README.md`, which sources this to the issue, its ZIP omits that file, so verification against that manifest fails. The later fix applies to future runs only and does not repair that artifact.
+ This packaging defect does not by itself show that the historical trading calculations or the local run-store durability are invalid. No claim is made about either.
+ Stage 3 is not out-of-sample, is never a holdout and is never Stage 4 evidence.
+ DSL-EMA20/50 lost on that window. A Stage 4 report that includes it, or any rule derived after reading Stage 3 results, carries notice N5 and a trial-table row with `data_scope=stage3_window`.

## 6. Wording corrections (normative)

Retention limit. Write: "The candle retention limit is documented in `docs/RESEARCH_DATASETS.md` and is flagged as unverified in `docs/STAGE1_DECISIONS.md` section 9 (open UNKNOWNs)." Do not write that the limit is established.

`flat_segments.v1` refusal. Write: "Refused at preregistration: the engine has no forced close and no boundary entry suppression." Do not write that the DSL lacks time gating. The DSL has the state operator `bars_in_trade`, which can express a hold limit as an ordinary strategy with a next-open `signal` exit. That does not give boundary entry suppression.

## 7. Closed code inventory

This is the only inventory. Every code has exactly one scope.

| Scope | Codes |
| --- | --- |
| INVALID, report level | `schema_violation`, `forbidden_field`, `forbidden_word`, `forbidden_token`, `footer_violation`, `mixed_namespace`, `channel_mismatch`, `prereg_missing`, `prereg_hash_mismatch`, `config_differs_from_prereg`, `spent_overlap`, `undeclared_confirmatory_look`, `post_hoc_partition_change`, `cost_kind_misuse`, `provenance_contradiction`, `local_durable_failed`, `archive_L1_failed`, `replay_mismatch`, `evidence_claim_without_gates`, `anchor_disabled`, `engine_diag_misplaced` |
| INVALID, contingent on D38 (unreachable) | `anchor_invalid`, `anchor_inconsistent` |
| INVALID, contingent on S4-X (unreachable) | `open_at_segment_end` |
| INSUFFICIENT, report level | `bars_incomplete`, `bars_duplicate`, `bars_off_grid`, `funding_incomplete`, `provenance_missing`, `volume_floor_reference`, `engine_identity_unrecorded`, `engine_no_exploratory_result` |
| INSUFFICIENT, contingent (unreachable) | `volume_floor_segment` |
| Row level (one scenario run) | `volume_floor_scenario` |
| Downgrade | `replay_not_run`, `replay_not_comparable`, `replay_error`, `verifier_not_in_registry`, `local_durable_not_attempted`, `archive_L1_not_attempted`, `anchor_absent`, `anchor_pending`, `anchor_verifier_unavailable`, `data_retrospective`, `retrospective_layer2_disabled`, `chronology_recorded_after_data`, `chronology_not_recorded` |
| Downgrade, contingent (unreachable) | `anchor_expired`, `anchor_error` |
| Run-level `layer2_unavailable_code` | `data_status_insufficient`, `replay_gate_unmet`, `volume_floor_scenario`, `retrospective_layer2_disabled` |

Only `no_losing_trades` and `no_open_position` may appear inside `unavailable(...)` as field-level markers, besides the run-level set above.

## 8. Registries and constants

+ `ANCHOR_ENABLED = false`. Only a maintainer decision plus an audited verifier can change it.
+ R0 replay verifier registry: empty. No verifier source hash is registered, so no run satisfies the replay gate.
+ `flat_segments.v1`: refused at preregistration.
+ Synthetic reports are not persisted.

## 9. Claims the platform must never make from this design

+ That a rule is or is not profitable, has or lacks an edge, or will behave similarly in other periods, assets or venues.
+ Any statistical statement: significance, rejection, confidence or power.
+ That any scenario figure is a verified, realised or after-funding return.
+ Any execution-realism claim from candle-only fills.
+ That slices or segments are independent replicates or independent accounts.
+ That regimes were adequately sampled.
+ That archive verification, replay equality, a hash, a git or ledger timestamp, or an anchor proves authenticity, first access, holdout secrecy, absence of peeking or trading validity.
+ That Stage 3 is out-of-sample, replay-verified, or invalid because of the packaging defect.
+ Any Risk PASS, trade approval, mandate, sizing, capital or readiness claim.

## 10. Open blockers

| ID | Blocker | State |
| --- | --- | --- |
| B1 | Anchor verifier approach | Closed by D38 (disabled) |
| B2 | `flat_segments.v1` | Closed by D27 / D31 (deferred) |
| B3 | Engine numeric text grammar | Types supported by source. The printed form is reasoned, not run. S4-1 adds drift-guard tests that use static checks and hand-built text |
| B4 | Stage 3 run record versus `PINNED` | Open. Not authorized. Not performed |
| B5 | Production non-invalid states | Open. Needs separately approved non-spent data and an audited, registered replay verifier |
| B6 | Independent re-read | The P0 read-in covered the files S4-1 consumes. An independent audit at gate G2 remains |
| B7 | Retention limit, fee tiers, funding basis, rate limits, PR #31 | Open. The repository records the retention limit and the oracle dependency, and marks fees unverified. Nothing is verified externally |
| B8 | `decision_index`, `ln`, strategy hash | The index type and the engine hash path are supported by source. Python `Decimal.ln` rounding is unverified and the engine has no `ln` call. The preregistered strategy hash must reuse the engine routine. Both are S4-4 and S4-1 obligations |

Gates: G0, P1 and G1 are complete. S4-1 is implemented and remains under G2 review; G2 is not accepted. Later phases (S4-2+) are not authorized.

## S4-3a: replay record contract (pure helpers only)

Implemented as pure schema and helpers in `scripts/stage4_replay.py` and `scripts/stage4_schema.py`. No replay is run,
and nothing imports the engine, run store or archive code. R0_REGISTRY stays empty, so no higher evidence class is
reachable. P-2 (source hashing scheme) and D41 remain open.

- D36: the replay result is a separate, immutable, content-addressed `s4.replay.v1` record. The run store is unchanged.
- Identity: `run_id = run-<first 32 lowercase hex of body_sha256>`; `run_body_sha256` is the full run store body hash.
  Compatibility change: report `run[id].run_id` and replay `run_id` are now this type (previously 64-hex). A derivation
  mismatch is `provenance_contradiction`.
- `replayed_body_sha256` is hex64 or null: non-null for `equal_local` and `mismatch`, equal to `run_body_sha256` iff
  `equal_local`. `first_diff_field` is non-null iff `mismatch`. `network_used` is false. `runtime_id` is
  `sha256:<hex64>` of the canonical runtime block.
- Runtime equality is strict, field for field (Python, Decimal, OS, architecture, informational fields); any difference
  is not_comparable. Comparison covers the full canonical envelope with no masking; paths are ASCII, at most 200
  characters, `envelope.<key>` for envelope differences.
- Failure mapping, no new codes: stored decode/hash/derivation failure local_durable_failed; report identity
  disagreement provenance_contradiction; archive failure archive_L1_failed; comparable bytes differ replay_mismatch
  (INVALID); runtime differs replay_not_comparable, exception replay_error, no verifier run replay_not_run, unregistered
  verifier verifier_not_in_registry (all downgrades).
- D39: higher evidence needs an actual registered verifier invoked in the same job; a supplied record is display only
  (replay_not_run).

## S4-3b: hash-contract verification (desk read, no code change)

Verified by reading source and tests only. Nothing was imported or executed; no replay, no engine, no run store call.

- Recipe in `scripts/backtest/runstore.py:211-216`: `_canonical_bytes(v) = json.dumps(v, sort_keys=True,
  separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")`; `_sha256_bytes = hashlib.sha256(..).hexdigest()`.
  `scripts/stage4_replay.py:18-24` `canonical_bytes` and `sha256_hex` are identical.
- Body hash and run id: encode path `runstore.py:655-658` (`digest = sha256(canonical(body))`,
  `run_id = "run-" + digest[:32]`, envelope `{format_version, run_id, body_sha256, body}`); decode path
  `runstore.py:683-695` re-checks the same three facts and byte-for-byte canonical form. `RUN_ID_PATTERN` is
  `^run-[0-9a-f]{32}$` (`runstore.py:59`). `stage4_schema.run_id_from_body_sha256` and `stored_envelope_ok` agree.
- Test evidence (read, not run): `scripts/test_backtest_runstore.py:161-162` (recomputes both with the runstore helpers
  and the same formulas) and `:166-177` (serialization is canonical, `run_id == "run-" + body_sha256[:32]`).
- Result: no discrepancy; no Stage 4 code changed.
- Limitations: (1) no committed stored-record artifact exists in the repo (`scripts/golden/pout_r1.json` holds no
  `body_sha256`), so fixture evidence is source and in-process tests only, which I did not run. (2) `stored_envelope_ok`
  checks hash and derivation only, not `format_version`, the strict body schema, float rejection, the size limit or
  byte-for-byte envelope canonicality that `decode_record` enforces; a True result is not a full decode. (3) Stage 4
  `canonical_bytes` accepts floats where the run store refuses them; harmless for hashing but not a validity check.
- Unchanged: `R0_REGISTRY` empty, P-2 verifier source hashing open, D41 open. S4-3c not begun.
