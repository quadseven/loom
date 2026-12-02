"""A status pull request whose body names tickets in two repos is listed as blocked."""
from __future__ import annotations

import json
import os
import sys
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bus import brain
from bus.github import GitHub
from test_bus_station import AUTHORS, Base, REPO


def reply(body):
    return 200, {}, json.dumps(body).encode()


OTHER_REPO = "example-owner/other-repo"  # leak-guard-allow: the case under test
ANOTHER_REPO = "example-owner/another-repo"  # leak-guard-allow: the case under test
STATUS_REPO = "example-owner/status-repo"


class OtherRepoRefsTransport:
    def __init__(self):
        self.calls = []
        self.pull = {"number": 6, "title": "Build fix", "state": "open", "draft": False,
                     "user": {"login": AUTHORS[0]},
                     # Two Refs lines naming tickets in two different repos.
                     "body": ("Refs %s#3\nRefs %s#4\n" % (OTHER_REPO, ANOTHER_REPO)),  # leak-guard-allow
                     "head": {"ref": "loom/5-x", "sha": "head5"},
                     "base": {"repo": {"full_name": REPO}}}

    def __call__(self, method, url, headers, body):
        path = urlsplit(url).path
        self.calls.append((method, path))
        if method == "GET" and path == "/repos/%s/issues" % REPO:
            return reply([])
        if method == "GET" and path == "/repos/%s/pulls" % REPO:
            return reply([self.pull])
        if method == "GET" and path == "/repos/%s/issues/6" % REPO:
            return reply(self.pull)
        if method == "POST" and path == "/graphql":
            return reply({"data": {"repository": {
                "p6": {"commits": {"nodes": [{"commit": {
                    "committedDate": "2030-01-01T00:00:00Z",
                    "statusCheckRollup": {"state": "SUCCESS"}}}]},
                    "reviews": {"nodes": []}, "reviewThreads": {"totalCount": 0, "nodes": []},
                    "comments": {"totalCount": 0, "nodes": []}}}}})
        return reply([] if method == "GET" else {})


class OtherRepoRefsStatusTest(unittest.TestCase):
    def test_status_lists_a_two_repo_refs_pull_as_blocked(self):
        transport = OtherRepoRefsTransport()
        report = brain.status(
            GitHub("token", transport=transport), [REPO, STATUS_REPO], REPO,
            env={"LOOM_BRIEF_AUTHORS": AUTHORS[0]}, authors=AUTHORS[:1])
        repo_section = report.split("## %s" % REPO, 1)[1].split("\n## %s" % STATUS_REPO, 1)[0]
        section = repo_section.split("### Pull requests", 1)[1].split("\n###", 1)[0]
        self.assertIn("- #6 Build fix - blocked: ticket references span multiple repositories", section)
        self.assertIn("## %s" % STATUS_REPO, report)
        self.assertIn(("GET", "/repos/%s/issues" % STATUS_REPO), transport.calls)
        self.assertTrue(brain._loom_head_ok(
            REPO, transport.pull, {}, {"LOOM_BRIEF_AUTHORS": AUTHORS[0]}))


class SameRepoRefsTransport:
    def __init__(self):
        self.pull = {"number": 7, "title": "Build fix", "state": "open", "draft": False,
                     "user": {"login": AUTHORS[0]},
                     # Two Refs lines naming two different tickets in the same repo.
                     "body": ("Refs %s#3\nRefs %s#4\n" % (REPO, REPO)),  # leak-guard-allow: the case under test
                     "head": {"ref": "loom/7-x", "sha": "head7"},
                     "base": {"repo": {"full_name": REPO}}}

    def __call__(self, method, url, headers, body):
        path = urlsplit(url).path
        if method == "GET" and path == "/repos/%s/issues" % REPO:
            return reply([])
        if method == "GET" and path == "/repos/%s/pulls" % REPO:
            return reply([self.pull])
        if method == "GET" and path == "/repos/%s/issues/7" % REPO:
            return reply(self.pull)
        if method == "POST" and path == "/graphql":
            return reply({"data": {"repository": {
                "p7": {"commits": {"nodes": [{"commit": {
                    "committedDate": "2030-01-01T00:00:00Z",
                    "statusCheckRollup": {"state": "SUCCESS"}}}]},
                    "reviews": {"nodes": []}, "reviewThreads": {"totalCount": 0, "nodes": []},
                    "comments": {"totalCount": 0, "nodes": []}}}}})
        return reply([] if method == "GET" else {})


class SameRepoRefsStatusTest(unittest.TestCase):
    def test_status_lists_a_same_repo_conflicting_refs_pull_as_blocked(self):
        report = brain.status(
            GitHub("token", transport=SameRepoRefsTransport()), [REPO], REPO,
            env={"LOOM_BRIEF_AUTHORS": AUTHORS[0]}, authors=AUTHORS[:1])
        section = report.split("### Pull requests", 1)[1].split("\n###", 1)[0]
        self.assertIn("- #7 Build fix - blocked: pull request has conflicting ticket references", section)

    @unittest.skipUnless(sys.get_int_max_str_digits(), "integer string conversion limit is disabled")
    def test_status_surfaces_ticket_ref_parse_errors(self):
        transport = SameRepoRefsTransport()
        digits = "9" * (sys.get_int_max_str_digits() + 1)
        transport.pull["body"] = "Refs %s#%s" % (REPO, digits)
        with self.assertRaisesRegex(ValueError, "integer string conversion"):
            brain.status(
                GitHub("token", transport=transport), [REPO], REPO,
                env={"LOOM_BRIEF_AUTHORS": AUTHORS[0]}, authors=AUTHORS[:1])


if __name__ == "__main__":
    unittest.main()
