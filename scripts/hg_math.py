"""Shared stdlib-only Decimal helpers extracted from stop_cost.py (behavior unchanged)."""
from __future__ import annotations

import argparse
from decimal import ROUND_DOWN, Decimal, DecimalException


def lot(sz_decimals: int) -> Decimal:
    return Decimal(1).scaleb(-sz_decimals)


def round_down(size: Decimal, sz_decimals: int) -> Decimal:
    return size.quantize(lot(sz_decimals), rounding=ROUND_DOWN)


def number(name: str, allow_zero: bool = False):
    def parse(text: str) -> Decimal:
        try:
            value = Decimal(text)
        except DecimalException:
            raise argparse.ArgumentTypeError(f"{name} must be a number")
        if not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
            raise argparse.ArgumentTypeError(f"{name} must be finite and {'nonnegative' if allow_zero else 'positive'}")
        return value
    return parse
