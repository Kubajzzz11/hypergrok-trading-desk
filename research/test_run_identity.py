"""Issue #36 step B: candidate identity binds every input; equivalent Decimal spellings hash identically."""
import os
import sys
import unittest
from decimal import Decimal as D
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research import paper_sim as ps, evaluate as ev, momentum_trend as mt  # noqa: E402
from research.test_momentum_trend import DATES, path, bars_from  # noqa: E402

PATHS = {"A": path("0.003", "0.005", n=300), "B": path("0.002", "0.005", n=300), "C": path("-0.001", "0.005", n=300)}
D300 = DATES[:300]
COSTS = ps.Costs(fee_bps=5, spread_bps=4, slippage_bps=3)


def cand(paths=None, dates=D300, universe=("A", "B", "C"), cash=100000, costs=COSTS, start=None, end=None, extra=None):
    return mt.run_candidate(bars_from(paths or PATHS, dates, extra=extra), list(universe), cash, costs, start, end)


class CanonicalDecimalTests(unittest.TestCase):
    def test_equivalent_spellings_share_one_representation(self):
        for a, b in ((D("1.0"), D("1")), (D("100"), D("1E+2")), (D("0.50"), D("0.5")), (D("0.0"), D("-0")),
                     (D("12.340"), D("12.34"))):
            self.assertEqual(ps.canonical_decimal(a), ps.canonical_decimal(b), (a, b))
        self.assertEqual(ps.canonical_decimal(D("100")), "100")
        self.assertEqual(ps.canonical_decimal(D("0.50")), "0.5")
        self.assertNotEqual(ps.canonical_decimal(D("1")), ps.canonical_decimal(D("10")))

    def test_no_precision_loss_beyond_context(self):
        x = D("1." + "0123456789" * 6)           # 61 significant digits, more than any context precision
        self.assertEqual(ps.canonical_decimal(x), "1." + "0123456789" * 6)

    def test_log_hash_is_spelling_independent_and_type_strict(self):
        self.assertEqual(ps.log_hash([D("1.0"), {"x": D("2.50")}]), ps.log_hash([D("1"), {"x": D("2.5")}]))
        self.assertNotEqual(ps.log_hash([D("1")]), ps.log_hash([D("2")]))
        self.assertNotEqual(ps.log_hash(["1"]), ps.log_hash([D("1")]))   # a string is not a Decimal
        with self.assertRaises(TypeError):
            ps.log_hash([1.5])                                           # floats are not canonical


class BarsDigestTests(unittest.TestCase):
    def setUp(self):
        self.bars = bars_from(PATHS, D300)

    def test_spelling_and_order_independent(self):
        rev = {s: dict(reversed(list(self.bars[s].items()))) for s in reversed(sorted(self.bars))}
        self.assertEqual(ps.bars_digest(self.bars), ps.bars_digest(rev))
        a = ps.make_bars({"A": {"d1": ("100.0", "101.50", "0.0", "1.0")}})
        b = ps.make_bars({"A": {"d1": (100, "101.5", 0, 1)}})
        self.assertEqual(ps.bars_digest(a), ps.bars_digest(b))

    def test_every_field_symbol_and_date_matters(self):
        base = ps.bars_digest(self.bars)
        seen = {base}
        for field in ("open", "close", "dividend", "split"):
            b = {s: dict(v) for s, v in self.bars.items()}
            old = b["A"][D300[10]]
            vals = {k: getattr(old, k) for k in ("open", "close", "dividend", "split")}
            vals[field] += D("0.01") if field != "split" else D(1)
            b["A"][D300[10]] = ps.Bar(**vals)
            seen.add(ps.bars_digest(b))
        b = {s: dict(v) for s, v in self.bars.items()}
        del b["B"][D300[5]]
        seen.add(ps.bars_digest(b))
        seen.add(ps.bars_digest({k: v for k, v in self.bars.items() if k != "C"}))
        b = {s: dict(v) for s, v in self.bars.items()}
        b["A"]["2099-01-01"] = b["A"][D300[0]]
        seen.add(ps.bars_digest(b))
        self.assertEqual(len(seen), 8)                                   # base + 7 distinct mutations


class CandidateIdentityTests(unittest.TestCase):
    def test_identity_contents_and_hash(self):
        out = cand(start=D300[10], end=D300[-5])
        ident = out["identity"]
        self.assertEqual(out["candidate_sha256"], ps.log_hash(ident))
        self.assertEqual(ident["universe"], ["A", "B", "C"])
        self.assertEqual(ident["strategy"]["version"], "momentum_trend_v1.1")
        self.assertEqual(ident["strategy"]["id"], "momentum_trend_v1")
        self.assertEqual(ident["sim_schema_version"], ps.SIM_SCHEMA_VERSION)
        self.assertEqual(ident["eval_schema_version"], ev.EVAL_SCHEMA_VERSION)
        self.assertEqual(ident["range"]["requested"], {"start": D300[10], "end": D300[-5]})
        self.assertEqual(ident["range"]["effective"], {"first": D300[10], "last": D300[-5], "sessions": 295 - 10 + 1})
        self.assertEqual(ident["bars_sha256"], ps.bars_digest(bars_from(PATHS, D300)))
        self.assertEqual(ident["diagnostics_sha256"], out["diagnostics_sha256"])
        self.assertEqual(ident["simulator_log_sha256"], out["result"]["log_sha256"])
        self.assertEqual(ident["initial_cash"], D(100000))

    def test_equivalent_inputs_do_not_change_identity(self):
        base = cand()["candidate_sha256"]
        self.assertEqual(cand(universe=("C", "A", "B"))["candidate_sha256"], base)       # order
        self.assertEqual(cand(universe=("A", "B", "C", "A"))["candidate_sha256"], base)  # duplicate
        self.assertEqual(cand(cash=D("100000.00"))["candidate_sha256"], base)
        self.assertEqual(cand(costs=ps.Costs(D("5.0"), D("4.00"), D("3.0")))["candidate_sha256"], base)

    def test_decimal_spelling_in_bar_inputs_does_not_change_identity(self):
        rows_a = {"A": {d: (c, c) for d, c in zip(D300, PATHS["A"])}}
        rows_b = {"A": {d: (str(c) + "000", str(c)) for d, c in zip(D300, PATHS["A"])}}   # same value, other spelling
        a = mt.run_candidate(ps.make_bars(rows_a), ["A"], 1000, COSTS)
        b = mt.run_candidate(ps.make_bars(rows_b), ["A"], 1000, COSTS)
        self.assertEqual(a["candidate_sha256"], b["candidate_sha256"])

    def test_each_relevant_input_changes_identity(self):
        base = cand()["candidate_sha256"]
        seen = {"base": base}

        def add(name, h):
            self.assertNotEqual(h, base, name)
            seen[name] = h
        bumped = {s: list(v) for s, v in PATHS.items()}
        bumped["A"][3] = bumped["A"][3] + 1
        add("bar close/open", cand(paths=bumped)["candidate_sha256"])
        add("dividend", cand(extra={("A", D300[100]): (D("0.1"),)})["candidate_sha256"])
        add("split", cand(extra={("A", D300[100]): (0, 2)})["candidate_sha256"])
        add("universe subset", cand(universe=("A", "B"))["candidate_sha256"])
        add("fee", cand(costs=ps.Costs(fee_bps=6, spread_bps=4, slippage_bps=3))["candidate_sha256"])
        add("spread", cand(costs=ps.Costs(fee_bps=5, spread_bps=5, slippage_bps=3))["candidate_sha256"])
        add("slippage", cand(costs=ps.Costs(fee_bps=5, spread_bps=4, slippage_bps=4))["candidate_sha256"])
        add("initial cash", cand(cash=100001)["candidate_sha256"])
        add("start", cand(start=D300[1])["candidate_sha256"])
        add("end", cand(end=D300[-2])["candidate_sha256"])
        # requested range differs although the effective range is identical
        add("requested start only", cand(start=D300[0])["candidate_sha256"])
        add("requested end only", cand(end=D300[-1])["candidate_sha256"])
        # a bar after `end` cannot change the simulation but is part of the supplied input
        late = {s: list(v) for s, v in PATHS.items()}
        late["A"][-1] = late["A"][-1] + 1
        end = D300[-10]
        a, b = cand(end=end), cand(paths=late, end=end)
        self.assertEqual(a["result"]["log_sha256"], b["result"]["log_sha256"])
        self.assertNotEqual(a["candidate_sha256"], b["candidate_sha256"])
        self.assertEqual(len(set(seen.values())), len(seen))

    def test_version_params_and_schema_changes_change_identity(self):
        base = cand()["candidate_sha256"]
        with mock.patch.object(mt, "STRATEGY_VERSION", "momentum_trend_v1.2"):
            self.assertNotEqual(cand()["candidate_sha256"], base)
        with mock.patch.object(mt, "PARAMS", {**mt.PARAMS, "max_positions": 2}):
            self.assertNotEqual(cand()["candidate_sha256"], base)
        with mock.patch.object(ps, "SIM_SCHEMA_VERSION", "paper_sim_vX"):
            self.assertNotEqual(cand()["candidate_sha256"], base)
        with mock.patch.object(ev, "EVAL_SCHEMA_VERSION", "evaluate_vX"):
            self.assertNotEqual(cand()["candidate_sha256"], base)

    def test_strategy_version_is_bumped_for_the_action_label_change(self):
        self.assertEqual(mt.STRATEGY_VERSION, "momentum_trend_v1.1")
        self.assertEqual(mt.STRATEGY_ID, "momentum_trend_v1")   # family id unchanged; v1.0 hashes are not reproducible
        self.assertTrue(all(r["strategy_version"] == "momentum_trend_v1.1" for r in cand()["diagnostics"]))

    def test_simulator_and_diagnostics_digests_are_both_bound(self):
        out = cand()
        ident = dict(out["identity"])
        ident["diagnostics_sha256"] = "0" * 64
        self.assertNotEqual(ps.log_hash(ident), out["candidate_sha256"])
        ident = dict(out["identity"])
        ident["simulator_log_sha256"] = "0" * 64
        self.assertNotEqual(ps.log_hash(ident), out["candidate_sha256"])


if __name__ == "__main__":
    unittest.main()
