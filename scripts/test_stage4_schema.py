#!/usr/bin/env python3
"""Offline tests for scripts/stage4_schema.py. Hand-built synthetic declared facts only; no engine code, data,
network, replay or trading. Descriptive-only design: no inference, no performance, no readiness claim."""
import copy
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stage4_schema as sch  # noqa: E402

H = "b" * 64
NR = "NO RESULT / INSUFFICIENT DATA"


def run(role="reference", **kw):
    r = {"role": role, "local_durable": "ok", "archive_L1": "ok", "replay": "equal_local",
         "replay_network_used": False, "verifier_source_sha256": H, "engine_verdict": "EXPLORATORY",
         "reason_kind": "R2", "completed_trades": 31}
    r.update(kw)
    return r


REG = frozenset((H,))


def facts(**kw):
    f = {"channel": "production", "runs": [run()], "chronology_status": "recorded_before_first_scored_bar_unverified",
         "data_origin_claim": "forward", "funding_requested": False}
    f.update(kw)
    return f


def cls(f, registry=REG):
    return sch.classify(f, registry)


def prereg():
    ref = {"cost_case_id": "ref", "cost_kind": "reference_zero_cost", "fee_bps": "0", "slippage_bps": "0",
           "fee_status": "declared_zero_reference", "fee_evidence_ref": None,
           "slippage_status": "declared_zero_reference", "funding_cash_flow": "not_modelled",
           "claim_scope": "assumption_conditional_arithmetic"}
    return {"schema_id": "s4.prereg.v1", "accounting_mode": "continuous_account.v1", "strategy_sha256": H,
            "engine_source_sha256": H, "engine_version": "v", "runtime_id": "py", "venue": "v", "network": "mainnet",
            "coin": "ETH", "sizing_mode": "fixed_fraction_equity", "dex": None, "interval_ms": 3600000,
            "initial_equity": "10000", "span_start_ms": 1800000000000, "span_end_ms": 1800000000000 + 3600000 * 10,
            "slices": [{"slice_id": "sl1", "start_ms": 1800000000000, "end_ms": 1800000000000 + 3600000 * 4},
                       {"slice_id": "sl2", "start_ms": 1800000000000 + 3600000 * 4, "end_ms": 1800000000000 + 3600000 * 10}],
            "funding_requested": False, "max_hold_bars": None, "n_slice_min": None, "cost_cases": [ref],
            "candidates": [H],
            "spent_intervals": [{"label": "stage3_window", "start_ms": 1782385200000, "end_ms": 1797937200000}],
            "trial_table": [{"strategy_sha256": H, "params_ref": "p", "coin": "ETH", "interval_ms": 3600000,
                             "data_scope": "stage3_window", "note": None}],
            "data_origin_claim": "forward", "declared_at_ms": 1, "known_negative": True,
            "layer2_metric_set": "s4.metrics.v1"}


class Inventory(unittest.TestCase):
    def test_every_code_in_exactly_one_scope(self):
        self.assertTrue(sch.assert_code_inventory_closed())
        for c in sch.all_codes():
            self.assertIsNotNone(sch.scope_of(c))
        self.assertIsNone(sch.scope_of("made_up_code"))

    def test_contingent_codes_are_not_reachable_scopes(self):
        for c in ("anchor_invalid", "anchor_inconsistent", "open_at_segment_end", "volume_floor_segment",
                  "anchor_expired", "anchor_error"):
            self.assertTrue(sch.scope_of(c).endswith("CONTINGENT"), c)

    def test_unavailable_markers_closed(self):
        self.assertTrue(sch.unavailable_marker_ok("unavailable(no_losing_trades)", sch.UNAVAILABLE_FIELD_CODES))
        self.assertFalse(sch.unavailable_marker_ok("unavailable(other)", sch.UNAVAILABLE_FIELD_CODES))
        self.assertFalse(sch.unavailable_marker_ok("unavailable(replay_gate_unmet)", sch.UNAVAILABLE_FIELD_CODES))
        self.assertTrue(sch.unavailable_marker_ok("unavailable(replay_gate_unmet)", sch.UNAVAILABLE_RUN_CODES))
        self.assertIn("retrospective_layer2_disabled", sch.UNAVAILABLE_RUN_CODES)

    def test_k12_inventory_self_audit(self):
        self.assertEqual(sch.inventory_self_audit(), [])

    def test_key_rules(self):
        kp = sch.key_problem
        self.assertIsNone(kp("run[ref].l2.open_position_unrealised_usd"))
        self.assertEqual(kp("net"), "forbidden_field")
        self.assertEqual(kp("net_status"), "forbidden_field")
        self.assertEqual(kp("networth"), "schema_violation")
        self.assertEqual(kp("Network"), "schema_violation")
        self.assertEqual(kp("l2.realised_usd"), "forbidden_field")
        self.assertEqual(kp("l2.profit_factor"), "forbidden_field")
        self.assertEqual(kp("anchor.verified_at_ms"), "forbidden_field")
        self.assertEqual(kp("run[gross].fee_bps"), "schema_violation")
        self.assertEqual(kp("run[sc1000].fee_bps"), "schema_violation")
        self.assertIsNone(kp("run[sc12].fee_bps"))
        self.assertEqual(kp("ci_low"), "forbidden_field")
        self.assertEqual(kp("p_value"), "forbidden_field")
        self.assertEqual(kp("report.network_used"), "schema_violation")
        self.assertEqual(kp("diag.entries_suppressed_boundary"), "schema_violation")
        self.assertEqual(kp("report.trade_readiness", "NOT_ASSESSED", True), None)
        self.assertEqual(kp("report.trade_readiness", "READY", True), "schema_violation")

    def test_decimal_and_marker_types(self):
        v = sch.check_value
        self.assertTrue(v(sch.FRAC, "0.5"))
        for bad in ("1E-7", "-0", "None", "", 1, None, True, "0x1"):
            self.assertFalse(v(sch.FRAC, bad), bad)
        self.assertTrue(v(("const", False), False))
        self.assertFalse(v(("const", False), 0))
        self.assertFalse(v(sch.INT, True))


class Objects(unittest.TestCase):
    def test_prereg_valid(self):
        self.assertEqual(sch.validate_prereg(prereg()), ([], []))

    def test_prereg_closed_world(self):
        p = prereg()
        p["bootstrap_seed"] = 1
        self.assertIn("forbidden_field", sch.validate_prereg(p)[0])
        p = prereg()
        p["unknown_key"] = 1
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])
        p = prereg()
        del p["coin"]
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_prereg_flat_segments_refused_with_exact_wording(self):
        p = prereg()
        p["accounting_mode"] = "flat_segments.v1"
        codes, ref = sch.validate_prereg(p)
        self.assertEqual(codes, [])
        self.assertEqual(len(ref), 1)
        self.assertTrue(ref[0].endswith("no forced close and no boundary entry suppression"))
        self.assertNotIn(ref[0], sch.all_codes())
        p = prereg()
        p["max_hold_bars"] = 5
        self.assertTrue(sch.validate_prereg(p)[1])

    def test_prereg_cost_cases(self):
        p = prereg()
        p["cost_cases"][0]["fee_bps"] = "1"
        self.assertEqual(sch.validate_prereg(p)[0], ["cost_kind_misuse"])
        p = prereg()
        sc = copy.deepcopy(p["cost_cases"][0])
        sc.update(cost_case_id="sc1", cost_kind="assumed_cost_scenario", fee_status="unverified_assumed",
                  slippage_status="assumed")
        p["cost_cases"].append(sc)                                    # both bps zero in a scenario
        self.assertIn("cost_kind_misuse", sch.validate_prereg(p)[0])
        sc.update(fee_bps="4.5", slippage_bps="10")
        self.assertEqual(sch.validate_prereg(p)[0], [])
        sc["fee_status"] = "evidence_backed"                          # evidence ref must be non-null
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])
        sc["fee_evidence_ref"] = "DOC-1"
        self.assertEqual(sch.validate_prereg(p)[0], [])
        sc["fee_status"] = "unverified_assumed"                       # ref must be null
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])
        sc["fee_evidence_ref"] = None
        del sc["fee_bps"]                                             # no default is ever applied
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])
        p = prereg()
        p["cost_cases"][0]["funding_cash_flow"] = "modelled"
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_exact_decimal_no_float_underflow(self):
        tiny = "0." + "0" * 400 + "1"                                  # float(tiny) == 0.0; the exact value is > 0
        p = prereg()
        p["cost_cases"][0]["fee_bps"] = tiny                          # a non-zero fee is not a zero reference
        self.assertEqual(sch.validate_prereg(p)[0], ["cost_kind_misuse"])
        p = prereg()
        sc = copy.deepcopy(p["cost_cases"][0])
        sc.update(cost_case_id="sc1", cost_kind="assumed_cost_scenario", fee_status="unverified_assumed",
                  slippage_status="assumed", fee_bps=tiny, slippage_bps="0")
        p["cost_cases"].append(sc)                                    # non-zero scenario bps must be accepted
        self.assertEqual(sch.validate_prereg(p)[0], [])
        sc.update(fee_bps="0.000", slippage_bps="0.0")                # exact zeros are still zero
        self.assertIn("cost_kind_misuse", sch.validate_prereg(p)[0])
        p = prereg()
        p["initial_equity"] = tiny                                    # positive, so valid
        self.assertEqual(sch.validate_prereg(p)[0], [])
        p["initial_equity"] = "0.000"
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_malformed_cost_case_ids_rejected_without_exceptions(self):
        for bad in (["x"], {"a": 1}, 5, None):
            p = prereg()
            p["cost_cases"][0]["cost_case_id"] = bad
            self.assertIn("schema_violation", sch.validate_prereg(p)[0])
        p = prereg()
        p["cost_cases"].append("not-a-dict")
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_malformed_spent_intervals_are_coded_not_raised(self):
        base = lambda: prereg()["spent_intervals"][0]  # noqa: E731
        bads = [dict(base(), start_ms="a"), dict(base(), end_ms=1.5), dict(base(), start_ms=True),
                dict(base(), label=["x"]), dict(base(), start_ms=10, end_ms=5), {"label": "x"}, "x"]
        for b in bads:
            p = prereg()
            p["spent_intervals"].append(b)
            self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_prereg_slices_must_partition(self):
        for mutate in (lambda s: s[1].update(start_ms=s[1]["start_ms"] + 3600000),
                       lambda s: s[1].update(start_ms=s[1]["start_ms"] - 3600000),
                       lambda s: s.pop()):
            p = prereg()
            mutate(p["slices"])
            self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_prereg_spent_overlap_and_register(self):
        p = prereg()
        p["span_start_ms"], p["span_end_ms"] = 1790000000000, 1790000000000 + 3600000 * 10
        p["slices"] = [{"slice_id": "sl1", "start_ms": p["span_start_ms"], "end_ms": p["span_end_ms"]}]
        self.assertIn("spent_overlap", sch.validate_prereg(p)[0])
        p = prereg()
        p["spent_intervals"] = []
        self.assertIn("schema_violation", sch.validate_prereg(p)[0])

    def test_replay_record(self):
        r = {"schema_id": "s4.replay.v1", "run_id": "run-" + H[:32], "run_body_sha256": H, "replayed_body_sha256": H,
             "verifier_id": "v", "verifier_source_sha256": H, "runtime_id": "sha256:" + H,
             "replay_result": "equal_local", "first_diff_field": None, "network_used": False, "performed_at_ms": 1}
        self.assertEqual(sch.validate_replay_record(r), [])
        self.assertTrue(sch.validate_replay_record({**r, "network_used": True}))
        self.assertTrue(sch.validate_replay_record({**r, "replay_result": "mismatch"}))
        self.assertEqual(sch.validate_replay_record({**r, "replay_result": "mismatch", "first_diff_field": "x",
                                                     "replayed_body_sha256": "d" * 64}), [])
        self.assertTrue(sch.validate_replay_record({**r, "replay_result": "not_run"}))

    def test_synth_wrapper_and_validator_context(self):
        w = {"schema_id": "s4.synth_harness.v1", "declared_synthetic": True, "fixture_id": "syn1",
             "fixture_generator_sha256": H, "bundle_manifest_sha256": H}
        self.assertEqual(sch.validate_synth_harness(w), [])
        self.assertTrue(sch.validate_synth_harness({**w, "declared_synthetic": False}))
        self.assertTrue(sch.validate_synth_harness({**w, "fixture_id": "x1"}))
        c = {"known_real_bundle_sha256": [], "known_real_bundle_source": "committed manifests"}
        self.assertEqual(sch.validate_validator_context(c), [])
        self.assertTrue(sch.validate_validator_context({**c, "known_real_bundle_sha256": [H, H]}))
        self.assertTrue(sch.validate_validator_context({"known_real_bundle_source": "x"}))

    def test_origin_field_distinction(self):
        f = sch.classify_origin_field
        for raw in (None, ""):
            self.assertEqual(f(raw), "provenance_missing")
        self.assertEqual(f("ftp://x"), "schema_violation")
        self.assertEqual(f("https://api.hyperliquid.xyz/"), "schema_violation")
        self.assertEqual(f(7), "schema_violation")
        self.assertIsNone(f("https://api.hyperliquid.xyz"))
        self.assertIsNone(f("http://127.0.0.1:8080"))


class StateMachine(unittest.TestCase):
    def test_production_forward_unverified_record(self):
        out = cls(facts())
        self.assertEqual((out["data_status"], out["evidence_class"], out["layer2_status"]),
                         ("S4_COMPLETE", "stage4_record_unanchored", "emitted"))
        self.assertIn("anchor_absent", out["downgrades"])

    def test_anchor_pending_is_downgrade_not_invalid(self):
        out = cls(facts(anchor={"verification_result": "pending"}))
        self.assertEqual(out["evidence_class"], "stage4_record_unanchored")
        self.assertIn("anchor_verifier_unavailable", out["downgrades"])

    def test_anchors_disabled(self):
        for res in ("valid", "invalid", "expired", "inconsistent", "error"):
            self.assertEqual(cls(facts(anchor={"verification_result": res}))["reason_codes"], ["anchor_disabled"], res)
        out = cls(facts(chronology_status="anchored_before_first_scored_bar"))
        self.assertEqual(out["reason_codes"], ["evidence_claim_without_gates"])
        self.assertEqual(cls(facts(evidence_class_claim="stage4_record_anchored"))["reason_codes"],
                         ["evidence_claim_without_gates"])
        self.assertEqual(cls(facts(evidence_class_claim="stage4_record_unanchored"))["data_status"], "S4_COMPLETE")
        self.assertFalse(sch.ANCHOR_ENABLED)
        self.assertEqual(sch.R0_REGISTRY, frozenset())

    def test_empty_registry_means_no_record_reachable(self):
        out = cls(facts(), registry=sch.R0_REGISTRY)
        self.assertEqual((out["evidence_class"], out["layer2_status"], out["layer2_unavailable_code"]),
                         ("exploratory_unreplayed", "unavailable", "replay_gate_unmet"))
        self.assertIn("verifier_not_in_registry", out["downgrades"])

    def test_d43_rejected_is_insufficient_with_code(self):                      # P1
        out = cls(facts(runs=[run(engine_verdict="REJECTED", reason_kind="DIAG", completed_trades=0,
                                  identity_hash_none=False)]))
        self.assertEqual(out["data_status"], "S4_INSUFFICIENT_DATA")
        self.assertEqual(out["reason_codes"], ["engine_no_exploratory_result"])
        self.assertEqual(out["evidence_class"], "diagnostic_only")
        self.assertEqual(out["layer2_status"], "unavailable")

    def test_d43_rejected_plus_r4_lists_both(self):
        out = cls(facts(runs=[run(engine_verdict="REJECTED", reason_kind="DIAG", r4_present=True,
                                  identity_hash_none=True)]))
        self.assertEqual(out["reason_codes"], ["engine_identity_unrecorded", "engine_no_exploratory_result"])
        self.assertEqual(out["data_status"], "S4_INSUFFICIENT_DATA")

    def test_invalid_first_beats_d43(self):                                      # P2
        for key, code in (("prereg_hash_ok", "prereg_hash_mismatch"), ("config_matches", "config_differs_from_prereg")):
            out = cls(facts(runs=[run(engine_verdict="REJECTED", reason_kind="DIAG")], **{key: False}))
            self.assertEqual(out["data_status"], "S4_INVALID")
            self.assertEqual(out["reason_codes"][0], code)
            self.assertNotIn("engine_no_exploratory_result", out["reason_codes"])

    def test_volume_floor_reference_and_scenario_row(self):
        out = cls(facts(runs=[run(engine_verdict=NR, reason_kind="R1", completed_trades=29)]))
        self.assertEqual((out["data_status"], out["reason_codes"]), ("S4_INSUFFICIENT_DATA", ["volume_floor_reference"]))
        out = cls(facts(runs=[run(), run("scenario", engine_verdict=NR, reason_kind="R1", completed_trades=29)]))
        self.assertEqual(out["data_status"], "S4_COMPLETE")
        self.assertEqual(out["run_layer2"], {1: ("unavailable", "volume_floor_scenario")})
        self.assertEqual(out["evidence_class"], "stage4_record_unanchored")
        out = cls(facts(runs=[run(), run("scenario", engine_verdict="REJECTED", reason_kind="DIAG")]))
        self.assertEqual(out["data_status"], "S4_INSUFFICIENT_DATA")

    def test_volume_labels_do_not_change_status(self):
        for n, lab in ((30, "exploratory_volume_30_to_99"), (99, "exploratory_volume_30_to_99"),
                       (100, "volume_100_reached"), (29, "below_30")):
            self.assertEqual(sch._volume_label(n), lab)
            if n >= 30:
                self.assertEqual(cls(facts(runs=[run(completed_trades=n)]))["evidence_class"], "stage4_record_unanchored")

    def test_d42_r_a_retrospective(self):
        retro = dict(data_origin_claim="retrospective_exploratory")
        out = cls(facts(runs=[run(replay="not_run", replay_network_used=None, verifier_source_sha256=None)], **retro))   # D42-a
        self.assertEqual((out["evidence_class"], out["layer2_unavailable_code"], out["data_origin"]),
                         ("exploratory_unreplayed", "replay_gate_unmet", "retrospective_exploratory"))
        out = cls(facts(**retro))                                                                                      # D42-b
        self.assertEqual((out["data_status"], out["evidence_class"], out["layer2_status"],
                          out["layer2_unavailable_code"]),
                         ("S4_COMPLETE", "exploratory_retrospective", "unavailable", "retrospective_layer2_disabled"))
        out = cls(facts(runs=[run(engine_verdict=NR, reason_kind="R1", completed_trades=29)], **retro))                # D42-c
        self.assertEqual((out["data_status"], out["evidence_class"]), ("S4_INSUFFICIENT_DATA", "diagnostic_only"))
        self.assertEqual(cls(facts(evidence_class_claim="stage4_record_unanchored", **retro))["reason_codes"],
                         ["evidence_claim_without_gates"])                                                              # D42-d
        for chron, code in (("not_recorded", "chronology_not_recorded"),
                            ("recorded_after_first_scored_bar", "chronology_recorded_after_data")):
            out = cls(facts(chronology_status=chron))
            self.assertEqual(out["evidence_class"], "exploratory_retrospective")
            self.assertIn(code, out["downgrades"])
            self.assertIn("retrospective_layer2_disabled", out["downgrades"])

    def test_replay_gate_combinations(self):
        def ev(**kw):
            return cls(facts(runs=[run(**kw)]))
        for kw in ({"replay": "not_run"}, {"replay": "not_comparable"}, {"replay": "error"},
                   {"local_durable": "not_attempted"}, {"archive_L1": "not_attempted"},
                   {"verifier_source_sha256": "c" * 64}):
            out = ev(**kw)
            self.assertEqual(out["evidence_class"], "exploratory_unreplayed", kw)
            self.assertEqual(out["layer2_status"], "unavailable")
        self.assertEqual(ev(replay="mismatch")["reason_codes"], ["replay_mismatch"])
        self.assertEqual(ev(local_durable="failed")["reason_codes"], ["local_durable_failed"])
        self.assertEqual(ev(archive_L1="failed")["reason_codes"], ["archive_L1_failed"])
        self.assertEqual(ev(replay_network_used=True)["evidence_class"], "exploratory_unreplayed")
        two = cls(facts(runs=[run(), run("scenario", replay="not_run")]))
        self.assertEqual(two["evidence_class"], "exploratory_unreplayed")
        mixed = cls(facts(runs=[run(), run("scenario", verifier_source_sha256="c" * 64)]), registry=REG | {"c" * 64})
        self.assertEqual(mixed["reason_codes"], ["provenance_contradiction"])
        self.assertEqual(ev(), cls(facts()))

    def test_claims_never_trusted(self):
        out = cls(facts(runs=[run(replay="not_run")], evidence_class_claim="stage4_record_unanchored"))
        self.assertEqual(out["reason_codes"], ["evidence_claim_without_gates"])
        self.assertEqual(cls(facts(claims_anchored=True))["reason_codes"], ["evidence_claim_without_gates"])

    def test_pairwise_conflicts_invalid_wins(self):
        bad_replay = [run(replay="mismatch", completed_trades=29, engine_verdict=NR, reason_kind="R1")]
        cases = {
            "replay_mismatch": facts(runs=bad_replay),
            "prereg_missing": facts(prereg_present=False),
            "archive_L1_failed": facts(runs=[run(archive_L1="failed")], anchor={"verification_result": "pending"}),
            "local_durable_failed": facts(runs=[run(local_durable="failed", completed_trades=100)]),
            "provenance_contradiction": facts(provenance_contradiction=True),
            "spent_overlap": facts(spent_overlap=True),
            "engine_diag_misplaced": facts(engine_diag_misplaced=True),
            "schema_violation": facts(structural_codes=["schema_violation"]),
            "forbidden_word": facts(structural_codes=["forbidden_word"]),
        }
        for code, f in cases.items():
            f["bars_incomplete"] = True               # a lower-priority insufficiency must not mask it
            out = cls(f)
            self.assertEqual(out["data_status"], "S4_INVALID", code)
            self.assertEqual(out["reason_codes"][0], code, code)
        out = cls(facts(bars_incomplete=True, anchor={"verification_result": "valid"}))   # C10 (D38 amended)
        self.assertEqual(out["reason_codes"], ["anchor_disabled"])
        out = cls(facts(provenance_missing=True))
        self.assertEqual((out["data_status"], out["reason_codes"]), ("S4_INSUFFICIENT_DATA", ["provenance_missing"]))
        self.assertEqual(cls(facts(notices_missing=True, runs=[run(replay="mismatch")]))["reason_codes"][0],
                         "replay_mismatch")
        self.assertEqual(cls(facts(notices_missing=True))["reason_codes"], ["schema_violation"])

    def test_funding_semantics(self):
        out = cls(facts(funding_requested=True, funding_observations="incomplete"))
        self.assertEqual((out["data_status"], out["reason_codes"]), ("S4_INSUFFICIENT_DATA", ["funding_incomplete"]))
        out = cls(facts(funding_requested=False, funding_observations="not_requested"))
        self.assertEqual(out["data_status"], "S4_COMPLETE")

    def test_synthetic_channel_isolated(self):
        base = dict(channel="synthetic_test", wrapper_present=True, n12_present=True, chronology_status=None,
                    runs=[run(replay="not_run")])
        out = cls(facts(**base))
        self.assertEqual((out["data_status"], out["test_class"], out["evidence_class"], out["data_origin"]),
                         ("S4_COMPLETE", "synthetic_test", None, "synthetic_fixture"))
        for bad in (dict(wrapper_present=False), dict(real_origin_fields_present=True),
                    dict(evidence_class_claim="diagnostic_only"), dict(n12_present=False),
                    dict(wrapper_hash_in_known_real=True),
                    dict(chronology_status="recorded_before_first_scored_bar_unverified")):
            self.assertEqual(cls(facts(**{**base, **bad}))["reason_codes"], ["channel_mismatch"], bad)
        self.assertEqual(cls(facts(structural_codes=["schema_violation"], **base))["reason_codes"][0], "schema_violation")
        for bad in (dict(wrapper_present=True), dict(test_class_present=True), dict(n12_present=True)):
            self.assertEqual(cls(facts(**bad))["reason_codes"], ["channel_mismatch"], bad)
        self.assertEqual(cls(facts(channel="other"))["reason_codes"], ["channel_mismatch"])
        self.assertEqual(cls(facts(**{**base, "runs": [run(engine_verdict="REJECTED", reason_kind="DIAG")]}))["data_status"],
                         "S4_INSUFFICIENT_DATA")

    def test_invalid_form_has_no_class_or_layer(self):
        out = cls(facts(prereg_present=False))
        self.assertIsNone(out["evidence_class"])
        self.assertIsNone(out["layer2_status"])


class FailClosedEngineResults(unittest.TestCase):
    """Synthetic regression tests: no non-EXPLORATORY engine result may fall through to S4_COMPLETE."""

    def test_no_result_with_unknown_or_missing_reason_kind_is_refused(self):
        for kind in (None, "R3", "R4", "weird"):
            out = cls(facts(runs=[run(engine_verdict=NR, reason_kind=kind, completed_trades=0)]))
            self.assertEqual(out["data_status"], "S4_INVALID", kind)
            self.assertEqual(out["reason_codes"], ["schema_violation"], kind)

    def test_unknown_verdict_is_refused(self):
        for v in (None, "PASS", "exploratory"):
            out = cls(facts(runs=[run(engine_verdict=v)]))
            self.assertEqual(out["reason_codes"], ["schema_violation"], v)

    def test_known_no_result_shapes_still_map_deterministically(self):
        out = cls(facts(runs=[run(engine_verdict=NR, reason_kind="DIAG", completed_trades=0)]))
        self.assertEqual(out["reason_codes"], ["engine_no_exploratory_result"])
        out = cls(facts(runs=[run(engine_verdict=NR, reason_kind="R2", r4_present=True, identity_hash_none=True)]))
        self.assertEqual(out["data_status"], "S4_INSUFFICIENT_DATA")
        self.assertEqual(out["reason_codes"], ["engine_identity_unrecorded"])

    def test_exploratory_with_r4_or_odd_kind_is_refused(self):
        out = cls(facts(runs=[run(r4_present=True, identity_hash_none=True)]))
        self.assertIn("schema_violation", out["reason_codes"])
        out = cls(facts(runs=[run(reason_kind="DIAG")]))
        self.assertEqual(out["reason_codes"], ["schema_violation"])

    def test_identity_hash_none_iff_r4(self):
        self.assertEqual(cls(facts(runs=[run(r4_present=True, engine_verdict=NR, reason_kind="R2")]))["reason_codes"],
                         ["schema_violation"])
        self.assertEqual(cls(facts(runs=[run(identity_hash_none=True)]))["reason_codes"], ["schema_violation"])

    def test_end_anchored_patterns_use_full_string_matching(self):
        good = "a" * 64
        self.assertTrue(sch.check_value(sch.HEX, good))
        self.assertFalse(sch.check_value(sch.HEX, good + "\n"))
        self.assertFalse(sch.check_value(sch.FRAC, "1.5\n"))
        self.assertFalse(sch.check_value(("hex40",), "b" * 40 + "\n"))



class CompleteReasonCodesClassifier(unittest.TestCase):
    """COMPLETE reports list exactly the applied downgrade codes (production) or none (synthetic)."""

    def test_complete_reason_codes(self):
        out = cls(facts())
        self.assertEqual(out["data_status"], "S4_COMPLETE")
        self.assertEqual(out["reason_codes"], out["downgrades"])
        self.assertIn(out["reason_codes"][0], ("anchor_absent", "anchor_pending"))
        self.assertTrue(set(out["reason_codes"]) <= set(sch.CODE_SCOPES["DOWNGRADE"]))
        self.assertEqual(cls(facts(anchor={"verification_result": "pending"}))["reason_codes"],
                         ["anchor_pending", "anchor_verifier_unavailable"])
        # insufficient status lists only insufficiency codes
        out = cls(facts(bars_incomplete=True))
        self.assertEqual((out["data_status"], out["reason_codes"]), ("S4_INSUFFICIENT_DATA", ["bars_incomplete"]))


if __name__ == "__main__":
    unittest.main()
