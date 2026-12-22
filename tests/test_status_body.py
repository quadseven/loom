"""loom#1341: the first routine event on a ticket no longer posts a comment.

A new comment emails the operator, and the first event had no comment to edit.
A client that reads the issue body's status section back keeps the events
there; a body edit sends no email. Each test names one property the station
relies on: no comment, no lost edit, no forged event, no change for a ticket
that already has a status comment.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import factory, status, tickets  # noqa: E402
from bus.github import GitHub, GitHubError, RateLimited  # noqa: E402

REPO = "example-owner/example-repo"
APP = {"login": "example-loom[bot]"}
OPERATOR = {"login": "operator-example"}
T0 = 1893456000  # 2030-01-01T00:00:00Z
TICKET = ("Difficulty: medium\n\nFix the thing.\n\n## Acceptance criteria\n\n"
          "- [ ] it works\n- [ ] it is tested\n")
CLAIM = "Claimed for lane codex (body sha256 0123456789ab)"


class FakeTransport:
    """Issue 7, its comments, and a hook to edit its body mid-write."""

    def __init__(self, author=OPERATOR, body=TICKET):
        self.issue = {"id": 4242, "number": 7, "user": author, "body": body}
        self.comments = []
        self.calls = []
        self.next_id = 100
        # Called with the number of issue reads so far, after each read.
        self.after_read = None
        self.reads = 0

    def __call__(self, method, url, headers, body):
        path = urlsplit(url).path
        self.calls.append((method, path))
        data = json.loads(body) if body else None
        base = "/repos/%s/issues/7" % REPO
        if method == "GET" and path == base:
            self.reads += 1
            answer = json.dumps(self.issue).encode()
            if self.after_read:
                self.after_read(self.reads)
            return 200, {}, answer
        if method == "PATCH" and path == base:
            self.issue.update(data)
            return 200, {}, json.dumps(self.issue).encode()
        if method == "GET" and path == base + "/comments":
            return 200, {}, json.dumps(self.comments).encode()
        if method == "POST" and path == base + "/comments":
            self.next_id += 1
            made = {"id": self.next_id, "user": APP, "body": data["body"],
                    "created_at": "2030-01-01T00:00:00Z", "updated_at": "2030-01-01T00:00:00Z",
                    "issue_url": "https://api.github.com" + base}
            self.comments.append(made)
            return 201, {}, json.dumps(made).encode()
        if method == "PATCH" and path.startswith("/repos/%s/issues/comments/" % REPO):
            ident = int(path.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == ident:
                    comment["body"] = data["body"]
                    return 200, {}, json.dumps(dict(
                        comment, issue_url="https://api.github.com" + base)).encode()
            return 404, {}, b"{}"
        raise AssertionError("unexpected %s %s" % (method, path))

    def writes(self, method):
        return [c for c in self.calls if c[0] == method]


def client(fake, in_body=True):
    gh = GitHub("token", transport=fake)
    gh.status_authors.update({APP["login"], OPERATOR["login"]})
    gh.status_in_body = in_body
    return gh


class SectionTest(unittest.TestCase):
    def test_events_round_trip_through_the_section_and_the_body_around_it_is_kept(self):
        events = [("2030-01-01T02:00:00Z", "<!-- loom:rung 2 -->\nRepeatedly stuck (x): moved."),
                  ("2030-01-01T01:00:00Z", CLAIM)]
        body = status.with_body_events(TICKET, events)
        self.assertTrue(body.startswith(TICKET.rstrip("\n")))
        self.assertEqual(status.body_events(body), events)
        self.assertEqual(status.strip_body(body).strip(), TICKET.strip())
        # A second write replaces the section, never adds another.
        again = status.with_body_events(body, events[:1])
        self.assertEqual(again.count(status.BODY_BEGIN), 1)
        self.assertEqual(status.body_events(again), events[:1])

    def test_a_quoted_copy_of_a_section_is_not_a_section(self):
        quoted = "\n".join("> " + x for x in status.with_body_events("", [("2030-01-01T00:00:00Z", CLAIM)]).split("\n"))
        self.assertEqual(status.body_events(TICKET + "\n" + quoted), [])
        self.assertEqual(status.strip_body(TICKET + "\n" + quoted), TICKET + "\n" + quoted)

    def test_the_oldest_events_drop_past_the_body_limit_and_a_body_with_no_room_refuses(self):
        events = [("2030-01-01T%02d:00:00Z" % (h % 24), "x" * 5000) for h in range(20)]
        body = status.with_body_events(TICKET, events)
        self.assertLessEqual(len(body), 65536)
        self.assertLessEqual(len(body), status.BODY_MAX_CHARS)
        parsed = status.body_events(body)
        self.assertEqual(parsed[0], events[0])
        dropped = len(events) - len(parsed)
        self.assertGreater(dropped, 0)
        self.assertIn("Older status events truncated (%d omitted to fit size limit)." % dropped, body)
        self.assertTrue(body.isascii())
        self.assertEqual(parsed, events[:len(parsed)])
        with self.assertRaises(ValueError):
            status.with_body_events("y" * 65000, [("2030-01-01T00:00:00Z", "x" * 5000)])


class AddToBodyTest(unittest.TestCase):
    def test_the_first_event_goes_in_the_body_and_posts_no_comment(self):
        fake = FakeTransport()
        status.add(client(fake), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertEqual(fake.writes("POST"), [])
        self.assertEqual(fake.comments, [])
        self.assertEqual([t for _, t in status.body_events(fake.issue["body"])], [CLAIM])
        self.assertEqual(status.strip_body(fake.issue["body"]).strip(), TICKET.strip())

    def test_later_events_edit_the_section_newest_first(self):
        fake = FakeTransport()
        gh = client(fake)
        for k, text in enumerate([CLAIM, "second", "third"]):
            status.add(gh, REPO, 7, text, T0 + 60 * k, [OPERATOR["login"]])
        self.assertEqual(fake.writes("POST"), [])
        self.assertEqual([t for _, t in status.body_events(fake.issue["body"])],
                         ["third", "second", CLAIM])
        self.assertEqual(fake.issue["body"].count(status.BODY_BEGIN), 1)

    def test_a_ticket_with_a_status_comment_keeps_editing_it(self):
        fake = FakeTransport()
        fake.comments = [{"id": 5, "user": APP, "created_at": "2030-01-01T00:00:00Z",
                          "body": status.render([("2030-01-01T00:00:00Z", CLAIM)])}]
        status.add(client(fake), REPO, 7, "second", T0 + 60, [])
        self.assertEqual(fake.writes("POST"), [])
        self.assertEqual(fake.issue["body"], TICKET)
        self.assertEqual([t for _, t in status.parse(fake.comments[0]["body"])], ["second", CLAIM])

    def test_a_client_that_does_not_read_the_section_posts_a_comment(self):
        fake = FakeTransport()
        status.add(client(fake, in_body=False), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertEqual(fake.issue["body"], TICKET)

    def test_a_stranger_authored_issue_is_never_edited(self):
        fake = FakeTransport(author={"login": "stranger"})
        status.add(client(fake), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertEqual(fake.writes("PATCH"), [])
        self.assertEqual(fake.issue["body"], TICKET)
        self.assertEqual(len(fake.writes("POST")), 1)

    def test_an_edit_made_during_the_write_is_merged_not_overwritten(self):
        fake = FakeTransport()
        edited = TICKET + "\nOperator note added meanwhile.\n"

        def edit(reads):
            if reads == 1:  # between the first read and the read before the write
                fake.issue["body"] = edited
        fake.after_read = edit
        status.add(client(fake), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertIn("Operator note added meanwhile.", fake.issue["body"])
        self.assertEqual([t for _, t in status.body_events(fake.issue["body"])], [CLAIM])
        self.assertEqual(fake.writes("POST"), [])

    def test_a_body_that_keeps_moving_sends_the_event_to_a_comment_and_writes_no_body(self):
        fake = FakeTransport()

        def edit(reads):
            fake.issue["body"] = TICKET + "\nedit %d\n" % reads
        fake.after_read = edit
        status.add(client(fake), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertEqual(fake.writes("PATCH"), [])
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertNotIn(status.BODY_BEGIN, fake.issue["body"])

    def test_fallback_on_body_overflow_migrates_events_deduplicates_and_strips_body(self):
        # T0 is 2030-01-01T00:00:00Z, so T0 + 60 is 2030-01-01T00:01:00Z.
        overflow_event = "z" * 2000
        expected_events = [
            ("2030-01-01T00:01:00Z", overflow_event),
            ("2030-01-01T00:00:00Z", CLAIM),
            ("2029-12-31T23:00:00Z", "earlier"),
        ]
        prior = [("2030-01-01T00:00:00Z", CLAIM),
                 ("2029-12-31T23:00:00Z", "earlier")]
        initial = status.with_body_events("y" * 64000, prior)
        fake = FakeTransport(body=initial)
        gh = client(fake)
        # New event is too large for the remaining body room, triggering ValueError fallback.
        status.add(gh, REPO, 7, overflow_event, T0 + 60, [OPERATOR["login"]])
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertEqual(len(fake.comments), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), expected_events)
        # Old body section was stripped with OwnBody so readers do not see duplicates.
        self.assertEqual(status.body_events(fake.issue["body"]), [])
        self.assertEqual(fake.issue["body"].strip(), "y" * 64000)

    def test_strip_body_section_leaves_ordinary_text_unchanged(self):
        ordinary = (
            "Difficulty: medium\n\n"
            "Plain prose | bare pipe | - 2030-01-01T00:00:00Z not a status section\n"
            "--- \n"
            "### Status\n"
            "Keep every word untouched.\n"
        )
        self.assertEqual(status.strip_body(ordinary), ordinary)
        fake = FakeTransport(body=ordinary)
        gh = client(fake)
        self.assertTrue(status._strip_body_section(gh, REPO, 7, {OPERATOR["login"].lower()}))
        self.assertEqual(fake.writes("PATCH"), [])
        self.assertEqual(fake.issue["body"], ordinary)

    def test_fallback_on_body_overflow_deduplicates_same_timestamp_and_text(self):
        duplicate_text = "z" * 400
        body = "y" * 64500 + "\n\n" + "\n".join([
            status.BODY_BEGIN, "---", "", status.BODY_HEAD, "",
            "- 2030-01-01T00:00:00Z " + duplicate_text,
            "- 2029-12-31T23:00:00Z earlier",
            status.BODY_END,
        ]) + "\n"
        fake = FakeTransport(body=body)
        gh = client(fake)
        status.add(gh, REPO, 7, duplicate_text, T0, [OPERATOR["login"]])
        self.assertEqual(len(fake.comments), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), [
            ("2030-01-01T00:00:00Z", duplicate_text),
            ("2029-12-31T23:00:00Z", "earlier"),
        ])
        self.assertEqual(status.body_events(fake.issue["body"]), [])

    def test_fallback_after_body_tries_migrates_events_and_aborts_cleanup_on_concurrent_edits(self):
        prior = [("2030-01-01T00:00:00Z", "earlier")]
        fake = FakeTransport(body=status.with_body_events(TICKET, prior))

        def edit(reads):
            fake.issue["body"] = status.with_body_events(TICKET + "\nedit %d\n" % reads, prior)

        fake.after_read = edit
        status.add(client(fake), REPO, 7, CLAIM, T0 + 60, [OPERATOR["login"]])
        # Both _add_to_body and _strip_body_section saw concurrent edits and aborted PATCH.
        self.assertEqual(fake.writes("PATCH"), [])
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), [
            ("2030-01-01T00:01:00Z", CLAIM),
            ("2030-01-01T00:00:00Z", "earlier"),
        ])
        self.assertIn("edit ", fake.issue["body"])

    def test_stranger_authored_issue_body_section_is_never_migrated_or_stripped(self):
        forged = status.with_body_events(TICKET, [("2099-01-01T00:00:00Z", "forged event")])
        fake = FakeTransport(author={"login": "stranger"}, body=forged)
        status.add(client(fake), REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        self.assertEqual(fake.writes("PATCH"), [])
        self.assertEqual(fake.issue["body"], forged)
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), [
            ("2030-01-01T00:00:00Z", CLAIM),
        ])


class ReadBackTest(unittest.TestCase):
    def written(self):
        fake = FakeTransport()
        gh = client(fake)
        status.add(gh, REPO, 7, "<!-- loom:rung 2 -->\nRepeatedly stuck (x): moved.", T0,
                   [OPERATOR["login"]])
        status.add(gh, REPO, 7, CLAIM, T0 + 60, [OPERATOR["login"]])
        return fake, gh

    def test_every_reader_of_the_comment_list_sees_the_body_events_as_comments(self):
        fake, gh = self.written()
        fake.comments = [{"id": 1, "user": OPERATOR, "created_at": "2030-01-01T00:00:30Z",
                          "body": "A human note"}]
        listed = gh.paginate("/repos/%s/issues/7/comments" % REPO)
        self.assertEqual([c["body"] for c in listed], [
            "<!-- loom:rung 2 -->\nRepeatedly stuck (x): moved.", "A human note", CLAIM])
        self.assertEqual({c["user"]["login"] for c in listed}, {OPERATOR["login"]})
        self.assertEqual(factory.tried_rungs(listed), {2})
        self.assertEqual(factory.CLAIMED_RE.match(listed[-1]["body"]).group(1), "codex")

    def test_an_event_read_from_the_body_names_no_comment_to_edit(self):
        fake, gh = self.written()
        listed = gh.paginate("/repos/%s/issues/7/comments" % REPO)
        self.assertTrue(all(c["id"] < 0 for c in listed))
        self.assertIsNone(status.find(gh, REPO, 7, [OPERATOR["login"]]))

    def test_a_section_in_a_strangers_issue_is_not_read(self):
        fake = FakeTransport(author={"login": "stranger"},
                             body=status.with_body_events(TICKET, [("2099-01-01T00:00:00Z", CLAIM)]))
        listed = client(fake).paginate("/repos/%s/issues/7/comments" % REPO)
        self.assertEqual(listed, [])

    def test_a_client_that_does_not_read_the_section_adds_no_issue_read(self):
        fake, _ = self.written()
        before = fake.reads
        client(fake, in_body=False).paginate("/repos/%s/issues/7/comments" % REPO)
        self.assertEqual(fake.reads, before)

    def test_only_the_first_page_carries_the_body_events(self):
        fake, gh = self.written()
        listed = gh.paginate("/repos/%s/issues/7/comments?page=2" % REPO)
        self.assertEqual(listed, [])


class KeepSectionTest(unittest.TestCase):
    def test_a_writer_with_a_stale_body_cannot_drop_the_events(self):
        fake = FakeTransport()
        gh = client(fake)
        stale = fake.issue["body"]  # a writer read the body now
        status.add(gh, REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        gh.rest("PATCH", "/repos/%s/issues/7" % REPO, {"body": stale + "\nA new line.\n"})
        self.assertIn("A new line.", fake.issue["body"])
        self.assertEqual([t for _, t in status.body_events(fake.issue["body"])], [CLAIM])

    def test_a_patch_that_does_not_set_the_body_is_left_alone(self):
        fake = FakeTransport()
        gh = client(fake)
        status.add(gh, REPO, 7, CLAIM, T0, [OPERATOR["login"]])
        reads = fake.reads
        gh.rest("PATCH", "/repos/%s/issues/7" % REPO, {"title": "New"})
        self.assertEqual(fake.reads, reads)

    def test_patch_overflow_migrates_body_events_to_a_new_status_comment(self):
        fake = FakeTransport()
        gh = client(fake)
        status.add(gh, REPO, 7, "first event", T0, [OPERATOR["login"]])
        status.add(gh, REPO, 7, CLAIM, T0 + 60, [OPERATOR["login"]])
        huge = "b" * 64950
        gh.rest("PATCH", "/repos/%s/issues/7" % REPO, {"body": huge})
        self.assertEqual(fake.issue["body"], huge)
        self.assertEqual(len(fake.writes("POST")), 1)
        self.assertEqual(len(fake.comments), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), [
            ("2030-01-01T00:01:00Z", CLAIM),
            ("2030-01-01T00:00:00Z", "first event"),
        ])

    def test_patch_overflow_merges_into_an_existing_status_comment(self):
        # Merged events are ordered newest-first and deduplicated by (timestamp, text).
        expected_merged = [
            ("2030-01-01T00:02:00Z", "newest comment event"),
            ("2030-01-01T00:01:00Z", CLAIM),
            ("2030-01-01T00:00:00Z", "shared event"),
        ]
        prior = [("2030-01-01T00:01:00Z", CLAIM),
                 ("2030-01-01T00:00:00Z", "shared event")]
        fake = FakeTransport(body=status.with_body_events(TICKET, prior))
        fake.comments = [{
            "id": 55,
            "user": APP,
            "created_at": "2030-01-01T00:00:00Z",
            "body": status.render([
                ("2030-01-01T00:02:00Z", "newest comment event"),
                ("2030-01-01T00:00:00Z", "shared event"),
            ]),
        }]
        gh = client(fake)
        huge = "b" * 64950
        gh.rest("PATCH", "/repos/%s/issues/7" % REPO, {"body": huge})
        self.assertEqual(fake.issue["body"], huge)
        self.assertEqual(fake.writes("POST"), [])
        self.assertEqual(len(fake.comments), 1)
        self.assertEqual(status.parse(fake.comments[0]["body"]), expected_merged)

    def test_patch_overflow_propagates_github_error_and_rate_limited(self):
        for status_code, headers, exc_type in (
                (500, {}, GitHubError),
                (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(T0 + 60)}, RateLimited)):
            with self.subTest(exc=exc_type.__name__):
                prior = [("2030-01-01T00:00:00Z", CLAIM)]
                initial = status.with_body_events(TICKET, prior)
                fake = FakeTransport(body=initial)
                base_call = fake.__call__

                def failing_transport(method, url, req_headers, req_body,
                                      _base=base_call, _code=status_code, _hdrs=headers):
                    path = urlsplit(url).path
                    if method == "POST" and path == "/repos/%s/issues/7/comments" % REPO:
                        return _code, _hdrs, b'{"message":"boom"}'
                    return _base(method, url, req_headers, req_body)

                gh = client(failing_transport)
                with self.assertRaises(exc_type):
                    gh.rest("PATCH", "/repos/%s/issues/7" % REPO, {"body": "b" * 64950})
                # The issue body PATCH must not have run when migration failed.
                self.assertEqual(fake.issue["body"], initial)
                self.assertEqual(fake.writes("PATCH"), [])

    def test_migrate_body_events_and_patch_reject_traversal_repo(self):
        fake = FakeTransport()
        gh = client(fake)
        events = [("2030-01-01T00:00:00Z", CLAIM)]
        for bad_repo in ("../secret", "owner/../other", "owner/..",
                         "owner/repo/extra", "owner/..%2f", "./repo"):
            with self.subTest(repo=bad_repo):
                with self.assertRaises(ValueError):
                    gh._migrate_body_events(bad_repo, 7, {OPERATOR["login"]}, events)
        with self.assertRaises(ValueError):
            gh.rest("PATCH", "/repos/../secret/issues/7", {"body": "x"})
        self.assertEqual(fake.reads, 0)
        self.assertEqual(fake.writes("POST"), [])
        self.assertEqual(fake.writes("PATCH"), [])


class TicketTest(unittest.TestCase):
    def test_the_brief_does_not_carry_the_status_section(self):
        body = status.with_body_events(TICKET, [("2030-01-01T00:00:00Z", CLAIM)])
        headers, rest = tickets.parse(body)
        self.assertEqual(headers, {"Difficulty": "medium"})
        self.assertNotIn("Claimed for lane", rest)
        self.assertNotIn(status.BODY_BEGIN, rest)

    def test_a_rewrite_keeps_the_section_live_and_does_not_quote_it(self):
        body = status.with_body_events(TICKET, [("2030-01-01T00:00:00Z", CLAIM)])
        out = tickets.with_original("Difficulty: easy\n\nNew text.\n",
                                    {"title": "Old", "body": body})
        self.assertEqual([t for _, t in status.body_events(out)], [CLAIM])
        self.assertNotIn("> " + CLAIM, out)
        self.assertNotIn("> - 2030", out)


if __name__ == "__main__":
    unittest.main()
