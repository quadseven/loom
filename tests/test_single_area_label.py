"""A repo with exactly one area label lends it to an unlabelled ticket."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bus import factory  # noqa: E402

NOW = 2_000_000_000.0


class SingleAreaLabel(unittest.TestCase):
    def setUp(self):
        from test_bus_factory import FakeGitHub, REPO
        self.repo = REPO
        self.gh = FakeGitHub()
        lanes = mock.patch.dict(os.environ, {"LOOM_AUTO_MERGE_TIERS": "docs-tests,app-code"})
        lanes.start()
        self.addCleanup(lanes.stop)

    def queued(self, number):
        self.gh.ticket(number, "queued", body="Difficulty: medium\n\n## Why\nx\n")
        self.gh.issues[number]["labels"] = [{"name": n} for n in ("loom:ticket", "loom:queued")]

    def names(self, number):
        return [x["name"] for x in self.gh.issues[number]["labels"]]

    def test_a_single_area_label_is_added_and_routing_continues(self):
        self.queued(7)
        self.gh.repo_labels = ["area:platform"]
        worker = factory.Factory(self.gh, [self.repo], NOW, trusted=["alice-example"])
        self.assertEqual(worker._no_area(self.repo, self.gh.issues[7]), "")
        self.assertIn("area:platform", self.names(7))
        self.assertNotIn("needs-brain", self.names(7))
        self.assertEqual(self.gh.comments.get(7, []), [])
        writes = [call for call in self.gh.writes
                  if call[0] == "POST" and call[1].endswith("/issues/7/labels")]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][2], {"labels": ["area:platform"]})

    def test_two_area_labels_still_hold_the_ticket(self):
        self.queued(7)
        self.gh.repo_labels = ["area:platform", "area:billing"]
        worker = factory.Factory(self.gh, [self.repo], NOW, trusted=["alice-example"])
        self.assertEqual(worker._no_area(self.repo, self.gh.issues[7]), "carries no area: label")
        self.assertIn("needs-brain", self.names(7))


if __name__ == "__main__":
    unittest.main()
