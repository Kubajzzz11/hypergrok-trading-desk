"""Strict parser and validator for the Stage 1 strategy DSL v1.

Contract: docs/STAGE1_DECISIONS.md sections 3 and 4. This module only checks that a
JSON document is well formed, within limits and internally consistent. It does not
evaluate expressions, read market data, size positions or simulate orders. The
document is data: nothing in it is imported, executed or evaluated.

Pure and offline: no filesystem, environment, network or process access. This is
restriction by construction. It is not an operating-system sandbox.

Document shape (syntax only):

  top level  dsl_version (1), name, stop, sizing, at least one of entry_long and
             entry_short, optional exit, take_profit and define (name -> expression)
  expression an object with exactly one operator key:
    {"const": <integer or decimal string>}
    {"bar": {"field": open|high|low|close|volume, "offset": <bars back>}}
    {"funding_rate": {"offset": <funding records back>}}
    {"sma"|"ema"|"highest"|"lowest"|"roc"|"stdev": {"of": <expr>, "window": <int>}}
    {"atr": {"window": <int>}}
    {"add"|"sub"|"mul"|"div"|"gt"|"ge"|"lt"|"le"|"eq"|"cross_above"|"cross_below": [a, b]}
    {"abs"|"neg"|"not": <expr>}      {"and"|"or": [<expr>, ... 2 to 64]}
    {"in_position": {}}   {"bars_in_trade": {}}   {"ref": "<defined name>"}
  stop / take_profit  {"percent": <decimal>} or {"atr_multiple": {"window", "multiple"}}
  sizing     exactly one of fixed_notional, fixed_fraction_equity, risk_to_stop_fraction

Lookback rule (a conservative uniform choice made in this module): a bar read has
lookback equal to its offset; an indicator has lookback window + lookback of its
input (ema counts window, as the decision document requires); atr counts window;
cross_above and cross_below add 1 (they compare with the previous bar); every other
operator takes the maximum over its operands. Lookback is carried through `ref`, so
named-expression chains accumulate while parallel branches do not. Only
expressions reachable from entry_long, entry_short and exit count toward the effective
lookback and its 200 limit; unused definitions are still parsed, type checked and
cycle checked. Bars and funding
records are separate units and are never added together.
"""
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Union

DSL_VERSION = 1
MAX_DOCUMENT_BYTES = 64 * 1024
MAX_DEPTH = 8
MAX_NODES = 64
MAX_WINDOW = 200
MAX_DECIMAL_CHARS = 40
MAX_LOGIC_OPERANDS = 64

BAR_FIELDS = ("open", "high", "low", "close", "volume")
WINDOW_INDICATORS = ("sma", "ema", "highest", "lowest", "roc", "stdev")
MIN_WINDOW = {"sma": 1, "ema": 1, "highest": 1, "lowest": 1, "roc": 1, "stdev": 2, "atr": 1}
BINARY_ARITHMETIC = ("add", "sub", "mul", "div")
UNARY_ARITHMETIC = ("abs", "neg")
COMPARISONS = ("gt", "ge", "lt", "le", "eq")
CROSSES = ("cross_above", "cross_below")
LOGIC = ("and", "or")
STATE_TYPES = {"in_position": "bool", "bars_in_trade": "num"}
SIZING_MODES = ("fixed_notional", "fixed_fraction_equity", "risk_to_stop_fraction")

NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
STRATEGY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}\Z")
DECIMAL_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")


class DslError(ValueError):
    """A document was rejected. The message is deterministic and names a document path."""

    def __init__(self, path: Optional[str], message: str):
        self.path = path
        self.message = message
        super().__init__(f"{path}: {message}" if path else message)


class _Reject(Exception):
    """Raised by JSON hooks; converted to DslError by the loader."""


@dataclass(frozen=True)
class Node:
    op: str
    operands: tuple = ()
    params: tuple = ()
    path: str = field(default="", compare=False)


@dataclass(frozen=True)
class ExitRule:
    kind: str  # "percent" or "atr_multiple"
    value: Decimal  # percent value or ATR multiple
    window: Optional[int] = None  # ATR window, atr_multiple only


@dataclass(frozen=True)
class Sizing:
    mode: str
    value: Decimal


@dataclass(frozen=True)
class StrategySpec:
    dsl_version: int
    name: str
    definitions: Tuple[Tuple[str, Node], ...]  # sorted by name
    entry_long: Optional[Node]
    entry_short: Optional[Node]
    exit: Optional[Node]
    stop: ExitRule
    take_profit: Optional[ExitRule]
    sizing: Sizing
    node_count: int
    bar_lookback: int
    funding_lookback: int  # in funding records, not bars


def _show(text: str) -> str:
    shown = json.dumps(text)
    return shown if len(shown) <= 50 else shown[:47] + '..."'


# ---- JSON loading -------------------------------------------------------------------


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Reject(f"duplicate object key {_show(key)}")
        result[key] = value
    return result


def _no_float(text):
    raise _Reject("JSON floating-point numbers are not allowed; use an integer or a decimal string")


def _no_constant(text):
    raise _Reject("NaN and Infinity are not allowed")


def _int(text):
    if len(text) > MAX_DECIMAL_CHARS + 1:
        raise _Reject("integer literal is too long")
    return int(text)


def _decode(source: Union[str, bytes]) -> str:
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
    elif isinstance(source, str):
        try:
            raw = source.encode("utf-8")
        except UnicodeEncodeError:
            raise DslError(None, "document is not valid UTF-8") from None
    else:
        raise DslError(None, "document must be str or bytes")
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DslError(None, f"document is {len(raw)} bytes; the maximum is {MAX_DOCUMENT_BYTES}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DslError(None, "document is not valid UTF-8") from None


def _load(text: str):
    try:
        return json.loads(
            text, object_pairs_hook=_pairs, parse_float=_no_float, parse_int=_int, parse_constant=_no_constant
        )
    except _Reject as exc:
        raise DslError(None, str(exc)) from None
    except json.JSONDecodeError as exc:
        raise DslError(None, f"invalid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}") from None
    except RecursionError:
        raise DslError(None, "JSON nesting is too deep") from None
    except ValueError:
        raise DslError(None, "invalid JSON") from None


# ---- Field validators ---------------------------------------------------------------


def _keys(obj, path, required=(), optional=()):
    if not isinstance(obj, dict):
        raise DslError(path, "must be a JSON object")
    unknown = sorted(set(obj) - set(required) - set(optional))
    if unknown:
        raise DslError(path, "unknown key " + ", ".join(_show(k) for k in unknown))
    missing = [k for k in required if k not in obj]
    if missing:
        raise DslError(path, "missing required key " + ", ".join(_show(k) for k in missing))


def _integer(value, path, low, high) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DslError(path, "must be a JSON integer")
    if value < low or value > high:
        raise DslError(path, f"must be between {low} and {high}; over-limit values are rejected, never clamped")
    return value


def _decimal(value, path, minimum=None, maximum=None, exclusive_minimum=False) -> Decimal:
    if isinstance(value, bool):
        raise DslError(path, "must be a JSON integer or a decimal string")
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise DslError(path, "must be a JSON integer or a decimal string")
    if len(text) > MAX_DECIMAL_CHARS or not DECIMAL_RE.match(text):
        raise DslError(path, "must be a plain decimal such as 12 or \"0.25\" (no exponent, sign prefix, spaces or more than 40 characters)")
    number = Decimal(text)
    if text.startswith("-") and number == 0:
        raise DslError(path, "negative zero is not allowed")
    if minimum is not None and (number <= minimum if exclusive_minimum else number < minimum):
        raise DslError(path, f"must be {'greater than' if exclusive_minimum else 'at least'} {minimum}")
    if maximum is not None and number > maximum:
        raise DslError(path, f"must be at most {maximum}")
    return number


# ---- Expression parsing -------------------------------------------------------------


class _Parser:
    def __init__(self):
        self.nodes = 0
        self.refs: List[Tuple[str, str]] = []

    def expr(self, value, path: str, depth: int) -> Node:
        if depth > MAX_DEPTH:
            raise DslError(path, f"expression nesting exceeds depth {MAX_DEPTH}")
        if not isinstance(value, dict):
            raise DslError(path, "expression must be a JSON object")
        if len(value) != 1:
            raise DslError(path, "expression must have exactly one operator key")
        ((op, arg),) = value.items()
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise DslError(path, f"node count exceeds {MAX_NODES}")
        here = f"{path}.{op}" if path else op
        if op == "const":
            return Node(op, params=(("value", _decimal(arg, here)),), path=path)
        if op == "bar":
            _keys(arg, here, required=("field", "offset"))
            name = arg["field"]
            if not isinstance(name, str) or name not in BAR_FIELDS:
                raise DslError(here + ".field", "must be one of " + ", ".join(BAR_FIELDS))
            offset = _integer(arg["offset"], here + ".offset", 0, MAX_WINDOW)
            return Node(op, params=(("field", name), ("offset", offset)), path=path)
        if op == "funding_rate":
            _keys(arg, here, required=("offset",))
            offset = _integer(arg["offset"], here + ".offset", 0, MAX_WINDOW)
            return Node(op, params=(("offset", offset),), path=path)
        if op in WINDOW_INDICATORS:
            _keys(arg, here, required=("of", "window"))
            window = _integer(arg["window"], here + ".window", MIN_WINDOW[op], MAX_WINDOW)
            child = self.expr(arg["of"], here + ".of", depth + 1)
            return Node(op, operands=(child,), params=(("window", window),), path=path)
        if op == "atr":
            _keys(arg, here, required=("window",))
            window = _integer(arg["window"], here + ".window", MIN_WINDOW[op], MAX_WINDOW)
            return Node(op, params=(("window", window),), path=path)
        if op in BINARY_ARITHMETIC or op in COMPARISONS or op in CROSSES:
            return Node(op, operands=self._list(arg, here, depth, 2, 2), path=path)
        if op in LOGIC:
            return Node(op, operands=self._list(arg, here, depth, 2, MAX_LOGIC_OPERANDS), path=path)
        if op in UNARY_ARITHMETIC or op == "not":
            return Node(op, operands=(self.expr(arg, here, depth + 1),), path=path)
        if op in STATE_TYPES:
            if arg != {} or not isinstance(arg, dict):
                raise DslError(here, "must be an empty object")
            return Node(op, path=path)
        if op == "ref":
            if not isinstance(arg, str) or not NAME_RE.match(arg):
                raise DslError(here, "must be a defined name: lowercase letters, digits and underscores, starting with a letter, at most 32 characters")
            self.refs.append((arg, path))
            return Node(op, params=(("name", arg),), path=path)
        raise DslError(path, f"unknown operator {_show(op)}")

    def _list(self, arg, here, depth, low, high) -> tuple:
        if not isinstance(arg, list):
            raise DslError(here, "must be a JSON array of expressions")
        if len(arg) < low or len(arg) > high:
            count = f"exactly {low}" if low == high else f"{low} to {high}"
            raise DslError(here, f"takes {count} operands, got {len(arg)}")
        return tuple(self.expr(item, f"{here}[{i}]", depth + 1) for i, item in enumerate(arg))


def _refs_in(node: Node, found: set) -> None:
    if node.op == "ref":
        found.add(node.params[0][1])
    for child in node.operands:
        _refs_in(child, found)


# ---- Type and lookback analysis -----------------------------------------------------

# info = (value type "num" or "bool", bar lookback, funding-record lookback, uses funding)


def _analyze(node: Node, named: Dict[str, tuple], limit: bool = True) -> tuple:
    # limit=False still type-checks but defers the lookback limit: a definition only counts
    # against the limit where a strategy root reaches it through a ref.
    op = node.op
    params = dict(node.params)
    if op == "const":
        info = ("num", 0, 0, False)
    elif op == "bar":
        info = ("num", params["offset"], 0, False)
    elif op == "funding_rate":
        info = ("num", 0, params["offset"], True)
    elif op == "ref":
        info = named[params["name"]]
    elif op in STATE_TYPES:
        info = (STATE_TYPES[op], 0, 0, False)
    elif op == "atr":
        info = ("num", params["window"], 0, False)
    else:
        children = [_analyze(child, named, limit) for child in node.operands]
        want = "bool" if op in LOGIC or op == "not" else "num"
        for child, child_info in zip(node.operands, children):
            if child_info[0] != want:
                raise DslError(child.path, f"expected a {want} expression, got a {child_info[0]} expression")
        bars = max(c[1] for c in children)
        funding = max(c[2] for c in children)
        uses_funding = any(c[3] for c in children)
        result = "bool" if op in COMPARISONS or op in CROSSES or op in LOGIC or op == "not" else "num"
        if op in WINDOW_INDICATORS:
            if uses_funding:
                raise DslError(node.path, "funding_rate may only be read directly; it cannot feed an indicator")
            bars += params["window"]
        elif op in CROSSES:
            bars += 1
            if uses_funding:
                funding += 1
        info = (result, bars, funding, uses_funding)
    if limit and info[1] > MAX_WINDOW:
        raise DslError(node.path, f"cumulative lookback of {info[1]} bars exceeds {MAX_WINDOW}")
    if limit and info[2] > MAX_WINDOW:
        raise DslError(node.path, f"cumulative lookback of {info[2]} funding records exceeds {MAX_WINDOW}")
    return info


def _exit_rule(value, path) -> ExitRule:
    if not isinstance(value, dict) or len(value) != 1:
        raise DslError(path, "must be an object with exactly one of percent or atr_multiple")
    ((kind, arg),) = value.items()
    here = f"{path}.{kind}"
    if kind == "percent":
        return ExitRule("percent", _decimal(arg, here, minimum=Decimal(0), maximum=Decimal(100), exclusive_minimum=True))
    if kind == "atr_multiple":
        _keys(arg, here, required=("window", "multiple"))
        window = _integer(arg["window"], here + ".window", MIN_WINDOW["atr"], MAX_WINDOW)
        multiple = _decimal(arg["multiple"], here + ".multiple", minimum=Decimal(0), exclusive_minimum=True)
        return ExitRule("atr_multiple", multiple, window)
    raise DslError(path, f"unknown exit kind {_show(kind)}")


def _sizing(value, path) -> Sizing:
    if not isinstance(value, dict) or len(value) != 1:
        raise DslError(path, "must be an object with exactly one sizing mode")
    ((mode, arg),) = value.items()
    here = f"{path}.{mode}"
    if mode == "fixed_notional":
        return Sizing(mode, _decimal(arg, here, minimum=Decimal(0), exclusive_minimum=True))
    if mode in SIZING_MODES:
        return Sizing(mode, _decimal(arg, here, minimum=Decimal(0), maximum=Decimal(1), exclusive_minimum=True))
    raise DslError(path, f"unknown sizing mode {_show(mode)}")


def _build(doc) -> StrategySpec:
    if not isinstance(doc, dict):
        raise DslError("$", "document must be a JSON object")
    _keys(
        doc,
        "$",
        required=("dsl_version", "name", "stop", "sizing"),
        optional=("define", "entry_long", "entry_short", "exit", "take_profit"),
    )
    version = doc["dsl_version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != DSL_VERSION:
        raise DslError("$.dsl_version", f"unsupported version; only {DSL_VERSION} is supported")
    name = doc["name"]
    if not isinstance(name, str) or not STRATEGY_NAME_RE.match(name):
        raise DslError("$.name", "must be a label of 1 to 64 letters, digits, spaces, dots, dashes or underscores")
    if "entry_long" not in doc and "entry_short" not in doc:
        raise DslError("$", "at least one of entry_long or entry_short is required")

    parser = _Parser()
    define = doc.get("define", {})
    if not isinstance(define, dict):
        raise DslError("$.define", "must be a JSON object mapping names to expressions")
    named_nodes: Dict[str, Node] = {}
    for key, expression in define.items():
        if not NAME_RE.match(key):
            raise DslError("$.define", f"invalid name {_show(key)}: lowercase letters, digits and underscores, starting with a letter, at most 32 characters")
        named_nodes[key] = parser.expr(expression, f"$.define.{key}", 1)
    roots: Dict[str, Optional[Node]] = {}
    for key in ("entry_long", "entry_short", "exit"):
        roots[key] = parser.expr(doc[key], f"$.{key}", 1) if key in doc else None
    stop = _exit_rule(doc["stop"], "$.stop")
    take_profit = _exit_rule(doc["take_profit"], "$.take_profit") if "take_profit" in doc else None
    sizing = _sizing(doc["sizing"], "$.sizing")

    for ref, path in parser.refs:
        if ref not in named_nodes:
            raise DslError(path, f"unknown named expression {_show(ref)}")

    deps = {}
    for key, node in named_nodes.items():
        found: set = set()
        _refs_in(node, found)
        deps[key] = found
    order: List[str] = []
    state: Dict[str, int] = {}

    def visit(key: str, stack: List[str]) -> None:
        if state.get(key) == 2:
            return
        if state.get(key) == 1:
            cycle = stack[stack.index(key):] + [key]
            raise DslError(f"$.define.{key}", "named expressions form a cycle: " + " -> ".join(cycle))
        state[key] = 1
        stack.append(key)
        for dep in sorted(deps[key]):
            visit(dep, stack)
        stack.pop()
        state[key] = 2
        order.append(key)

    for key in sorted(named_nodes):
        visit(key, [])

    infos: Dict[str, tuple] = {}
    for key in order:
        infos[key] = _analyze(named_nodes[key], infos, limit=False)
    # Effective lookback comes only from the roots; ref carries the lookback of everything
    # reachable, so unreferenced definitions never contribute.
    bars = 0
    funding = 0
    for key, node in roots.items():
        if node is None:
            continue
        info = _analyze(node, infos)
        if info[0] != "bool":
            raise DslError(node.path, "must be a bool expression (a comparison or logic operator)")
        bars, funding = max(bars, info[1]), max(funding, info[2])
    for rule in (stop, take_profit):
        if rule is not None and rule.window is not None:
            bars = max(bars, rule.window)

    return StrategySpec(
        dsl_version=version,
        name=name,
        definitions=tuple((key, named_nodes[key]) for key in sorted(named_nodes)),
        entry_long=roots["entry_long"],
        entry_short=roots["entry_short"],
        exit=roots["exit"],
        stop=stop,
        take_profit=take_profit,
        sizing=sizing,
        node_count=parser.nodes,
        bar_lookback=bars,
        funding_lookback=funding,
    )


def parse_strategy(source: Union[str, bytes]) -> StrategySpec:
    """Parse and validate a DSL v1 document. Raises DslError on any violation."""
    return _build(_load(_decode(source)))
