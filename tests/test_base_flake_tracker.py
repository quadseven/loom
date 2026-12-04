"""Tracker aggregation uses fake transport only, never credentials or the network."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from bus import base_flake_tracker as base_flakes
from bus import station
from shadow_env import setUpModule, tearDownModule  # noqa: F401

REPO = "example/project"
NOW = 2000000000


def event(number, at=NOW):
    return {"version": 1, "id": "%032x" % number, "at": at, "repo": REPO,
            "command": "private-check-name", "excerpt": "private-check-output"}


def legacy_tracker(number, occurrence, lane):
    row = {"id": event(occurrence)["id"], "at": NOW, "lane": lane}
    return {"number": number, "state": "open", "labels": ["loom:factory"],
            "title": base_flakes.TRACKER_TITLE,
            "body": base_flakes.TRACKER_MARKER + "\n<!-- loom:base-flake %s -->" % json.dumps(row)}


class Fake:
    api = "https://api.example.com"
    def __init__(self):
        self.rate = {}
        self.issues = []
        self.calls = []
        self.fail_post = False
        self.fail_patch = False
        self.fail_label = False

    def paginate(self, path):
        self.calls.append(("GET", path, None))
        state = "closed" if "state=closed" in path else "open"
        return copy.deepcopy([i for i in self.issues if i["state"] == state])

    def rest(self, method, path, data=None):
        self.calls.append((method, path, copy.deepcopy(data)))
        if method == "GET" and path.endswith("/issues/42"):
            return SimpleNamespace(data={"number": 42, "state": "open", "labels": [], "body": ""})
        if method == "POST" and path.endswith("/issues"):
            if self.fail_post:
                raise base_flakes.GitHubError("ticket write failed")
            issue = dict(data, number=len(self.issues) + 1, state="open")
            self.issues.append(issue)
            return SimpleNamespace(data=copy.deepcopy(issue))
        if method == "POST" and path.endswith("/comments"):
            return SimpleNamespace(data={"id": 1})
        issue = next(i for i in self.issues if "/issues/%d" % i["number"] in path)
        if method == "PATCH":
            if self.fail_patch:
                raise base_flakes.GitHubError("write failed")
            issue.update(data)
        elif method == "POST" and path.endswith("/labels"):
            if self.fail_label:
                raise base_flakes.GitHubError("label write failed")
            issue["labels"] += data["labels"]
        else:
            raise AssertionError((method, path))
        return SimpleNamespace(data=copy.deepcopy(issue))


class TrackerTests(unittest.TestCase):
    def test_third_event_across_lanes_files_one_ticket_with_newest_evidence(self):
        gh = Fake()
        first = event(1, NOW - 86400)
        second = dict(event(2, NOW - 3600), lane="claude")
        first["lane"] = "codex"
        base_flakes.publish(gh, REPO, [first, second, first], None, NOW)
        self.assertEqual(gh.issues, [])

        path = "/".join(("", "tmp", "fixture", "checkout"))
        windows_path = "\\".join(("C:", "work", "fixture"))
        host = ".".join(("fixture", "internal"))
        private_repo = "/".join(("example", "other-project"))
        device_id = "-".join(("02", "00", "00", "00", "00", "01"))
        newest = dict(event(3), lane="codex", command="python3 -B .github/unittest_parallel.py",
                      excerpt="Latest failure in %s or %s on %s using %s (%s)" %
                      (path, windows_path, host, private_repo, device_id))
        base_flakes.publish(gh, REPO, [newest, first, second], None, NOW)
        base_flakes.publish(gh, REPO, [first, second, newest, dict(event(4), lane="claude")], None, NOW)
        self.assertEqual(len(gh.issues), 1)
        self.assertIn("loom:factory", gh.issues[0]["labels"])
        body = gh.issues[0]["body"]
        for expected in (REPO, newest["command"], "Latest failure"):
            self.assertIn(expected, body)
        for private in (path, windows_path, host, private_repo, device_id, "private-check-output"):
            self.assertNotIn(private, body)
        self.assertEqual([method for method, _, _ in gh.calls if method != "GET"], ["POST"])

    def test_old_future_and_foreign_events_do_not_create_a_tracker(self):
        gh = Fake()
        foreign = dict(event(2), repo="example/other")
        base_flakes.publish(gh, REPO, [event(1, NOW-86401), foreign,
                                     event(3, NOW+1)], "codex", NOW)
        self.assertEqual(gh.issues, [])

    def test_duplicate_trackers_merge_before_closing_and_count_all_events(self):
        gh = Fake()
        gh.issues = [legacy_tracker(1, 1, "codex"), legacy_tracker(2, 2, "claude")]
        base_flakes.publish(gh, REPO, [event(n) for n in (3, 4, 5)], "codex", NOW)
        self.assertEqual([i['state'] for i in gh.issues], ['open', 'closed'])
        self.assertIn('ready-for-agent', gh.issues[0]['labels'])
        self.assertIn('%032x' % 2, gh.issues[0]['body'])
        self.assertIn("First-run excerpt", gh.issues[0]["body"])
        issues_path = "/repos/%s/issues" % REPO
        self.assertEqual([(method, path) for method, path, _ in gh.calls if method != "GET"], [
            ("PATCH", issues_path + "/1"),
            ("POST", issues_path + "/1/labels"),
            ("POST", issues_path + "/2/comments"),
            ("PATCH", issues_path + "/2"),
        ])
        self.assertIn(("POST", issues_path + "/2/comments", {
            "body": "Duplicate consolidated into #1. All event rows were retained there.",
        }), gh.calls)
        self.assertEqual(gh.issues[1]["state_reason"], "not_planned")

    def test_failed_canonical_write_leaves_duplicate_open(self):
        gh = Fake()
        gh.issues = [legacy_tracker(1, 1, "codex"), legacy_tracker(2, 2, "claude")]
        gh.fail_patch = True
        with self.assertRaises(base_flakes.GitHubError):
            base_flakes.publish(gh, REPO, [event(n) for n in (3, 4, 5)], "codex", NOW)
        self.assertTrue(all(i['state'] == 'open' for i in gh.issues))

    def test_existing_tracker_retries_a_failed_promotion(self):
        gh = Fake()
        gh.issues = [legacy_tracker(1, 1, "codex")]
        events = [event(n) for n in (1, 2, 3)]
        gh.fail_label = True
        with self.assertRaisesRegex(base_flakes.GitHubError, "label write failed"):
            base_flakes.publish(gh, REPO, events, "codex", NOW)
        gh.fail_label = False
        base_flakes.publish(gh, REPO, events, "codex", NOW)
        self.assertIn("ready-for-agent", gh.issues[0]["labels"])

    def test_failed_ticket_post_does_not_block_outcomes_and_is_retried(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            for number, lane in ((1, "codex"), (2, "claude"), (3, "codex")):
                name = "ticket-%d" % number
                brief = root / "briefs" / lane / "done" / (name + ".md")
                brief.parent.mkdir(parents=True, exist_ok=True)
                if number == 3:
                    _, body = station.incident_probe.brief(REPO, lane, "%s#%d" % (REPO, 50), NOW)
                else:
                    body = "Repo: %s\nIssue: %s#%d\nDeliverable: verify\n" % (REPO, REPO, 42)
                brief.write_text(body)
                path = root / "logs" / lane / (name + ".base-flakes.jsonl")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(event(number)) + "\n")
            gh = Fake()
            gh.fail_post = True
            settings = station.Settings(home, [REPO], ['operator-example'], ['example'],
                                        disk_free_min_gb=0)
            st = station.Station(gh, settings)
            st.now = NOW
            with mock.patch.object(st, "retry_waiting_no_change"), mock.patch.object(station, "_say") as log:
                st.report_outcomes()
                self.assertIn("ticket write failed", str(log.call_args_list))
                reported = json.loads((Path(st.state) / "reported.json").read_text())
                self.assertEqual(reported, {"codex/ticket-1": "done", "claude/ticket-2": "done",
                                            "codex/ticket-3": "done"})
                self.assertEqual(gh.issues, [])
                gh.fail_post = False
                st.report_outcomes()
            self.assertEqual(len(gh.issues), 1)

    def test_closing_a_ticket_does_not_replay_its_flakes(self):
        gh = Fake()
        events = [event(1, NOW - 2), event(2, NOW - 1), event(3)]
        base_flakes.publish(gh, REPO, events, "codex", NOW)
        self.assertEqual(len(gh.issues), 1)
        gh.issues[0].update(state="closed", closed_at=datetime.fromtimestamp(NOW + 1, timezone.utc).isoformat())
        base_flakes.publish(gh, REPO, events, "codex", NOW + 2)
        self.assertEqual(len(gh.issues), 1)
        events.extend(event(n, NOW + n) for n in (4, 5, 6))
        base_flakes.publish(gh, REPO, events, "codex", NOW + 6)
        self.assertEqual(len(gh.issues), 2)

    def test_three_events_spread_over_25_hours_file_no_ticket(self):
        gh = Fake()
        rows = [event(1, NOW - 25 * 3600), event(2, NOW - 2 * 3600), event(3)]
        base_flakes.publish(gh, REPO, rows, "codex", NOW)
        self.assertEqual(gh.issues, [])

    def test_unrecognized_tracker_body_is_not_overwritten(self):
        gh = Fake()
        gh.issues.append(dict(number=1, title=base_flakes.TRACKER_TITLE,
                              body="Operator notes", labels=["loom:factory"], state="open"))
        with self.assertRaises(base_flakes.GitHubError):
            base_flakes.publish(gh, REPO, [event(n) for n in (1, 2, 3)], "codex", NOW)
        self.assertEqual(gh.issues[0]["body"], "Operator notes")

    def test_invalid_sidecar_is_not_silently_acknowledged(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "bad.jsonl"
            for invalid in (b"not json\n", b"\xff\n"):
                with self.subTest(invalid=invalid):
                    path.write_bytes(invalid)
                    with self.assertRaises(base_flakes.GitHubError):
                        base_flakes.read_events(path)
