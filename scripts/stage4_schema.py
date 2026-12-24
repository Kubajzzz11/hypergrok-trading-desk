"""Stage 4 (descriptive-only) closed-world schema, closed code inventory and pure state classifier.

Pure and offline: stdlib only, no I/O, no network, no engine import. It validates declared structure and applies the
INVALID-first precedence rules of the Stage 4 design (Issue #35, Rev 9-12 as amended by D38, D27/D31, D42 and D43).
It computes no performance, no log returns and no statistics, and it makes no inference. Hashes show internal
consistency only; nothing here shows authenticity, first access, holdout secrecy, or trading validity.
"""
import re
from decimal import Decimal

# ---- decisions fixed by the maintainer (docs/STAGE4_DECISIONS.md) ------------------------------------------
ANCHOR_ENABLED = False                    # D38: anchors disabled until a separate decision and an audited verifier
R0_REGISTRY = frozenset()                 # audited replay-verifier source hashes; empty until R0 exists
FLAT_SEGMENTS_REFUSAL = "no forced close and no boundary entry suppression"   # D27/D31 wording
MIN_COMPLETED_TRADES = 30                 # G-6 exploratory floor, a volume gate only
VOLUME_100 = 100                          # G-6 label only; never evidence of quality

# ---- statuses and enums -----------------------------------------------------------------------------------
S4_INVALID, S4_INSUFFICIENT, S4_COMPLETE = "S4_INVALID", "S4_INSUFFICIENT_DATA", "S4_COMPLETE"
DATA_STATUS = (S4_INVALID, S4_INSUFFICIENT, S4_COMPLETE)
ACCOUNTING_MODES = ("continuous_account.v1", "flat_segments.v1")
CHANNELS = ("production", "synthetic_test")
DATA_ORIGINS = ("retrospective_exploratory", "forward_unverified", "forward_anchored", "synthetic_fixture")
CHRONOLOGY = ("not_recorded", "recorded_after_first_scored_bar", "recorded_before_first_scored_bar_unverified",
              "anchored_before_first_scored_bar", "not_applicable_synthetic")
EVIDENCE_CLASSES = ("diagnostic_only", "exploratory_retrospective", "exploratory_unreplayed",
                    "stage4_record_unanchored", "stage4_record_anchored")
ENGINE_VERDICTS = ("NO RESULT / INSUFFICIENT DATA", "EXPLORATORY", "REJECTED")
STORE_STATES = ("not_attempted", "ok", "failed")
REPLAY_STATES = ("not_run", "equal_local", "mismatch", "not_comparable", "error")
REPLAY_RESULTS = ("equal_local", "mismatch", "not_comparable", "error")
VOLUME_LABELS = ("below_30", "exploratory_volume_30_to_99", "volume_100_reached")
COST_KINDS = ("reference_zero_cost", "assumed_cost_scenario")
FEE_STATUSES = ("declared_zero_reference", "unverified_assumed", "evidence_backed")
SLIPPAGE_STATUSES = ("declared_zero_reference", "assumed")
FUNDING_OBS = ("not_requested", "complete", "incomplete")
SIZING_MODES = ("fixed_notional", "fixed_fraction_equity", "risk_to_stop_fraction")
DATA_SCOPES = ("stage3_window", "other_retrospective", "confirmatory_forward", "synthetic")
OBSERVED_SIGNS = ("S4_OBSERVED_NEGATIVE", "S4_OBSERVED_NONNEGATIVE")

# ---- closed code inventory (Rev 12 section 5; each code has exactly one scope) -----------------------------
CODE_SCOPES = {
    "INVALID": (
        "schema_violation", "forbidden_field", "forbidden_word", "forbidden_token", "footer_violation",
        "mixed_namespace", "channel_mismatch", "prereg_missing", "prereg_hash_mismatch",
        "config_differs_from_prereg", "spent_overlap", "undeclared_confirmatory_look", "post_hoc_partition_change",
        "cost_kind_misuse", "provenance_contradiction", "local_durable_failed", "archive_L1_failed",
        "replay_mismatch", "evidence_claim_without_gates", "anchor_disabled", "engine_diag_misplaced"),
    "INVALID_CONTINGENT": ("anchor_invalid", "anchor_inconsistent", "open_at_segment_end"),   # D38 / S4-X: unreachable
    "INSUFFICIENT": (
        "bars_incomplete", "bars_duplicate", "bars_off_grid", "funding_incomplete", "provenance_missing",
        "volume_floor_reference", "engine_identity_unrecorded", "engine_no_exploratory_result"),
    "INSUFFICIENT_CONTINGENT": ("volume_floor_segment",),                                     # S4-X: unreachable
    "ROW_LEVEL": ("volume_floor_scenario",),
    "DOWNGRADE": (
        "replay_not_run", "replay_not_comparable", "replay_error", "verifier_not_in_registry",
        "local_durable_not_attempted", "archive_L1_not_attempted", "anchor_absent", "anchor_pending",
        "anchor_verifier_unavailable", "data_retrospective", "retrospective_layer2_disabled",
        "chronology_recorded_after_data", "chronology_not_recorded"),
    "DOWNGRADE_CONTINGENT": ("anchor_expired", "anchor_error"),                               # D38: unreachable
}
UNAVAILABLE_RUN_CODES = ("data_status_insufficient", "replay_gate_unmet", "volume_floor_scenario",
                         "retrospective_layer2_disabled")                                  # set U
UNAVAILABLE_FIELD_CODES = ("no_losing_trades", "no_open_position")
UNAVAILABLE_FIELD_RE = re.compile(r"^unavailable\(([a-z_]+)\)$")


def all_codes():
    return [c for codes in CODE_SCOPES.values() for c in codes]


def scope_of(code):
    found = [s for s, codes in CODE_SCOPES.items() if code in codes]
    return found[0] if len(found) == 1 else None


def unavailable_marker_ok(text, allowed):
    m = UNAVAILABLE_FIELD_RE.fullmatch(text)
    return bool(m) and m.group(1) in allowed


# ---- key rules (Rev 10 section 1) ------------------------------------------------------------------------
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
RUN_ID_RE = re.compile(r"run-[0-9a-f]{32}")
RUNTIME_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
CASE_ID_RE = re.compile(r"^(ref|sc[0-9]{1,3})$")
SLICE_ID_RE = re.compile(r"^sl[0-9]{1,3}$")
TRIAL_ID_RE = re.compile(r"^[0-9]{1,4}$")
FIXTURE_ID_RE = re.compile(r"^syn[0-9]{1,3}$")
PLAIN_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
FORBIDDEN_KEY_TOKENS = frozenset((
    "net", "profit", "realised", "realized", "gross", "verified", "winner", "best", "pvalue", "alpha", "power",
    "significance", "bootstrap"))
FORBIDDEN_KEY_FIRST = frozenset(("ci", "se"))
FORBIDDEN_KEY_EXACT = frozenset(("p_value", "fold_t_test", "rho_s", "K_min", "S_min"))
_INDEX_RE = re.compile(r"\[([^\]]*)\]")


def key_tokens(key):
    return [t for t in re.split(r"[.\[\]_]", key) if t]


def forbidden_key(key):
    """True if a NON-inventory key hits the forbidden-token rule. Whole tokens only, never substrings."""
    if key in FORBIDDEN_KEY_EXACT:
        return True
    toks = key_tokens(key)
    if toks and toks[0] in FORBIDDEN_KEY_FIRST:
        return True
    return any(t in FORBIDDEN_KEY_TOKENS for t in toks)


_ID_RES = {"run": CASE_ID_RE, "slice": SLICE_ID_RE, "trial": TRIAL_ID_RE}


def normalise_path(path):
    """Replace validated indices by [id]. Returns (pattern, error_code). An index outside its closed regex is
    schema_violation, so an id cannot smuggle a word."""
    def repl(m):
        return "[id]"
    out, last = path, None
    for m in _INDEX_RE.finditer(path):
        head = path[:m.start()].rsplit(".", 1)[-1]
        rx = _ID_RES.get(head)
        if rx is None or not rx.fullmatch(m.group(1)):
            return None, "schema_violation"
    return _INDEX_RE.sub(repl, out), None


# ---- value specs -----------------------------------------------------------------------------------------
def _enum(vals):
    return ("enum", tuple(vals))


def _const(v):
    return ("const", v)


HEX, INT, BOOL, STR, FRAC = ("hex64",), ("int",), ("bool",), ("str",), ("decimal",)
USD = LOGR = FRAC
MARKER_DEC = lambda codes: ("decimal_or_marker", tuple(codes))   # noqa: E731


def check_value(spec, value):
    """True if the (already parsed) value conforms. Booleans are not ints. Decimals are plain fixed-point strings
    (no exponent, no '-0'); Stage 4 fields never hold None/False/'not modelled' sentinels."""
    kind = spec[0]
    if kind == "enum":
        return isinstance(value, str) and value in spec[1]
    if kind == "const":
        return value == spec[1] and type(value) is type(spec[1])
    if kind == "hex64":
        return isinstance(value, str) and bool(HEX64_RE.fullmatch(value))
    if kind == "hex40":
        return isinstance(value, str) and bool(HEX40_RE.fullmatch(value))
    if kind == "re":
        return isinstance(value, str) and bool(spec[1].fullmatch(value))
    if kind == "int":
        return type(value) is int
    if kind == "bool":
        return type(value) is bool
    if kind == "str":
        return isinstance(value, str) and bool(value) and value.isascii()
    if kind == "decimal":
        return isinstance(value, str) and bool(PLAIN_DECIMAL_RE.fullmatch(value)) and not re.fullmatch(r"^-0(\.0+)?$", value)
    if kind == "decimal_or_marker":
        return check_value(FRAC, value) or (isinstance(value, str) and unavailable_marker_ok(value, spec[1]))
    return False


# ---- the canonical field inventory (one schema; report keys are paths) ------------------------------------
_RUN = "run[id]."
_COST_FIELDS = {
    "cost_kind": _enum(COST_KINDS), "fee_bps": FRAC, "fee_status": _enum(FEE_STATUSES),
    "fee_evidence_ref": STR, "slippage_bps": FRAC, "slippage_status": _enum(SLIPPAGE_STATUSES),
    "funding_cash_flow": _const("not_modelled"), "claim_scope": _const("assumption_conditional_arithmetic")}

REPORT_INVENTORY = {
    "report.schema_id": _enum(("s4.report.v1", "s4.synthetic_report.v1")),
    "report.channel": _enum(CHANNELS),
    "report.accounting_mode": _enum(ACCOUNTING_MODES),
    "report.prereg_sha256": HEX,
    "report.data_status": _enum(DATA_STATUS),
    "report.reason_codes": STR,
    "report.data_origin": _enum(DATA_ORIGINS),
    "report.chronology_status": _enum(CHRONOLOGY),
    "report.evidence_class": _enum(EVIDENCE_CLASSES),
    "report.test_class": _const("synthetic_test"),
    "report.layer2_status": _enum(("emitted", "unavailable")),
    "report.layer2_unavailable_code": _enum(UNAVAILABLE_RUN_CODES),
    "report.observed_sign": _enum(OBSERVED_SIGNS),
    "report.observed_sign_scope": _const("reference_zero_cost"),
    "report.return_verification": _const("not_established"),
    "report.trade_readiness": _const("NOT_ASSESSED"),
    "report.funding_requested": BOOL,
    "report.funding_observations": _enum(FUNDING_OBS),
    "report.verifier_source_sha256": HEX,
    "report.verifier_in_r0_registry": BOOL,
    "diag.bars_expected": INT, "diag.bars_observed": INT, "diag.bars_missing": STR, "diag.bars_duplicate": STR,
    "diag.bars_off_grid": STR, "diag.provenance_missing": STR,
    _RUN + "run_id": ("re", RUN_ID_RE), _RUN + "body_sha256": HEX,
    _RUN + "local_durable": _enum(STORE_STATES), _RUN + "archive_L1": _enum(STORE_STATES),
    _RUN + "replay": _enum(REPLAY_STATES), _RUN + "engine_verdict": _enum(ENGINE_VERDICTS),
    _RUN + "completed_trades": INT, _RUN + "open_position_at_end": BOOL,
    _RUN + "volume_label": _enum(VOLUME_LABELS), _RUN + "layer2_status": _enum(("emitted", "unavailable")),
    _RUN + "layer2_unavailable_code": _enum(UNAVAILABLE_RUN_CODES),
    _RUN + "diag.decisions": INT, _RUN + "diag.simulated_bars": INT, _RUN + "diag.entries_filled": INT,
    _RUN + "diag.entries_rejected": INT,
    _RUN + "diag.count_source": _enum(("stored_record_unreplayed", "replayed_equal")),
    _RUN + "l2.log_return_total": LOGR, _RUN + "l2.log_return_mean_per_bar": LOGR,
    _RUN + "l2.equity_change_usd": USD, _RUN + "l2.fee_total_usd": USD,
    _RUN + "l2.slippage_cost_usd_informational": USD, _RUN + "l2.win_rate": FRAC,
    _RUN + "l2.sum_win_over_sum_loss": MARKER_DEC(("no_losing_trades",)),
    _RUN + "l2.drawdown_whole_path": FRAC, _RUN + "l2.exposure_bars": INT, _RUN + "l2.exposure_share": FRAC,
    _RUN + "l2.longest_losing_streak": INT,
    _RUN + "l2.open_position_unrealised_usd": MARKER_DEC(("no_open_position",)),
    "slice[id].equity_return": LOGR, "slice[id].equity_change_usd": USD, "slice[id].completed_by_exit": INT,
    "slice[id].entries": INT, "slice[id].crossing_trades": INT, "slice[id].trade_pnl_by_exit_usd": USD,
    "slice[id].drawdown_within_slice": FRAC, "slice[id].thin": BOOL,
    "trial[id].strategy_sha256": HEX, "trial[id].params_ref": STR, "trial[id].coin": STR,
    "trial[id].interval_ms": INT, "trial[id].data_scope": _enum(DATA_SCOPES), "trial[id].note": STR,
    "trial.multiplicity_note": _const("no_correction_no_inference"),
}
for _k, _v in _COST_FIELDS.items():
    REPORT_INVENTORY[_RUN + _k] = _v
# diag.entries_suppressed_boundary is forbidden in continuous_account.v1 (flat_segments.v1 is unavailable).


def key_problem(path, value=None, check_values=False):
    """Closed-world key rule. Exact inventory match first; any non-inventory key is INVALID, with forbidden_field
    if it hits the forbidden-token rule, else schema_violation. Returns None when the key is allowed."""
    pattern, err = normalise_path(path)
    if err:
        return err
    if pattern in REPORT_INVENTORY:
        if check_values and not check_value(REPORT_INVENTORY[pattern], value):
            return "schema_violation"
        return None
    return "forbidden_field" if forbidden_key(path) else "schema_violation"


def inventory_self_audit():
    """K12: no inventory key may itself contain a forbidden token (a broad entry would be a loophole)."""
    return [k for k in REPORT_INVENTORY if forbidden_key(k)]


# ---- object validators (closed-world) --------------------------------------------------------------------
def _closed(obj, spec, optional=()):
    """Return schema_violation codes for unknown, missing or ill-typed keys. spec: name -> (value_spec, nullable)."""
    codes = []
    if not isinstance(obj, dict):
        return ["schema_violation"]
    for k in obj:
        if k not in spec:
            codes.append("forbidden_field" if forbidden_key(k) else "schema_violation")
    for k, (vspec, nullable) in spec.items():
        if k not in obj:
            if k not in optional:
                codes.append("schema_violation")
            continue
        v = obj[k]
        if v is None:
            if not nullable:
                codes.append("schema_violation")
        elif not check_value(vspec, v):
            codes.append("schema_violation")
    return _dedupe(codes)


def _dedupe(seq):
    out = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


COST_CASE_SPEC = {
    "cost_case_id": (("re", CASE_ID_RE), False), "cost_kind": (_enum(COST_KINDS), False),
    "fee_bps": (FRAC, False), "slippage_bps": (FRAC, False), "fee_status": (_enum(FEE_STATUSES), False),
    "fee_evidence_ref": (STR, True), "slippage_status": (_enum(SLIPPAGE_STATUSES), False),
    "funding_cash_flow": (_const("not_modelled"), False),
    "claim_scope": (_const("assumption_conditional_arithmetic"), False)}
def _bps_ok(v):
    return isinstance(v, str) and bool(re.fullmatch(r"^[0-9]+(\.[0-9]+)?$", v))


def _dec(v):
    """Exact Decimal of an already-validated plain fixed-point string (construction never rounds)."""
    return Decimal(v)


def validate_cost_case(c):
    codes = _closed(c, COST_CASE_SPEC)
    if codes:
        return codes
    if not (_bps_ok(c["fee_bps"]) and _bps_ok(c["slippage_bps"])):
        return ["schema_violation"]
    zero = _dec(c["fee_bps"]) == 0 and _dec(c["slippage_bps"]) == 0
    evid = c["fee_status"] == "evidence_backed"
    if (c["fee_evidence_ref"] is not None) != evid:
        return ["schema_violation"]
    if c["cost_kind"] == "reference_zero_cost":
        if not (zero and c["fee_status"] == "declared_zero_reference"
                and c["slippage_status"] == "declared_zero_reference"):
            return ["cost_kind_misuse"]
    else:
        if (c["fee_status"] == "declared_zero_reference" or c["slippage_status"] != "assumed" or zero):
            return ["cost_kind_misuse"]
    return []


PREREG_SPEC = {
    "schema_id": (_const("s4.prereg.v1"), False), "accounting_mode": (_enum(ACCOUNTING_MODES), False),
    "strategy_sha256": (HEX, False), "engine_source_sha256": (HEX, False), "engine_version": (STR, False),
    "runtime_id": (STR, False), "venue": (STR, False), "network": (STR, False), "coin": (STR, False),
    "sizing_mode": (_enum(SIZING_MODES), False), "dex": (STR, True), "interval_ms": (INT, False),
    "initial_equity": (FRAC, False), "span_start_ms": (INT, False), "span_end_ms": (INT, False),
    "slices": (("any",), False), "funding_requested": (BOOL, False), "max_hold_bars": (INT, True),
    "n_slice_min": (INT, True), "cost_cases": (("any",), False), "candidates": (("any",), False),
    "spent_intervals": (("any",), False), "trial_table": (("any",), False),
    "data_origin_claim": (_enum(("retrospective_exploratory", "forward")), False),
    "declared_at_ms": (INT, False), "known_negative": (BOOL, False),
    "layer2_metric_set": (_const("s4.metrics.v1"), False)}
# The Stage 3 collected window, from scripts/stage3_evidence.py PINNED (an approved plan, not the actual run record).
STAGE3_SPENT = (1782385200000, 1797937200000)


def _list_of(v, typ):
    return isinstance(v, list) and all(isinstance(x, typ) for x in v)


def validate_prereg(p):
    """Returns (codes, refusals). Codes are INVALID-scope codes; refusals are preregistration refusal reasons
    (not report tokens)."""
    refusals = []
    anyspec = {k for k, v in PREREG_SPEC.items() if v[0] == ("any",)}
    shallow = {k: v for k, v in PREREG_SPEC.items() if k not in anyspec}
    if not isinstance(p, dict):
        return ["schema_violation"], refusals
    probe = {k: v for k, v in p.items() if k not in anyspec}
    codes = _closed(probe, shallow, optional=())
    for k in anyspec:
        if k not in p:
            codes.append("schema_violation")
    if codes:
        return _dedupe(codes), refusals
    if p["accounting_mode"] == "flat_segments.v1":
        refusals.append("flat_segments.v1 refused: " + FLAT_SEGMENTS_REFUSAL)
    if p["max_hold_bars"] is not None:
        refusals.append("max_hold_bars must be null: " + FLAT_SEGMENTS_REFUSAL)
    if p["span_start_ms"] >= p["span_end_ms"] or p["interval_ms"] <= 0:
        codes.append("schema_violation")
    elif (p["span_end_ms"] - p["span_start_ms"]) % p["interval_ms"] or p["span_start_ms"] % p["interval_ms"]:
        codes.append("schema_violation")
    if not _bps_ok(p["initial_equity"]) or _dec(p["initial_equity"]) <= 0:
        codes.append("schema_violation")
    # cost cases
    cases = p["cost_cases"]
    if not isinstance(cases, list) or not cases:
        codes.append("schema_violation")
    else:
        for c in cases:
            codes += validate_cost_case(c)
        ids = [c.get("cost_case_id") for c in cases if isinstance(c, dict)]
        kinds = [c.get("cost_kind") for c in cases if isinstance(c, dict)]
        if not all(isinstance(i, str) for i in ids) or any(not isinstance(c, dict) for c in cases):
            codes.append("schema_violation")        # unhashable/non-string ids are never put in a set
        elif len(set(ids)) != len(ids) or kinds.count("reference_zero_cost") != 1 or "ref" not in ids:
            codes.append("schema_violation")
    # slices partition the span exactly
    sl = p["slices"]
    ok = isinstance(sl, list) and sl and all(isinstance(s, dict) and set(s) == {"slice_id", "start_ms", "end_ms"}
                                             and SLICE_ID_RE.fullmatch(str(s.get("slice_id", ""))) and
                                             type(s["start_ms"]) is int and type(s["end_ms"]) is int for s in sl)
    if ok:
        ok = (sl[0]["start_ms"] == p["span_start_ms"] and sl[-1]["end_ms"] == p["span_end_ms"]
              and all(s["start_ms"] < s["end_ms"] for s in sl)
              and all(a["end_ms"] == b["start_ms"] for a, b in zip(sl, sl[1:]))
              and len({s["slice_id"] for s in sl}) == len(sl))
    if not ok:
        codes.append("schema_violation")
    # candidates
    cand = p["candidates"]
    if not (_list_of(cand, str) and cand and all(HEX64_RE.fullmatch(c) for c in cand) and p["strategy_sha256"] in cand):
        codes.append("schema_violation")
    # spent intervals must carry the Stage 3 window
    sp = p["spent_intervals"]
    if not (isinstance(sp, list) and all(
            isinstance(s, dict) and set(s) == {"label", "start_ms", "end_ms"} and isinstance(s["label"], str)
            and type(s["start_ms"]) is int and type(s["end_ms"]) is int and s["start_ms"] < s["end_ms"]
            for s in sp)):
        codes.append("schema_violation")
    else:
        if not any(s["label"] == "stage3_window" and s["start_ms"] <= STAGE3_SPENT[0]
                   and s["end_ms"] >= STAGE3_SPENT[1] for s in sp):
            codes.append("schema_violation")
        for s in sp:
            if s["start_ms"] < p["span_end_ms"] and p["span_start_ms"] < s["end_ms"]:
                codes.append("spent_overlap")
    # trial table
    tt = p["trial_table"]
    tspec = {"strategy_sha256": (HEX, False), "params_ref": (STR, False), "coin": (STR, False),
             "interval_ms": (INT, False), "data_scope": (_enum(DATA_SCOPES), False), "note": (STR, True)}
    if not isinstance(tt, list):
        codes.append("schema_violation")
    else:
        for row in tt:
            codes += _closed(row, tspec, optional=("note",))
    return _dedupe(codes), refusals


def run_id_from_body_sha256(body_sha256):
    """D36: run_id = run-<first 32 lowercase hex of the runstore body_sha256>. Pure derivation, no I/O."""
    if not (isinstance(body_sha256, str) and HEX64_RE.fullmatch(body_sha256)):
        raise ValueError("body_sha256 must be 64 lowercase hex")
    return "run-" + body_sha256[:32]


def run_identity_ok(run_id, body_sha256):
    """True iff both are well formed and run_id is derived from body_sha256 (mismatch is provenance_contradiction)."""
    try:
        return run_id == run_id_from_body_sha256(body_sha256)
    except ValueError:
        return False


def validate_replay_record(r):
    """s4.replay.v1: separate immutable content-addressed record (D36); the run store is unchanged."""
    spec = {"schema_id": (_const("s4.replay.v1"), False), "run_id": (("re", RUN_ID_RE), False),
            "run_body_sha256": (HEX, False), "replayed_body_sha256": (HEX, True), "verifier_id": (STR, False),
            "verifier_source_sha256": (HEX, False), "runtime_id": (("re", RUNTIME_ID_RE), False),
            "replay_result": (_enum(REPLAY_RESULTS), False), "first_diff_field": (STR, True),
            "network_used": (_const(False), False), "performed_at_ms": (INT, False)}
    codes = _closed(r, spec)
    if codes:
        return codes
    if not run_identity_ok(r["run_id"], r["run_body_sha256"]):
        codes.append("provenance_contradiction")
    res, rb = r["replay_result"], r["replayed_body_sha256"]
    if (res == "mismatch") != (r["first_diff_field"] is not None):
        codes.append("schema_violation")
    if (res in ("equal_local", "mismatch")) != (rb is not None):
        codes.append("schema_violation")
    elif rb is not None and (rb == r["run_body_sha256"]) != (res == "equal_local"):
        codes.append("schema_violation")
    return _dedupe(codes)


def validate_synth_harness(w):
    spec = {"schema_id": (_const("s4.synth_harness.v1"), False), "declared_synthetic": (_const(True), False),
            "fixture_id": (("re", FIXTURE_ID_RE), False), "fixture_generator_sha256": (HEX, False),
            "bundle_manifest_sha256": (HEX, False)}
    return _closed(w, spec)


def validate_validator_context(c):
    if not isinstance(c, dict):
        return ["schema_violation"]
    probe = {k: v for k, v in c.items() if k != "known_real_bundle_sha256"}
    codes = _closed(probe, {"known_real_bundle_source": (STR, False)})
    if "known_real_bundle_sha256" not in c:
        codes.append("schema_violation")
    else:
        h = c["known_real_bundle_sha256"]
        if not (_list_of(h, str) and all(HEX64_RE.fullmatch(x) for x in h) and len(set(h)) == len(h)):
            codes.append("schema_violation")
    return _dedupe(codes)


def classify_origin_field(raw):
    """Raw manifest origin field. absent/None/empty -> provenance_missing (never defaulted to mainnet);
    a malformed origin -> schema_violation. Defence in depth: the verified loader already refuses both."""
    if raw is None or raw == "":
        return "provenance_missing"
    if not isinstance(raw, str):
        return "schema_violation"
    if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?", raw) or raw.endswith("/"):
        return "schema_violation"
    port = re.search(r":([0-9]{1,5})$", raw)
    if port and int(port.group(1)) > 65535:
        return "schema_violation"
    return None


# ---- the INVALID-first state machine ---------------------------------------------------------------------
def replay_ok(run, registry=R0_REGISTRY):
    return (run.get("local_durable") == "ok" and run.get("archive_L1") == "ok" and run.get("replay") == "equal_local"
            and run.get("replay_network_used") is False and run.get("verifier_source_sha256") in registry)


def derive_origin(facts):
    if facts.get("channel") == "synthetic_test":
        return "synthetic_fixture", "not_applicable_synthetic"
    chron = facts.get("chronology_status", "not_recorded")
    if facts.get("data_origin_claim") == "retrospective_exploratory" or chron in (
            "not_recorded", "recorded_after_first_scored_bar"):
        return "retrospective_exploratory", chron
    if chron == "recorded_before_first_scored_bar_unverified":
        return "forward_unverified", chron
    return "forward_anchored", chron      # anchored: unreachable while ANCHOR_ENABLED is False


def _volume_label(n):
    return "below_30" if n < MIN_COMPLETED_TRADES else (
        "exploratory_volume_30_to_99" if n < VOLUME_100 else "volume_100_reached")


def classify(facts, registry=R0_REGISTRY):
    """Pure INVALID-first classifier over declared facts. Returns a dict. Any INVALID code found anywhere wins over
    every status; reason_codes lists every INVALID code in pass order (the first is the primary code)."""
    inv = []

    def add(code):
        if code not in inv:
            inv.append(code)

    channel = facts.get("channel")
    runs = facts.get("runs", [])
    # P0 structure (supplied by the lint / validators) is trusted first.
    for c in facts.get("structural_codes", ()):
        add(c)
    # P1 channel integrity (both channels)
    if channel == "synthetic_test":
        if (not facts.get("wrapper_present") or facts.get("real_origin_fields_present")
                or facts.get("evidence_class_claim") is not None or not facts.get("n12_present")
                or facts.get("wrapper_hash_in_known_real")
                or facts.get("chronology_status") not in (None, "not_applicable_synthetic")):
            add("channel_mismatch")
    elif channel == "production":
        if facts.get("wrapper_present") or facts.get("test_class_present") or facts.get("n12_present"):
            add("channel_mismatch")
    else:
        add("channel_mismatch")
    # P2 preregistration
    if not facts.get("prereg_present", True):
        add("prereg_missing")
    if not facts.get("prereg_hash_ok", True):
        add("prereg_hash_mismatch")
    if not facts.get("config_matches", True):
        add("config_differs_from_prereg")
    for key, code in (("prereg_refused", "schema_violation"), ("spent_overlap", "spent_overlap"),
                      ("undeclared_look", "undeclared_confirmatory_look"),
                      ("post_hoc_partition", "post_hoc_partition_change")):
        if facts.get(key):
            add(code)
    # P3 provenance contradiction
    if facts.get("provenance_contradiction"):
        add("provenance_contradiction")
    # P4 stored artefacts, P5 replay
    if any(r.get("local_durable") == "failed" for r in runs):
        add("local_durable_failed")
    if any(r.get("archive_L1") == "failed" for r in runs):
        add("archive_L1_failed")
    if any(r.get("replay") == "mismatch" for r in runs):
        add("replay_mismatch")
    # P6 anchors (D38: only absent or pending is accepted)
    anchor = facts.get("anchor")
    if anchor is not None and (not ANCHOR_ENABLED) and anchor.get("verification_result") != "pending":
        add("anchor_disabled")
    # engine diagnostics placement
    if facts.get("engine_diag_misplaced"):
        add("engine_diag_misplaced")
    # replay-record verifier hashes must agree
    hashes = {r.get("verifier_source_sha256") for r in runs if r.get("verifier_source_sha256")}
    if len(hashes) > 1:
        add("provenance_contradiction")

    origin, chron = derive_origin(facts)
    ref = next((r for r in runs if r.get("role") == "reference"), None)
    if ref is None:
        add("schema_violation")

    # Insufficiency (missing, not contradictory) and downgrade codes
    insuff, down, row_codes = [], [], {}
    for k in ("bars_incomplete", "bars_duplicate", "bars_off_grid"):
        if facts.get(k):
            insuff.append(k)
    if facts.get("funding_requested") and facts.get("funding_observations") == "incomplete":
        insuff.append("funding_incomplete")
    if facts.get("provenance_missing"):
        insuff.append("provenance_missing")
    for i, r in enumerate(runs):
        verdict, kind = r.get("engine_verdict"), r.get("reason_kind")
        scenario = r.get("role") == "scenario"
        if r.get("r4_present") or r.get("identity_hash_none"):
            insuff.append("engine_identity_unrecorded")
        r4, idnone = bool(r.get("r4_present")), bool(r.get("identity_hash_none"))
        if r4 != idnone:
            add("schema_violation")                      # Rev 12 A2-d: engine hash None iff R4 present
        if verdict not in ENGINE_VERDICTS:
            add("schema_violation")
        elif verdict == "REJECTED":
            insuff.append("engine_no_exploratory_result")          # D43
        elif verdict == "NO RESULT / INSUFFICIENT DATA":
            if kind == "DIAG":
                insuff.append("engine_no_exploratory_result")      # D43
            elif kind == "R1":
                if scenario:
                    row_codes[i] = "volume_floor_scenario"
                else:
                    insuff.append("volume_floor_reference")
            elif not (kind == "R2" and r4):                        # R2 + R4 is the only other valid NO RESULT shape
                add("schema_violation")
        else:                                                      # EXPLORATORY
            if r4 or kind not in (None, "R2"):
                add("schema_violation")
            if r.get("completed_trades", 0) < MIN_COMPLETED_TRADES:
                if scenario:
                    row_codes[i] = "volume_floor_scenario"
                else:
                    insuff.append("volume_floor_reference")
    insuff = _dedupe(insuff)

    if inv:
        return {"data_status": S4_INVALID, "reason_codes": inv, "evidence_class": None, "layer2_status": None}

    status = S4_INSUFFICIENT if insuff else S4_COMPLETE
    out = {"data_status": status, "data_origin": origin, "chronology_status": chron, "reason_codes": list(insuff),
           "evidence_class": None, "layer2_status": "unavailable", "layer2_unavailable_code": None,
           "run_layer2": {}, "downgrades": down}
    for i, r in enumerate(runs):
        if i in row_codes:
            out["run_layer2"][i] = ("unavailable", row_codes[i])
    if channel == "synthetic_test":
        out["test_class"] = "synthetic_test"
        out["layer2_status"] = "emitted" if status == S4_COMPLETE else "unavailable"
        if status != S4_COMPLETE:
            out["layer2_unavailable_code"] = "data_status_insufficient"
        return out

    # downgrade reasons
    for r in runs:
        rs = r.get("replay", "not_run")
        if rs in ("not_run", "not_comparable", "error"):
            down.append("replay_" + rs)
        if r.get("local_durable") == "not_attempted":
            down.append("local_durable_not_attempted")
        if r.get("archive_L1") == "not_attempted":
            down.append("archive_L1_not_attempted")
        if rs == "equal_local" and r.get("verifier_source_sha256") not in registry:
            down.append("verifier_not_in_registry")
    if anchor is None:
        down.append("anchor_absent")
    else:
        down += ["anchor_pending", "anchor_verifier_unavailable"]
    if origin == "retrospective_exploratory":
        down.append("data_retrospective")
        if chron == "recorded_after_first_scored_bar":
            down.append("chronology_recorded_after_data")
        if chron == "not_recorded":
            down.append("chronology_not_recorded")
    out["downgrades"] = _dedupe(down)

    # D.1 first-match classification (production channel)
    if status == S4_INSUFFICIENT:
        cls, l2, code = "diagnostic_only", "unavailable", "data_status_insufficient"
    elif not all(replay_ok(r, registry) for r in runs):
        cls, l2, code = "exploratory_unreplayed", "unavailable", "replay_gate_unmet"
    elif origin == "retrospective_exploratory":                       # D42 = R-A: Layer 1 only
        cls, l2, code = "exploratory_retrospective", "unavailable", "retrospective_layer2_disabled"
        out["downgrades"] = _dedupe(out["downgrades"] + ["retrospective_layer2_disabled"])
    elif origin == "forward_unverified":
        cls, l2, code = "stage4_record_unanchored", "emitted", None
    else:                                                             # anchored: disabled by D38
        add("evidence_claim_without_gates")
        return {"data_status": S4_INVALID, "reason_codes": inv, "evidence_class": None, "layer2_status": None}
    claim = facts.get("evidence_class_claim")
    if claim is not None and claim != cls:                            # a claim is never trusted
        add("evidence_claim_without_gates")
    if facts.get("claims_anchored"):
        add("evidence_claim_without_gates")
    if facts.get("notices_missing"):
        add("schema_violation")                                       # P11, after statuses are known
    if inv:
        return {"data_status": S4_INVALID, "reason_codes": inv, "evidence_class": None, "layer2_status": None}
    out.update(evidence_class=cls, layer2_status=l2, layer2_unavailable_code=code)
    if status == S4_COMPLETE:
        # Rev 9 C.4: a COMPLETE report lists exactly the downgrade codes that applied (never an empty list in the
        # production channel while anchors are disabled: anchor_absent or anchor_pending always applies)
        out["reason_codes"] = list(out["downgrades"])
    return out


def assert_code_inventory_closed():
    """Every code is in exactly one scope."""
    codes = all_codes()
    return len(codes) == len(set(codes))
