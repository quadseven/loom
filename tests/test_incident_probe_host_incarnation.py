"""Stable host-incarnation sources for base-check retries (loom#3744)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import incident_probe  # noqa: E402


BOOT_ID = "12345678-1234-5678-9abc-def012345678"


def fake_proc(root, stat, pid1, boot_id=BOOT_ID):
    os.makedirs(os.path.join(root, "1"))
    os.makedirs(os.path.join(root, "sys", "kernel", "random"))
    if boot_id is not None:
        with open(os.path.join(root, "sys", "kernel", "random", "boot_id"),
                  "w", encoding="ascii") as fh:
            fh.write(boot_id + "\n")
    if stat is not None:
        with open(os.path.join(root, "stat"), "w", encoding="ascii") as fh:
            fh.write(stat)
    if pid1 is not None:
        with open(os.path.join(root, "1", "stat"), "w", encoding="ascii") as fh:
            fh.write(pid1)


# PID 1 is "bash (with) spaces", started 500 seconds of ticks after boot.
TICKS = 500 * os.sysconf("SC_CLK_TCK")
PID1 = "1 (bash (with) spaces) S 0 1 1 0 -1 4194560 " + " ".join(["0"] * 12) + " %d 1 2" % TICKS


class HostIncarnation(unittest.TestCase):
    def test_linux_identity_combines_boot_uuid_and_pid1_start_ticks(self):
        with tempfile.TemporaryDirectory() as root:
            fake_proc(root, "cpu 1 2 3\nbtime 1795000000\nprocesses 9\n", PID1)
            with mock.patch.object(incident_probe.sys, "platform", "linux"):
                self.assertEqual(incident_probe.host_incarnation(root),
                                 "linux\n%s\npid1-start-ticks:%d" % (BOOT_ID, TICKS))

    def test_linux_identity_changes_when_pid1_restarts(self):
        with tempfile.TemporaryDirectory() as first_root, \
                tempfile.TemporaryDirectory() as restarted_root:
            fake_proc(first_root, "cpu 1 2 3\nbtime 1795000000\nprocesses 9\n", PID1)
            pid1 = PID1.rsplit(" ", 3)[0] + " %d 1 2" % (TICKS + 1)
            fake_proc(restarted_root, "cpu 1 2 3\nbtime 1795000000\nprocesses 9\n", pid1)
            with mock.patch.object(incident_probe.sys, "platform", "linux"):
                first = incident_probe.host_incarnation(first_root)
                restarted = incident_probe.host_incarnation(restarted_root)
            self.assertNotEqual(first, restarted)

    def test_reads_macos_boot_session_uuid(self):
        result = type("Result", (), {
            "returncode": 0,
            "stdout": BOOT_ID + "\n",
            "stderr": "",
        })()
        with mock.patch.object(incident_probe.sys, "platform", "darwin"), \
                mock.patch("builtins.open", side_effect=OSError("no procfs")), \
                mock.patch("subprocess.run", return_value=result) as run:
            self.assertEqual(incident_probe.host_incarnation(), "darwin\n" + BOOT_ID)
        self.assertEqual(run.call_args.args[0],
                         ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"])

    def test_missing_macos_boot_session_uuid_stays_unknown(self):
        with mock.patch.object(incident_probe.sys, "platform", "darwin"), \
                mock.patch("subprocess.run", side_effect=OSError("sysctl unavailable")):
            self.assertIsNone(incident_probe.host_incarnation())

    def test_missing_or_malformed_linux_source_gives_no_identity(self):
        bad_pid1 = "1 (x) S 0"
        negative_start = PID1.rsplit(" ", 3)[0] + " -1 1 2"
        for pid1, boot_id in ((None, BOOT_ID), (bad_pid1, BOOT_ID),
                              (negative_start, BOOT_ID), (PID1, None),
                              (PID1, "not-a-uuid")):
            with tempfile.TemporaryDirectory() as root:
                fake_proc(root, "cpu 1\n", pid1, boot_id)
                with mock.patch.object(incident_probe.sys, "platform", "linux"):
                    self.assertIsNone(incident_probe.host_incarnation(root))


if __name__ == "__main__":
    unittest.main()
