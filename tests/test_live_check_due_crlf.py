"""The due date when a body was saved with Windows line endings."""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import live_check_due as due  # noqa: E402

LABELLED = datetime(2026, 12, 1, tzinfo=timezone.utc)


class CrlfDueDate(unittest.TestCase):
    def test_a_body_with_windows_line_ends_keeps_its_due_date(self):
        want = datetime(2026, 12, 20, tzinfo=timezone.utc)
        self.assertEqual(due.due_date("Live check due: 2026-12-20\r\nmore", LABELLED), want)
        self.assertEqual(due.due_date("intro\r\nLive check due: 2026-12-20\r\n", LABELLED), want)

    def test_a_crlf_due_line_is_not_overdue_before_its_date(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        rows = [(due.due_date("Live check due: 2026-12-20\r\n", LABELLED), {"number": 1})]
        self.assertEqual(due.overdue(rows, now), [])

    def test_lines_with_unix_endings_or_a_bullet_keep_their_reading(self):
        want = datetime(2026, 12, 20, tzinfo=timezone.utc)
        self.assertEqual(due.due_date("Live check due: 2026-12-20", LABELLED), want)
        self.assertEqual(due.due_date("x\nLive check due: 2026-12-20\nmore", LABELLED), want)
        self.assertEqual(due.due_date("- Live check due: 2026-12-20", LABELLED), want)
        self.assertEqual(due.due_date("", LABELLED), LABELLED + timedelta(days=due.LIVE_CHECK_DAYS))


if __name__ == "__main__":
    unittest.main()
