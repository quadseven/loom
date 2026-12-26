"""Public tick record step notes rewrite cross-repo issue references."""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from bus import brain  # noqa: E402
from test_bus_sweep import FakeGH, LOCK_REPO, START, stamp  # noqa: E402


class StepNotePrivateRefsTests(unittest.TestCase):
    """Verify tick_step rewrites cross-repo references in stored step notes."""

    def _record_note(self, note: str) -> str:
        """Record one sweep step note and read the stored note text back."""
        tick = {"started_at": stamp(START), "step": "triage", "step_index": 8, "notes": []}
        gh = FakeGH({}, tick=tick)
        saved = brain.tick_step(gh, LOCK_REPO, "sweep", note, "muse",
                                START + timedelta(minutes=10))
        reread = brain.tick_step(gh, LOCK_REPO, now=START + timedelta(minutes=11))
        self.assertEqual(reread["notes"][-1]["text"], saved["notes"][-1]["text"])
        return saved["notes"][-1]["text"]

    def test_other_repo_refs_in_a_step_note_are_rewritten(self):
        """Cross-repo bare and owner-qualified issue refs are rewritten."""
        bare_ref = "%s#%d" % ("secretrepo", 12)
        qualified_ref = "%s/%s#%d" % ("quadseven", "secretrepo", 13)
        note = "fixed %s and %s, see #3919" % (bare_ref, qualified_ref)
        stored = self._record_note(note)
        self.assertEqual(
            stored,
            "fixed issue 12 of another repo and issue 13 of another repo, see #3919",
        )
        self.assertNotIn("secretrepo", stored)

    def test_lock_repo_refs_in_a_step_note_stay(self):
        """References to the lock repo itself stay unchanged."""
        note = "checked quadseven/loom#6 and loom#5"
        stored = self._record_note(note)
        self.assertEqual(stored, note)

    def test_plain_step_note_survives_unchanged(self):
        """Ordinary step note prose without issue references survives unchanged."""
        note = "swept 2 stale claims, none blocked"
        stored = self._record_note(note)
        self.assertEqual(stored, note)


if __name__ == "__main__":
    unittest.main()
