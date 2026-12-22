"""Durable, integrity-checked storage for one completed backtest run (Stage 1, G-7).

Contract: docs/STAGE1_DECISIONS.md section 11.10 (and G-5, G-7, section 11.9). Offline only: no
network, no child process, no credential or env-var read, no eval or dynamic import, and no
object deserialisation (JSON data only). It places no order and a stored run is evidence only: it is not a Risk PASS, not trade
approval and not proof of profitability or of future performance.

Layout and format (format_version 2; version 1 records are still decoded exactly as written, never rewritten)
    <root>/run-<32 lowercase hex>.json   one canonical JSON file per run, no other file is read
    <root>/.tmp-*                        an unpublished temporary name; never loaded, never deleted

The file is canonical JSON (sorted keys, compact separators, ASCII, no floats, Decimals as exact
strings) of {"format_version", "run_id", "body_sha256", "body"}. `body_sha256` is the SHA-256 of
the canonical body and `run_id` is "run-" plus its first 32 hex digits, so the identity is derived
from the content and contains no circular field. Loading recomputes both, requires the file to be
byte-for-byte canonical, and validates every field strictly. Anything else fails closed.

Publication (no overwrite, evidence in docs 11.10): the complete record is written to a fresh
`.tmp-*` name (O_CREAT|O_EXCL|O_NOFOLLOW), fsynced, then published with link(2). link never
replaces: it fails with EEXIST if the destination is a file, a directory (empty or not) or a
symlink (even a dangling one). rename(2) is NOT used because it replaces an empty destination
directory. The final name therefore either does not exist or holds a complete record. Every
operation is relative to a directory descriptor opened on the root with O_NOFOLLOW.

What this does NOT give you: it is not tamper-proof. Anyone who can write to the directory can
delete a run, or replace it with a different record whose hashes are recomputed consistently, and
this module cannot detect that. Hashes show internal consistency only and cannot establish
trusted first-read provenance (G-5). Append-only behaviour is not enforceable on a local
filesystem. Parent directories of the root are not checked for symlinks. The record keeps source
hashes for the documented manifests only (engine, dataset loader, storage; section 11.11). It is not a source snapshot and does not contain the
dataset bytes, so a run is not replayable from the record alone. The git commit is recorded as
unavailable: no child process may be started in Stage 1.
"""
import errno
import hashlib
import json
import os
import re
import stat
from dataclasses import asdict, dataclass, fields, replace
from decimal import Decimal
from typing import Callable, Dict, Optional, Tuple

from backtest import engine as _engine
from backtest.engine import BacktestResult, OpenPosition, Trade

FORMAT_VERSION = 2  # what save writes
SUPPORTED_VERSIONS = (1, 2)  # what load decodes. Version 1 is decoded exactly as before and is never rewritten.
LEGACY_SCHEME = "legacy-v1"
RECORD_KIND = "hypergrok.backtest.run"
MAX_RECORD_BYTES = 64 * 1024 * 1024
RUN_ID_PATTERN = re.compile(r"^run-[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_TEMP_PREFIX = ".tmp-"
_TEMP_ATTEMPTS = 8
_DIRFD_OPS = (os.open, os.link, os.unlink)  # the platform capabilities that are checked, captured before any test double

GIT_COMMIT = {"status": "unavailable", "reason": "child processes are prohibited in Stage 1, so the git commit cannot be read"}
# format_version 1 evidence statement, decoded exactly as it was written. Never edit.
SOURCE_EVIDENCE_V1 = {
    "kind": "source_hashes_only",
    "covers": list(_engine.LEGACY_SOURCE_FILES),
    "complete_source_snapshot": False,
    "dataset_bytes_stored": False,
    "replayable_from_record_alone": False,
}
# format_version 2: the source identity is a set of separate, explicit manifests (see `source_identity`).
SOURCE_EVIDENCE_V2 = {
    "kind": "source_hashes_only",
    "complete_source_snapshot": False,
    "dataset_bytes_stored": False,
    "replayable_from_record_alone": False,
    "identity_is_not_replayability": True,
    "hashes_are_not_tamper_proof": True,
}
# Persisted inside the hashed body. A record is written BEFORE it is published, so it can never attest
# its own publication or durability; it says so explicitly. `BacktestResult.g7_status` stays the
# engine's computation-time statement and is never rewritten.
STORAGE_RECORD_STATUS = {
    "status": "pending_publication",
    "meaning": "written before atomic publication; this record cannot attest its own publication or durability",
}
# Values of StoredRun.storage_status. Only store_run (publish, root fsync, read-back) yields DURABLY_STORED.
STATUS_UNVERIFIED_BYTES = "unverified_bytes"  # decode_record: bytes only, no file or publication evidence
STATUS_PUBLISHED = "published"  # load_run: read from a regular published file and verified; durability not asserted
STATUS_DURABLY_STORED = "durably_stored"
STORAGE_LIMITATIONS = (
    "This record is local-file bookkeeping. It is not tamper-proof and cannot prove trusted first-read provenance: anyone who can write the directory can delete a run or rewrite it with consistent hashes.",
    "Append-only behaviour is not enforced. Only accidental overwrite is refused, and only inconsistent edits are detected.",
    "The git commit is unavailable (child processes are prohibited in Stage 1). The engine source hash covers only the listed engine files and is not a complete source snapshot.",
    "The dataset bytes and the engine source are not stored. Replay needs the dataset bundle matching the stored hashes and the engine source matching the stored hash.",
    "A stored run is evidence about one dataset under stated assumptions. It is not a Risk PASS or trade approval and does not show future profitability.",
)


class RunStoreError(Exception):
    """Base class. Messages are '<where>: <reason>' and never contain an absolute path."""


class RunExistsError(RunStoreError):
    pass


class RunNotFoundError(RunStoreError):
    pass


class RunIntegrityError(RunStoreError):
    pass


class RunUnsupportedError(RunStoreError):
    pass


@dataclass(frozen=True)
class StoredRun:
    run_id: str
    body_sha256: str
    format_version: int
    result: BacktestResult
    git_commit_status: str
    git_commit_reason: str
    storage_limitations: Tuple[str, ...]
    storage_status: str
    source_scheme: str = LEGACY_SCHEME  # "legacy-v1" (four files, no domain tag) or the v2 engine scheme
    source_components: Tuple[Tuple[str, str], ...] = ()  # (component name, sha256) for v2; empty for legacy-v1
    source_component_files: Tuple[Tuple[str, Tuple[Tuple[str, str], ...]], ...] = ()  # (component name, recorded entries)


# ---- Canonical JSON -----------------------------------------------------------------


def _canonical_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _no_float(text):
    raise ValueError("floating-point numbers are not allowed")


def _no_constant(text):
    raise ValueError("non-finite constants are not allowed")


def _strict_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _parse(data: bytes):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RunIntegrityError("record: not valid UTF-8") from None
    try:
        return json.loads(text, object_pairs_hook=_strict_object, parse_float=_no_float, parse_constant=_no_constant)
    except RecursionError:
        raise RunIntegrityError("record: nesting too deep") from None
    except ValueError as exc:
        reason = str(exc) if str(exc) in ("duplicate key", "floating-point numbers are not allowed", "non-finite constants are not allowed") else "not valid JSON"
        raise RunIntegrityError(f"record: {reason}") from None


# ---- Encoding (result -> JSON-able tree) --------------------------------------------


def _enc(value, path: str):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise RunIntegrityError(f"{path}: Decimal must be finite")
        return {"decimal": str(value)}
    if isinstance(value, (tuple, list)):
        return [_enc(item, f"{path}[{i}]") for i, item in enumerate(value)]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: _enc(v, f"{path}.{k}") for k, v in value.items()}
    raise RunIntegrityError(f"{path}: unsupported type {type(value).__name__}")


def _encode_result(result) -> dict:
    if not isinstance(result, BacktestResult):
        raise RunIntegrityError("result: must be a BacktestResult")
    return {k: _enc(v, f"result.{k}") for k, v in asdict(result).items()}  # asdict also turns Trade / OpenPosition into dicts


# ---- Strict decoding / validation ---------------------------------------------------


def _bad(path, reason):
    return RunIntegrityError(f"{path}: {reason}")


def _keys(value, path, expected):
    if not isinstance(value, dict):
        raise _bad(path, "must be an object")
    missing = sorted(set(expected) - set(value))
    if missing:
        raise _bad(path, f"missing field '{missing[0]}'")
    extra = sorted(set(value) - set(expected))
    if extra:
        raise _bad(path, f"unknown field '{extra[0]}'")


def _str(value, path):
    if not isinstance(value, str):
        raise _bad(path, "must be a string")
    return value


def _int(value, path):
    if not isinstance(value, int) or isinstance(value, bool):
        raise _bad(path, "must be an integer")
    return value


def _bool(value, path):
    if not isinstance(value, bool):
        raise _bad(path, "must be a boolean")
    return value


def _dec(value, path):
    _keys(value, path, ("decimal",))
    text = _str(value["decimal"], f"{path}.decimal")
    try:
        number = Decimal(text)
    except ArithmeticError:
        raise _bad(path, "not a Decimal string") from None
    if not number.is_finite() or str(number) != text:
        raise _bad(path, "not a canonical finite Decimal string")
    return number


def _opt(fn):
    return lambda value, path: None if value is None else fn(value, path)


def _hash(value, path):
    if not isinstance(value, str) or not _HEX64.match(value):
        raise _bad(path, "must be 64 lowercase hex digits")
    return value


def _list(value, path, item):
    if not isinstance(value, list):
        raise _bad(path, "must be a list")
    return tuple(item(v, f"{path}[{i}]") for i, v in enumerate(value))


def _pair(first, second):
    def decode(value, path):
        if not isinstance(value, list) or len(value) != 2:
            raise _bad(path, "must be a two-element list")
        return (first(value[0], f"{path}[0]"), second(value[1], f"{path}[1]"))
    return decode


def _scalar(value, path):
    if value is None:
        return None
    if isinstance(value, dict):
        return _dec(value, path)
    if isinstance(value, (bool, int, str)):
        return value
    raise _bad(path, "unsupported value type")


_KINDS: Dict[str, Callable] = {"s": _str, "i": _int, "b": _bool, "d": _dec, "d?": _opt(_dec)}
_TRADE_KINDS = {
    "side": "s", "decision_index": "i", "entry_bar_index": "i", "entry_open_time_ms": "i", "entry_reference": "d",
    "entry_price": "d", "quantity": "d", "notional": "d", "stop_level": "d", "target_level": "d?", "exit_bar_index": "i",
    "exit_bar_close_time_ms": "i", "exit_reason": "s", "exit_reference": "d", "exit_price": "d", "entry_fee": "d",
    "exit_fee": "d", "slippage_cost": "d", "gross_pnl": "d", "net_pnl": "d", "bars_held": "i", "stop_gap": "b",
    "same_bar_stop_and_target": "b",
}
_OPEN_KINDS = {
    "side": "s", "entry_bar_index": "i", "entry_price": "d", "quantity": "d", "notional": "d", "stop_level": "d?",
    "target_level": "d?", "mark_price": "d", "unrealised_mtm_pnl": "d", "entry_fee": "d",
}
# Fail closed at import if the engine's result types change without this module being updated.
if set(_TRADE_KINDS) != {f.name for f in fields(Trade)} or set(_OPEN_KINDS) != {f.name for f in fields(OpenPosition)}:
    raise RuntimeError("runstore does not match backtest.engine.Trade / OpenPosition; update the storage format")


def _record(kinds, cls):
    def decode(value, path):
        _keys(value, path, kinds)
        return cls(**{name: _KINDS[kind](value[name], f"{path}.{name}") for name, kind in kinds.items()})
    return decode


_RESULT_FIELDS = tuple(f.name for f in fields(BacktestResult))


def _decode_result(value, path="body.result", legacy=False) -> BacktestResult:
    _keys(value, path, _RESULT_FIELDS)
    p = lambda name: f"{path}.{name}"  # noqa: E731
    pairs_ss = _pair(_str, _str)
    out = {
        "verdict": _str(value["verdict"], p("verdict")),
        "reasons": _list(value["reasons"], p("reasons"), _str),
        "engine_version": _str(value["engine_version"], p("engine_version")),
        "config": _list(value["config"], p("config"), pairs_ss),
        "config_sha256": _opt(_hash)(value["config_sha256"], p("config_sha256")),
        "strategy_name": _opt(_str)(value["strategy_name"], p("strategy_name")),
        "strategy_content": _opt(_str)(value["strategy_content"], p("strategy_content")),
        "strategy_sha256": _opt(_hash)(value["strategy_sha256"], p("strategy_sha256")),
        "manifest_sha256": _opt(_hash)(value["manifest_sha256"], p("manifest_sha256")),
        "dataset_files": _list(value["dataset_files"], p("dataset_files"), _pair(_str, _hash)),
        "engine_source_files": _list(value["engine_source_files"], p("engine_source_files"), _pair(_str, _hash)),
        "engine_source_sha256": _opt(_hash)(value["engine_source_sha256"], p("engine_source_sha256")),
        "runtime": _list(value["runtime"], p("runtime"), pairs_ss),
        "decisions": _int(value["decisions"], p("decisions")),
        "simulated_bars": _int(value["simulated_bars"], p("simulated_bars")),
        "trades": _list(value["trades"], p("trades"), _record(_TRADE_KINDS, Trade)),
        "open_position": _opt(_record(_OPEN_KINDS, OpenPosition))(value["open_position"], p("open_position")),
        "metrics": _list(value["metrics"], p("metrics"), _pair(_str, _scalar)),
        "counters": _list(value["counters"], p("counters"), _pair(_str, _int)),
        "equity_curve": _list(value["equity_curve"], p("equity_curve"), _pair(_int, _dec)),
        "limitations": _list(value["limitations"], p("limitations"), _str),
        "g7_status": _str(value["g7_status"], p("g7_status")),
    }
    _consistency(out, path, legacy)
    return BacktestResult(**out)


def _consistency(r, path, legacy=False):
    """Internal consistency of the identity hashes. This is bookkeeping, not tamper-proofing."""
    if r["strategy_sha256"] is not None:
        if r["strategy_content"] is None or _sha256_bytes(r["strategy_content"].encode("utf-8")) != r["strategy_sha256"]:
            raise _bad(f"{path}.strategy_sha256", "does not match the SHA-256 of strategy_content")
    if r["config_sha256"] is not None:
        text = json.dumps([list(pair) for pair in r["config"]], separators=(",", ":"))
        if _sha256_bytes(text.encode("utf-8")) != r["config_sha256"]:
            raise _bad(f"{path}.config_sha256", "does not match the SHA-256 of config")
    files, digest = r["engine_source_files"], r["engine_source_sha256"]
    if (digest is None) != (not files):
        raise _bad(f"{path}.engine_source_sha256", "must be present exactly when engine_source_files is not empty")
    if digest is not None:
        if legacy:  # the original formula, original order, original bytes
            expected = _engine.legacy_source_digest(files)
        else:
            try:
                expected = _engine.source_manifest_digest(_engine.ENGINE_SCHEME, files)
            except ValueError as exc:
                raise _bad(f"{path}.engine_source_files", str(exc)) from None
        if expected != digest:
            raise _bad(f"{path}.engine_source_sha256", "does not match the SHA-256 of engine_source_files")


def _component(value, path, scheme, engine_files):
    if value is None:
        return None
    _keys(value, path, ("scheme", "files", "sha256"))
    if value["scheme"] != scheme:
        raise RunUnsupportedError(f"{path}.scheme: unsupported source identity scheme")
    files = _list(value["files"], f"{path}.files", _pair(_str, _hash))
    digest = _hash(value["sha256"], f"{path}.sha256")
    if not files:
        raise _bad(f"{path}.files", "must not be empty")
    try:
        expected = _engine.source_manifest_digest(scheme, files)
    except ValueError as exc:
        raise _bad(f"{path}.files", str(exc)) from None
    if expected != digest:
        raise _bad(f"{path}.sha256", "does not match the SHA-256 of files")
    return files, digest


def _decode_identity(value, result):
    """v2 `source_identity`: verified against the result's engine manifest. Returns ((loader), (storage))."""
    _keys(value, "body.source_identity", ("scheme", "components"))
    if value["scheme"] != _engine.ENGINE_SCHEME:
        raise RunUnsupportedError("body.source_identity.scheme: unsupported source identity scheme")
    comps = value["components"]
    _keys(comps, "body.source_identity.components", ("dataset_loader", "storage"))
    loader = _component(comps["dataset_loader"], "body.source_identity.components.dataset_loader", _engine.LOADER_SCHEME, None)
    storage = _component(comps["storage"], "body.source_identity.components.storage", _engine.STORAGE_SCHEME, None)
    if result.engine_source_sha256 is None:
        if loader is not None or storage is not None:
            raise _bad("body.source_identity.components", "must be null when the engine source identity is absent")
    else:
        if loader is None or storage is None:
            raise _bad("body.source_identity.components", "dataset_loader and storage are required with an engine source identity")
        engine_files = tuple(tuple(e) for e in result.engine_source_files)
        # Structural completeness against the declared v2 engine contract: exactly ENGINE_SOURCE_PATHS, in that
        # canonical order, so a missing, extra, duplicate or unsorted engine entry is refused even when the
        # manifest digest was recomputed consistently. This reads no local file and does not show that the
        # stored hashes match current local bytes; only a local comparison does.
        if tuple(p for p, _ in engine_files) != _engine.ENGINE_SOURCE_PATHS:
            raise _bad("body.result.engine_source_files", "paths are not the declared engine manifest")
        # Exact relationship, not a path-set check: the loader manifest is precisely the engine entries whose path
        # is a declared loader path (same path AND same digest), with no missing, extra or reordered entry.
        loader_entries = tuple(tuple(e) for e in loader[0])
        if tuple(p for p, _ in loader_entries) != _engine.LOADER_SOURCE_PATHS:
            raise _bad("body.source_identity.components.dataset_loader.files", "paths are not the declared dataset-loader manifest")
        if loader_entries != tuple(e for e in engine_files if e[0] in _engine.LOADER_SOURCE_PATHS):
            raise _bad("body.source_identity.components.dataset_loader.files", "must equal the matching entries of engine_source_files exactly")
        # The storage paths are part of the scheme's declared contract. This reads no local file: it only refuses
        # a record that omits, adds or renames a storage file relative to hypergrok.storage-source.v1.
        if tuple(p for p, _ in storage[0]) != _engine.STORAGE_SOURCE_PATHS:
            raise _bad("body.source_identity.components.storage.files", "paths are not the declared storage manifest")
        if {p for p, _ in storage[0]} & {p for p, _ in engine_files}:
            raise _bad("body.source_identity.components.storage.files", "storage files must not be part of the engine identity")
    return loader, storage


def _build_identity(result) -> dict:
    if result.engine_source_sha256 is None:
        return {"scheme": _engine.ENGINE_SCHEME, "components": {"dataset_loader": None, "storage": None}}
    if tuple(p for p, _ in result.engine_source_files) != _engine.ENGINE_SOURCE_PATHS:
        raise RunStoreError("result.engine_source_files: not the current engine source manifest; nothing was stored")
    lfiles, ldigest = _engine.loader_sources(result.engine_source_files)
    try:
        sfiles, sdigest = _engine.storage_sources()
    except OSError:
        raise RunStoreError("storage source identity: the storage module could not be hashed; nothing was stored") from None
    return {"scheme": _engine.ENGINE_SCHEME, "components": {
        "dataset_loader": {"scheme": _engine.LOADER_SCHEME, "files": [list(e) for e in lfiles], "sha256": ldigest},
        "storage": {"scheme": _engine.STORAGE_SCHEME, "files": [list(e) for e in sfiles], "sha256": sdigest}}}


def _build_body(result) -> dict:
    return {
        "record_kind": RECORD_KIND,
        "result": _encode_result(result),
        "git_commit": dict(GIT_COMMIT),
        "storage_status": dict(STORAGE_RECORD_STATUS),
        "source_evidence": dict(SOURCE_EVIDENCE_V2),
        "source_identity": _build_identity(result),
        "storage_limitations": list(STORAGE_LIMITATIONS),
    }


def _decode_body(body, version=FORMAT_VERSION):
    legacy = version == 1
    names = ("record_kind", "result", "git_commit", "storage_status", "source_evidence", "storage_limitations")
    _keys(body, "body", names if legacy else names[:5] + ("source_identity",) + names[5:])
    if body["record_kind"] != RECORD_KIND:
        raise _bad("body.record_kind", "unsupported record kind")
    if body["git_commit"] != GIT_COMMIT:
        raise _bad("body.git_commit", "must record the git commit as unavailable")
    if body["storage_status"] != STORAGE_RECORD_STATUS:
        raise _bad("body.storage_status", "a persisted record must carry the pending_publication status")
    if body["source_evidence"] != (SOURCE_EVIDENCE_V1 if legacy else SOURCE_EVIDENCE_V2):
        raise _bad("body.source_evidence", "does not match the source-hash-only evidence statement")
    limits = _list(body["storage_limitations"], "body.storage_limitations", _str)
    if not limits:
        raise _bad("body.storage_limitations", "must not be empty")
    result = _decode_result(body["result"], legacy=legacy)
    identity = None if legacy else _decode_identity(body["source_identity"], result)
    return result, limits, identity


def _encode_record(result) -> Tuple[str, bytes]:
    body = _build_body(result)
    _decode_body(json.loads(_canonical_bytes(body).decode("ascii")))  # the same strict validation a reload applies
    digest = _sha256_bytes(_canonical_bytes(body))
    run_id = "run-" + digest[:32]
    data = _canonical_bytes({"format_version": FORMAT_VERSION, "run_id": run_id, "body_sha256": digest, "body": body})
    if len(data) > MAX_RECORD_BYTES:
        raise RunIntegrityError(f"record: larger than the {MAX_RECORD_BYTES}-byte limit")
    return run_id, data


def decode_record(data: bytes, expected_run_id: Optional[str] = None) -> StoredRun:
    """Verify and decode record bytes. Pure: no file access."""
    try:
        return _decode_record(data, expected_run_id)
    except RecursionError:
        raise RunIntegrityError("record: nesting too deep") from None


def _decode_record(data: bytes, expected_run_id: Optional[str]) -> StoredRun:
    if len(data) > MAX_RECORD_BYTES:
        raise RunIntegrityError(f"record: larger than the {MAX_RECORD_BYTES}-byte limit")
    envelope = _parse(data)
    if not isinstance(envelope, dict):
        raise _bad("record", "must be a JSON object")
    if "format_version" not in envelope:
        raise _bad("record", "missing field 'format_version'")
    version = envelope["format_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version not in SUPPORTED_VERSIONS:
        raise RunUnsupportedError("record.format_version: unsupported version")
    _keys(envelope, "record", ("format_version", "run_id", "body_sha256", "body"))
    run_id, digest = _str(envelope["run_id"], "record.run_id"), _hash(envelope["body_sha256"], "record.body_sha256")
    if not RUN_ID_PATTERN.match(run_id):
        raise _bad("record.run_id", "malformed run id")
    if expected_run_id is not None and run_id != expected_run_id:
        raise _bad("record.run_id", "does not match the requested run id")
    if _sha256_bytes(_canonical_bytes(envelope["body"])) != digest:
        raise _bad("record.body_sha256", "does not match the SHA-256 of the body")
    if run_id != "run-" + digest[:32]:
        raise _bad("record.run_id", "is not derived from body_sha256")
    result, limits, identity = _decode_body(envelope["body"], version)
    if _canonical_bytes(envelope) != data:
        raise _bad("record", "is not byte-for-byte canonical JSON")
    scheme = LEGACY_SCHEME if identity is None else _engine.ENGINE_SCHEME
    comps = () if identity is None else (("dataset_loader", identity[0]), ("storage", identity[1]))
    present = tuple((n, c) for n, c in comps if c is not None)
    return StoredRun(run_id, digest, version, result, GIT_COMMIT["status"], GIT_COMMIT["reason"], limits, STATUS_UNVERIFIED_BYTES,
                     scheme, tuple((n, c[1]) for n, c in present), tuple((n, tuple(tuple(e) for e in c[0])) for n, c in present))


def _compare_manifest(label, recorded, declared):
    """Lines for one recorded manifest against the CURRENT declared path list and the local files."""
    rec, problems = dict(recorded), []
    for path in declared:
        if path not in rec:
            problems.append(f"{label}: {path}: in the current manifest but missing from the record")
    for path in rec:
        if path not in declared:
            problems.append(f"{label}: {path}: in the record but not in the current manifest")
    for path in sorted(set(rec) & set(declared)):
        try:
            (_, local), = _engine.read_source_entries((path,))
        except (OSError, ValueError):
            problems.append(f"{path}: unreadable or not a regular local file")
            continue
        if local != rec[path]:
            problems.append(f"{path}: local bytes differ from the recorded hash")
    return problems


def compare_local_source(stored: StoredRun) -> Tuple[str, ...]:
    """Compare a stored record with the source files on disk now. Returns one line per difference.

    This is not decoding: decode_record never reads a local file. Here a v2 record is compared against the
    CURRENT declared manifests (engine, dataset-loader, storage), reporting each path that is missing from the
    record, extra in the record, unreadable locally (missing, symlink, not a regular file) or changed, plus a
    component digest mismatch. An empty tuple means the local files match what the run recorded. It does not
    mean the run is valid, tamper-free or replayable, and a difference does not invalidate the record.
    A legacy-v1 record is compared on its four original names only, mapped to backtest/<name>.
    """
    result = stored.result
    if stored.source_scheme == LEGACY_SCHEME:
        problems = []
        for path, recorded in [("backtest/" + p, h) for p, h in result.engine_source_files]:
            try:
                (_, local), = _engine.read_source_entries((path,))
            except (OSError, ValueError):
                problems.append(f"{path}: unreadable or not a regular local file")
                continue
            if local != recorded:
                problems.append(f"{path}: local bytes differ from the recorded hash")
        return tuple(problems)
    files = dict(stored.source_component_files)
    problems = _compare_manifest("engine", result.engine_source_files, _engine.ENGINE_SOURCE_PATHS)
    problems += _compare_manifest("storage", files.get("storage", ()), _engine.STORAGE_SOURCE_PATHS)
    # loader per-path bytes are already covered by the engine lines (same files); only structure is added here
    problems += [line for line in _compare_manifest("dataset_loader", files.get("dataset_loader", ()), _engine.LOADER_SOURCE_PATHS)
                 if line.startswith("dataset_loader:")]
    schemes = {"dataset_loader": (_engine.LOADER_SCHEME, _engine.LOADER_SOURCE_PATHS), "storage": (_engine.STORAGE_SCHEME, _engine.STORAGE_SOURCE_PATHS)}
    for name, recorded in stored.source_components:
        scheme, declared = schemes[name]
        try:
            local = _engine.source_manifest_digest(scheme, _engine.read_source_entries(declared))
        except (OSError, ValueError):
            problems.append(f"{name}: local files unreadable")
            continue
        if local != recorded:
            problems.append(f"{name}: local component digest differs from the recorded digest")
    return tuple(problems)


# ---- Filesystem ---------------------------------------------------------------------


def _fs_error(where, exc):
    return RunStoreError(f"{where}: filesystem error {errno.errorcode.get(exc.errno, 'UNKNOWN')}")


def _require_platform():
    try:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    except AttributeError:
        raise RunUnsupportedError("platform: O_DIRECTORY, O_NOFOLLOW and O_NONBLOCK are required") from None
    if not (all(op in os.supports_dir_fd for op in _DIRFD_OPS) and _DIRFD_OPS[1] in os.supports_follow_symlinks):
        raise RunUnsupportedError("platform: dir_fd relative open, link and unlink, and link without following symlinks, are required")
    return flags


def _open_root(root):
    flags = _require_platform()
    try:
        path = os.fspath(root)
        if not path:
            raise ValueError("empty")
        return os.open(path, os.O_RDONLY | flags)
    except (TypeError, ValueError):
        raise RunStoreError("root: must be a non-empty path without NUL characters") from None
    except OSError as exc:
        raise RunStoreError(f"root: not an existing directory that can be opened ({errno.errorcode.get(exc.errno, 'UNKNOWN')})") from None


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _read_bounded(fd, size_hint):
    if size_hint > MAX_RECORD_BYTES:
        raise RunIntegrityError(f"record: larger than the {MAX_RECORD_BYTES}-byte limit")
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, min(1 << 20, MAX_RECORD_BYTES + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_RECORD_BYTES:
            raise RunIntegrityError(f"record: larger than the {MAX_RECORD_BYTES}-byte limit")


def _check_run_id(run_id):
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
        raise RunStoreError("run_id: must match run-<32 lowercase hex digits>")


def _load_from(dirfd, run_id, status=STATUS_PUBLISHED) -> StoredRun:
    name = run_id + ".json"
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    except FileNotFoundError:
        raise RunNotFoundError(f"{name}: no such run") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RunIntegrityError(f"{name}: is a symlink") from None
        raise _fs_error(name, exc) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RunIntegrityError(f"{name}: is not a regular file")
        data = _read_bounded(fd, info.st_size)
    except OSError as exc:
        raise _fs_error(name, exc) from None
    finally:
        os.close(fd)
    return replace(decode_record(data, run_id), storage_status=status)


def load_run(root, run_id) -> StoredRun:
    """Load and fully verify one run. Raises a RunStoreError subclass; never repairs anything."""
    _check_run_id(run_id)
    dirfd = _open_root(root)
    try:
        return _load_from(dirfd, run_id)
    finally:
        os.close(dirfd)


def _write_temp(dirfd, data) -> str:
    last = None
    for _ in range(_TEMP_ATTEMPTS):
        name = _TEMP_PREFIX + os.urandom(8).hex()
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dirfd)
        except FileExistsError as exc:
            last = exc
            continue
        try:
            _write_all(fd, data)
            os.fsync(fd)
        except OSError as exc:
            os.close(fd)
            _discard(dirfd, name)
            raise _fs_error("temporary file", exc) from None
        except BaseException:
            os.close(fd)
            _discard(dirfd, name)
            raise
        os.close(fd)
        return name
    raise _fs_error("temporary file", last)


def _discard(dirfd, name):
    try:
        os.unlink(name, dir_fd=dirfd)
    except OSError:
        pass  # an orphan .tmp-* is harmless: nothing loads it


def save_run(root, result) -> str:
    """Store one run (see store_run) and return its run id."""
    return store_run(root, result).run_id


def store_run(root, result) -> StoredRun:
    """Store one run under `root` (an existing directory) and return the verified read-back.

    The returned StoredRun has storage_status "durably_stored" only after publication, the root
    fsync and a successful read-back. Any failure raises, so that status is never produced early.

    Never overwrites: an existing entry of any kind at the run's name raises RunExistsError and is
    left untouched. Saving the same result twice is therefore a collision, not an update.
    """
    run_id, data = _encode_record(result)
    final = run_id + ".json"
    dirfd = _open_root(root)
    try:
        tmp = _write_temp(dirfd, data)
        try:
            try:
                os.link(tmp, final, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
            except FileExistsError:
                raise RunExistsError(f"{final}: a run with this id already exists; it was not modified") from None
            except OSError as exc:
                if exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS):
                    raise RunUnsupportedError(f"{final}: this filesystem does not support the hard link publication step ({errno.errorcode.get(exc.errno, 'UNKNOWN')}); nothing was stored") from None
                raise _fs_error(final, exc) from None
        finally:
            _discard(dirfd, tmp)
        try:
            os.fsync(dirfd)
        except OSError as exc:
            raise RunStoreError(f"{final}: published, but the directory fsync failed ({errno.errorcode.get(exc.errno, 'UNKNOWN')}); durability is unconfirmed") from None
        stored = _load_from(dirfd, run_id, STATUS_DURABLY_STORED)
        if stored.run_id != run_id or stored.result != result:
            raise RunIntegrityError(f"{final}: read-back does not match the saved run")
        return stored
    finally:
        os.close(dirfd)
