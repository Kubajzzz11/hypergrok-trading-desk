#!/usr/bin/env python3
"""Offline tests for scripts/stage4_lint.py. Static source checks (ast / text, no import of engine code) and
hand-built synthetic text only. No engine execution, data, network, replay or trading. Descriptive-only design:
nothing here tests or implies inference, performance, authenticity or readiness."""
import ast
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import stage4_lint as lint  # noqa: E402
import stage4_schema as sch  # noqa: E402

H = "a" * 64
FOOT = lint.REPORT_FOOTER


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def assigned_literal(source, name):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found")


SYN_HDR = ["FIELD report.schema_id=s4.synthetic_report.v1", "FIELD report.channel=synthetic_test",
           f"FIELD report.prereg_sha256={H}", "FIELD report.data_status=S4_COMPLETE",
           "FIELD report.return_verification=not_established", "FIELD report.trade_readiness=NOT_ASSESSED"]
PROD_HDR = [x.replace("s4.synthetic_report.v1", "s4.report.v1").replace("synthetic_test", "production")
            for x in SYN_HDR]


REF_FIELDS = {"run_id": "run-" + H[:32], "body_sha256": H, "engine_verdict": "EXPLORATORY", "completed_trades": "31",
              "open_position_at_end": "false", "volume_label": "exploratory_volume_30_to_99",
              "layer2_status": "unavailable", "cost_kind": "reference_zero_cost", "fee_bps": "0",
              "fee_status": "declared_zero_reference", "slippage_bps": "0", "slippage_status": "declared_zero_reference",
              "funding_cash_flow": "not_modelled", "claim_scope": "assumption_conditional_arithmetic"}
SC_FIELDS = {**REF_FIELDS, "cost_kind": "assumed_cost_scenario", "fee_bps": "4.5", "fee_status": "unverified_assumed",
             "slippage_bps": "10", "slippage_status": "assumed"}
N11_LINE = "NOTICE " + lint.NOTICES["N11"]


def complete_run(lines):
    """Add every spec-mandated run field that a test's partial run block omits (hand-built defaults), plus N11."""
    lines = list(lines)
    ids = []
    for x in lines:
        m = re.match(r"FIELD run\[([^\]]*)\]\.([A-Za-z_0-9]+)=", x)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    for rid in ids:
        have = {re.match(r"FIELD run\[[^\]]*\]\.([A-Za-z_0-9]+)=", x).group(1) for x in lines
                if x.startswith("FIELD run[%s]." % rid)}
        base = REF_FIELDS if rid == "ref" else SC_FIELDS
        lines += ["FIELD run[%s].%s=%s" % (rid, k, v) for k, v in base.items() if k not in have]
    return lines + ([N11_LINE] if ids and N11_LINE not in lines else [])


PRUN = complete_run(["FIELD run[ref].local_durable=ok", "FIELD run[ref].archive_L1=ok",
                     "FIELD run[ref].replay=not_comparable"])
N9 = "NOTICE " + lint.NOTICES["N9"]


def report(*lines, footer=True, hdr=True):
    """Valid synthetic header (and N12) is prepended unless hdr=False; header tests build their own."""
    out = (SYN_HDR + ["NOTICE " + lint.NOTICES["N12"]] if hdr else []) + list(lines)
    if footer:
        out.append("FOOTER " + FOOT)
    return "\n".join(out)


def engine_block(verdict="EXPLORATORY", reasons=(), strategy=f"Strategy: ema 1 sha256 {H}", engine_hash=H,
                 cfg_hash=H, counters=None, cfg_lines=True):
    lines = [f"ENGINE Verdict: {verdict}"] + [f"ENGINE {r}" for r in reasons]
    lines += [f"ENGINE {strategy}", f"ENGINE Dataset manifest sha256: {H}",
              f"ENGINE Engine {lint.ENGINE_VERSION} source sha256: {engine_hash}", f"ENGINE Config sha256: {cfg_hash}"]
    if cfg_lines:
        lines += ["ENGINE Config initial_equity: 10000"]
    c = {k: 0 for k in lint.COUNTER_KEYS}
    c.update(counters or {})
    lines += [f"ENGINE Counter {k}: {v}" for k, v in sorted(c.items())]
    return lines


R2 = "Reason: 31 completed trades; PASS is unavailable in v1 and no out-of-sample split was evaluated"
R1 = "Reason: 29 completed trades; at least 30 are required (G-6). Metrics are shown for transparency only"
R4 = "Reason: engine source files are unreadable (OSError); G-7 identity cannot be recorded"
R3 = "Reason: decision bar 12: stop level is not positive"


class DriftGuards(unittest.TestCase):
    """D1-D7: static drift guards against the engine and Stage 3 source text. Nothing is imported or run."""

    def test_d1_footer_matches_engine_and_stage1_doc(self):
        self.assertEqual(assigned_literal(read("scripts/backtest/engine.py"), "REPORT_FOOTER"), FOOT)
        self.assertIn(f'"{FOOT}"', read("docs/STAGE1_DECISIONS.md"))

    def test_d2_limitations_last_is_footer_prefix_with_period(self):
        eng = assigned_literal(read("scripts/backtest/engine.py"), "LIMITATIONS")
        self.assertEqual(tuple(eng), lint.LIMITATIONS)
        self.assertEqual(lint.LIMITATIONS[-1][:-1] + ", and it is not a Risk PASS or trade approval.", FOOT)
        self.assertNotEqual(lint.LIMITATIONS[-1], FOOT)

    def test_d3_stale_markers_equal_stage3(self):
        self.assertEqual(assigned_literal(read("scripts/stage3_run.py"), "STALE_G7_MARKERS"), lint.STALE_G7_MARKERS)
        eng = read("scripts/backtest/engine.py")
        hits = [x for x in lint.LIMITATIONS if lint.STALE_G7_MARKERS[0] in x]
        self.assertEqual(len(hits), 1)
        g7 = assigned_literal(eng, "G7_STATUS")
        self.assertTrue(f"G-7: {g7}".startswith(lint.STALE_G7_MARKERS[1]))
        for x in lint.ACCEPTED_LIMITATIONS:
            self.assertFalse(any(m in x for m in lint.STALE_G7_MARKERS))

    def test_d4_reject_call_sites_and_texts(self):
        tree = ast.parse(read("scripts/backtest/engine.py"))
        texts = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "reject"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"):
                arg = node.args[1]
                if isinstance(arg, ast.JoinedStr):
                    texts.append((node.lineno, "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in arg.values)))
                else:
                    texts.append((node.lineno, arg.value))
        texts = [t for _, t in sorted(texts)]
        self.assertEqual(len(texts), 6)
        fixed = [t for t in texts if "{}" not in t]
        self.assertEqual(len(fixed), 5)
        for rx, t in zip(lint.R3_RES[:5], fixed):
            self.assertTrue(rx.match("Reason: decision bar 1: " + t), t)
        dyn = [t for t in texts if "{}" in t][0]
        self.assertEqual(dyn, "requested notional {} plus entry fee {} exceeds realised equity {}; no leverage and no resizing")
        self.assertTrue(lint.R3_RES[5].match(
            "Reason: decision bar 1: requested notional 1E+3 plus entry fee 0E-48 exceeds realised equity -0; "
            "no leverage and no resizing"))

    def test_d5_metric_and_counter_keys_and_sentinels(self):
        src = read("scripts/backtest/engine.py")
        keys = re.findall(r'^        \("([a-z0-9_]+)", ', src[src.index("metrics = ("):src.index("return metrics, open_pos")], re.M)
        self.assertEqual(tuple(keys), lint.METRIC_KEYS)
        counters = re.search(r"for name in \(([^)]*)\)\}", src, re.S).group(1)
        names = tuple(re.findall(r'"([a-z_]+)"', counters))
        self.assertEqual(names + ("rejection_reasons_recorded",), lint.COUNTER_KEYS)
        ok = ["win_rate: None", "win_rate: 0.5", "largest_win_share_of_gross_profit: None", "folds: 1",
              "oos_100_trade_threshold_evaluated: False", "funding_cash_flow: not modelled",
              "realised_net_pnl: 1E+3", "gross_profit: 0E-48", "open_position_entry_fee: -0",
              "max_drawdown_fraction: 0.0029940119760479041916167664670658682634730538922155"]
        for line in ok:
            k = line.split(":")[0]
            self.assertTrue(lint.METRIC_LINE_RES[k].match(line), line)
        bad = ["oos_100_trade_threshold_evaluated: True", "funding_cash_flow: 0", "folds: 2", "wins: None",
               "gross_profit: None", "gross_profit: NaN", "gross_profit: Infinity"]
        for line in bad:
            self.assertIsNone(lint.METRIC_LINE_RES[line.split(":")[0]].match(line), line)

    def test_d6_config_keys_match_engine(self):
        src = read("scripts/backtest/engine.py")
        for k in lint.CONFIG_KEYS:
            self.assertIn(f'("{k}", config.', src)

    def test_d7_prereg_hash_is_engine_path(self):
        """The engine hashes json.dumps(_canonical(spec), sort_keys=True, separators=(',',':')) with SHA-256 of the
        UTF-8 text. S4-1 defines no second implementation; it only checks this source text has not changed."""
        src = read("scripts/backtest/engine.py")
        self.assertIn('content = json.dumps(_canonical(spec), sort_keys=True, separators=(",", ":"))', src)
        self.assertIn("spec_hash = _sha256(content)", src)

    def test_engine_version_matches(self):
        self.assertEqual(assigned_literal(read("scripts/backtest/engine.py"), "ENGINE_VERSION"), lint.ENGINE_VERSION)


class FooterAndVocabulary(unittest.TestCase):
    def test_valid_report_passes(self):
        self.assertEqual(lint.lint_report(report("PROSE The candle interval is 1h.")), [])

    def test_footer_must_be_last_exactly_once_and_byte_exact(self):
        self.assertIn("footer_violation", lint.lint_report(report("PROSE x") + "\nPROSE after"))
        self.assertIn("footer_violation", lint.lint_report(report("PROSE x", "FOOTER " + FOOT)))
        for bad in (FOOT.lower(), FOOT + " ", FOOT.replace(",", ""), lint.LIMITATIONS[-1]):
            self.assertIn("footer_violation", lint.lint_report("PROSE x\nFOOTER " + bad), bad)
        self.assertIn("footer_violation", lint.lint_report("PROSE x"))

    def test_footer_text_elsewhere_and_forbidden_claim_near_footer(self):
        codes = lint.lint_report(report("PROSE This rule is profitable. " + FOOT))
        self.assertIn("footer_violation", codes)
        self.assertIn("forbidden_word", lint.lint_report(report("PROSE This rule is profitable.")))
        self.assertIn("forbidden_word", lint.lint_report(report("PROSE The strategy passes")))
        self.assertIn("footer_violation", lint.lint_report(report("ENGINE Limitation: " + FOOT)))

    def test_line82_limitation_allowed_footer_duplicate_rejected(self):
        self.assertEqual(lint.lint_report(report("ENGINE Limitation: " + lint.LIMITATIONS[-1])), [])
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE Limitation: " + lint.LIMITATIONS[0] + "x")))

    def test_prose_vocabulary(self):
        for bad in ("p_value", "P-Value", "pvalue", "p value", "p​value", "A 95% confidence interval",
                    "net return", "gross", "sealed holdout", "it is verified", "statistically", "preregistered"):
            self.assertIn("forbidden_word", lint.lint_report(report("PROSE " + bad)), bad)
        for ok in ("The candle interval is 1h.", "map value", "network", "unrealised", "preregistration"):
            self.assertEqual(lint.lint_report(report("PROSE " + ok)), [], ok)
        self.assertIn("schema_violation", lint.lint_report(report("PROSE café а")))

    def test_notices_exact_template_only(self):
        for text in lint.NOTICES.values():
            self.assertEqual(lint.lint_report(report("NOTICE " + text)), [])
        self.assertIn("schema_violation", lint.lint_report(report("NOTICE " + lint.NOTICES["N8"] + " ")))
        # N8 contains a forbidden word and must fail as PROSE while passing as NOTICE
        self.assertIn("forbidden_word", lint.lint_report(report("PROSE " + lint.NOTICES["N8"])))

    def test_class_prefix_required(self):
        self.assertIn("schema_violation", lint.lint_report(report("hello")))
        self.assertIn("schema_violation", lint.lint_report(7))

    def test_field_lines(self):
        rep = lambda *ls: report(*ls)  # noqa: E731
        self.assertEqual(lint.lint_report(rep("FIELD report.funding_requested=false")), [])
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD report.data_status=bogus")))
        self.assertIn("forbidden_field", lint.lint_report(rep("FIELD p_value=0.01")))
        self.assertIn("forbidden_field", lint.lint_report(rep("FIELD run[ref].net_pnl=1")))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD report.local_durable=pass")))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD run[ref].local_durable=pass")))
        self.assertEqual(lint.lint_report(rep("FIELD run[ref].local_durable=ok")), [])
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD run[gross].fee_bps=0")))
        self.assertIn("forbidden_token", lint.lint_report(rep("FIELD report.reason_codes=S4_INCONCLUSIVE")))
        self.assertEqual(lint.lint_report(rep("FIELD run[ref].l2.open_position_unrealised_usd=unavailable(no_open_position)")), [])
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD run[ref].l2.win_rate=1E-7")))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD run[ref].l2.win_rate=None")))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD run[ref].l2.win_rate=-0")))


class EngineBlock(unittest.TestCase):
    def test_r2_exploratory_passes_and_other_pass_text_fails(self):
        self.assertEqual(lint.lint_report(report(*engine_block(reasons=[R2]))), [])
        bad = "Reason: 31 completed trades; the rule PASS is confirmed"
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(reasons=[bad]))))

    def test_a1_r4_sequences(self):
        nr = "NO RESULT / INSUFFICIENT DATA"
        self.assertEqual(lint.lint_report(report(*engine_block(nr, [R2, R4], engine_hash="None"))), [])      # A1-a
        diag = ["ENGINE_DIAG Reason: simulation failed closed: x"]
        txt = report("ENGINE Verdict: REJECTED", *diag, f"ENGINE {R4}", "ENGINE Strategy: None sha256 None",
                     "ENGINE Dataset manifest sha256: None", f"ENGINE Engine {lint.ENGINE_VERSION} source sha256: None",
                     "ENGINE Config sha256: None")
        self.assertEqual(lint.lint_report(txt), [])                                                          # A1-b
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block("EXPLORATORY", [R2, R4]))))  # A1-c
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(nr, [R4, R1]))))             # A1-d
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(nr, [R1, R4, R4]))))
        self.assertIn("schema_violation", lint.lint_report(
            report("ENGINE Verdict: REJECTED", *diag, f"ENGINE {R3}")))                                      # A1-e

    def test_a1_diag_placement(self):
        nr = "NO RESULT / INSUFFICIENT DATA"
        t = report(*engine_block("EXPLORATORY"), "ENGINE_DIAG Reason: simulation failed closed: x")
        self.assertIn("engine_diag_misplaced", lint.lint_report(t))
        t = report(*engine_block(nr), "ENGINE_DIAG Reason: window problem")
        self.assertEqual(lint.lint_report(t), [])
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block("REJECTED"), "ENGINE_DIAG " + "x" * 501)))

    def test_a2_identity_sentinels(self):
        self.assertEqual(lint.lint_report(report(*engine_block(reasons=[R2], strategy="Strategy: None sha256 None"))), [])
        self.assertEqual(lint.lint_report(report(*engine_block(reasons=[R2], strategy=f"Strategy: None sha256 {H}"))), [])
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE Strategy: x sha256 None")))
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE Config sha256: " + "A" * 64)))
        self.assertIn("schema_violation", lint.lint_report(report(f"ENGINE Engine {lint.ENGINE_VERSION} source sha256: none")))
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE Config initial_equity: 5")))     # no hash seen
        self.assertEqual(lint.lint_report(report(*engine_block("NO RESULT / INSUFFICIENT DATA", [R1], cfg_hash="None",
                                                               cfg_lines=False), "ENGINE_DIAG Config initial_equity: junk")), [])
        self.assertIn("schema_violation", lint.lint_report(
            report("ENGINE Config sha256: None", "ENGINE Config initial_equity: 5")))

    def test_a5_r3_reconciliation(self):
        ok = engine_block(reasons=[R2, R3, R3], counters={"entries_rejected": 2, "rejection_reasons_recorded": 2})
        self.assertEqual(lint.lint_report(report(*ok)), [])
        many = engine_block(reasons=[R2] + [R3] * 20, counters={"entries_rejected": 25, "rejection_reasons_recorded": 25})
        self.assertEqual(lint.lint_report(report(*many)), [])
        for n in (19, 21):
            bad = engine_block(reasons=[R2] + [R3] * n, counters={"entries_rejected": 25, "rejection_reasons_recorded": 25})
            self.assertIn("provenance_contradiction", lint.lint_report(report(*bad)))
        bad = engine_block(reasons=[R2, R3], counters={"entries_rejected": 2, "rejection_reasons_recorded": 1})
        self.assertIn("provenance_contradiction", lint.lint_report(report(*bad)))
        bad = engine_block(reasons=[R2, R3], counters={})
        self.assertIn("provenance_contradiction", lint.lint_report(report(*bad)))

    def test_a6_r3_closed_templates(self):
        texts = ["stop distance is unavailable or not positive", "stop level is not positive",
                 "take-profit distance is unavailable or not positive", "take-profit level is not positive",
                 "requested notional is not positive (equity exhausted)"]
        for idx, t in zip(("1", "123456789012"), texts[:2]):
            self.assertTrue(any(r.match(f"Reason: decision bar {idx}: {t}") for r in lint.R3_RES))
        for t in texts:
            self.assertTrue(any(r.match(f"Reason: decision bar 3: {t}") for r in lint.R3_RES), t)
        long_dec = "1." + "9" * 49
        line = (f"Reason: decision bar 7: requested notional {long_dec}E+999999 plus entry fee {long_dec} exceeds "
                f"realised equity -{long_dec}; no leverage and no resizing")
        self.assertGreater(len(line), 200)
        self.assertTrue(lint.R3_RES[5].match(line))
        for bad in (line + " extra", "Reason: decision bar 7: requested notional NaN plus entry fee 1 exceeds realised equity 1; no leverage and no resizing",
                    "Reason: decision bar 7: a seventh template", "Reason: decision bar 7: stop level is not positiveé",
                    "Reason: decision bar 1234567890123: stop level is not positive"):
            self.assertFalse(any(r.match(bad) for r in lint.R3_RES), bad)

    def test_stale_g7_removed_before_classification(self):
        stale_lim = "Limitation: " + lint.LIMITATIONS[9]
        stale_line = "G-7: run evidence returned in memory only; durable run-directory storage and the engine git commit are a follow-up requirement"
        kept = lint.strip_engine_block([stale_lim, "Limitation: " + lint.LIMITATIONS[0], stale_line, FOOT])
        self.assertEqual(kept, ["Limitation: " + lint.LIMITATIONS[0]])
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE " + stale_line)))
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE " + stale_lim)))
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE G-7: run evidence stored")))
        self.assertFalse(any(m in x for x in lint.ACCEPTED_LIMITATIONS for m in lint.STALE_G7_MARKERS))

    def test_a7_decimal_numeric_equality(self):
        self.assertTrue(lint.decimal_equal("1E-7", "0.0000001"))
        self.assertTrue(lint.decimal_equal("-0", "0"))
        self.assertTrue(lint.decimal_equal("1E+3", "1000"))
        self.assertFalse(lint.decimal_equal("0.5000000000000000000000000000000000000000000000001", "0.5"))
        self.assertFalse(lint.decimal_equal("abc", "1"))

    def test_required_structure_is_enforced(self):
        full = engine_block(reasons=[R2])
        self.assertEqual(lint.lint_report(report(*full)), [])
        for needle in ("Verdict:", "Strategy:", "Dataset manifest", "source sha256", "Config sha256"):
            part = [x for x in full if needle not in x]
            self.assertIn("schema_violation", lint.lint_report(report(*part)), needle)
        dup = full + [full[0]]
        self.assertIn("schema_violation", lint.lint_report(report(*dup)))
        # ENGINE_DIAG alone also needs the structure
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE_DIAG Reason: x")))

    def test_required_notices_are_enforced(self):
        n = lambda k: "NOTICE " + lint.NOTICES[k]  # noqa: E731
        cases = [("FIELD run[ref].replay=equal_local", "N7"), ("FIELD run[ref].archive_L1=ok", "N9"),
                 ("FIELD run[ref].volume_label=below_30", "N11"),
                 ("FIELD run[sc1].cost_kind=assumed_cost_scenario", "N8")]
        for line, need in cases:
            self.assertIn("schema_violation", lint.lint_report(report(line)), line)
            self.assertEqual(lint.lint_report(report(line, n(need))), [], line)
        # N12 is required in the synthetic channel
        self.assertIn("schema_violation", lint.lint_report("\n".join(SYN_HDR + ["FOOTER " + FOOT])))
        chron = "FIELD report.chronology_status=recorded_before_first_scored_bar_unverified"
        anch = "FIELD report.chronology_status=anchored_before_first_scored_bar"
        P = lambda *ls: report(*PROD_HDR, "FIELD report.reason_codes=anchor_absent,replay_not_comparable", *PRUN, N9,
                               *ls, hdr=False)  # noqa: E731
        self.assertIn("schema_violation", lint.lint_report(P(chron)))
        # D38: anchored chronology is refused while anchors are disabled; the N13 rule is exercised with the
        # constant patched in-process (synthetic text only, no verifier exists)
        self.assertIn("evidence_claim_without_gates", lint.lint_report(P(anch, n("N13"))))
        saved = sch.ANCHOR_ENABLED
        sch.ANCHOR_ENABLED = True
        try:
            self.assertIn("schema_violation", lint.lint_report(P(anch, n("N10"))))
            self.assertIn("schema_violation", lint.lint_report(P(anch)))
            self.assertEqual(lint.lint_report(P(anch, n("N13"))), [])
        finally:
            sch.ANCHOR_ENABLED = saved
        self.assertEqual(lint.lint_report(P(chron, n("N10"))), [])
        metric = "ENGINE completed_trades: 31"
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(reasons=[R2]), metric)))
        self.assertEqual(lint.lint_report(report(*engine_block(reasons=[R2]), metric, n("N6"))), [])

    def test_mandatory_header_fields(self):
        n = lambda k: "NOTICE " + lint.NOTICES[k]  # noqa: E731
        raw = lambda *ls: report(*ls, hdr=False)  # noqa: E731
        chron = "FIELD report.chronology_status=not_recorded"
        rc = "FIELD report.reason_codes=anchor_absent,chronology_not_recorded,replay_not_comparable"
        bad = "FIELD report.chronology_status=not_applicable_synthetic"
        P = lambda *ls: raw(*PROD_HDR, rc, *PRUN, N9, *ls)  # noqa: E731
        S = lambda *ls: raw(*SYN_HDR, n("N12"), *ls)  # noqa: E731
        # valid complete headers
        self.assertEqual(lint.lint_report(P(chron, n("N10"))), [])
        self.assertEqual(lint.lint_report(S()), [])
        self.assertEqual(lint.lint_report(S(bad)), [])
        # each required field missing, in both channels
        for hdr, tail in ((SYN_HDR, [n("N12")]), (PROD_HDR, [rc, *PRUN, N9, chron, n("N10")])):
            for i in range(len(hdr)):
                part = hdr[:i] + hdr[i + 1:]
                self.assertIn("schema_violation", lint.lint_report(raw(*part, *tail)), hdr[i])
        # duplicates
        self.assertIn("schema_violation", lint.lint_report(S(SYN_HDR[3])))
        self.assertIn("schema_violation", lint.lint_report(P(PROD_HDR[1], chron, n("N10"))))
        # invalid channel value, schema_id/channel pairing
        self.assertIn("schema_violation", lint.lint_report(raw(*[x if "channel" not in x else "FIELD report.channel=other" for x in SYN_HDR], n("N12"))))
        wrong = [x.replace("s4.synthetic_report.v1", "s4.report.v1") for x in SYN_HDR]
        self.assertIn("channel_mismatch", lint.lint_report(raw(*wrong, n("N12"))))
        wrong = [x.replace("s4.report.v1", "s4.synthetic_report.v1") for x in PROD_HDR]
        self.assertIn("channel_mismatch", lint.lint_report(raw(*wrong, rc, *PRUN, N9, chron, n("N10"))))
        # production chronology: missing, duplicate, synthetic-only value; synthetic with a production value
        self.assertIn("schema_violation", lint.lint_report(P(n("N10"))))
        self.assertIn("schema_violation", lint.lint_report(P(chron, chron, n("N10"))))
        self.assertIn("channel_mismatch", lint.lint_report(P(bad, n("N10"))))
        self.assertIn("channel_mismatch", lint.lint_report(S(chron)))
        # minimal S4_INVALID form: no return_verification / trade_readiness needed, reason_codes needed
        inv = ["FIELD report.schema_id=s4.report.v1", "FIELD report.channel=production", f"FIELD report.prereg_sha256={H}",
               "FIELD report.data_status=S4_INVALID", "FIELD report.reason_codes=schema_violation"]
        self.assertEqual(lint.lint_report(raw(*inv)), [])
        self.assertIn("schema_violation", lint.lint_report(raw(*inv[:-1])))

    def test_minimal_invalid_form_and_reason_codes(self):
        H = "a" * 64
        def inv(ch, sid, codes="schema_violation", extra=()):
            return ["FIELD report.schema_id=" + sid, "FIELD report.channel=" + ch, f"FIELD report.prereg_sha256={H}",
                    "FIELD report.data_status=S4_INVALID", "FIELD report.reason_codes=" + codes, *extra]
        raw = lambda *ls: report(*ls, hdr=False)  # noqa: E731
        prod = lambda *a, **k: inv("production", "s4.report.v1", *a, **k)  # noqa: E731
        syn = lambda *a, **k: inv("synthetic_test", "s4.synthetic_report.v1", *a, **k)  # noqa: E731
        # accepted: production and synthetic minimal forms, no N12 / chronology; multiple valid INVALID codes
        self.assertEqual(lint.lint_report(raw(*prod())), [])
        self.assertEqual(lint.lint_report(raw(*syn())), [])
        self.assertEqual(lint.lint_report(raw(*prod("replay_mismatch,spent_overlap"))), [])
        # rejected: extra fields, prose, notice, engine and diag lines
        for extra in (["FIELD report.return_verification=not_established"], ["FIELD report.chronology_status=not_recorded"],
                      ["PROSE x"], ["NOTICE " + lint.NOTICES["N10"]], ["NOTICE " + lint.NOTICES["N12"]],
                      ["ENGINE Verdict: EXPLORATORY"], ["ENGINE_DIAG Reason: x"]):
            self.assertIn("schema_violation", lint.lint_report(raw(*prod(extra=extra))), extra)
        # reason codes: unknown, wrong scope, contingent, duplicate, empty entry
        for bad in ("not_a_code", "bars_incomplete", "anchor_invalid", "open_at_segment_end",
                    "schema_violation,schema_violation", "schema_violation,", ""):
            self.assertIn("schema_violation", lint.lint_report(raw(*prod(bad))), bad)
        # non-INVALID reports: INSUFFICIENT/DOWNGRADE codes accepted, INVALID-scope codes refused
        ins = [x for x in SYN_HDR if "data_status" not in x] + ["FIELD report.data_status=S4_INSUFFICIENT_DATA",
                                                                 "NOTICE " + lint.NOTICES["N12"]]
        rep = lambda codes: report(*ins, "FIELD report.reason_codes=" + codes, hdr=False)  # noqa: E731
        self.assertEqual(lint.lint_report(rep("bars_incomplete")), [])
        self.assertIn("schema_violation", lint.lint_report(rep("bars_incomplete,replay_not_run")))   # synthetic: no downgrades
        self.assertIn("schema_violation", lint.lint_report(rep("replay_mismatch")))
        self.assertIn("schema_violation", lint.lint_report(rep("anchor_expired")))

    def test_empty_footer_only_and_field_free_inputs_are_refused(self):
        self.assertIn("schema_violation", lint.lint_report(""))
        self.assertIn("schema_violation", lint.lint_report("FOOTER " + FOOT))
        self.assertIn("schema_violation", lint.lint_report(report("PROSE x", hdr=False)))
        self.assertIn("schema_violation", lint.lint_report(report("NOTICE " + lint.NOTICES["N12"], hdr=False)))
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(reasons=[R2]), hdr=False)))
        self.assertEqual(lint.lint_report(report(*engine_block(reasons=[R2]))), [])

    def test_incomplete_reports_and_unknown_verdict(self):
        full = engine_block(reasons=[R2])
        # engine block without a verdict, or with an unknown verdict token, is refused
        self.assertIn("schema_violation", lint.lint_report(report(*full[1:])))
        unknown = ["ENGINE Verdict: PASS"] + full[1:]
        self.assertIn("schema_violation", lint.lint_report(report(*unknown)))
        # two verdict lines
        self.assertIn("schema_violation", lint.lint_report(report(full[0], *full)))
        # a diagnostic-only report with no engine block at all is refused
        self.assertIn("schema_violation", lint.lint_report(report("ENGINE_DIAG Reason: x")))
        self.assertEqual(lint.lint_report(report(*full)), [])


class CompleteReasonCodes(unittest.TestCase):
    """Rev 9 C.4: reason_codes is non-empty iff data_status != S4_COMPLETE or a downgrade applied (synthetic only)."""

    def test_complete_reason_codes_converse(self):
        n = lambda k: "NOTICE " + lint.NOTICES[k]  # noqa: E731
        raw = lambda *ls: report(*ls, hdr=False)  # noqa: E731
        chron = "FIELD report.chronology_status=recorded_before_first_scored_bar_unverified"
        def P(codes, *ls):
            if codes and not any(x.startswith("FIELD run[") for x in ls):
                ls, codes = (*PRUN, *ls), codes + ",replay_not_comparable"     # F1: a complete run block is required
            ls = complete_run(ls) if codes else ls
            nine = [N9] if any(x.endswith("archive_L1=ok") for x in ls) else []
            return raw(*PROD_HDR, chron, *([f"FIELD report.reason_codes={codes}"] if codes else []),
                       n("N10"), *nine, *ls)
        # synthetic COMPLETE: no reason_codes allowed, any codes refused
        self.assertEqual(lint.lint_report(report()), [])
        self.assertIn("schema_violation", lint.lint_report(report("FIELD report.reason_codes=anchor_absent")))
        # production COMPLETE: missing/empty codes refused; anchor_absent accepted
        self.assertIn("schema_violation", lint.lint_report(P("")))
        self.assertEqual(lint.lint_report(P("anchor_absent")), [])
        self.assertEqual(lint.lint_report(P("anchor_pending,anchor_verifier_unavailable")), [])
        # anchor shapes: both, neither, pending without the unavailable code, unavailable without pending
        for bad in ("anchor_absent,anchor_pending,anchor_verifier_unavailable", "replay_not_run",
                    "anchor_pending", "anchor_absent,anchor_verifier_unavailable"):
            self.assertIn("schema_violation", lint.lint_report(P(bad)), bad)
        # scopes: INSUFFICIENT, INVALID, row-level, contingent and unknown codes are refused on COMPLETE
        for bad in ("bars_incomplete", "replay_mismatch", "volume_floor_scenario", "anchor_expired", "bogus"):
            self.assertIn("schema_violation", lint.lint_report(P("anchor_absent," + bad)), bad)
        # derivable downgrades must be listed
        ld = "FIELD run[ref].local_durable=ok"
        run = "FIELD run[ref].replay=not_run"
        self.assertIn("schema_violation", lint.lint_report(P("anchor_absent", ld, "FIELD run[ref].archive_L1=ok", run)))
        self.assertEqual(lint.lint_report(P("anchor_absent,replay_not_run", ld, "FIELD run[ref].archive_L1=ok", run)), [])
        arch = "FIELD run[ref].archive_L1=not_attempted"
        self.assertIn("schema_violation", lint.lint_report(P("anchor_absent,replay_not_run", ld, run, arch)))
        self.assertEqual(lint.lint_report(P("anchor_absent,replay_not_run,archive_L1_not_attempted", ld, run, arch)), [])
        # retrospective origin and chronology downgrades
        retro = "FIELD report.data_origin=retrospective_exploratory"
        self.assertIn("schema_violation", lint.lint_report(P("anchor_absent", retro)))
        self.assertEqual(lint.lint_report(P("anchor_absent,data_retrospective", retro)), [])

    def test_insufficient_status_codes(self):
        ins = [x for x in SYN_HDR if "data_status" not in x] + ["FIELD report.data_status=S4_INSUFFICIENT_DATA",
                                                                 "NOTICE " + lint.NOTICES["N12"]]
        rep = lambda *ls: report(*ins, *ls, hdr=False)  # noqa: E731
        self.assertIn("schema_violation", lint.lint_report(rep()))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD report.reason_codes=")))
        self.assertIn("schema_violation", lint.lint_report(rep("FIELD report.reason_codes=bars_incomplete,bars_incomplete")))
        self.assertEqual(lint.lint_report(rep("FIELD report.reason_codes=bars_incomplete")), [])



class IdentityAndReasonCodes(unittest.TestCase):
    """Synthetic regression tests for engine identity (A2-d), reason_codes conditionals and full-string matching."""

    def test_engine_hash_none_iff_r4(self):
        nr = "NO RESULT / INSUFFICIENT DATA"
        self.assertEqual(lint.lint_report(report(*engine_block(nr, [R2, R4], engine_hash="None"))), [])
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(nr, [R2, R4], engine_hash=H))))
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block(nr, [R1], engine_hash="None"))))
        self.assertIn("schema_violation", lint.lint_report(report(*engine_block("EXPLORATORY", [R2], engine_hash="None"))))

    def test_insufficient_data_requires_reason_codes(self):
        base = [x for x in SYN_HDR if "data_status" not in x] + ["FIELD report.data_status=S4_INSUFFICIENT_DATA",
                                                                  "NOTICE " + lint.NOTICES["N12"]]
        self.assertIn("schema_violation", lint.lint_report(report(*base, hdr=False)))
        ok = lint.lint_report(report(*base, "FIELD report.reason_codes=bars_incomplete", hdr=False))
        self.assertEqual(ok, [])

    def test_trailing_newline_is_not_accepted_by_line_patterns(self):
        for rx in (lint.R1_RE, lint.R4_RE, lint.VERDICT_RE, lint.CONFIG_HASH_RE):
            self.assertIsNone(rx.fullmatch("Verdict: EXPLORATORY\n"))
        self.assertIsNone(lint.CONFIG_HASH_RE.fullmatch("Config sha256: " + H + "\n"))
        self.assertIsNotNone(lint.CONFIG_HASH_RE.fullmatch("Config sha256: " + H))


class G2ReasonCodeRemediation(unittest.TestCase):
    """F1-F5 regression tests (hand-built synthetic text only). Anchors stay disabled (D38); the R0 registry is empty."""

    chron = "FIELD report.chronology_status=recorded_before_first_scored_bar_unverified"
    n10 = "NOTICE " + lint.NOTICES["N10"]

    DEFAULT_RUN = ["FIELD run[ref].local_durable=ok", "FIELD run[ref].archive_L1=ok",
                   "FIELD run[ref].replay=not_comparable"]

    def prod(self, codes, *ls, status="S4_COMPLETE", n9=False, n7=False):
        hdr = [x.replace("S4_COMPLETE", status) for x in PROD_HDR]
        if status == "S4_COMPLETE" and codes is not None and not any(x.startswith("FIELD run[") for x in ls):
            ls = (*self.DEFAULT_RUN, *ls)          # F1: production COMPLETE needs a complete run block
            codes += ",replay_not_comparable"
            n9 = True                               # the default run prints archive_L1=ok, which requires N9
        n9 = n9 or any(x.endswith("archive_L1=ok") for x in ls)
        if status == "S4_COMPLETE":
            ls = complete_run(ls)
        rc = [f"FIELD report.reason_codes={codes}"] if codes is not None else []
        ex = (["NOTICE " + lint.NOTICES["N9"]] if n9 else []) + (["NOTICE " + lint.NOTICES["N7"]] if n7 else [])
        return report(*hdr, self.chron, *rc, self.n10, *ex, *ls, hdr=False)

    def test_f1_extra_and_missing_derivable_downgrades(self):
        L = lint.lint_report
        self.assertEqual(L(self.prod("anchor_absent")), [])
        # extras inconsistent with printed evidence are refused
        for extra in ("replay_not_run", "replay_error", "local_durable_not_attempted", "archive_L1_not_attempted",
                      "data_retrospective", "chronology_not_recorded", "verifier_not_in_registry",
                      "retrospective_layer2_disabled"):
            self.assertIn("schema_violation", L(self.prod("anchor_absent," + extra)), extra)
        # a run replay value derives replay_<value>; the other values and codes are extras
        run = "FIELD run[ref].replay=not_comparable"
        base = self.DEFAULT_RUN[:2]
        self.assertIn("schema_violation", L(self.prod("anchor_absent,replay_not_run", *base, run)))
        self.assertEqual(L(self.prod("anchor_absent,replay_not_comparable", *base, run)), [])
        self.assertIn("schema_violation", L(self.prod("anchor_absent", *base, run)))
        # verifier_not_in_registry: replay equal_local while the (empty) registry cannot contain the printed hash
        eq = [*self.DEFAULT_RUN[:2], "FIELD run[ref].replay=equal_local", f"FIELD report.verifier_source_sha256={H}"]
        self.assertIn("schema_violation", L(self.prod("anchor_absent", *eq, n7=True)))
        self.assertEqual(L(self.prod("anchor_absent,verifier_not_in_registry", *eq, n7=True)), [])
        # absent printed hash is also not in the registry
        self.assertEqual(L(self.prod("anchor_absent,verifier_not_in_registry", *eq[:3], n7=True)), [])
        # D38 alternatives preserved exactly
        self.assertEqual(L(self.prod("anchor_pending,anchor_verifier_unavailable")), [])
        for bad in ("anchor_pending", "anchor_absent,anchor_pending,anchor_verifier_unavailable",
                    "anchor_verifier_unavailable"):
            self.assertIn("schema_violation", L(self.prod(bad)), bad)

    def test_f1_retrospective_layer2_disabled_trigger(self):
        L = lint.lint_report
        retro = "FIELD report.data_origin=retrospective_exploratory"
        runs = ["FIELD run[ref].local_durable=ok", "FIELD run[ref].archive_L1=ok", "FIELD run[ref].replay=equal_local",
                f"FIELD report.verifier_source_sha256={H}"]
        # empty registry: replay_ok can never hold, so retrospective_layer2_disabled is always an extra code
        self.assertIn("schema_violation", L(self.prod("anchor_absent,data_retrospective,verifier_not_in_registry,"
                                                      "retrospective_layer2_disabled", retro, *runs, n7=True, n9=True)))
        self.assertEqual(L(self.prod("anchor_absent,data_retrospective,verifier_not_in_registry", retro, *runs,
                                     n7=True, n9=True)), [])
        # with a registry holding the printed hash (patched in-process) the code becomes required, not verifier_not_in_registry
        saved = sch.R0_REGISTRY
        sch.R0_REGISTRY = frozenset((H,))
        try:
            self.assertIn("schema_violation", L(self.prod("anchor_absent,data_retrospective", retro, *runs, n7=True, n9=True)))
            self.assertEqual(L(self.prod("anchor_absent,data_retrospective,retrospective_layer2_disabled", retro, *runs,
                                         n7=True, n9=True)), [])
            self.assertIn("schema_violation", L(self.prod("anchor_absent,data_retrospective,"
                                                          "retrospective_layer2_disabled,verifier_not_in_registry",
                                                          retro, *runs, n7=True, n9=True)))
            # forward origin never carries it
            self.assertIn("schema_violation", L(self.prod("anchor_absent,retrospective_layer2_disabled", *runs,
                                                          n7=True, n9=True)))
        finally:
            sch.R0_REGISTRY = saved

    def test_f2_anchored_chronology_refused_while_disabled(self):
        L = lint.lint_report
        self.assertFalse(sch.ANCHOR_ENABLED)
        anch = "FIELD report.chronology_status=anchored_before_first_scored_bar"
        rep = report(*PROD_HDR, anch, "FIELD report.reason_codes=anchor_absent,replay_not_comparable", *PRUN, N9,
                     "NOTICE " + lint.NOTICES["N13"], hdr=False)
        self.assertIn("evidence_claim_without_gates", L(rep))
        # permitted unverified / retrospective chronology semantics are unchanged
        for c, n in (("recorded_before_first_scored_bar_unverified", "N10"), ("recorded_after_first_scored_bar", "N10"),
                     ("not_recorded", "N10")):
            codes = {"recorded_after_first_scored_bar": "chronology_recorded_after_data",
                     "not_recorded": "chronology_not_recorded"}.get(c)
            rc = "anchor_absent,replay_not_comparable" + ("," + codes if codes else "")
            self.assertEqual(L(report(*PROD_HDR, "FIELD report.chronology_status=" + c, "FIELD report.reason_codes=" + rc,
                                      *PRUN, N9, "NOTICE " + lint.NOTICES[n], hdr=False)), [], c)

    def test_f1_production_complete_requires_complete_run_block(self):
        L = lint.lint_report
        hdr = [*PROD_HDR, self.chron, "FIELD report.reason_codes=anchor_absent", self.n10]
        # no run block at all: refused (the pre-fix lint accepted this)
        self.assertIn("schema_violation", L(report(*hdr, hdr=False)))
        # run block missing each required key in turn: refused
        for drop in ("local_durable", "archive_L1", "replay"):
            part = [x for x in PRUN if f".{drop}=" not in x]
            codes = "anchor_absent" + (",replay_not_comparable" if drop != "replay" else "")
            rep = report(*PROD_HDR, self.chron, f"FIELD report.reason_codes={codes}", self.n10,
                         *([N9] if any("archive_L1=ok" in x for x in part) else []), *part, hdr=False)
            self.assertIn("schema_violation", L(rep), drop)
        # one complete run plus one incomplete run: refused
        two = [*PRUN, "FIELD run[sc1].replay=not_comparable"]
        self.assertIn("schema_violation", L(self.prod("anchor_absent", *two)))
        # complete run block: accepted
        self.assertEqual(L(self.prod("anchor_absent")), [])
        # synthetic channel and S4_INSUFFICIENT_DATA are unaffected
        self.assertEqual(L(report()), [])
        self.assertEqual(L(self.prod("bars_incomplete", status="S4_INSUFFICIENT_DATA")), [])

    def test_g2_cross_field_run_consistency(self):
        L = lint.lint_report
        rc = "anchor_absent,replay_not_comparable"

        def prod_with(run_lines):
            return report(*PROD_HDR, self.chron, f"FIELD report.reason_codes={rc}", self.n10, N9, N11_LINE,
                          "NOTICE " + lint.NOTICES["N8"], *run_lines, hdr=False)

        base = ["FIELD run[ref].local_durable=ok", "FIELD run[ref].archive_L1=ok", "FIELD run[ref].replay=not_comparable"]

        def ref(**over):
            d = {**REF_FIELDS, **over}
            return [f"FIELD run[ref].{k}={v}" for k, v in d.items()]

        # cost_kind: reference run must be reference_zero_cost; others assumed_cost_scenario
        self.assertIn("schema_violation", L(prod_with(base + ref(cost_kind="assumed_cost_scenario"))))
        scb = [x.replace("run[ref]", "run[sc1]") for x in base]
        sc = [f"FIELD run[sc1].{k}={v}" for k, v in SC_FIELDS.items()]
        self.assertEqual(L(prod_with(base + ref() + scb + sc)), [])
        bad = [x.replace("assumed_cost_scenario", "reference_zero_cost") for x in sc]
        self.assertIn("schema_violation", L(prod_with(base + ref() + scb + bad)))
        # label/threshold pairs on the reference run: 29 is refused in S4_COMPLETE, 30/99/100 accepted when matching
        for n, lab, ok in (("29", "below_30", False), ("30", "exploratory_volume_30_to_99", True),
                           ("99", "exploratory_volume_30_to_99", True), ("100", "volume_100_reached", True),
                           ("30", "below_30", False), ("99", "volume_100_reached", False),
                           ("100", "exploratory_volume_30_to_99", False), ("29", "exploratory_volume_30_to_99", False)):
            out = L(prod_with(base + ref(completed_trades=n, volume_label=lab)))
            self.assertEqual(out == [], ok, (n, lab, out))
        self.assertIn("schema_violation", L(prod_with(base + ref(completed_trades="abc"))))
        # a scenario run below 30 is a row-level matter: accepted with a matching label
        sc29 = [f"FIELD run[sc1].{k}={v}" for k, v in
                {**SC_FIELDS, "completed_trades": "29", "volume_label": "below_30"}.items()]
        self.assertEqual(L(prod_with(base + ref() + scb + sc29)), [])
        # synthetic channel: a mismatched label is still refused
        syn = report("FIELD run[ref].completed_trades=29", "FIELD run[ref].volume_label=exploratory_volume_30_to_99",
                     "FIELD run[ref].cost_kind=reference_zero_cost", N11_LINE)
        self.assertIn("schema_violation", L(syn))

    def test_f1abc_reference_run_required_fields_and_ids(self):
        L = lint.lint_report
        rc = "anchor_absent,replay_not_comparable"

        def prod_with(run_lines, extra=()):
            return report(*PROD_HDR, self.chron, f"FIELD report.reason_codes={rc}", self.n10, N9, N11_LINE,
                          "NOTICE " + lint.NOTICES["N8"], *run_lines, *extra, hdr=False)

        ref = [f"FIELD run[ref].{k}={v}" for k, v in REF_FIELDS.items()]
        base = ["FIELD run[ref].local_durable=ok", "FIELD run[ref].archive_L1=ok", "FIELD run[ref].replay=not_comparable"]
        self.assertEqual(L(prod_with(base + ref)), [])
        # F1a: a lone non-reference run (no run[ref]) is refused
        sc = [f"FIELD run[sc1].{k}={v}" for k, v in SC_FIELDS.items()]
        scb = [x.replace("run[ref]", "run[sc1]") for x in base]
        self.assertIn("schema_violation", L(prod_with(scb + sc)))
        # F1a: reference run plus a complete scenario run is accepted
        self.assertEqual(L(prod_with(base + ref + scb + sc)), [])
        # F1a: duplicate reference-run field lines are refused
        self.assertIn("schema_violation", L(prod_with(base + ref + ["FIELD run[ref].completed_trades=32"])))
        # F1b: each mandated per-run field missing in turn is refused (reference and scenario run)
        for k in REF_FIELDS:
            self.assertIn("schema_violation", L(prod_with(base + [x for x in ref if f".{k}=" not in x])), k)
            self.assertIn("schema_violation",
                          L(prod_with(base + ref + scb + [x for x in sc if f".{k}=" not in x])), k)
        # F1b: fee_evidence_ref only with evidence_backed (non-null iff)
        ev = [x for x in ref if ".fee_status=" not in x]
        self.assertIn("schema_violation", L(prod_with(base + ref + ["FIELD run[ref].fee_evidence_ref=DOC-1"])))
        self.assertEqual(L(prod_with(base + ev + ["FIELD run[ref].fee_status=evidence_backed",
                                                  "FIELD run[ref].fee_evidence_ref=DOC-1"])), [])
        self.assertIn("schema_violation", L(prod_with(base + ev + ["FIELD run[ref].fee_status=evidence_backed"])))
        # F1c: run ids must follow the closed format (ref | sc<1-3 digits>)
        for bad in ("gross", "REF", "sc", "sc1000", "r1", ""):
            badrun = [x.replace("run[ref]", f"run[{bad}]") for x in base + ref]
            self.assertIn("schema_violation", L(prod_with(base + ref + badrun)), bad)
        # synthetic and S4_INSUFFICIENT_DATA behaviour is unchanged (no run block required)
        self.assertEqual(L(report()), [])
        self.assertEqual(L(self.prod("bars_incomplete", status="S4_INSUFFICIENT_DATA")), [])

    def test_f3_insufficient_needs_an_insufficient_scope_code(self):
        L = lint.lint_report
        for only in ("replay_not_run", "volume_floor_scenario", "anchor_absent", "replay_not_run,volume_floor_scenario"):
            self.assertIn("schema_violation", L(self.prod(only, "FIELD run[ref].replay=not_run", status="S4_INSUFFICIENT_DATA")), only)
        self.assertEqual(L(self.prod("bars_incomplete,replay_not_run", "FIELD run[ref].replay=not_run",
                                     status="S4_INSUFFICIENT_DATA")), [])
        self.assertEqual(L(self.prod("bars_incomplete", status="S4_INSUFFICIENT_DATA")), [])
        # an INSUFFICIENT report still refuses a downgrade code its printed evidence does not support
        self.assertIn("schema_violation", L(self.prod("bars_incomplete,replay_not_run", status="S4_INSUFFICIENT_DATA")))

    def test_f5_exactly_one_reason_codes_line_in_every_branch(self):
        L = lint.lint_report
        dup = "FIELD report.reason_codes=anchor_absent"
        self.assertIn("schema_violation", L(self.prod("anchor_absent", dup)))                                  # COMPLETE
        self.assertIn("schema_violation", L(self.prod("bars_incomplete", "FIELD report.reason_codes=bars_incomplete",
                                                      status="S4_INSUFFICIENT_DATA")))                         # INSUFFICIENT
        self.assertIn("schema_violation", L(self.prod(None, status="S4_INSUFFICIENT_DATA")))                   # absent
        inv = ["FIELD report.schema_id=s4.report.v1", "FIELD report.channel=production", f"FIELD report.prereg_sha256={H}",
               "FIELD report.data_status=S4_INVALID", "FIELD report.reason_codes=schema_violation"]
        self.assertEqual(L(report(*inv, hdr=False)), [])
        self.assertIn("schema_violation", L(report(*inv, "FIELD report.reason_codes=replay_mismatch", hdr=False)))
        self.assertIn("schema_violation", L(report(*inv, inv[-1], hdr=False)))
        # synthetic COMPLETE with a (single) reason_codes line is still refused
        self.assertIn("schema_violation", L(report("FIELD report.reason_codes=anchor_absent")))


class RunIdentityTest(unittest.TestCase):
    def test_run_id_must_derive_from_body_sha256(self):
        def codes(rid):
            out = []
            lint._check_run_consistency({"run[ref].run_id": rid, "run[ref].body_sha256": H}, ["ref"],
                                        "S4_INSUFFICIENT_DATA", out.append)
            return out
        self.assertNotIn("provenance_contradiction", codes("run-" + H[:32]))
        self.assertIn("provenance_contradiction", codes("run-" + "b" * 32))
        self.assertIn("provenance_contradiction", codes(H))


if __name__ == "__main__":
    unittest.main()
