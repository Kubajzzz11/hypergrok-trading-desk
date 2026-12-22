# Proposal: reproducible backtest artifacts and deterministic replay

Status: **proposal only (issue #19)**. Nothing here is implemented, decided or authorized. It changes no code, test, format, hash, engine version, manifest or runstore behavior, and it does not weaken or alter any decision in [Stage 1 decisions](STAGE1_DECISIONS.md). It adds no network dependency, exchange access, credential, trade authority or Risk PASS. A maintainer decision is required before any item becomes a requirement.

Revision 3 (issue #19 follow-up) fixes three findings: R1 cross-version acceptance is exact `P_out` equality with no tolerance (section 10); the dataset inventory is conditionally three or four files, depending on `with_funding` (sections 2, 5.2, 5.3); the replay-state explanation is corrected so only `replayed_equal`, `semantically_equal_on_payload` and `replayed_different` are completed replays (section 6).

Revision 2 (issue #19 follow-up) fixed two findings: (1) no proposed field is added to an existing v1 or v2 record; new persisted data needs an explicit new record version (section 7); (2) cross-Python determinism is tested on a defined computation payload, never on whole-record bytes (sections 4 and 9). Section 1 now separates what is verified, preserved and replayed.

Audited against `main` at `ceba895ed2a3b22d790f21bb138a3c7ffef41a8f` ("feat: add source identity v2"), fetched at audit time. PR #12 (`f754aa8`), #14 (`a6f641a`) and #15 (`ceba895`) are merged; #15 is the current head.

## 1. What "reproducible" means

| Level | Question answered | Needs | Claimable today |
| --- | --- | --- | --- |
| L0 Identity verification | Which declared source files, dataset bytes and config did this record name? | Hashes in the record, plus the local files to compare | Partly. Engine, loader and storage file hashes, the dataset manifest hash and per-file hashes, the config and strategy hashes are recorded. Local source can be compared with `runstore.compare_local_source`. The dataset is not re-checked by the runstore. |
| L1 Byte preservation | Can the exact bytes named by L0 still be retrieved and re-hashed? | Stored source objects, stored dataset bundle, stored record | **No.** Source and dataset bytes are not stored (`source_evidence`: `complete_source_snapshot: false`, `dataset_bytes_stored: false`). |
| L2 Deterministic replay | Do the preserved inputs, run on the **same runtime class** as recorded, give a byte-identical canonical result body (whole body, including `result.runtime`)? | L1, plus a recorded runtime class and a replay procedure | **No.** No replay procedure exists, and `replayable_from_record_alone` is `false`. |
| L3 Semantic reproducibility | Does a different runtime give an equal **computation payload** (section 4.1: the result with environment metadata removed)? A later engine is a different computation, not L3. | L2 evidence on more than one runtime, plus the payload definition | **No.** The engine is exact `Decimal` arithmetic, so the only tolerance that can be defended is zero. Cross-runtime payload equality is UNKNOWN (section 4). Whole-record bytes are expected to differ across runtimes, because `python_version` is recorded. |

**Verified, preserved, replayed.** Three words are kept apart throughout:
- *Verified* means a check ran and passed now: a hash was recomputed and matched, or a record decoded under its strict schema. It says the bytes are self-consistent. It does not say the bytes are authentic, complete or replayable.
- *Preserved* means the bytes exist in a store. They are not verified until re-hashed on read.
- *Replayed* means a replay ran on a named runtime and produced a result that was compared with the stored one. Only this earns an L2 statement, and only for that runtime class.

What can honestly be claimed: a record with hashes is L0 only. "Replayable" may be said of a run only after a replay, on a named runtime, regenerated the canonical result body and found it equal to the stored one. A hash match with a preserved input says the input is unchanged since hashing. It does not say the input was authentic, the exchange history was correct, or the strategy has an edge. L2 or L3 evidence is never a Risk PASS, trade approval or profitability claim, and the verdict ceiling stays EXPLORATORY (Stage 1 decisions section 6).

## 2. Current-state audit

All paths at `ceba895`.

**Engine closure** (`scripts/backtest/engine.py`, `ENGINE_SOURCE_PATHS`): `backtest/__init__.py`, `backtest/dataset.py`, `backtest/dsl.py`, `backtest/engine.py`, `backtest/evaluator.py`, `dataset_core.py`. This equals the local import closure read from the files' import lines: `engine` imports `backtest.dataset`, `.dsl`, `.evaluator`; `dataset` imports `dataset_core`; `evaluator` imports `dsl`. Everything else is the standard library. Total size 122,106 bytes. Loader identity is the subset `backtest/dataset.py` and `dataset_core.py`. Storage identity is `backtest/runstore.py` (35,408 bytes), which also imports `backtest.engine`.

**Record** (`scripts/backtest/runstore.py`): `FORMAT_VERSION = 2`, `SUPPORTED_VERSIONS = (1, 2)`. One canonical JSON file `run-<32 hex>.json`, `run_id = "run-" + body_sha256[:32]`, published with `O_EXCL` temp, fsync, `link(2)`, root fsync, read-back. It stores the strategy, config, hashes, dataset file hashes, engine file hashes, runtime, trades, metrics and equity curve. **Decoding is strict and version-gated:** `_decode_record` rejects a `format_version` outside `SUPPORTED_VERSIONS` with `RunUnsupportedError` before any other check, then `_keys` requires the envelope (`format_version`, `run_id`, `body_sha256`, `body`), the body (v1: six names; v2: those plus `source_identity`) and `body.result` (exactly the `BacktestResult` dataclass fields) to carry exactly the expected keys, so a missing or unknown field raises `RunIntegrityError`. `body.source_evidence` must equal the constant for its version, and `record` must be byte-for-byte canonical. Consequently any persisted field added to an existing version is rejected by current readers, and any change to a v1 or v2 body changes `body_sha256` and `run_id`. It does not store the input bars, funding records, dataset bytes or source bytes.

**Runtime recorded** (`engine._runtime`): `python_version`, `python_implementation`, `decimal_precision`, `decimal_rounding`. The decimal context is a fixed module-local `DECIMAL_CONTEXT` (precision 50, `ROUND_HALF_EVEN`, `Emin/Emax` of ±999999, traps on `InvalidOperation`, `DivisionByZero` and `Overflow`) in `evaluator.py`, never the global context. The recorded runtime omits `Emin`, `Emax`, traps, the Decimal backend (`_decimal` or `_pydecimal`), OS, architecture and the Python build. `_runtime()` lives in `engine.py`, which is in `ENGINE_SOURCE_PATHS`, so editing it moves the engine source hash. The four pairs are inside `body.result`, so they are inside the hashed body. Adding a pair to `result.runtime` would still decode (it is a list of string pairs), but it would silently change the bytes and ids of newly written v2 records and the engine identity, so it is **not** proposed.

**Dataset path.** `dataset.load_dataset` calls `dataset_core.read_verified_bundle`, which replays `sources.json` (captured, decoded API responses with retrieval times) through `dataset_core.collect` and requires the regenerated files to equal the files on disk and the directory to hold exactly the generated inventory. That inventory is conditional: `bundle_content()` always emits `sources.json`, `candles.csv` and `manifest.json`, and emits `funding.csv` only when the bundle parameter `with_funding` is true. So a bundle has three files (no funding) or four (funding). The CSV files are a deterministic function of `sources.json` and the `dataset_core.py` source. The loader needs every file of the bundle's own inventory. Size limits: manifest 1 MiB, sources 64 MiB, candles 4 MiB, funding 32 MiB (about 101 MiB worst case for a four-file bundle, about 69 MiB for a three-file bundle). Provenance holds `manifest_sha256` and per-file hashes.

**Inputs read at run time.** A search of `scripts/backtest/*.py` and `scripts/dataset_core.py` finds no `os.environ`, `locale`, `time.` or `datetime` use. Package AST guards in `scripts/test_backtest_dsl.py` ban environment, network, process and dynamic-code use apart from named exceptions for `engine.py` and `runstore.py`. A grep found no set iteration that feeds output. This is not proof of absence. See section 4.

**Existing gaps this proposal addresses** (each stated in current docs or code):
1. Source and dataset bytes are not stored; `STORAGE_LIMITATIONS` and Stage 1 decisions 11.10 and 11.11 say replay needs both retrievable.
2. Source hashes read the files on disk at run time, not the bytes the interpreter imported earlier (11.11). `read_source_entries` has a check-then-read TOCTOU gap.
3. `dataset_core.py` is hashed whole, including collector-only functions such as `collect`. A change to code outside the replay path still moves the engine identity. This errs toward over-reporting change, which is safe.
4. `git_commit` is `unavailable`.
5. The runstore verifies a record in isolation. It never checks the dataset bundle that the record names.
6. No retention, quota, deletion or garbage-collection behavior exists, and `.tmp-*` orphans are never cleaned.

## 3. Threat model and non-goals

**Defended against:** accidental corruption (bit rot, truncation, partial writes, interrupted publication); accidental overwrite or id reuse; accidental edit of a source file, dataset file or stored record; a stale or wrong local source or dataset used for a "replay"; malformed, oversized or hostile dataset and record input reaching the parsers; a path or symlink trick in a bundle or store directory.

**Not defended against, and never claimed:** a writer who can rewrite the store and recompute every hash (the current loader accepts such a record, as documented); a malicious Python, standard library or OS; tampering that preserves hashes through a hash collision (SHA-256 is assumed collision resistant, not proven); a hostile or wrong upstream exchange response (hashes show local consistency, not authenticity); first-read provenance or proof the holdout was never read (G-5); a compromised host. A signing key or external timestamp would be needed for tamper evidence. That is out of scope here, and doing it without a key model is rejected.

**Non-goals:** replacing any v1 or v2 behavior; collecting or inventing historical data; a network dependency in the run path; an OS sandbox (AST checks are not one); cross-platform support beyond what is tested; exact funding PnL, liquidation or fill realism; any strategy, OOS or return claim.

## 4. Runtime and environment

| Item | Affects result? | Status | Proposal |
| --- | --- | --- | --- |
| Python implementation and version | Possibly (stdlib `json`, `csv`, `decimal` behavior) | Recorded | **Required.** Keep. |
| Decimal precision and rounding | Yes | Recorded | **Required.** Keep. |
| `Emin`, `Emax`, traps, `capitals`, `clamp` | Yes | Fixed in source, not recorded | Covered by the evaluator source hash. Record in the v3 `runtime_class` block (section 7) as a cheap cross-check. Never added to a v1 or v2 record. |
| Decimal backend (`_decimal` vs `_pydecimal`) | UNKNOWN | Not recorded | **Required** in the v3 `runtime_class` block. Equal results across backends are intended but unverified. |
| OS and architecture | UNKNOWN. No float use is expected in results | Not recorded | Informational in the v3 block. A cross-platform claim needs a test, not an assumption. Whether the runstore AST guard permits collecting them is UNKNOWN; if not, the replay command collects them outside the engine and runstore. |
| Dependency lock | None: the engine path is stdlib only | N/A | Not needed. State "no third-party dependencies" explicitly. If one is ever added, a lock with hashes becomes required. |
| Environment variables, locale, timezone, wall clock | Not read by the audited modules | Not recorded | **Not required.** Add a test that fails if any is read (the AST guards already ban `os.environ`). Record `PYTHONHASHSEED` only if a set-order dependency is found. |
| Canonical serialization version | Yes | `format_version` | **Required.** Keep. |
| Interpreter binary hash and build flags | Unlikely | Not recorded | Optional. Do not promise it. |

Cross-version and cross-platform equality is UNKNOWN. CI runs the whole check on Python 3.14 (`ubuntu-latest`) and 3.9 (`ubuntu-24.04`), but no test compares any result between them.

### 4.1 Computation payload versus environment metadata

A full record is **not** expected to be byte-identical across Python versions: `result.runtime` carries `python_version` (for example `3.9.x` versus `3.14.x`), and a v3 record would add a `runtime_class` block. So determinism across runtimes is defined on a payload, not on the record.

- **Environment metadata (excluded from the payload):** `result.runtime` (all four pairs today), the v3 `reproducibility.runtime_class` block, and the record envelope fields `run_id` and `body_sha256` (derived from the whole body, so they differ whenever the metadata differs).
- **Computation outputs `P_out` (compared across runtimes):** from `body.result` the fields `verdict`, `reasons`, `decisions`, `simulated_bars`, `trades`, `open_position`, `metrics`, `counters`, `equity_curve`. Compared as the canonical JSON bytes the runstore already produces for those fields.
- **Identity fields (checked for equality as inputs, not outputs):** `engine_version`, `config`, `config_sha256`, `strategy_*`, `manifest_sha256`, `dataset_files`, `engine_source_files`, `engine_source_sha256`, `limitations`, `g7_status`. If these differ the two runs had different inputs, and no determinism statement applies.

Rules that follow:
1. Same runtime class (same recorded `runtime`, same `runtime_class`): a replay must reproduce the **whole canonical body** byte for byte (L2).
2. Different runtime class: only `P_out` equality is tested, and the result is labelled `semantically_equal_on_payload`, never "identical record".
3. A `P_out` difference across runtimes is a finding that blocks any L3 claim. It is never normalized away.
4. Each runtime's recorded metadata is tested separately for accuracy (section 9, test 12b). Normalizing metadata for the comparison does not excuse recording it wrongly.

## 5. Design options

### 5.1 Source preservation

| Option | Idea | Pros | Cons | Verdict |
| --- | --- | --- | --- | --- |
| A Hash only (today) | Record hashes | Free | No bytes, so no L1 | Insufficient |
| B Repo snapshot | Archive the whole repository per run | Complete | Hashes unrelated files, large, drags in docs, hooks and skills, and any edit invalidates identity | Rejected |
| C Per-run source bundle | Copy the closure into each run | Self-contained | About 157 KB duplicated per run, and the same file is stored under many ids | Acceptable fallback |
| D Content-addressed objects | Store each file once as `objects/sha256/<aa>/<hex>` and refer to it from a manifest | Dedupes across runs, so the identities stay separate (engine, loader, storage), reuses the existing manifest digests, verifies by re-hash | Needs a store layout and GC rules | **Recommended** |
| E Git object reference | Record a commit | Cheap | Needs child processes (banned in Stage 1), and a commit can be unreachable after a force-push | Rejected as the only mechanism. May be advisory metadata. |

The closure to preserve is exactly `ENGINE_SOURCE_PATHS` plus `STORAGE_SOURCE_PATHS` (and the dependency guard test already keeps the manifest equal to the import closure). Unrelated files stay unhashed. Loader and storage entries are references into the same object store, so a storage-only edit still moves only the storage identity. The interpreter and stdlib are not preserved. They are named in the runtime class and assumed available. The honest statement for replay is "needs a compatible Python", not "needs nothing".

### 5.2 Dataset preservation

Preserve the **whole verified bundle**: `sources.json`, `manifest.json` and `candles.csv`, plus `funding.csv` if and only if the bundle's `with_funding` parameter is true (a three-file or four-file inventory; `funding.csv` is never invented for a bundle that did not request it, and its absence is not a missing file). The loader accepts only a bundle that replays to byte-identical files with exactly that inventory, so every file of the inventory is needed. They carry:
- **Raw-equivalent:** `sources.json`, the captured and decoded API responses plus request bodies and retrieval times. Original HTTP bytes and headers are not retained by the collector. They are unavailable and must not be invented.
- **Normalized:** `candles.csv` (`t`, `T`, `s`, `i`, `o`, `h`, `l`, `c`, `v`, `n` with decimal strings kept) and `funding.csv` (actual millisecond `time`, `coin`, `fundingRate`, `premium`). Row order, deduplication and coverage are fixed by the replay rules in `dataset_core`.
- **Metadata:** `manifest.json` records parameters (market, DEX, interval, range, `as_of_ms`), coverage counts and gaps, duplicate accounting, delisted flag, origin and network, and the limitations.

Storing both forms costs about 101 MiB worst case for a four-file bundle (about 69 MiB without funding), and typical bundles are far smaller (a 4h, one-month candle file is a few KB). The saving from dropping `candles.csv` is small, and would make the loader depend on regenerated bytes, so both are kept. Revisions: the bundle is a frozen snapshot at `as_of_ms`. Whether Hyperliquid revises candles or `fundingHistory` after publication is UNKNOWN (Stage 1 decisions sections 3.1 and 9), so a later re-collection may differ and must be a new bundle with a new manifest hash. Missing bars or funding hours stay missing, and the loader already refuses non-`complete` bundles.

### 5.3 Storage architecture

| Profile | Description | Notes |
| --- | --- | --- |
| **Minimal (recommended)** | Local filesystem under one explicit root: `runs/` (current `run-*.json` files, unchanged), `objects/` (content-addressed sources and dataset files), `datasets/<manifest_sha256>.json` (an archive manifest listing exactly the bundle's inventory, three files or four, with `funding.csv` listed only when the bundle's `with_funding` is true, and their object hashes; the inventory must match the bundle's own `manifest.json` `files` exactly) | Same Linux-local, hard-link-capable assumptions as `runstore`. No network. |
| Optional object storage | An export or import step that copies objects to S3-like storage | Never in the run or replay path. It needs a separate trust and cost review, credentials policy and a decision. Defer. |

Rules for a future store: the root exists and is never created implicitly; objects are written with the same `O_EXCL`, `fsync`, `link(2)`, root-fsync and read-back protocol; an existing object is accepted only after a byte-for-byte re-hash and is never overwritten; per-object and per-store byte quotas are checked before writing; hard-link count and permissions are not trusted: `runstore` does not check `st_nlink` today, the content hash decides, and a second hard-linked name is reported as an anomaly, not as corruption. Failure modes: a full disk or a write, temp-file fsync or `link` error raises before publication, and publishes nothing. A directory fsync error comes **after** the `link`, so the name is already visible; as `store_run` does today it raises and never reports `durably_stored`, and the result is classified "published, durability unconfirmed" and re-verified on read, not rolled back. A record that references objects is published last, so a crash leaves unreferenced objects (harmless garbage) and never a dangling reference. Portability: a store directory is relocatable because references are by hash, not absolute path. Windows and network filesystems stay unsupported.

## 6. Integrity, verification order and trust

**Canonical archive manifest** (new, separate scheme tags, domain-separated like section 11.11): a sorted list of `(path, size, sha256)` entries with `scheme\n` as part of the preimage and length-prefixed paths. Separate schemes for the source archive, the dataset archive and the replay record, so one never validates as another. Paths are canonical, ASCII, relative, sorted by byte order and never normalized, as in `check_source_entries`.

**Verification order** (cheapest and least trusting first; stop at the first failure):
1. Record bytes: size limit, symlink and non-regular refusal, UTF-8, strict JSON, `format_version` known (existing `load_run`).
2. Record hashes and `run_id` (existing).
3. Archive manifests: scheme, canonical entries, recomputed digest.
4. Object presence and size for each entry. Missing means state `unavailable`, never "ok".
5. Re-hash every object read, compare to its entry. A mismatch is corruption.
6. Dataset: replay-verify the bundle with the same offline verifier, and compare its manifest hash with the record.
7. Runtime compatibility: compare the recorded runtime class with the current one. On a mismatch, refuse, or run explicitly as a cross-runtime comparison that can only reach `semantically_equal_on_payload` (section 4.1). Never run silently on a different runtime.
8. Replay: run the preserved engine from the preserved source on the preserved dataset. Same runtime class: compare whole canonical bodies. Different class: compare `P_out` only.

**Corruption and missing artifacts** give a distinct, named state and never a pass. The states fall into three groups:
- *Verification and preservation states, no replay implied:* `verified_l0` (identity checks passed) and `l1_complete` / `l1_incomplete: <missing/corrupt list>` (the preserved bytes are all present and re-hash, or are not). They describe the record and the store only. Reaching them runs no replay, and none of them is an L2 or L3 statement.
- *Completed replay comparisons:* `replayed_equal` (same runtime class, whole body equal), `semantically_equal_on_payload` (different runtime class, `P_out` equal) and `replayed_different` (a replay ran and the compared result differs). Each means a replay ran to completion and was compared with the stored result.
- *No replay:* `replay_refused: <reason>` means a replay was requested but did not run (for example a runtime mismatch, an incomplete L1 or a failed isolation check), so no comparison exists.

A completed replay comparison is reachable only from `l1_complete`; `replay_refused` can be reached from any state. Extra files in an archive are a failure for a manifest-driven check, because the inventory must match exactly (three or four dataset files, as the bundle's own manifest lists).

**Executing preserved code.** Replaying preserved source means running code that was read from storage. That code is trusted exactly as much as the store's write access. Replay therefore must not import from the store in the same process as the current engine. See section 8.

**Limits.** SHA-256 on its own is not tamper-proof (anyone who can write the store can rewrite everything consistently), and the existing runstore says so. These manifests add detection of accidental change only. Retention and deletion: deleting an object downgrades dependent records to `l1_incomplete`; the record is never rewritten. A hold or quota policy is a maintainer decision (section 11).

## 7. Compatibility and migration

**Decision: any new persisted field requires an explicit new record version (v3). No field, key, constant or pair is added to a v1 or v2 record, body, result or `runtime` list.**

Why not an additive change to v2 (alternatives considered, all rejected as the primary design):

| Alternative | Why it fails the compatibility requirement |
| --- | --- |
| Extra key in the v2 body or envelope | `_keys` rejects unknown fields, so every current reader fails it, and it changes `body_sha256` and the id. |
| Extra pairs in `result.runtime` | Decodes, but changes bytes and ids of newly written v2 records, requires editing `engine.py` (moving the engine source hash and raising an `ENGINE_VERSION` question), and gives "v2" two meanings. |
| Optional field with a default | The decoder has no optional fields; adding one is a decoder change that old readers do not have. |
| Sidecar file `run-<id>.repro.json` | Leaves v1 and v2 files untouched, so it is compatible. The record cannot commit to it, so it adds a second, unbound document and weakens the claim. Acceptable only as a fallback for archiving old runs (below), not for new runs. |

**v1 records:** unchanged. Digest formula, four-basename entries, evidence statement and `legacy-v1` scheme stay exactly as written. They are never rewritten, never given a v2 digest, and never compared with one.

**v2 records:** unchanged. Decoding stays pure and reads no local file.

**v3 record (future, maintainer-approved only):**
- Envelope: `format_version: 3`, `run_id`, `body_sha256`, `body`, with `run_id = "run-" + body_sha256[:32]` as today.
- Body: every v2 key with the same meaning (`record_kind`, `result`, `git_commit`, `storage_status`, `source_evidence`, `source_identity`, `storage_limitations`) plus one new key, `reproducibility`. `body.result` keeps exactly the current `BacktestResult` field set and is decoded by the unchanged `_decode_result`; `result.runtime` keeps its four pairs. New environment data lives only in `reproducibility.runtime_class`, so the section 4.1 split is structural.
- `reproducibility` = `{scheme, source_archive: {scheme, manifest_sha256, entry_count}, dataset_archive: {scheme, manifest_sha256, bundle_manifest_sha256}, runtime_class: {python_version, python_implementation, decimal_backend, decimal_prec, rounding, Emin, Emax, traps, capitals, clamp, os, arch (informational)}, replay: {status: "not_attempted"}}`. A record is written before any replay, so it can only ever say `not_attempted`; replay outcomes are separate documents (section 6 states), never edits of the record.
- `source_evidence` for v3 is a new constant that cannot equal the v1 or v2 constants, and it may claim preservation only through the archive digests, never `replayable_from_record_alone: true`.
- Decoder: add 3 to `SUPPORTED_VERSIONS` and dispatch on version. The v1 and v2 name tuples, constants and code paths stay byte-for-byte what they are. v3 uses its own tuple. A v3 body under `format_version` 2 (or the reverse) fails the strict key check, as it does today.
- Writer: `FORMAT_VERSION` stays 2 until a maintainer approves the switch. Dual-writing is not proposed. After the switch the same result gets a different id in v3 than it had in v2, and the two are never merged or deduplicated implicitly.
- Forward compatibility is **not** provided: a reader built before v3 reports a v3 record as `RunUnsupportedError`, by the existing rule. That is the intended failure, not a silent skip.
- The runtime-class collector must not edit `engine.py`. It lives in the runstore (or a module outside the engine closure) so the engine identity and `ENGINE_VERSION` do not move because of v3. A runstore edit moves only the storage identity, which is separate by design.

**Proof obligations before v3 ships** (all must be mechanical tests, section 9, test 15): committed v1 and v2 record bytes decode to the same `StoredRun` fields and `run_id` before and after the change; their `body_sha256` and canonical bytes are unchanged; unknown-field rejection for v1 and v2 is unchanged; v2 verification does not read the new block; and an old record is never reclassified by the new code.

**Classification of old records** (computed at read time, never stored back): v1 or v2 with no archive is `identity_only`: the identity can be compared with local files, nothing more. If a user later supplies a matching bundle, the state can be `l1_supplied_externally` for that session only, with the original record untouched. A v1 or v2 record can never be called replayable from its own bytes. No replay claim is added retroactively.

**Supplying artifacts later:** an operator may preserve the source files that today hash to a v2 record's entries, and the dataset bundle matching its `manifest_sha256`, into a store. The match is checked by hash. The store entry is new data and the record is not edited. A v1 record names only four basenames and a legacy digest, and its sources cannot be mapped to the v2 closure, so a v1 record stays `identity_only` unless the exact legacy-digest files are supplied.

## 8. Security and isolation

- **Untrusted dataset:** the existing loader already refuses symlinks and non-regular files, bounds file sizes (1, 64, 4 and 32 MiB), requires exactly the expected inventory, and rejects over-long funding requests. Keep these limits and apply them again when copying a bundle into the store. Count rows and total bytes before parsing, refuse a bundle larger than the quota, and never follow manifest-supplied paths.
- **Untrusted stored artifacts:** an object store entry is data until its hash is checked. Path rules for the store: names are derived only from a validated 64-hex hash, with fixed prefixes, so a record cannot name an arbitrary path. Open with `O_NOFOLLOW` relative to a directory descriptor, as `runstore` does. Treat a symlink or non-regular file at an object name as corruption. A hard-link count other than 1 is reported but is not by itself a failure (the bytes are re-hashed either way).
- **Compression:** the proposal stores raw bytes and adds no decompression. If compressed archives are ever added, they need a hard output limit enforced while streaming, a member-count limit and no nested archives. Decompression bombs are otherwise excluded by not decompressing.
- **Resource exhaustion:** per-object, per-run and per-store byte quotas; a cap on objects per manifest; JSON depth and size caps as in `_parse`.
- **Replaying preserved source:** this is the real risk. It is code execution from a file. A replay must run in a separate child process started by a human-invoked replay command, with a temporary directory copy of the preserved source, `-I -S` style isolation, no network, no environment beyond what Python needs and resource limits. That process is a stronger defense than an AST check, but it is **not** a security sandbox, because the process still has the user's file and kernel access. A strong claim would need an OS-level or VM sandbox. This conflicts with Stage 1's no-subprocess rule for the engine, so replay must live outside the engine and runstore and be a separate decision (section 11).

## 9. Test strategy

Adversarial and deterministic tests, each with a negative case, in the style of `test_backtest_runstore.py` and the journeys in `cli_journeys.py`:

1. **One-byte change:** flip each byte class (manifest, source object, dataset file, record) and expect a specific named failure and no partial pass.
2. **Missing and extra:** remove an object, add an unlisted file, remove a manifest entry, duplicate an entry.
3. **Tampered manifest:** edit entries without recomputing the digest, and with recomputing it. The second is accepted by design, so assert the documented limit.
4. **Path rules:** unsorted, duplicate, absolute, backslash, `..`, non-ASCII and upper-case paths; Unicode normalization variants; case-insensitive filesystem collisions.
5. **Symlinks and hard links:** symlinked object, symlinked directory component, FIFO, device, hard-linked second name, dangling link at the final name.
6. **Interrupted writes:** kill before and after each step (temp write, fsync, link, unlink, root fsync); inject `fsync` and `link` errors and disk-full errors; expect no dangling reference, only orphan objects or temp files. An injected failure before `link` publishes nothing. An injected directory-fsync failure after `link` leaves the name visible, raises, never reports `durably_stored`, and the next read re-verifies it.
7. **Duplicate ids and objects:** same hash written twice (idempotent after re-hash); same name with different bytes; concurrent writers (exactly one publication per object).
8. **Runtime mismatch:** a different Python version, implementation or Decimal context is a different runtime class: the replay is `replay_refused`, or an explicit cross-runtime run that can reach only `semantically_equal_on_payload`, never `replayed_equal`.
9. **Unavailable old artifacts:** v1 and v2 records with no store classify as `identity_only` and are never reported replayable. The byte-exact v1 fixture stays.
10. **Dataset gaps and revisions:** an `incomplete` bundle is refused; two bundles for the same range with different content have different manifest hashes and are not conflated.
11. **Same-runtime deterministic replay:** replay twice, in two processes on the same runtime class, with different `PYTHONHASHSEED`, locale and `TZ`, and compare the **whole canonical body** byte for byte (valid here because `result.runtime` is equal by construction).
12. **Cross-version determinism on the payload:** compute `P_out` (section 4.1) from the same preserved inputs on Python 3.9 and 3.14 (the two CI jobs), and compare each with one committed golden `P_out` file, so equality across versions follows without both runs sharing a process. Compare the identity fields first and fail as "inputs differ" if they differ. **Do not compare whole records, `run_id` or `body_sha256` across versions**: they must differ because `python_version` differs. The golden is regenerated only by a deliberate, reviewed engine change. A negative control: perturb one trade price in a copy of `P_out` and require the comparison to fail.
12b. **Recorded runtime is accurate, per runtime:** on each CI job, assert that the recorded `python_version` equals `sys.version.split()[0]`, `python_implementation` equals `sys.implementation.name`, precision and rounding equal the evaluator's `DECIMAL_CONTEXT`, and (v3) the recorded Decimal backend equals the backend actually imported. Negative cases: a record whose recorded runtime was edited fails the comparison against the current runtime and is `replay_refused` or cross-runtime, never `replayed_equal`.
13. **Resource limits:** oversized object, oversized manifest, entry-count bomb, deeply nested JSON; all must fail fast without reading the whole input.
14. **Regression:** v1 digest fixtures, v2 digest fixtures and `check.sh` stay green and unchanged.
15. **v1, v2 and v3 compatibility:** committed v1 and v2 record fixtures decode unchanged (same `run_id`, `body_sha256`, canonical bytes, `StoredRun`); a v2 record with an added `reproducibility` key, or any unknown key in the envelope, body or result, is still rejected; a v1 record carrying `source_identity` is still rejected; a v3 record with the block missing or with an extra key is rejected; a v3 body under `format_version` 2 is rejected; a v3 record read by the pre-v3 decoder (kept as a fixture reader) raises `RunUnsupportedError`; v3 constants never equal v1 or v2 constants (domain separation).

Per [CONTRIBUTING.md](../CONTRIBUTING.md), prefer a command journey or a boundary contract over many unit tests.

## 10. Phased delivery

Each stage is one reviewed PR with its own approval, and it stops, rather than continuing, when a stop condition is met.

| Stage | Scope | Acceptance criteria | Stop conditions |
| --- | --- | --- | --- |
| R0 Decisions | Maintainer answers section 11, records them in `STAGE1_DECISIONS.md` | Decisions written and cited | Any answer contradicts a Stage 1 decision |
| R1 Evidence (required) | **Tests only, no persisted-format change.** A committed golden `P_out` and cross-version payload test (test 12), the per-runtime recorded-metadata accuracy test (12b) against the existing four `runtime` pairs, and an environment-independence test (hash seed, locale, `TZ`). No edit to `engine.py`, `runstore.py` or any record. | The canonical `P_out` bytes equal the committed golden exactly on both Python 3.9 and 3.14 (zero tolerance, no "minimal" or documented difference is accepted); recorded `python_version`, implementation, precision and rounding are accurate on each job; no v1 or v2 byte, id or hash changes; `scripts/check.sh` unchanged in meaning | Any `P_out` difference on either Python, however small or well explained, is reported as a mismatch and stops the cross-version and L3 claim; it is never normalized away or waived inside R1. L2 may then be claimed only for the runtime class actually verified. Any need to add a field to an existing record stops R1 and moves to R3 |
| R2 Preservation store (required) | Content-addressed object store and archive manifests for sources and one dataset bundle, with quotas; no replay yet | Tests 1 to 7 and 13 pass; `l1_complete` is reachable and `l1_incomplete` is reported for any missing or corrupt entry | The store needs a new dependency, a network call or a weaker write protocol |
| R3 Record v3 (required) | New `format_version` 3 with the `reproducibility` block and `runtime_class` (Decimal backend, full context, OS and arch), version-dispatched decoder, old-record classification, compatibility fixtures. The runtime-class collector stays out of `engine.py`. | Tests 9, 14 and 15 pass; committed v1 and v2 fixtures decode to identical results, ids and canonical bytes; `FORMAT_VERSION` switch only with explicit maintainer approval | Any change to an existing v1 or v2 digest, canonical byte, decode result or rejection; any edit to `engine.py` that moves the engine identity |
| R4 Replay (required for L2) | A human-invoked replay command in an isolated child process, outside the engine package. Same runtime class: whole-body comparison. Different class: `P_out` comparison only. | Tests 8, 11 and 12b pass (12 already passed in R1); a replay prints the runtime class and the comparison mode, and reports `replayed_equal` only for a same-class whole-body match | The isolation cannot meet section 8, or it requires relaxing the engine's no-subprocess rule |
| R5 Archival (optional) | Retention policy, GC of unreferenced objects, export or import to object storage | Separate cost, trust and credential review | Any step needs a secret, a paid service or a network call in the run path |

R1 to R4 give L2 on a named runtime. L3 needs the R1 payload evidence on every runtime it is claimed for and a maintainer-approved payload definition (section 4.1). R5 is not needed for replay.

## 11. Unresolved questions and UNKNOWN facts

**Decisions needed (maintainer):**
1. Are L2 replay and a store worth their cost and complexity, given EXPLORATORY is the ceiling?
2. May replay run a preserved-source child process, given the Stage 1 no-subprocess rule? If not, R4 is blocked and L2 reduces to "verify the preserved bytes, then run the current engine only if its hash matches", which is weaker.
3. Retention, quota and deletion policy; who may delete objects.
4. Should the store keep sources for failed or NO RESULT runs?
5. Is a signing key or external timestamp ever acceptable? Otherwise no tamper-evidence is claimed.

**UNKNOWN (not established by this audit):**
- Whether the computation payload `P_out` is byte-identical across Python 3.9 and 3.14, across Decimal backends, or across OS and architecture. CI runs both Pythons on Ubuntu images only, and no test compares any result across them. Whole-record equality across Python versions is **not** expected and is not tested.
- Whether the runstore AST guard allows collecting OS and architecture for a v3 `runtime_class`.
- Whether `P_out` defined as in section 4.1 is the right set (a maintainer may add or remove fields).
- Whether Hyperliquid revises candles or funding history after publication (Stage 1 decisions section 9).
- Original HTTP bytes and headers. The collector does not keep them.
- Evaluator cost at the window limit (Stage 1 decisions section 9), which sets replay time and timeout limits.
- Whether the search for set-order, locale, timezone and environment dependence is exhaustive. It was a grep and a read of the module imports and AST guards, not a proof.
- macOS and network filesystem behavior of the store protocol.

**Assumptions:** the engine stays stdlib-only; Linux local filesystem with hard links; SHA-256 remains acceptable; `ENGINE_SOURCE_PATHS` stays the import closure as enforced by `SourceIdentityTest`.

**Recommended next step:** a maintainer review of this document and answers to section 11, then R1 as the smallest PR, since it can falsify the replay premise (cross-version equality) before any store is built.

Evidence method: read-only. Repository files were read and `git`/`gh` queried for ancestry. Revision 2 re-read `runstore.py` (`_keys`, `_decode_body`, `_decode_record`, `store_run`), `engine.py` (`_runtime`, `read_source_entries`), `.github/workflows/ci.yml` and the AST-guard tests at `ceba895`. The `check_npm_package.py` and `check_manifests.py` checks were run once with a placeholder docs file to confirm a docs-only addition is accepted. No repository code, test, dependency, network or exchange action was used.
