"""bus.lane push_branch against a fake GitHub (loom#2160).

The seam is push_branch itself, with two fakes at its public boundaries: the
GitHub client (an object with .rest) and the working copy (a real temp git
repo the test chdirs into, since the lane's git calls run in the cwd).

The fake's ref reads reproduce the real API's two shapes. The singular
/git/ref/heads/{branch} answers the one exact ref object, or 404. The plural
/git/refs/heads/{branch} prefix-matches: it answers a list whenever earlier
attempt branches (the -r3/-r4 shape) share the branch name as a prefix, the
single object only when the exact ref is the sole match, and 404 when
nothing matches. Blobs, trees and commits are created with git plumbing in
the test repo, so the SHAs the fake hands back are the real git SHAs and the
lane's own SHA checks run for real.

What this catches: a push that reads the wrong ref (a prefix sibling treated
as the target), crashes on the list answer, writes to a sibling, loses its
idempotency, or turns an API failure or a malformed payload into a success.
What it misses: the HTTP layer of bus.github.GitHub itself, which its own
tests cover.
"""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote, unquote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import lane, tickets  # noqa: E402
from bus.github import GitHub, GitHubError  # noqa: E402

REPO = "example/repo"  # leak-guard-allow: fixture repo
NUMBER = 42
TITLE = "Fix the thing"
BRANCH = tickets.branch_for(NUMBER, TITLE)
EXACT = "refs/heads/" + BRANCH
SIBLING_R3 = EXACT + "-r3-unvalidated"
SIBLING_R4 = EXACT + "-r4-timedout"
WHEN = "2026-10-29T03:00:00+00:00"

_UNSET = object()


class _Response:
    def __init__(self, data):
        self.status = 200
        self.data = data
        self.etag = None
        self.headers = {}


class FakeGitHub:
    """A git-database stand-in over the test's own repository."""

    def __init__(self, repo_dir, refs):
        self.repo_dir = repo_dir
        self.refs = dict(refs)
        self.calls = []
        self.ref_error = None
        self.ref_payload = _UNSET

    def _git(self, *args, data=None, env=None):
        full = dict(os.environ)
        if env:
            full.update(env)
        result = subprocess.run(["git", *args], cwd=self.repo_dir, input=data,
                                capture_output=True, text=True, env=full)
        if result.returncode:
            raise AssertionError("git %s failed: %s" % (args[0], result.stderr))
        return result.stdout.strip()

    def writes(self):
        return [call for call in self.calls if call[0] in ("POST", "PATCH")]

    def rest(self, method, path, body=None):
        self.calls.append((method, path, body))
        rest = path[len("/repos/" + REPO):]
        if method == "GET" and rest == "/issues/%d" % NUMBER:
            return _Response({"number": NUMBER, "title": TITLE})
        if method == "GET" and rest == "":
            return _Response({"default_branch": "main"})
        if method == "GET" and rest.startswith("/git/refs/heads/"):
            return self._read_refs(unquote(rest[len("/git/refs/heads/"):]))
        if method == "GET" and rest.startswith("/git/ref/heads/"):
            return self._read_ref(unquote(rest[len("/git/ref/heads/"):]))
        if method == "POST" and rest == "/git/blobs":
            sha = self._git("hash-object", "-w", "--stdin",
                            data=base64.b64decode(body["content"]).decode())
            return _Response({"sha": sha})
        if method == "POST" and rest == "/git/trees":
            return _Response({"sha": self._make_tree(body)})
        if method == "POST" and rest == "/git/commits":
            return _Response({"sha": self._make_commit(body)})
        if method == "POST" and rest == "/git/refs":
            if body["ref"] in self.refs:
                raise GitHubError("reference already exists", 422)
            self.refs[body["ref"]] = body["sha"]
            return _Response({"ref": body["ref"],
                              "object": {"sha": body["sha"], "type": "commit"}})
        if method == "PATCH" and rest.startswith("/git/refs/heads/"):
            return self._update_ref(unquote(rest[len("/git/refs/heads/"):]), body)
        raise AssertionError("unexpected call: %s %s" % (method, path))

    def _ref_object(self, name):
        return {"ref": name, "object": {"sha": self.refs[name], "type": "commit"}}

    def _read_ref(self, branch):
        if self.ref_error is not None:
            raise self.ref_error
        if self.ref_payload is not _UNSET:
            return _Response(self.ref_payload)
        name = "refs/heads/" + branch
        if name not in self.refs:
            raise GitHubError("not found", 404)
        return _Response(self._ref_object(name))

    def _read_refs(self, branch):
        if self.ref_error is not None:
            raise self.ref_error
        if self.ref_payload is not _UNSET:
            return _Response(self.ref_payload)
        prefix = "refs/heads/" + branch
        matches = sorted(name for name in self.refs
                         if name == prefix or name.startswith(prefix))
        if not matches:
            raise GitHubError("not found", 404)
        if matches == [prefix]:
            return _Response(self._ref_object(prefix))
        return _Response([self._ref_object(name) for name in matches])

    def _make_tree(self, body):
        index = os.path.join(self.repo_dir, ".git", "test-index")
        env = {"GIT_INDEX_FILE": index}
        try:
            self._git("read-tree", body["base_tree"], env=env)
            for update in body["tree"]:
                if update["sha"] is None:
                    self._git("update-index", "--force-remove", "--",
                              update["path"], env=env)
                else:
                    self._git("update-index", "--add", "--cacheinfo",
                              "%s,%s,%s" % (update["mode"], update["sha"],
                                            update["path"]), env=env)
            return self._git("write-tree", env=env)
        finally:
            if os.path.exists(index):
                os.unlink(index)

    def _make_commit(self, body):
        author, committer = body["author"], body["committer"]
        env = {"GIT_AUTHOR_NAME": author["name"],
               "GIT_AUTHOR_EMAIL": author["email"],
               "GIT_AUTHOR_DATE": author["date"],
               "GIT_COMMITTER_NAME": committer["name"],
               "GIT_COMMITTER_EMAIL": committer["email"],
               "GIT_COMMITTER_DATE": committer["date"]}
        args = ["commit-tree", body["tree"]]
        for parent in body["parents"]:
            args += ["-p", parent]
        args += ["-m", body["message"]]
        return self._git(*args, env=env)

    def _update_ref(self, branch, body):
        name = "refs/heads/" + branch
        if name not in self.refs:
            raise GitHubError("not found", 404)
        if not body.get("force"):
            check = subprocess.run(
                ["git", "merge-base", "--is-ancestor", self.refs[name],
                 body["sha"]], cwd=self.repo_dir, capture_output=True)
            if check.returncode:
                raise GitHubError("update is not a fast-forward", 422)
        self.refs[name] = body["sha"]
        return _Response(self._ref_object(name))


class PushBranchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        env = {"GIT_AUTHOR_DATE": WHEN, "GIT_COMMITTER_DATE": WHEN}
        self._git("init", "-q", "-b", "main")
        self._git("-c", "user.name=Lane Test",
                  "-c", "user.email=lane-test@example.com",
                  "commit", "-q", "--allow-empty", "-m", "Base", env=env)
        # A real file at the base too, so the pushed diff has a deletion-free
        # add and a modify available; one add is all the fixtures need.
        self._write("base.txt", "base\n")
        self._git("add", "base.txt")
        self._git("-c", "user.name=Lane Test",
                  "-c", "user.email=lane-test@example.com",
                  "commit", "-q", "-m", "Base files", env=env)
        self.base = self._git("rev-parse", "HEAD")
        self._git("update-ref", "refs/remotes/origin/main", self.base)
        self._git("checkout", "-q", "-b", BRANCH)
        self._write("work.txt", "work\n")
        self._git("add", "work.txt")
        self._git("-c", "user.name=Lane Test",
                  "-c", "user.email=lane-test@example.com",
                  "commit", "-q", "-m", "Work on the thing", env=env)
        self.head = self._git("rev-parse", "HEAD")
        self.cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, self.cwd)

    def _git(self, *args, env=None):
        full = dict(os.environ)
        if env:
            full.update(env)
        # A signed commit would get a gpgsig header the push's re-created
        # commit lacks, so a developer's commit.gpgsign=true moved the SHA.
        result = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=self.dir,
                                capture_output=True, text=True, env=full)
        if result.returncode:
            raise AssertionError("git %s failed: %s" % (args[0], result.stderr))
        return result.stdout.strip()

    def _write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as handle:
            handle.write(text)

    def push(self, refs):
        gh = FakeGitHub(self.dir, refs)
        return gh, lane.push_branch(gh, REPO, NUMBER)

    def assert_only_the_singular_ref_was_read(self, gh):
        reads = [path for method, path, _ in gh.calls
                 if method == "GET" and "/git/ref" in path]
        self.assertEqual(reads, ["/repos/%s/git/ref/heads/%s"
                                 % (REPO, quote(BRANCH, safe=""))])

    def test_a_prefix_sibling_does_not_crash_an_up_to_date_push(self):
        gh, sha = self.push({EXACT: self.head, SIBLING_R3: self.base,
                             SIBLING_R4: self.base})
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.writes(), [])
        reads = [path for method, path, _ in gh.calls
                 if method == "GET" and "/git/ref" in path]
        self.assertTrue(any("/git/ref/heads/" in path for path in reads), reads)

    def test_prefix_siblings_without_a_target_create_only_the_target(self):
        gh, sha = self.push({SIBLING_R3: self.base, SIBLING_R4: self.base})
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.refs[EXACT], self.head)
        self.assertEqual(gh.refs[SIBLING_R3], self.base)
        self.assertEqual(gh.refs[SIBLING_R4], self.base)
        creates = [call for call in gh.writes()
                   if call[0] == "POST" and call[1].endswith("/git/refs")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][2]["ref"], EXACT)
        self.assert_only_the_singular_ref_was_read(gh)

    def test_prefix_siblings_with_a_behind_target_update_only_the_target(self):
        gh, sha = self.push({EXACT: self.base, SIBLING_R3: self.base,
                             SIBLING_R4: self.base})
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.refs[EXACT], self.head)
        self.assertEqual(gh.refs[SIBLING_R3], self.base)
        self.assertEqual(gh.refs[SIBLING_R4], self.base)
        updates = [call for call in gh.writes() if call[0] == "PATCH"]
        self.assertEqual(len(updates), 1)
        self.assertTrue(updates[0][1].endswith("/git/refs/heads/" +
                                               quote(BRANCH, safe="")),
                        updates[0][1])
        creates = [call for call in gh.writes()
                   if call[0] == "POST" and call[1].endswith("/git/refs")]
        self.assertEqual(creates, [])
        self.assert_only_the_singular_ref_was_read(gh)

    def test_a_missing_target_with_no_siblings_is_created(self):
        gh, sha = self.push({})
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.refs[EXACT], self.head)

    def test_a_named_branch_is_pushed_instead_of_the_ticket_branch(self):
        # Muse's builder pushes muse/<n>-<slug>, never a loom/ lane branch
        # (bus/muse_build.py).
        named = "muse/" + BRANCH.split("/", 1)[1]
        self._git("branch", "-m", named)
        gh = FakeGitHub(self.dir, {})
        sha = lane.push_branch(gh, REPO, NUMBER, branch=named)
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.refs["refs/heads/" + named], self.head)
        self.assertNotIn(EXACT, gh.refs)

    def test_an_up_to_date_target_is_a_no_op(self):
        gh, sha = self.push({EXACT: self.head})
        self.assertEqual(sha, self.head)
        self.assertEqual(gh.writes(), [])

    def test_a_ref_read_failure_stops_the_push(self):
        gh = FakeGitHub(self.dir, {EXACT: self.base})
        gh.ref_error = GitHubError("server error", 500)
        with self.assertRaises(GitHubError):
            lane.push_branch(gh, REPO, NUMBER)
        self.assertEqual(gh.writes(), [])
        self.assertEqual(gh.refs[EXACT], self.base)

    def test_a_ref_payload_that_is_not_a_ref_object_stops_the_push(self):
        payloads = [
            [{"ref": EXACT, "object": {"sha": self.base}}],  # a list, not a ref
            None,                                            # an empty body
            {},                                              # no object at all
            {"object": {}},                                  # an object, no commit
            {"object": "not-a-ref-object"},                  # a non-object object
            {"ref": SIBLING_R3,                              # a sibling's ref
             "object": {"sha": self.base, "type": "commit"}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                gh = FakeGitHub(self.dir, {EXACT: self.base})
                gh.ref_payload = payload
                with self.assertRaises(GitHubError):
                    lane.push_branch(gh, REPO, NUMBER)
                self.assertEqual(gh.writes(), [])
                self.assertEqual(gh.refs[EXACT], self.base)


class GuardedGitHub(FakeGitHub):
    """The fake with the real client's commit message guard on it."""

    app = "an-app"
    guard_commit_messages = GitHub.guard_commit_messages

    def __init__(self, repo_dir, refs, private=(), target_private=False):
        super().__init__(repo_dir, refs)
        self.private = set(private)
        self.target_private = target_private

    def _repo_is_private_for_post(self, repo):
        return True if repo in self.private else (
            self.target_private if repo == REPO else False)

    def _deny_terms_for_public_post(self):
        return ["zorblatt"]


class CommitMessageGuardTest(unittest.TestCase):
    """A commit message is permanent once pushed, so a hit refuses the whole
    push before anything is uploaded (loom#3847)."""

    HIDDEN = "example/hidden"  # leak-guard-allow: fixture repo
    setUp = PushBranchTest.setUp
    _git = PushBranchTest._git
    _write = PushBranchTest._write

    def commit(self, message, name):
        self._write(name, name + "\n")
        self._git("add", name)
        self._git("-c", "user.name=Lane Test", "-c", "user.email=lane-test@example.com",
                  "commit", "-q", "-m", message)

    def push(self, gh):
        return lane.push_branch(gh, REPO, NUMBER)

    def refused(self, message, rule, **kw):
        self.commit("An ordinary change", "one.txt")
        self.commit(message, "two.txt")
        bad = self._git("rev-parse", "HEAD")
        gh = GuardedGitHub(self.dir, {}, **kw)
        with self.assertRaises(GitHubError) as caught:
            self.push(gh)
        said = str(caught.exception)
        self.assertIn(bad[:12], said)
        self.assertIn(rule, said)
        self.assertEqual(gh.writes(), [])
        return said

    def test_a_deny_listed_term_refuses_the_push_and_is_not_echoed(self):
        said = self.refused("Rename the Zorblatt path", "deny-listed identifier")
        self.assertNotIn("zorblatt", said.lower())

    def test_a_private_issue_reference_refuses_the_push(self):
        said = self.refused("Refs %s#7" % self.HIDDEN, "private repo reference",
                            private=[self.HIDDEN])
        self.assertNotIn(self.HIDDEN, said)

    def test_a_clean_range_pushes_as_before(self):
        self.commit("An ordinary change", "one.txt")
        gh = GuardedGitHub(self.dir, {})
        self.assertEqual(self.push(gh), self._git("rev-parse", "HEAD"))

    def test_ordinary_text_that_resembles_a_hit_pushes(self):
        # A reference to this repo, one to a public repo, and words that only
        # contain the deny-listed one are all left alone.
        other = "example/other"  # leak-guard-allow: fixture repo
        self.commit("Refs %s#7 and %s#8; the zorblatts | x" % (REPO, other), "one.txt")
        gh = GuardedGitHub(self.dir, {})
        self.assertEqual(self.push(gh), self._git("rev-parse", "HEAD"))

    def test_a_private_target_is_not_scanned(self):
        self.commit("Rename the zorblatt path", "one.txt")
        gh = GuardedGitHub(self.dir, {}, target_private=True)
        self.assertEqual(self.push(gh), self._git("rev-parse", "HEAD"))

    def test_unknown_target_visibility_refuses(self):
        self.commit("An ordinary change", "one.txt")
        gh = GuardedGitHub(self.dir, {}, target_private=None)
        with self.assertRaises(GitHubError):
            self.push(gh)
        self.assertEqual(gh.writes(), [])

if __name__ == "__main__":
    unittest.main()
