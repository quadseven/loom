"""The container start the base-check probe compares a failed probe with (loom#3757)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import incident_probe  # noqa: E402


def fake_proc(root, stat, pid1):
    os.makedirs(os.path.join(root, "1"))
    if stat is not None:
        with open(os.path.join(root, "stat"), "w", encoding="ascii") as fh:
            fh.write(stat)
    if pid1 is not None:
        with open(os.path.join(root, "1", "stat"), "w", encoding="ascii") as fh:
            fh.write(pid1)


# PID 1 is "bash (with) spaces", started 500 seconds of ticks after boot.
TICKS = 500 * os.sysconf("SC_CLK_TCK")
PID1 = "1 (bash (with) spaces) S 0 1 1 0 -1 4194560 " + " ".join(["0"] * 12) + " %d 1 2" % TICKS


class HostStarted(unittest.TestCase):
    def test_reads_boot_time_plus_pid1_start_ticks(self):
        with tempfile.TemporaryDirectory() as root:
            fake_proc(root, "cpu 1 2 3\nbtime 1795000000\nprocesses 9\n", PID1)
            self.assertEqual(incident_probe.host_started(root), 1795000500)

    def test_missing_or_malformed_proc_gives_no_start(self):
        for stat, pid1 in ((None, PID1), ("btime 1795000000\n", None),
                           ("cpu 1\n", PID1), ("btime 1795000000\n", "1 (x) S 0")):
            with tempfile.TemporaryDirectory() as root:
                fake_proc(root, stat, pid1)
                self.assertIsNone(incident_probe.host_started(root))


if __name__ == "__main__":
    unittest.main()
