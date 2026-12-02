"""Loom never posts the same note twice on one issue.

On 2026-12-01 the station posted one "stopped the fix rounds" note 19 times in
16 hours on one ticket, each an email to the operator: the ticket was already
failed and handed off, and every pass stopped it again. bus/notify.py now keeps
a ledger of posted notes and skips a repeat, and the station's stop gives no
second note to a ticket it already stopped.
"""

import os
import tempfile
import unittest
from unittest import mock

from bus import labels, notify, station

STOP = ("The station stopped the fix rounds on pull request #7: the same failures came back. "
        "Still failing: check weakened-test pre-check.\n\nPosted by: example-loom[bot], run unknown")


class FakeGitHub:
    def __init__(self):
        self.posts = []

    def rest(self, method, path, body=None):
        self.posts.append((method, path, body))
        return mock.Mock(data={"html_url": "u"})


class NoRepeat(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"LOOM_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_same_note_twice_is_posted_once(self):
        gh = FakeGitHub()
        notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
        skipped = notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
        self.assertEqual(skipped.data, {})
        self.assertEqual(len(gh.posts), 1)

    def test_a_different_footer_is_still_the_same_note(self):
        gh = FakeGitHub()
        notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
        notify.post(gh, "example-owner/repo", 5, STOP.replace("run unknown", "run 41"), notify.NOTE)
        self.assertEqual(len(gh.posts), 1)

    def test_a_record_repeats_by_design_and_always_posts(self):
        gh = FakeGitHub()
        notify.post(gh, "example-owner/repo", 5, "Claimed.\n<!-- loom:claim x -->", notify.RECORD)
        notify.post(gh, "example-owner/repo", 5, "Claimed.\n<!-- loom:claim x -->", notify.RECORD)
        self.assertEqual(len(gh.posts), 2)

    def test_a_different_marker_is_a_different_note(self):
        gh = FakeGitHub()
        notify.post(gh, "example-owner/repo", 5, STOP + "\n<!-- a -->", notify.NOTE)
        notify.post(gh, "example-owner/repo", 5, STOP + "\n<!-- b -->", notify.NOTE)
        self.assertEqual(len(gh.posts), 2)

    def test_the_same_note_on_another_issue_is_posted(self):
        gh = FakeGitHub()
        notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
        notify.post(gh, "example-owner/repo", 6, STOP, notify.NOTE)
        self.assertEqual(len(gh.posts), 2)

    def test_a_note_older_than_the_window_may_be_posted_again(self):
        path = notify.ledger_path()
        key = notify.note_key("example-owner/repo", 5, STOP)
        notify.remember(path, key, now=0)
        self.assertFalse(notify.posted_before(path, key, now=notify.REPEAT_WINDOW + 1))
        self.assertTrue(notify.posted_before(path, key, now=notify.REPEAT_WINDOW - 1))

    def test_no_home_means_no_ledger_and_every_post_goes_out(self):
        with mock.patch.dict(os.environ, {"LOOM_HOME": ""}):
            gh = FakeGitHub()
            notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
            notify.post(gh, "example-owner/repo", 5, STOP, notify.NOTE)
        self.assertEqual(len(gh.posts), 2)

    def test_concurrent_writers_keep_every_row(self):
        import threading
        path = notify.ledger_path()
        keys = ["k%d" % i for i in range(40)]
        threads = [threading.Thread(target=notify.remember, args=(path, k)) for k in keys]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        for k in keys:
            self.assertTrue(notify.posted_before(path, k))
        self.assertEqual([n for n in os.listdir(self.home + "/state") if n.startswith(".notify-posted.")], [])

    def test_concurrent_passes_post_one_note_once(self):
        import threading
        gh = FakeGitHub()
        threads = [threading.Thread(target=notify.post, args=(gh, "example-owner/repo", 5, STOP, notify.NOTE))
                   for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(len(gh.posts), 1)


class StopOnce(unittest.TestCase):
    def _station(self, names):
        st = object.__new__(station.Station)
        st._issue = lambda repo, number: {"labels": [{"name": n} for n in names]}
        st.gh = mock.Mock()
        return st

    def test_a_ticket_already_stopped_gets_no_second_note(self):
        st = self._station(["loom:ticket", "loom:failed", labels.HANDOFF])
        with mock.patch.object(station.brain, "move") as move:
            st._stop_fix_rounds("example-owner/repo", 5, 7, "no rung left", ["weakened-test"])
        move.assert_not_called()

    def test_a_ticket_stopped_for_the_first_time_gets_its_note(self):
        st = self._station(["loom:ticket", "loom:pr"])
        st._add_label = mock.Mock()
        with mock.patch.object(station.brain, "move") as move:
            st._stop_fix_rounds("example-owner/repo", 5, 7, "no rung left", ["weakened-test"])
        move.assert_called_once()
        st._add_label.assert_called_once_with("example-owner/repo", 5, labels.HANDOFF)


if __name__ == "__main__":
    unittest.main()
