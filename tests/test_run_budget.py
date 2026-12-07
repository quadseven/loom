"""The brief's per-run budget: minutes and page fetches (bus/run_budget.py)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bus import run_budget  # noqa: E402


class ParseTest(unittest.TestCase):
    def test_parses_minutes_and_fetches(self):
        self.assertEqual(run_budget.parse("45m 40f"), (45, 40))
        self.assertEqual(run_budget.parse(" 2m 3f "), (2, 3))

    def test_refuses_anything_else(self):
        for value in ("", "45", "45m", "40f", "0m 40f", "45m 0f", "45 m 40 f",
                      "-1m 40f", "45m 40f x", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_budget.parse(value)


class OverTest(unittest.TestCase):
    def test_under_both_budgets_is_no_reason(self):
        self.assertIsNone(run_budget.over(45, 2699, 40, 40))

    def test_minutes_reached_names_the_minute_budget(self):
        why = run_budget.over(45, 2700, 40, 1)
        self.assertIsNotNone(why)
        self.assertIn("45 minute budget", why)

    def test_fetches_over_names_the_fetch_budget(self):
        why = run_budget.over(45, 60, 40, 41)
        self.assertIsNotNone(why)
        self.assertIn("41 page fetches of its 40 fetch budget", why)

    def test_both_spent_names_both(self):
        why = run_budget.over(2, 120, 3, 4)
        self.assertIn("2 minute budget", why)
        self.assertIn("4 page fetches of its 3 fetch budget", why)

    def test_a_zero_budget_is_off(self):
        self.assertIsNone(run_budget.over(0, 99999, 0, 99999))


class CountFetchesTest(unittest.TestCase):
    def test_counts_non_blank_lines_and_a_missing_log_is_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "fetch.log")
            self.assertEqual(run_budget.count_fetches(path), 0)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("https://example.com 200\n\nhttps://example.org 404\n")
            self.assertEqual(run_budget.count_fetches(path), 2)


if __name__ == "__main__":
    unittest.main()
