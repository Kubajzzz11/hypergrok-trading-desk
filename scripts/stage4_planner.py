#!/usr/bin/env python3
"""Stage 4 S4-2 planner: pure, offline, deterministic validation of chronological reporting slices against the
spent-history register. No I/O, no engine import, no data. Slices are reporting partitions only (never
train/validation/test). It plans no holdout, warm-up, trade counts, slice sizes or other thresholds.

Return values are implementation details, not protocol tokens: a dict {"ok": bool, "codes": [...], "slices": [...]}.
Failure codes are existing S4-1 INVALID-scope codes only: schema_violation (malformed input, bad chronology,
overlap or unsorted slices) and spent_overlap (a slice overlaps a spent interval)."""
import stage4_schema as sch

# Half-open [start_ms, end_ms) Stage 3 collected window, from scripts/stage3_evidence.py PINNED (the approved plan;
# the actual run record has not been compared).
SPENT_STAGE3 = (sch.STAGE3_SPENT[0], sch.STAGE3_SPENT[1])


def _isint(v):
    return type(v) is int


def _spent_list(spent):
    """Normalise spent intervals to a list of (start, end); None on any malformation."""
    if spent is None:
        return [SPENT_STAGE3]
    if not isinstance(spent, (list, tuple)) or not spent:
        return None
    out = []
    for s in spent:
        if not (isinstance(s, (list, tuple)) and len(s) == 2 and _isint(s[0]) and _isint(s[1]) and s[0] < s[1]):
            return None
        out.append((s[0], s[1]))
    if SPENT_STAGE3 not in out and not any(a <= SPENT_STAGE3[0] and b >= SPENT_STAGE3[1] for a, b in out):
        return None   # the Stage 3 window must always be excluded
    return out


def plan_slices(slices, spent_intervals=None, interval_ms=None):
    """Validate reporting slices: list of {"slice_id", "start_ms", "end_ms"}. Must be chronologically sorted
    and non-overlapping (gaps between slices are allowed), half-open with positive duration. Any overlap with a spent interval fails."""
    codes = []

    def fail(code):
        if code not in codes:
            codes.append(code)

    spent = _spent_list(spent_intervals)
    if spent is None:
        fail("schema_violation")
    im_ok = interval_ms is None or (_isint(interval_ms) and interval_ms > 0)
    if not im_ok:
        fail("schema_violation")
    if not isinstance(slices, (list, tuple)) or not slices:
        fail("schema_violation")
        return {"ok": False, "codes": codes, "slices": []}
    ok_shape = True
    ids = []
    for s in slices:
        if not (isinstance(s, dict) and set(s) == {"slice_id", "start_ms", "end_ms"}
                and isinstance(s["slice_id"], str) and sch.SLICE_ID_RE.fullmatch(s["slice_id"])
                and _isint(s["start_ms"]) and _isint(s["end_ms"]) and s["start_ms"] < s["end_ms"]):
            ok_shape = False
            break
        ids.append(s["slice_id"])
    if not ok_shape or len(set(ids)) != len(ids):
        fail("schema_violation")
        return {"ok": False, "codes": codes, "slices": []}
    if interval_ms is not None and im_ok:
        if any(s["start_ms"] % interval_ms or s["end_ms"] % interval_ms for s in slices):
            fail("schema_violation")
    for a, b in zip(slices, slices[1:]):
        if b["start_ms"] < a["end_ms"]:       # overlap or unsorted (a chronological gap is allowed)
            fail("schema_violation")
    if spent is not None:
        for s in slices:
            if any(s["start_ms"] < e and a < s["end_ms"] for a, e in spent):   # touching is not overlap
                fail("spent_overlap")
    assert all(c in sch.CODE_SCOPES["INVALID"] for c in codes)
    return {"ok": not codes, "codes": codes, "slices": [] if codes else [dict(s) for s in slices]}
