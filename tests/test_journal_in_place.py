"""Journals edit in place: one comment per holder, goal home and UTC day
(2026-10-18: a new comment each tick, 24 in 3 hours on 13 goal homes, each
emailed the operator; an edit sends no email)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import brain, handoff, invariants, journal, station, usage  # noqa: E402
from bus.github import GitHub  # noqa: E402

REPO = "example-owner/example-repo"
NOW = datetime(2030, 5, 7, 12, 0, tzinfo=timezone.utc)
M = journal.JOURNAL_MARKER


def tick(at, holder="lane-machine", *lines):
    return "\n".join([M, "Tick %s, %s" % (at, holder)] + list(lines))


class Fake:
    """Answers GET /user, the day's comments read, PATCH and POST."""

    def __init__(self, comments, login="me"):
        self.comments = comments
        self.login = login
        self.calls = []

    def __call__(self, method, url, headers, body):
        path = url.split("api.github.com", 1)[-1]
        self.calls.append((method, path, json.loads(body) if body else None))
        if method == "GET" and path == "/user":
            return 200, {}, json.dumps({"login": self.login}).encode()
        if method == "GET" and "/comments" in path:
            return 200, {}, json.dumps(self.comments).encode()
        if method in ("PATCH", "POST"):
            return 200 if method == "PATCH" else 201, {}, b"{}"
        raise AssertionError("unexpected %s %s" % (method, path))

    def writes(self):
        return [(m, p, b) for m, p, b in self.calls if m in ("PATCH", "POST")]


def comment(ident, body, created, login="me"):
    return {"id": ident, "body": body, "created_at": created, "user": {"login": login}}


class WriterTests(unittest.TestCase):
    def test_current_tick_journals_weekly_fuel_and_keeps_earlier_ticks(self):
        previous = tick("2030-05-07T11:00:00Z", "lane-machine", "- Fuel: earlier reading")
        fake = Fake([comment(41, previous, "2030-05-07T11:00:05Z")])
        with tempfile.TemporaryDirectory() as home, unittest.mock.patch.dict(os.environ, LOOM_HOME=home):
            usage.write(home, [
                {"lanes": ["codex"], "window": "weekly", "used_pct": 37,
                 "resets_at": "2030-05-07T19:00:00+00:00", "observed_at": "2030-05-07T11:45:00Z"},
                {"lanes": ["claude"], "window": "weekly", "used_pct": 64,
                 "resets_at": "2030-05-08T03:00:00Z", "observed_at": "2030-05-07T08:00:00Z"},
            ])
            journal.post(GitHub("t", transport=fake), REPO, 7, "- Fuel: old draft\n- Briefed: none",
                         "lane-machine", now=NOW)
        [(_, _, body)] = fake.writes()
        current, _, earlier = body["body"].partition(handoff.EARLIER_OPEN)
        self.assertIn("- Fuel: codex weekly 37% used, resets 2030-05-07T19:00:00Z", current)
        self.assertIn("claude weekly 64% used, resets 2030-05-08T03:00:00Z (stale: read 4h 0m ago)", current)
        self.assertEqual(current.count("- Fuel:"), 1)
        self.assertNotIn("old draft", current)
        self.assertIn("- Fuel: earlier reading", earlier)

    def test_a_second_tick_the_same_day_edits_the_first_newest_first(self):
        first = tick("2030-01-01T09:00:00Z", "lane-machine", "- Decided: first")
        fake = Fake([comment(41, first, "2030-01-01T09:00:05Z")])
        second = tick("2030-01-01T10:00:00Z", "lane-machine", "- Decided: second")
        journal.post(GitHub("t", transport=fake), REPO, 7, second)
        [(method, path, body)] = fake.writes()
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        text = body["body"]
        self.assertTrue(text.startswith(second))
        self.assertIn(handoff.EARLIER_OPEN, text)
        self.assertLess(text.index("- Decided: second"), text.index("- Decided: first"))
        # A third tick keeps all three, newest first.
        fake.comments = [comment(41, text, "2030-01-01T09:00:05Z")]
        third = tick("2030-01-01T11:00:00Z", "lane-machine", "- Decided: third")
        journal.post(GitHub("t", transport=fake), REPO, 7, third)
        method, path, body = fake.writes()[-1]
        # The day's journal is edited again, never posted anew.
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        text = body["body"]
        self.assertTrue(text.startswith(third))
        self.assertEqual(text.count(handoff.EARLIER_OPEN), 1)
        order = [text.index("- Decided: %s" % n) for n in ("third", "second", "first")]
        self.assertEqual(order, sorted(order))

    def test_an_app_token_with_its_login_in_the_settings_never_asks_for_the_user(self):
        # The brain's agent holds only the Brain App's installation token, and
        # GET /user refuses an installation token with 403: the lane brain's
        # journal failed on it (2026-10-21). brain.sh hands it the App's login.
        class AppFake(Fake):
            def __call__(self, method, url, headers, body):
                if url.endswith("/user"):
                    self.calls.append((method, "/user", None))
                    return 403, {}, b'{"message": "Resource not accessible by integration"}'
                return Fake.__call__(self, method, url, headers, body)
        first = tick("2030-01-01T09:00:00Z")
        fake = AppFake([comment(41, first, "2030-01-01T09:00:05Z", login="loom-brain[bot]")])
        with unittest.mock.patch.dict(os.environ, {"LOOM_GITHUB_LOGIN": "loom-brain[bot]"}):
            journal.post(GitHub("ghs_t", transport=fake), REPO, 7, tick("2030-01-01T10:00:00Z"))
        self.assertNotIn(("GET", "/user", None), fake.calls)
        [(method, path, _)] = fake.writes()
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))

    def test_the_first_tick_of_a_new_utc_day_posts_a_new_comment(self):
        fake = Fake([comment(41, tick("2030-01-01T23:50:00Z"), "2030-01-01T23:50:05Z")])
        journal.post(GitHub("t", transport=fake), REPO, 7, tick("2030-01-02T00:10:00Z"))
        [(method, path, _)] = fake.writes()
        self.assertEqual((method, path), ("POST", "/repos/%s/issues/7/comments" % REPO))

    def test_record_event_posts_once_then_edits_the_days_journal(self):
        # The non-terminal stream (loom#3856): the first event of the day
        # posts the journal, the next edits it in place with both kept.
        fake = Fake([])
        gh = GitHub("t", transport=fake)
        journal.record_event(gh, REPO, 7, "lane codex claimed example ticket 12",
                               holder="lane-machine", now=NOW)
        [(method, path, body)] = fake.writes()
        self.assertEqual((method, path), ("POST", "/repos/%s/issues/7/comments" % REPO))
        self.assertIn("lane codex claimed example ticket 12", body["body"])
        fake.comments = [comment(41, body["body"], "2030-05-07T12:00:05Z")]
        journal.record_event(gh, REPO, 7, "a fix round pushed quietly",
                               holder="lane-machine",
                               now=NOW.replace(hour=13))
        method, path, body = fake.writes()[-1]
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        self.assertIn("a fix round pushed quietly", body["body"])
        self.assertIn("lane codex claimed example ticket 12", body["body"])

    def test_record_event_with_no_text_records_nothing(self):
        fake = Fake([])
        with self.assertRaises(ValueError):
            journal.record_event(GitHub("t", transport=fake), REPO, 7, "  ",
                                 holder="lane-machine", now=NOW)
        self.assertEqual(fake.writes(), [])

    def test_the_diverter_files_a_note_as_one_journal_line_naming_the_ticket(self):
        # loom#3856: a non-terminal note edits the station's journal on the
        # goal home; the second one of the day is an edit, never a comment.
        fake = Fake([])
        gh = GitHub("t", transport=fake)
        route = journal.diverter(gh, lambda repo: 7, "station", now=lambda: NOW)
        taken = route(REPO, 12, "<!-- marker -->\nA fix round pushed.\nTwo lines.", "note")
        self.assertIsNotNone(taken)
        [(method, path, body)] = fake.writes()
        self.assertEqual((method, path), ("POST", "/repos/%s/issues/7/comments" % REPO))
        self.assertIn("Tick 2030-05-07T12:00:00Z, station", body["body"])
        self.assertIn("- %s#12 (note): A fix round pushed. Two lines." % REPO, body["body"])
        self.assertNotIn("marker", body["body"])
        fake.comments = [comment(41, body["body"], "2030-05-07T12:00:05Z")]
        route(REPO, 13, "Another note.", "repair")
        method, path, body = fake.writes()[-1]
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        self.assertIn("%s#13 (repair): Another note." % REPO, body["body"])
        self.assertIn("%s#12 (note)" % REPO, body["body"])

    def test_the_diverter_declines_a_repo_with_no_goal_home_or_a_markers_only_note(self):
        fake = Fake([])
        gh = GitHub("t", transport=fake)
        self.assertIsNone(journal.diverter(gh, lambda repo: None, "station")(REPO, 12, "x", "note"))
        self.assertIsNone(journal.diverter(gh, lambda repo: 7, "station")(REPO, 12, "<!-- m -->", "note"))
        self.assertEqual(fake.writes(), [])

    def test_another_holders_or_another_logins_journal_is_never_edited(self):
        today = "2030-01-01T09:00:05Z"
        fake = Fake([comment(41, tick("2030-01-01T09:00:00Z", "muse"), today),
                     comment(42, tick("2030-01-01T09:30:00Z"), today, login="stranger")])
        journal.post(GitHub("t", transport=fake), REPO, 7, tick("2030-01-01T10:00:00Z"))
        self.assertEqual([m for m, _, _ in fake.writes()], ["POST"])

    def test_a_loose_tick_header_is_replaced_never_stacked(self):
        # loom#1241, 2026-10-20 23:12Z, on a project issue: the brain wrote
        # "Tick 2026-10-20 23:07Z, muse" (a space, not one token), the writer
        # did not see a Tick line and put its own on top, so the journal
        # opened with two tick headers.
        today = NOW.strftime("%Y-%m-%dT00:00:05Z")
        first = tick(today[:11] + "00:00:00Z", "muse", "- Decided: first")
        fake = Fake([comment(41, first, today)])
        loose = "\n".join([M, "Tick 2030-01-01 10:00Z, muse", "", "Unstuck evidence: 5 held."])
        journal.post(GitHub("t", transport=fake), REPO, 7, loose, "muse", now=NOW)
        [(method, path, body)] = fake.writes()
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        top = body["body"].split(handoff.EARLIER_OPEN)[0]
        self.assertEqual(len([l for l in top.splitlines() if l.startswith("Tick ")]), 1)
        self.assertRegex(top.splitlines()[1], r"^Tick \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ, muse$")
        self.assertIn("Unstuck evidence: 5 held.", top)
        self.assertNotIn("Tick 2030-01-01 10:00Z", body["body"])

    def test_a_loose_tick_header_naming_another_holder_is_refused(self):
        fake = Fake([])
        loose = "\n".join([M, "Tick 2030-01-01 10:00Z, muse", "x"])
        with self.assertRaisesRegex(ValueError, "names muse, not lane-machine"):
            journal.post(GitHub("t", transport=fake), REPO, 7, loose, "lane-machine")
        self.assertEqual(fake.calls, [])

    def test_plain_evidence_with_a_holder_edits_the_days_journal(self):
        # The 17:44Z comment on the same issue was plain prose posted with the
        # GitHub CLI, because the writer refused a body with no marker: one
        # more email to the issue's watchers.
        today = NOW.strftime("%Y-%m-%dT00:00:05Z")
        first = tick(today[:11] + "00:00:00Z", "muse", "- Decided: first")
        fake = Fake([comment(41, first, today)])
        journal.post(GitHub("t", transport=fake), REPO, 7,
                     "Tick evidence: Zug 66 min on a vendor wait.\n", "muse", now=NOW)
        [(method, path, body)] = fake.writes()
        self.assertEqual((method, path), ("PATCH", "/repos/%s/issues/comments/41" % REPO))
        text = body["body"]
        self.assertTrue(text.startswith(M + "\nTick "))
        # Prose that only starts with the word is kept, not taken for a header.
        self.assertIn("\nTick evidence: Zug 66 min", text)
        self.assertLess(text.index("Zug 66 min"), text.index("- Decided: first"))

    def test_plain_text_needs_a_holder_and_an_unknown_marker_is_refused(self):
        fake = Fake([])
        with self.assertRaisesRegex(ValueError, "holder"):
            journal.post(GitHub("t", transport=fake), REPO, 7, "Unstuck evidence.")
        with self.assertRaisesRegex(ValueError, "marker"):
            journal.post(GitHub("t", transport=fake), REPO, 7,
                         "<!-- loom:evidence v1 -->\nUnstuck evidence.", "muse")
        self.assertEqual(fake.calls, [])

    def test_the_edited_journal_stays_under_the_comment_limit(self):
        old = tick("2030-01-01T09:00:00Z", "lane-machine", "x" * 40000)
        older = journal.merged(old, tick("2030-01-01T08:00:00Z", "lane-machine", "y" * 30000))
        new = tick("2030-01-01T10:00:00Z", "lane-machine", "z" * 15000)
        body = journal.merged(new, older)
        self.assertLessEqual(len(body), journal.JOURNAL_MAX)
        self.assertTrue(body.startswith(new))
        self.assertIn("x" * 100, body)       # the newer earlier tick is kept
        self.assertNotIn("y" * 100, body)    # the oldest is dropped


class InstructionTests(unittest.TestCase):
    """The brain picks where its evidence goes in prose, so its instructions
    carry the rule: on 2026-10-20 (loom#1241) it filed vendor-wait
    evidence on a banker-wait issue "as the closest open kind"."""

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_the_rules_send_tick_evidence_through_the_journal_writer(self):
        rules = self.read("docs", "MUSE.md").split("\n## Rules\n", 1)[1]
        rule = " ".join(rules.split())
        self.assertIn("goes through `python3 -m bus journal", rule)
        self.assertIn("Never `gh issue comment`", rule)
        self.assertIn("no issue of exactly that kind goes to the goal home's journal", rule)
        self.assertIn("never to the closest", rule)

    def test_the_lane_machine_prompt_says_the_same(self):
        prompt = " ".join(self.read("lanes", "mac", "brain.sh").replace("\\\n", " ").split())
        self.assertIn("every other note or evidence a tick leaves on an issue", prompt)
        self.assertIn("goal home's journal, never the closest", prompt)


class ReaderTests(unittest.TestCase):
    def edited(self, *ticks):
        """A journal comment edited in place through the real writer."""
        body = ticks[0]
        for t in ticks[1:]:
            body = journal.merged(t, body)
        return body

    def test_resume_reads_each_tick_and_the_newest_marker_wins(self):
        item = (REPO, 9)
        body = self.edited(
            tick("2030-01-01T09:00:00Z", "lane-machine",
                 handoff.defer_marker("failed", item, "r1", "lane-machine")),
            tick("2030-01-01T10:00:00Z", "lane-machine", "- Decided: newest", "- Model: m-2",
                 handoff.done_marker("failed", item, "lane-machine")))
        found = handoff.journals([{"body": body, "at": "2030-01-01T09:00:05Z",
                                   "login": "allowed-bot"}], ["allowed-bot"])
        self.assertEqual([j["at"] for j in found], ["2030-01-01T09:00:00Z", "2030-01-01T10:00:00Z"])
        self.assertEqual(handoff.resume_items(handoff.marks(found)), [])
        self.assertEqual(handoff.decided_line(found[-1]["body"]), "newest")
        self.assertEqual(handoff.journal_model(found[-1]["body"]), "m-2")

    def test_the_goal_ledger_takes_the_newest_tick_time(self):
        body = self.edited(tick("2030-01-01T09:00:00Z"), tick("2030-01-01T15:00:00Z"))
        node = {"comments": {"nodes": [{"body": body, "createdAt": "2030-01-01T09:00:05Z",
                                        "author": {"login": "brain-bot"}}]}}
        now = datetime(2030, 1, 1, 16, 0, tzinfo=timezone.utc)
        led = brain.goal_ledger({"number": 1, "created_at": "2029-12-01T00:00:00Z"}, node, now,
                                ["brain-bot"])
        self.assertEqual(led["journal"], "2030-01-01T15:00:00Z")

    def test_two_failed_ticks_inside_one_edited_journal_still_breach(self):
        now = time.time()
        stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - s))
        body = self.edited(
            tick(stamp(3600), "lane-machine", "- Step merge: failed GitHub said 502"),
            tick(stamp(600), "lane-machine", "- Step merge: failed GitHub said 502"))
        comments = [{"id": 5, "body": body, "created_at": stamp(3590),
                     "user": {"login": "alice-example"}}]

        def transport(method, url, headers, payload):
            if "/comments" in url:
                return 200, {}, json.dumps(comments).encode()
            return 200, {}, b"[]"

        with tempfile.TemporaryDirectory() as home:
            settings = station.Settings(home, [REPO], ["alice-example"], ["example-owner"])
            st = station.Station(GitHub("t", transport=transport), settings, now=now)
            journals, _ = st._invariant_comments([(REPO, {"number": 1})])
        self.assertEqual(len(journals), 2)
        breaches = invariants.brain_failing(invariants.Facts(now=now, journals=journals))
        self.assertEqual([b.invariant for b in breaches], ["brain-failing"])


if __name__ == "__main__":
    unittest.main()
