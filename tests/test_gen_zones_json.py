"""Regression tests for certified-length parsing in the zone generator."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gen_zones_json  # noqa: E402


class ParseCertifiedLengthTests(unittest.TestCase):
    """Cover valid certified lengths and geometry fallback behavior."""

    def test_parses_space_grouped_thousands(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри 35 860", 35_800
            ),
            35_860,
        )

    def test_zero_uses_geometry_fallback(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри   0", 12_345
            ),
            12_345,
        )

    def test_parses_existing_integer_with_trailing_whitespace(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри   13212    ", 13_000
            ),
            13_212,
        )

    def test_parses_decimal_comma(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри 1234,6", 1_200
            ),
            1_235,
        )

    def test_no_match_uses_geometry_fallback(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length("Няма посочена дължина", 987.6),
            988,
        )

    def test_parses_nbsp_grouped_thousands(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри 35\u00a0860", 35_800
            ),
            35_860,
        )

    def test_parses_narrow_nbsp_grouped_thousands(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри 35\u202f860", 35_800
            ),
            35_860,
        )

    def test_rejects_implausible_certified_length(self):
        self.assertEqual(
            gen_zones_json.parse_certified_length(
                "Дължина на участъка в метри 400", 12_345
            ),
            12_345,
        )


if __name__ == "__main__":
    unittest.main()
