"""A station pin pass against a stateful fake GitHub API."""
import base64
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from bus import hunt_plan, pin
from bus.github import GitHubError

SOURCE = "example-owner/loom"
TARGET = "example-owner/deploy"
OLD = "a" * 40
NEW = "b" * 40
NEXT = "c" * 40
PATH = "dashboard/pin.env"
BRANCH = "loom/pin-" + hashlib.sha256(PATH.encode()).hexdigest()[:12]
SPEC = {"repo": TARGET, "path": PATH, "revision_var": "LOOM_REVISION",
        "sha256_var": "LOOM_SHA256"}


def refused(method, path, *errors):
    """GitHub's 422 for a write it will not take, raised as the real client
    raises it: the status line as the message and GitHub's JSON answer, with
    its message and errors, as the body."""
    answer = {"message": "Validation Failed",
              "errors": [{"resource": "PullRequest", "code": "custom", "message": text}
                         for text in errors],
              "documentation_url": "https://docs.github.com/rest/pulls/pulls",
              "status": "422"}
    return GitHubError("%s %s -> 422" % (method, path), 422, json.dumps(answer))


class FakeGitHub:
    def __init__(self):
        self.base = 'LOOM_REVISION="%s"\nLOOM_SHA256="%s"\n' % (OLD, "0" * 64)
        self.base_sha = "d" * 40
        self.branch = None
        self.branch_sha = None
        self.new_blob = None
        self.pull = None
        self.created = 0
        self.calls = []
        self.green = True
        self.check_status = "completed"
        self.files = [{"filename": "dashboard/server.py"}]
        self.labels = []
        self.list_hides_pull = False
        self.source_head = NEW

    def rest(self, method, path, body=None, ok=()):
        self.calls.append((method, path, body))
        if "/check-runs" in path:
            return SimpleNamespace(data={"check_runs": [{"status": self.check_status,
                                      "conclusion": "success" if self.green else "failure"}]})
        if path == "/repos/%s" % TARGET:
            return SimpleNamespace(data={"default_branch": "main"})
        if path == "/repos/%s" % SOURCE:
            return SimpleNamespace(data={"default_branch": "main"})
        if path == "/repos/%s/git/ref/heads/main" % SOURCE:
            return SimpleNamespace(data={"object": {"sha": self.source_head}})
        if path.startswith("/repos/%s/contents/" % TARGET):
            return self.contents(method, path, body)
        if path == "/repos/%s/git/commits/%s" % (TARGET, self.base_sha):
            return SimpleNamespace(data={"tree": {"sha": "t" * 40}})
        if path == "/repos/%s/git/blobs" % TARGET and method == "POST":
            self.new_blob = body["content"]
            return SimpleNamespace(data={"sha": "b" * 40})
        if path == "/repos/%s/git/trees" % TARGET and method == "POST":
            return SimpleNamespace(data={"sha": "t" * 40})
        if path == "/repos/%s/git/commits" % TARGET and method == "POST":
            return SimpleNamespace(data={"sha": "f" * 40})
        if (path.startswith("/repos/%s/git/ref/heads/" % TARGET)
                or path.startswith("/repos/%s/git/refs/heads/" % TARGET)
                or path == "/repos/%s/git/refs" % TARGET):
            return self.refs(method, path, body)
        if "/compare/" in path:
            return SimpleNamespace(data={"commits": [{"sha": "e" * 40}], "files": self.files})
        if path == "/repos/%s/issues/7/labels" % TARGET and method == "POST":
            self.labels += body["labels"]
            return SimpleNamespace(data=[])
        if path.endswith("/pulls") and "/commits/" in path:
            return SimpleNamespace(data=[{"title": "Fix dashboard card", "merged_at": "2026-01-01T00:00:00Z"}])
        if path.startswith("/repos/%s/pulls" % TARGET):
            return self.pulls(method, path, body)
        raise AssertionError((method, path, body))

    def paginate(self, path):
        self.calls.append(("PAGINATE", path, None))
        if path.startswith("/repos/%s/pulls?state=open" % TARGET):
            return [self.pull] if self.pull else []
        raise AssertionError(path)

    def contents(self, method, path, body):
        if method == "GET":
            value = self.branch if "?ref=" in path and self.branch is not None else self.base
            return SimpleNamespace(data={"content": base64.b64encode(value.encode()).decode(),
                                         "sha": hashlib.sha1(value.encode(), usedforsecurity=False).hexdigest()})
        self.branch = base64.b64decode(body["content"]).decode()
        return SimpleNamespace(data={})

    def refs(self, method, path, body=None):
        if path == "/repos/%s/git/ref/heads/main" % TARGET:
            return SimpleNamespace(data={"object": {"sha": self.base_sha}})
        if path.startswith("/repos/%s/git/refs/heads/" % TARGET) and method == "PATCH":
            # Like GitHub: a ref is updated at git/refs/<ref>.
            if self.branch_sha is None:
                return SimpleNamespace(status=404, data=None)
            self.branch_sha = body.get("sha", self.branch_sha)
            if self.new_blob is not None:
                self.branch = self.new_blob
            return SimpleNamespace(data={"object": {"sha": self.branch_sha}})
        if path.startswith("/repos/%s/git/ref/heads/" % TARGET):
            # Like GitHub: a ref is read at git/ref/<ref>, and a PATCH there
            # answers 404 (loom#1405).
            if method == "PATCH":
                raise AssertionError("PATCH to the git/ref read path answers 404: %s" % path)
            if self.branch_sha is None:
                return SimpleNamespace(status=404, data=None)
            return SimpleNamespace(status=200, data={"object": {"sha": self.branch_sha}})
        if path == "/repos/%s/git/refs" % TARGET and method == "POST":
            self.branch = self.new_blob or self.base
            self.branch_sha = body["sha"]
            return SimpleNamespace(data={})
        raise AssertionError((method, path, body))

    def pulls(self, method, path, body):
        if path == "/repos/%s/pulls?state=open&per_page=100" % TARGET:
            return SimpleNamespace(data=[self.pull] if self.pull and not self.list_hides_pull else [])
        if path == "/repos/%s/pulls" % TARGET and method == "POST":
            return self.create(method, path, body)
        if path == "/repos/%s/pulls/7" % TARGET and method == "PATCH":
            if hunt_plan.problems(body.get("body", "")):
                raise refused(method, path, "body fails the Hunt Plan")
            self.pull["body"] = body["body"]
            return SimpleNamespace(data=self.pull)
        raise AssertionError((method, path, body))

    def create(self, method, path, body):
        if body.get("base") != "main" or not body.get("head") or self.branch is None:
            raise refused(method, path, "base, head and a pushed head branch are required")
        if hunt_plan.problems(body.get("body", "")):
            raise refused(method, path, "body fails the Hunt Plan")
        if self.pull and self.pull["head"]["ref"] == body["head"]:
            raise refused(method, path, "A pull request already exists for %s." % body["head"])
        self.created += 1
        self.pull = {"number": 7, "head": {"ref": body["head"]}, "body": body["body"]}
        return SimpleNamespace(data=self.pull)


class PinTest(unittest.TestCase):
    def test_download_rejects_urls_outside_github_tarballs(self):
        with self.assertRaisesRegex(ValueError, "tarball URL"):
            pin.download("data:text/plain,archive")

    def test_green_revision_opens_and_then_updates_one_pull_request(self):
        gh = FakeGitHub()
        logs = []
        pin.run(gh, SOURCE, NEW, "unittest", [SPEC], lambda _: b"archive", logs.append)
        self.assertEqual(gh.created, 1)
        self.assertIn('LOOM_REVISION="%s"' % NEW, gh.branch)
        self.assertIn('LOOM_SHA256="%s"' % hashlib.sha256(b"archive").hexdigest(), gh.branch)
        self.assertEqual(hunt_plan.problems(gh.pull["body"]), [])
        self.assertIn("Fix dashboard card", gh.pull["body"])
        pin.run(gh, SOURCE, NEXT, "unittest", [SPEC], lambda _: b"archive2", logs.append)
        self.assertEqual(gh.created, 1)
        self.assertIn('LOOM_REVISION="%s"' % NEXT, gh.branch)
        self.assertTrue(any(call[0] == "PATCH" for call in gh.calls))
        writes = len([call for call in gh.calls if call[0] in ("PUT", "PATCH", "POST")])
        pin.run(gh, SOURCE, NEXT, "unittest", [SPEC], lambda _: b"archive2", logs.append)
        self.assertEqual(len([call for call in gh.calls if call[0] in ("PUT", "PATCH", "POST")]), writes)

    def test_a_pin_pass_finds_an_existing_pull_request_past_the_first_page(self):
        gh = FakeGitHub()
        pin.run(gh, SOURCE, NEW, "unittest", [SPEC], lambda _: b"archive", lambda _: None)
        # The first page does not contain the open pull request.
        gh.list_hides_pull = True
        pin.run(gh, SOURCE, NEXT, "unittest", [SPEC], lambda _: b"archive2", lambda _: None)
        self.assertEqual(gh.created, 1)
        self.assertEqual(gh.labels, [pin.PIN_LABEL])
        self.assertTrue(any(call[0] == "PAGINATE" for call in gh.calls))

    def test_changed_tarball_or_red_ci_opens_nothing_and_logs_reason(self):
        for red in (False, True):
            with self.subTest(red=red):
                gh = FakeGitHub()
                gh.green = not red
                reads = iter((b"first", b"second"))
                logs = []
                pin.run(gh, SOURCE, NEW, "unittest", [SPEC], lambda _, reads=reads: next(reads), logs.append)
                self.assertEqual(gh.created, 0)
                self.assertIsNone(gh.branch)
                reason = "CI" if red else "tarball"
                self.assertTrue(any(reason in line for line in logs), logs)

    def test_a_dashboard_merge_opens_one_labelled_pin_pull_request_naming_commit_and_sha(self):
        gh = FakeGitHub()
        logs = []
        pin.run(gh, SOURCE, NEW, "unittest", [SPEC], lambda _: b"archive", logs.append)
        self.assertEqual(gh.created, 1)
        self.assertIn(NEW, gh.pull["body"])
        self.assertIn(hashlib.sha256(b"archive").hexdigest(), gh.pull["body"])
        self.assertEqual(gh.labels, [pin.PIN_LABEL])
        self.assertEqual(len([c for c in gh.calls if "/compare/" in c[1]]), 1)

    def test_a_merge_touching_nothing_under_dashboard_opens_no_pin_pull_request(self):
        gh = FakeGitHub()
        gh.files = [{"filename": "bus/station.py"}, {"filename": "docs/dashboard.md"},
                    {"filename": "tests/test_dashboard.py"}]
        downloads = []
        logs = []
        pin.run(gh, SOURCE, NEW, "unittest", [SPEC],
                lambda url: downloads.append(url) or b"archive", logs.append)
        self.assertEqual(gh.created, 0)
        self.assertIsNone(gh.branch)
        self.assertEqual(downloads, [])
        self.assertTrue(any("nothing under dashboard/ changed" in line for line in logs), logs)

    def test_a_moved_dashboard_file_or_a_full_file_list_counts_as_a_change(self):
        self.assertTrue(pin.touches({"files": [{"filename": "web/app.py",
                                                "previous_filename": "dashboard/app.py"}]},
                                    "dashboard/"))
        self.assertTrue(pin.touches({"files": [{"filename": "bus/x.py"}] * 300}, "dashboard/"))
        self.assertTrue(pin.touches({}, "dashboard/"))
        self.assertFalse(pin.touches({"files": [{"filename": "dashboards.md"}]}, "dashboard/"))

    def test_a_target_may_watch_its_own_path(self):
        spec = dict(SPEC, watch="lanes/viewer/")
        self.assertEqual(pin.targets(json.dumps([spec]))[0]["watch"], "lanes/viewer/")
        with self.assertRaisesRegex(ValueError, "watch"):
            pin.targets(json.dumps([dict(SPEC, watch="../x")]))
        gh = FakeGitHub()
        pin.run(gh, SOURCE, NEW, "unittest", [spec], lambda _: b"archive", lambda _: None)
        self.assertEqual(gh.created, 0)

    def test_a_target_may_watch_several_paths(self):
        # The station's pin watches the dashboard and
        # the runner code paths, so a runner-code merge also opens a bump.
        spec = dict(SPEC, watch=["dashboard/", "bus/"])
        self.assertEqual(pin.targets(json.dumps([spec]))[0]["watch"], ["dashboard/", "bus/"])
        for bad in ([], [""], ["dashboard/", 7], ["../x"]):
            with self.assertRaisesRegex(ValueError, "watch"):
                pin.targets(json.dumps([dict(SPEC, watch=bad)]))

    def test_a_watch_list_matches_any_listed_prefix(self):
        self.assertTrue(pin.touches({"files": [{"filename": "bus/runners.py"}]},
                                    ["dashboard/", "bus/"]))
        self.assertTrue(pin.touches({"files": [{"filename": "dashboard/app.py"}]},
                                    ["dashboard/", "bus/"]))
        self.assertTrue(pin.touches({"files": [{"filename": "lanes/run_lane.sh",
                                                "previous_filename": "lanes/k8s/pod.sh"}]},
                                    ["dashboard/", "lanes/k8s/"]))
        self.assertFalse(pin.touches({"files": [{"filename": "docs/lanes.md"},
                                                {"filename": "tests/test_pin.py"}]},
                                     ["dashboard/", "bus/"]))

    def test_a_merge_under_a_second_watched_path_opens_the_pin_pull_request(self):
        gh = FakeGitHub()
        gh.files = [{"filename": "bus/runners.py"}]
        pin.run(gh, SOURCE, NEW, "unittest", [dict(SPEC, watch=["dashboard/", "bus/"])],
                lambda _: b"archive", lambda _: None)
        self.assertEqual(gh.created, 1)
        self.assertEqual(gh.labels, [pin.PIN_LABEL])
        # The generated body names the watched paths, so a bump that came
        # from bus/ does not claim a dashboard change.
        self.assertIn("watched path (dashboard/, bus/)", gh.pull["body"])

    def test_a_merge_touching_no_watched_path_opens_no_pin_pull_request(self):
        gh = FakeGitHub()
        gh.files = [{"filename": "docs/lanes.md"}]
        logs = []
        pin.run(gh, SOURCE, NEW, "unittest", [dict(SPEC, watch=["dashboard/", "bus/"])],
                lambda _: b"archive", logs.append)
        self.assertEqual(gh.created, 0)
        self.assertIsNone(gh.branch)
        self.assertTrue(any("nothing under dashboard/, bus/ changed" in line for line in logs),
                        logs)


class PinRebuildTest(unittest.TestCase):
    """The pin branch is rebuilt from the default branch's head on every
    update so its pull request never goes stale when the default branch moves."""

    def pin_text(self, revision):
        return 'LOOM_REVISION="%s"\nLOOM_SHA256="%s"\n' % (revision, "0" * 64)

    def ref_path(self):
        return "/repos/%s/git/refs/heads/%s" % (TARGET, quote(BRANCH, safe=""))

    def assert_rebuilt(self, gh, revision):
        patches = [c for c in gh.calls if c[0] == "PATCH" and c[1] == self.ref_path()]
        self.assertEqual(len(patches), 1, gh.calls)
        self.assertEqual(patches[0][2], {"sha": "f" * 40, "force": True})
        self.assertFalse(any(c[0] == "PUT" and "/contents/" in c[1] for c in gh.calls))
        blob = next(c[2] for c in gh.calls if c[1] == "/repos/%s/git/blobs" % TARGET)
        self.assertIn('LOOM_REVISION="%s"' % revision, blob["content"])
        commit = next(c[2] for c in gh.calls if c[1] == "/repos/%s/git/commits" % TARGET
                      and c[0] == "POST")
        self.assertEqual(commit["parents"], ["d" * 40])

    def test_rebuilds_branch_when_its_base_is_behind_default(self):
        gh = FakeGitHub()
        gh.base = self.pin_text(NEW)          # default branch moved on
        gh.branch = self.pin_text(OLD)        # pin branch still names the old revision
        gh.base_sha = "d" * 40
        gh.branch_sha = "e" * 40
        gh.pull = {"number": 7, "head": {"ref": BRANCH},
                   "mergeable_state": "dirty", "body": ""}
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", lambda _: None)
        self.assert_rebuilt(gh, NEXT)

    def test_existing_branch_gets_one_ref_write_to_a_commit_based_on_base(self):
        gh = FakeGitHub()
        gh.base = self.pin_text(OLD)
        gh.branch = self.pin_text(OLD)
        gh.branch_sha = "e" * 40
        gh.pull = {"number": 7, "head": {"ref": BRANCH}, "mergeable_state": "dirty",
                   "body": ""}
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", lambda _: None)
        writes = [call for call in gh.calls if call[0] == "PATCH" and "/git/refs/" in call[1]]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][2], {"sha": "f" * 40, "force": True})
        self.assertNotEqual(gh.branch_sha, gh.base_sha)
        self.assertFalse(any(call[0] == "PUT" and "/contents/" in call[1] for call in gh.calls))

    def test_waits_for_existing_pull_request_checks_before_rewriting_branch(self):
        gh = FakeGitHub()
        gh.base = self.pin_text(OLD)
        gh.branch = self.pin_text(OLD)
        gh.branch_sha = "e" * 40
        gh.pull = {"number": 7, "head": {"ref": BRANCH, "sha": "e" * 40},
                   "mergeable_state": "dirty", "body": ""}
        gh.check_status = "in_progress"
        logs = []
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", logs.append)
        self.assertFalse(any(call[0] in ("POST", "PATCH") and "/git/" in call[1]
                             for call in gh.calls))
        self.assertTrue(any("waiting for checks" in line for line in logs))
        gh.check_status = "completed"
        gh.calls.clear()
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", lambda _: None)
        self.assertEqual(len([call for call in gh.calls if call[0] == "PATCH"
                              and "/git/refs/" in call[1]]), 1)

    def test_rebuilds_when_pull_request_is_dirty(self):
        gh = FakeGitHub()
        gh.base = self.pin_text(NEXT)
        gh.branch = self.pin_text(NEXT)
        gh.base_sha = "d" * 40
        gh.branch_sha = "d" * 40
        gh.pull = {"number": 7, "head": {"ref": BRANCH},
                   "mergeable_state": "dirty", "body": ""}
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", lambda _: None)
        self.assert_rebuilt(gh, NEXT)

    def test_returns_when_pull_request_is_clean(self):
        gh = FakeGitHub()
        gh.base = self.pin_text(NEXT)
        gh.branch = self.pin_text(NEXT)
        gh.base_sha = "d" * 40
        gh.branch_sha = "d" * 40
        gh.pull = {"number": 7, "head": {"ref": BRANCH},
                   "mergeable_state": "clean", "body": ""}
        before = len([c for c in gh.calls if c[0] in ("PUT", "PATCH", "POST")])
        pin.pin_one(gh, SOURCE, NEXT, SPEC, lambda: "digest", lambda _: None)
        after = len([c for c in gh.calls if c[0] in ("PUT", "PATCH", "POST")])
        self.assertEqual(after, before)
        self.assertFalse(any(c[0] == "PATCH" and "/git/ref" in c[1] for c in gh.calls))
        self.assertFalse(any(c[0] == "PUT" and "/contents/" in c[1] for c in gh.calls))


class PinnedModeTest(unittest.TestCase):
    """The cluster station pod runs a pinned tarball with no .git and
    LOOM_DEPLOY=0, so bus.pin takes the revision from the API (loom#3864)."""

    def pinned_env(self):
        return mock.patch.dict(os.environ, {
            "LOOM_PIN_TARGETS": json.dumps([SPEC]),
            "LOOM_SELF_REPO": SOURCE,
            "LOOM_DEPLOY": "0"}, clear=False)

    def test_pinned_mode_reads_default_branch_from_api_and_opens_one_pin(self):
        gh = FakeGitHub()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp)  # a pinned tarball has no .git here
        with self.pinned_env():
            self.assertEqual(pin.main(gh, lambda _: b"archive"), 0)
        self.assertEqual(gh.created, 1)
        self.assertIn('LOOM_REVISION="%s"' % NEW, gh.branch)
        self.assertIn(hashlib.sha256(b"archive").hexdigest(), gh.pull["body"])
        self.assertTrue(any(call[1] == "/repos/%s/git/ref/heads/main" % SOURCE
                            for call in gh.calls))

    def test_pinned_mode_names_the_source_repo_from_the_status_repo(self):
        """The cluster pod sets LOOM_STATUS_REPO but not LOOM_SELF_REPO."""
        gh = FakeGitHub()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp)
        with self.pinned_env(), mock.patch.dict(os.environ, {
                "LOOM_SELF_REPO": "", "LOOM_STATUS_REPO": SOURCE}):
            self.assertEqual(pin.main(gh, lambda _: b"archive"), 0)
        self.assertEqual(gh.created, 1)

    def test_default_head_rejects_a_default_branch_that_is_not_a_commit(self):
        gh = FakeGitHub()
        gh.source_head = "not-a-sha"
        with self.assertRaisesRegex(ValueError, "default branch head"):
            pin.default_head(gh, SOURCE)


class PinAuthTest(unittest.TestCase):
    def test_pin_pass_uses_personal_token_not_app_token(self):
        from bus.github import GitHub, auth_from_env

        names = ("LOOM_GITHUB_APP_ID", "LOOM_GITHUB_APP_INSTALLATION_ID",
                 "LOOM_GITHUB_APP_KEY_SSM", "LOOM_GITHUB_TOKEN")
        saved = {name: os.environ.get(name) for name in names}
        try:
            os.environ["LOOM_GITHUB_APP_ID"] = "1"
            os.environ["LOOM_GITHUB_APP_INSTALLATION_ID"] = "1"
            os.environ["LOOM_GITHUB_APP_KEY_SSM"] = "/example/ssm"
            os.environ["LOOM_GITHUB_TOKEN"] = "personal-token"
            # With the App configured, auth_from_env would send the App
            # installation token, which the deployment repo's collaborator-only
            # trust gate rejects (auth == "app").
            self.assertEqual(GitHub(auth_from_env()).auth, "app")
            # The pin pass must open the pull request with the operator's
            # personal token instead (auth == "token"), so the trust gate
            # passes and the pin pull request can merge.
            self.assertEqual(pin._pin_client().auth, "token")
        finally:
            for name in names:
                if saved[name] is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = saved[name]


class PinClientAuthTest(unittest.TestCase):
    """The cluster station holds the station App and no personal token."""

    APP = {"LOOM_GITHUB_APP_ID": "1", "LOOM_GITHUB_APP_INSTALLATION_ID": "1",
           "LOOM_GITHUB_APP_KEY_SSM": "/example/ssm"}

    def test_without_a_personal_token_the_pin_pass_uses_the_station_app(self):
        env = dict(self.APP, LOOM_GITHUB_TOKEN="", GITHUB_TOKEN="")
        with mock.patch.dict(os.environ, env), \
                mock.patch("bus.github.subprocess.run", side_effect=OSError("no gh")):
            self.assertEqual(pin._pin_client().auth, "app")

    def test_a_personal_token_still_wins_over_the_app(self):
        env = dict(self.APP, LOOM_GITHUB_TOKEN="personal-token")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(pin._pin_client().auth, "token")

    def test_with_neither_the_pin_pass_reports_no_token(self):
        env = {"LOOM_GITHUB_APP_ID": "", "LOOM_GITHUB_APP_INSTALLATION_ID": "",
               "LOOM_GITHUB_APP_KEY_SSM": "", "LOOM_GITHUB_APP_KEY_FILE": "",
               "LOOM_GITHUB_TOKEN": "", "GITHUB_TOKEN": ""}
        with mock.patch.dict(os.environ, env), \
                mock.patch("bus.github.subprocess.run", side_effect=OSError("no gh")):
            with self.assertRaises(GitHubError):
                pin._pin_client()


if __name__ == "__main__":
    unittest.main()
