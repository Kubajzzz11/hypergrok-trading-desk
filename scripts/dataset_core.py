"""Network-free core of the research dataset format: validation, normalization and offline verification.

Shared by the collector CLI (`research_dataset.py`, which adds the only network code) and the
offline Stage 1 loader (`backtest/dataset.py`). This module imports no network, subprocess or
exchange code, reads no environment variables and never signs or trades. It imports no `urllib`
at all; the recorded source origin is parsed with a strict regular expression.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
import re
import stat
from decimal import Decimal, InvalidOperation

HOUR = 3_600_000
INTERVALS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
             "30m": 1_800_000, "1h": HOUR, "2h": 2 * HOUR, "4h": 4 * HOUR,
             "8h": 8 * HOUR, "12h": 12 * HOUR, "1d": 24 * HOUR}
CANDLE_FIELDS = ("t", "T", "s", "i", "o", "h", "l", "c", "v", "n")
FUNDING_FIELDS = ("time", "coin", "fundingRate", "premium")
SCHEMA_VERSION = 1
PAGE_SIZE = 500
MAX_RESPONSE_BYTES = 10_000_000


class SourceError(ValueError):
    pass


MAINNET = "https://api.hyperliquid.xyz"
TESTNET = "https://api.hyperliquid-testnet.xyz"


def network_label(base_url):
    return "mainnet" if base_url == MAINNET else "testnet" if base_url == TESTNET else "custom"


# Strict origin grammar parsed by hand so this module imports no urllib at all (G-8).
_ORIGIN = re.compile(r"(?P<scheme>https?)://(?P<host>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
                     r"|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[0-9]{1,5}))?", re.IGNORECASE | re.ASCII)


def normalize_origin(base):
    """Return (origin, network label) for an HTTP(S) origin, or raise ValueError. No I/O."""
    base = (base or MAINNET).rstrip("/")  # an empty origin means the default, as in cli_contract
    match = _ORIGIN.fullmatch(base) if isinstance(base, str) else None
    if not match or (match["port"] is not None and int(match["port"]) > 65535):
        raise ValueError("base-url must be an HTTP(S) origin without credentials, path, query or fragment")
    scheme, host, port = match["scheme"].lower(), match["host"].lower(), match["port"]
    # Host and scheme are case-insensitive; the default HTTPS port is implicit.
    if scheme == "https" and port in (None, "443"):
        for official in (MAINNET, TESTNET):
            if host == official[len("https://"):]:
                return official, network_label(official)
    return base, network_label(base)


def integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def number(value, name, positive=False, nonnegative=False):
    if not isinstance(value, str) or len(value) > 100:
        raise ValueError(f"{name} must be a decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not numeric") from exc
    if not result.is_finite() or (positive and result <= 0) or (nonnegative and result < 0):
        raise ValueError(f"{name} has an invalid numeric value")
    return result


def validate_parameters(p):
    if not isinstance(p, dict) or set(p) != {"coin", "dex", "interval", "start_ms", "end_ms", "as_of_ms", "with_funding", "max_pages", "base_url", "network"}:
        raise ValueError("dataset parameters have an unexpected shape")
    coin, dex = p["coin"], p["dex"]
    if not isinstance(coin, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)?", coin):
        raise ValueError("coin must name a perpetual market, optionally prefixed with its DEX")
    if dex is not None and (not isinstance(dex, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", dex)):
        raise ValueError("dex must be a lowercase DEX name")
    if ":" in coin and coin.split(":")[0] != dex:
        raise ValueError("coin prefix and dex must match")
    if p["interval"] not in INTERVALS:
        raise ValueError("unsupported fixed candle interval")
    start, end = integer(p["start_ms"], "start_ms"), integer(p["end_ms"], "end_ms")
    as_of = integer(p["as_of_ms"], "as_of_ms")
    step = INTERVALS[p["interval"]]
    if start >= end or start % step or end % step:
        raise ValueError("start and end must be increasing UTC candle boundaries; end is exclusive")
    if end > as_of:
        raise ValueError("end must exclude the current unfinished candle and cannot be in the future")
    if (end - start) // step > 5000:
        raise ValueError("request at most 5000 candles; the API retains only the most recent 5000")
    if type(p["with_funding"]) is not bool:
        raise ValueError("with_funding must be a boolean")
    if p["with_funding"] and (start % HOUR or end % HOUR):
        raise ValueError("with-funding requires UTC hour boundaries")
    if type(p["max_pages"]) is not int or not 1 <= p["max_pages"] <= 250:
        raise ValueError("max-pages must be between 1 and 250")
    if not isinstance(p["base_url"], str) or not isinstance(p["network"], str):
        raise ValueError("source origin and network must be strings")
    # Use the same origin validation as the other read-only tools, without CLI side effects.
    base, network = normalize_origin(p["base_url"])
    if base != p["base_url"] or network != p["network"]:
        raise ValueError("source origin and network label disagree")


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def csv_bytes(rows, fields):
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ReplayReader:
    """Consumes only captured responses, and enforces the same request sequence."""
    def __init__(self, records):
        if not isinstance(records, list):
            raise ValueError("sources requests must be a list")
        self.records, self.index = records, 0

    def __call__(self, payload):
        if self.index >= len(self.records):
            raise ValueError("captured request sequence ended early")
        record = self.records[self.index]
        self.index += 1
        if not isinstance(record, dict) or record.get("request") != payload:
            raise ValueError("captured request differs from the required request")
        if ("response" in record) == ("error" in record):
            raise ValueError("captured request must contain either response or error")
        if not isinstance(record.get("retrieved_at_utc"), str):
            raise ValueError("captured request lacks retrieval time")
        if "error" in record:
            if not isinstance(record["error"], str):
                raise ValueError("captured error must be text")
            raise SourceError(record["error"])
        return record["response"]

def resolve_market(meta, p):
    universe = meta.get("universe") if isinstance(meta, dict) else None
    if not isinstance(universe, list) or not all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in universe):
        raise ValueError("meta must contain a named perpetual universe")
    target = f'{p["dex"]}:{p["coin"]}' if p["dex"] and ":" not in p["coin"] else p["coin"]
    matches = [x for x in universe if x["name"].casefold() == target.casefold()]
    if len(matches) != 1:
        raise ValueError("coin is not a unique market in the selected perpetual universe")
    asset = matches[0]
    if p["dex"] and not asset["name"].startswith(p["dex"] + ":"):
        raise ValueError("market does not belong to the selected DEX")
    if type(asset.get("isDelisted", False)) is not bool:
        raise ValueError("isDelisted must be boolean")
    return {"coin": asset["name"], "dex": p["dex"], "is_delisted": asset.get("isDelisted", False)}


def candle(row, coin, interval):
    if not isinstance(row, dict) or not all(k in row for k in CANDLE_FIELDS):
        raise ValueError("candle is missing required fields")
    if row["s"] != coin or row["i"] != interval:
        raise ValueError("candle coin or interval differs from the request")
    t, end = integer(row["t"], "candle t"), integer(row["T"], "candle T")
    step = INTERVALS[interval]
    if t % step or end != t + step - 1:
        raise ValueError("candle times do not describe one aligned interval")
    o, h, low, c = [number(row[k], k, positive=True) for k in ("o", "h", "l", "c")]
    if not low <= min(o, c) <= max(o, c) <= h:
        raise ValueError("candle OHLC prices are inconsistent")
    number(row["v"], "volume", nonnegative=True)
    integer(row["n"], "trade count")
    return {k: row[k] for k in CANDLE_FIELDS}


def funding_row(row, coin):
    if not isinstance(row, dict) or not all(k in row for k in FUNDING_FIELDS):
        raise ValueError("funding record is missing required fields")
    if row["coin"] != coin:
        raise ValueError("funding coin differs from the request")
    integer(row["time"], "funding time")
    number(row["fundingRate"], "fundingRate")
    number(row["premium"], "premium")
    return {k: row[k] for k in FUNDING_FIELDS}


def insert_unique(rows, row, key):
    stamp = row[key]
    if stamp in rows:
        if rows[stamp] != row:
            raise ValueError(f"conflicting records at {key}={stamp}")
        return 1
    rows[stamp] = row
    return 0


def coverage(rows, start, end, step):
    """Ranges describe missing slots, not guesses about why they are missing."""
    missing, pending = [], None
    for stamp in range(start, end, step):
        if stamp not in rows and pending is None:
            pending = stamp
        elif stamp in rows and pending is not None:
            missing.append({"start_ms": pending, "end_ms": stamp, "count": (stamp - pending) // step})
            pending = None
    if pending is not None:
        missing.append({"start_ms": pending, "end_ms": end, "count": (end - pending) // step})
    return {"expected": (end - start) // step, "observed": len(rows), "missing_ranges": missing,
            "complete": not missing, "first_ms": min(rows) if rows else None, "last_ms": max(rows) if rows else None}


def collect(p, read):
    """One bounded collection algorithm for both live reads and offline replay."""
    validate_parameters(p)
    candles, funding = {}, {}
    result = {"status": "complete", "market": None, "issues": [], "duplicates_removed": {"candles": 0, "funding": 0},
              "candles_excluded_outside_window": 0}
    start, end = p["start_ms"], p["end_ms"]
    try:
        meta_request = {"type": "meta"}
        if p["dex"]:
            meta_request["dex"] = p["dex"]
        result["market"] = resolve_market(read(meta_request), p)
        coin = result["market"]["coin"]
        batch = read({"type": "candleSnapshot", "req": {"coin": coin, "interval": p["interval"], "startTime": start, "endTime": end - 1}})
        if not isinstance(batch, list) or len(batch) > 10_002:
            raise ValueError("candleSnapshot must return a bounded list")
        for item in batch:
            row = candle(item, coin, p["interval"])
            if not start <= row["t"] < end or row["T"] >= p["as_of_ms"]:
                result["candles_excluded_outside_window"] += 1
                continue
            result["duplicates_removed"]["candles"] += insert_unique(candles, row, "t")
        if p["with_funding"]:
            cursor = start
            hours = {}
            for page in range(p["max_pages"]):
                batch = read({"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": end - 1})
                if not isinstance(batch, list) or len(batch) > PAGE_SIZE:
                    raise ValueError("fundingHistory must return at most 500 records")
                latest = cursor
                for item in batch:
                    row = funding_row(item, coin)
                    stamp = row["time"]
                    if not cursor <= stamp < end:
                        raise ValueError("funding time is outside the requested page")
                    bucket = stamp // HOUR * HOUR
                    if bucket in hours and hours[bucket] != stamp:
                        raise ValueError("multiple distinct funding records in one UTC hour")
                    hours[bucket] = stamp
                    result["duplicates_removed"]["funding"] += insert_unique(funding, row, "time")
                    latest = max(latest, stamp)
                if len(batch) < PAGE_SIZE:
                    break
                if latest <= cursor:
                    raise ValueError("funding pagination made no timestamp progress")
                cursor = latest  # Inclusive overlap preserves the exact exchange timestamp.
            else:
                result["issues"].append("funding request budget exhausted; final page may be truncated")
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        result["status"] = "unavailable"
        result["issues"].append(str(exc))
    result["coverage"] = {"candles": coverage(candles, start, end, INTERVALS[p["interval"]]),
                          "funding": coverage({t // HOUR * HOUR for t in funding}, start, end, HOUR) if p["with_funding"] else None}
    if result["status"] != "unavailable" and (result["issues"] or any(c and not c["complete"] for c in result["coverage"].values())):
        result["status"] = "incomplete"
    return result, [candles[t] for t in sorted(candles)], [funding[t] for t in sorted(funding)]


def bundle_content(p, records, result, candles, funding):
    files = {"sources.json": json_bytes({"schema_version": SCHEMA_VERSION, "parameters": p, "requests": records}),
             "candles.csv": csv_bytes(candles, CANDLE_FIELDS)}
    if p["with_funding"]:
        files["funding.csv"] = csv_bytes(funding, FUNDING_FIELDS)
    manifest = {"schema_version": SCHEMA_VERSION, "mode": "read-only", "parameters": p, "result": result,
                "files": {name: {"sha256": digest(data), "bytes": len(data)} for name, data in files.items()},
                "limitations": ["Hashes prove local consistency, not exchange authenticity or an unchanged provider history.",
                                "Complete coverage is not strategy validation, Risk PASS, approval, or execution readiness.",
                                "Funding rates alone cannot prove dollar funding costs without historical oracle prices and position sizes.",
                                "Current metadata is not a survivorship-free universe; absent markets remain unavailable."]}
    files["manifest.json"] = json_bytes(manifest)
    return manifest, files



class BundleError(ValueError):
    """A bundle failed offline verification. `field` names the file or manifest path involved."""

    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


BUNDLE_FILES = ("sources.json", "manifest.json", "candles.csv", "funding.csv")


def read_regular_file(directory, name, limits=None):
    """Read one fixed-name bundle file once. Symlinks and non-regular files are refused.

    `limits` maps file name to a maximum byte size; a larger file is rejected without being
    read in full. The default (None) applies no size bound, as the collector's verifier did.
    """
    path = directory / name
    try:
        info = path.lstat()
    except OSError as exc:
        raise BundleError(name, f"bundle file cannot be read: {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise BundleError(name, f"bundle file must not be a symlink: {name}")
    if not stat.S_ISREG(info.st_mode):
        raise BundleError(name, f"bundle file must be a regular file: {name}")
    limit = None if limits is None else limits.get(name)
    if limit is not None and info.st_size > limit:
        raise BundleError(name, f"bundle file exceeds its {limit}-byte limit: {name}")
    try:
        with path.open("rb") as handle:
            data = handle.read() if limit is None else handle.read(limit + 1)
    except OSError as exc:
        raise BundleError(name, f"bundle file cannot be read: {name}: {type(exc).__name__}") from exc
    if limit is not None and len(data) > limit:
        raise BundleError(name, f"bundle file exceeds its {limit}-byte limit: {name}")
    return data


def read_verified_bundle(directory, limits=None):
    """Verify a bundle offline by replaying its captured requests; return (manifest, files).

    `files` maps each fixed file name to the exact bytes that were read and found equal to the
    replayed evidence. Each file is read once. Verification proves internal consistency only.
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise BundleError("directory", "bundle directory does not exist")
    # Fixed names only; never follow a manifest-supplied path or execute captured code.
    for name in BUNDLE_FILES:
        if (directory / name).is_symlink():
            raise BundleError(name, f"bundle file must not be a symlink: {name}")
    try:
        sources = json.loads(read_regular_file(directory, "sources.json", limits))
    except (RecursionError, UnicodeError, ValueError) as exc:
        if isinstance(exc, BundleError):
            raise
        raise BundleError("sources.json", f"sources.json is not valid JSON: {type(exc).__name__}") from exc
    if not isinstance(sources, dict) or sources.get("schema_version") != SCHEMA_VERSION:
        raise BundleError("sources.json.schema_version", "unsupported sources schema")
    if "requests" not in sources or "parameters" not in sources:
        raise BundleError("sources.json", "sources.json lacks its requests or parameters")
    try:
        replay = ReplayReader(sources["requests"])
        p = sources["parameters"]
        result, candles, funding = collect(p, replay)
    except BundleError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise BundleError("sources.json", f"sources.json contains invalid replay data: {type(exc).__name__}: {exc}") from exc
    if replay.index != len(replay.records):
        raise BundleError("sources.json.requests", "bundle contains unused requests")
    manifest, expected = bundle_content(p, replay.records, result, candles, funding)
    names = set()
    for entry in directory.iterdir():
        names.add(entry.name)
        if len(names) > len(BUNDLE_FILES):  # Bound the listing of a hostile directory.
            break
    if names != set(expected):
        raise BundleError("directory", "bundle file inventory differs from the expected evidence files")
    for name, content in expected.items():
        if read_regular_file(directory, name, limits) != content:
            raise BundleError(name, f"bundle differs from replayed evidence: {name}")
    return manifest, expected


def verify_bundle(directory):
    return read_verified_bundle(directory)[0]
