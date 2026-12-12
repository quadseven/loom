"""Write-time refusal of private tracker references at the shared GitHub
REST boundary (loom#3843).

The deny-list contents never appear here: the tracker and owner names are
invented placeholders, and every reference is built, never written as a
literal `owner/name#N` (the leak scan refuses that shape in fixtures).
"""
import json
import unittest
from unittest import mock

from bus import journal
from bus.github import GitHub, GitHubError, PrivateTrackerReference, Response
from unstamped import bare

TRACKER = "hidden-tracker"
OWNER = "example-owner"
TARGET = "quadseven/loom"


def ref(repo, number):
    return "%s#%d" % (repo, number)


class TrackerReferenceGuardTest(unittest.TestCase):
    def client(self, target_private=False):
        calls = []
        gh = GitHub("test-token")
        gh.app = object()  # Bot writes use the App path.

        def rest(method, path, body=None, etag=None, ok=()):
            calls.append((method, path, body))
            if method == "GET" and path.startswith("/installation/repositories"):
                return Response(200, {"repositories": [
                    {"private": True, "full_name": OWNER + "/" + TRACKER},
                    {"private": False, "full_name": OWNER + "/public-repo"},
                ]})
            if method == "GET" and path.startswith("/repos/"):
                repo = path.removeprefix("/repos/")
                return Response(200, {"private": target_private if repo == TARGET else False})
            return Response(201, {"id": 1})

        gh._rest = rest
        return gh, calls

    def test_comment_create_with_tracker_reference_is_scrubbed(self):
        gh, calls = self.client()
        body = "Evidence sits in " + ref(OWNER + "/" + TRACKER, 42) + "."
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        # Private tracker references from the installation are scrubbed,
        # not refused: the write goes through with the reference hidden.
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, ["Evidence sits in issue 42 of a private repo."])

    def test_bare_tracker_reference_is_refused(self):
        # The tracker name is also a deny-listed term, so a bare name#N
        # reference is still refused. Deny-listed terms are unchanged.
        gh, calls = self.client()
        body = "See " + ref(TRACKER, 42) + " for the details."
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_bare_tracker_reference_is_written_unchanged(self):
        # The tracker name is only in the installation list, not the deny
        # list. Bare name#N references are not scrubbed by the body scrubber
        # (only owner/name#N and owner/name/issues/N are), so the write
        # goes through unchanged.
        gh, calls = self.client()
        body = "See " + ref(TRACKER, 42) + " for the details."
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, [body])

    def test_bare_reference_matches_owner_qualified_deny_term(self):
        gh, calls = self.client()
        body = "See " + ref(TRACKER, 42) + " for the details."
        with mock.patch("bus.github.read_ssm", return_value=OWNER + "/" + TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_tracker_issue_url_is_refused(self):
        # The tracker name is also a deny-listed term, so the URL is still
        # refused. Deny-listed terms are unchanged.
        gh, calls = self.client()
        url = "https://github.com/%s/%s/issues/%d" % (OWNER, TRACKER, 42)
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                        {"body": "Linked at " + url})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_tracker_issue_url_is_scrubbed(self):
        # The tracker name is only in the installation list, not the deny
        # list. The URL matches _PUBLIC_ISSUE_REF (owner/name/issues/N) and
        # is scrubbed to "issue N of a private repo".
        gh, calls = self.client()
        url = "https://github.com/%s/%s/issues/%d" % (OWNER, TRACKER, 42)
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                    {"body": "Linked at " + url})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, ["Linked at https://github.com/issue 42 of a private repo"])

    def test_tracker_pull_url_is_refused(self):
        # The tracker name is also a deny-listed term, so the URL is still
        # refused. Deny-listed terms are unchanged.
        gh, calls = self.client()
        url = "https://github.com/%s/%s/pull/%d" % (OWNER, TRACKER, 42)
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                        {"body": "Linked at " + url})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_tracker_pull_url_is_written_unchanged(self):
        # The tracker name is only in the installation list. A /pull/ URL
        # does not match _PUBLIC_ISSUE_REF (only /issues/), so it is not
        # scrubbed and passes through unchanged.
        gh, calls = self.client()
        url = "https://github.com/%s/%s/pull/%d" % (OWNER, TRACKER, 42)
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                    {"body": "Linked at " + url})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, ["Linked at " + url])

    def test_installation_private_repository_list_is_the_production_source(self):
        references = (
            ref(TRACKER, 42),
            ref(OWNER + "/" + TRACKER, 42),
            "https://github.com/%s/%s/issues/42" % (OWNER, TRACKER),
        )
        for reference in references:
            with self.subTest(reference_shape=reference.split("/")[-1].split("#")[0]):
                gh, calls = self.client()
                with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
                    gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                            {"body": "See " + reference + "."})
                self.assertIn(("GET", "/installation/repositories?per_page=100", None), calls)
                posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
                self.assertEqual(len(posted), 1)
                # owner/name#N is scrubbed; bare name#N and github.com URLs
                # pass through unchanged (the body scrubber only rewrites
                # owner/name#N references to private repos).
                if "/" in reference.split("#")[0]:
                    self.assertIn("issue 42 of a private repo", posted[0])
                    self.assertNotIn(reference, posted[0])
                else:
                    self.assertIn(reference, posted[0])

    def test_empty_installation_private_repository_list_fails_closed(self):
        gh, calls = self.client()
        gh._rest = lambda method, path, body=None, etag=None, ok=(): (
            Response(200, {"private": False}) if path.startswith("/repos/")
            else Response(200, {"repositories": []}))
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            with self.assertRaisesRegex(GitHubError, "private tracker list is empty"):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                        {"body": "A harmless public note."})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_issue_create_with_tracker_reference_is_refused(self):
        gh, calls = self.client()
        body = "Migrated from " + ref(OWNER + "/" + TRACKER, 7) + "."
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues" % TARGET,
                        {"title": "A public title", "body": body})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_issue_edit_with_tracker_reference_is_refused(self):
        gh, calls = self.client()
        body = "Updated from " + ref(OWNER + "/" + TRACKER, 7) + "."
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("PATCH", "/repos/%s/issues/12" % TARGET, {"body": body})
        self.assertFalse(any(c[0] == "PATCH" for c in calls))

    def test_pull_request_create_with_tracker_reference_in_title_is_refused(self):
        gh, calls = self.client()
        title = "Follow-up to " + ref(OWNER + "/" + TRACKER, 7)
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/pulls" % TARGET,
                        {"title": title, "body": "A clean body.",
                         "head": "a-branch", "base": "main"})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_pull_request_edit_with_tracker_reference_is_refused(self):
        gh, calls = self.client()
        body = "Updated from " + ref(OWNER + "/" + TRACKER, 7) + "."
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("PATCH", "/repos/%s/pulls/5" % TARGET, {"body": body})
        self.assertFalse(any(c[0] == "PATCH" for c in calls))

    def test_bare_reference_to_dotted_tracker_name_is_refused(self):
        dotted = "hidden.tracker"
        gh, calls = self.client()
        body = "See " + ref(dotted, 42) + " for the details."
        with mock.patch("bus.github.read_ssm", return_value=dotted):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_comment_edit_with_tracker_reference_is_scrubbed(self):
        gh, calls = self.client()
        body = "Updated from " + ref(OWNER + "/" + TRACKER, 7) + "."
        with mock.patch("bus.github.read_ssm", return_value="unrelated-scanner-term"):
            gh.rest("PATCH", "/repos/%s/issues/12" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "PATCH"]
        self.assertEqual(posted, ["Updated from issue 7 of a private repo."])

    def test_review_reply_with_tracker_reference_is_refused(self):
        # A review-thread reply names its destination by node ID, not by
        # path; the guard resolves the thread's repository first.
        gh, calls = self.client()

        def graphql_transport(method, path, body=None, etag=None, ok=()):
            calls.append((method, path, body))
            if method == "GET" and path.startswith("/repos/"):
                return Response(200, {"private": False})
            if path == "/graphql" and isinstance(body, dict) and body.get("query", "").startswith("query($id:ID!)"):
                return Response(200, {"data": {"node": {"pullRequest": {
                    "repository": {"nameWithOwner": TARGET}}}}})
            return Response(200, {"data": {"addPullRequestReviewThreadReply": {
                "comment": {"id": "reply-id"}}}})

        gh._rest = graphql_transport
        variables = {"id": "thread-id", "body": "See " + ref(OWNER + "/" + TRACKER, 42)}
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                gh.rest("POST", "/graphql", {
                    "query": "mutation($id:ID!,$body:String!) { addPullRequestReviewThreadReply }",
                    "variables": variables,
                })
        mutations = [c for c in calls if c[1] == "/graphql"
                     and c[2].get("query", "").startswith("mutation")]
        self.assertEqual(mutations, [])

    def test_clean_prose_is_written_unchanged(self):
        gh, calls = self.client()
        body = "A plain progress note with no references."
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, [body])

    def test_reference_to_unlisted_repo_is_written_unchanged(self):
        gh, calls = self.client()
        body = ("See " + ref(OWNER + "/public-repo", 42) + " and "
                + ref("public-repo", 9) + ".")
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, [body])

    def test_private_target_with_tracker_reference_is_written_unchanged(self):
        gh, calls = self.client(target_private=True)
        body = "Evidence sits in " + ref(OWNER + "/" + TRACKER, 42) + "."
        with mock.patch("bus.github.read_ssm") as read:
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, [body])
        read.assert_not_called()

    def test_unloadable_deny_list_refuses_public_write(self):
        gh, calls = self.client()
        with mock.patch("bus.github.read_ssm", side_effect=OSError("unavailable")):
            with self.assertRaises(GitHubError):
                gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET,
                        {"body": "A harmless public note."})
        self.assertFalse(any(c[0] == "POST" for c in calls))

    def test_unloadable_deny_list_still_allows_private_write(self):
        gh, calls = self.client(target_private=True)
        body = "Evidence sits in " + ref(OWNER + "/" + TRACKER, 42) + "."
        with mock.patch("bus.github.read_ssm", side_effect=OSError("unavailable")):
            gh.rest("POST", "/repos/%s/issues/12/comments" % TARGET, {"body": body})
        posted = [bare(c[2])["body"] for c in calls if c[0] == "POST"]
        self.assertEqual(posted, [body])


class FakeApp:
    """Stands in for AppToken: mints nothing, hands back a fixed token."""

    def token(self, mint):
        return "test-token"


class JournalTransport:
    """Answers GET /user, the day's comments read and the visibility read;
    records every write it is asked to send."""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body):
        path = url.split("api.github.com", 1)[-1]
        self.calls.append((method, path))
        if method == "GET" and path == "/user":
            return 200, {}, json.dumps({"login": "me"}).encode()
        if method == "GET" and "/comments" in path:
            return 200, {}, b"[]"
        if method == "GET" and path.startswith("/installation/repositories"):
            return 200, {}, json.dumps({"repositories": [
                {"private": True, "full_name": OWNER + "/" + TRACKER},
            ]}).encode()
        if method == "GET" and path.startswith("/repos/"):
            return 200, {}, json.dumps({"private": False}).encode()
        if method in ("PATCH", "POST"):
            return 200 if method == "PATCH" else 201, {}, b"{}"
        raise AssertionError("unexpected %s %s" % (method, path))

    def writes(self):
        return [c for c in self.calls if c[0] in ("PATCH", "POST")]


class JournalPathTest(unittest.TestCase):
    def test_journal_post_with_tracker_url_is_refused(self):
        # The journal home is a public issue; its post path is the same
        # rest() comment create the guard watches. The URL form is used
        # because the journal's own reference rewriting already words the
        # [owner/]name#number shapes, and a URL is what reaches the client.
        transport = JournalTransport()
        gh = GitHub("test-token", transport=transport)
        gh.app = FakeApp()  # The brain posts as the App.
        gh._app_login = "me[bot]"  # Read once from GET /app in production.
        url = "https://github.com/%s/%s/issues/%d" % (OWNER, TRACKER, 42)
        text = "\n".join([journal.JOURNAL_MARKER,
                          "Tick 2030-01-01T09:00:00Z, lane-machine",
                          "- Evidence: " + url])
        with mock.patch("bus.github.read_ssm", return_value=TRACKER):
            with self.assertRaises(PrivateTrackerReference):
                journal.post(gh, TARGET, 30, text)
        self.assertEqual(transport.writes(), [])


if __name__ == "__main__":
    unittest.main()
