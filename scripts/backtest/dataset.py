"""Offline, verified historical dataset loader for the Stage 1 evaluator.

Contract: docs/STAGE1_DECISIONS.md G-3, G-7, G-8 and sections 1, 3.1, 4 and 5, and
docs/RESEARCH_DATASETS.md. It turns an existing research dataset bundle (`manifest.json`,
`sources.json`, `candles.csv` and optionally `funding.csv`) into the evaluator's immutable
`Bar` and `FundingRecord` observations plus the bundle's identity and provenance.

Offline by construction: it imports only `dataset_core` (the network-free format and
verifier) and `backtest.evaluator`. It makes no network call, starts no child process, reads no
environment variable, loads no exchange SDK, wallet or key, and never trades. Collection stays
in `research_dataset.py`, a separate, explicitly invoked, human-initiated command.

Acceptance: only a bundle that replays offline to byte-identical evidence (internal
consistency) AND whose requested coverage is `complete` is accepted. Anything else raises
`DatasetError` naming the field or path. The requested range is never cropped, and no record
is synthesized, zero-filled or back-filled. Hashes and replay prove internal consistency
only: they do not prove exchange authenticity, independent provenance or tamper-proofing.

The result is data input only. It simulates no order, computes no PnL, fee, slippage or
funding cash flow, produces no verdict, and does not authorize or size a trade. A loaded
dataset is not evidence of future profitability, a Risk PASS or trade approval.
"""
import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

import dataset_core as core
from backtest.evaluator import MAX_BARS, MAX_FUNDING_RECORDS, MAX_MS, Bar, FundingRecord

# Size bounds, consistent with the collector: at most 5000 candle slots (`validate_parameters`),
# one funding record per UTC hour, pages of at most 500 records (`PAGE_SIZE`) and at most 250
# funding requests (`max_pages`), each public response capped at MAX_RESPONSE_BYTES.
MAX_CANDLE_ROWS = 5000
MAX_MANIFEST_BYTES = 1 << 20
MAX_SOURCES_BYTES = 64 << 20
MAX_CANDLES_BYTES = 4 << 20
MAX_FUNDING_BYTES = 32 << 20
FILE_LIMITS = {
    "manifest.json": MAX_MANIFEST_BYTES,
    "sources.json": MAX_SOURCES_BYTES,
    "candles.csv": MAX_CANDLES_BYTES,
    "funding.csv": MAX_FUNDING_BYTES,
}
MAX_EXPONENT = 999_999  # the evaluator's local Decimal context bound
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_INTEGER = re.compile(r"0|[1-9][0-9]*")

LIMITATIONS = (
    "Hashes and replay prove internal consistency only, not exchange authenticity, independent provenance or tamper-proof integrity.",
    "A loaded dataset is evidence input only. It is not evidence of future profitability, a Risk PASS or trade approval.",
    "Candles do not reconstruct intrabar execution, spreads, liquidity or the historical oracle series.",
    "Funding rates alone cannot prove dollar funding costs; the meaning of a funding record's time and its settlement are UNKNOWN (docs/STAGE1_DECISIONS.md 3.1).",
    "Current metadata is not a survivorship-free universe.",
)


class DatasetError(ValueError):
    """The bundle cannot be accepted. `field` names the file, manifest path or row involved."""

    def __init__(self, field: str, message: str):
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


@dataclass(frozen=True)
class FileHash:
    name: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class Provenance:
    """Identity and provenance as recorded by the bundle. Not independently verified."""

    manifest_sha256: str  # SHA-256 of the exact manifest.json bytes read
    files: Tuple[FileHash, ...]  # per-file hashes recomputed from the bytes read, name-sorted
    coin: str  # canonical market name
    dex: Optional[str]
    interval: str
    start_ms: int  # requested range [start_ms, end_ms), end exclusive
    end_ms: int
    as_of_ms: int  # collection time when the request was made
    base_url: str  # recorded source origin
    network: str  # mainnet | testnet | custom
    retrieved_at_utc: Tuple[str, ...]  # per captured request, in request order
    status: str  # always "complete" for an accepted bundle
    candles_expected: int
    candles_observed: int
    funding_requested: bool
    funding_expected: Optional[int]  # None when funding was not requested
    funding_observed: Optional[int]
    duplicates_removed_candles: int
    duplicates_removed_funding: int
    candles_excluded_outside_window: int
    is_delisted: bool
    verification: str  # "internal-consistency-only"
    limitations: Tuple[str, ...]


@dataclass(frozen=True)
class LoadedDataset:
    """Immutable observations for `EvalContext`, with their provenance. Data only."""

    bars: Tuple[Bar, ...]
    funding: Tuple[FundingRecord, ...]  # () with funding_requested False means ABSENT, not zero
    provenance: Provenance


def _decimal(text, field: str) -> Decimal:
    if not isinstance(text, str) or len(text) > 100 or not _DECIMAL.fullmatch(text):
        raise DatasetError(field, "must be a plain decimal string")
    value = Decimal(text)
    if not value.is_finite() or abs(value.adjusted()) > MAX_EXPONENT:
        raise DatasetError(field, "must be a finite decimal within the supported exponent range")
    return value


def _timestamp(text, field: str) -> int:
    if not isinstance(text, str) or len(text) > 20 or not _INTEGER.fullmatch(text):
        raise DatasetError(field, "must be a non-negative integer of UTC milliseconds")
    value = int(text)
    if value > MAX_MS:
        raise DatasetError(field, "must be a non-negative integer of UTC milliseconds")
    return value


def _rows(data: bytes, name: str, fields, max_rows: int):
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise DatasetError(name, "must be UTF-8 text") from None
    if "\r" in text or "\x00" in text:
        raise DatasetError(name, "must use LF line endings and contain no NUL")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader, None)
        if header != list(fields):
            raise DatasetError(f"{name}:1", f"header must be exactly {','.join(fields)}")
        out = []
        for number, row in enumerate(reader, start=2):
            if len(out) >= max_rows:
                raise DatasetError(name, f"has more than {max_rows} data rows")
            if len(row) != len(fields):
                raise DatasetError(f"{name}:{number}", f"must have exactly {len(fields)} columns")
            out.append((number, dict(zip(fields, row))))
    except csv.Error as exc:
        raise DatasetError(name, f"is not valid CSV: {exc}") from None
    return out


def _json(data: bytes, name: str):
    try:
        return json.loads(data)
    except (RecursionError, UnicodeError, ValueError) as exc:
        raise DatasetError(name, f"is not valid JSON: {type(exc).__name__}") from None


def _expect(condition: bool, field: str, message: str) -> None:
    if not condition:
        raise DatasetError(field, message)


def _load_bars(data: bytes, p: dict, expected: int) -> Tuple[Bar, ...]:
    step = core.INTERVALS[p["interval"]]
    rows = _rows(data, "candles.csv", core.CANDLE_FIELDS, MAX_CANDLE_ROWS)
    _expect(len(rows) == expected, "candles.csv", f"has {len(rows)} rows; the requested range needs exactly {expected}")
    bars, previous_close = [], None
    for index, (line, row) in enumerate(rows):
        where = f"candles.csv:{line}"
        open_ms = _timestamp(row["t"], f"{where}:t")
        close_ms = _timestamp(row["T"], f"{where}:T")
        _expect(open_ms % step == 0 and close_ms == open_ms + step - 1, where, "t and T must describe one aligned interval")
        _expect(open_ms == p["start_ms"] + index * step, f"{where}:t", "must be the next requested slot; the range is neither cropped nor reordered")
        _expect(previous_close is None or close_ms > previous_close, f"{where}:T", "must be strictly increasing")
        previous_close = close_ms
        _expect(row["s"] == p["_coin"] and row["i"] == p["interval"], where, "s and i must match the manifest market and interval")
        values = {key: _decimal(row[key], f"{where}:{key}") for key in ("o", "h", "l", "c", "v")}
        for key in ("o", "h", "l", "c"):
            _expect(values[key] > 0, f"{where}:{key}", "price must be positive")
        _expect(values["l"] <= min(values["o"], values["c"]) <= max(values["o"], values["c"]) <= values["h"], where, "OHLC prices are inconsistent")
        _expect(values["v"] >= 0, f"{where}:v", "must be non-negative")
        _expect(_INTEGER.fullmatch(row["n"]) is not None, f"{where}:n", "must be a non-negative integer")
        bars.append(Bar(close_ms, values["o"], values["h"], values["l"], values["c"], values["v"]))
    _expect(bars[-1].close_time_ms == p["end_ms"] - 1, "candles.csv", "last candle must close at end_ms - 1")
    return tuple(bars)


def _load_funding(data: bytes, p: dict, expected: int) -> Tuple[FundingRecord, ...]:
    rows = _rows(data, "funding.csv", core.FUNDING_FIELDS, MAX_FUNDING_RECORDS)
    _expect(len(rows) == expected, "funding.csv", f"has {len(rows)} rows; the requested range needs exactly {expected}")
    records, previous = [], None
    for index, (line, row) in enumerate(rows):
        where = f"funding.csv:{line}"
        time_ms = _timestamp(row["time"], f"{where}:time")
        _expect(p["start_ms"] <= time_ms < p["end_ms"], f"{where}:time", "must lie inside the requested [start, end) range")
        _expect(previous is None or time_ms > previous, f"{where}:time", "must be strictly increasing")
        previous = time_ms
        # Strict collector semantics: exactly one record per requested UTC hour, in order.
        _expect(time_ms // core.HOUR * core.HOUR == p["start_ms"] + index * core.HOUR, f"{where}:time", "must fall in the next requested UTC hour; no hour is missing or doubled")
        _expect(row["coin"] == p["_coin"], f"{where}:coin", "must match the manifest market")
        rate = _decimal(row["fundingRate"], f"{where}:fundingRate")
        _decimal(row["premium"], f"{where}:premium")
        records.append(FundingRecord(time_ms, rate))
    return tuple(records)


def load_dataset(directory, require_funding: bool = False) -> LoadedDataset:
    """Load a verified, complete bundle offline. Raises DatasetError otherwise (fail closed).

    `require_funding` rejects a bundle that did not request funding, so a strategy that reads
    `funding_rate` never silently runs on an absent series.
    """
    try:
        manifest, files = core.read_verified_bundle(directory, FILE_LIMITS)
    except core.BundleError as exc:
        raise DatasetError(exc.field, str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise DatasetError("bundle", f"offline verification failed: {type(exc).__name__}: {exc}") from None

    manifest_bytes = files["manifest.json"]  # byte-identical to json_bytes(manifest), shown by replay
    _expect(isinstance(manifest, dict) and manifest.get("schema_version") == core.SCHEMA_VERSION, "manifest.json.schema_version", "unsupported schema")
    _expect(manifest.get("mode") == "read-only", "manifest.json.mode", "must be read-only")
    result, p = manifest.get("result"), manifest.get("parameters")
    _expect(isinstance(result, dict) and isinstance(p, dict), "manifest.json", "lacks result or parameters")
    _expect(result.get("status") == "complete", "manifest.json.result.status",
            f"is {result.get('status')!r}; only a complete bundle is accepted and the range is never cropped")
    _expect(not result.get("issues"), "manifest.json.result.issues", "must be empty")
    coverage = result.get("coverage")
    _expect(isinstance(coverage, dict) and isinstance(coverage.get("candles"), dict), "manifest.json.result.coverage", "lacks candle coverage")
    market = result.get("market")
    _expect(isinstance(market, dict) and isinstance(market.get("coin"), str), "manifest.json.result.market", "lacks a canonical market")
    for name, entry in (("candles", coverage["candles"]), ("funding", coverage.get("funding"))):
        if entry is not None:
            _expect(entry.get("complete") is True and entry.get("missing_ranges") == [], f"manifest.json.result.coverage.{name}", "must be complete with no missing ranges")
    with_funding = p["with_funding"]
    _expect(with_funding == (coverage.get("funding") is not None) == ("funding.csv" in files), "manifest.json.parameters.with_funding", "disagrees with the funding coverage or files")
    if require_funding and not with_funding:
        raise DatasetError("manifest.json.parameters.with_funding", "funding was not requested for this bundle but is required")
    declared = manifest.get("files")
    _expect(isinstance(declared, dict) and set(declared) == set(files) - {"manifest.json"}, "manifest.json.files", "must list exactly the evidence files")
    for name, entry in declared.items():
        actual = files[name]
        _expect(entry == {"sha256": hashlib.sha256(actual).hexdigest(), "bytes": len(actual)}, f"manifest.json.files.{name}", "hash or size differs from the file read")

    step = core.INTERVALS[p["interval"]]
    expected = (p["end_ms"] - p["start_ms"]) // step
    _expect(0 < expected <= MAX_CANDLE_ROWS and expected <= MAX_BARS, "manifest.json.parameters", "requested range is empty or exceeds the candle bound")
    _expect(coverage["candles"].get("expected") == expected == coverage["candles"].get("observed"), "manifest.json.result.coverage.candles", "counts disagree with the requested range")
    p = dict(p, _coin=market["coin"])
    bars = _load_bars(files["candles.csv"], p, expected)

    funding, expected_funding = (), None
    if with_funding:
        expected_funding = (p["end_ms"] - p["start_ms"]) // core.HOUR
        _expect(expected_funding <= MAX_FUNDING_RECORDS, "manifest.json.parameters",
                f"requests {expected_funding} funding hours; the evaluator accepts at most {MAX_FUNDING_RECORDS}")
        _expect(coverage["funding"].get("expected") == expected_funding == coverage["funding"].get("observed"), "manifest.json.result.coverage.funding", "counts disagree with the requested range")
        funding = _load_funding(files["funding.csv"], p, expected_funding)

    sources = _json(files["sources.json"], "sources.json")
    stamps = tuple(record.get("retrieved_at_utc") for record in sources["requests"])
    _expect(all(isinstance(s, str) for s in stamps), "sources.json.requests", "every request needs a retrieval time")
    duplicates = result.get("duplicates_removed", {})
    _expect(type(market.get("is_delisted")) is bool, "manifest.json.result.market.is_delisted", "must be boolean")
    provenance = Provenance(
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        files=tuple(FileHash(n, hashlib.sha256(files[n]).hexdigest(), len(files[n])) for n in sorted(files)),
        coin=market["coin"], dex=p["dex"], interval=p["interval"],
        start_ms=p["start_ms"], end_ms=p["end_ms"], as_of_ms=p["as_of_ms"],
        base_url=p["base_url"], network=p["network"], retrieved_at_utc=stamps, status="complete",
        candles_expected=expected, candles_observed=len(bars),
        funding_requested=with_funding, funding_expected=expected_funding,
        funding_observed=len(funding) if with_funding else None,
        duplicates_removed_candles=duplicates.get("candles", 0), duplicates_removed_funding=duplicates.get("funding", 0),
        candles_excluded_outside_window=result.get("candles_excluded_outside_window", 0),
        is_delisted=market["is_delisted"],
        verification="internal-consistency-only", limitations=LIMITATIONS,
    )
    return LoadedDataset(bars, funding, provenance)
