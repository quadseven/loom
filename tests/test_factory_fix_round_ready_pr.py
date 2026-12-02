"""An unclaimed fix round with a ready pull request returns to loom:pr."""

import unittest

from shadow_env import setUpModule, tearDownModule  # noqa: F401

from bus import brain, factory
from bus.tickets import FIX_MARKER
from test_bus_factory import NOW, REPO, Base, ME, iso


class FactoryFixRoundReadyPRTest(Base):
    def stale_fix_round(self):
        self.gh.ticket(7, "briefed")
        stale_at = iso(3 * 3600)
        self.gh.events[7] = [
            {"event": "labeled", "label": {"name": "loom:briefed"},
             "created_at": stale_at},
            {"event": "labeled", "label": {"name": "lane:codex"},
             "created_at": stale_at},
        ]
        self.gh.pull(50, 7)
        self.gh.details[50]["reviewThreads"] = {"totalCount": 0, "nodes": []}
        body = ("%s\nPull request: %s#%d, branch loom/7-some-title\n%s"
                % (FIX_MARKER, REPO, 50, brain.BRAIN_FIX_MARKER))
        self.gh.comments[7] = [{"body": body, "created_at": stale_at, "user": ME}]

    def run_factory(self):
        worker = factory.Factory(self.gh, [REPO], NOW, trusted=[ME["login"]])
        worker.run()
        return worker

    def test_ready_fix_round_returns_ticket_to_pr_without_assigning_a_lane(self):
        self.stale_fix_round()

        self.run_factory()

        labels = factory._labels(self.gh.issues[7])
        self.assertIn("loom:pr", labels)
        self.assertNotIn("loom:briefed", labels)
        self.assertEqual([label for label in labels if label.startswith("lane:")],
                         ["lane:codex"])

    def test_unresolved_review_bot_thread_moves_fix_round_to_another_lane(self):
        self.stale_fix_round()
        self.gh.details[50]["reviewThreads"] = {
            "totalCount": 1,
            "nodes": [{
                "id": "PRRT_1",
                "isResolved": False,
                "root": {"nodes": [{
                    "author": {"__typename": "Bot", "login": factory.DEFAULT_REVIEW_BOT},
                    "body": "high | finding",
                    "createdAt": "2020-01-01T00:00:00Z",
                }]},
                "comments": {"nodes": []},
            }],
        }

        self.run_factory()

        labels = factory._labels(self.gh.issues[7])
        self.assertEqual(factory._state(self.gh.issues[7]), "briefed")
        self.assertNotIn("loom:pr", labels)
        self.assertNotEqual(factory._lane(self.gh.issues[7]), "codex")


if __name__ == "__main__":
    unittest.main()
