"""Stage 4 (descriptive-only) report line lint. Pure, offline, stdlib only; never imports the engine.

Engine text constants below are literal copies. Static tests (ast and text parsing, no import, no engine execution)
assert they have not drifted from scripts/backtest/engine.py, scripts/stage3_run.py and docs/STAGE1_DECISIONS.md.
The lint checks structure and vocabulary only. It computes no performance and makes no inference.
"""
import re
import unicodedata

import stage4_schema as sch

REPORT_FOOTER = ("A backtest describes this data under these assumptions. It does not show future "
                 "profitability, and it is not a Risk PASS or trade approval.")
ENGINE_VERSION = "stage1-source-identity-v2"
STALE_G7_MARKERS = ("G-7 is not fully satisfied", "G-7: run evidence returned in memory only")
LIMITATIONS = (
    "Funding cash flow not modelled; funding_rate is a signal input only (docs/STAGE1_DECISIONS.md 3.1).",
    "Fee schedule and slippage are the explicit inputs given; neither is verified against any exchange.",
    "OHLC ambiguity: when one bar touches both stop and target the stop is assumed first. Stop and target fills have no known time inside their bar.",
    "Candles do not reconstruct spreads, liquidity, queue position, partial fills or latency. Fills are not claimed to be realistic.",
    "No exchange liquidation, margin or leverage is modelled. Entries that cannot be funded from realised equity are rejected.",
    "No lot-size or tick rounding. Decimal arithmetic uses the evaluator's 50-digit context.",
    "Max drawdown is sampled at simulated bar closes on marked equity; intrabar drawdown is not seen.",
    "A position open at the end of the scoring interval is marked at the last simulated close, not closed, and is excluded from completed-trade statistics.",
    "The whole scoring interval is a single fold. No holdout or out-of-sample split exists, so the 100-trade threshold is not evaluated and the highest verdict is EXPLORATORY.",
    "Hashes show internal consistency only. G-7 is not fully satisfied: results are not durably stored and no git commit is recorded (follow-up requirement).",
    "A backtest describes this data under these assumptions. It does not show future profitability.",
)
ACCEPTED_LIMITATIONS = tuple(x for x in LIMITATIONS if STALE_G7_MARKERS[0] not in x)
METRIC_KEYS = (
    "completed_trades", "wins", "losses_or_flat", "win_rate", "realised_net_pnl", "total_fees_completed",
    "total_slippage_cost_completed", "open_position_entry_fee", "unrealised_mtm_pnl", "ending_cash_equity",
    "ending_marked_equity", "max_drawdown_abs", "max_drawdown_fraction", "largest_trade_net_pnl", "gross_profit",
    "largest_win_share_of_gross_profit", "folds", "oos_100_trade_threshold_evaluated", "funding_cash_flow")
COUNTER_KEYS = (
    "decisions", "simulated_bars", "entry_conflicts", "entry_signals_ignored_in_position", "exit_signals_while_flat",
    "entries_rejected", "entries_filled", "exits_signal", "exits_stop", "exits_target", "stop_gap_fills",
    "same_bar_stop_and_target", "null_root_evaluations", "null_evaluations", "rejection_reasons_recorded")
CONFIG_KEYS = ("initial_equity", "taker_fee_bps", "slippage_bps", "score_start_ms", "score_end_ms")

# ---- notices (closed set; exempt from the word scan only by exact equality) -------------------------------
NOTICES = {
    "N1": "On the observed bars only, under candle-open reference fills with zero fee, zero slippage and funding not applied, the reference series mean per-bar log return was below zero. This describes the observed bars only. It says nothing about other periods, costs, execution or other assets.",
    "N2": "On the observed bars only, the reference series mean per-bar log return was not below zero. This says nothing about costs, funding, execution or future behaviour.",
    "N3": "No uncertainty statement is made. Slices and segments are chronological pieces of one price path.",
    "N4": "Insufficient data. Diagnostic facts only. No performance is reported.",
    "N5": "This rule was chosen or retained after a prior negative result. A descriptive result for it is not representative of rules in general.",
    "N6": "Engine metric names that contain a cost-related word are engine-defined arithmetic under the stated inputs. They are not a Stage 4 return claim.",
    "N7": "Local replay equality means the stored inputs reproduce the stored result bytes on this runtime. It does not show data authenticity, first access, holdout secrecy or trading validity.",
    "N8": "Scenario rows are arithmetic under assumed fee and slippage inputs, with funding cash flow not modelled and candle-only fills. They are not verified realised returns, not evidence of profitability and not an execution-realism claim.",
    "N9": "Archive verification re-hashed the referenced bytes. It is not a replay, and it does not show authenticity.",
    "N10": "Chronology is recorded, not independently anchored. Recorded times can be set by their author. This does not show that the data was unseen when the preregistration was written.",
    "N11": "Volume counts are operational labels. Neither the 30 nor the 100 label shows profitability, and the engine did not evaluate an out-of-sample split.",
    "N12": "TEST FIXTURE. NOT EVIDENCE. Synthetic data only.",
    "N13": "An anchor shows only that the preregistration hash existed no later than the attested time, under trust in the named method. It does not show that nobody read the data, that the data is authentic, or that the holdout was secret.",
}
NOTICE_BY_TEXT = {v: k for k, v in NOTICES.items()}

# ---- PROSE vocabulary (Rev 9 C.6 with Rev 10 token-precise matching) --------------------------------------
FORBIDDEN_WORDS = frozenset((
    "reject", "rejected", "rejection", "significant", "significance", "pvalue", "power", "validated", "robust",
    "confirmed", "edge", "profit", "profitable", "profitability", "proven", "pass", "passes", "bound", "conservative",
    "ready", "readiness", "approved", "approval", "winner", "best", "selected", "net", "gross", "realised",
    "realized", "verified", "authentic", "authenticated", "sealed", "secret", "preregistered"))
FORBIDDEN_PHRASES = (("p", "value"), ("confidence", "interval"), ("credible", "interval"),
                     ("prediction", "interval"), ("interval", "estimate"))
FORBIDDEN_STATS_WORD = "statistically"
FORBIDDEN_FIELD_TOKENS = ("S4_INCONCLUSIVE", "S4_NOT_REJECTED", "S4_MODEL_CONDITIONAL_NEGATIVE",
                          "S4_PRICE_ONLY_NEGATIVE", "S4_REJECTED", "S4_DESCRIPTIVE_", "forward_preregistered",
                          "stage4_evidence_record")
_ZW = re.compile("[​-‏⁠﻿­‪-‮]")


def normalise_prose(line):
    """NFKC, casefold, delete zero-width and control characters, map separators to one space. Returns None if any
    non-ASCII character remains."""
    t = unicodedata.normalize("NFKC", line).casefold()
    t = _ZW.sub("", t)
    t = "".join(ch for ch in t if ch >= " " and ch != "\x7f")
    if not t.isascii():
        return None
    return re.sub(r"[\s_\-]+", " ", t).strip()


def prose_problem(line):
    """schema_violation for non-ASCII after normalisation, forbidden_word for a vocabulary hit, else None.
    Single words match as whole tokens; the squashed check is per token only (so 'network' and 'map value' pass)."""
    t = normalise_prose(line)
    if t is None:
        return "schema_violation"
    raw_tokens = re.findall(r"[a-z0-9]+", t)
    spaced = t.split(" ")
    for tok in raw_tokens:
        if tok in FORBIDDEN_WORDS or tok == FORBIDDEN_STATS_WORD:
            return "forbidden_word"
    for tok in spaced:
        if re.sub(r"[^a-z0-9]", "", tok) in FORBIDDEN_WORDS:
            return "forbidden_word"
    # bigram phrases (consecutive normalised tokens)
    for a, b in zip(raw_tokens, raw_tokens[1:]):
        if (a, b) in FORBIDDEN_PHRASES:
            return "forbidden_word"
    return None


# ---- engine line catalogue --------------------------------------------------------------------------------
H = r"[0-9a-f]{64}"
DEC = r"-?[0-9]+(?:\.[0-9]+)?(?:E[+-]?[0-9]+)?"       # engine str(Decimal) text; exponent form and '-0' possible
INT = r"[0-9]+"
NAME = r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}"
R1_RE = re.compile(r"^Reason: [0-9]+ completed trades; at least 30 are required \(G-6\)\. Metrics are shown for transparency only$")
R2_RE = re.compile(r"^Reason: [0-9]+ completed trades; PASS is unavailable in v1 and no out-of-sample split was evaluated$")
_I = r"[0-9]{1,12}"
R3_RES = (
    re.compile(rf"^Reason: decision bar {_I}: stop distance is unavailable or not positive$"),
    re.compile(rf"^Reason: decision bar {_I}: stop level is not positive$"),
    re.compile(rf"^Reason: decision bar {_I}: take-profit distance is unavailable or not positive$"),
    re.compile(rf"^Reason: decision bar {_I}: take-profit level is not positive$"),
    re.compile(rf"^Reason: decision bar {_I}: requested notional is not positive \(equity exhausted\)$"),
    re.compile(rf"^Reason: decision bar {_I}: requested notional {DEC} plus entry fee {DEC} exceeds realised equity {DEC}; no leverage and no resizing$"),
)
R4_RE = re.compile(r"^Reason: engine source files are unreadable \([A-Za-z]{1,40}\); G-7 identity cannot be recorded$")
VERDICT_RE = re.compile(r"^Verdict: (NO RESULT / INSUFFICIENT DATA|EXPLORATORY|REJECTED)$")
STRATEGY_RE = re.compile(rf"^Strategy: ({NAME}) sha256 ({H}|None)$")
DATASET_RE = re.compile(rf"^Dataset manifest sha256: ({H}|None)$")
ENGINE_ID_RE = re.compile(rf"^Engine ([A-Za-z0-9._\-]+) source sha256: ({H}|None)$")
CONFIG_HASH_RE = re.compile(rf"^Config sha256: ({H}|None)$")
CONFIG_LINE_RE = re.compile(rf"^Config ({'|'.join(CONFIG_KEYS)}): ({DEC})$")
COUNTER_RE = re.compile(rf"^Counter ({'|'.join(COUNTER_KEYS)}): ({INT})$")
LIMIT_PREFIX = "Limitation: "
MAX_LINE = 320
MAX_DIAG = 500

# metric value grammar: sentinels are engine text (not JSON null) and appear only where the engine emits them
METRIC_VALUE_RES = {
    "completed_trades": INT, "wins": INT, "losses_or_flat": INT, "folds": r"1",
    "win_rate": rf"(?:{DEC}|None)", "largest_win_share_of_gross_profit": rf"(?:{DEC}|None)",
    "oos_100_trade_threshold_evaluated": r"False", "funding_cash_flow": r"not modelled"}
METRIC_LINE_RES = {k: re.compile(rf"^{k}: {METRIC_VALUE_RES.get(k, DEC)}$") for k in METRIC_KEYS}


def strip_engine_block(lines):
    """Drop every engine line containing either stale G-7 marker and the engine's own final footer line, before
    classification. The footer is re-emitted once by the report as the single FOOTER line."""
    kept = [x for x in lines if not any(m in x for m in STALE_G7_MARKERS)]
    while kept and kept[-1] == REPORT_FOOTER:
        kept.pop()
    return kept


def decimal_equal(engine_text, stage4_text):
    """Exact numeric equality of engine text and a Stage 4 plain-decimal field (no tolerance, never text equality).
    Parsed with the stdlib Decimal constructor; '-0' equals '0'."""
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(engine_text) == Decimal(stage4_text)
    except InvalidOperation:
        return False


# ---- report lint ------------------------------------------------------------------------------------------
CLASSES = ("FIELD", "PROSE", "NOTICE", "ENGINE_DIAG", "ENGINE", "FOOTER")


_RUN_KEY_RE = re.compile(r"^run\[([^\]]*)\]\.([A-Za-z_0-9]+)$")
_DERIVED_DOWNGRADES = frozenset((
    "replay_not_run", "replay_not_comparable", "replay_error", "verifier_not_in_registry",
    "local_durable_not_attempted", "archive_L1_not_attempted", "data_retrospective",
    "retrospective_layer2_disabled", "chronology_recorded_after_data", "chronology_not_recorded"))
_ANCHOR_CODES = ("anchor_absent", "anchor_pending", "anchor_verifier_unavailable")


def _derived_downgrades(fields, status):
    """Downgrade codes that follow from printed report fields and the classifier (stage4_schema.classify). The
    replay record's network_used is const false in s4.replay.v1, so replay_ok depends only on printed fields plus
    the R0 registry. Anchors are not printed, so anchor codes are handled by the D38 shape rule instead."""
    need = set()
    runs = {}
    for k, v in fields.items():
        m = _RUN_KEY_RE.match(k)
        if m:
            runs.setdefault(m.group(1), {})[m.group(2)] = v
    for r in runs.values():
        if r.get("replay") in ("not_run", "not_comparable", "error"):
            need.add("replay_" + r["replay"])
        if r.get("local_durable") == "not_attempted":
            need.add("local_durable_not_attempted")
        if r.get("archive_L1") == "not_attempted":
            need.add("archive_L1_not_attempted")
        if r.get("replay") == "equal_local" and fields.get("report.verifier_source_sha256") not in sch.R0_REGISTRY:
            need.add("verifier_not_in_registry")
    retro = fields.get("report.data_origin") == "retrospective_exploratory"
    if retro:
        need.add("data_retrospective")
    chron = fields.get("report.chronology_status")
    if chron == "recorded_after_first_scored_bar":
        need.add("chronology_recorded_after_data")
    elif chron == "not_recorded":
        need.add("chronology_not_recorded")
    if (retro and status == "S4_COMPLETE" and runs
            and all(r.get("local_durable") == "ok" and r.get("archive_L1") == "ok" and r.get("replay") == "equal_local"
                    and fields.get("report.verifier_source_sha256") in sch.R0_REGISTRY for r in runs.values())):
        need.add("retrospective_layer2_disabled")        # classifier: all runs replay_ok under D42 R-A
    return need


# Rev 9 C.4 per-run fields (always required) and the CostCase fields copied from the prereg (Rev 9 C.1). The
# fee_evidence_ref is non-null iff fee_status=evidence_backed (Rev 9 C.1), so it is conditional.
_RUN_REQUIRED = ("run_id", "body_sha256", "local_durable", "archive_L1", "replay", "engine_verdict",
                 "completed_trades", "open_position_at_end", "volume_label", "layer2_status",
                 "cost_kind", "fee_bps", "fee_status", "slippage_bps", "slippage_status",
                 "funding_cash_flow", "claim_scope")


def _check_run_consistency(fields, run_keys, status, add):
    """G2 cross-field consistency: run[ref] is the reference_zero_cost run and every other run an
    assumed_cost_scenario; completed_trades matches volume_label (29 below_30, 30 and 99 exploratory, 100 reached);
    S4_COMPLETE needs the reference run at 30 or more completed trades. Malformed values are refused."""
    for rid in run_keys:
        rid_v, bsha = fields.get("run[%s].run_id" % rid), fields.get("run[%s].body_sha256" % rid)
        if rid_v is not None and bsha is not None and not sch.run_identity_ok(rid_v, bsha):
            add("provenance_contradiction")
        kind = fields.get("run[%s].cost_kind" % rid)
        if kind is not None and kind != ("reference_zero_cost" if rid == "ref" else "assumed_cost_scenario"):
            add("schema_violation")
        n = fields.get("run[%s].completed_trades" % rid)
        if n is None:
            continue
        if not re.fullmatch(r"[0-9]+", n):
            add("schema_violation")
            continue
        n = int(n)
        want = "below_30" if n < 30 else ("exploratory_volume_30_to_99" if n < 100 else "volume_100_reached")
        label = fields.get("run[%s].volume_label" % rid)
        if label is not None and label != want:
            add("schema_violation")
        if rid == "ref" and n < 30 and status == "S4_COMPLETE":
            add("schema_violation")


def _check_run_blocks(fields, field_counts, run_keys, add):
    """Production S4_COMPLETE only (Rev 8 section 5, Rev 9 C.1/C.4, Rev 10 section 1): run ids follow the closed
    id format, exactly one reference run run[ref] exists, and every run block states every mandated field once."""
    for rid, ks in run_keys.items():
        if not sch.CASE_ID_RE.match(rid):
            add("schema_violation")
            continue
        if any(f not in ks for f in _RUN_REQUIRED):
            add("schema_violation")
        ref_present = "fee_evidence_ref" in ks
        if (fields.get("run[%s].fee_status" % rid) == "evidence_backed") != ref_present:
            add("schema_violation")
        if any(field_counts.get("run[%s].%s" % (rid, f), 0) > 1 for f in ks):
            add("schema_violation")
    if "ref" not in run_keys:
        add("schema_violation")



def _check_downgrade_codes(fields, field_counts, channel, status, add):
    """Rev 9 C.4 iff, both directions. Listed derivable downgrades must match the printed evidence exactly (extras
    refused for every non-INVALID report); on production S4_COMPLETE every derivable one is also required, because
    the classifier lists exactly the downgrades there (for S4_INSUFFICIENT_DATA it lists only INSUFFICIENT codes).
    D38: while anchors are disabled the anchor codes are exactly anchor_absent, or anchor_pending together with
    anchor_verifier_unavailable."""
    raw = fields.get("report.reason_codes")
    listed = raw.split(",") if raw else []
    scope_down = set(sch.CODE_SCOPES["DOWNGRADE"])
    if channel == "synthetic_test":
        if status == "S4_COMPLETE" and "report.reason_codes" in fields:
            add("schema_violation")             # the synthetic channel has no downgrades
        if any(x in scope_down for x in listed):
            add("schema_violation")
        return
    if channel != "production":
        return
    need = _derived_downgrades(fields, status)
    if status == "S4_COMPLETE":
        # Rev 9 C.4 / Rev 10 section 2: production S4_COMPLETE carries at least one run block, and every run block
        # states local_durable, archive_L1 and replay (the facts the downgrade rules derive from).
        run_keys = {}
        for k in fields:
            m = _RUN_KEY_RE.match(k)
            if m:
                run_keys.setdefault(m.group(1), set()).add(m.group(2))
        if not run_keys or any(not {"local_durable", "archive_L1", "replay"} <= ks for ks in run_keys.values()):
            add("schema_violation")
        _check_run_blocks(fields, field_counts, run_keys, add)
        if not listed or field_counts.get("report.reason_codes") != 1:
            add("schema_violation")             # production COMPLETE always has a downgrade while anchors are disabled
            return
        if not need <= set(listed):
            add("schema_violation")
    if any(x in _DERIVED_DOWNGRADES and x not in need for x in listed):
        add("schema_violation")                 # extra downgrade code inconsistent with the printed evidence
    anchors = [x for x in listed if x in _ANCHOR_CODES]
    if status == "S4_COMPLETE" or anchors:
        absent, pending = "anchor_absent" in listed, "anchor_pending" in listed
        if absent == pending or ("anchor_verifier_unavailable" in listed) != pending:
            add("schema_violation")


def lint_report(text, footer=REPORT_FOOTER):
    """Return the ordered, de-duplicated list of INVALID reason codes found ([] when the text passes). Line classes:
    FIELD, PROSE, NOTICE, ENGINE, ENGINE_DIAG, FOOTER. Exactly one FOOTER, last non-empty, byte-exact; the full
    footer constant anywhere else is footer_violation. Free-text exemptions do not exist."""
    codes = []

    def add(c):
        if c not in codes:
            codes.append(c)

    if not isinstance(text, str):
        return ["schema_violation"]
    lines = text.split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    parsed = []
    for ln in lines:
        cls, sep, rest = ln.partition(" ")
        if cls not in CLASSES or not sep:
            add("schema_violation")
            continue
        parsed.append((cls, rest))
    # footer rule: removal by index only
    foot_idx = [i for i, (c, _) in enumerate(parsed) if c == "FOOTER"]
    if len(foot_idx) != 1 or foot_idx[0] != len(parsed) - 1 or parsed[foot_idx[0]][1] != footer:
        add("footer_violation")
    for i, (c, rest) in enumerate(parsed):
        if c != "FOOTER" and footer in rest:
            add("footer_violation")
    verdict = None
    reasons = []          # (kind, line) in order
    counters = {}
    cfg_hash_none = None
    engine_hash_none = None
    strat = None
    kinds_seen = []
    notices_seen = set()
    fields = {}
    field_counts = {}
    for i, (c, rest) in enumerate(parsed):
        if c == "FOOTER":
            continue
        if c == "FIELD":
            key, eq, val = rest.partition("=")
            if not eq:
                add("schema_violation")
                continue
            field_counts[key] = field_counts.get(key, 0) + 1
            fields[key] = val
            prob = sch.key_problem(key, val)
            if prob:
                add(prob)
            elif any(t in val for t in FORBIDDEN_FIELD_TOKENS):
                add("forbidden_token")
            elif not _field_value_ok(key, val):
                add("schema_violation")
        elif c == "PROSE":
            p = prose_problem(rest)
            if p:
                add(p)
            if any(t in rest for t in FORBIDDEN_FIELD_TOKENS):
                add("forbidden_token")
        elif c == "NOTICE":
            if rest not in NOTICE_BY_TEXT:
                add("schema_violation")
            else:
                notices_seen.add(NOTICE_BY_TEXT[rest])
        elif c == "ENGINE_DIAG":
            if not rest.isascii() or len(rest) > MAX_DIAG or not rest:
                add("schema_violation")
            if rest.startswith("Reason: "):
                reasons.append(("DIAG", rest))
        elif c == "ENGINE":
            if len(rest) > MAX_LINE:
                add("schema_violation")
                continue
            kind = _engine_line(rest, counters)
            kinds_seen.append(kind)
            if kind is None:
                add("schema_violation")
            elif kind.startswith("Verdict:"):
                verdict = rest[len("Verdict: "):]
            elif kind in ("R1", "R2", "R3", "R4"):
                reasons.append((kind, rest))
            elif kind == "Strategy":
                strat = STRATEGY_RE.fullmatch(rest)
            elif kind == "ENGINE_ID":
                engine_hash_none = ENGINE_ID_RE.fullmatch(rest).group(2) == "None"
            elif kind == "CONFIG_HASH":
                cfg_hash_none = CONFIG_HASH_RE.fullmatch(rest).group(1) == "None"
            elif kind == "CONFIG_LINE":
                if cfg_hash_none is not False:
                    add("schema_violation")        # with Config sha256 None these must be ENGINE_DIAG
    if strat is not None:
        name, h = strat.group(1), strat.group(2)
        if h == "None" and name != "None":
            add("schema_violation")
    # engine identity (Rev 12 A2-d): the engine source hash is None if and only if R4 is present
    if engine_hash_none is not None and engine_hash_none != any(k == "R4" for k, _ in reasons):
        add("schema_violation")
    # required structure: once engine output is present, the renderer's always-printed lines are mandatory
    has_engine = any(k not in ("LIMITATION", None) for k in kinds_seen) or any(c == "ENGINE_DIAG" for c, _ in parsed)
    if has_engine:
        for need in ("Verdict:", "Strategy", "DATASET", "ENGINE_ID", "CONFIG_HASH"):
            if kinds_seen.count(need) != 1:
                add("schema_violation")
    # required notices, derived from the report's own lines
    need_n = set()
    if "METRIC" in kinds_seen:
        need_n.add("N6")
    for k, v in fields.items():
        if k.endswith(".volume_label"):
            need_n.add("N11")
        if k.endswith(".replay") and v == "equal_local":
            need_n.add("N7")
        if k.endswith(".archive_L1") and v == "ok":
            need_n.add("N9")
        if k.endswith(".cost_kind") and v == "assumed_cost_scenario":
            need_n.add("N8")
    # mandatory report header: any report carrying FIELD lines needs exactly one valid channel; production needs
    # exactly one chronology_status (never the synthetic-only value); synthetic may only carry the synthetic value
    channel = fields.get("report.channel")
    # every report (including empty, footer-only and FIELD-free input) needs the spec's mandatory header exactly
    # once: non-INVALID reports carry the six always-required fields; an S4_INVALID report is the minimal form
    required = ("report.schema_id", "report.channel", "report.prereg_sha256", "report.data_status")
    if fields.get("report.data_status") == "S4_INVALID":
        required += ("report.reason_codes",)
    else:
        required += ("report.return_verification", "report.trade_readiness")
    if any(field_counts.get(k) != 1 for k in required):
        add("schema_violation")
    sid = fields.get("report.schema_id")
    if channel in sch.CHANNELS and sid in ("s4.report.v1", "s4.synthetic_report.v1"):
        if sid != ("s4.report.v1" if channel == "production" else "s4.synthetic_report.v1"):
            add("channel_mismatch")
    if True:
        if field_counts.get("report.channel") != 1 or channel not in sch.CHANNELS:
            add("schema_violation")
        elif channel == "production" and fields.get("report.data_status") == "S4_INVALID":
            pass                                   # minimal INVALID form: no chronology required
        elif channel == "production":
            if field_counts.get("report.chronology_status") != 1 or fields["report.chronology_status"] not in sch.CHRONOLOGY:
                add("schema_violation")
            elif fields["report.chronology_status"] == "not_applicable_synthetic":
                add("channel_mismatch")
            elif fields["report.chronology_status"] == "anchored_before_first_scored_bar" and not sch.ANCHOR_ENABLED:
                add("evidence_claim_without_gates")    # F2/D38: anchored chronology is unreachable while anchors are disabled
        elif "report.chronology_status" in fields and fields["report.chronology_status"] != "not_applicable_synthetic":
            add("channel_mismatch")
    minimal_invalid = fields.get("report.data_status") == "S4_INVALID"
    if minimal_invalid:
        # Rev 10 section 2 minimal form: only the five header fields and the FOOTER; nothing else is required or allowed
        allowed = {"report.schema_id", "report.channel", "report.prereg_sha256", "report.data_status",
                   "report.reason_codes"}
        if any(c not in ("FIELD", "FOOTER") for c, _ in parsed) or any(k not in allowed for k in fields):
            add("schema_violation")
    # report.reason_codes: comma-separated codes from the closed inventory (one code is a valid list); an INVALID
    # report lists non-contingent INVALID-scope codes, any other report lists INSUFFICIENT/ROW_LEVEL/DOWNGRADE codes
    status = fields.get("report.data_status")
    rc_count = field_counts.get("report.reason_codes", 0)
    if rc_count > 1:
        add("schema_violation")        # F5: exactly one report.reason_codes line, in every branch (INVALID included)
    if status == "S4_INSUFFICIENT_DATA":
        if rc_count != 1 or not fields.get("report.reason_codes"):
            add("schema_violation")    # Rev 9 C.4: reason_codes is non-empty whenever data_status is not S4_COMPLETE
        elif not any(x in sch.CODE_SCOPES["INSUFFICIENT"] for x in fields["report.reason_codes"].split(",")):
            add("schema_violation")    # F3: at least one INSUFFICIENT-scope code; DOWNGRADE/ROW_LEVEL alone is not enough
    if status in ("S4_COMPLETE", "S4_INSUFFICIENT_DATA", "S4_INVALID") and not minimal_invalid:
        _rk = {}
        for k in fields:
            m = _RUN_KEY_RE.match(k)
            if m:
                _rk.setdefault(m.group(1), set()).add(m.group(2))
        _check_run_consistency(fields, _rk, status, add)
    if status in ("S4_COMPLETE", "S4_INSUFFICIENT_DATA"):
        _check_downgrade_codes(fields, field_counts, channel, status, add)
    if "report.reason_codes" in fields:
        listed = fields["report.reason_codes"].split(",")
        if minimal_invalid:
            ok_codes = set(sch.CODE_SCOPES["INVALID"])
        elif status == "S4_COMPLETE":
            ok_codes = set(sch.CODE_SCOPES["DOWNGRADE"])      # a COMPLETE report lists downgrade codes only
        else:
            ok_codes = set(sch.CODE_SCOPES["INSUFFICIENT"]) | set(sch.CODE_SCOPES["ROW_LEVEL"]) \
                | set(sch.CODE_SCOPES["DOWNGRADE"])
        if not all(x in ok_codes for x in listed) or len(set(listed)) != len(listed):
            add("schema_violation")
    if minimal_invalid:
        pass
    elif channel == "synthetic_test":
        need_n.add("N12")
    elif channel == "production" and fields.get("report.data_status") != "S4_INVALID" \
            and fields.get("report.chronology_status") in sch.CHRONOLOGY:
        need_n.add("N13" if fields["report.chronology_status"] == "anchored_before_first_scored_bar" else "N10")
    if not need_n <= notices_seen:
        add("schema_violation")
    seq = [k for k, _ in reasons]
    _check_reason_sequence(seq, verdict, add)
    _reconcile_r3(seq, counters, add)
    if any(c == "ENGINE_DIAG" for c, _ in parsed) and verdict not in ("NO RESULT / INSUFFICIENT DATA", "REJECTED"):
        add("engine_diag_misplaced")
    return codes


def _field_value_ok(key, val):
    pat, _ = sch.normalise_path(key)
    spec = sch.REPORT_INVENTORY.get(pat)
    if spec is None:
        return False
    kind = spec[0]
    if kind in ("int",):
        return bool(re.fullmatch(r"-?[0-9]+", val))
    if kind == "bool":
        return val in ("true", "false")
    if kind == "const":
        return val == ("false" if spec[1] is False else "true" if spec[1] is True else spec[1])
    return sch.check_value(spec, val)


def _engine_line(rest, counters):
    if VERDICT_RE.fullmatch(rest):
        return "Verdict:"
    if R1_RE.fullmatch(rest):
        return "R1"
    if R2_RE.fullmatch(rest):
        return "R2"
    if any(r.fullmatch(rest) for r in R3_RES):
        return "R3"
    if R4_RE.fullmatch(rest):
        return "R4"
    m = STRATEGY_RE.fullmatch(rest)
    if m:
        return "Strategy"
    if DATASET_RE.fullmatch(rest):
        return "DATASET"
    if ENGINE_ID_RE.fullmatch(rest):
        return "ENGINE_ID"
    if CONFIG_HASH_RE.fullmatch(rest):
        return "CONFIG_HASH"
    if CONFIG_LINE_RE.fullmatch(rest):
        return "CONFIG_LINE"
    m = COUNTER_RE.fullmatch(rest)
    if m:
        counters[m.group(1)] = int(m.group(2))
        return "COUNTER"
    if rest.startswith(LIMIT_PREFIX) and rest[len(LIMIT_PREFIX):] in ACCEPTED_LIMITATIONS:
        return "LIMITATION"
    for k, rx in METRIC_LINE_RES.items():
        if rx.fullmatch(rest):
            return "METRIC"
    return None          # includes any G-7 line, any other Reason: line, unknown keys


_ALLOWED_SEQ = (            # (sequence of reason kinds, allowed engine verdicts)
    (("DIAG+",), ("NO RESULT / INSUFFICIENT DATA", "REJECTED")),
    (("DIAG+", "R4"), ("NO RESULT / INSUFFICIENT DATA", "REJECTED")),
    (("R1", "R3*"), ("NO RESULT / INSUFFICIENT DATA",)),
    (("R1", "R4", "R3*"), ("NO RESULT / INSUFFICIENT DATA",)),
    (("R2", "R3*"), ("EXPLORATORY",)),
    (("R2", "R4", "R3*"), ("NO RESULT / INSUFFICIENT DATA",)),
)


def _shape(seq):
    """Reduce a reason-kind list to a pattern key, or None if its order is invalid."""
    seq = list(seq)
    if not seq:
        return None
    i, out = 0, []
    if seq[0] == "DIAG":
        while i < len(seq) and seq[i] == "DIAG":
            i += 1
        out.append("DIAG+")
    elif seq[0] in ("R1", "R2"):
        out.append(seq[0])
        i = 1
    else:
        return None
    if i < len(seq) and seq[i] == "R4":
        out.append("R4")
        i += 1
    n3 = 0
    while i < len(seq) and seq[i] == "R3":
        n3 += 1
        i += 1
    if i != len(seq):
        return None
    if n3:
        if out[0] == "DIAG+":
            return None
        out.append("R3*")
    elif out[0] in ("R1", "R2"):
        out.append("R3*")
    return tuple(out)


def _check_reason_sequence(seq, verdict, add):
    if not seq:
        return
    shape = _shape(seq)
    if shape is None:
        add("schema_violation")
        return
    for s, verdicts in _ALLOWED_SEQ:
        if shape == s:
            if verdict not in verdicts:
                add("schema_violation")        # e.g. R4 under EXPLORATORY: the engine downgrades first
            return
    add("schema_violation")


def _reconcile_r3(seq, counters, add):
    n3 = seq.count("R3")
    recorded = counters.get("rejection_reasons_recorded")
    rejected = counters.get("entries_rejected")
    if recorded is None:
        if n3:
            add("provenance_contradiction")
        return
    if n3 != min(20, recorded):
        add("provenance_contradiction")
    if rejected is not None and rejected != recorded:
        add("provenance_contradiction")
