"""The generic lane and brain briefs carry no deployment fact."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BRIEFS = REPO / "station" / "brief-templates"
NAMES = ("BRIEF.md", "LEAD.md", "CLOSER.md", "DESK.md", "ESCALATION.md")
PRIVATE = re.compile(
    r"(?i)\b(?:wow|warcraft|guild|raid|realm|dungeon|playerbot)\b"
    r"|claude-stuff|/var/lib/rex|quadseven|\bEvan\b"
)
REF = re.compile(r"\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?#\d+")


class StationBriefs(unittest.TestCase):
    def test_every_generic_brief_is_present_and_headed(self):
        for name in NAMES:
            path = BRIEFS / name
            self.assertTrue(path.is_file(), name)
            text = path.read_text()
            self.assertTrue(text.startswith("# "), name)
            self.assertGreater(len(text.split()), 20, name)

    def test_no_generic_brief_names_a_private_system(self):
        for name in NAMES:
            match = PRIVATE.search((BRIEFS / name).read_text())
            self.assertIsNone(match, "%s names %r" % (name, match.group(0) if match else ""))

    def test_no_generic_brief_carries_a_private_issue_ref(self):
        for name in NAMES:
            match = REF.search((BRIEFS / name).read_text())
            self.assertIsNone(match, "%s carries %r" % (name, match.group(0) if match else ""))

    def test_the_readme_names_the_join_and_the_private_side(self):
        text = (BRIEFS / "README.md").read_text()
        for phrase in (
            "joined at the station",
            "facts.md",
            "lead-<area>.lead",
            "pinned commit",
        ):
            self.assertIn(phrase, text)

    def test_lane_and_brain_briefs_keep_the_plan_and_merge_gate_steps(self):
        for name in ("BRIEF.md", "LEAD.md"):
            text = (BRIEFS / name).read_text().lower()
            self.assertIn("before the first edit", text, name)
            self.assertIn("write a `## plan` section into the pr body", text, name)
            self.assertIn("open the pr as draft", text, name)
        for name in ("BRIEF.md", "LEAD.md", "DESK.md", "ESCALATION.md"):
            self.assertIn("gate", (BRIEFS / name).read_text().lower(), name)


if __name__ == "__main__":
    unittest.main()
