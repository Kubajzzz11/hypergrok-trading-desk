#!/usr/bin/env python3
"""Offline tests for scripts/stage4_replay.py. Hand-built synthetic data only; no engine/runstore/archive code, no
real replay, no data, network or trading. Implementation-logic tests, not evidence."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stage4_replay as rp  # noqa: E402
import stage4_schema as sch  # noqa: E402

BODY = {"b": [1, {"y": 2, "x": 3}], "a": "z"}
BSHA = rp.sha256_hex(rp.canonical_bytes(BODY))
RID = "run-" + BSHA[:32]
ENV = {"format_version": 3, "run_id": RID, "body_sha256": BSHA, "body": BODY}
H = "c" * 64


def rec(**kw):
    r = {"schema_id": "s4.replay.v1", "run_id": RID, "run_body_sha256": BSHA, "replayed_body_sha256": BSHA,
         "verifier_id": "v", "verifier_source_sha256": H, "runtime_id": "sha256:" + H,
         "replay_result": "equal_local", "first_diff_field": None, "network_used": False, "performed_at_ms": 1}
    r.update(kw)
    return r


class IdentityTest(unittest.TestCase):
    def test_derivation(self):
        self.assertEqual(sch.run_id_from_body_sha256(BSHA), RID)
        self.assertTrue(sch.run_identity_ok(RID, BSHA))
        self.assertFalse(sch.run_identity_ok("run-" + "0" * 32, BSHA))
        self.assertFalse(sch.run_identity_ok(BSHA, BSHA))
        self.assertFalse(sch.run_identity_ok(RID, BSHA.upper()))
        with self.assertRaises(ValueError):
            sch.run_id_from_body_sha256("abc")

    def test_run_id_type_in_inventory(self):
        spec = sch.REPORT_INVENTORY["run[id].run_id"]
        self.assertTrue(sch.check_value(spec, RID))
        self.assertFalse(sch.check_value(spec, BSHA))
        self.assertFalse(sch.check_value(spec, "run-" + "A" * 32))
        self.assertFalse(sch.check_value(spec, RID + "\n"))


class ReplayRecordTest(unittest.TestCase):
    def test_valid_equal(self):
        self.assertEqual(sch.validate_replay_record(rec()), [])

    def test_mismatch_rules(self):
        other = "d" * 64
        good = rec(replay_result="mismatch", replayed_body_sha256=other, first_diff_field="envelope.body.a")
        self.assertEqual(sch.validate_replay_record(good), [])
        self.assertTrue(sch.validate_replay_record({**good, "replayed_body_sha256": BSHA}))
        self.assertTrue(sch.validate_replay_record({**good, "first_diff_field": None}))
        self.assertTrue(sch.validate_replay_record({**good, "replayed_body_sha256": None}))

    def test_equal_requires_same_hash_and_no_diff(self):
        self.assertTrue(sch.validate_replay_record(rec(replayed_body_sha256="d" * 64)))
        self.assertTrue(sch.validate_replay_record(rec(replayed_body_sha256=None)))
        self.assertTrue(sch.validate_replay_record(rec(first_diff_field="x")))

    def test_null_hash_for_not_comparable_and_error(self):
        for res in ("not_comparable", "error"):
            self.assertEqual(sch.validate_replay_record(rec(replay_result=res, replayed_body_sha256=None)), [])
            self.assertTrue(sch.validate_replay_record(rec(replay_result=res)))

    def test_closed_world_and_types(self):
        self.assertTrue(sch.validate_replay_record(rec(schema_id="s4.replay.v2")))
        self.assertTrue(sch.validate_replay_record(rec(network_used=True)))
        self.assertTrue(sch.validate_replay_record(rec(runtime_id="py")))
        self.assertTrue(sch.validate_replay_record(rec(run_id=BSHA)))
        extra = dict(rec())
        extra["unknown"] = 1
        self.assertTrue(sch.validate_replay_record(extra))
        missing = dict(rec())
        del missing["schema_id"]
        self.assertTrue(sch.validate_replay_record(missing))

    def test_identity_disagreement_is_provenance_contradiction(self):
        self.assertIn("provenance_contradiction", sch.validate_replay_record(rec(run_id="run-" + "0" * 32)))


class RuntimeTest(unittest.TestCase):
    RT = {"python": "3.12.1", "decimal": {"prec": 50, "rounding": "ROUND_HALF_EVEN"}, "os": "Linux", "arch": "x86_64"}

    def test_runtime_id_format_and_determinism(self):
        a = rp.runtime_id(self.RT)
        self.assertRegex(a, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(a, rp.runtime_id(dict(reversed(list(self.RT.items())))))

    def test_any_difference_not_equal(self):
        for k, v in (("python", "3.12.2"), ("os", "Darwin"), ("arch", "arm64")):
            self.assertFalse(rp.runtime_equal(self.RT, {**self.RT, k: v}))
        self.assertFalse(rp.runtime_equal(self.RT, {**self.RT, "decimal": {"prec": 28, "rounding": "ROUND_HALF_EVEN"}}))
        self.assertFalse(rp.runtime_equal(self.RT, {**self.RT, "extra": 1}))
        self.assertTrue(rp.runtime_equal(self.RT, dict(self.RT)))


class CompareTest(unittest.TestCase):
    def test_equal(self):
        self.assertEqual(rp.compare_envelopes(ENV, {**ENV}), (True, None))

    def test_body_nested_path(self):
        other = {**ENV, "body": {"b": [1, {"y": 2, "x": 4}], "a": "z"}}
        self.assertEqual(rp.compare_envelopes(ENV, other), (False, "envelope.body.b[1].x"))

    def test_envelope_keys(self):
        self.assertEqual(rp.compare_envelopes(ENV, {**ENV, "format_version": 4}), (False, "envelope.format_version"))
        self.assertEqual(rp.compare_envelopes(ENV, {**ENV, "run_id": "run-" + "0" * 32}), (False, "envelope.run_id"))
        self.assertEqual(rp.compare_envelopes(ENV, {**ENV, "body_sha256": H}), (False, "envelope.body_sha256"))
        extra = {**ENV, "zzz": 1}
        self.assertEqual(rp.compare_envelopes(ENV, extra), (False, "envelope.zzz"))
        gone = {k: v for k, v in ENV.items() if k != "body"}
        self.assertEqual(rp.compare_envelopes(ENV, gone), (False, "envelope.body"))

    def test_no_masking_and_type_strictness(self):
        # 1 vs 1.0 vs True canonicalise differently, so none is masked
        for alt in (1.0, True):
            other = {**ENV, "body": {"b": [alt, {"y": 2, "x": 3}], "a": "z"}}
            self.assertFalse(rp.compare_envelopes(ENV, other)[0])

    def test_path_ascii_and_bounded(self):
        a = {"k" + "é" * 300: 1}
        b = {"k" + "é" * 300: 2}
        d = rp.first_diff_path(a, b)
        self.assertTrue(d.isascii())
        self.assertLessEqual(len(d), 200)
        ok, f = rp.compare_envelopes({"body": a}, {"body": b})
        self.assertFalse(ok)
        self.assertTrue(f.isascii() and len(f) <= 200)

    def test_sorted_key_order_first_diff(self):
        a = {"b": 1, "a": 1}
        b = {"b": 2, "a": 2}
        self.assertEqual(rp.first_diff_path(a, b), "a")

    def test_list_length_difference(self):
        self.assertEqual(rp.first_diff_path({"l": [1]}, {"l": [1, 2]}), "l[1]")

    def test_canonical_rejects_nan(self):
        with self.assertRaises(ValueError):
            rp.canonical_bytes({"x": float("nan")})


class StoredEnvelopeTest(unittest.TestCase):
    def test_ok_and_failures(self):
        self.assertTrue(rp.stored_envelope_ok(ENV))
        self.assertFalse(rp.stored_envelope_ok({**ENV, "body": {"a": 1}}))
        self.assertFalse(rp.stored_envelope_ok({**ENV, "run_id": "run-" + "0" * 32}))
        self.assertFalse(rp.stored_envelope_ok({**ENV, "extra": 1}))
        self.assertFalse(rp.stored_envelope_ok("x"))


class MappingTest(unittest.TestCase):
    def test_table(self):
        m = rp.map_outcome
        self.assertEqual(m(stored_ok=False), ("invalid", "local_durable_failed"))
        self.assertEqual(m(report_identity_agrees=False), ("invalid", "provenance_contradiction"))
        self.assertEqual(m(archive_l1_ok=False), ("invalid", "archive_L1_failed"))
        self.assertEqual(m(verifier_invoked=False), ("downgrade", "replay_not_run"))
        self.assertEqual(m(errored=True, verifier_registered=True), ("downgrade", "replay_error"))
        self.assertEqual(m(runtime_same=False, verifier_registered=True), ("downgrade", "replay_not_comparable"))
        self.assertEqual(m(bytes_equal=False, verifier_registered=True), ("invalid", "replay_mismatch"))
        self.assertEqual(m(bytes_equal=True, verifier_registered=False), ("downgrade", "verifier_not_in_registry"))
        self.assertEqual(m(bytes_equal=True, verifier_registered=True), ("none", None))

    def test_precedence_pairs(self):
        m = rp.map_outcome
        self.assertEqual(m(stored_ok=False, report_identity_agrees=False)[1], "local_durable_failed")
        self.assertEqual(m(report_identity_agrees=False, archive_l1_ok=False)[1], "provenance_contradiction")
        self.assertEqual(m(archive_l1_ok=False, verifier_invoked=False)[1], "archive_L1_failed")
        self.assertEqual(m(runtime_same=False, bytes_equal=False, verifier_registered=True)[1],
                         "replay_not_comparable")
        # registry gate precedes runtime/bytes outcomes; after replay_not_run
        nr = ("downgrade", "verifier_not_in_registry")
        self.assertEqual(m(verifier_registered=False, bytes_equal=False), nr)
        self.assertEqual(m(verifier_registered=False, runtime_same=False), nr)
        self.assertEqual(m(verifier_registered=False, errored=True), nr)
        self.assertEqual(m(verifier_registered=False, bytes_equal=True), nr)
        self.assertEqual(m(verifier_invoked=False, verifier_registered=False)[1], "replay_not_run")
        self.assertEqual(m(archive_l1_ok=False, verifier_registered=False)[1], "archive_L1_failed")

    def test_codes_exist_in_closed_inventory(self):
        allcodes = set(sch.all_codes())
        for kw in ({"stored_ok": False}, {"report_identity_agrees": False}, {"archive_l1_ok": False},
                   {"verifier_invoked": False}, {"errored": True}, {"runtime_same": False}, {}, {"bytes_equal": True}):
            code = rp.map_outcome(**kw)[1]
            self.assertIn(code, allcodes)

    def test_d39_registry_empty_so_never_higher_evidence(self):
        self.assertEqual(len(sch.R0_REGISTRY), 0)
        kind, code = rp.map_outcome(bytes_equal=True, verifier_registered=H in sch.R0_REGISTRY)
        self.assertEqual((kind, code), ("downgrade", "verifier_not_in_registry"))


class IsolationTest(unittest.TestCase):
    def test_no_forbidden_imports(self):
        import ast
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "stage4_replay.py")).read()
        names = set()
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Import):
                names |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                names.add((n.module or "").split(".")[0])
        self.assertEqual(names, {"hashlib", "json", "stage4_schema"})


if __name__ == "__main__":
    unittest.main()
