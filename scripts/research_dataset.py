#!/usr/bin/env python3
"""Collect and verify public Hyperliquid research datasets; never signs or trades."""
from __future__ import annotations

from http.client import HTTPException
import json
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
import re

from cli_contract import ReadOnlyParser, add_network_arguments, emit_error, network_settings
# The network-free format, validation and offline verification live in dataset_core so the
# offline backtest loader can import them without this module's network imports.
from dataset_core import (  # noqa: F401
    CANDLE_FIELDS, FUNDING_FIELDS, HOUR, INTERVALS, MAX_RESPONSE_BYTES, PAGE_SIZE, SCHEMA_VERSION,
    ReplayReader, SourceError, bundle_content, candle, collect, coverage, csv_bytes, digest,
    funding_row, insert_unique, integer, json_bytes, number, resolve_market, validate_parameters,
    verify_bundle,
)


def utc(ms=None):
    value = datetime.now(timezone.utc) if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise ValueError("times must use UTC YYYY-MM-DDTHH:MM:SSZ")
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) * 1000


class PublicReader:
    """Paced public reads with the exact decoded response and request retained."""
    def __init__(self, base_url, timeout):
        self.base_url, self.timeout = base_url, timeout
        self.records = []
        self.last_request = None

    def __call__(self, payload):
        if self.last_request is not None:
            time.sleep(max(0, 3 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        record = {"request": payload}
        self.records.append(record)
        request = urllib.request.Request(self.base_url + "/info", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "hypergrok-research-dataset/1"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("public response exceeded 10 MB")
            result = json.loads(raw)
            # Reject non-standard JSON numeric values even if hidden in unused metadata.
            json_bytes(result)
        except (OSError, ValueError, HTTPException) as exc:
            status = ""
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                status = f" {exc.code}"
            record["retrieved_at_utc"] = utc()
            record["error"] = f"{type(exc).__name__}{status}: public /info read failed; no retry attempted"
            raise SourceError(record["error"]) from exc
        record["retrieved_at_utc"] = utc()
        record["response"] = result
        return result


def schema():
    return {"schema_version": SCHEMA_VERSION, "command": "research_dataset", "mode": "read-only",
            "network_access": "Paced public POST /info: meta, candleSnapshot, fundingHistory only; none for --schema or --verify",
            "intervals": list(INTERVALS), "window": "Explicit UTC [start,end), aligned closed candles, at most 5000 bars; funding requires whole hours",
            "files": ["manifest.json", "sources.json", "candles.csv", "funding.csv (only with --with-funding)"],
            "status": "complete | incomplete | unavailable; coverage is assessed for the exact requested window",
            "exit_codes": {"0": "complete dataset; for --verify also verified local consistency", "1": "incomplete, unavailable, output failure or failed verification", "2": "invalid arguments"},
            "success": "manifest with parameters, result (status, market, issues, coverage, duplicates), file SHA-256 and sizes, limitations",
            "error": {"schema_version": 1, "mode": "read-only", "error": {"code": "invalid_arguments | output_unavailable | verification_failed", "message": "string"}}}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = ReadOnlyParser(description=__doc__, machine_readable="--json" in argv)
    parser.add_argument("--coin")
    parser.add_argument("--dex")
    parser.add_argument("--interval", choices=INTERVALS)
    parser.add_argument("--start", help="UTC YYYY-MM-DDTHH:MM:SSZ, inclusive")
    parser.add_argument("--end", help="UTC YYYY-MM-DDTHH:MM:SSZ, exclusive, closed candles only")
    parser.add_argument("--with-funding", action="store_true")
    parser.add_argument("--max-pages", type=int, default=100, help="funding request budget (1..250)")
    parser.add_argument("--output", type=Path, help="new bundle directory; existing paths are never overwritten")
    parser.add_argument("--verify", type=Path, help="verify a saved bundle offline by replaying its captured requests")
    parser.add_argument("--json", action="store_true")
    add_network_arguments(parser)
    args = parser.parse_args(argv)
    if args.schema:
        print(json.dumps(schema(), indent=2, sort_keys=True))
        return 0
    if args.verify:
        allowed = {"--verify", "--json"}
        if any(token.startswith("--") and token.split("=")[0] not in allowed for token in argv):
            parser.error("--verify accepts only --json; it uses the bundle's captured parameters")
        try:
            manifest = verify_bundle(args.verify)
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
            if args.json:
                emit_error("verification_failed", str(exc))
            else:
                print(f"Dataset verification failed: {exc}", file=sys.stderr)
            return 1
        output = {"schema_version": SCHEMA_VERSION, "mode": "read-only", "verification": "verified", "manifest": manifest}
        print(json.dumps(output, indent=2, sort_keys=True) if args.json else f'Verified local evidence: {args.verify} | {manifest["result"]["status"]}')
        return 0 if manifest["result"]["status"] == "complete" else 1
    missing = [f"--{name}" for name in ("coin", "interval", "start", "end", "output") if getattr(args, name) is None]
    if missing:
        parser.error(f"required for collection: {', '.join(missing)}")
    base, network = network_settings(args, parser)
    try:
        p = {"coin": args.coin, "dex": args.dex or (args.coin.split(":")[0] if ":" in args.coin else None),
             "interval": args.interval, "start_ms": parse_utc(args.start), "end_ms": parse_utc(args.end),
             "as_of_ms": int(time.time() * 1000), "with_funding": args.with_funding, "max_pages": args.max_pages,
             "base_url": base, "network": network}
        validate_parameters(p)
    except (ValueError, TypeError, OverflowError) as exc:
        parser.error(str(exc))
    # Reserve the destination before any reads; concurrent collectors cannot overwrite one another.
    try:
        args.output.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        parser.error(f"output must be a new writable directory: {exc}")
    reader = PublicReader(base, args.timeout)
    result, candles, funding = collect(p, reader)
    manifest, files = bundle_content(p, reader.records, result, candles, funding)
    try:
        # The manifest is the completion marker, written last. Interruptions leave no valid bundle.
        for name, data in files.items():
            with (args.output / name).open("xb") as handle:
                handle.write(data)
    except OSError as exc:
        if args.json:
            emit_error("output_unavailable", str(exc))
        else:
            print(f"Dataset output unavailable: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        counts = result["coverage"]
        print(f'Dataset {result["status"]}: {args.output}\nCandles: {counts["candles"]["observed"]}/{counts["candles"]["expected"]}')
        if counts["funding"]:
            print(f'Funding hours: {counts["funding"]["observed"]}/{counts["funding"]["expected"]}')
        for issue in result["issues"]:
            print(f"{'Unavailable' if result['status'] == 'unavailable' else 'Incomplete'}: {issue}")
        print("Inspect manifest.json for missing ranges and limitations; local integrity is not a trading approval.")
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
