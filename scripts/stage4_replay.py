"""Stage 4 S4-3a: pure replay-comparison helpers (Issue #35, D36, D39).

Pure and offline: stdlib only, no I/O, no network, no engine/runstore/archive import, and no replay is performed
here. These helpers only canonicalise, compare and map outcomes for data a caller supplies. A supplied replay record
is display only (replay_not_run) unless a registered verifier was actually invoked in the same job (D39); R0_REGISTRY
is empty, so nothing here makes any higher evidence class reachable. Equality of bytes shows local reproduction only,
not authenticity, first access, holdout secrecy, or trading validity.
"""
import hashlib
import json

import stage4_schema as sch

FORMAT_KEYS = ("format_version", "run_id", "body_sha256", "body")
MAX_PATH = 200


def canonical_bytes(obj):
    """Sorted keys, compact separators, ASCII only. Raises on non-JSON types, NaN or Infinity."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def runtime_id(runtime_block):
    """runtime_id = sha256:<hex64> of the canonical runtime block."""
    return "sha256:" + sha256_hex(canonical_bytes(runtime_block))


def runtime_equal(stored, current):
    """Strict field-for-field equality of the stored and current runtime blocks (Python, Decimal, OS, architecture
    and any other informational field included). Any difference means not_comparable."""
    return canonical_bytes(stored) == canonical_bytes(current)


def _fmt_key(k):
    s = str(k)
    return s if s.isascii() else s.encode("unicode_escape").decode("ascii")


def _trim(path):
    return path if len(path) <= MAX_PATH else path[:MAX_PATH]


def first_diff_path(a, b, prefix=""):
    """Deterministic first difference between two JSON values, or None if canonically equal. Keys are visited in
    sorted order, nested paths use '.' and '[i]', output is ASCII and at most 200 characters."""
    if type(a) is not type(b):
        return _trim(prefix or "$")
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            sub = (prefix + "." if prefix else "") + _fmt_key(k)
            if k not in a or k not in b:
                return _trim(sub)
            d = first_diff_path(a[k], b[k], sub)
            if d is not None:
                return d
        return None
    if isinstance(a, list):
        for i in range(max(len(a), len(b))):
            sub = "%s[%d]" % (prefix, i)
            if i >= len(a) or i >= len(b):
                return _trim(sub)
            d = first_diff_path(a[i], b[i], sub)
            if d is not None:
                return d
        return None
    return None if a == b else _trim(prefix or "$")


def compare_envelopes(stored, replayed):
    """Compare the full canonical envelope (format_version, run_id, body_sha256, body) with no masking.
    Returns (equal, first_diff_field). Envelope-level differences are reported as envelope.<key>; body differences
    as envelope.body.<path>. Unknown extra keys are differences too."""
    if canonical_bytes(stored) == canonical_bytes(replayed):
        return True, None
    keys = sorted(set(stored) | set(replayed))
    for k in keys:
        if k not in stored or k not in replayed or canonical_bytes(stored[k]) != canonical_bytes(replayed[k]):
            if k == "body" and k in stored and k in replayed:
                d = first_diff_path(stored[k], replayed[k])
                return False, _trim("envelope.body" + ("" if d in (None, "$") else "." + d))
            return False, _trim("envelope." + _fmt_key(k))
    return False, "envelope"


def stored_envelope_ok(envelope):
    """Stored decode/hash/derivation check: body_sha256 equals SHA-256 of the canonical body and run_id is derived
    from it. A failure maps to local_durable_failed. The canonical recipe is hardcoded by canonical_bytes and is not
    caller-declared: json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    encoded as ASCII, then SHA-256 hex. It has NOT been checked against runstore here; S4-3b must independently
    verify that recipe against runstore before any result relies on it."""
    try:
        if set(envelope) != set(FORMAT_KEYS):
            return False
        return (envelope["body_sha256"] == sha256_hex(canonical_bytes(envelope["body"]))
                and sch.run_identity_ok(envelope["run_id"], envelope["body_sha256"]))
    except (TypeError, ValueError, AttributeError):
        return False


def map_outcome(*, stored_ok=True, report_identity_agrees=True, archive_l1_ok=True, verifier_invoked=True,
                verifier_registered=False, errored=False, runtime_same=True, bytes_equal=False):
    """Map one replay attempt to (kind, code). kind is 'invalid', 'downgrade' or 'none'. No new codes.
    Order: stored failure, identity disagreement, archive failure, replay_not_run, registry gate, then runtime/bytes
    outcomes. An unregistered verifier never yields replay_mismatch, replay_error, replay_not_comparable or equality."""
    if not stored_ok:
        return "invalid", "local_durable_failed"
    if not report_identity_agrees:
        return "invalid", "provenance_contradiction"
    if not archive_l1_ok:
        return "invalid", "archive_L1_failed"
    if not verifier_invoked:
        return "downgrade", "replay_not_run"
    if not verifier_registered:
        return "downgrade", "verifier_not_in_registry"
    if errored:
        return "downgrade", "replay_error"
    if not runtime_same:
        return "downgrade", "replay_not_comparable"
    if not bytes_equal:
        return "invalid", "replay_mismatch"
    return "none", None
