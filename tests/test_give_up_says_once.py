"""The past-the-last-rung line prints once, on the pass that moves the ticket."""
import contextlib
import io
import unittest
from unittest.mock import MagicMock

from bus import factory

REPO = "quadseven/loom"
LINE = "factory: quadseven/loom#7 is past the last rung; left failed for the brain\n"


class GiveUpSaysOnce(unittest.TestCase):
    def setUp(self):
        self.moves = []
        self.worker = factory.Factory(
            MagicMock(), [REPO], 0.0,
            move=lambda gh, repo, number, state, **kw: self.moves.append((number, state, kw)),
        )

    def issue(self, *labels):
        return {"number": 7, "labels": [{"name": n} for n in labels]}

    def give_up(self, issue):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.worker._give_up(REPO, issue, "it failed on lane x", ["m1"])
        return out.getvalue()

    def test_an_already_failed_ticket_is_not_logged_again(self):
        out = self.give_up(self.issue("loom:ticket", "loom:failed"))
        self.assertEqual(out, "")
        self.assertEqual(self.moves, [])

    def test_the_move_to_failed_is_logged_once(self):
        out = self.give_up(self.issue("loom:ticket", "loom:queued"))
        self.assertEqual(out, LINE)
        self.assertEqual(len(self.moves), 1)
        number, state, kw = self.moves[0]
        self.assertEqual((number, state), (7, "failed"))
        self.assertTrue(kw["note"].startswith(factory.GAVE_UP))

    def test_a_runaway_ticket_is_neither_moved_nor_logged(self):
        out = self.give_up(self.issue("loom:ticket", "loom:queued", factory.RUNAWAY))
        self.assertEqual(out, "")
        self.assertEqual(self.moves, [])


if __name__ == "__main__":
    unittest.main()
