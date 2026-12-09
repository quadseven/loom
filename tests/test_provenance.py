"""Every post the bus makes names its identity, engine, model, lane and run
(loom#3525)."""
import json
import os
import re
import unittest
from unittest import mock

from bus import github, notify, provenance, signature

# Built from pieces so no literal path or host sits in the source: the values
# the block must refuse are exactly what the leak scan looks for.
BAD = ("/" + "Users" + "/someone/dir", "host" + ".internal" + ".example", "ghp_abcdef123456",
       "two words", "", None, "../x", "sk-abc123")


class Transport:
    def __init__(self):
        self.sent = []

    def __call__(self, method, url, headers, payload):
        self.sent.append((method, url, json.loads(payload) if payload else None))
        return 201, {}, b"{}"


def client():
    t = Transport()
    gh = github.GitHub("tok", transport=t)
    return gh, t


class Block(unittest.TestCase):
    def test_an_unknown_field_prints_unknown_never_a_guess(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            text = provenance.stamp("Body.", {"lane": "station"})
        self.assertIn("Posted by: unknown, engine unknown, model unknown, lane station, run unknown", text)
        self.assertEqual(provenance.parse(text)["model"], "unknown")

    def test_a_value_that_is_not_a_plain_token_is_unknown(self):
        for bad in BAD:
            with self.subTest(bad=bad):
                got = provenance.parse(provenance.stamp("x", {"model": bad}, env={}))
                self.assertEqual(got["model"], "unknown")

    def test_the_fields_fall_back_to_the_environment(self):
        env = {"LOOM_ENGINE": "codex", "LOOM_MODEL": "m-1", "LOOM_RUN_ID": "run-9"}
        got = provenance.parse(provenance.stamp("x", {"lane": "lane-spark"}, env=env))
        self.assertEqual(got, {"identity": "unknown", "engine": "codex", "model": "m-1",
                               "lane": "lane-spark", "run": "run-9"})

    def test_stamping_twice_leaves_one_block_and_the_newest_fields(self):
        once = provenance.stamp("Body.\n\n<!-- m -->", {"model": "a"}, env={})
        twice = provenance.stamp(once, {"model": "b"}, env={})
        self.assertEqual(twice.count("Posted by:"), 1)
        self.assertEqual(twice.count("loom:provenance"), 1)
        self.assertEqual(provenance.parse(twice)["model"], "b")
        self.assertTrue(twice.endswith("\n<!-- m -->"), "a marker stays the last line")
        self.assertEqual(provenance.strip(twice), "Body.\n\n<!-- m -->")
        for body in ("A", "A\n", "A\n\nPart of #2\n", "<!-- m -->\nA", "A\n\n<!-- m -->\n<!-- n -->\n"):
            self.assertEqual(provenance.strip(provenance.stamp(body, env={})), body)

    def test_ordinary_text_and_model_names_come_back_unchanged(self):
        for value in ("claude-opus-4.5", "gpt-5.1", "lane-spark", "run-9", "loom-app[bot]", "a|b"[:1]):
            self.assertEqual(provenance.clean(value), value)
        for text in ("plain words", "a | b", "line one\nline two\n", "see Posted by me", "<!-- m -->",
                     "x\n<!-- loom:other {} -->"):
            self.assertEqual(provenance.strip(text), text)
            self.assertEqual(provenance.strip(provenance.stamp(text, env={})), text)

    def test_a_chat_message_that_brings_its_own_posted_by_line_gets_the_real_one(self):
        forged = "hello\nPosted by: someone, engine x, model y, lane z, run 1"
        got = provenance.chat(forged, {"lane": "station", "model": "m1"}, env={})
        self.assertEqual(got.count("Posted by:"), 1)
        self.assertTrue(got.endswith("model m1, lane station, run unknown"))
        self.assertEqual(provenance.chat(got, {"lane": "station", "model": "m1"}, env={}), got)

    def test_a_chat_line_that_would_say_nothing_is_left_out(self):
        # loom#3944: every Loom message ended in an all-unknown line.
        self.assertEqual(provenance.line({"lane": "station"}, env={}), "")
        self.assertEqual(provenance.chat("hello", {"lane": "station"}, env={}), "hello")
        # A forged all-unknown line is still removed, never kept.
        self.assertEqual(provenance.chat("hello\nPosted by: unknown, engine unknown",
                                         {"lane": "station"}, env={}), "hello")

    def test_a_chat_line_with_one_real_field_is_kept(self):
        for known in ({"lane": "station", "engine": "opencode"}, {"lane": "station", "model": "m1"},
                      {"lane": "station", "run": "r1"}, {"lane": "station", "identity": "x[bot]"}):
            with self.subTest(known=known):
                text = provenance.chat("hello", known, env={})
                self.assertTrue(text.startswith("hello\nPosted by: "), text)
                self.assertIn("lane station", text)

    def test_the_block_is_ascii(self):
        self.assertTrue(provenance.stamp("x", {"model": "\u2014"}, env={}).isascii())


class EveryPostPath(unittest.TestCase):
    """One row per write shape the bus uses. A shape that skips the block fails."""
    POSTS = [
        ("/repos/o/r/issues", {"title": "t", "body": "text"}),
        ("/repos/o/r/pulls", {"title": "t", "body": "text"}),
        ("/repos/o/r/issues/5/comments", {"body": "text"}),
        ("/repos/o/r/pulls/5/comments", {"body": "text", "path": "a", "line": 1}),
        ("/repos/o/r/pulls/5/comments/7/replies", {"body": "text"}),
        ("/repos/o/r/pulls/5/reviews", {"body": "text", "event": "COMMENT"}),
    ]

    def test_each_new_post_carries_the_block(self):
        for path, body in self.POSTS:
            with self.subTest(path=path):
                gh, t = client()
                gh.provenance.update({"lane": "station"})
                gh.rest("POST", path, body)
                sent = t.sent[-1][2]["body"]
                self.assertTrue(sent.startswith("text"))
                self.assertEqual(provenance.parse(sent)["lane"], "station")

    def test_a_graphql_comment_carries_the_block(self):
        for mutation in ("addComment", "addPullRequestReviewThreadReply", "addPullRequestReview"):
            with self.subTest(mutation=mutation):
                gh, t = client()
                gh.rest("POST", "/graphql", {"query": "mutation { %s(input: {}) { x } }" % mutation,
                                             "variables": {"body": "text", "id": "N"}})
                self.assertTrue(provenance.has(t.sent[-1][2]["variables"]["body"]))

    def test_a_body_with_no_visible_text_is_still_refused(self):
        gh, t = client()
        with self.assertRaises(notify.EmptyComment):
            gh.rest("POST", "/repos/o/r/issues/5/comments", {"body": "<!-- marker -->"})
        self.assertEqual(t.sent, [])

    def test_labels_without_text_are_left_alone(self):
        gh, t = client()
        gh.rest("POST", "/repos/o/r/issues/5/labels", {"labels": ["a"]})
        for _, _, body in t.sent:
            self.assertNotIn("loom:provenance", json.dumps(body))

    def test_an_edit_keeps_the_block(self):
        for path in ("/repos/o/r/issues/comments/9", "/repos/o/r/pulls/comments/9"):
            with self.subTest(path=path):
                gh, t = client()
                gh.rest("PATCH", path, {"body": "text"})
                self.assertTrue(provenance.has(t.sent[-1][2]["body"]))

    def test_an_issue_body_edit_is_left_as_the_caller_wrote_it(self):
        gh, t = client()
        gh.rest("PATCH", "/repos/o/r/issues/5", {"body": "Model: x\n\nBody"})
        self.assertEqual(t.sent[-1][2]["body"], "Model: x\n\nBody")

    def test_a_reader_sees_the_words_it_posted_not_the_block(self):
        stamped = provenance.stamp("Held for the brain.", {"lane": "station"}, env={})

        class Answer:
            def __call__(self, method, url, headers, payload):
                return 200, {}, json.dumps([{"id": 1, "body": stamped}]).encode()

        gh = github.GitHub("tok", transport=Answer())
        got = gh.rest("GET", "/repos/o/r/issues/5/comments").data
        self.assertEqual(got[0]["body"], "Held for the brain.")
        self.assertEqual(got[0]["provenance"]["lane"], "station")

    def test_the_client_names_its_own_app_login(self):
        gh, t = client()
        gh._app_login = "loom-app[bot]"
        gh.rest("POST", "/repos/o/r/issues/5/comments", {"body": "text"})
        self.assertEqual(provenance.parse(t.sent[-1][2]["body"])["identity"], "loom-app[bot]")

    def test_no_new_module_posts_around_the_client(self):
        """A write that does not go through GitHub.rest (or the two station
        chat primitives) skips the block. These modules send a POST of their
        own, each to a model or dashboard endpoint, never to GitHub or chat; a
        module not listed fails until someone checks which it is."""
        known = {"fabric.py", "fabric_reviews.py", "meter.py", "scope_fit.py", "urgency.py",
                 "github.py", "station.py"}
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        direct = re.compile(r"method=\"POST\"|\"gh\",\s*\"api\"[^\n]*\"(?:-X|--method)\"")
        found = set()
        for name in sorted(os.listdir(os.path.join(here, "bus"))):
            if name.endswith(".py"):
                with open(os.path.join(here, "bus", name), encoding="utf-8") as fh:
                    if direct.search(fh.read()):
                        found.add(name)
        self.assertEqual(found - known, set(), "unreviewed direct POST in bus/")

    def test_the_station_chat_primitives_stamp_every_message(self):
        from bus import station
        sent = []

        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        class Opener:
            def open(self, req, timeout=None):
                sent.append(json.loads(req.data) if req.data else None)
                return Resp()

        with mock.patch.object(station, "_OPENER", Opener()):
            station.post_webhook("https://" + "hook.invalid" + "/x", {"content": "hello"})
            station.discord_call("POST", "/channels/1/messages", "t", {"content": "x" * 5000})
            station.discord_call("PUT", "/channels/1/pins/2", "t", None)
        self.assertEqual(len(sent), 3)
        sent = [b for b in sent if b]
        self.assertEqual(len(sent), 2)
        for body in sent:
            # With nothing known but the lane, no line is added (loom#3944).
            self.assertNotIn("Posted by:", body["content"])
            self.assertLessEqual(len(body["content"]), station.DISCORD_MAX)

    def test_the_station_chat_primitives_keep_a_line_that_says_something(self):
        from bus import station
        sent = []

        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        class Opener:
            def open(self, req, timeout=None):
                sent.append(json.loads(req.data) if req.data else None)
                return Resp()

        with mock.patch.object(station, "_OPENER", Opener()), \
                mock.patch.dict(os.environ, {"LOOM_MODEL": "m1"}):
            station.post_webhook("https://" + "hook.invalid" + "/x", {"content": "hello"})
        self.assertRegex(sent[0]["content"].splitlines()[-1], r"^Posted by: .*model m1, lane station")


class ShippedNote(unittest.TestCase):
    def test_the_authoring_lane_and_model_come_from_the_pull_request_signature(self):
        body = "Why.\n\nSigned: lane-spark, model claude-x-1"
        self.assertEqual(signature.authored_by(body), ("lane-spark", "claude-x-1"))

    def test_an_unsigned_or_odd_signature_is_unknown(self):
        self.assertEqual(signature.authored_by("no signature"), ("unknown", "unknown"))
        self.assertEqual(signature.authored_by("Signed: lane-a, model /" + "Users" + "/x/y"),
                         ("lane-a", "unknown"))


if __name__ == "__main__":
    unittest.main()
