"""Stage 2 R3: archive-verified reproducibility evidence for format_version 3 run records.

What it does. It collects the interpreter and evaluator Decimal context actually in use, re-verifies the run's engine,
dataset-loader and storage source objects and its dataset bundle against a local R2 archive (backtest_archive), and only
then builds the `reproducibility` block that backtest.runstore writes into a v3 record. Any absent, missing, corrupt or
mismatching evidence raises before a byte of the run record is written, so a v3 record never claims preservation it did
not just verify.

What it does not do. It does not replay, run, import or execute anything it checks, starts no child process, reads no
process settings, makes no network call and never modifies a run record or the archive. Replay status is always
"not_attempted". Nothing here claims L2/L3 reproducibility, authenticity, a Risk PASS, trade approval or profitability.
SHA-256 consistency is not authenticity, nothing is signed or externally timestamped, and archive availability is not
proof that the data is authentic.

Why a separate module. backtest/runstore.py is under a strict static import/call allowlist (test_backtest_dsl.py) and
this module is deliberately outside it, like backtest_archive.py. This module is therefore not part of any source
manifest; the v3 limitations say so. The runtime block is collected here, never in backtest/engine.py, so the engine
identity and ENGINE_VERSION do not move for host metadata.
"""
import hashlib
import os
import sys
from dataclasses import dataclass
from typing import List, Optional, Tuple

import backtest_archive as arc
from backtest import engine as _engine
from backtest import runstore
from backtest.evaluator import DECIMAL_CONTEXT as _EVAL_CONTEXT

# Classification of a stored run (see classify_run). None of these means replayable.
CLASS_IDENTITY_ONLY = "identity_only"
CLASS_SUPPLIED_VERIFIED = "supplied_artifacts_hash_verified"
CLASS_ARCHIVE_REFERENCED = "archive_referenced_not_reverified"
CLASS_ARCHIVE_VERIFIED = "archive_verified_l1"
CLASS_ARCHIVE_FAILED = "archive_verification_failed"


@dataclass(frozen=True)
class RunClassification:
    """What a stored run can honestly be said to have. `replayable` is always False: no replay exists in Stage 2 R3."""
    level: str
    verified: bool
    problems: Tuple[str, ...]
    statement: str
    replayable: bool = False


def collect_runtime_evidence() -> dict:
    """The interpreter and evaluator Decimal context in use now, plus informational OS and architecture."""
    import decimal
    module = sys.modules.get("_decimal")
    backend = "libmpdec" if module is not None and decimal.Decimal is getattr(module, "Decimal", None) else "pydecimal"
    ctx = _EVAL_CONTEXT
    try:
        uname = os.uname()
        system, machine = uname.sysname, uname.machine
    except (AttributeError, OSError):
        system = machine = "unknown"
    return {
        "python_version": sys.version.split()[0],
        "python_implementation": sys.implementation.name,
        "decimal_backend": backend,
        "decimal_context": {
            "prec": ctx.prec, "rounding": ctx.rounding, "emin": ctx.Emin, "emax": ctx.Emax, "capitals": ctx.capitals, "clamp": ctx.clamp,
            "traps": sorted(signal.__name__ for signal, enabled in ctx.traps.items() if enabled)},
        "informational": {"os": system, "architecture": machine, "informational_only": True},
    }


# The evaluator Decimal context as this module found it at import. result.runtime binds only precision and rounding, so a
# change to any other field after import (for example between run_backtest and storage) is refused rather than recorded.
_IMPORT_DECIMAL_CONTEXT = collect_runtime_evidence()["decimal_context"]


def _entries(files):
    return tuple(tuple(entry) for entry in files)


def _check_archive(archive_root, groups, manifest_sha256) -> Tuple[List[str], Optional[tuple]]:
    """Re-verify source entry lists and one dataset bundle against the R2 archive. Returns (problems, dataset entries)."""
    problems: List[str] = []
    for label, entries in groups:
        try:
            report = arc.verify_sources(archive_root, entries)
        except (arc.ArchiveError, ValueError) as exc:
            problems.append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        problems += [f"{label}: {item.name}: {item.status}" for item in report.items if item.status != arc.STATUS_VERIFIED]
    if manifest_sha256 is None:
        return problems + ["dataset: the result names no dataset bundle"], None
    dataset = None
    try:
        report = arc.verify_dataset(archive_root, manifest_sha256)
        if not report.verified:
            problems += [f"dataset: {item.name}: {item.status}" for item in report.items if item.status != arc.STATUS_VERIFIED]
        else:
            files = arc.read_dataset_files(archive_root, manifest_sha256)
            dataset = tuple((name, len(files[name]), hashlib.sha256(files[name]).hexdigest()) for name in sorted(files, key=lambda n: n.encode("ascii")))
    except (arc.ArchiveError, ValueError) as exc:
        problems.append(f"dataset: {type(exc).__name__}: {exc}")
    return problems, dataset


def _dataset_matches(result, dataset) -> bool:
    return dataset is not None and {n: h for n, _, h in dataset} == dict(result.dataset_files)


def build_reproducibility(result, archive_root) -> runstore.Reproducibility:
    """Collect the runtime and re-verify the archive; return the v3 block or raise RunStoreError. Fails closed."""
    if archive_root is None:
        raise runstore.RunStoreError("archive: format_version 3 needs an archive root with preserved sources and dataset; nothing was stored")
    if result.engine_source_sha256 is None or result.manifest_sha256 is None:
        raise runstore.RunStoreError("result: a format_version 3 record needs both an engine source identity and a dataset bundle; nothing was stored")
    runtime = collect_runtime_evidence()
    context = runtime["decimal_context"]
    if context != _IMPORT_DECIMAL_CONTEXT:
        raise runstore.RunStoreError("runtime: the evaluator Decimal context changed after backtest_repro was imported; nothing was stored")
    current = (("python_version", runtime["python_version"]), ("python_implementation", runtime["python_implementation"]),
               ("decimal_precision", str(context["prec"])), ("decimal_rounding", context["rounding"]))
    if _entries(result.runtime) != current:
        raise runstore.RunStoreError("result.runtime: differs from the interpreter and Decimal context in use now; nothing was stored")
    identity = runstore.source_identity(result)
    comps = identity["components"]
    groups = [("engine", _entries(result.engine_source_files)), ("dataset_loader", _entries(comps["dataset_loader"]["files"])),
              ("storage", _entries(comps["storage"]["files"]))]
    problems, dataset = _check_archive(archive_root, groups, result.manifest_sha256)
    if not problems and not _dataset_matches(result, dataset):
        problems.append("dataset: the archived bundle differs from the result's dataset_files")
    if problems:
        raise runstore.RunStoreError("archive evidence is absent or failed verification; nothing was stored: " + "; ".join(problems[:8]))
    if arc.DATASET_SCHEME != runstore.DATASET_ARCHIVE_SCHEME:
        raise runstore.RunUnsupportedError("archive: unsupported dataset archive scheme")
    digest = arc.entries_digest(dataset)
    if digest != runstore.dataset_entries_digest(dataset):
        raise runstore.RunStoreError("archive: the dataset entries digest differs from the frozen v3 formula; nothing was stored")
    return runstore._issue_reproducibility({
        "scheme": runstore.REPRODUCIBILITY_SCHEME,
        "runtime": dict({k: runtime[k] for k in ("python_version", "python_implementation", "decimal_backend", "decimal_context")},
                        observed_at_write_only=list(runstore.OBSERVED_AT_WRITE_ONLY)),
        "informational": runtime["informational"],
        "source_archive": {
            "object_scheme": runstore.SOURCE_OBJECT_SCHEME,
            "engine": {"scheme": _engine.ENGINE_SCHEME, "sha256": result.engine_source_sha256},
            "dataset_loader": {"scheme": _engine.LOADER_SCHEME, "sha256": comps["dataset_loader"]["sha256"]},
            "storage": {"scheme": _engine.STORAGE_SCHEME, "sha256": comps["storage"]["sha256"]}},
        "dataset_archive": {
            "scheme": runstore.DATASET_ARCHIVE_SCHEME, "bundle_manifest_sha256": result.manifest_sha256,
            "with_funding": any(name == "funding.csv" for name, _, _ in dataset),
            "entries_digest": digest, "entries": [list(entry) for entry in dataset]},
        "replay": {"status": runstore.REPLAY_NOT_ATTEMPTED},
    })


def store_run(root, result, archive_root) -> runstore.StoredRun:
    """Write a format_version 3 record under `root` after re-verifying `archive_root`. Fails closed; never overwrites."""
    return runstore.store_run(root, result, 3, build_reproducibility(result, archive_root))


def save_run(root, result, archive_root) -> str:
    return store_run(root, result, archive_root).run_id


def classify_run(stored: runstore.StoredRun, archive_root=None) -> RunClassification:
    """Say what a decoded record honestly has. Never rewrites or re-hashes the record, and never returns "replayable".

    Versions 1 and 2 are identity_only: hashes without preserved bytes. If `archive_root` is supplied and every source
    object and the dataset bundle the record names re-verify there, the level is "supplied_artifacts_hash_verified":
    the supplied bytes match the recorded hashes, which is neither a replay nor evidence that the record was produced
    from them. Version 3 is "archive_referenced_not_reverified" without an archive root and "archive_verified_l1" when
    its references re-verify; any failure is "archive_verification_failed". Reads only the archive.
    """
    v3 = stored.format_version == 3
    if archive_root is None:
        level = CLASS_ARCHIVE_REFERENCED if v3 else CLASS_IDENTITY_ONLY
        return RunClassification(level, False, (), "no archive was supplied, so no preserved bytes were checked; this is not replayability")
    result = stored.result
    files = dict(stored.source_component_files)
    groups = [("engine", _entries(result.engine_source_files))] if result.engine_source_files else []
    groups += [(name, _entries(files[name])) for name in ("dataset_loader", "storage") if name in files]
    problems, dataset = _check_archive(archive_root, groups, result.manifest_sha256)
    if not problems and not _dataset_matches(result, dataset):
        problems.append("dataset: the archived bundle differs from the result's dataset_files")
    if v3 and not problems:
        archived = stored.reproducibility["dataset_archive"]
        if [list(e) for e in dataset] != archived["entries"] or arc.entries_digest(dataset) != archived["entries_digest"]:
            problems.append("dataset: the archived inventory differs from the record's dataset_archive reference")
    if problems:
        return RunClassification(CLASS_ARCHIVE_FAILED if v3 else CLASS_IDENTITY_ONLY, False, tuple(problems),
                                 "the supplied archive does not verify against this record; the record itself is unchanged")
    if v3:
        return RunClassification(CLASS_ARCHIVE_VERIFIED, True, (), "L1: the referenced bytes were re-hashed and match. Replay was not attempted; hashes are not authenticity")
    return RunClassification(CLASS_SUPPLIED_VERIFIED, True, (), "limited: the supplied artifacts hash-match this old record, which stays identity-only evidence; no replay was attempted")
