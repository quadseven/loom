"""Every new comment Loom posts goes through bus/notify.py (loom#1390).

Loom posted 9,738 new comments on the quadseven repos in the 7 days to
2026-10-21, and a new comment emails the operator. Each routine kind was moved
to the status comment by its own ticket, but a new raw POST to an issue's
comments could still appear and grow a new kind. This module fails on one.
"""

import ast
import os
import re
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from bus import notify, station, status, tickets
from tests import test_bus_station as fixtures

ROOT = Path(__file__).resolve().parent.parent
# Where a post could live. tests/ is not a place Loom runs.
SCANNED = ("bus", "dashboard", "dispatch", "lanes")
GATEWAY = "bus/notify.py"

# Direct posts that remain, as {(file, command): (count, why)}. The list only
# shrinks: a count here that is higher than what the scan finds fails the test
# too, so the entry is lowered or removed in the pull request that routes the
# post through bus/notify.py.
ALLOWED = {
    # Lane-side comments run in the lane's own shell, which has no station
    # client; loom#1390 leaves them to a separate ticket.
    ("lanes/run_lane.sh", "gh issue comment"): (
        2, "the answer to a ticket, posted by a lane that has no station client"),
}

# Fresh RECORD comments (claims, beats, hand-off packets: machine-read markers)
# that remain, per file. Each one emails the operator, so a routine marker
# edits the comment it already wrote (loom#3855). The counts only shrink: a
# new RECORD post, or a count here above what the scan finds, fails the test.
RECORD_POSTS = {
    "bus/brain.py": 4,
    "bus/factory.py": 4,
    "bus/lane.py": 3,
    # _write_marker: only a ticket's first build marker; later ones edit it.
    "bus/muse_build.py": 1,
    "bus/station.py": 7,
    "bus/station_beat.py": 1,
    "bus/watch.py": 1,
}

_SHELL_COMMENT = re.compile(r"""gh\s+(issue|pr)\s+comment\b|["'](issue|pr)["']\s*,\s*["']comment["']""")


def _assigned(scope_node):
    """The names a function (or module) assigns, as {name: the values assigned}."""
    assigned = {}
    for node in ast.walk(scope_node):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
            if node.value is not None:
                assigned.setdefault(node.target.id, []).append(node.value)
    return assigned


def _strings(expr, assigned, depth=4):
    """Every string literal in `expr`, following a name to what the scope
    assigned it (`path = base + "/comments"` then `rest("POST", path, ...)`)."""
    for part in ast.walk(expr):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            yield part.value
        elif isinstance(part, ast.Name) and depth:
            for value in assigned.get(part.id, ()):
                yield from _strings(value, assigned, depth - 1)


def _is_comment_post(node, assigned=None):
    """A call that passes "POST" and a path that names an issue's comments."""
    if not isinstance(node, ast.Call):
        return False
    pieces = list(node.args)
    if not any(isinstance(a, ast.Constant) and a.value == "POST" for a in pieces):
        return False
    assigned = assigned or {}
    return any("comments" in text and "/pulls/" not in text
               for arg in pieces for text in _strings(arg, assigned))


def _python_posts(path, rel):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def walk(node, scope, assigned):
        for child in ast.iter_child_nodes(node):
            inner, names = scope, assigned
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = scope + [child.name]
                names = _assigned(child)
            if _is_comment_post(child, assigned):
                found.append((rel, ".".join(scope) or "<module>"))
            walk(child, inner, names)

    walk(tree, [], _assigned(tree))
    return found


def _record_posts(path):
    """notify.post calls in a file whose kind argument is notify.RECORD."""
    count = 0
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "post" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "notify" and node.args
                and isinstance(node.args[-1], ast.Attribute) and node.args[-1].attr == "RECORD"):
            count += 1
    return count


def record_scan():
    """{file: fresh RECORD posts} across the scanned trees."""
    found = {}
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel == GATEWAY or "__pycache__" in rel:
                continue
            count = _record_posts(path)
            if count:
                found[rel] = count
    return found


def scan():
    """Direct posts to an issue's comments: python calls as (file, scope) and
    shell or subprocess uses of `gh issue comment` as (file, command)."""
    posts, commands = [], []
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*")):
            rel = path.relative_to(ROOT).as_posix()
            if not path.is_file() or rel == GATEWAY or "__pycache__" in rel:
                continue
            if path.suffix == ".py":
                posts.extend(_python_posts(path, rel))
            if path.suffix in (".py", ".sh"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    for match in _SHELL_COMMENT.finditer(line):
                        word = match.group(1) or match.group(2)
                        commands.append((rel, "gh %s comment" % word))
    return posts, commands


class RawCommentPostTest(unittest.TestCase):
    def test_no_module_posts_to_an_issues_comments_outside_the_gateway(self):
        posts, commands = scan()
        self.assertEqual(
            posts, [],
            "a direct POST to an issue's comments: post it with bus/notify.post and "
            "a kind (docs/BRAIN.md, 'Where a new comment is posted'), or edit the "
            "status comment with status.add for a routine event")
        counts = {}
        for key in commands:
            counts[key] = counts.get(key, 0) + 1
        allowed = {key: count for key, (count, _) in ALLOWED.items()}
        self.assertEqual(
            counts, allowed,
            "a `gh issue comment` or `gh pr comment` outside the allowlist, or an "
            "allowlist entry above the count found: the list only shrinks")

    def test_every_allowlist_entry_says_why(self):
        for key, (count, why) in ALLOWED.items():
            self.assertGreater(count, 0, key)
            self.assertGreater(len(why.split()), 3, key)

    def test_the_scan_sees_a_raw_post(self):
        # The scan itself must catch the shapes Loom writes, or the test above
        # passes by looking at nothing.
        for source in (
                'gh.rest("POST", "/repos/%s/issues/%d/comments" % (repo, n), {"body": b})',
                'self.gh.rest("POST", "/repos/%s/issues/%d" % (r, n) + "/comments", {})',
                'self._write(gh, "POST", path + "/comments", {"body": b})'):
            tree = ast.parse(source).body[0].value
            self.assertTrue(_is_comment_post(tree), source)
        # A path built in a variable first, one or two names deep.
        for source in (
                'path = "/repos/%s/issues/%d/comments" % (r, n)\ngh.rest("POST", path, {})',
                'base = "/repos/%s/issues/%d" % (r, n)\npath = base + "/comments"\n'
                'self.gh.rest("POST", path, body)',
                'url = f"/repos/{r}/issues/{n}/comments"\ngh.rest("POST", url, {"body": b})'):
            module = ast.parse(source)
            self.assertTrue(_is_comment_post(module.body[-1].value, _assigned(module)), source)
        for source in (
                'gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (r, n), {})',
                'gh.rest("POST", "/repos/%s/issues/%d/labels" % (r, n), {})',
                'gh.rest("POST", "/repos/%s/pulls/%d/comments/%d/replies" % (r, n, c), {})',
                'gh.rest("GET", "/repos/%s/issues/%d/comments" % (r, n))'):
            tree = ast.parse(source).body[0].value
            self.assertFalse(_is_comment_post(tree), source)
        self.assertTrue(_SHELL_COMMENT.search('gh issue comment "$N" --body x'))
        self.assertTrue(_SHELL_COMMENT.search('subprocess.run(["gh", "pr", "comment", "3"])'))


class RecordPostRatchetTest(unittest.TestCase):
    def test_fresh_record_posts_only_shrink(self):
        self.assertEqual(
            record_scan(), RECORD_POSTS,
            "a fresh notify.RECORD comment outside RECORD_POSTS, or an entry above "
            "the count found: edit the marker comment already on the ticket "
            "(bus/muse_build.py _write_marker, bus/lane.py heartbeat) and lower the count")

    def test_the_ratchet_sees_a_record_post(self):
        for source, want in (('notify.post(gh, r, n, body, notify.RECORD)', 1),
                             ('notify.post(self.gh, r, n, b,\n            notify.RECORD).data', 1),
                             ('notify.post(gh, r, n, body, notify.HELD)', 0),
                             ('gh.rest("PATCH", path, {"body": b})', 0)):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "m.py"
                path.write_text(source + "\n", encoding="utf-8")
                self.assertEqual(_record_posts(path), want, source)


class GatewayTest(unittest.TestCase):
    class Client:
        def __init__(self):
            self.calls = []

        def rest(self, method, path, body=None, **kw):
            self.calls.append((method, path, body))
            return "response"

    def test_a_kind_outside_the_outcome_set_is_refused_and_posts_nothing(self):
        gh = self.Client()
        for kind in ("routine", "lane-opened-a-pull-request", "", None, "FAILURE"):
            with self.assertRaises(notify.UnknownKind):
                notify.post(gh, "owner/repo", 7, "hello", kind)
        self.assertEqual(gh.calls, [])

    def test_a_known_kind_posts_one_comment_on_the_issue(self):
        for kind in notify.KINDS:
            gh = self.Client()
            self.assertEqual(notify.post(gh, "owner/repo", "7", "hello", kind), "response")
            self.assertEqual(gh.calls, [("POST", "/repos/owner/repo/issues/7/comments",
                                         {"body": "hello"})])

    def test_a_body_with_nothing_visible_is_refused_and_posts_nothing(self):
        # A marker-only comment renders empty on GitHub and still emails the
        # operator a blank notification.
        gh = self.Client()
        for body in ("<!-- loom:remote-claim v1 muse 393 1794898097.761 -->",
                     "<!-- loom:a -->\n\n<!-- loom:b -->\n",
                     "", "   \n\t \n", None,
                     "<details></details>",
                     "<details>\n<summary></summary>\n<!-- loom:x -->\n</details>",
                     "<!-- an unclosed comment hides the rest\nof the body"):
            with self.assertRaises(notify.EmptyComment, msg=repr(body)):
                notify.post(gh, "owner/repo", 7, body, notify.RECORD)
        self.assertEqual(gh.calls, [])

    def test_a_body_with_visible_text_posts(self):
        for body in ("hello",
                     "<!-- loom:remote-claim v1 muse 4 1000.000 -->\nClaimed by remote lane muse.",
                     "<details><summary>Logs</summary></details>",
                     "<details>\n<summary>Why</summary>\nBecause.\n</details>"):
            gh = self.Client()
            self.assertEqual(notify.post(gh, "owner/repo", 7, body, notify.RECORD), "response")
            self.assertEqual(gh.calls, [("POST", "/repos/owner/repo/issues/7/comments",
                                         {"body": body})])

    def test_visible_text_strips_markers_and_empty_shells(self):
        self.assertEqual(notify.visible_text("<!-- loom:x -->\nHi <!-- y --> there\n"),
                         "Hi  there")
        self.assertEqual(notify.visible_text("<details><summary></summary></details>"), "")
        self.assertEqual(notify.visible_text(None), "")
        self.assertEqual(notify.visible_text("<!-- x -->" + chr(0x200B) + "&nbsp;\n"), "")

    def test_the_kind_constants_are_the_kinds(self):
        named = {value for name, value in vars(notify).items()
                 if name.isupper() and isinstance(value, str) and name != "KINDS"}
        self.assertEqual(named, set(notify.KINDS))

    def test_every_kind_has_a_row_in_the_brain_doc(self):
        doc = (ROOT / "docs" / "BRAIN.md").read_text(encoding="utf-8")
        section = doc.split("## Where a new comment is posted", 1)[1]
        for kind in notify.KINDS:
            self.assertIn("| `%s` |" % kind, section, kind)

    def test_the_terminal_kinds_are_the_outcomes_that_may_email(self):
        # The notification diet (loom#3856): merged, closed, blocked and
        # needs-human outcomes only; routine and record kinds never email.
        terminal = {notify.MERGED, notify.SHIPPED, notify.VERIFIED, notify.CLOSED,
                    notify.ASK, notify.HELD, notify.FAILURE, notify.RUNAWAY,
                    notify.PROOF_REFUSED}
        self.assertEqual(set(notify.TERMINAL_KINDS), terminal)
        for kind in terminal:
            self.assertTrue(notify.is_terminal(kind), kind)
        for kind in (notify.STATUS, notify.RECORD, notify.JOURNAL, notify.NOTE,
                     notify.REPORT, notify.DIGEST, notify.EVIDENCE, notify.ANSWER,
                     notify.SOURCE, notify.REPAIR, notify.REVIEW_REQUEST,
                     notify.FIX_BRIEF, notify.PROOF, notify.AUDIT, notify.REOPENED):
            self.assertFalse(notify.is_terminal(kind), kind)
        self.assertLessEqual(set(notify.TERMINAL_KINDS), set(notify.KINDS))
        doc = (ROOT / "docs" / "BRAIN.md").read_text(encoding="utf-8")
        section = doc.split("## Where a new comment is posted", 1)[1]
        self.assertIn("TERMINAL_KINDS", section)
        self.assertIn("record_event", section)


class JournalRouteTest(unittest.TestCase):
    """The notification diet (loom#3856): a non-terminal note goes to the
    journal route the station registers, and posts only as a fallback."""

    class Client:
        def __init__(self, route=None):
            self.posts = []
            if route is not None:
                self.journal_route = route

        def rest(self, method, path, body=None, **_):
            self.posts.append((method, path, body))
            return type("R", (), {"data": {"id": 1}, "status": 201})()

    def test_the_diverted_kinds_are_non_terminal_and_never_a_record(self):
        self.assertEqual(set(notify.JOURNAL_KINDS), {notify.NOTE, notify.SOURCE, notify.REPAIR})
        self.assertFalse(set(notify.JOURNAL_KINDS) & set(notify.TERMINAL_KINDS))

    def test_a_routine_note_goes_to_the_journal_and_posts_no_comment(self):
        seen = []

        def route(repo, number, body, kind):
            seen.append((repo, number, body, kind))
            return {"id": 9}

        for kind in sorted(notify.JOURNAL_KINDS):
            client = self.Client(route)
            made = notify.post(client, "o/r", 5, "a routine note", kind)
            self.assertFalse(made)
            self.assertEqual(made.data, {})
            self.assertEqual(client.posts, [], kind)
        self.assertEqual([k for _, _, _, k in seen], sorted(notify.JOURNAL_KINDS))
        self.assertEqual(seen[0][:3], ("o/r", 5, "a routine note"))

    def test_a_terminal_or_record_kind_still_posts_with_a_route(self):
        taken = []
        client = self.Client(lambda *a: taken.append(a) or {"id": 1})
        for kind in (notify.MERGED, notify.CLOSED, notify.ASK, notify.HELD, notify.RECORD,
                     notify.STATUS, notify.REVIEW_REQUEST, notify.REPORT):
            notify.post(client, "o/r", 5, "text %s" % kind, kind)
        self.assertEqual(taken, [])
        self.assertEqual(len(client.posts), 8)

    def test_no_route_means_the_note_posts(self):
        client = self.Client()
        notify.post(client, "o/r", 5, "a note", notify.NOTE)
        self.assertEqual([m for m, _, _ in client.posts], ["POST"])

    def test_a_route_that_declines_or_fails_leaves_the_note_posted(self):
        for route in (lambda *a: None, self._boom):
            client = self.Client(route)
            notify.post(client, "o/r", 5, "a note", notify.SOURCE)
            self.assertEqual([m for m, _, _ in client.posts], ["POST"])

    @staticmethod
    def _boom(*_):
        raise ValueError("journal write refused")

    def test_a_caller_that_reads_its_comment_back_opts_out(self):
        client = self.Client(lambda *a: {"id": 1})
        made = notify.post(client, "o/r", 5, "a note", notify.NOTE, divert=False)
        self.assertTrue(made)
        self.assertEqual(len(client.posts), 1)

    def test_a_mock_client_never_counts_as_having_a_route(self):
        client = mock.MagicMock()
        notify.post(client, "o/r", 5, "a note", notify.NOTE)
        client.rest.assert_called_once()


class StationJournalRouteTest(fixtures.Base):
    def setUp(self):
        super().setUp()
        # A station signs in as an App, which names its own login; the test
        # client has a plain token, so the login comes from the environment.
        patched = mock.patch.dict(os.environ, {"LOOM_GITHUB_LOGIN": "loom-bot"})
        patched.start()
        self.addCleanup(patched.stop)

    def runner(self):
        return station.Station(fixtures.GitHub("token", transport=self.fake), self.settings)

    def test_a_station_note_goes_to_the_goal_homes_journal_not_the_ticket(self):
        self.fake.add(12, state="running")
        self.fake.add(30, state="running")
        runner = self.runner()
        runner._goals = [(fixtures.REPO, {"number": 30})]
        runner._comment(fixtures.REPO, 12, "A fix round pushed quietly.", notify.NOTE)
        self.assertEqual(self.fake.comments[12], [])
        [journal_comment] = self.fake.comments[30]
        self.assertIn("%s#12 (note): A fix round pushed quietly." % fixtures.REPO,
                      journal_comment["body"])
        self.assertIn(", station", journal_comment["body"])

    def test_a_terminal_note_still_posts_on_the_ticket(self):
        self.fake.add(12, state="running")
        runner = self.runner()
        runner._goals = [(fixtures.REPO, {"number": 30})]
        runner._comment(fixtures.REPO, 12, "Merged: the change landed.", notify.MERGED)
        self.assertEqual([c["body"] for c in self.fake.comments[12]],
                         ["Merged: the change landed."])

    def test_a_repo_with_no_goal_home_posts_the_note_as_before(self):
        self.fake.add(12, state="running")
        runner = self.runner()
        runner._goals = []
        runner._comment(fixtures.REPO, 12, "A note nobody journals.", notify.NOTE)
        self.assertEqual([c["body"] for c in self.fake.comments[12]], ["A note nobody journals."])


class FirstPullRequestTest(fixtures.Base):
    def test_a_lanes_first_pull_request_is_a_status_event_not_a_new_comment(self):
        self.fake.add(12, state="running")
        name = tickets.ticket_name(fixtures.REPO, 12, 1)
        self.write(self.inbox("codex", "done", name + ".md"),
                   tickets.render_brief(fixtures.REPO, self.fake.issues[12], "codex", 1))
        self.fake.pulls = [{"html_url": "https://example.com/pull/99"}]
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.fake.names(12), ["loom:ticket", "lane:codex", "loom:pr"])
        # One comment, the ticket's status comment, which later events edit.
        self.assertEqual([status.is_status(c["body"]) for c in self.fake.comments[12]], [True])
        self.assertEqual([text for _, text in status.parse(self.fake.comments[12][0]["body"])],
                         ["Lane codex opened a pull request: https://example.com/pull/99"])

    def test_a_first_pull_request_adds_no_comment_to_a_ticket_with_a_status_comment(self):
        self.fake.add(12, state="running")
        self.fake.comments[12] = [{"id": 1, "body": status.render(
            [("2030-01-01T00:00:00Z", "Claimed for lane codex")]),
            "user": {"login": fixtures.AUTHORS[0]}, "created_at": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-01T00:00:00Z"}]
        name = tickets.ticket_name(fixtures.REPO, 12, 1)
        self.write(self.inbox("codex", "done", name + ".md"),
                   tickets.render_brief(fixtures.REPO, self.fake.issues[12], "codex", 1))
        self.fake.pulls = [{"html_url": "https://example.com/pull/99"}]
        self.run_pass()
        self.assertEqual(len(self.fake.comments[12]), 1)
        self.assertEqual([m for m, p in self.fake.calls
                          if m == "POST" and p.endswith("/issues/12/comments")], [])


if __name__ == "__main__":
    unittest.main()
