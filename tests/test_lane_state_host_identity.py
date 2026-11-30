"""Lane heartbeats carry an opaque identity for the host that wrote them."""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import incident_probe, lane_state  # noqa: E402


class LaneHostIdentity(unittest.TestCase):
    def test_identity_is_stable_for_an_incarnation_and_changes_after_restart(self):
        incarnations = ("linux\nboot-a\npid1-start-ticks:100",
                        "linux\nboot-a\npid1-start-ticks:100",
                        "linux\nboot-a\npid1-start-ticks:200")
        with mock.patch.object(incident_probe, "host_incarnation", side_effect=incarnations):
            first = lane_state.host_identity()
            same = lane_state.host_identity()
            restarted = lane_state.host_identity()
        self.assertEqual(first, same)
        self.assertNotEqual(first, restarted)
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertEqual(first, hashlib.sha256(
            b"loom lane host identity v2\nlinux\nboot-a\npid1-start-ticks:100").hexdigest()[:16])
        self.assertNotIn("boot-a", first)

    def test_missing_incarnation_has_no_host_identity(self):
        with mock.patch.object(incident_probe, "host_incarnation", return_value=None):
            self.assertEqual(lane_state.host_identity(), "")

    def test_every_heartbeat_includes_the_host_identity(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(lane_state, "host_identity", return_value="0123456789abcdef"):
            beat = lane_state.heartbeat_fields(
                "codex", {"lane": "codex", "at": 100, "available": True}, home)
        self.assertEqual(beat["host_id"], "0123456789abcdef")

    def test_heartbeat_omits_unavailable_host_identity(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(lane_state, "host_identity", return_value=""):
            beat = lane_state.heartbeat_fields(
                "codex", {"lane": "codex", "at": 100, "available": True}, home)
        self.assertNotIn("host_id", beat)


if __name__ == "__main__":
    unittest.main()
