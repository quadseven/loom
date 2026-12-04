from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import brain, factory, github, invariants, metrics, station  # noqa: E402
from bus.github import GitHubError, RateLimited, Response  # noqa: E402
from bus.invariants import Check, Event, Facts, GateHold, Journal, Posted, Ref, Run, SilentRun, Wait  # noqa: E402
from shadow_env import setUpModule, tearDownModule  # noqa: E402,F401 - shadow off: these tests close

REPO = "example-owner/factory"
OTHER = "example-owner/hidden"
GOAL = 30
AUTHOR = "trusted-example"
T0 = 1_800_000_000.0
DAY_S = 24 * 3600


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def journal(at, holder="muse", step="- Step status: failed (GitHub answered 502)"):
    return "\n".join(["<!-- loom:journal v1 -->", "Tick %s, %s" % (stamp(at), holder), step,
                      "- Shipped: none", "- Cost: 40 requests, 6 minutes"])


def ticket(number, state="open"):
    return {"number": number, "state": state, "labels": [{"name": "loom:ticket"}],
            "body": "Why."}


def epic(number, state="open"):
    return {"number": number, "state": state, "title": "Epic: part %d" % number,
            "labels": [{"name": "epic"}], "body": "Done when: x.\n\nPart of #%d\n" % GOAL}


class FakeGH:
    """The GitHub reads and writes the invariant check makes, on one repo."""

    def __init__(self):
        self.rate = {}
        self.issues = {}
        self.comments = {}
        self.goal_issues = {REPO: [{"number": GOAL, "title": "Loom keeps goals moving",
                                    "labels": [{"name": "loom:goal"}],
                                    "sub_issues_summary": {"total": 40}}]}
        self.pulls = {}
        # (repo, number) -> a pull request as GET .../pulls/N answers it.
        self.pull_state = {}
        self.check_runs = {}
        self.scheduled_runs = {}
        # repo -> the workflows GitHub lists for it (a deleted one is not
        # listed), or a GitHubError. Unset: every workflow with a run is active.
        self.workflows = {}
        self.private = {OTHER}
        self.calls = []
        self.writes = []
        self.search_items = []
        # The open review threads the review bot left on a pull request.
        self.threads = []
        # (repo, issue number) -> its sub-issues, for the goal walk.
        self.subs = {}
        # repo -> its open loom:ticket issues.
        self.tickets = {}
        # Issues GitHub refuses a further sub-issue under (HTTP 422).
        self.refuse_subs = set()

    def paginate(self, path):
        self.calls.append(("GET", path))
        m = re.match(r"/repos/([^/]+/[^/]+)/issues/(\d+)/comments\?", path)
        if m:
            return list(self.comments.get((m.group(1), int(m.group(2))), []))
        m = re.match(r"/repos/([^/]+/[^/]+)/issues\?labels=loom:goal&", path)
        if m:
            return list(self.goal_issues.get(m.group(1), []))
        m = re.match(r"/repos/([^/]+/[^/]+)/issues\?labels=loom:invariant&state=(all|open)", path)
        if m:
            return [i for i in self.issues.values()
                    if m.group(2) == "all" or i["state"] == "open"]
        m = re.match(r"/repos/([^/]+/[^/]+)/issues\?labels=loom:ticket&state=open", path)
        if m:
            return list(self.tickets.get(m.group(1), []))
        m = re.match(r"/repos/([^/]+/[^/]+)/issues\?labels=loom:queued&state=open", path)
        if m:
            return list(self.tickets.get(m.group(1), []))
        # The goal walk (goal, epics, tickets).
        m = re.match(r"/repos/([^/]+/[^/]+)/issues/(\d+)/sub_issues\?", path)
        if m:
            return list(self.subs.get((m.group(1), int(m.group(2))), []))
        if re.match(r"/repos/[^/]+/[^/]+/issues\?labels=epic&", path):
            return []
        raise AssertionError("unexpected paginate %s" % path)

    def rest(self, method, path, body=None):
        self.calls.append((method, path))
        if method != "GET":
            self.writes.append((method, path, body))
        if method == "POST" and path == "/repos/%s/issues" % REPO:
            number = 100 + len(self.issues)
            self.issues[number] = dict(body, number=number, id=9000 + number, state="open",
                                       closed_at=None)
            return Response(201, {"number": number, "id": 9000 + number})
        if method == "GET" and path.startswith("/search/issues?"):
            return Response(200, {"items": self.search_items})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs\?(.+)", path)
        if method == "GET" and m:
            runs = self.scheduled_runs.get(m.group(1), [])
            if isinstance(runs, GitHubError):
                raise runs
            query = parse_qs(m.group(2))
            assert query["event"] == ["schedule"] and query["status"] == ["completed"]
            size = int(query["per_page"][0])
            start = size * (int(query["page"][0]) - 1)
            return Response(200, {"total_count": len(runs),
                                  "workflow_runs": runs[start:start + size]})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/workflows\?per_page=100", path)
        if method == "GET" and m:
            listed = self.workflows.get(m.group(1))
            if isinstance(listed, GitHubError):
                raise listed
            if listed is None:
                runs = self.scheduled_runs.get(m.group(1), [])
                ids = sorted({r["workflow_id"] for r in runs} if isinstance(runs, list) else ())
                listed = [{"id": i, "state": "active"} for i in ids]
            return Response(200, {"total_count": len(listed), "workflows": listed})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/issues/(\d+)/sub_issues", path)
        if method == "POST" and m and int(m.group(2)) in self.refuse_subs:
            raise GitHubError("Validation Failed: sub-issue limit reached", 422)
        if method == "POST" and m:
            child = next((i for i in self.issues.values() if i.get("id") == body["sub_issue_id"]),
                         None)
            if child is not None:
                self.subs.setdefault((m.group(1), int(m.group(2))), []).append(
                    dict(child, labels=[x if isinstance(x, dict) else {"name": x}
                                        for x in child.get("labels", [])]))
            return Response(201, {})
        m = re.fullmatch(r"/repos/[^/]+/[^/]+/issues/(\d+)", path)
        if m and method == "GET":
            issue = self.issues.get(int(m.group(1)))
            if issue is None:
                raise GitHubError("Not Found", 404)
            # As GitHub answers: label objects, and when the issue was opened.
            return Response(200, dict(issue, created_at=issue.get("created_at", stamp(T0)),
                                      labels=[x if isinstance(x, dict) else {"name": x}
                                              for x in issue.get("labels", [])]))
        if m and method == "PATCH":
            self.issues[int(m.group(1))].update(body)
            return Response(200, {})
        m = re.fullmatch(r"/repos/[^/]+/[^/]+/issues/comments/(\d+)", path)
        if method == "PATCH" and m:
            for notes in self.comments.values():
                for note in notes:
                    if note.get("id") == int(m.group(1)):
                        note["body"] = body["body"]
            return Response(200, {})
        if method == "POST" and path.endswith("/comments"):
            m = re.fullmatch(r"/repos/([^/]+/[^/]+)/issues/(\d+)/comments", path)
            if m:
                self.next_comment = getattr(self, "next_comment", 500) + 1
                self.comments.setdefault((m.group(1), int(m.group(2))), []).append(
                    {"id": self.next_comment, "body": body["body"], "created_at": stamp(T0 + 10),
                     "user": {"login": AUTHOR}})
            return Response(201, {"id": getattr(self, "next_comment", 1)})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls/(\d+)", path)
        if m and method == "GET":
            pull = self.pull_state.get((m.group(1), int(m.group(2))))
            if pull is None:
                raise GitHubError("Not Found", 404)
            return Response(200, dict(pull, number=int(m.group(2))))
        if m and method == "PATCH":
            self.pull_state.setdefault((m.group(1), int(m.group(2))), {}).update(body)
            return Response(200, {})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls\?state=open&per_page=100", path)
        if m:
            return Response(200, self.pulls.get(m.group(1), []))
        m = re.match(r"/repos/[^/]+/[^/]+/commits/([0-9a-f]+)/check-runs\?", path)
        if m:
            return Response(200, {"check_runs": self.check_runs.get(m.group(1), [])})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)", path)
        if m:
            return Response(200, {"private": m.group(1) in self.private})
        raise AssertionError("unexpected %s %s" % (method, path))

    def filed(self):
        return [i for i in self.issues.values()]

    def graphql(self, query):
        self.calls.append(("POST", "/graphql"))
        return {"repository": {"pullRequest": {"reviewThreads": {
            "totalCount": len(self.threads), "nodes": self.threads}}}}

    def comment(self, number, at, body, repo=REPO, author=AUTHOR):
        self.comments.setdefault((repo, number), []).append(
            {"body": body, "created_at": stamp(at), "user": {"login": author}})


class StationBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.gh = FakeGH()
        self.said = []
        self.settings = station.Settings(self.home, [REPO, OTHER], [AUTHOR], ["example-owner"],
                                         invariant_goal="%s#%d" % (REPO, GOAL), self_repo=REPO)

    def run_at(self, now):
        st = station.Station(self.gh, self.settings, now=now)
        orig = station._say
        station._say = self.said.append
        try:
            st.check_invariants()
        finally:
            station._say = orig
        return st

    def write(self, path, text, at=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        if at is not None:
            os.utime(path, (at, at))

    def lane_ticket(self, number, labels=("loom:ticket", "loom:pr"), state="open"):
        """The issue that carries a lane pull request."""
        self.gh.issues[number] = {"number": number, "state": state, "body": "Why.",
                                  "labels": [{"name": n} for n in labels]}

    def lane_pull(self, number, ticket, opened, labels=(), author=AUTHOR):
        """An open, non-draft lane pull request opened at `opened`, on the
        branch its ticket number names."""
        self.gh.pulls.setdefault(REPO, []).append(
            {"number": number, "created_at": stamp(opened),
             "head": {"ref": "loom/%d-thing" % ticket, "sha": "%x" % number},
             "labels": [{"name": n} for n in labels], "user": {"login": author}})

    def bot_threads(self, count=1):
        """`count` unresolved review threads the review bot opened."""
        self.gh.threads = [{"id": "T%d" % i, "comments": {"nodes": [
            {"author": {"login": "grug-tribe[bot]"}, "body": "naming %d" % i}]}}
            for i in range(count)]

    def breaches(self):
        """The invariant issues this pass filed."""
        return [i for i in self.gh.filed() if invariants.LABEL in i.get("labels", [])]


class AcceptanceTest(StationBase):
    def test_transcript_coverage_names_a_missing_run_slot_on_the_invariant_pass(self):
        self.settings.transcript_url = "https://dashboard.example.com/api/transcripts?key=example"
        self.settings.transcript_token_ssm = "/example/upload-token"
        for slot, age in (("spark", 600), ("spark-2", 600), ("spark-3", DAY_S + 60)):
            self.write(os.path.join(self.home, "briefs", slot, "done", "example.md"), "# Brief\n", T0 - age)
        fetch = mock.Mock(return_value={"slots": ["spark"]})
        st = station.Station(self.gh, self.settings, now=T0, fetch=fetch,
                             read_secret=lambda name, region: "upload-example")

        with mock.patch.object(station, "_say", self.said.append):
            st.check_invariants()

        fetch.assert_called_once_with("https://dashboard.example.com/api/transcripts/coverage?key=example",
                                      "upload-example")
        self.assertEqual([line for line in self.said if line.startswith("transcript coverage:")],
                         ["transcript coverage: no stored run in the last 24 hours for spark-2"])

    def test_transcript_coverage_reports_an_unreadable_store_as_unknown(self):
        self.settings.transcript_url = "https://dashboard.example.com/api/transcripts"
        self.settings.transcript_token_ssm = "/example/upload-token"
        self.write(os.path.join(self.home, "briefs", "spark-2", "done", "example.md"), "# Brief\n", T0 - 600)
        opener = mock.Mock()
        opener.open.side_effect = OSError("example transport detail")
        st = station.Station(self.gh, self.settings, now=T0,
                             read_secret=lambda name, region: "upload-example")

        with (mock.patch.object(station, "_say", self.said.append),
              mock.patch.object(station.brain_memory, "opener_for", return_value=opener),
              mock.patch.object(station.time, "sleep") as sleep):
            st.check_invariants()

        opener.open.assert_called_once()
        self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 6)
        sleep.assert_not_called()
        self.assertEqual([line for line in self.said if line.startswith("transcript coverage:")],
                         ["transcript coverage: dashboard read unavailable"])

    def test_transcript_coverage_reads_fresh_relay_evidence_without_station_egress(self):
        self.settings.transcript_spool_dir = os.path.join(self.home, "state", "transcript-spool")
        self.write(os.path.join(self.home, "briefs", "spark-2", "done", "example.md"), "# Brief\n", T0 - 600)
        self.write(os.path.join(self.settings.transcript_spool_dir, "coverage.json"),
                   json.dumps({"at": T0 - 30, "slots": ["codex"]}))
        st = station.Station(self.gh, self.settings, now=T0,
                             read_secret=lambda *_: self.fail("the station must not read the upload token"))
        with mock.patch.object(station, "_say", self.said.append):
            st.check_invariants()
        self.assertEqual([line for line in self.said if line.startswith("transcript coverage:")],
                         ["transcript coverage: no stored run in the last 24 hours for spark-2"])

    def test_event_log_hashes_inputs_and_ignores_untrusted_rows(self):
        st = station.Station(self.gh, self.settings, now=T0)
        private_value = "private-host.example.invalid"
        st._event("rewrite_skipped", private_value, private_value, private_value, private_value)
        with open(st.event_log, encoding="utf-8") as stream:
            raw = stream.read()
        self.assertNotIn(private_value, raw)
        with open(st.event_log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": T0, "kind": "not_claiming", "reason": private_value}) + "\n")
            stream.write(json.dumps({"at": "not-a-time", "kind": "not_claiming",
                                     "reason": "0" * 64}) + "\n")
        events = st._read_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].reason, hashlib.sha256(private_value.encode()).hexdigest())

    def unwritable_event_log(self):
        """A home whose logs directory cannot be made: a plain file sits on
        its path, so every event-log open raises an OSError."""
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, "logs"), "w", encoding="utf-8") as fh:
            fh.write("not a directory")

    def test_an_event_log_that_cannot_be_written_does_not_fail_the_decision(self):
        # loom#763: _event let a disk error escape into _refuse and the
        # rewrite loop, so one lost log line failed the whole decision.
        self.unwritable_event_log()
        st = station.Station(self.gh, self.settings, now=T0)
        orig = station._say
        station._say = self.said.append
        try:
            st._event("rewrite_skipped", "no agent command for this repo", "x/y#1")
        finally:
            station._say = orig
        self.assertTrue(any("event log" in line for line in self.said), self.said)

    def test_an_event_log_that_cannot_be_read_leaves_only_events_unknown(self):
        # loom#763: _invariant_facts reads each source on its own, but the
        # event log was read outside that guard, so one unreadable log dir
        # made every invariant find nothing this pass.
        self.unwritable_event_log()
        st = station.Station(self.gh, self.settings, now=T0)
        orig = station._say
        station._say = self.said.append
        try:
            facts = st._invariant_facts({})
        finally:
            station._say = orig
        self.assertIsNone(facts.events)
        self.assertIsNotNone(facts.held)
        self.assertTrue(any("could not read events" in line for line in self.said), self.said)

    def test_repeated_rewrite_skip_files_once_across_two_hours(self):
        path = os.path.join(self.home, "logs", "events.jsonl")
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as stream:
            for at in range(int(T0 - 3600), int(T0) + 1, 60):
                stream.write(json.dumps({"at": at, "kind": "rewrite_skipped",
                             "reason": hashlib.sha256(b"no agent command for this repo").hexdigest()}) + "\n")
        self.run_at(T0)
        with open(path, "a", encoding="utf-8") as stream:
            for at in range(int(T0), int(T0 + 3601), 60):
                stream.write(json.dumps({"at": at, "kind": "rewrite_skipped",
                             "reason": hashlib.sha256(b"no agent command for this repo").hexdigest()}) + "\n")
        self.run_at(T0 + 3600)
        made = [i for i in self.gh.issues.values()
                if "repeated-failure" in i.get("body", "")]
        self.assertEqual(len(made), 1)

    def write_events(self, rows):
        path = os.path.join(self.home, "logs", "events.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as stream:
            for at, kind, reason in rows:
                stream.write(json.dumps({"at": at, "kind": kind,
                                         "reason": hashlib.sha256(reason.encode()).hexdigest()}) + "\n")

    def repeated_failure_tickets(self):
        return [i for i in self.gh.issues.values() if "repeated-failure" in i.get("body", "")]

    def test_repeated_failure_fires_between_irregular_passes(self):
        self.write_events((at, "rewrite_skipped", "no agent command for this repo")
                          for at in range(int(T0 - 3650), int(T0) + 1, 290))
        self.run_at(T0)
        self.assertEqual(len(self.repeated_failure_tickets()), 1)

    def test_a_rewrite_success_with_another_reason_suppresses_every_rewrite_failure(self):
        self.write_events([(at, kind, "no agent command for this repo")
                           for at in range(int(T0 - 3600), int(T0) + 1, 60)
                           for kind in ("rewrite_skipped", "rewrite_failed")]
                          + [(T0 - 1800, "rewrite_succeeded", "rewrote the body")])
        self.run_at(T0)
        self.assertEqual(self.repeated_failure_tickets(), [])

    def test_a_model_wait_success_suppresses_repeated_model_wait_failure(self):
        self.write_events([(at, "model_wait", "no free lane takes model claude-sonnet-5-5")
                           for at in range(int(T0 - 7200), int(T0 - 3600) + 1, 60)]
                          + [(T0 - 1800, "model_wait_succeeded", "found free lane opencode-go-3 for model claude-sonnet-5-5")])
        self.run_at(T0)
        self.assertEqual(self.repeated_failure_tickets(), [])

    def test_thirteen_metrics_lines_for_one_day_file_one_ticket_and_a_second_pass_none(self):
        for i in range(13):
            self.gh.comment(GOAL, T0 - 3600 + i * 60,
                            "%s\n2027-01-15: 6/9 pass; streak 0/7\n" % metrics.MARKER)
        self.run_at(T0)
        filed = self.gh.filed()
        self.assertEqual(len(filed), 1, self.said)
        self.assertIn("13 times for 2027-01-15", filed[0]["title"])
        self.assertEqual(filed[0]["labels"], ["loom:triage", "loom:invariant"])
        self.assertIn("Part of #%d" % GOAL, filed[0]["body"])
        writes = list(self.gh.writes)
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(len(self.gh.filed()), 1)
        self.assertEqual(self.gh.writes, writes)

    def test_two_journals_with_a_failed_status_step_file_a_ticket_naming_the_holder(self):
        self.gh.comment(GOAL, T0 - 2400, journal(T0 - 2400, holder="night-brain"))
        self.gh.comment(GOAL, T0 - 600, journal(T0 - 600, holder="night-brain"))
        self.run_at(T0)
        filed = self.gh.filed()
        self.assertEqual(len(filed), 1, self.said)
        self.assertIn("night-brain", filed[0]["title"])
        self.assertIn("status failed: (GitHub answered 502)", filed[0]["body"])

    def test_a_lane_with_twelve_runs_and_none_done_files_a_ticket_with_its_last_reason(self):
        for i in range(12):
            name = "example-owner.factory-%d-1" % (200 + i)
            at = T0 - 7200 + i * 300
            self.write(os.path.join(self.home, "briefs", "spark", "failed", name + ".md"),
                       "Issue: %s#%d\n" % (REPO, 200 + i), at - 300)
            reason = "spark answered 503" if i == 11 else "agent made no commit"
            self.write(os.path.join(self.home, "logs", "spark", name + ".log"),
                       "[%s] example-owner.factory-%d failed: [work] %s\n" % (stamp(at), 200 + i, reason),
                       at)
        self.run_at(T0)
        filed = self.gh.filed()
        self.assertEqual(len(filed), 1, self.said)
        self.assertIn("Lane spark: 12 runs in 24 hours and none done", filed[0]["title"])
        self.assertIn("spark answered 503", filed[0]["body"])
        self.assertNotIn("example-owner/factory", filed[0]["body"])


class StationTest(StationBase):
    def test_nothing_broken_files_nothing_and_checks_at_most_every_few_minutes(self):
        self.run_at(T0)
        self.assertEqual(self.gh.writes, [])
        self.gh.calls.clear()
        self.run_at(T0 + 10)
        self.assertEqual(self.gh.calls, [])

    def test_settings_read_the_goal_and_plan_check_from_the_environment(self):
        s = station.Settings.from_env({"LOOM_HOME": self.home, "LOOM_STATUS_REPO": REPO,
                                       "LOOM_INVARIANT_GOAL": "%s#5" % REPO,
                                       "LOOM_PLAN_CHECK": "My Plan"})
        self.assertEqual((s.invariant_goal, s.plan_check), ("%s#5" % REPO, "My Plan"))
        s = station.Settings.from_env({"LOOM_HOME": self.home, "LOOM_STATUS_REPO": REPO})
        self.assertEqual(s.plan_check, invariants.DEFAULT_PLAN_CHECK)

    def test_the_metrics_goal_in_the_self_repo_is_the_default_goal(self):
        self.settings.invariant_goal = ""
        self.settings.metrics_goal = "%s#12" % REPO
        self.assertEqual(station.Station(self.gh, self.settings, now=T0)._invariant_goal(), (REPO, 12))
        self.settings.metrics_goal = "%s#12" % OTHER
        self.assertEqual(station.Station(self.gh, self.settings, now=T0)._invariant_goal(), (REPO, GOAL))

    def test_a_private_goal_home_is_named_in_words_only(self):
        self.gh.goal_issues[OTHER] = [{"number": 3, "title": "Hidden", "labels": []}]
        self.gh.subs[(OTHER, 3)] = [ticket(7)]
        self.run_at(T0)
        filed = self.gh.filed()
        self.assertEqual(len(filed), 1, self.said)
        text = filed[0]["title"] + filed[0]["body"]
        self.assertIn("issue 3 of a private repo", text)
        self.assertNotIn("hidden", text)

    def test_a_lane_plan_check_failed_over_half_an_hour_ago_files_a_ticket(self):
        self.gh.pulls[REPO] = [
            {"number": 7, "head": {"ref": "loom/7-thing", "sha": "abc123"}, "user": {"login": AUTHOR}},
            {"number": 8, "head": {"ref": "loom/8-thing", "sha": "def456"}, "user": {"login": AUTHOR}},
            {"number": 9, "head": {"ref": "my-branch", "sha": "fed789"}, "user": {"login": AUTHOR}}]
        failed = {"name": invariants.DEFAULT_PLAN_CHECK, "status": "completed", "conclusion": "failure",
                  "output": {"title": "Size section missing"}}
        self.gh.check_runs["abc123"] = [dict(failed, completed_at=stamp(T0 - 3600))]
        self.gh.check_runs["def456"] = [dict(failed, completed_at=stamp(T0 - 600))]
        self.gh.check_runs["fed789"] = [dict(failed, completed_at=stamp(T0 - 3600))]
        self.run_at(T0)
        filed = self.gh.filed()
        self.assertEqual(len(filed), 1, self.said)
        self.assertEqual("Invariant: plan-check-failed in %s" % REPO, filed[0]["title"])
        self.assertIn("- Lane pull request #7: %s failure; it says: Size section missing "
                      "(since %s)" % (invariants.DEFAULT_PLAN_CHECK, stamp(T0 - 3600)),
                      filed[0]["body"])
        self.assertNotIn("#8", filed[0]["body"])

    def test_a_lane_held_over_two_hours_with_nothing_of_its_tier_queued_files_nothing(self):
        usage = os.path.join(self.home, "state", "usage", "agy.json")
        for at in (T0, T0 + 3 * 3600):
            self.write(usage, '{"lane": "agy", "at": %d, "available": false, "reason": "limit: quota"}'
                       % at)
            self.run_at(at)
        self.assertEqual(self.gh.filed(), [])
        self.assertTrue(any("/issues?labels=loom:ticket" in c[1] for c in self.gh.calls))

    def out_of_credit(self, lanes, at):
        """Each lane's heartbeat at `at`: held out of credit, as run_lane.sh
        writes it."""
        for lane in lanes:
            self.write(os.path.join(self.home, "state", "usage", lane + ".json"), json.dumps(
                {"lane": lane, "at": at, "available": False,
                 "reason": "limit: out of credit; unavailable until %s" % stamp(at + DAY_S)}))

    def queued_ticket(self, number, *labels, author=AUTHOR, difficulty="hard"):
        self.gh.tickets.setdefault(REPO, []).append(
            {"number": number, "state": "open", "user": {"login": author},
             "body": "Difficulty: %s\n\n## Why\nx\n" % difficulty,
             "labels": [{"name": n} for n in ("loom:ticket",) + labels]})

    def held_out_of_credit(self):
        """Two anthropic slots out of credit for three hours, with one hard
        ticket queued: the breach the no-top-up rule is about."""
        self.queued_ticket(653, "loom:queued")
        for at in (T0, T0 + 3 * 3600):
            self.out_of_credit(("anthropic", "anthropic-2"), at)
            self.run_at(at)

    def test_an_out_of_credit_lane_held_while_its_tier_waits_files_by_default(self):
        self.held_out_of_credit()
        (filed,) = self.breaches()
        self.assertIn("2 lanes held by a limit", filed["title"])
        for lane in ("anthropic", "anthropic-2"):
            self.assertIn("- %s: held by a limit since" % lane, filed["body"])

    def test_no_topup_skips_lanes_held_out_of_credit_on_that_account(self):
        self.settings.no_topup = ["anthropic"]
        self.held_out_of_credit()
        self.assertEqual(self.breaches(), [])
        # Verify-handoff coverage reads the open ticket list once per repo.
        ticket_reads = [path for _, path in self.gh.calls
                        if "/issues?labels=loom:ticket&state=open" in path]
        self.assertEqual(len(ticket_reads), 2 * len(self.settings.repos))

    def test_no_topup_still_files_a_lane_of_that_account_held_by_another_limit(self):
        self.settings.no_topup = ["anthropic"]
        self.queued_ticket(653, "loom:queued")
        usage = os.path.join(self.home, "state", "usage", "anthropic-3.json")
        for at in (T0, T0 + 3 * 3600):
            self.write(usage, json.dumps({"lane": "anthropic-3", "at": at, "available": False,
                                          "reason": "limit: rate limited"}))
            self.run_at(at)
        (filed,) = self.breaches()
        self.assertIn("1 lane held by a limit", filed["title"])
        self.assertIn("- anthropic-3: held by a limit since", filed["body"])

    def test_a_lane_whose_limit_hold_expired_is_not_held(self):
        # A hold whose time has passed is no hold: the lane is free again and
        # the lane-held invariant stops firing, as the Usage view reads the
        # same heartbeat the same way. 2026-10-20: a lane held by a limit the
        # provider had already lifted stayed held for days.
        self.queued_ticket(653, "loom:queued", difficulty="medium")
        usage = os.path.join(self.home, "state", "usage", "opencode-go.json")
        for at in (T0, T0 + 3 * 3600):
            self.write(usage, json.dumps(
                {"lane": "opencode-go", "at": at, "available": False,
                 "reason": "limit: the provider's monthly limit (429 GoUsageLimitError)",
                 "retry_at": at - 3600}))
            self.run_at(at)
        self.assertEqual(self.breaches(), [])

    def test_a_lane_held_by_a_limit_that_has_not_expired_is_held(self):
        self.queued_ticket(653, "loom:queued", difficulty="medium")
        usage = os.path.join(self.home, "state", "usage", "opencode-go.json")
        for at in (T0, T0 + 3 * 3600):
            self.write(usage, json.dumps(
                {"lane": "opencode-go", "at": at, "available": False,
                 "reason": "limit: the provider's monthly limit (429 GoUsageLimitError)",
                 "retry_at": at + 7 * 86400}))
            self.run_at(at)
        (filed,) = self.breaches()
        self.assertIn("- opencode-go: held by a limit since", filed["body"])

    def test_a_lane_held_by_a_limit_with_no_end_is_held(self):
        # A hold with no known end (an expired key, a limit the provider gave
        # no reset for) is held until the lane says otherwise.
        self.queued_ticket(653, "loom:queued", difficulty="medium")
        usage = os.path.join(self.home, "state", "usage", "opencode-go.json")
        for at in (T0, T0 + 3 * 3600):
            self.write(usage, json.dumps(
                {"lane": "opencode-go", "at": at, "available": False,
                 "reason": "limit: the provider's monthly limit (429 GoUsageLimitError)"}))
            self.run_at(at)
        (filed,) = self.breaches()
        self.assertIn("- opencode-go: held by a limit since", filed["body"])

    def test_a_ticket_queued_beside_a_later_state_or_claimed_elsewhere_is_not_counted(self):
        self.queued_ticket(653, "loom:queued", "loom:shipped")
        self.queued_ticket(629, "loom:queued", "claim:another-operator")
        self.queued_ticket(609, "loom:queued", "loom:merged")
        self.queued_ticket(41, "loom:queued")
        for at in (T0, T0 + 3 * 3600):
            self.out_of_credit(("anthropic",), at)
            self.run_at(at)
        (filed,) = self.breaches()
        self.assertIn("1 tickets of its tier queued: #41\n", filed["body"])
        for shipped in ("#653", "#629", "#609"):
            self.assertNotIn(shipped, filed["body"])

    def test_a_queued_lane_ticket_with_no_brief_headers_files_a_breach_and_a_valid_one_does_not(self):
        self.gh.tickets.setdefault(REPO, []).append(
            {"number": 41, "state": "open", "user": {"login": AUTHOR},
             "body": "## Why\nA ticket filed with no header lines at all.\n",
             "labels": [{"name": n} for n in ("loom:ticket", "loom:queued", "lane:muse")]})
        self.gh.tickets[REPO].append(
            {"number": 42, "state": "open", "user": {"login": AUTHOR},
             "body": "Difficulty: medium\n\n## Why\nx\n",
             "labels": [{"name": n} for n in ("loom:ticket", "loom:queued", "lane:muse")]})
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("queued-ticket-no-headers", filed["body"])
        self.assertIn("#41", filed["title"] + filed["body"])
        self.assertNotIn("#42", filed["title"] + filed["body"])

    def test_no_topup_is_read_from_the_environment(self):
        self.assertEqual(station.Settings.from_env({"LOOM_NO_TOPUP": "Anthropic, zen"}).no_topup,
                         ["anthropic", "zen"])
        self.assertEqual(station.Settings.from_env({}).no_topup, [])

    def test_a_lane_pull_open_past_the_limit_whose_ticket_is_not_a_loom_ticket_files_a_breach(self):
        self.lane_ticket(481, labels=("epic",))
        self.lane_pull(534, 481, T0 - 25 * 3600)
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertEqual("Invariant: lane-pr-stalled in %s" % REPO, filed["title"])
        self.assertIn("- Lane pull request #534: no open loom:ticket carries it; ticket: #481, "
                      "which is not an open loom:ticket (since %s)" % stamp(T0 - 25 * 3600),
                      filed["body"])
        self.assertIn("`lane-pr-stalled`", filed["body"])

    def test_a_lane_pull_whose_ticket_was_closed_is_a_breach_for_the_same_reason(self):
        self.lane_ticket(481, state="closed")
        self.lane_pull(534, 481, T0 - 25 * 3600)
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("#534: no open loom:ticket carries it", filed["body"])
        self.assertIn("#481, which is not an open loom:ticket", filed["body"])

    def test_a_lane_pull_past_the_ladder_files_a_breach_and_five_hours_old_does_not(self):
        self.lane_ticket(506, labels=("loom:ticket", "loom:failed"))
        self.lane_ticket(507, labels=("loom:ticket", "loom:failed"))
        self.lane_pull(657, 506, T0 - 25 * 3600)
        self.lane_pull(658, 507, T0 - 5 * 3600)
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("- Lane pull request #657: ticket past the model ladder; ticket: #506 "
                      "(loom:failed)", filed["body"])
        self.assertIn("ticket past the model ladder: brief the work again", filed["body"])
        self.assertNotIn("#658", filed["title"] + filed["body"])

    def test_a_lane_pull_closed_past_the_ladder_clears_its_finding_on_the_next_pass(self):
        # loom#2027: the factory closes such a pull request; the stalled
        # finding is gone on the next pass and its issue closes once quiet.
        self.lane_ticket(506, labels=("loom:ticket", "loom:failed", "handoff:claude"))
        self.lane_pull(657, 506, T0 - 25 * 3600)
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertEqual(filed["state"], "open")
        self.gh.pulls[REPO] = []  # closed by the factory: no longer listed open
        st = self.run_at(T0 + invariants.CHECK_EVERY)
        facts = st._invariant_facts({})
        self.assertEqual(invariants.lane_pr_stalled(facts), [])
        self.assertEqual(len(self.breaches()), 1)
        self.run_at(T0 + invariants.CLEAR_AFTER + 3 * invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)

    def test_a_lane_pull_with_open_review_threads_and_no_fix_round_files_a_breach(self):
        self.lane_ticket(602)
        self.lane_pull(660, 602, T0 - 25 * 3600)
        self.bot_threads(2)
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("#660: 2 review threads, no fix round", filed["body"])
        self.assertLessEqual(len(filed["title"]), 72)
        self.assertIn("bus.brain fix", filed["body"])

    def test_a_stalled_lane_pull_with_open_threads_queues_a_fix_round(self):
        self.lane_ticket(602, labels=("loom:ticket", "loom:pr", "lane:codex"))
        self.lane_pull(660, 602, T0 - invariants.PR_STALLED - 1)
        self.bot_threads(1)
        with mock.patch("bus.brain.fix", return_value=True) as fix:
            self.run_at(T0)
        fix.assert_called_once()
        args, kwargs = fix.call_args
        self.assertEqual(args[1:4], (REPO, 660, (REPO, 602)))
        self.assertEqual(args[4], factory.FIX_NOTES)
        self.assertEqual(kwargs["lane"], "codex")
        self.assertEqual(kwargs["authors"], [AUTHOR])

    def test_a_lane_pull_without_threads_does_not_queue_an_automatic_fix(self):
        self.lane_ticket(602, labels=("loom:ticket", "loom:pr", "lane:codex"))
        self.lane_pull(660, 602, T0 - invariants.PR_STALLED - 1)
        with mock.patch("bus.brain.fix") as fix:
            self.run_at(T0)
        fix.assert_not_called()

    def test_a_lane_pull_with_its_fix_round_queued_or_waiting_to_merge_files_nothing(self):
        self.lane_ticket(603, labels=("loom:ticket", "loom:briefed", "lane:zen"))
        self.lane_pull(661, 603, T0 - 25 * 3600)
        self.bot_threads()
        self.gh.comment(603, T0 - 3600,
                        "<!-- loom:fix v1 -->\n<!-- loom:fix-head %x -->" % 661)
        self.run_at(T0)
        self.assertEqual(self.breaches(), [], self.said)
        # The same pull request clean: the brain merges it.
        self.gh.threads = []
        self.lane_ticket(603)
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(self.breaches(), [], self.said)

    def test_a_stale_lane_pull_nothing_can_read_is_skipped_rather_than_reported(self):
        self.lane_pull(670, 699, T0 - 25 * 3600)  # the ticket it names is gone
        self.lane_pull(671, 481, T0 - 25 * 3600, author="stranger")
        self.run_at(T0)
        self.assertEqual(self.breaches(), [], self.said)
        self.assertTrue(any("unreadable" in line for line in self.said), self.said)

    def unlinked_goal(self):
        """A goal home with one open ticket under no epic."""
        self.gh.subs[(REPO, GOAL)] = [ticket(7)]

    def test_a_goal_whose_tickets_all_sit_under_epics_is_healthy(self):
        self.gh.subs[(REPO, GOAL)] = [epic(40)]
        self.gh.subs[(REPO, 40)] = [ticket(7), ticket(8, state="closed")]
        self.run_at(T0)
        self.assertEqual(self.gh.filed(), [], self.said)

    def test_each_epic_shape_opens_its_invariant_once_and_clearing_closes_it(self):
        cases = {
            "ticket-outside-epic": (lambda: self.gh.subs.update({(REPO, GOAL): [ticket(7)]}),
                                    "1 open tickets sit under no epic across 1 goal homes"),
            "epic-over-cap": (lambda: self.gh.subs.update({
                (REPO, GOAL): [epic(40)],
                (REPO, 40): [ticket(n) for n in range(50, 66)]}),
                "Epic #40 of goal home #30: 16 open tickets (cap 15)"),
            "goal-epics-over-cap": (lambda: self.gh.subs.update({
                (REPO, GOAL): [epic(n) for n in range(40, 47)]}),
                "Goal home #30: 7 open epics (cap 6)"),
            "closed-epic-open-tickets": (lambda: self.gh.subs.update({
                (REPO, GOAL): [epic(40, state="closed")],
                (REPO, 40): [dict(ticket(7), id=9007)]}),
                "Closed epic #40 of goal home #30: 1 open tickets, #7"),
            # loom#2030: two open epics in one repo with one title.
            "epic-title-shared": (lambda: self.gh.subs.update({
                (REPO, GOAL): [dict(epic(40), title="Epic: one name"),
                               dict(epic(41), title="Epic: one  name"), epic(42)]}),
                "Open epics with one title: #40, #41"),
        }
        for name, (shape, title) in cases.items():
            with self.subTest(name):
                self.setUp()
                shape()
                self.run_at(T0)
                filed = self.gh.filed()
                self.assertEqual(len(filed), 1, self.said)
                if name in invariants.ROLLED:
                    self.assertEqual("Invariant: %s in %s" % (name, REPO), filed[0]["title"])
                    self.assertIn(title, filed[0]["body"])
                else:
                    self.assertIn(title, filed[0]["title"])
                self.assertIn("`%s`" % name, filed[0]["body"])
                # Still broken a pass later: nothing more is filed.
                self.run_at(T0 + invariants.CHECK_EVERY)
                self.assertEqual(len(self.gh.filed()), 1)
                self.assertEqual(filed[0]["state"], "open")
                # Cleared: once the shape is gone long enough, the issue closes.
                self.gh.subs.clear()
                self.run_at(T0 + 2 * invariants.CHECK_EVERY)
                self.run_at(T0 + invariants.CLEAR_AFTER + 3 * invariants.CHECK_EVERY)
                self.assertEqual(filed[0]["state"], "closed", self.said)

    def test_closed_epic_report_clears_when_only_nonmovable_children_remain(self):
        self.gh.subs[(REPO, GOAL)] = [epic(40, state="closed")]
        triage = dict(ticket(7), id=9007, labels=[{"name": "loom:triage"}])
        pull = dict(ticket(8), id=9008, pull_request={})
        ask = dict(ticket(9), id=9009, labels=[{"name": "loom:ticket"}, {"name": "needs:human"}])
        child_epic = dict(epic(10), id=9010)
        closed = dict(ticket(11, state="closed"), id=9011)
        stranded = dict(ticket(12), id=9012, body="Why.\n\nPart of #40\n")
        self.gh.subs[(REPO, 40)] = [triage, pull, ask, child_epic, closed]
        self.gh.tickets[REPO] = [stranded]

        self.run_at(T0)
        (report,) = self.gh.filed()
        self.assertIn("Closed epic #40 of goal home #30: 1 open tickets, #12", report["body"])

        self.gh.tickets[REPO].clear()
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.run_at(T0 + invariants.CHECK_EVERY + invariants.CLEAR_AFTER)
        self.assertEqual(report["state"], "closed", self.said)

    def test_epic_over_cap_counts_sub_issues_and_part_of_links_once(self):
        """loom#2023: 13 sub-issues plus 4 issues linked only by a Part of
        line (one of them closed) are 16 open tickets, none counted twice."""
        part_of = lambda n, state="open": dict(ticket(n, state), body="Why.\n\nPart of #40\n")  # noqa: E731
        subs = [ticket(n) for n in range(50, 63)]
        self.gh.subs[(REPO, GOAL)] = [epic(40)]
        self.gh.subs[(REPO, 40)] = subs
        self.gh.tickets[REPO] = subs + [part_of(70), part_of(71), part_of(72)]
        # The search finds every Part of #40 issue, the closed one too, and a
        # sub-issue that also says so is still counted once.
        self.gh.search_items = [part_of(70), part_of(71), part_of(72),
                                part_of(73, "closed"), part_of(50)]
        self.run_at(T0)
        (filed,) = self.gh.filed()
        self.assertIn("Epic #40 of goal home #30: 16 open tickets (cap 15)", filed["body"])

    def test_a_goal_makes_one_part_of_search_however_many_epics_it_holds(self):
        """loom#2321: one search per five epics, about 35 a check, spent
        GitHub's 30 a minute and stopped the pass inside this step."""
        self.gh.subs[(REPO, GOAL)] = [epic(n) for n in range(40, 47)]
        self.gh.search_items = [dict(ticket(70, "closed"), body="Why.\n\nPart of #46\n")]
        self.run_at(T0)
        searches = [path for _, path in self.gh.calls if path.startswith("/search/issues?")]
        goal_searches = [path for path in searches if "no%3Aparent-issue" in path]
        self.assertEqual(len(goal_searches), 1, searches)
        self.assertIn("no%3Aparent-issue", goal_searches[0])

    def test_a_check_a_rate_limit_stopped_waits_like_any_other(self):
        """loom#2321: checked was saved only after the reads, so a stopped
        check ran again next pass and hit the same limit."""
        limited = RateLimited("GET /search/issues -> 403", 403, "", 0)
        with mock.patch.object(station.Station, "_invariant_facts", side_effect=limited):
            with self.assertRaises(RateLimited):
                self.run_at(T0)
        with mock.patch.object(station.Station, "_invariant_facts") as facts:
            self.run_at(T0 + 1)
        facts.assert_not_called()

    def test_epic_over_cap_flags_the_standing_repairs_epic_at_the_sub_issue_limit(self):
        repairs = dict(epic(50), title=brain.REPAIRS_TITLE,
                       sub_issues_summary={"total": 100, "completed": 98})
        self.gh.subs[(REPO, GOAL)] = [repairs]
        self.gh.subs[(REPO, 50)] = [ticket(n, state="closed") for n in range(200, 300)]
        self.run_at(T0)
        (filed,) = self.gh.filed()
        self.assertIn("Epic #50 of goal home #30: 100 sub-issues (GitHub's limit 100)",
                      filed["body"])
        self.assertIn("`epic-over-cap`", filed["body"])

    def test_a_goal_home_exception_raises_its_epic_cap(self):
        self.gh.goal_issues[REPO][0]["body"] = "Epic cap: 8 until 2999-12-31\n"
        self.gh.subs[(REPO, GOAL)] = [epic(n) for n in range(40, 47)]
        self.run_at(T0)
        self.assertEqual(self.gh.filed(), [], self.said)

    def test_repeated_untrusted_labeler_refusals_open_the_invariant_once(self):
        refusals = os.path.join(self.home, "state", "station", "labeler_refusals.json")
        self.write(refusals, json.dumps({"loom-app[bot]": [T0 - 60 * n for n in range(1, 5)]}))
        self.run_at(T0)
        self.run_at(T0 + invariants.CHECK_EVERY)
        (issue,) = self.gh.filed()
        self.assertIn("loom-app[bot]", issue["title"])

    def test_breaches_wait_while_the_github_budget_is_low(self):
        self.unlinked_goal()
        self.gh.rate = {"core": (10, 5000, int(T0) + 3600)}
        self.run_at(T0)
        self.assertEqual(self.gh.filed(), [])
        self.gh.rate = {}
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(len(self.gh.filed()), 1)

    def test_the_station_standup_on_the_invariant_goal_lists_open_breaches(self):
        self.unlinked_goal()
        st = self.run_at(T0)
        number = self.gh.filed()[0]["number"]
        body = st._overdue_standup_body([], None, st._open_breaches(REPO, GOAL))
        self.assertIn("Invariants broken: #%d 1 open tickets sit under no epic across 1 goal homes."
                      % number, body)
        self.assertNotIn("Invariants broken", st._overdue_standup_body([], None))


class SettledSubjectTest(StationBase):
    """loom#2022: an invariant issue whose subject settled for good (its lane
    pull request merged or closed, its epic back at the cap) closes on the
    next pass with one note naming how, not after the clear wait. Since
    loom#2099 these kinds file no per-violation issue, so this covers the
    ones filed before it; a live subject is a line of its tracking issue."""

    def legacy(self, invariant, subject, number=90, labels=None, kept=True, title=None):
        """A per-violation issue as the station filed it before loom#2099,
        with station state that knows its subject unless `kept` is False."""
        key = invariants.Breach(invariant, subject, "t", (), T0).key
        self.gh.issues[number] = {
            "number": number, "id": 9000 + number, "state": "open", "closed_at": None,
            "title": title or "Old %s issue" % invariant,
            "body": "%s\nOld text.\n\nPart of #%d" % (invariants.MARKER % key, GOAL),
            "labels": [{"name": n} for n in (labels or invariants.LABELS)]}
        self.write(os.path.join(self.home, "state", "station", "invariants.json"),
                   json.dumps({"issues": {key: number},
                               "subjects": {key: subject} if kept else {}}))
        return self.gh.issues[number]

    def leave_open_set(self, **pull):
        self.gh.pulls[REPO] = []
        self.gh.pull_state[(REPO, 660)] = dict({"state": "closed"}, **pull)

    def notes(self, filed):
        return [c["body"] for c in self.gh.comments.get((REPO, filed["number"]), [])]

    def unmapped(self):
        """The issue the 13 of loom#2257 were: no subject map entry, and its
        marker holds only the hash of its subject."""
        return self.legacy("lane-pr-stalled", "%s#660" % REPO, kept=False,
                           title="Lane pull request #660 open 25.0 hours: x")

    def test_a_merged_lane_pull_closes_its_issue_with_one_note_naming_the_merge(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO)
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertEqual(filed["state_reason"], "not_planned")
        (note,) = self.notes(filed)
        self.assertIn("pull request #660 merged at %s" % stamp(T0 + 100), note)
        self.assertIn(invariants.CLEARED_TEXT, note)
        # A later pass writes nothing more, and no tracking issue is filed.
        self.run_at(T0 + 2 * invariants.CHECK_EVERY)
        self.assertEqual(self.notes(filed), [note])
        self.assertEqual(self.breaches(), [])

    def test_a_lane_pull_closed_unmerged_closes_its_issue_too(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO)
        self.leave_open_set(merged_at=None, closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertIn("pull request #660 was closed unmerged at %s" % stamp(T0 + 100),
                      "".join(self.notes(filed)))

    def test_it_closes_whatever_labels_the_issue_carries(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO,
                            labels=[invariants.LABEL, "needs-info"])
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)

    def test_a_failed_rewritten_ticket_closes_when_its_named_pull_merged(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO,
                             labels=["loom:ticket", "loom:failed", invariants.LABEL])
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertEqual(filed["state_reason"], "not_planned")

    def test_a_person_claim_keeps_a_rewritten_ticket_open(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO,
                             labels=["loom:ticket", "loom:failed", "claim:operator",
                                     invariants.LABEL])
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "open", self.said)

    def test_a_rewritten_ticket_closes_its_open_lane_pull_with_a_comment(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO,
                             labels=["loom:ticket", "loom:failed", invariants.LABEL])
        filed["body"] += "\nFix pull request #777\n"
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.gh.pull_state[(REPO, 777)] = {"state": "open"}
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(self.gh.pull_state[(REPO, 777)]["state"], "closed")
        self.assertIn("closing this lane pull request",
                      self.gh.comments[(REPO, 777)][0]["body"])

    def test_an_old_issue_whose_finding_is_still_live_folds_into_the_tracking_issue(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO)
        self.lane_ticket(602)
        self.lane_pull(660, 602, T0 - 25 * 3600)
        self.bot_threads(2)
        self.run_at(T0)
        (rolled,) = [i for i in self.breaches() if invariants.ROLL_MARKER in i["body"]]
        self.assertIn("#660: 2 review threads, no fix round", rolled["body"])
        self.assertEqual(filed["state"], "closed", self.said)
        (note,) = self.notes(filed)
        self.assertIn("#%d lists this kind" % rolled["number"], note)

    def test_an_issue_whose_finding_is_still_live_stays_open(self):
        """A live subject is never closed as settled: its line stays on the
        open tracking issue, and no settle note is written anywhere."""
        self.lane_ticket(602)
        self.lane_pull(660, 602, T0 - 25 * 3600)
        self.bot_threads(2)
        self.run_at(T0)
        self.run_at(T0 + invariants.CHECK_EVERY)
        (rolled,) = self.breaches()
        self.assertEqual(rolled["state"], "open")
        self.assertIn("#660", rolled["body"])
        self.assertEqual(self.notes(rolled), [])

    def test_a_gone_breach_whose_pull_request_is_still_open_waits(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO)
        self.lane_ticket(602)
        # Open, but not stalled now: the breach is gone, the pull request is not.
        self.lane_pull(660, 602, T0 - 3600)
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "open", self.said)
        self.assertNotIn(("GET", "/repos/%s/pulls/660" % REPO), self.gh.calls)

    def test_an_epic_back_at_its_cap_drops_its_line_and_the_empty_list_closes(self):
        """Since loom#2099 the epic is a line of its repo's tracking issue:
        back at the cap, the line goes, and the empty list closes once it
        has been clear for CLEAR_AFTER."""
        self.gh.subs[(REPO, GOAL)] = [epic(40)]
        self.gh.subs[(REPO, 40)] = [ticket(n) for n in range(50, 66)]
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("Epic #40 of goal home #30: 16 open tickets (cap 15)", filed["body"])
        self.gh.subs[(REPO, 40)] = self.gh.subs[(REPO, 40)][:15]
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertIn(invariants.ROLL_NONE, filed["body"])
        self.assertEqual(filed["state"], "open")
        self.run_at(T0 + invariants.CHECK_EVERY + invariants.CLEAR_AFTER)
        self.assertEqual(filed["state"], "closed", self.said)
        (note,) = self.notes(filed)
        self.assertIn(invariants.CLEARED_TEXT, note)

    def test_an_epic_back_at_its_cap_closes_its_issue(self):
        filed = self.legacy("epic-over-cap", "%s#40" % REPO)
        self.gh.subs[(REPO, GOAL)] = [epic(40)]
        self.gh.subs[(REPO, 40)] = [ticket(n) for n in range(50, 65)]
        self.gh.tickets[REPO] = self.gh.subs[(REPO, 40)]
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        (note,) = self.notes(filed)
        self.assertIn("epic #40 holds 15 open tickets, within the cap of 15", note)

    def test_a_closed_epic_holding_many_tickets_files_nothing(self):
        self.gh.subs[(REPO, GOAL)] = [epic(40, state="closed")]
        self.gh.subs[(REPO, 40)] = [ticket(n, state="closed") for n in range(50, 66)]
        self.run_at(T0)
        self.assertEqual(self.breaches(), [], self.said)

    def test_an_open_epic_over_the_cap_that_closes_settles_its_issue(self):
        filed = self.legacy("epic-over-cap", "%s#40" % REPO)
        self.gh.subs[(REPO, GOAL)] = [epic(40, state="closed")]
        self.gh.subs[(REPO, 40)] = [ticket(n, state="closed") for n in range(50, 66)]
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertIn("epic #40 is closed", "".join(self.notes(filed)))

    def test_a_merged_pr_without_subject_map_entry_settles_its_issue(self):
        """loom#2257: a lane-pr-stalled issue whose PR merged while the
        station was down (no subject map entry) still settles on the next
        pass by reading the PR state from the REST API."""
        filed = self.unmapped()
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertEqual(filed["state_reason"], "not_planned")
        self.assertIn("pull request #660 merged at %s" % stamp(T0 + 100), "".join(self.notes(filed)))
        self.assertIn(invariants.CLEARED_TEXT, "".join(self.notes(filed)))

    def test_an_open_pr_without_subject_map_entry_stays_open(self):
        """loom#2257: a lane-pr-stalled issue whose PR is still open but
        has no subject map entry (breach not detected this pass) stays open."""
        filed = self.unmapped()
        self.gh.pulls[REPO] = []
        self.gh.pull_state[(REPO, 660)] = {"state": "open", "merged_at": None}
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "open")
        self.assertEqual(self.notes(filed), [])
        self.assertIn(("GET", "/repos/%s/pulls/660" % REPO), self.gh.calls)

    def test_a_closed_unmerged_pr_without_subject_map_entry_settles_its_issue(self):
        """loom#2257: a lane-pr-stalled issue whose PR was closed unmerged
        while the station was down (no subject map entry) still settles."""
        filed = self.unmapped()
        self.leave_open_set(merged_at=None, closed_at=stamp(T0 + 100))
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertIn("pull request #660 was closed unmerged at %s" % stamp(T0 + 100),
                      "".join(self.notes(filed)))


class SettleBeforeFilingTest(StationBase):
    """loom#2451: four epic-over-cap issues named closed epics of another
    public repo and stayed open for days. The station read those epics
    closed, so its settled callback had the answer, but each pass that could
    write spent its WRITES_MAX writes on other invariants first and returned
    before the settle step ran. The callback here is the station's own, over
    the goal shape the station builds for the other repo."""

    HOME = 64

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": AUTHOR})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gh.private = set()
        self.gh.issues[GOAL] = {"number": GOAL, "id": 9000 + GOAL, "state": "open",
                                "title": "Goal", "labels": [{"name": "loom:goal"}], "body": ""}
        self.station = station.Station(self.gh, self.settings, now=T0)
        self.station._invariant_repo = REPO

    def far_epics(self, state, numbers=(35,), tickets="closed"):
        """Epics of the other repo, under its goal home, each holding 22
        tickets in state `tickets`; the facts carry the shape the station
        builds."""
        self.gh.subs[(OTHER, self.HOME)] = [
            dict(epic(n, state=state), body="Part of #%d" % self.HOME) for n in numbers]
        for n in numbers:
            self.gh.subs[(OTHER, n)] = [ticket(100 + i, state=tickets) for i in range(22)]
        self.gh.tickets[OTHER] = []
        facts = Facts(T0)
        facts.shapes = [self.station._goal_shape(OTHER, {
            "number": self.HOME, "title": "Goal: other", "body": "",
            "labels": [{"name": "loom:goal"}]})]
        return facts

    def report(self, number, far):
        """A per-violation issue as the station filed it, naming the epic
        only in its text: no subject in the marker, no station map entry."""
        key = invariants.Breach("epic-over-cap", "%s#%d" % (OTHER, far), "t", (), T0).key
        self.gh.issues[number] = {
            "number": number, "id": 9000 + number, "state": "open", "closed_at": None,
            "title": "Epic issue %d of %s holds 26 tickets (cap 15)" % (far, OTHER),
            "body": "%s\nEvidence:\n- Epic issue %d of %s of goal home issue %d of %s holds "
                    "26 tickets\n\nPart of #%d" % (invariants.MARKER % key, far, OTHER,
                                                   self.HOME, OTHER, GOAL),
            "labels": [{"name": n} for n in ("loom:invariant", "awaiting-live-check")]}
        return self.gh.issues[number]

    def others(self, tag):
        """Enough unrelated breaches to spend every write of a pass."""
        return [invariants.Breach("goal-full", "x/%s#%d" % (tag, n), "Goal %s %d is full" % (
            tag, n), ("line",), T0) for n in range(invariants.WRITES_MAX)]

    def run_filer(self, facts, breaches, now=T0):
        invariants.Filer(self.gh, REPO, GOAL, {}, now, self.said.append,
                         settled=lambda inv, subject: self.station._invariant_settled(
                             facts, inv, subject)).run(breaches)

    def test_a_closed_epic_of_another_repo_settles_its_report_while_filing_spends_the_writes(self):
        facts = self.far_epics("closed")
        filed = self.report(90, 35)
        self.run_filer(facts, self.others("a"))
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertEqual(filed["state_reason"], "not_planned")
        self.assertIn("epic issue 35 of %s is closed" % OTHER, "".join(c["body"] for c in self.gh.comments[(REPO, filed["number"])]))
        self.assertTrue(any("closed settled" in line for line in self.said), self.said)

    def test_the_reports_drain_while_every_pass_files_something_else(self):
        far = (35, 88, 141, 46)
        facts = self.far_epics("closed", far)
        reports = [self.report(90 + i, n) for i, n in enumerate(far)]
        # FOLD_MAX closes a pass: two passes settle all four.
        for n in range(2):
            self.run_filer(facts, self.others("p%d" % n), T0 + n * invariants.CHECK_EVERY)
        self.assertEqual([r["state"] for r in reports], ["closed"] * len(far), self.said)

    def test_an_open_epic_of_another_repo_keeps_its_report_open(self):
        # Only open tickets count toward the cap, so the epic stays over it
        # with 22 open ones.
        facts = self.far_epics("open", tickets="open")
        filed = self.report(90, 35)
        self.run_filer(facts, self.others("a"))
        self.assertEqual(filed["state"], "open")
        self.assertFalse(any("closed settled" in line for line in self.said), self.said)

    def test_the_oldest_settled_report_closes_before_newer_ones(self):
        """The live shape after the fix above deployed: GitHub lists the
        newest issue first, and newer settled reports outnumbered FOLD_MAX,
        so each writable pass closed two of them and the oldest reports,
        about epics closed for days, never came up."""
        newer = (200, 201, 202)
        facts = self.far_epics("closed", (35,) + newer)
        # Inserted newest first: the fake lists in insertion order.
        later = [self.report(97 - i, n) for i, n in enumerate(newer)]
        old = self.report(90, 35)
        listed = [i["number"] for i in self.gh.paginate(
            "/repos/%s/issues?labels=loom:invariant&state=all" % REPO) if i["number"] != GOAL]
        self.assertEqual(listed, [97, 96, 95, 90])
        self.run_filer(facts, self.others("a"))
        self.assertEqual(old["state"], "closed", self.said)
        self.assertIn("epic issue 35 of %s is closed" % OTHER,
                      "".join(c["body"] for c in self.gh.comments[(REPO, 90)]))
        # FOLD_MAX closes a pass: the oldest newer one goes with it.
        self.assertEqual([r["state"] for r in later], ["open", "open", "closed"])


class FilerTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGH()
        self.said = []
        self.state = {}
        # The Filer reads only trusted comments (loom#1956); the fake writes
        # every comment as AUTHOR.
        patcher = mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": AUTHOR})
        patcher.start()
        self.addCleanup(patcher.stop)

    def file(self, breach, now=T0, write=True):
        invariants.Filer(self.gh, REPO, GOAL, self.state, now, self.said.append, write).run([breach])

    def breach(self, at=T0, evidence=("one line",)):
        return invariants.Breach("goal-full", "x/y#1", "Goal home #1 has 2 tickets not linked to it",
                                 tuple(evidence), at)

    def test_a_breach_files_under_the_goals_repairs_epic(self):
        self.gh.issues[GOAL] = {"number": GOAL, "id": 9000 + GOAL, "state": "open",
                                "title": "Goal", "labels": [{"name": "loom:goal"}], "body": ""}
        self.file(self.breach())
        epics = [i for i in self.gh.issues.values() if i.get("title") == brain.REPAIRS_TITLE]
        self.assertEqual(len(epics), 1)
        epic = epics[0]["number"]
        (filed,) = [i for i in self.gh.issues.values() if "loom:invariant" in i.get("labels", [])]
        self.assertTrue(filed["body"].endswith("Part of #%d" % epic))
        self.assertEqual([c["number"] for c in self.gh.subs[(REPO, epic)]], [filed["number"]])
        self.assertIn(epic, [c["number"] for c in self.gh.subs[(REPO, GOAL)]])
        # The next pass finds the same epic: none is opened twice.
        self.file(invariants.Breach("goal-full", "x/y#2", "Another", ("line",), T0))
        self.assertEqual(len([i for i in self.gh.issues.values()
                              if i.get("title") == brain.REPAIRS_TITLE]), 1)

    def test_a_refused_sub_issue_link_rolls_over_to_a_batch_epic_and_is_logged(self):
        """loom#2023: GitHub answered 422 for the repairs epic at its
        sub-issue limit, and the issue kept only a Part of line naming it."""
        self.gh.issues[GOAL] = {"number": GOAL, "id": 9000 + GOAL, "state": "open",
                                "title": "Goal", "labels": [{"name": "loom:goal"}], "body": ""}
        repairs = dict(epic(50), title=brain.REPAIRS_TITLE)
        batch = dict(epic(60), title="Epic: factory repairs the brain finds by hand, batch 2")
        self.gh.subs[(REPO, GOAL)] = [repairs, batch]
        self.gh.subs[(REPO, 50)] = [ticket(n, state="closed") for n in range(200, 299)]
        self.gh.subs[(REPO, 60)] = [ticket(7)]
        self.gh.refuse_subs.add(50)
        self.file(self.breach())
        (filed,) = [i for i in self.gh.issues.values() if "loom:invariant" in i.get("labels", [])]
        self.assertTrue(filed["body"].rstrip().endswith("Part of #60"), filed["body"])
        self.assertNotIn("Part of #50", filed["body"])
        self.assertIn(filed["number"], [c["number"] for c in self.gh.subs[(REPO, 60)]])
        self.assertTrue(any("HTTP 422" in line and "#50" in line for line in self.said),
                        self.said)
        # The next filing this pass goes straight to the batch.
        self.file(invariants.Breach("goal-full", "x/y#2", "Another", ("line",), T0))
        later = [i for i in self.gh.issues.values() if i.get("title") == "Another"][0]
        self.assertTrue(later["body"].rstrip().endswith("Part of #60"), later["body"])

    def rolling(self, title, evidence, at=T0):
        return invariants.Breach("ticket-outside-epic", invariants.OUTSIDE_EPIC_SUBJECT,
                                 title, tuple(evidence), at, rolling=True)

    def test_a_rolling_breach_updates_its_one_issue_in_place(self):
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",)))
        (number,) = self.gh.issues
        self.assertIn("Last seen by the station: %s" % invariants.utc(T0),
                      self.gh.issues[number]["body"])
        # Unchanged a pass later: nothing is written, not even the last-seen line.
        writes = len(self.gh.writes)
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",), at=T0 + 300), now=T0 + 300)
        self.assertEqual(len(self.gh.writes), writes)
        # A new ticket outside an epic: the same issue is rewritten, none is filed.
        self.file(self.rolling("2 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 2 open, #7, #8",), at=T0 + 600), now=T0 + 600)
        self.assertEqual(list(self.gh.issues), [number])
        issue = self.gh.issues[number]
        self.assertEqual(issue["title"], "2 open tickets sit under no epic across 1 goal homes")
        self.assertIn("Goal home #30: 2 open, #7, #8", issue["body"])
        self.assertNotIn("1 open, #7\n", issue["body"])
        self.assertIn("Last seen by the station: %s" % invariants.utc(T0 + 600), issue["body"])
        self.assertRegex(issue["body"], invariants.MARKER_RE)
        self.assertTrue(issue["body"].rstrip().endswith("Part of #%d" % GOAL))

    def test_a_closed_rolling_issue_reopens_with_the_current_list(self):
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",)))
        (number,) = self.gh.issues
        self.gh.issues[number].update(state="closed", closed_at=stamp(T0 + 60))
        self.file(self.rolling("3 open tickets sit under no epic across 2 goal homes",
                               ("Goal home #30: 2 open, #7, #8",), at=T0 + 30), now=T0 + 30)
        self.assertEqual(self.gh.issues[number]["state"], "closed")
        self.file(self.rolling("3 open tickets sit under no epic across 2 goal homes",
                               ("Goal home #30: 2 open, #7, #8",), at=T0 + 120), now=T0 + 120)
        issue = self.gh.issues[number]
        self.assertEqual(issue["state"], "open")
        self.assertIn("2 open, #7, #8", issue["body"])
        self.assertEqual(list(self.gh.issues), [number])

    def test_an_old_per_goal_issue_is_folded_into_the_rolling_one(self):
        old = invariants.Breach("ticket-outside-epic", "%s#30" % REPO,
                                "Goal home #30 has 1 open tickets under no epic", ("x",), T0)
        self.file(old)
        (old_number,) = self.gh.issues
        self.gh.issues[old_number].update(labels=[{"name": x} for x in invariants.LABELS])
        # Another invariant's quiet issue is left to the usual clear rule.
        other = invariants.Breach("lane-no-success", "zen", "Lane zen: 5 runs and none done",
                                  ("x",), T0)
        self.file(other)
        other_number = max(self.gh.issues)
        self.gh.issues[other_number].update(labels=[{"name": x} for x in invariants.LABELS])
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",), at=T0 + 300), now=T0 + 300)
        rolling = self.state[self.rolling("t", ()).key]
        self.assertEqual(self.gh.issues[old_number]["state"], "closed")
        (note,) = self.gh.comments[(REPO, old_number)]
        self.assertIn("#%d" % rolling, note["body"])
        self.assertNotIn("cleared", note["body"])
        self.assertEqual(self.gh.issues[rolling]["state"], "open")
        self.assertEqual(self.gh.issues[other_number]["state"], "open")

    def test_an_old_per_goal_issue_waits_while_the_rolling_issue_stays_closed(self):
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",)))
        (rolling,) = self.gh.issues
        self.gh.issues[rolling].update(state="closed", closed_at=stamp(T0 + 600))
        old = invariants.Breach("ticket-outside-epic", "%s#30" % REPO,
                                "Goal home #30 has 1 open tickets under no epic", ("x",), T0)
        self.file(old)
        old_number = max(self.gh.issues)
        self.gh.issues[old_number].update(labels=[{"name": x} for x in invariants.LABELS])
        # Evidence older than the close: nothing reopens, so nothing folds.
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",), at=T0 + 300), now=T0 + 300)
        self.assertEqual(self.gh.issues[rolling]["state"], "closed")
        self.assertEqual(self.gh.issues[old_number]["state"], "open")

    def test_a_long_breach_title_is_clipped_to_72_and_kept_whole_in_the_body(self):
        long = ("Repeated rewrite skip for one hour: the agent answered with no brief "
                "and no reason on every issue it was given")
        self.file(invariants.Breach("repeated-failure", "k|r", long, ("line",), T0))
        (filed,) = self.gh.issues.values()
        self.assertLessEqual(len(filed["title"]), 72)
        self.assertTrue(filed["title"].startswith("Repeated rewrite skip for one hour:"))
        self.assertIn(long, filed["body"])

    def test_a_closed_issue_reopens_only_for_evidence_newer_than_the_close(self):
        self.file(self.breach())
        (number,) = self.gh.issues
        self.gh.issues[number].update(state="closed", closed_at=stamp(T0 + 60))
        self.file(self.breach(at=T0))
        self.assertEqual(self.gh.issues[number]["state"], "closed")
        self.file(self.breach(at=T0 + 120))
        self.assertEqual(self.gh.issues[number]["state"], "open")
        self.assertEqual(len(self.gh.issues), 1)
        self.assertTrue(any(w[1].endswith("/%d/comments" % number) for w in self.gh.writes))

    def test_a_closed_ticket_is_never_reopened_patched_or_commented_on(self):
        # loom#1223: an invariant issue rewritten into a ticket was reopened by
        # the filer and closed by the ticket path 18 times in one day.
        self.file(self.breach())
        (number,) = self.gh.issues
        self.gh.issues[number].update(
            state="closed", closed_at=stamp(T0 + 60), state_reason="completed",
            labels=[{"name": x} for x in ("loom:ticket", "loom:invariant", "loom:rewritten")],
            body=self.gh.issues[number]["body"] + "\nA ticket brief now.")
        before = dict(self.gh.issues[number])
        self.gh.writes.clear()
        self.file(self.breach(at=T0 + 120), now=T0 + 120)
        self.assertFalse([w for w in self.gh.writes if "/issues/%d" % number in w[1]
                          and w[0] in ("PATCH", "POST")], self.gh.writes)
        self.assertEqual(self.gh.issues[number], before)
        self.assertNotIn((REPO, number), self.gh.comments)
        # The breach stands, so one separate invariant issue refs the ticket.
        (other,) = [n for n in self.gh.issues if n != number]
        self.assertIn("Refs #%d" % number, self.gh.issues[other]["body"])
        self.assertRegex(self.gh.issues[other]["body"], invariants.MARKER_RE)
        self.assertEqual(self.state[self.breach().key], other)
        # Later passes use that issue, not the ticket and not a third one.
        self.file(self.breach(at=T0 + 240), now=T0 + 240)
        self.assertEqual(sorted(self.gh.issues), sorted([number, other]))

    def test_an_open_ticket_is_not_rewritten_back_to_the_invariant_text(self):
        self.file(self.rolling("1 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 1 open, #7",)))
        (number,) = self.gh.issues
        self.gh.issues[number].update(
            labels=[{"name": x} for x in ("loom:ticket", "loom:invariant")],
            title="Ship the intake epic", body=self.gh.issues[number]["body"] + "\nbrief")
        self.gh.writes.clear()
        self.file(self.rolling("2 open tickets sit under no epic across 1 goal homes",
                               ("Goal home #30: 2 open, #7, #8",), at=T0 + 600), now=T0 + 600)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.issues[number]["title"], "Ship the intake epic")

    def test_a_plain_invariant_issue_beside_a_ticket_is_the_breachs_issue(self):
        self.file(self.breach())
        (ticket,) = self.gh.issues
        self.gh.issues[ticket].update(state="closed", closed_at=stamp(T0 + 60),
                                      labels=[{"name": "loom:ticket"}, {"name": "loom:invariant"}])
        self.file(self.breach(at=T0 + 120), now=T0 + 120)
        (plain,) = [n for n in self.gh.issues if n != ticket]
        self.state.clear()
        self.gh.issues[plain].update(labels=[{"name": x} for x in invariants.LABELS])
        self.file(self.breach(at=T0 + 180), now=T0 + 180)
        self.assertEqual(sorted(self.gh.issues), sorted([ticket, plain]))
        self.assertEqual(self.state[self.breach().key], plain)

    def test_a_breach_that_keeps_standing_reopens_its_issue_once_over_ten_passes(self):
        self.file(self.breach())
        (number,) = self.gh.issues
        self.gh.issues[number].update(labels=[{"name": x} for x in invariants.LABELS])
        self.gh.writes.clear()
        for i in range(1, 11):
            at = T0 + 100 * i
            # Whatever closes it (the ticket path, a person) closes it again.
            if self.gh.issues[number]["state"] == "open" and i > 1:
                self.gh.issues[number].update(state="closed", closed_at=stamp(at - 50))
            elif i == 1:
                self.gh.issues[number].update(state="closed", closed_at=stamp(at - 50))
            self.file(self.breach(at=at), now=at)
        reopens = [w for w in self.gh.writes if w[2] == {"state": "open"}]
        self.assertEqual(len(reopens), 1)
        notes = self.gh.comments[(REPO, number)]
        self.assertEqual(len(notes), 1)
        self.assertLessEqual(len([w for w in self.gh.writes if w[1].endswith("/comments")]), 1)
        self.assertTrue(any("not reopened" in line for line in self.said))

    def test_a_breach_that_clears_and_returns_edits_the_one_broken_again_note(self):
        self.file(self.breach(at=T0 - 25 * 3600), now=T0 - 25 * 3600)
        (number,) = self.gh.issues
        self.gh.issues[number].update(state="closed", closed_at=stamp(T0 - 6 * 3600),
                                      labels=[{"name": x} for x in invariants.LABELS])
        self.file(self.breach(at=T0 - 5 * 3600), now=T0 - 5 * 3600)
        self.assertEqual(self.gh.issues[number]["state"], "open")
        self.gh.comments[(REPO, number)].append(
            {"id": 900, "body": "The invariant cleared by x; its last breach was observed earlier.",
             "created_at": stamp(T0 - 3 * 3600), "user": {"login": AUTHOR}})
        self.gh.issues[number].update(state="closed", closed_at=stamp(T0 - 3 * 3600))
        self.file(self.breach(at=T0), now=T0)
        self.assertEqual(self.gh.issues[number]["state"], "open")
        notes = [c for c in self.gh.comments[(REPO, number)] if invariants.BROKEN_MARKER in c["body"]]
        self.assertEqual(len(notes), 1)
        self.assertIn("Reopened 2 times; last at %s" % invariants.utc(T0), notes[0]["body"])

    def test_lost_state_finds_the_issue_by_its_marker(self):
        self.file(self.breach())
        self.state.clear()
        self.file(self.breach())
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(list(self.state.values()), list(self.gh.issues))

    def test_the_marker_carries_a_hash_not_the_subject(self):
        self.file(self.breach())
        body = next(iter(self.gh.issues.values()))["body"]
        self.assertNotIn("x/y#1", body)
        self.assertRegex(body, invariants.MARKER_RE)

    def test_a_line_failing_the_written_text_check_is_withheld(self):
        self.file(self.breach(evidence=("this fixes #12", "fine")))
        body = next(iter(self.gh.issues.values()))["body"]
        self.assertIn(invariants.WITHHELD, body)
        self.assertNotIn("fixes #12", body)

    def test_at_most_a_few_writes_a_pass(self):
        many = [invariants.Breach("lane-held", "lane-%d" % i, "Lane %d held" % i, (), T0)
                for i in range(invariants.WRITES_MAX + 3)]
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0, self.said.append).run(many)
        self.assertEqual(len(self.gh.issues), invariants.WRITES_MAX)

    def test_quiet_triage_issue_is_explained_and_closed_but_recurring_stays_open(self):
        breach = self.breach(at=T0 - 25 * 3600)
        self.file(breach, now=T0 - 25 * 3600)
        number = next(iter(self.gh.issues))
        issue = self.gh.issues[number]
        issue.update(created_at=stamp(T0 - 25 * 3600), labels=[{"name": x} for x in invariants.LABELS])
        self.gh.comments[(REPO, number)] = [
            {"body": "Broken again after this was closed: evidence", "created_at": stamp(T0 - 2 * 86400),
             "user": {"login": AUTHOR}},
            {"body": "Broken again after this was closed: evidence", "created_at": stamp(T0 - 86400),
             "user": {"login": AUTHOR}},
        ]
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0, self.said.append).run([])
        self.assertEqual(issue["state"], "open")
        self.assertIn("loom:recurring", [label["name"] if isinstance(label, dict) else label
                                          for label in issue["labels"]])
        self.assertEqual(sum("cleared" in c.get("body", "") for c in self.gh.comments[(REPO, number)]), 0)

    def test_a_quiet_issue_closed_and_broken_again_says_why_it_closes_the_second_time(self):
        # loom#651 closed a second time with no word: the first close's note
        # counted as the explanation (2026-10-20).
        self.file(self.breach(at=T0 - 25 * 3600), now=T0 - 25 * 3600)
        number = next(iter(self.gh.issues))
        issue = self.gh.issues[number]
        issue.update(created_at=stamp(T0 - 3 * 86400), labels=[{"name": x} for x in invariants.LABELS])
        self.gh.comments[(REPO, number)] = [
            {"body": "The invariant cleared by then; its last breach was observed earlier.",
             "created_at": stamp(T0 - 2 * 86400)},
            {"body": "Broken again after this was closed: evidence", "created_at": stamp(T0 - 25 * 3600)},
        ]
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0, self.said.append).run([])
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(sum("cleared" in c.get("body", "") for c in self.gh.comments[(REPO, number)]), 2)

    def test_quiet_triage_issue_closes_once(self):
        self.file(self.breach(at=T0 - 25 * 3600), now=T0 - 25 * 3600)
        number = next(iter(self.gh.issues))
        issue = self.gh.issues[number]
        issue.update(created_at=stamp(T0 - 25 * 3600), labels=[{"name": x} for x in invariants.LABELS])
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0, self.said.append).run([])
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(issue.get("state_reason"), "not_planned")
        self.assertEqual(sum("cleared" in c.get("body", "") for c in self.gh.comments[(REPO, number)]), 1)
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0 + invariants.CHECK_EVERY,
                         self.said.append).run([])
        self.assertEqual(sum("cleared" in c.get("body", "") for c in self.gh.comments[(REPO, number)]), 1)

    def test_a_closed_issue_in_the_listing_is_never_read_again(self):
        # 131 of 146 invariant issues were closed, and each was read every pass.
        self.file(self.breach(at=T0 - 25 * 3600), now=T0 - 25 * 3600)
        number = next(iter(self.gh.issues))
        self.gh.issues[number].update(state="closed")
        self.gh.calls.clear()
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0 + invariants.CHECK_EVERY,
                         self.said.append).run([])
        self.assertNotIn(("GET", "/repos/%s/issues/%d" % (REPO, number)), self.gh.calls)

    def test_a_rewritten_issue_closes_after_the_clear_wait_like_a_triage_one(self):
        self.file(self.breach(at=T0 - 7 * 3600), now=T0 - 7 * 3600)
        number = next(iter(self.gh.issues))
        issue = self.gh.issues[number]
        issue.update(created_at=stamp(T0 - 7 * 3600),
                     labels=[{"name": invariants.LABEL}, {"name": "loom:rewritten"}])
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0 - 2 * 3600,
                         self.said.append).run([])
        self.assertEqual(issue["state"], "open")
        invariants.Filer(self.gh, REPO, GOAL, self.state, T0, self.said.append).run([])
        self.assertEqual(issue["state"], "closed")
        self.assertEqual(issue.get("state_reason"), "not_planned")
        self.assertEqual(sum("cleared" in c.get("body", "") for c in self.gh.comments[(REPO, number)]), 1)


class InvariantTest(unittest.TestCase):
    goal = Ref("%s#%d" % (REPO, GOAL), "#%d" % GOAL)

    def j(self, at, holder="muse", steps=("status failed",)):
        return Journal(at, self.goal, holder, stamp(at), steps)

    def test_repeated_failure_opens_after_an_hour_and_success_suppresses_it(self):
        events = [Event(T0 - 3600 + i * 60, "rewrite_skipped", "no command")
                  for i in range(61)]
        (breach,) = invariants.repeated_failure(Facts(T0, events=events))
        self.assertEqual(breach.invariant, "repeated-failure")
        events.append(Event(T0 - 30, "rewrite_succeeded", "no command"))
        self.assertEqual(invariants.repeated_failure(Facts(T0, events=events)), [])

    def test_repeated_failure_success_is_per_kind_not_per_reason(self):
        events = [Event(T0 - 3600 + i * 60, kind, "no command")
                  for i in range(61) for kind in ("rewrite_skipped", "rewrite_failed")]
        events.append(Event(T0 - 1800, "rewrite_succeeded", "rewrote the body"))
        self.assertEqual(invariants.repeated_failure(Facts(T0, events=events)), [])

    def test_repeated_failure_that_stopped_an_hour_ago_is_not_a_breach(self):
        events = [Event(T0 - 7000 + i * 290, "model_wait", "no lane") for i in range(12)]
        self.assertEqual(invariants.repeated_failure(Facts(T0, events=events)), [])

    def test_repeated_failure_needs_full_hour(self):
        events = [Event(T0 - 3599, "rewrite_skipped", "no command"),
                  Event(T0, "rewrite_skipped", "no command")]
        self.assertEqual(invariants.repeated_failure(Facts(T0, events=events)), [])

    def test_one_failed_tick_between_good_ones_is_not_a_breach(self):
        f = Facts(T0, journals=[self.j(T0 - 3000), self.j(T0 - 1800, steps=()), self.j(T0 - 600)])
        self.assertEqual(invariants.brain_failing(f), [])

    def test_one_tick_journaling_on_two_goals_counts_once(self):
        other = Ref("%s#31" % REPO, "#31")
        f = Facts(T0, journals=[self.j(T0 - 600), Journal(T0 - 590, other, "muse", stamp(T0 - 600),
                                                           ("merge degraded",))])
        self.assertEqual(invariants.brain_failing(f), [])

    def test_handed_off_verify_steps_do_not_make_brain_failing(self):
        step = "verify degraded: only 1 of 26 verify-due items attempted"
        journals = [self.j(T0 - 3600, steps=(step,)), self.j(T0 - 600, steps=(step,))]
        facts = Facts(T0, journals=journals, verify_handoff_coverage=True)
        self.assertEqual(invariants.brain_failing(facts), [])

    def test_unhanded_verify_items_keep_brain_failing_visible(self):
        step = "verify degraded: only 1 of 26 verify-due items attempted"
        journals = [self.j(T0 - 3600, steps=(step,)), self.j(T0 - 600, steps=(step,))]
        facts = Facts(T0, journals=journals, verify_handoff_coverage=False)
        self.assertEqual([breach.invariant for breach in invariants.brain_failing(facts)],
                         ["brain-failing"])

    def test_handoff_coverage_does_not_hide_other_failed_steps(self):
        verify = "verify degraded: only 1 of 26 verify-due items attempted"
        status = "status failed: GitHub answered 502"
        journals = [self.j(T0 - 3600, steps=(verify, status)),
                    self.j(T0 - 600, steps=(verify, status))]
        facts = Facts(T0, journals=journals, verify_handoff_coverage=True)
        [breach] = invariants.brain_failing(facts)
        self.assertEqual(breach.evidence, ("Tick %s on %s: %s" % (
            stamp(T0 - 3600), "#%d" % GOAL, status),
            "Tick %s on %s: %s" % (stamp(T0 - 600), "#%d" % GOAL, status)))

    def test_failed_steps_reads_the_step_lines_only(self):
        body = journal(T0) + "\n- Waiting: #12 failed on lane codex\n- Brief step: degraded, cap reached"
        self.assertEqual(invariants.failed_steps(body),
                         ("status failed: (GitHub answered 502)", "brief degraded: cap reached"))

    def test_the_brain_is_silent_after_ninety_minutes_and_not_before_one_was_seen(self):
        self.assertEqual(invariants.brain_silent(Facts(T0, journals=[])), [])
        self.assertEqual(invariants.brain_silent(Facts(T0, journals=[self.j(T0 - 80 * 60)])), [])
        (b,) = invariants.brain_silent(Facts(T0, journals=[], brain_seen=T0 - 100 * 60))
        self.assertIn("100 minutes", b.title)

    def test_two_reports_within_ninety_minutes_on_one_goal(self):
        other = Ref("%s#31" % REPO, "#31")
        posts = [Posted(self.goal, "report", T0 - 9000, ""), Posted(other, "report", T0 - 8800, ""),
                 Posted(self.goal, "report", T0 - 3600, "")]
        self.assertEqual(invariants.marker_cadence(Facts(T0, posts=posts)), [])
        posts.append(Posted(self.goal, "report", T0 - 600, ""))
        (b,) = invariants.marker_cadence(Facts(T0, posts=posts))
        self.assertEqual((b.invariant, b.subject), ("report-cadence", self.goal.key))

    def test_a_done_run_or_too_few_runs_is_not_a_breach(self):
        runs = [Run("zen", False, T0 - i * 60, "x") for i in range(4)]
        self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
        runs.append(Run("zen", True, T0, ""))
        runs.append(Run("zen", False, T0, "x"))
        self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])

    def test_runs_that_ended_at_a_limit_an_expired_key_or_a_factory_incident_are_no_breach(self):
        # Every run agy made for a day ended at its plan's quota; the lane was
        # out of quota, which lane_held reports, not broken (loom#651, 2026-10-20).
        for reason in ("[limit] limit: all models limited: gemini until tomorrow",
                       "[auth] API key expired", "[factory] setup failed: base check exited 1"):
            with self.subTest(reason=reason):
                runs = [Run("agy", False, T0 - i * 600, reason) for i in range(34)]
                self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
        runs = [Run("agy", False, T0 - i * 600, "[limit] provider limit") for i in range(30)]
        runs += [Run("agy", False, T0 - i * 600 - 300, "[work] agent made no commit") for i in range(5)]
        (b,) = invariants.lane_no_success(Facts(T0, runs=runs))
        self.assertEqual(b.title, "Lane agy: 5 runs in 24 hours and none done")

    def test_briefs_parked_unrun_are_no_breach(self):
        # A fix brief whose pull request merged or closed, or whose branch
        # moved, is parked before the agent runs: the lane did nothing, so
        # nothing about the lane is shown (loom#736, 2026-10-20).
        for reason in ("[work] pull request #1228 is no longer open on loom/736-x (MERGED loom/736-x)",
                       "[work] pull request #9 is no longer open on loom/9-y (CLOSED loom/9-y)",
                       "[work] branch moved: loom/5-z is at 0123456789ab on the remote, not ba9876543210"):
            with self.subTest(reason=reason):
                runs = [Run("zen", False, T0 - i * 600, reason) for i in range(6)]
                self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
                runs.insert(0, Run("zen", True, T0 - 9 * 3600, ""))
                self.assertEqual(invariants.lane_failing_streak(Facts(T0, runs=runs)), [])

    def test_runner_base_stops_do_not_count_as_lane_runs(self):
        lane = "free-gemma"
        reasons = (
            "[transient] the base check of owner/app is red on this runner at "
            "f248aa1f5582; another lane takes it",
            "[transient] this runner image cannot run the base check of owner/app "
            "(a tool it needs is missing); another lane takes it",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                runs = [Run(lane, False, T0 - i * 60, reason) for i in range(6)]
                self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
                runs.extend(Run(lane, False, T0 - i * 60, "[transient] agent exited 1")
                            for i in range(6, 10))
                self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
                runs.append(Run(lane, True, T0 - 3600, ""))
                self.assertEqual(invariants.lane_failing_streak(Facts(T0, runs=runs)), [])

    def test_setup_parked_on_host_load_does_not_count_as_lane_runs(self):
        # spark-2 failed 6 runs in a day, each a check the loaded host timed
        # out before the agent ran (loom#672, 2026-11-30).
        for reason in (
                "[transient] setup failed: check timed out after 1800s (exit 124, host load; "
                "retry later); the agent did not run",
                "[transient] setup failed: no check slot free within 900s; the check did not run "
                "(host load, retry later); the agent did not run"):
            with self.subTest(reason=reason):
                runs = [Run("spark-2", False, T0 - i * 600, reason) for i in range(6)]
                self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])
                runs.insert(0, Run("spark-2", True, T0 - 9 * 3600, ""))
                self.assertEqual(invariants.lane_failing_streak(Facts(T0, runs=runs)), [])
        runs = [Run("spark-2", False, T0 - i * 600,
                    "[work] setup failed: dependency install exited 1; the agent did not run")
                for i in range(5)]
        (b,) = invariants.lane_no_success(Facts(T0, runs=runs))
        self.assertEqual(b.subject, "spark-2")

    def test_a_lane_failing_its_last_runs_after_an_earlier_success_is_a_breach(self):
        runs = [Run("zen", True, T0 - 9 * 3600, "")]
        runs += [Run("zen", False, T0 - i * 600, "[transient] agent exited 1") for i in range(5)]
        (b,) = invariants.lane_failing_streak(Facts(T0, runs=runs))
        self.assertEqual((b.invariant, b.subject), ("lane-failing-streak", invariants.LANES_SUBJECT))
        self.assertEqual(b.title, "1 lane failed its last 5 runs")
        self.assertTrue(any(line.startswith("zen: 5 runs in a row failed") for line in b.evidence))
        self.assertEqual(invariants.lane_no_success(Facts(T0, runs=runs)), [])

    def test_limits_expired_keys_a_recent_success_or_no_success_make_no_streak(self):
        early = Run("zen", True, T0 - 9 * 3600, "")
        fails = [Run("zen", False, T0 - i * 600, "[transient] agent exited 1") for i in range(4)]
        limited = [Run("zen", False, T0 - 5 * 600, "[limit] provider limit"),
                   Run("zen", False, T0 - 6 * 600, "[auth] API key expired"),
                   Run("zen", False, T0 - 7 * 600, "[factory] setup failed: base check exited 1")]
        self.assertEqual(invariants.lane_failing_streak(
            Facts(T0, runs=[early] + fails + limited)), [])
        recent = [Run("zen", True, T0 - 50, "")]
        self.assertEqual(invariants.lane_failing_streak(
            Facts(T0, runs=[early] + recent + fails + [fails[0]._replace(at=T0 - 3000)])), [])
        # Never a success all day: lane_no_success's breach, not this one.
        self.assertEqual(invariants.lane_failing_streak(
            Facts(T0, runs=fails + [fails[0]._replace(at=T0 - 3000)])), [])

    def test_a_lane_out_of_credit_on_a_no_topup_account_is_not_held(self):
        ticket = Ref("%s#5" % REPO, "#5")
        f = Facts(T0, held={"anthropic": T0 - 3 * 3600, "anthropic-2": T0 - 3 * 3600},
                  queued=[(ticket, ("anthropic", "anthropic-2"))], no_topup=("anthropic-2",))
        (b,) = invariants.lane_held(f)
        self.assertEqual([line.split(":")[0] for line in b.evidence[1:]], ["anthropic"])

    def test_a_lane_held_over_two_hours_while_its_tier_waits(self):
        ticket = Ref("%s#5" % REPO, "#5")
        f = Facts(T0, held={"agy": T0 - 3 * 3600, "zen": T0 - 600},
                  queued=[(ticket, ("agy", "zen"))])
        (b,) = invariants.lane_held(f)
        self.assertEqual([line.split(":")[0] for line in b.evidence[1:]], ["agy"])
        self.assertIn("#5", " ".join(b.evidence))

    def test_the_four_epic_shapes(self):
        t7, e40 = Ref("%s#7" % REPO, "#7"), Ref("%s#40" % REPO, "#40")
        ok = invariants.GoalShape(self.goal, 6, (invariants.EpicShape(e40, True, 15, (t7,)),), ())
        f = Facts(T0, shapes=[ok])
        for check in (invariants.ticket_outside_epic, invariants.epic_over_cap,
                      invariants.goal_epics_over_cap, invariants.closed_epic_open_tickets):
            self.assertEqual(check(f), [])
            self.assertEqual(check(Facts(T0)), [])  # not read: nothing found
        bad = invariants.GoalShape(self.goal, 1, (
            invariants.EpicShape(e40, True, 16,
                                 tuple(Ref("%s#%d" % (REPO, n), "#%d" % n)
                                       for n in range(100, 116))),
            invariants.EpicShape(Ref("%s#41" % REPO, "#41"), True, 1, ()),
            invariants.EpicShape(Ref("%s#42" % REPO, "#42"), False, 2, (t7,))), (t7,))
        f = Facts(T0, shapes=[bad])
        (outside,) = invariants.ticket_outside_epic(f)
        self.assertEqual(outside.subject, invariants.OUTSIDE_EPIC_SUBJECT)
        self.assertEqual([b.subject for b in invariants.epic_over_cap(f)], [e40.key])
        self.assertEqual([b.subject for b in invariants.goal_epics_over_cap(f)], [self.goal.key])
        self.assertEqual([b.subject for b in invariants.closed_epic_open_tickets(f)],
                         ["%s#42" % REPO])

    def test_tickets_outside_an_epic_in_many_goals_are_one_rolling_breach(self):
        """One rolling breach for every goal home, not one issue per goal:
        the sweep found 18 issues for this one cause (infra""" """#5613)."""
        other = Ref("%s#12" % OTHER, "Goal home issue 12 of a private repo")
        shapes = [invariants.GoalShape(self.goal, 6, (), (Ref("%s#7" % REPO, "#7"),)),
                  invariants.GoalShape(other, 6, (), tuple(
                      Ref("%s#%d" % (OTHER, n), "a private ticket %d" % n) for n in (1, 2)))]
        (b,) = invariants.ticket_outside_epic(Facts(T0, shapes=shapes))
        self.assertTrue(b.rolling)
        self.assertEqual(b.subject, invariants.OUTSIDE_EPIC_SUBJECT)
        self.assertIn("3 open tickets", b.title)
        self.assertIn("2 goal homes", b.title)
        self.assertTrue(any(self.goal.label in line and "#7" in line for line in b.evidence))
        self.assertTrue(any(other.label in line and "2 open" in line for line in b.evidence))
        # The same key whatever the goals: a new goal joins the one issue.
        (alone,) = invariants.ticket_outside_epic(Facts(T0, shapes=shapes[:1]))
        self.assertEqual(alone.key, b.key)

    def test_a_plan_check_that_passed_or_failed_recently_is_not_a_breach(self):
        pr = Ref("%s#7" % REPO, "pull request #7")
        checks = [Check(pr, "Chief", "success", T0 - 3600, ""), Check(pr, "Chief", "failure", T0 - 60, "")]
        self.assertEqual(invariants.plan_check_failed(Facts(T0, checks=checks)), [])

    def test_a_remote_lane_past_its_beat_max(self):
        limit = invariants.REMOTE_LANES["muse"]["beat_max"]
        self.assertEqual(invariants.remote_silent(Facts(T0, beats={"muse": None})), [])
        self.assertEqual(invariants.remote_silent(Facts(T0, beats={"muse": T0 - limit + 60})), [])
        self.assertEqual(len(invariants.remote_silent(Facts(T0, beats={"muse": T0 - limit - 60}))), 1)

    def test_a_lane_that_held_a_running_ticket_while_silent_is_named(self):
        run = SilentRun("codex", 31 * 60, (Ref("%s#1" % REPO, "#1"),), T0 - 60)
        (b,) = invariants.silent_lane(Facts(T0, silent_runs=[run]))
        self.assertEqual(b.title, "1 lane held a running ticket while silent")
        self.assertTrue(any(line.startswith("codex: silent for 0.5 hours") for line in b.evidence))
        self.assertIn("#1", " ".join(b.evidence))
        self.assertEqual(invariants.silent_lane(Facts(T0)), [])
        old = run._replace(at=T0 - invariants.SILENT_KEEP - 1)
        self.assertEqual(invariants.silent_lane(Facts(T0, silent_runs=[old])), [])

    def test_tickets_waiting_on_the_same_reason_for_hours_are_one_line(self):
        # The factory logged "waits: no free lane in its rung" for six fix
        # rounds every pass for nine hours, and nothing raised it (2026-10-21).
        limit = invariants.WAIT_LIMIT
        rung = "on lane agy, at a limit: no free lane in its rung"
        waits = [Wait(Ref("%s#%d" % (REPO, n), "#%d" % n), rung, T0 - limit - n * 600) for n in (1, 2)]
        waits.append(Wait(Ref("%s#3" % REPO, "#3"), "no free lane", T0 - limit - 60))
        waits.append(Wait(Ref("%s#4" % REPO, "#4"), "no free lane", T0 - limit + 600))
        (b,) = invariants.ticket_waiting(Facts(T0, waits=waits))
        self.assertEqual((b.invariant, b.subject, b.rolling),
                         ("ticket-waiting", invariants.TICKETS_SUBJECT, True))
        self.assertEqual(b.title, "3 tickets waited over 6 hours for the same reason")
        rung_line = next(x for x in b.evidence if x.startswith(rung))
        self.assertIn("2 tickets, longest", rung_line)
        self.assertIn("#1", rung_line)
        self.assertIn("#2", rung_line)
        self.assertFalse(any("#4" in x for x in b.evidence))

    def test_no_long_wait_is_no_breach(self):
        self.assertEqual(invariants.ticket_waiting(Facts(T0)), [])
        short = [Wait(Ref("%s#1" % REPO, "#1"), "no free lane", T0 - 60)]
        self.assertEqual(invariants.ticket_waiting(Facts(T0, waits=short)), [])

    def test_an_incident_open_a_day_with_no_base_check_run_is_named(self):
        # loom#3084: an incident that holds a repo's tickets closes only on a
        # base-check pass, so one nothing re-checks holds them for good.
        ref = Ref("%s#99" % REPO, "#99")
        day = invariants.DAY
        never = invariants.Incident(ref, T0 - day - 60, T0 - day - 60, None)
        (b,) = invariants.incident_unprobed(Facts(T0, incidents=[never]))
        self.assertEqual((b.invariant, b.subject), ("incident-unprobed", ref.key))
        self.assertIn("#99", b.title)
        self.assertIn("no base-check run", " ".join(b.evidence))
        before = invariants.Incident(ref, T0 - 2 * day, T0 - day, T0 - day - 60)
        self.assertEqual(len(invariants.incident_unprobed(Facts(T0, incidents=[before]))), 1)

    def test_an_incident_re_checked_since_its_last_repeat_or_younger_than_a_day_is_no_breach(self):
        ref = Ref("%s#99" % REPO, "#99")
        day = invariants.DAY
        ran = invariants.Incident(ref, T0 - 2 * day, T0 - day, T0 - day + 60)
        young = invariants.Incident(ref, T0 - day + 60, T0 - day + 60, None)
        # A repeat a lane run just wrote: the next probe has not had its hour.
        fresh = invariants.Incident(ref, T0 - 2 * day, T0 - 60, T0 - 2 * day)
        for incident in (ran, young, fresh):
            with self.subTest(incident=incident):
                self.assertEqual(invariants.incident_unprobed(Facts(T0, incidents=[incident])), [])
        self.assertEqual(invariants.incident_unprobed(Facts(T0)), [])

    def test_a_queued_lane_ticket_with_no_brief_headers_is_named(self):
        ticket = Ref("%s#9" % REPO, "#9")
        (b,) = invariants.queued_ticket_no_headers(Facts(T0, headerless=[ticket]))
        self.assertEqual(b.invariant, "queued-ticket-no-headers")
        self.assertEqual(b.subject, ticket.key)
        self.assertIn("#9", b.title)
        self.assertIn("#9", " ".join(b.evidence))

    def test_no_headerless_ticket_is_no_breach_and_unread_facts_find_nothing(self):
        self.assertEqual(invariants.queued_ticket_no_headers(Facts(T0, headerless=[])), [])
        self.assertEqual(invariants.queued_ticket_no_headers(Facts(T0)), [])

    def test_unread_facts_break_nothing_and_a_raising_invariant_is_logged(self):
        said = []

        def broken(facts):
            raise KeyError("boom")
        self.assertEqual(invariants.check(Facts(T0), said.append), [])
        self.assertEqual(invariants.check(Facts(T0), said.append, (broken,)), [])
        self.assertIn("broken raised KeyError", said[0])

    def test_a_goal_the_gate_refused_for_59_minutes_is_not_a_breach(self):
        hold = GateHold(Ref("%s#%d" % (REPO, GOAL), "#30"), T0 - 59 * 60,
                        27, 15, (Ref("%s#1" % REPO, "#1"),), 2)
        self.assertEqual(invariants.gate_hold(Facts(T0, gate_held={"k": hold})), [])
        self.assertEqual(invariants.gate_hold(Facts(T0)), [])

    def test_a_goal_the_gate_refused_for_61_minutes_names_goal_count_limit_held_and_idle(self):
        hold = GateHold(Ref("%s#%d" % (REPO, GOAL), "#30"), T0 - 61 * 60,
                        27, 15, (Ref("%s#1" % REPO, "#1"), Ref("%s#2" % REPO, "#2")), 4)
        (b,) = invariants.gate_hold(Facts(T0, gate_held={"k": hold}))
        text = b.title + " " + " ".join(b.evidence)
        self.assertIn("#30", text)
        self.assertIn("27", text)
        self.assertIn("15", text)
        self.assertIn("#1", text)
        self.assertIn("#2", text)
        self.assertIn("4", text)

    def test_a_goal_no_longer_held_clears_the_invariant(self):
        hold = GateHold(Ref("%s#%d" % (REPO, GOAL), "#30"), T0 - 61 * 60,
                        27, 15, (Ref("%s#1" % REPO, "#1"),), 2)
        self.assertEqual(len(invariants.gate_hold(Facts(T0, gate_held={"k": hold}))), 1)
        # A claim for the goal succeeded, so the station no longer holds it.
        self.assertEqual(invariants.gate_hold(Facts(T0, gate_held={})), [])

    def test_a_login_refused_three_times_in_the_hour_is_not_a_breach(self):
        self.assertEqual(invariants.untrusted_labeler(Facts(T0, label_refusals={"x[bot]": 3})), [])
        self.assertEqual(invariants.untrusted_labeler(Facts(T0)), [])

    def test_a_login_refused_four_times_in_the_hour_names_the_login(self):
        (b,) = invariants.untrusted_labeler(Facts(T0, label_refusals={"loom-app[bot]": 4}))
        self.assertIn("loom-app[bot]", b.title)
        self.assertIn("LOOM_BRIEF_AUTHORS", " ".join(b.evidence))

    def pull(self, at, number=534, ticket=481, labels=("loom:ticket", "loom:pr"),
             drives=True, threads=0, fix_pending=False):
        """One open lane pull request as the station reads it."""
        return invariants.LanePull(
            Ref("%s#%d" % (REPO, number), "pull request #%d" % number), at,
            Ref("%s#%d" % (REPO, ticket), "#%d" % ticket) if ticket is not None else None,
            tuple(labels), drives, threads, fix_pending)

    def test_a_lane_pull_open_five_hours_and_unread_pull_requests_find_nothing(self):
        self.assertEqual(invariants.lane_pr_stalled(Facts(T0)), [])
        self.assertEqual(invariants.lane_pr_stalled(
            Facts(T0, lane_pulls=[self.pull(T0 - 5 * 3600, threads=2)])), [])

    def test_each_stall_names_its_own_reason(self):
        # (short reason in the title, full reason in the evidence)
        cases = {
            ("no open loom:ticket carries it", "no open loom:ticket carries it"):
                dict(ticket=None, drives=False, labels=()),
            ("ticket past the model ladder", "past the last rung of the model ladder"):
                dict(labels=("loom:ticket", "loom:failed")),
            ("ticket waits on the brain", "its ticket waits on the brain"):
                dict(labels=("loom:ticket", "loom:pr", "needs-brain")),
            ("1 review thread, no fix round", "1 open review thread and no fix round queued"):
                dict(threads=1),
        }
        for (short, reason), shape in cases.items():
            with self.subTest(reason):
                (b,) = invariants.lane_pr_stalled(
                    Facts(T0, lane_pulls=[self.pull(T0 - 25 * 3600, **shape)]))
                self.assertEqual((b.invariant, b.subject), ("lane-pr-stalled", "%s#534" % REPO))
                self.assertIn(short, b.title)
                self.assertLessEqual(len(b.title), 72)
                self.assertIn(reason, " ".join(b.evidence))
                self.assertIn("Unstick it:", " ".join(b.evidence))

    def test_the_ladder_and_the_open_threads_name_the_one_command_that_unsticks_them(self):
        (ladder,) = invariants.lane_pr_stalled(
            Facts(T0, lane_pulls=[self.pull(T0 - 25 * 3600, labels=("loom:ticket", "loom:failed"))]))
        self.assertIn("bus.brain brief", ladder.evidence[-1])
        (threads,) = invariants.lane_pr_stalled(
            Facts(T0, lane_pulls=[self.pull(T0 - 25 * 3600, threads=2)]))
        self.assertIn("bus.brain fix", threads.evidence[-1])

    def test_a_ticket_the_factory_can_move_drives_the_pull_request_it_carries(self):
        for shape in ({}, dict(threads=2, fix_pending=True),
                      dict(labels=("loom:ticket", "loom:ready"))):
            with self.subTest(shape):
                self.assertEqual(invariants.lane_pr_stalled(
                    Facts(T0, lane_pulls=[self.pull(T0 - 25 * 3600, **shape)])), [])



class ReviewDebtTest(unittest.TestCase):
    def setUp(self):
        self.gh, self.state, self.said = FakeGH(), {}, []
        patcher = mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": AUTHOR})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_filer(self, facts, now):
        found = invariants.check(facts, self.said.append)
        invariants.Filer(self.gh, REPO, GOAL, self.state, now, self.said.append).run(found)

    def mine(self):
        return [i for i in self.gh.issues.values() if "review-overdue" in i.get("body", "")]

    def comments(self):
        return [w for w in self.gh.writes if w[0] == "POST" and w[1].endswith("/comments")]

    def test_no_review_in_eight_days_raises_one_finding_and_a_second_pass_adds_no_comment(self):
        self.run_filer(Facts(T0, review_at=T0 - 8 * DAY_S), T0)
        self.assertEqual(len(self.mine()), 1)
        self.assertEqual(self.mine()[0]["state"], "open")
        self.assertIn("8 days", self.mine()[0]["title"])
        before = len(self.comments())
        self.run_filer(Facts(T0 + 300, review_at=T0 - 8 * DAY_S), T0 + 300)
        self.assertEqual(len(self.mine()), 1)
        self.assertEqual(len(self.comments()), before)

    def test_seven_days_is_on_time_and_not_read_is_no_finding(self):
        self.assertEqual(invariants.review_overdue(Facts(T0, review_at=T0 - 7 * DAY_S)), [])
        self.assertEqual(invariants.review_overdue(Facts(T0)), [])

    def test_a_new_review_clears_the_finding(self):
        self.run_filer(Facts(T0, review_at=T0 - 8 * DAY_S), T0)
        later = T0 + invariants.CLEAR_AFTER + 300
        self.run_filer(Facts(later, review_at=later - 60), later)
        self.assertEqual(self.mine()[0]["state"], "closed")

    def test_a_second_lapse_reports_again(self):
        self.run_filer(Facts(T0, review_at=T0 - 8 * DAY_S), T0)
        later = T0 + invariants.CLEAR_AFTER + 300
        self.run_filer(Facts(later, review_at=later - 60), later)
        again = later + 8 * DAY_S
        self.run_filer(Facts(again, review_at=later - 60), again)
        self.assertEqual(self.mine()[0]["state"], "open")

    def test_a_guard_that_stays_unreadable_is_its_own_finding(self):
        (found,) = invariants.guard_unreadable(Facts(T0, guards_unreadable=[3]))
        self.assertEqual(found.invariant, "guard-unreadable")
        self.assertTrue(found.rolling)
        self.assertEqual(invariants.guard_unreadable(Facts(T0, guards_unreadable=[])), [])
        self.assertEqual(invariants.guard_unreadable(Facts(T0)), [])

    def test_a_guard_closed_with_no_check_is_one_rolling_finding(self):
        (found,) = invariants.guard_no_check(Facts(T0, guards_no_check=[3, 4]))
        self.assertTrue(found.rolling)
        self.assertIn("#3", " ".join(found.evidence))
        self.assertEqual(invariants.guard_no_check(Facts(T0, guards_no_check=[])), [])
        self.assertEqual(invariants.guard_no_check(Facts(T0)), [])


if __name__ == "__main__":
    unittest.main()


def lane_facts(lanes, now=T0):
    """Facts in which every lane of `lanes` breaks all three per-lane rolling
    invariants at once: held by a limit for three hours while a ticket of its
    tier waits, its last runs failed after a success, and it held a running
    ticket while silent."""
    ticket = Ref("%s#5" % REPO, "#5")
    runs, silent = [], []
    for n, lane in enumerate(lanes):
        runs.append(Run(lane, True, now - 9 * 3600, ""))
        runs += [Run(lane, False, now - i * 600 - n, "[transient] agent exited 1")
                 for i in range(invariants.FAILING_STREAK)]
        silent.append(SilentRun(lane, 31 * 60, (Ref("%s#%d" % (REPO, 10 + n), "#%d" % (10 + n)),),
                                now - 60 - n))
    return Facts(now, held={lane: now - 3 * 3600 for lane in lanes},
                 queued=[(ticket, tuple(lanes))], runs=runs, silent_runs=silent)


ROLLING_LANES = (("lane-held", "lane_held"), ("lane-failing-streak", "lane_failing_streak"),
                 ("silent-lane", "silent_lane"))


class RollingLaneTest(unittest.TestCase):
    """lane-held, lane-failing-streak and silent-lane alarm in bursts with one
    shared cause: one provider limit opened 9 lane-held issues in 6 minutes
    (2026-10-15), and 6 failing-streak issues opened in 27 minutes
    (2026-10-20). Each is one rolling issue, a line per lane."""

    def setUp(self):
        self.gh = FakeGH()
        self.said = []
        self.state = {}

    def file(self, breaches, now=T0):
        invariants.Filer(self.gh, REPO, GOAL, self.state, now, self.said.append).run(breaches)

    def test_three_lanes_are_one_rolling_breach_with_a_line_per_lane(self):
        lanes = ("agy", "zen", "codex")
        for invariant, name in ROLLING_LANES:
            with self.subTest(invariant=invariant):
                (b,) = getattr(invariants, name)(lane_facts(lanes))
                self.assertEqual(b.invariant, invariant)
                self.assertTrue(b.rolling)
                self.assertEqual(b.subject, invariants.LANES_SUBJECT)
                self.assertIn("3 lanes", b.title)
                self.assertLessEqual(len(b.title), 72)
                for lane in lanes:
                    self.assertEqual(len([line for line in b.evidence
                                          if line.startswith(lane + ":")]), 1, b.evidence)
                # The same key whatever the lanes: a new lane joins the one issue.
                (alone,) = getattr(invariants, name)(lane_facts(lanes[:1]))
                self.assertEqual(alone.key, b.key)
                self.assertIn("1 lane ", alone.title)

    def test_a_fourth_lane_rewrites_the_one_issue_and_files_no_second(self):
        for invariant, name in ROLLING_LANES:
            with self.subTest(invariant=invariant):
                self.setUp()
                self.file(getattr(invariants, name)(lane_facts(("agy", "zen", "codex"))))
                (number,) = self.gh.issues
                later = T0 + 600
                (b,) = getattr(invariants, name)(
                    lane_facts(("agy", "zen", "codex", "spark"), now=later))
                self.file([b], now=later)
                self.assertEqual(list(self.gh.issues), [number])
                issue = self.gh.issues[number]
                self.assertIn("4 lanes", issue["title"])
                self.assertIn("- spark:", issue["body"])
                self.assertIn("Last seen by the station: %s" % invariants.utc(b.at),
                              issue["body"])

    def test_an_old_per_lane_issue_folds_into_the_rolling_one_unless_it_asks_the_operator(self):
        old = invariants.Breach("lane-held", "zen", "Lane zen held", ("x",), T0)
        self.file([old])
        (old_number,) = self.gh.issues
        self.gh.issues[old_number].update(labels=[{"name": x} for x in invariants.LABELS])
        asks = invariants.Breach("lane-held", "anthropic-4", "Lane anthropic-4 held", ("x",), T0)
        self.file([asks])
        asks_number = max(self.gh.issues)
        self.gh.issues[asks_number].update(labels=[{"name": x} for x in invariants.LABELS]
                                           + [{"name": "needs:example-operator"}])
        later = T0 + 300
        self.file(invariants.lane_held(lane_facts(("zen", "agy"), now=later)), now=later)
        rolling = self.state[invariants.Breach("lane-held", invariants.LANES_SUBJECT, "t", (),
                                               T0).key]
        self.assertEqual(self.gh.issues[old_number]["state"], "closed")
        (note,) = self.gh.comments[(REPO, old_number)]
        self.assertIn("Folded into #%d" % rolling, note["body"])
        self.assertEqual(self.gh.issues[rolling]["state"], "open")
        # An operator ask is not closed out from under the operator.
        self.assertEqual(self.gh.issues[asks_number]["state"], "open")
        self.assertNotIn((REPO, asks_number), self.gh.comments)

    def test_a_rewritten_issue_is_folded_into_the_rolling_one_unless_it_asks_the_operator(self):
        old = invariants.Breach("lane-held", "zen", "Lane zen held", ("x",), T0)
        self.file([old])
        (old_number,) = self.gh.issues
        rewritten = [{"name": invariants.LABEL}, {"name": "loom:rewritten"}]
        self.gh.issues[old_number].update(labels=rewritten)
        asks = invariants.Breach("lane-held", "anthropic-4", "Lane anthropic-4 held", ("x",), T0)
        self.file([asks])
        asks_number = max(self.gh.issues)
        self.gh.issues[asks_number].update(labels=rewritten + [{"name": "needs:example-operator"}])
        later = T0 + 300
        self.file(invariants.lane_held(lane_facts(("zen", "agy"), now=later)), now=later)
        rolling = self.state[invariants.Breach("lane-held", invariants.LANES_SUBJECT, "t", (),
                                               T0).key]
        self.assertEqual(self.gh.issues[old_number]["state"], "closed")
        (note,) = self.gh.comments[(REPO, old_number)]
        self.assertIn("Folded into #%d" % rolling, note["body"])
        self.assertEqual(self.gh.issues[asks_number]["state"], "open")

    def test_lane_no_success_stays_one_breach_per_lane(self):
        runs = [Run(lane, False, T0 - i * 60, "x") for lane in ("zen", "zai") for i in range(5)]
        found = invariants.lane_no_success(Facts(T0, runs=runs))
        self.assertEqual(sorted(b.key for b in found), sorted(
            "lane-no-success/%s" % hashlib.sha256(lane.encode()).hexdigest()[:12]
            for lane in ("zen", "zai")))
        self.assertFalse(any(b.rolling for b in found))


class StandingLaneHeldTest(unittest.TestCase):
    """loom#845: the lane-held issue is a standing one. A hold that clears
    updates it in place to say so, and the next hold edits it again; it is
    never closed and reopened (every reopen sent a notification email)."""

    def setUp(self):
        self.gh = FakeGH()
        self.said = []
        self.state = {}

    def file(self, breaches, now=T0):
        invariants.Filer(self.gh, REPO, GOAL, self.state, now, self.said.append).run(breaches)

    def held(self, lanes, now):
        return invariants.lane_held(lane_facts(lanes, now=now))

    def test_a_second_hold_edits_the_standing_issue_instead_of_reopening_a_closed_one(self):
        self.file(self.held(("zen",), T0), now=T0)
        (number,) = self.gh.issues
        cleared = T0 + 7 * 3600
        self.file([], now=cleared)
        again = T0 + 2 * DAY_S
        writes = len(self.gh.writes)
        self.file(self.held(("zen",), again), now=again)
        self.assertEqual(list(self.gh.issues), [number])
        issue = self.gh.issues[number]
        self.assertEqual(issue["state"], "open")
        self.assertIn("1 lane held by a limit", issue["title"])
        self.assertIn("- zen: held by a limit since %s" % invariants.utc(again - 3 * 3600),
                      issue["body"])
        # An edit, not a reopen: no state change and no comment (a comment mails people).
        for method, _path, body in self.gh.writes[writes:]:
            self.assertEqual(method, "PATCH")
            self.assertNotIn("state", body)
        self.assertNotIn((REPO, number), self.gh.comments)

    def test_a_cleared_hold_is_marked_clear_in_place_and_not_closed(self):
        self.file(self.held(("zen",), T0), now=T0)
        (number,) = self.gh.issues
        self.gh.issues[number].update(labels=[{"name": x} for x in invariants.LABELS])
        cleared = T0 + 7 * 3600
        self.file([], now=cleared)
        issue = self.gh.issues[number]
        self.assertEqual(issue["state"], "open")
        self.assertIn("No lane is held by a limit now", issue["title"])
        self.assertIn("Clear since %s." % invariants.utc(cleared), issue["body"])
        self.assertRegex(issue["body"], invariants.MARKER_RE)
        self.assertNotIn((REPO, number), self.gh.comments)
        # The hold goes to the log in the body, not to a new issue.
        self.assertIn("- zen: held since %s, cleared %s"
                      % (invariants.utc(T0 - 3 * 3600), invariants.utc(cleared)), issue["body"])
        # Another clear pass writes nothing.
        writes = len(self.gh.writes)
        self.file([], now=cleared + 600)
        self.assertEqual(len(self.gh.writes), writes)

    def test_the_hold_log_survives_the_next_hold(self):
        self.file(self.held(("zen",), T0), now=T0)
        (number,) = self.gh.issues
        self.gh.issues[number].update(labels=[{"name": x} for x in invariants.LABELS])
        cleared = T0 + 7 * 3600
        self.file([], now=cleared)
        again = T0 + 2 * DAY_S
        self.file(self.held(("agy",), again), now=again)
        body = self.gh.issues[number]["body"]
        self.assertIn("- agy: held by a limit since", body)
        self.assertIn("- zen: held since %s, cleared %s"
                      % (invariants.utc(T0 - 3 * 3600), invariants.utc(cleared)), body)
        # A lane that drops out while another stays held is logged too.
        later = again + 3600
        self.file(self.held(("agy", "codex"), later), now=later)
        self.file(self.held(("codex",), later + 600), now=later + 600)
        body = self.gh.issues[number]["body"]
        self.assertIn("- agy: held since", body)
        self.assertEqual(self.gh.issues[number]["state"], "open")

    def test_an_old_per_lane_issue_is_still_closed_when_cleared(self):
        old = invariants.Breach("lane-held", "zen", "Lane zen held", ("x",), T0)
        self.file([old], now=T0)
        (number,) = self.gh.issues
        self.gh.issues[number].update(labels=[{"name": x} for x in invariants.LABELS])
        self.file([], now=T0 + 7 * 3600)
        self.assertEqual(self.gh.issues[number]["state"], "closed")


class EpicTitleSharedTest(unittest.TestCase):
    """loom#2030: open epics of one repo that share a title are a breach;
    closed ones, other repos and distinct titles are not."""

    def shape(self, goal, *epics):
        return invariants.GoalShape(goal, 6, tuple(epics), ())

    def test_two_open_epics_of_one_repo_with_one_title_are_reported(self):
        goal, other = Ref("%s#%d" % (REPO, GOAL), "#30"), Ref("%s#9" % REPO, "#9")
        same = "Epic: work that triage, rewrites and health intake find"
        e = lambda n, title, open_=True, repo=REPO: invariants.EpicShape(  # noqa: E731
            Ref("%s#%d" % (repo, n), "#%d" % n), open_, 1, (), False, title=title)
        f = Facts(T0, shapes=[
            self.shape(goal, e(45, same), e(41, "Epic: other work"), e(39, same, False)),
            self.shape(other, e(43, same), e(44, same, repo="example-owner/elsewhere"))])
        (b,) = invariants.epic_title_shared(f)
        self.assertEqual(b.subject, "%s#43" % REPO)
        self.assertIn("2 open epics share the title of epic #43", b.title)
        self.assertIn("#43, #45", b.evidence[0])
        self.assertNotIn(same, " ".join((b.title,) + b.evidence))  # labels only
        self.assertIn(invariants.epic_title_shared, invariants.INVARIANTS)

    def test_distinct_titles_and_unread_shapes_are_healthy(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        epics = [invariants.EpicShape(Ref("%s#%d" % (REPO, n), "#%d" % n), True, 1, (), False,
                                      title="Epic: work, batch %d" % n) for n in (40, 41)]
        self.assertEqual(invariants.epic_title_shared(Facts(T0, shapes=[self.shape(goal, *epics)])), [])
        self.assertEqual(invariants.epic_title_shared(Facts(T0)), [])


class StandingEpicTest(unittest.TestCase):
    def test_the_repairs_epic_is_exempt_from_both_caps(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        epics = tuple(invariants.EpicShape(Ref("%s#%d" % (REPO, n), "#%d" % n), True, 1, ())
                      for n in range(40, 46))
        repairs = invariants.EpicShape(Ref("%s#50" % REPO, "#50"), True, 40, (), True)
        f = Facts(T0, shapes=[invariants.GoalShape(goal, 6, epics + (repairs,), ())])
        self.assertEqual(invariants.epic_over_cap(f), [])
        self.assertEqual(invariants.goal_epics_over_cap(f), [])

    def test_any_open_epic_at_the_sub_issue_limit_is_flagged_standing_or_not(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        repairs = invariants.EpicShape(Ref("%s#50" % REPO, "#50"), True, 100, (), True, 100)
        batch = invariants.EpicShape(Ref("%s#51" % REPO, "#51"), True, 100, (), False, 100)
        done = invariants.EpicShape(Ref("%s#52" % REPO, "#52"), False, 15, (), True, 100)
        f = Facts(T0, shapes=[invariants.GoalShape(goal, 6, (repairs, batch, done), ())])
        found = invariants.epic_over_cap(f)
        self.assertEqual([b.subject for b in found], ["%s#50" % REPO, "%s#51" % REPO])
        self.assertIn("100 sub-issues", found[0].title)

    def test_closed_tickets_do_not_put_an_open_epic_over_the_ticket_cap(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        epic = invariants.EpicShape(
            Ref("%s#40" % REPO, "#40"), True, 19,
            tuple(Ref("%s#%d" % (REPO, n), "#%d" % n) for n in range(100, 113)))
        facts = Facts(T0, shapes=[invariants.GoalShape(goal, 6, (epic,), ())])

        self.assertEqual(invariants.epic_over_cap(facts), [])

    def test_sixteen_open_tickets_put_an_epic_over_the_ticket_cap(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        epic = invariants.EpicShape(
            Ref("%s#40" % REPO, "#40"), True, 16,
            tuple(Ref("%s#%d" % (REPO, n), "#%d" % n) for n in range(100, 116)))
        facts = Facts(T0, shapes=[invariants.GoalShape(goal, 6, (epic,), ())])

        (breach,) = invariants.epic_over_cap(facts)
        self.assertIn("16 open tickets (cap 15)", breach.title)

    def test_closed_sub_issues_still_count_toward_github_limit(self):
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        epic = invariants.EpicShape(
            Ref("%s#50" % REPO, "#50"), True, 100, (), False, 100)
        facts = Facts(T0, shapes=[invariants.GoalShape(goal, 6, (epic,), ())])

        (breach,) = invariants.epic_over_cap(facts)
        self.assertIn("100 sub-issues", breach.title)


    def test_a_closed_epic_is_not_over_the_ticket_cap(self):
        """loom#2140: a finished epic keeps its closed tickets, so it can
        never drop under the cap; only an open epic is flagged."""
        goal = Ref("%s#%d" % (REPO, GOAL), "#30")
        mk = lambda n, open_, tickets: invariants.EpicShape(  # noqa: E731
            Ref("%s#%d" % (REPO, n), "#%d" % n), open_, tickets,
            tuple(Ref("%s#%d" % (REPO, n * 100 + i), "#%d" % (n * 100 + i))
                  for i in range(tickets)) if open_ else ())
        f = Facts(T0, shapes=[invariants.GoalShape(
            goal, 6, (mk(60, False, 16), mk(61, False, 40), mk(62, True, 16)), ())])
        self.assertEqual([b.subject for b in invariants.epic_over_cap(f)], ["%s#62" % REPO])


class RollPinOffTest(StationBase):
    """A goal home whose ship rules name a roll, with no roll ship document
    naming it: its merged module changes get no source-pin pull request, and
    the station said nothing about it (loom#528)."""

    def roll_goal(self, repo=REPO, number=GOAL):
        self.gh.goal_issues[repo] = [{
            "number": number, "title": "A server goal", "labels": [{"name": "loom:goal"}],
            "body": "Ship rules: at most one server roll per hour."}]

    def test_the_invariant_names_each_roll_goal_in_one_rolling_breach(self):
        goals = [Ref("%s#%d" % (REPO, GOAL), "#%d" % GOAL),
                 Ref("%s#3" % OTHER, "issue 3 of a private repo")]
        self.assertEqual(invariants.roll_pin_off(Facts(T0)), [])  # not read
        self.assertEqual(invariants.roll_pin_off(Facts(T0, roll_goals=[])), [])
        (b,) = invariants.roll_pin_off(Facts(T0, roll_goals=goals))
        self.assertTrue(b.rolling)
        self.assertEqual(b.subject, invariants.ROLL_SUBJECT)
        self.assertIn("2 goal homes", b.title)
        self.assertTrue(any("LOOM_ROLL_SHIP_DOCS is empty" in line for line in b.evidence))
        self.assertTrue(any("issue 3 of a private repo" in line for line in b.evidence))
        (named,) = invariants.roll_pin_off(Facts(T0, roll_goals=goals[:1], roll_docs=1))
        self.assertEqual(named.key, b.key)
        self.assertFalse(any("is empty" in line for line in named.evidence))

    def test_a_roll_goal_with_the_pass_configured_off_files_a_finding(self):
        self.roll_goal()
        self.run_at(T0)
        (filed,) = self.breaches()
        self.assertIn("roll-pin-off", filed["body"])
        self.assertIn("#%d" % GOAL, filed["body"])
        self.assertIn("LOOM_ROLL_SHIP_DOCS", filed["body"])

    def test_a_roll_goal_its_ship_document_names_files_nothing(self):
        self.roll_goal()
        self.settings.roll_ship_docs = [{"goal": "%s#%d" % (REPO, GOAL), "repo": REPO,
                                         "path": "docs/ship.md"}]
        self.run_at(T0)
        self.assertEqual(self.breaches(), [])

    def test_a_goal_that_ships_without_a_roll_files_nothing(self):
        self.gh.goal_issues[REPO][0]["body"] = "Ship rules: rolling deploys, with rollback."
        self.run_at(T0)
        self.assertEqual(self.breaches(), [])


class TargetGH(FakeGH):
    """FakeGH counting its requests against the pass target as bus/github.py
    does: `base` requests were counted before the step, a paginated read of
    a deferrable kind at or past the target raises TargetReached, and a
    single request never stops."""

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.target = None
        self.carried_over = {}

    @property
    def counted(self):
        return self.base + len(self.calls)

    def paginate(self, path):
        kind = github.request_kind("GET", path)
        if (isinstance(self.target, int) and kind in github.DEFERRABLE_KINDS
                and self.counted >= self.target):
            self.carried_over[kind] = self.carried_over.get(kind, 0) + 1
            raise github.TargetReached("%s read carried over at request target" % kind)
        return super().paginate(path)


class PassTargetWriteGateTest(StationBase):
    """loom#2505: the invariant check's reads end in check-run and pull
    request list reads the pass target never stops, so a check that began
    under the target often ended past it, and the filer was then built with
    write off: nothing settled, and nothing said so. Measured read-only on
    2026-11-02 against the live repos: the reads cost 70 to 480 counted
    requests a check, the filer 45."""

    legacy = SettledSubjectTest.legacy
    leave_open_set = SettledSubjectTest.leave_open_set
    # The check's reads, past the pass's own: the tail that crosses the target.
    TAIL = 60

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": AUTHOR})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gh = TargetGH(station.PASS_REQUEST_TARGET - self.TAIL // 2)
        self.gh.private = set()
        self.after_reads = None
        real = station.Station._invariant_facts

        def facts(st, state):
            out = real(st, state)
            # The check-run and pull request list reads at the end of the
            # real check: not deferrable, so they run past the target.
            self.gh.base += self.TAIL
            self.after_reads = self.gh.counted
            return out
        patcher = mock.patch.object(station.Station, "_invariant_facts", facts)
        patcher.start()
        self.addCleanup(patcher.stop)

    def settled_report(self):
        filed = self.legacy("lane-pr-stalled", "%s#660" % REPO)
        self.leave_open_set(merged_at=stamp(T0 + 100), closed_at=stamp(T0 + 100))
        return filed

    def gate_lines(self):
        return [line for line in self.said if line.startswith("invariants: writing off")]

    def test_a_check_whose_reads_cross_the_target_still_settles_its_report(self):
        filed = self.settled_report()
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertGreaterEqual(self.after_reads, station.PASS_REQUEST_TARGET)
        self.assertEqual(filed["state"], "closed", self.said)
        self.assertTrue(any("closed settled" in line for line in self.said), self.said)
        self.assertEqual(self.gate_lines(), [])

    def test_the_settle_step_runs_before_the_reads_and_its_requests_are_pinned(self):
        self.settled_report()
        self.run_at(T0 + invariants.CHECK_EVERY)
        # The listing, the open list (read once a pass, and reused by the
        # reads after), the pull request, the issue, the note and the close:
        # six requests, before the check's first read.
        self.assertEqual(self.gh.calls[:6], [
            ("GET", "/repos/%s/issues?labels=loom:invariant&state=all" % REPO),
            ("GET", "/repos/%s/pulls?state=open&per_page=100" % REPO),
            ("GET", "/repos/%s/pulls/660" % REPO),
            ("GET", "/repos/%s/issues/90" % REPO),
            ("POST", "/repos/%s/issues/90/comments" % REPO),
            ("PATCH", "/repos/%s/issues/90" % REPO)])
        self.assertEqual(self.gh.calls.count(("GET", "/repos/%s/pulls?state=open&per_page=100"
                                              % REPO)), 1)
        # After the reads the filer spends nothing more on a settled report,
        # within its reserve, and the pass target comes back.
        self.assertEqual(self.gh.counted - self.after_reads, 0, self.gh.calls[-3:])
        self.assertEqual(self.gh.target, station.PASS_REQUEST_TARGET)

    def test_a_check_whose_reads_carry_over_at_the_target_still_settles_and_says_so(self):
        filed = self.settled_report()
        # Six requests of room: the settle step's own, then the goal walk's
        # first page carries over as it does live (measured 2026-11-02:
        # begun at 380 or 450 counted requests, every check carried over).
        self.gh.base = station.PASS_REQUEST_TARGET - 6
        with self.assertRaises(github.TargetReached):
            self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "closed", self.said)
        (line,) = self.gate_lines()
        self.assertEqual(
            line, "invariants: writing off this pass (gate: request target, during the reads: "
                  "other read carried over at request target): %d requests used of the %d "
                  "target, 2 writes made, skipped filing and the rest of the settle step"
                  % (self.gh.counted, station.PASS_REQUEST_TARGET))
        self.assertGreaterEqual(self.gh.counted, station.PASS_REQUEST_TARGET)

    def test_the_budget_floor_turns_writing_off_with_one_line(self):
        filed = self.settled_report()
        self.gh.rate = {"core": (100, 5000, int(T0) + 3600)}
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "open")
        self.assertEqual(self.gh.writes, [])
        (line,) = self.gate_lines()
        self.assertEqual(
            line, "invariants: writing off this pass (gate: budget floor, core 100 of 5000 "
                  "left): %d requests used of the %d target, 0 writes made, skipped 0 "
                  "breach(es) to file or refresh and 1 gone report(s) to settle"
                  % (self.after_reads, station.PASS_REQUEST_TARGET))

    def test_a_check_begun_past_the_target_says_so(self):
        filed = self.settled_report()
        self.gh.base = station.PASS_REQUEST_TARGET
        self.run_at(T0 + invariants.CHECK_EVERY)
        self.assertEqual(filed["state"], "open")
        (line,) = self.gate_lines()
        self.assertEqual(line, "invariants: writing off this pass (gate: request target, "
                               "reached before the reads): %d requests used of the %d target, "
                               "the check waits for the next pass"
                         % (station.PASS_REQUEST_TARGET, station.PASS_REQUEST_TARGET))
        self.assertEqual(self.gh.calls, [])

    def test_a_filer_stopped_at_its_reserve_says_so_and_keeps_its_state(self):
        self.settled_report()
        stop = github.TargetReached("comments read carried over at request target")
        with mock.patch.object(invariants.Filer, "run", side_effect=stop):
            self.run_at(T0 + invariants.CHECK_EVERY)
        (line,) = self.gate_lines()
        self.assertIn("(gate: request target reserve of %d, comments read carried over"
                      % station.INVARIANT_WRITE_RESERVE, line)
        self.assertEqual(self.gh.target, station.PASS_REQUEST_TARGET)
        with open(os.path.join(self.home, "state", "station", "invariants.json"),
                  encoding="utf-8") as fh:
            self.assertIn("lane-pr-stalled", fh.read())
