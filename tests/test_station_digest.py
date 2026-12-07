"""Outage windows in the station digest (loom#3854): fixtures for the
configured history source, one case per acceptance box."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bus import station, station_digest  # noqa: E402

T0 = 1_800_000_000
SINCE = T0
NOW = T0 + 10_000


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class TestOutageWindows(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "outages.json")

    def history(self, rows):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(rows, fh)
        return self.path

    def lines(self, rows, since=SINCE, now=NOW):
        return station_digest.digest_lines(since, now, path=self.history(rows))

    def test_overlapping_closed_windows_included_with_duration(self):
        lines = self.lines([
            {"start": T0 - 3600, "end": T0 + 1800},
            {"start": iso(T0 + 7200), "end": iso(T0 + 9000)},
        ])
        self.assertEqual(lines[0], "GitHub outages overlapping since the last digest: 2.")
        self.assertIn("(1h 30m)", lines[1])
        self.assertIn("(30m)", lines[2])

    def test_ongoing_window_duration_runs_to_digest_time(self):
        lines = self.lines([
            {"start": T0 + 3600, "end": None},
            {"start": T0 + 7200},
        ], now=T0 + 9000)
        self.assertEqual(lines[0], "GitHub outages overlapping since the last digest: 2.")
        self.assertIn("still open (1h 30m)", lines[1])
        self.assertIn("still open (30m)", lines[2])
        self.assertEqual(station_digest.format_duration(90_000), "1d 1h")

    def test_non_overlapping_windows_excluded(self):
        lines = self.lines([
            {"start": T0 - 7200, "end": T0 - 3600},
            {"start": NOW + 3600, "end": NOW + 7200},
        ])
        self.assertEqual(lines, [])

    def test_empty_history_and_unconfigured_source_say_nothing(self):
        self.assertEqual(self.lines([]), [])
        self.assertEqual(station_digest.digest_lines(SINCE, NOW, env={}), [])

    def test_read_failure_is_reported_not_treated_as_empty(self):
        missing = os.path.join(self.dir.name, "missing.json")
        lines = station_digest.digest_lines(SINCE, NOW, path=missing)
        self.assertEqual(len(lines), 1)
        self.assertIn("could not be read", lines[0])
        self.assertIn("missing.json", lines[0])

    def test_parse_failure_is_reported_not_treated_as_empty(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        lines = station_digest.digest_lines(SINCE, NOW, path=self.path)
        self.assertEqual(len(lines), 1)
        self.assertIn("could not be read", lines[0])
        self.assertIn("does not parse", lines[0])

        lines = self.lines({"windows": []})
        self.assertEqual(len(lines), 1)
        self.assertIn("does not hold a list of windows", lines[0])

        lines = self.lines([{"start": T0 + 10, "end": T0}])
        self.assertEqual(len(lines), 1)
        self.assertIn("ends before it starts", lines[0])

    def test_station_digest_wiring_uses_configured_source(self):
        path = self.history([{"start": T0 + 3600, "end": T0 + 5400}])
        runner = object.__new__(station.Station)
        runner.now = NOW
        with mock.patch.dict(os.environ, {station_digest.HISTORY_ENV: path}):
            wired = runner._digest_outage_lines(SINCE)
        self.assertEqual(wired, station_digest.digest_lines(SINCE, NOW, path=path))
        self.assertIn("(30m)", wired[1])


if __name__ == "__main__":
    unittest.main()
