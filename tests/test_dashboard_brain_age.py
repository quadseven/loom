"""The brain dashboard ages a count of one as singular.

`dashboard.brain_view._age` renders the age on each factory incident, each
brain card and each lane heartbeat. A count of one reads `1 minute ago`,
`1 hour ago` and `1 day ago`; other counts stay plural, and a time the
function cannot read stays `time unavailable`.
"""
import unittest
from datetime import datetime, timezone

from dashboard import brain_view

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


class BrainAgeTest(unittest.TestCase):
    def test_one_minute_is_singular(self):
        self.assertEqual(brain_view._age("2026-12-09T11:59:00Z", NOW), "1 minute ago")

    def test_one_hour_is_singular(self):
        self.assertEqual(brain_view._age("2026-12-09T11:00:00Z", NOW), "1 hour ago")

    def test_one_day_is_singular(self):
        self.assertEqual(brain_view._age("2026-12-08T12:00:00Z", NOW), "1 day ago")

    def test_other_counts_stay_plural(self):
        self.assertEqual(brain_view._age("2026-12-09T11:58:00Z", NOW), "2 minutes ago")
        self.assertEqual(brain_view._age("2026-12-09T10:00:00Z", NOW), "2 hours ago")
        self.assertEqual(brain_view._age("2026-12-07T12:00:00Z", NOW), "2 days ago")
        self.assertEqual(brain_view._age("2026-12-09T11:59:30Z", NOW), "0 minutes ago")

    def test_an_unreadable_time_is_unavailable(self):
        for value in (None, "", "junk"):
            self.assertEqual(brain_view._age(value, NOW), "time unavailable")


if __name__ == "__main__":
    unittest.main()
