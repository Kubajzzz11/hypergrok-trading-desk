import argparse
import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hg_math import lot, number, round_down  # noqa: E402


class LotTests(unittest.TestCase):
    def test_lot_values(self):
        self.assertEqual(lot(0), Decimal("1"))
        self.assertEqual(lot(1), Decimal("0.1"))
        self.assertEqual(lot(4), Decimal("0.0001"))

    def test_lot_exponent(self):
        self.assertEqual(lot(3).as_tuple().exponent, -3)


class RoundDownTests(unittest.TestCase):
    def test_rounds_down_not_nearest(self):
        self.assertEqual(round_down(Decimal("1.999"), 2), Decimal("1.99"))
        self.assertEqual(round_down(Decimal("0.0599"), 2), Decimal("0.05"))

    def test_exact_lot_boundary_unchanged(self):
        self.assertEqual(round_down(Decimal("1.25"), 2), Decimal("1.25"))

    def test_below_one_lot_is_zero(self):
        self.assertEqual(round_down(Decimal("0.0009"), 3), Decimal("0.000"))

    def test_zero_decimals(self):
        self.assertEqual(round_down(Decimal("12.9"), 0), Decimal("12"))

    def test_result_on_grid_with_exponent(self):
        self.assertEqual(round_down(Decimal("3.14159"), 3).as_tuple().exponent, -3)


class NumberTests(unittest.TestCase):
    def test_positive_accepts(self):
        self.assertEqual(number("x")("1.5"), Decimal("1.5"))

    def test_positive_rejects_zero_and_negative(self):
        for text in ("0", "-1"):
            with self.assertRaises(argparse.ArgumentTypeError) as ctx:
                number("x")(text)
            self.assertEqual(str(ctx.exception), "x must be finite and positive")

    def test_nonnegative_allows_zero_rejects_negative(self):
        self.assertEqual(number("x", allow_zero=True)("0"), Decimal("0"))
        with self.assertRaises(argparse.ArgumentTypeError) as ctx:
            number("x", allow_zero=True)("-0.1")
        self.assertEqual(str(ctx.exception), "x must be finite and nonnegative")

    def test_non_finite_rejected(self):
        for text in ("NaN", "Infinity", "-Infinity"):
            with self.assertRaises(argparse.ArgumentTypeError):
                number("x", allow_zero=True)(text)

    def test_non_number_message(self):
        with self.assertRaises(argparse.ArgumentTypeError) as ctx:
            number("size")("abc")
        self.assertEqual(str(ctx.exception), "size must be a number")


if __name__ == "__main__":
    unittest.main()
