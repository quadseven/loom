import unittest
from datetime import datetime, timezone
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bus import claim_referee

def format_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

class TestClaimWaitDay(unittest.TestCase):
    def test_a_bare_date_with_utc_is_its_last_second(self):
        ts = claim_referee.parse_until("2026-12-09 UTC")
        self.assertEqual(format_ts(ts), "2026-12-09T23:59:59Z")

    def test_a_bare_date_with_z_or_gmt_is_its_last_second(self):
        self.assertEqual(format_ts(claim_referee.parse_until("2026-12-09Z")), "2026-12-09T23:59:59Z")
        self.assertEqual(format_ts(claim_referee.parse_until("2026-12-09 GMT")), "2026-12-09T23:59:59Z")
        self.assertEqual(format_ts(claim_referee.parse_until("2026-12-09 utc")), "2026-12-09T23:59:59Z")

    def test_a_wait_line_until_a_utc_date_holds_all_day(self):
        times = claim_referee.stated_times("Waiting: on the vendor reply until 2026-12-09 UTC")
        formatted = [format_ts(t) for t in times]
        self.assertEqual(formatted, ["2026-12-09T23:59:59Z"])

    def test_times_and_bare_dates_keep_their_meaning(self):
        self.assertEqual(format_ts(claim_referee.parse_until("2026-12-09")), "2026-12-09T23:59:59Z")
        self.assertIsNone(claim_referee.parse_until("tomorrow"))
        self.assertIsNone(claim_referee.parse_until("junk"))
