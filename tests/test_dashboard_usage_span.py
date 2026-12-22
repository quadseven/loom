"""`span` writes a duration in its two largest units."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard import usage


class SpanTest(unittest.TestCase):
    def test_under_a_minute_reads_under_1m(self):
        self.assertEqual(usage.span(-5), "under 1m")
        self.assertEqual(usage.span(0), "under 1m")
        self.assertEqual(usage.span(59), "under 1m")

    def test_minutes_only(self):
        self.assertEqual(usage.span(60), "1m")
        self.assertEqual(usage.span(3599), "59m")

    def test_hours_and_minutes(self):
        self.assertEqual(usage.span(3600), "1h 0m")
        self.assertEqual(usage.span(3660), "1h 1m")
        self.assertEqual(usage.span(86399), "23h 59m")

    def test_days_and_hours(self):
        self.assertEqual(usage.span(86400), "1d 0h")
        self.assertEqual(usage.span(540000), "6d 6h")


if __name__ == "__main__":
    unittest.main()
