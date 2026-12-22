"""Offline tests for the Stage 1 DSL v1 parser and validator. Synthetic fixtures only.

The fixtures show syntax. They are not strategies, signals or recommendations.
"""
import ast
import copy
import json
import os
import sys
import unittest
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from backtest import dsl  # noqa: E402
from backtest.dsl import DslError, parse_strategy  # noqa: E402

CLOSE0 = {"bar": {"field": "close", "offset": 0}}
TRUE_LEAF = {"in_position": {}}


def doc(**overrides):
    base = {
        "dsl_version": 1,
        "name": "syntax fixture",
        "entry_long": {"gt": [CLOSE0, {"const": 1}]},
        "stop": {"percent": "2"},
        "sizing": {"fixed_notional": "1000"},
    }
    base.update(overrides)
    return base


def dump(value):
    return json.dumps(value)


def parse(value):
    return parse_strategy(dump(value))


def nested_not(levels):
    """An expression whose syntactic depth is `levels`."""
    expr = TRUE_LEAF
    for _ in range(levels - 1):
        expr = {"not": expr}
    return expr


class Base(unittest.TestCase):
    def assertRejected(self, source, fragment=None):
        with self.assertRaises(DslError) as ctx:
            parse_strategy(source if isinstance(source, (str, bytes)) else dump(source))
        if fragment is not None:
            self.assertIn(fragment, str(ctx.exception))
        return ctx.exception


class ValidDocuments(Base):
    def test_minimal_document(self):
        spec = parse(doc())
        self.assertEqual(spec.dsl_version, 1)
        self.assertEqual(spec.node_count, 3)
        self.assertEqual(spec.stop.kind, "percent")
        self.assertEqual(spec.stop.value, Decimal("2"))
        self.assertIsNone(spec.exit)
        self.assertIsNone(spec.take_profit)

    def test_series_and_state_operators(self):
        for field in dsl.BAR_FIELDS:
            parse(doc(entry_long={"gt": [{"bar": {"field": field, "offset": 3}}, {"const": 0}]}))
        parse(doc(entry_long={"gt": [{"funding_rate": {"offset": 2}}, {"const": "-0.0001"}]}))
        parse(doc(entry_long={"gt": [{"bars_in_trade": {}}, {"const": 4}]}))
        parse(doc(entry_long=TRUE_LEAF))

    def test_each_indicator(self):
        for op in dsl.WINDOW_INDICATORS:
            parse(doc(entry_long={"gt": [{op: {"of": CLOSE0, "window": 5}}, {"const": 1}]}))
        parse(doc(entry_long={"gt": [{"atr": {"window": 14}}, {"const": 1}]}))

    def test_each_arithmetic_comparison_and_logic_operator(self):
        for op in dsl.BINARY_ARITHMETIC:
            parse(doc(entry_long={"gt": [{op: [CLOSE0, {"const": 2}]}, {"const": 0}]}))
        for op in dsl.UNARY_ARITHMETIC:
            parse(doc(entry_long={"gt": [{op: CLOSE0}, {"const": 0}]}))
        for op in dsl.COMPARISONS + dsl.CROSSES:
            parse(doc(entry_long={op: [CLOSE0, {"const": 1}]}))
        for op in dsl.LOGIC:
            parse(doc(entry_long={op: [TRUE_LEAF, {"not": TRUE_LEAF}]}))

    def test_short_entry_exit_and_take_profit(self):
        spec = parse(doc(entry_short=TRUE_LEAF, exit={"lt": [CLOSE0, {"const": 1}]}, take_profit={"percent": "5"}))
        self.assertIsNotNone(spec.entry_short)
        self.assertIsNotNone(spec.exit)
        self.assertEqual(spec.take_profit.value, Decimal("5"))
        parse({k: v for k, v in doc(entry_short=TRUE_LEAF).items() if k != "entry_long"})

    def test_atr_stop_and_take_profit(self):
        spec = parse(doc(stop={"atr_multiple": {"window": 14, "multiple": "2.5"}}, take_profit={"atr_multiple": {"window": 20, "multiple": 3}}))
        self.assertEqual(spec.stop.window, 14)
        self.assertEqual(spec.stop.value, Decimal("2.5"))
        self.assertEqual(spec.bar_lookback, 20)

    def test_each_sizing_mode(self):
        for sizing in ({"fixed_notional": 500}, {"fixed_fraction_equity": "0.1"}, {"risk_to_stop_fraction": "0.01"}):
            spec = parse(doc(sizing=sizing))
            self.assertEqual(spec.sizing.mode, next(iter(sizing)))

    def test_named_expressions_and_refs(self):
        spec = parse(doc(define={"fast": {"sma": {"of": CLOSE0, "window": 5}}, "slow": {"sma": {"of": CLOSE0, "window": 9}}},
                         entry_long={"gt": [{"ref": "fast"}, {"ref": "slow"}]}))
        self.assertEqual([name for name, _ in spec.definitions], ["fast", "slow"])
        self.assertEqual(spec.bar_lookback, 9)

    def test_decimal_values_are_exact(self):
        spec = parse(doc(sizing={"fixed_notional": "0.1000000000000000055511151231257827"}))
        self.assertEqual(spec.sizing.value, Decimal("0.1000000000000000055511151231257827"))


class StructureRejections(Base):
    def test_unknown_keys_and_operators(self):
        self.assertRejected(doc(extra=1), "unknown key")
        self.assertRejected(doc(entry_long={"gt": [CLOSE0, {"const": 1}], "lt": []}), "exactly one operator key")
        self.assertRejected(doc(entry_long={"eval": "1+1"}), "unknown operator")
        self.assertRejected(doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 0, "x": 1}}, {"const": 1}]}), "unknown key")
        self.assertRejected(doc(stop={"trailing": "1"}), "unknown exit kind")
        self.assertRejected(doc(sizing={"kelly": "0.5"}), "unknown sizing mode")
        self.assertRejected(doc(stop={"atr_multiple": {"window": 5, "multiple": 2, "x": 1}}), "unknown key")

    def test_no_executable_or_reference_content_is_interpreted(self):
        for text in ("__import__('os')", "open('/etc/passwd')", "../secret", "https://example.invalid/x", "$(id)"):
            self.assertRejected(doc(name=text))
            self.assertRejected(doc(entry_long={"ref": text}))
            self.assertRejected(doc(entry_long={"gt": [{"bar": {"field": text, "offset": 0}}, {"const": 1}]}))
            self.assertRejected(doc(entry_long={"gt": [{"const": text}, {"const": 1}]}))
        for op in ("import", "exec", "call", "include", "url", "file", "loop", "function", "flip"):
            self.assertRejected(doc(entry_long={op: {}}), "unknown operator")

    def test_missing_fields(self):
        for key in ("dsl_version", "name", "stop", "sizing"):
            bad = doc()
            del bad[key]
            self.assertRejected(bad, "missing required key")
        bad = doc()
        del bad["entry_long"]
        self.assertRejected(bad, "at least one of entry_long or entry_short")
        self.assertRejected(doc(entry_long={"bar": {"field": "close"}}), "missing required key")
        self.assertRejected(doc(entry_long={"gt": [{"sma": {"of": CLOSE0}}, {"const": 1}]}), "missing required key")

    def test_wrong_types_and_versions(self):
        for bad in (doc(dsl_version=2), doc(dsl_version="1"), doc(dsl_version=True), doc(dsl_version=None)):
            self.assertRejected(bad, "unsupported version")
        self.assertRejected(doc(name=5), "label")
        self.assertRejected(doc(name=""), "label")
        self.assertRejected(doc(name="x" * 65), "label")
        self.assertRejected(doc(define=[]), "JSON object")
        self.assertRejected(doc(entry_long="gt"), "JSON object")
        self.assertRejected(doc(entry_long={"gt": {"a": 1}}), "JSON array")
        self.assertRejected(doc(entry_long={"in_position": []}), "empty object")
        self.assertRejected(doc(entry_long={"in_position": True}), "empty object")
        self.assertRejected(doc(entry_long={"bar": "close"}), "JSON object")
        self.assertRejected("[]", "JSON object")
        self.assertRejected("null", "JSON object")
        self.assertRejected("7", "JSON object")

    def test_operator_arity(self):
        for op in dsl.BINARY_ARITHMETIC + dsl.COMPARISONS + dsl.CROSSES:
            for count in (0, 1, 3):
                self.assertRejected(doc(entry_long={op: [CLOSE0] * count}), "operands")
        for op in dsl.LOGIC:
            self.assertRejected(doc(entry_long={op: [TRUE_LEAF]}), "operands")
            self.assertRejected(doc(entry_long={op: []}), "operands")
        self.assertRejected(doc(entry_long={"not": [TRUE_LEAF]}), "must be a JSON object")

    def test_type_mismatches(self):
        self.assertRejected(doc(entry_long=CLOSE0), "bool expression")
        self.assertRejected(doc(exit={"add": [CLOSE0, CLOSE0]}), "bool expression")
        self.assertRejected(doc(entry_long={"and": [CLOSE0, TRUE_LEAF]}), "expected a bool")
        self.assertRejected(doc(entry_long={"gt": [TRUE_LEAF, CLOSE0]}), "expected a num")
        self.assertRejected(doc(entry_long={"not": CLOSE0}), "expected a bool")

    def test_value_ranges(self):
        for stop in ({"percent": "0"}, {"percent": "101"}, {"percent": "-1"}, {"atr_multiple": {"window": 5, "multiple": "0"}}):
            self.assertRejected(doc(stop=stop))
        for sizing in ({"fixed_notional": "0"}, {"fixed_fraction_equity": "1.01"}, {"risk_to_stop_fraction": 0}):
            self.assertRejected(doc(sizing=sizing))
        parse(doc(stop={"percent": "100"}, sizing={"fixed_fraction_equity": 1}))
        self.assertRejected(doc(stop={"percent": "1", "atr_multiple": {"window": 5, "multiple": 2}}), "exactly one")
        self.assertRejected(doc(sizing={"fixed_notional": 1, "fixed_fraction_equity": "0.1"}), "exactly one")

    def test_stdev_needs_two_bars_and_windows_are_positive(self):
        self.assertRejected(doc(entry_long={"gt": [{"stdev": {"of": CLOSE0, "window": 1}}, {"const": 1}]}), "between 2 and 200")
        for op in dsl.WINDOW_INDICATORS:
            self.assertRejected(doc(entry_long={"gt": [{op: {"of": CLOSE0, "window": 0}}, {"const": 1}]}))
        self.assertRejected(doc(entry_long={"gt": [{"atr": {"window": 0}}, {"const": 1}]}))


class JsonAndNumbers(Base):
    def test_invalid_json(self):
        for text in ("", "{", "{'a': 1}", dump(doc())[:-1], '{"a": 1,}', dump(doc()) + " x"):
            self.assertRejected(text, "invalid JSON")

    def test_duplicate_keys_anywhere(self):
        base = dump(doc())
        self.assertRejected(base[:-1] + ', "name": "again"}', "duplicate object key")
        nested = '{"dsl_version": 1, "name": "n", "stop": {"percent": "1", "percent": "2"}, "sizing": {"fixed_notional": 1}, "entry_long": {"in_position": {}}}'
        self.assertRejected(nested, "duplicate object key")
        defines = base[:-1] + ', "define": {"a": {"in_position": {}}, "a": {"in_position": {}}}}'
        self.assertRejected(defines, "duplicate object key")

    def test_floats_nan_infinity(self):
        template = '{"dsl_version": 1, "name": "n", "stop": {"percent": %s}, "sizing": {"fixed_notional": 1}, "entry_long": {"in_position": {}}}'
        for token in ("1.5", "1e2", "1E2", "2.0", "-0.5"):
            self.assertRejected(template % token, "floating-point")
        for token in ("NaN", "Infinity", "-Infinity"):
            self.assertRejected(template % token, "NaN and Infinity")
        self.assertRejected(doc(entry_long={"gt": [CLOSE0, {"const": "NaN"}]}), "plain decimal")
        self.assertRejected(
            '{"dsl_version": 1, "name": "n", "stop": {"percent": 1}, "sizing": {"fixed_notional": 1}, '
            '"entry_long": {"gt": [{"bar": {"field": "close", "offset": 1.0}}, {"const": 1}]}}',
            "floating-point",
        )

    def test_malformed_decimal_strings(self):
        for text in ("", " 1", "1 ", "+1", ".5", "5.", "1e3", "1E-3", "0x10", "1_000", "0.0.1", "--1", "Infinity", "nan", "01", "١٢", "1" * 41, "-0", "-0.00"):
            self.assertRejected(doc(entry_long={"gt": [CLOSE0, {"const": text}]}), "")
        parse(doc(entry_long={"gt": [CLOSE0, {"const": "1" * 40}]}))
        parse(doc(entry_long={"gt": [CLOSE0, {"const": "-12.50"}]}))
        parse(doc(entry_long={"gt": [CLOSE0, {"const": 0}]}))

    def test_unsupported_numeric_forms(self):
        for value in (True, None, [], {}, 1.5):
            self.assertRejected(doc(entry_long={"gt": [CLOSE0, {"const": value}]}))
        for value in ("5", True, None, [5], -1):
            self.assertRejected(doc(entry_long={"gt": [{"sma": {"of": CLOSE0, "window": value}}, {"const": 1}]}))
            self.assertRejected(doc(entry_long={"gt": [{"bar": {"field": "close", "offset": value}}, {"const": 1}]}))
        self.assertRejected(doc(sizing={"fixed_notional": "1" * 41}))
        self.assertRejected('{"a": ' + "9" * 5000 + "}")

    def test_non_text_and_bad_encoding(self):
        self.assertRejected(b"\xff\xfe{}", "UTF-8")
        self.assertRejected("{\"name\": \"\ud800\"}", "UTF-8")
        with self.assertRaises(DslError):
            parse_strategy(12)
        with self.assertRaises(DslError):
            parse_strategy(None)
        parse_strategy(dump(doc()).encode("utf-8"))

    def test_deeply_nested_json_is_rejected_not_crashed(self):
        self.assertRejected("[" * 30000 + "]" * 30000)
        self.assertRejected('{"a":' * 5000 + "1" + "}" * 5000)


class Limits(Base):
    def padded(self, size):
        text = dump(doc())
        return text + " " * (size - len(text.encode("utf-8")))

    def test_document_size_boundary(self):
        parse_strategy(self.padded(64 * 1024))
        parse_strategy(self.padded(64 * 1024).encode("utf-8"))
        error = self.assertRejected(self.padded(64 * 1024 + 1), "maximum is 65536")
        self.assertIsNone(error.path)
        self.assertRejected(self.padded(64 * 1024 + 1).encode("utf-8"), "maximum")
        self.assertRejected("é" * 40000, "maximum")  # multibyte: counted in encoded bytes

    def test_depth_boundary(self):
        self.assertEqual(parse(doc(entry_long=nested_not(8))).node_count, 8)
        self.assertRejected(doc(entry_long=nested_not(9)), "depth 8")
        self.assertRejected(doc(define={"a": nested_not(9)}, entry_long=TRUE_LEAF), "depth 8")
        self.assertRejected(doc(entry_long={"not": {"not": {"not": {"not": {"not": {"not": {"not": {"gt": [{"abs": CLOSE0}, {"const": 1}]}}}}}}}}), "depth 8")

    def test_depth_does_not_grow_through_refs(self):
        spec = parse(doc(define={"a": nested_not(8)}, entry_long={"not": {"not": {"ref": "a"}}}))
        self.assertEqual(spec.node_count, 8 + 3)

    def test_node_count_boundary(self):
        self.assertEqual(parse(doc(entry_long={"and": [TRUE_LEAF] * 63}, stop={"percent": 1})).node_count, 64)
        self.assertRejected(doc(entry_long={"and": [TRUE_LEAF] * 64}), "node count exceeds 64")
        half = {"and": [TRUE_LEAF] * 31}  # 32 nodes
        self.assertEqual(parse(doc(entry_long=half, exit=half)).node_count, 64)
        self.assertRejected(doc(entry_long=half, exit={"and": [TRUE_LEAF] * 32}), "node count exceeds 64")
        self.assertRejected(doc(define={"a": half}, entry_long=half, exit={"and": [TRUE_LEAF] * 32}), "node count exceeds 64")

    def test_repeated_refs_count_as_nodes(self):
        spec = parse(doc(define={"a": TRUE_LEAF}, entry_long={"and": [{"ref": "a"}] * 10}))
        self.assertEqual(spec.node_count, 12)

    def test_window_and_offset_boundary_bars(self):
        parse(doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 200}}, {"const": 1}]}))
        self.assertRejected(doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 201}}, {"const": 1}]}), "between 0 and 200")
        for op in dsl.WINDOW_INDICATORS:
            parse(doc(entry_long={"gt": [{op: {"of": {"const": 1}, "window": 200}}, {"const": 1}]}))
            self.assertRejected(doc(entry_long={"gt": [{op: {"of": {"const": 1}, "window": 201}}, {"const": 1}]}), "between")
        parse(doc(entry_long={"gt": [{"atr": {"window": 200}}, {"const": 1}]}))
        self.assertRejected(doc(entry_long={"gt": [{"atr": {"window": 201}}, {"const": 1}]}), "between 1 and 200")
        self.assertRejected(doc(stop={"atr_multiple": {"window": 201, "multiple": 1}}), "between")
        self.assertRejected(doc(entry_long={"gt": [{"bar": {"field": "close", "offset": 10**6}}, {"const": 1}]}), "between")

    def test_window_and_offset_boundary_funding_records(self):
        parse(doc(entry_long={"gt": [{"funding_rate": {"offset": 200}}, {"const": 0}]}))
        self.assertRejected(doc(entry_long={"gt": [{"funding_rate": {"offset": 201}}, {"const": 0}]}), "between 0 and 200")

    def test_cumulative_lookback_inside_one_expression(self):
        deep = {"sma": {"of": {"bar": {"field": "close", "offset": 100}}, "window": 100}}
        self.assertEqual(parse(doc(entry_long={"gt": [deep, {"const": 1}]})).bar_lookback, 200)
        over = {"sma": {"of": {"bar": {"field": "close", "offset": 101}}, "window": 100}}
        self.assertRejected(doc(entry_long={"gt": [over, {"const": 1}]}), "cumulative lookback of 201 bars")

    def test_cumulative_lookback_through_named_chains(self):
        chain = {
            "a": {"sma": {"of": CLOSE0, "window": 100}},
            "b": {"sma": {"of": {"ref": "a"}, "window": 100}},
        }
        spec = parse(doc(define=chain, entry_long={"gt": [{"ref": "b"}, {"const": 1}]}))
        self.assertEqual(spec.bar_lookback, 200)
        chain["c"] = {"ema": {"of": {"ref": "b"}, "window": 1}}
        error = self.assertRejected(doc(define=chain, entry_long={"gt": [{"ref": "c"}, {"const": 1}]}), "cumulative lookback of 201 bars")
        self.assertEqual(error.path, "$.entry_long.gt[0]")  # the root reference that reaches the chain
        # Definition order in the document does not matter.
        reordered = {"c": chain["c"], "b": chain["b"], "a": chain["a"]}
        self.assertRejected(doc(define=reordered, entry_long={"gt": [{"ref": "c"}, {"const": 1}]}), "cumulative lookback of 201 bars")
        # Reached from exit or entry_short, the over-limit chain is rejected too.
        self.assertRejected(doc(define=chain, exit={"gt": [{"ref": "c"}, {"const": 1}]}), "cumulative lookback of 201 bars")
        self.assertRejected(doc(define=chain, entry_short={"gt": [{"ref": "c"}, {"const": 1}]}), "cumulative lookback of 201 bars")

    def test_unused_definitions_do_not_affect_effective_lookback(self):
        over = {
            "a": {"sma": {"of": CLOSE0, "window": 100}},
            "b": {"sma": {"of": {"ref": "a"}, "window": 100}},
            "c": {"ema": {"of": {"ref": "b"}, "window": 1}},
            "f": {"funding_rate": {"offset": 200}},
            "g": {"cross_above": [{"ref": "f"}, {"const": 0}]},
        }
        spec = parse(doc(define=over, entry_long=TRUE_LEAF))
        self.assertEqual((spec.bar_lookback, spec.funding_lookback), (0, 0))
        self.assertEqual([name for name, _ in spec.definitions], ["a", "b", "c", "f", "g"])
        # Only the referenced part counts, and only transitively.
        spec = parse(doc(define=over, entry_long={"gt": [{"ref": "b"}, {"const": 1}]}))
        self.assertEqual((spec.bar_lookback, spec.funding_lookback), (200, 0))
        # Unused definitions are still validated for syntax, references, types and cycles.
        self.assertRejected(doc(define={"x": {"sma": {"of": CLOSE0, "window": 201}}}, entry_long=TRUE_LEAF), "between 1 and 200")
        self.assertRejected(doc(define={"x": {"ref": "nope"}}, entry_long=TRUE_LEAF), "unknown named expression")
        self.assertRejected(doc(define={"x": {"and": [CLOSE0, TRUE_LEAF]}}, entry_long=TRUE_LEAF), "expected a bool")
        self.assertRejected(doc(define={"x": {"ref": "y"}, "y": {"ref": "x"}}, entry_long=TRUE_LEAF), "cycle")
        self.assertRejected(doc(define={"x": {"sma": {"of": {"funding_rate": {"offset": 0}}, "window": 3}}}, entry_long=TRUE_LEAF), "directly")

    def test_referenced_over_limit_funding_chain_is_rejected(self):
        define = {"f": {"funding_rate": {"offset": 200}}, "g": {"cross_above": [{"ref": "f"}, {"const": 0}]}}
        self.assertRejected(doc(define=define, entry_long={"gt": [{"ref": "g"}, {"const": 0}]}), "201 funding records")

    def test_branches_take_the_maximum_not_the_sum(self):
        define = {"a": {"sma": {"of": CLOSE0, "window": 150}}, "b": {"sma": {"of": CLOSE0, "window": 150}}}
        spec = parse(doc(define=define, entry_long={"gt": [{"add": [{"ref": "a"}, {"ref": "b"}]}, {"const": 1}]}))
        self.assertEqual(spec.bar_lookback, 150)
        define["c"] = {"sma": {"of": {"ref": "a"}, "window": 51}}
        self.assertRejected(doc(define=define, entry_long={"gt": [{"ref": "c"}, {"const": 1}]}), "cumulative lookback of 201 bars")

    def test_crossing_adds_one_bar(self):
        edge = {"bar": {"field": "close", "offset": 200}}
        parse(doc(entry_long={"gt": [edge, {"const": 1}]}))
        self.assertRejected(doc(entry_long={"cross_above": [edge, {"const": 1}]}), "cumulative lookback of 201 bars")
        self.assertRejected(doc(entry_long={"cross_below": [edge, {"const": 1}]}), "cumulative lookback of 201 bars")

    def test_funding_offsets_count_records_separately_from_bars(self):
        both = {"gt": [{"add": [{"bar": {"field": "close", "offset": 200}}, {"funding_rate": {"offset": 200}}]}, {"const": 0}]}
        spec = parse(doc(entry_long=both))
        self.assertEqual((spec.bar_lookback, spec.funding_lookback), (200, 200))
        only_funding = parse(doc(entry_long={"gt": [{"funding_rate": {"offset": 7}}, {"const": 0}]}))
        self.assertEqual((only_funding.bar_lookback, only_funding.funding_lookback), (0, 7))
        # Funding records are a different unit from bars, so the two are never added.
        spec = parse(doc(define={"f": {"funding_rate": {"offset": 150}}, "s": {"sma": {"of": CLOSE0, "window": 150}}},
                         entry_long={"gt": [{"add": [{"ref": "f"}, {"ref": "s"}]}, {"const": 0}]}))
        self.assertEqual((spec.bar_lookback, spec.funding_lookback), (150, 150))
        edge = {"funding_rate": {"offset": 200}}
        self.assertRejected(doc(entry_long={"cross_above": [edge, {"const": 0}]}), "201 funding records")

    def test_funding_cannot_feed_an_indicator(self):
        self.assertRejected(doc(entry_long={"gt": [{"sma": {"of": {"funding_rate": {"offset": 0}}, "window": 3}}, {"const": 0}]}), "directly")
        define = {"f": {"add": [{"funding_rate": {"offset": 0}}, {"const": 1}]}}
        self.assertRejected(doc(define=define, entry_long={"gt": [{"highest": {"of": {"ref": "f"}, "window": 3}}, {"const": 0}]}), "directly")


class NamedExpressions(Base):
    def test_unknown_reference(self):
        error = self.assertRejected(doc(entry_long={"gt": [{"ref": "missing"}, {"const": 1}]}), "unknown named expression")
        self.assertEqual(error.path, "$.entry_long.gt[0]")
        self.assertRejected(doc(define={"a": {"ref": "b"}}, entry_long=TRUE_LEAF), "unknown named expression")

    def test_duplicate_names(self):
        text = dump(doc())[:-1] + ', "define": {"a": {"in_position": {}}, "a": {"bars_in_trade": {}}}}'
        self.assertRejected(text, "duplicate object key")

    def test_invalid_names(self):
        for name in ("A", "1a", "a-b", "", "x" * 33, "__import__", "a b"):
            self.assertRejected(doc(define={name: TRUE_LEAF}, entry_long=TRUE_LEAF), "invalid name")
            self.assertRejected(doc(entry_long={"ref": name}))
        parse(doc(define={"x" * 32: TRUE_LEAF}, entry_long={"ref": "x" * 32}))

    def test_self_reference_and_cycles(self):
        self.assertRejected(doc(define={"a": {"not": {"ref": "a"}}}, entry_long=TRUE_LEAF), "a -> a")
        error = self.assertRejected(doc(define={"a": {"not": {"ref": "b"}}, "b": {"not": {"ref": "c"}}, "c": {"not": {"ref": "a"}}}, entry_long=TRUE_LEAF), "cycle")
        self.assertIn("a -> b -> c -> a", str(error))
        self.assertRejected(doc(define={"a": {"not": {"ref": "b"}}, "b": {"not": {"ref": "a"}}}, entry_long={"ref": "a"}), "cycle")

    def test_diamond_dag_is_accepted(self):
        define = {"base": TRUE_LEAF, "l": {"not": {"ref": "base"}}, "r": {"not": {"ref": "base"}}, "top": {"and": [{"ref": "l"}, {"ref": "r"}]}}
        parse(doc(define=define, entry_long={"ref": "top"}))

    def test_long_reference_chain_does_not_exhaust_the_stack(self):
        define = {"n0": TRUE_LEAF}
        for i in range(1, 30):
            define[f"n{i}"] = {"not": {"ref": f"n{i - 1}"}}
        parse(doc(define=define, entry_long={"ref": "n29"}))
        define["n0"] = {"ref": "n29"}
        self.assertRejected(doc(define=define, entry_long={"ref": "n29"}), "cycle")

    def test_ref_type_is_checked(self):
        define = {"price": CLOSE0}
        self.assertRejected(doc(define=define, entry_long={"ref": "price"}), "bool expression")
        self.assertRejected(doc(define={"flag": TRUE_LEAF}, entry_long={"gt": [{"ref": "flag"}, {"const": 1}]}), "expected a num")


class Determinism(Base):
    def test_identical_input_gives_identical_output(self):
        source = dump(doc(define={"a": {"sma": {"of": CLOSE0, "window": 4}}}, entry_long={"gt": [{"ref": "a"}, {"const": "1.5"}]}))
        self.assertEqual(parse_strategy(source), parse_strategy(source))
        self.assertEqual(parse_strategy(source), parse_strategy(source.encode("utf-8")))

    def test_identical_errors(self):
        for bad in (dump(doc(extra=1)), dump(doc(entry_long=nested_not(9))), "{", dump(doc(define={"a": {"ref": "a"}}))):
            messages = []
            for _ in range(3):
                with self.assertRaises(DslError) as ctx:
                    parse_strategy(bad)
                messages.append(str(ctx.exception))
            self.assertEqual(len(set(messages)), 1)

    def test_errors_do_not_leak_environment_details(self):
        for bad in (dump(doc(extra=1)), "{", dump(doc(entry_long={"x" * 500: {}}))):
            with self.assertRaises(DslError) as ctx:
                parse_strategy(bad)
            text = str(ctx.exception)
            self.assertLess(len(text), 200)
            for leak in (HERE, os.path.expanduser("~"), "Traceback"):
                self.assertNotIn(leak, text)

    def test_parsed_result_does_not_alias_input(self):
        value = doc()
        before = copy.deepcopy(value)
        parse(value)
        self.assertEqual(value, before)


class StaticImportChecks(unittest.TestCase):
    """Defense in depth only. These AST checks catch accidental drift in this package.
    They are not a sandbox and they are not proof of isolation: they do not follow
    dynamic imports or attribute tricks. Safety rests on the parser treating the
    document as data, and on review."""

    ALLOWED_IMPORTS = {"__future__", "backtest", "bisect", "csv", "dataclasses", "dataset_core", "decimal", "hashlib", "io", "json", "re", "typing"}
    FORBIDDEN_NAMES = {"eval", "exec", "compile", "__import__", "open", "input", "breakpoint", "globals", "locals", "getattr", "setattr", "vars"}
    FORBIDDEN_ATTRIBUTES = {"environ", "getenv", "system", "popen", "Popen", "urlopen", "connect", "socket", "read_text", "write_text", "read_bytes", "write_bytes"}
    # The one narrow exception (docs/STAGE1_DECISIONS.md 11.9, G-7): the engine records its own source
    # hash and the Python runtime, which needs `sys` and a read of its own source files. Nothing else.
    # It is enforced by `check_source` below, not only by the import allowlist:
    #   - `sys` may only be imported as `import sys` and used as `sys.version` or `sys.implementation`
    #     (so `sys.modules[...]` and every other route to a loaded module are rejected);
    #   - `pathlib` may only be imported as `from pathlib import Path`, and `Path` may only be called
    #     on `__file__`; the `/` operator may only join a name, never a literal path;
    #   - extra path-writing, deleting and introspection attributes are rejected, as is any `.open(...)` call.
    PER_FILE_IMPORTS = {"engine.py": {"sys", "pathlib"}, "runstore.py": {"os", "errno", "stat"}}
    PER_FILE_ATTRIBUTES = {"engine.py": {"read_bytes"}}
    SYS_ATTRIBUTES = {"version", "implementation"}
    PER_FILE_FORBIDDEN_ATTRIBUTES = {"engine.py": {
        "touch", "unlink", "mkdir", "rmdir", "rename", "replace", "chmod", "lchmod", "symlink_to", "hardlink_to",
        "link_to", "write_text", "write_bytes", "iterdir", "glob", "rglob", "exists", "stat", "lstat", "samefile",
        "expanduser", "home", "cwd", "absolute", "joinpath", "with_name", "with_suffix", "with_stem", "readlink",
        "modules", "__dict__", "__builtins__", "__class__", "__subclasses__", "__globals__", "__loader__", "__import__",
    }}

    # The exception belongs to exactly this canonical file, not to any file named engine.py.
    ENGINE_PATH = os.path.realpath(os.path.join(HERE, "backtest", "engine.py"))

    # The second narrow exception (docs/STAGE1_DECISIONS.md 11.10, G-7): durable run storage needs file
    # creation, fsync, link (the no-overwrite publication primitive) and unlink of its own temporary name.
    # It is keyed to the canonical path scripts/backtest/runstore.py only and enforced by `check_source`:
    #   - `os`, `errno` and `stat` may only be imported as plain `import os` (no alias, no from-import);
    #   - `os` may only be used as `os.<name>` with <name> in RUNSTORE_OS_ATTRIBUTES (no environ, system, popen,
    #     listdir, scandir, remove, rename, replace, mkdir, rmdir, chmod, walk, symlink, exec*, spawn*, fork, ...);
    #   - every os.link / os.unlink call must be relative to a directory descriptor (dir_fd keywords), and at
    #     most one os.open call may lack dir_fd (opening the caller's root with O_NOFOLLOW);
    #   - `.open` / `.write_*` / `.read_*` / other path-writing attributes on any non-`os` object are rejected;
    #   - `os`, `errno` and `stat` may not be rebound, aliased or passed around.
    RUNSTORE_PATH = os.path.realpath(os.path.join(HERE, "backtest", "runstore.py"))
    RUNSTORE_OS_ATTRIBUTES = {
        "open", "close", "read", "write", "fsync", "fstat", "link", "unlink", "urandom", "fspath", "supports_dir_fd",
        "supports_follow_symlinks", "O_RDONLY", "O_WRONLY", "O_CREAT", "O_EXCL", "O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK",
    }
    RUNSTORE_FORBIDDEN_ATTRIBUTES = {
        "touch", "unlink", "link", "mkdir", "rmdir", "rename", "replace", "remove", "chmod", "lchmod", "symlink", "symlink_to",
        "hardlink_to", "link_to", "iterdir", "glob", "rglob", "scandir", "listdir", "walk", "open", "readlink", "expanduser",
        "home", "cwd", "joinpath", "modules", "__dict__", "__builtins__", "__class__", "__subclasses__", "__globals__",
        "__loader__", "__import__", "execv", "execve", "spawnv", "fork", "kill", "putenv", "unsetenv", "chdir", "chroot",
        "truncate", "ftruncate", "mkfifo", "mknod", "utime", "chown", "dup", "dup2", "sendfile", "copy_file_range",
    }

    def exception_key(self, filename):
        """'engine.py' / 'runstore.py' only for the canonical package-root file, else '' (no exception)."""
        real = os.path.realpath(filename)
        if real == self.ENGINE_PATH:
            return "engine.py"
        return "runstore.py" if real == self.RUNSTORE_PATH else ""

    def check_source(self, source, filename):
        """Return a list of guard violations for one module's source text."""
        base = self.exception_key(filename)
        tree = ast.parse(source, filename=filename)
        exempt = base == "engine.py"  # the engine-only sys/pathlib rules below
        store = base == "runstore.py"
        allowed = self.ALLOWED_IMPORTS | self.PER_FILE_IMPORTS.get(base, set())
        attributes = (self.FORBIDDEN_ATTRIBUTES - self.PER_FILE_ATTRIBUTES.get(base, set())) | self.PER_FILE_FORBIDDEN_ATTRIBUTES.get(base, set())
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        problems = []
        if store:
            problems += self.check_runstore(tree, parents)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom):
                    if node.level != 0:
                        problems.append("relative import")
                    modules = [(node.module or "").split(".")[0]]
                else:
                    modules = [alias.name.split(".")[0] for alias in node.names]
                for module in modules:
                    if module not in allowed:
                        problems.append(f"imports {module}")
                if exempt:
                    names = [alias.name for alias in node.names]
                    if isinstance(node, ast.Import) and "sys" in modules and names != ["sys"]:
                        problems.append("sys must be imported as plain `import sys`")
                    if isinstance(node, ast.Import) and "pathlib" in modules:
                        problems.append("pathlib must be imported as `from pathlib import Path`")
                    if isinstance(node, ast.ImportFrom) and modules == ["sys"]:
                        problems.append("nothing may be imported from sys")
                    if isinstance(node, ast.ImportFrom) and modules == ["pathlib"] and names != ["Path"]:
                        problems.append("only Path may be imported from pathlib")
                    if any(alias.asname for alias in node.names) and ({"sys", "pathlib"} & set(modules)):
                        problems.append("sys and pathlib may not be aliased")
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in self.FORBIDDEN_NAMES:
                    problems.append(f"uses {node.id}")
                parent = parents.get(node)
                if exempt and node.id == "sys":
                    if not (isinstance(parent, ast.Attribute) and parent.value is node and parent.attr in self.SYS_ATTRIBUTES):
                        problems.append("sys may only be used as sys.version or sys.implementation")
                if exempt and node.id == "Path":
                    ok = (isinstance(parent, ast.Call) and parent.func is node and not parent.keywords and len(parent.args) == 1
                          and isinstance(parent.args[0], ast.Name) and parent.args[0].id == "__file__")
                    if not ok:
                        problems.append("Path may only be called on __file__")
                if exempt and node.id == "__file__":
                    ok = isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id == "Path"
                    if not ok:
                        problems.append("__file__ may only be passed to Path")
            if isinstance(node, ast.Attribute) and node.attr in attributes:
                problems.append(f"uses .{node.attr}")
            if exempt and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "open":
                problems.append("calls .open(...)")
            if exempt and isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and not isinstance(node.right, ast.Name):
                problems.append("the / path operator may only join a name")
        return problems

    def check_runstore(self, tree, parents):
        problems = []
        guarded = {"os", "errno", "stat"}
        root_opens = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in guarded and alias.asname:
                        problems.append(f"{alias.name} may not be aliased")
                    if alias.name.split(".")[0] in guarded and alias.name not in guarded:
                        problems.append(f"submodule import {alias.name}")
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in guarded:
                problems.append(f"nothing may be imported from {node.module}")
            if isinstance(node, ast.Name) and node.id in guarded:
                parent = parents.get(node)
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    problems.append(f"{node.id} may not be rebound")
                elif not (isinstance(parent, ast.Attribute) and parent.value is node):
                    problems.append(f"{node.id} may only be used as {node.id}.<name>")
            if isinstance(node, ast.arg) and node.arg in guarded:
                problems.append(f"{node.arg} may not be a parameter name")
            if isinstance(node, ast.Attribute):
                on_os = isinstance(node.value, ast.Name) and node.value.id == "os"
                if on_os and node.attr not in self.RUNSTORE_OS_ATTRIBUTES:
                    problems.append(f"uses os.{node.attr}")
                if not on_os and node.attr in self.RUNSTORE_FORBIDDEN_ATTRIBUTES:
                    problems.append(f"uses .{node.attr}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                names = {kw.arg for kw in node.keywords}
                if node.func.attr == "link" and not {"src_dir_fd", "dst_dir_fd"} <= names:
                    problems.append("os.link must be relative to directory descriptors")
                if node.func.attr == "unlink" and "dir_fd" not in names:
                    problems.append("os.unlink must be relative to a directory descriptor")
                if node.func.attr == "open" and "dir_fd" not in names:
                    root_opens += 1
        if root_opens > 1:
            problems.append("at most one os.open may lack dir_fd")
        return problems

    def package_files(self):
        folder = os.path.join(HERE, "backtest")
        names = sorted(n for n in os.listdir(folder) if n.endswith(".py"))
        self.assertIn("dsl.py", names)
        return [os.path.join(folder, n) for n in names]

    def test_imports_are_a_small_stdlib_allowlist(self):
        for path in self.package_files():
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, f"{os.path.basename(path)}: relative import")
                    modules = [(node.module or "").split(".")[0]]
                else:
                    continue
                for module in modules:
                    allowed = self.ALLOWED_IMPORTS | self.PER_FILE_IMPORTS.get(self.exception_key(path), set())
                    self.assertIn(module, allowed, f"{os.path.basename(path)} imports {module}")

    def test_no_dynamic_execution_environment_process_or_file_access(self):
        for path in self.package_files():
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(self.check_source(handle.read(), path), [], os.path.basename(path))

    ENGINE_PRELUDE = "import sys\nfrom pathlib import Path\n"
    ENGINE_BASELINE = (ENGINE_PRELUDE + "def f(here, name):\n    v = sys.version, sys.implementation.name\n"
                       "    return Path(__file__).resolve().parent, (here / name).read_bytes(), v\n")

    def engine_problems(self, body, prelude=None):
        return self.check_source((self.ENGINE_PRELUDE if prelude is None else prelude) + body, self.ENGINE_PATH)

    def test_engine_exception_accepts_only_the_runtime_and_source_read(self):
        self.assertEqual(self.check_source(self.ENGINE_BASELINE, self.ENGINE_PATH), [])
        # the same exceptions are not available to any other module
        self.assertTrue(self.check_source(self.ENGINE_BASELINE, os.path.join(HERE, "backtest", "evaluator.py")))

    def test_engine_exception_is_keyed_to_the_canonical_path_not_the_basename(self):
        for other in (os.path.join(HERE, "backtest", "sub", "engine.py"), os.path.join(HERE, "engine.py"),
                      os.path.join(HERE, "vendor", "backtest", "engine.py"), "engine.py", "/tmp/engine.py"):
            self.assertTrue(self.check_source(self.ENGINE_BASELINE, other), other)
            self.assertTrue(self.check_source("m = 1\nimport pathlib\n", other), other)
            self.assertTrue(self.check_source("import sys\nm = sys.modules\n", other), other)
        self.assertEqual(self.check_source(self.ENGINE_BASELINE, self.ENGINE_PATH), [])

    def test_engine_exception_rejects_sys_modules_and_other_sys_routes(self):
        for body in ("m = sys.modules['os']\n", "m = sys.modules['os'].remove\n", "x = sys\n", "x = sys.path\n",
                     "x = sys.stdout\n", "x = sys.exit\n"):
            self.assertTrue(self.engine_problems(body), body)
        for prelude in ("from sys import modules\n", "import sys as s\n", "import sys, os\n"):
            self.assertTrue(self.engine_problems("", prelude), prelude)

    def test_engine_exception_rejects_path_write_delete_and_escape(self):
        for body in ("Path(__file__).open('w')\n", "Path(__file__).touch()\n", "Path(__file__).unlink()\n",
                     "Path(__file__).parent.mkdir()\n", "Path(__file__).rmdir()\n", "Path(__file__).rename('x')\n",
                     "Path(__file__).replace('x')\n", "Path(__file__).chmod(0)\n", "Path(__file__).symlink_to('x')\n",
                     "Path(__file__).write_bytes(b'')\n", "Path(__file__).write_text('')\n", "Path(__file__).iterdir()\n",
                     "Path('/etc/passwd').read_bytes()\n", "Path(name).read_bytes()\n", "Path()\n", "p = Path\n",
                     "x = __file__\n", "x = Path(__file__) / '../secret'\n", "x = Path(__file__).joinpath('a')\n"):
            self.assertTrue(self.engine_problems(body), body)
        self.assertTrue(self.engine_problems("", "import pathlib\n"))
        self.assertTrue(self.engine_problems("", "from pathlib import Path, PurePath\n"))
        self.assertTrue(self.engine_problems("", "from pathlib import Path as P\n"))
        self.assertTrue(self.engine_problems("x = open('f')\n"))

    STORE_PRELUDE = "import os\nimport errno\nimport stat\n"
    STORE_BASELINE = (STORE_PRELUDE + "def f(d, n, t):\n    fd = os.open(n, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d)\n"
                      "    os.link(t, n, src_dir_fd=d, dst_dir_fd=d, follow_symlinks=False)\n    os.unlink(t, dir_fd=d)\n"
                      "    os.fsync(fd)\n    return errno.EEXIST, stat.S_ISREG(os.fstat(fd).st_mode), os.urandom(8)\n")

    def store_problems(self, body, prelude=None):
        return self.check_source((self.STORE_PRELUDE if prelude is None else prelude) + body, self.RUNSTORE_PATH)

    def test_runstore_exception_accepts_only_the_dir_fd_relative_protocol(self):
        self.assertEqual(self.check_source(self.STORE_BASELINE, self.RUNSTORE_PATH), [])
        with open(self.RUNSTORE_PATH, encoding="utf-8") as handle:
            self.assertEqual(self.check_source(handle.read(), self.RUNSTORE_PATH), [])

    def test_runstore_exception_is_keyed_to_the_canonical_path_not_the_basename(self):
        for other in (os.path.join(HERE, "backtest", "sub", "runstore.py"), os.path.join(HERE, "runstore.py"),
                      os.path.join(HERE, "backtest", "engine.py"), os.path.join(HERE, "backtest", "evaluator.py"),
                      os.path.join(HERE, "vendor", "backtest", "runstore.py"), "runstore.py", "/tmp/runstore.py"):
            self.assertTrue(self.check_source(self.STORE_BASELINE, other), other)
            self.assertTrue(self.check_source("import os\n", other), other)
        # and the engine exception is not available to the store, nor the store's to the engine
        self.assertTrue(self.check_source(self.ENGINE_BASELINE, self.RUNSTORE_PATH))
        self.assertTrue(self.check_source(self.STORE_BASELINE, self.ENGINE_PATH))

    def test_runstore_exception_still_blocks_environment_network_process_and_dynamic_code(self):
        for body in ("x = os.environ\n", "x = os.getenv('A')\n", "x = os.putenv\n", "os.system('x')\n", "os.popen('x')\n", "os.execv('a', [])\n",
                     "os.fork()\n", "os.spawnv(0, 'a', [])\n", "os.kill(1, 9)\n", "x = os.environb\n", "x = os.path\n", "x = os.getcwd()\n",
                     "eval('1')\n", "exec('1')\n", "x = __import__('os')\n", "compile('1', 'f', 'exec')\n", "x = getattr(os, 'system')\n", "x = open('f')\n",
                     "x = globals()\n", "x = vars()\n", "x = sys.modules\n"):
            self.assertTrue(self.store_problems(body), body)
        for prelude in ("import socket\n", "import subprocess\n", "import pickle\n", "import marshal\n", "import shelve\n", "import importlib\n",
                        "import sys\n", "import ctypes\n", "import urllib.request\n", "import http.client\n", "import tempfile\n", "import shutil\n",
                        "import pathlib\n", "from pathlib import Path\n", "import glob\n", "import io\n_ = 1\nfrom os import environ\n"):
            self.assertTrue(self.store_problems("", prelude), prelude)

    def test_runstore_exception_blocks_unrelated_filesystem_access(self):
        for body in ("os.listdir('.')\n", "os.scandir('.')\n", "os.walk('.')\n", "os.remove('f')\n", "os.rename('a', 'b')\n", "os.replace('a', 'b')\n",
                     "os.mkdir('d')\n", "os.makedirs('d')\n", "os.rmdir('d')\n", "os.chmod('f', 0)\n", "os.symlink('a', 'b')\n", "os.truncate('f', 0)\n",
                     "os.chdir('/')\n", "os.mkfifo('f')\n", "os.utime('f')\n", "os.stat('f')\n", "os.lstat('f')\n", "os.dup(1)\n", "os.sendfile(1, 2, 0, 1)\n",
                     "x = os.O_TRUNC\n", "os.link('a', 'b')\n", "os.link('a', 'b', src_dir_fd=1)\n", "os.unlink('f')\n", "os.open('f', 0)\nos.open('g', 0)\n",
                     "p.open('f')\n", "p.write_text('x')\n", "p.write_bytes(b'x')\n", "p.unlink()\n", "p.rename('x')\n", "p.mkdir()\n", "p.touch()\n",
                     "p.symlink_to('x')\n", "p.iterdir()\n", "p.read_bytes()\n", "p.read_text()\n"):
            self.assertTrue(self.store_problems(body), body)

    def test_runstore_exception_blocks_aliasing_rebinding_and_passing_os_around(self):
        for prelude in ("import os as o\n", "import os.path\n", "from os import open\n", "from os import *\n", "from errno import EEXIST\n", "from stat import S_ISREG\n"):
            self.assertTrue(self.store_problems("", prelude), prelude)
        for body in ("m = os\n", "os = 1\n", "f(os)\n", "def g(os):\n    pass\n", "x = [os]\n", "del os\n", "m = stat\n", "g = lambda stat: stat\n", "e = errno\n"):
            self.assertTrue(self.store_problems(body), body)

    def test_engine_exception_does_not_flag_plain_open_price_fields(self):
        self.assertEqual(self.engine_problems("def f(bar):\n    return bar.open\n"), [])

    def test_no_network_or_exchange_strings(self):
        for path in self.package_files():
            with open(path, encoding="utf-8") as handle:
                text = handle.read().lower()
            for needle in ("urllib", "http.client", "socket", "subprocess", "/exchange", "hyperliquid", "eth_account", "private_key", "api_key"):
                self.assertNotIn(needle, text, f"{os.path.basename(path)} mentions {needle}")

    def test_package_has_no_cli_entry_point_or_evaluator(self):
        for path in self.package_files():
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            self.assertNotIn("__main__", text)
            self.assertNotIn("argparse", text)
            if os.path.basename(path) == "dsl.py":
                self.assertNotIn("def evaluate", text)  # the parser never evaluates
        self.assertFalse(hasattr(dsl, "evaluate"))


if __name__ == "__main__":
    unittest.main()
