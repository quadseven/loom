import unittest
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from bus import brain, journal

class FakeGH:
    def __init__(self, tick=None):
        self.calls = []
        self.head = "c0"
        message = "holder=muse expires=2030-01-01T13:00:00Z\n" + brain.STEP_MARKER + (json.dumps(tick) if tick else "")
        self.commits = {"c0": {"message": message, "tree": {"sha": "tree"}}}
    def rest(self, method, path, body=None, **_):
        self.calls.append((method, path, body))
        if "ref/heads" in path:
            return SimpleNamespace(status=200, data={"object": {"sha": "c0"}})
        if "commits/" in path:
            return SimpleNamespace(status=200, data=self.commits[self.head])
        if method == "POST" and "git/commits" in path:
            return SimpleNamespace(status=201, data={"sha": "c1"})
        if method == "PATCH" and "git/refs" in path:
            return SimpleNamespace(status=200, data={})
        return SimpleNamespace(status=200, data={})
    def paginate(self, path):
        return []

class TestStepNotePrivateRefs(unittest.TestCase):
    def test_other_repo_refs_in_a_step_note_are_rewritten(self):
        gh = FakeGH(tick={"started_at": "2026-10-25T14:00:00Z", "notes": [], "times": [], "step": "triage", "step_index": 2})
        lock_repo = "quadseven/loom"
        now = datetime(2026, 10, 25, 14, 10, tzinfo=timezone.utc)
        note = "fixed another-repo#12 and another-repo#13, see #3919"
        
        record = brain.tick_step(gh, lock_repo, "sweep", note, "muse", now, None, lambda s: None)
        stored_note = record["notes"][-1]["text"]
        self.assertEqual(stored_note, "fixed issue 12 of another repo and issue 13 of another repo, see #3919")

    def test_lock_repo_refs_in_a_step_note_stay(self):
        gh = FakeGH(tick={"started_at": "2026-10-25T14:00:00Z", "notes": [], "times": [], "step": "triage", "step_index": 2})
        lock_repo = "quadseven/loom"
        now = datetime(2026, 10, 25, 14, 10, tzinfo=timezone.utc)
        note = "naming quadseven/loom#6 and loom#5"
        
        record = brain.tick_step(gh, lock_repo, "sweep", note, "muse", now, None, lambda s: None)
        stored_note = record["notes"][-1]["text"]
        self.assertEqual(stored_note, "naming quadseven/loom#6 and loom#5")
