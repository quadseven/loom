"""Agent rewrites of loom:triage issues (T224), with a fake agent command and
a fake GitHub that records every request."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import brain, brain_hold, health, rewrite, station, status  # noqa: E402
from bus.github import GitHub  # noqa: E402
from unstamped import bare

REPO = "example-owner/example-repo"
GOAL = 30
# The goal's intake epic, where rewrites file their tickets (decision 0003).
INTAKE = 31
# The Loom App's bot login and a trusted briefer, and the marker
# bus/health.py writes into a ticket.
LOOM_APP = "loom-app[bot]"
BRIEFER = "dana-example"
HEALTH_MARKER = health.MARKER % ("ab" * 20)
BODY = ("## Why\nThe page is slow for every visitor.\n\n## What\nCache the query.\n\n"
        "## Acceptance criteria\n- [ ] The page loads in under a second.\n"
        "- [ ] A test fails without the cache.\n- [ ] The query runs once a minute.\n\n"
        "## Size\nS\n\n## Out of scope\n- Other pages.\n")
BRIEF = {"action": "brief", "title": "Cache the page query", "difficulty": "easy",
         "body": BODY}


def reply(status=200, body=None):
    return status, {}, b"" if body is None else json.dumps(body).encode()


class FakeGitHub:
    def __init__(self, private=False):
        self.private = private
        self.requests = []
        self.triage = {}
        self.created = []
        self.comments = []
        self.labels = []
        self.removed = []
        self.linked = []
        self.goal_body = ""
        self.goal_tickets = []

    @staticmethod
    def intake():
        return {"number": INTAKE, "id": 1000 + INTAKE, "state": "open",
                "title": brain.INTAKE_TITLE, "labels": [{"name": "epic"}],
                "body": "Done when: full.\n\nSize: S\n\nPart of #%d\n" % GOAL}

    def add_triage(self, number, created=None):
        self.triage[number] = {
            "number": number, "title": "Old issue %d" % number, "body": "It is slow.",
            "state": "open", "user": {"login": "someone"},
            "created_at": created or "2030-01-%02dT00:00:00Z" % (number % 28 + 1),
            "labels": [{"name": "loom:triage"}]}

    def __call__(self, method, url, headers, body):
        parts = urlsplit(url)
        self.requests.append((method, parts.path + ("?" + parts.query if parts.query else "")))
        data = bare(json.loads(body)) if body else None
        path = parts.path
        if path == "/repos/%s" % REPO:
            return reply(200, {"private": self.private})
        m = re.fullmatch(r"/repos/%s/(.*)" % re.escape(REPO), path)
        rest = m.group(1) if m else ""
        if method == "GET" and rest == "issues" and "loom%3Agoal" in parts.query:
            return reply(200, [{"number": GOAL, "body": self.goal_body,
                                "labels": [{"name": "loom:goal"}]}])
        if method == "GET" and rest == "issues":
            return reply(200, sorted(self.triage.values(), key=lambda i: i["created_at"]))
        if method == "POST" and rest == "issues":
            self.created.append(data)
            return reply(201, {"id": 9000 + len(self.created), "number": 500 + len(self.created),
                               "html_url": "https://github.com/%s/issues/%d" % (REPO, 500)})
        return self._issue_request(method, path, rest, data)

    def _issue_request(self, method, path, rest, data):
        m = re.fullmatch(r"issues/(\d+)(?:/(\w+)(?:/(.*))?)?", rest)
        if not m:
            raise AssertionError("unexpected call %s %s" % (method, path))
        number, sub = int(m.group(1)), m.group(2)
        if number == GOAL:
            if method == "GET" and sub is None:
                return reply(200, {"number": GOAL, "state": "open", "body": "",
                                   "labels": [{"name": "loom:goal"}]})
            if sub == "sub_issues":
                return reply(201, {}) if method == "POST" else reply(
                    200, [self.intake(), *self.goal_tickets])
        if number == INTAKE:
            if method == "GET" and sub is None:
                return reply(200, self.intake())
            if sub == "sub_issues":
                if method == "POST":
                    self.linked.append(data["sub_issue_id"])
                    return reply(201, {})
                return reply(200, [])
        if method == "GET" and sub is None:
            return reply(200, self.triage[number])
        if method == "GET" and sub == "comments":
            return reply(200, [])
        if method == "POST" and sub == "comments":
            self.comments.append((number, data["body"]))
            return reply(201, {})
        if method == "POST" and sub == "labels":
            self.labels.append((number, data["labels"]))
            return reply(201, [])
        if method == "DELETE" and sub == "labels":
            self.removed.append((number, m.group(3)))
            return reply(200, [])
        raise AssertionError("unexpected call %s %s" % (method, path))

    def read_comments(self):
        """The issue numbers whose comments were read, in order."""
        return [int(m.group(1)) for method, path in self.requests if method == "GET"
                for m in [re.search(r"/issues/(\d+)/comments", path)] if m]

    def writes_to(self, number):
        mine = re.compile(r"/repos/%s/issues/%d(/|$)" % (re.escape(REPO), number))
        return [(m, p) for m, p in self.requests if m != "GET" and mine.match(p)]


class TwoIntakeGitHub(FakeGitHub):
    """The goal holds its unnumbered intake epic #31 and a newer numbered one,
    #33, both with room (loom#2030)."""
    NEWER = 33

    def __init__(self):
        super().__init__()
        self.linked_to = []

    def newer(self):
        return dict(self.intake(), number=self.NEWER, id=1000 + self.NEWER,
                    title=brain.INTAKE_BATCH_TITLE % 2)

    def _issue_request(self, method, path, rest, data):
        m = re.fullmatch(r"issues/(\d+)(?:/(\w+))?", rest)
        number, sub = (int(m.group(1)), m.group(2)) if m else (None, None)
        if number == GOAL and sub == "sub_issues" and method == "GET":
            return reply(200, [self.intake(), self.newer()])
        if number == self.NEWER:
            if method == "GET" and sub is None:
                return reply(200, self.newer())
            if sub == "sub_issues":
                if method == "POST":
                    self.linked_to.append((self.NEWER, data["sub_issue_id"]))
                    return reply(201, {})
                return reply(200, [])
        if number == INTAKE and sub == "sub_issues" and method == "POST":
            self.linked_to.append((INTAKE, data["sub_issue_id"]))
        return super()._issue_request(method, path, rest, data)


class InPlaceGitHub(FakeGitHub):
    """Also takes the edit that makes a trusted author's issue the ticket."""

    def __init__(self):
        super().__init__()
        self.edited = {}

    def _issue_request(self, method, path, rest, data):
        m = re.fullmatch(r"issues/(\d+)", rest)
        if m and method == "PATCH":
            self.edited[int(m.group(1))] = data
            return reply(200, self.triage[int(m.group(1))])
        return super()._issue_request(method, path, rest, data)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = os.path.join(self._tmp.name, "loom")
        self.fake = FakeGitHub()
        self.start = time.time()

    def agent(self, answer, name="agent.py"):
        """A command line that reads stdin and prints the answer (text, or a
        dict printed as JSON); the prompt it was given goes to prompt.txt."""
        script = os.path.join(self._tmp.name, name)
        prompt = os.path.join(self._tmp.name, name + ".prompt")
        text = answer if isinstance(answer, str) else json.dumps(answer)
        with open(script, "w") as fh:
            fh.write("import sys\nopen(%r, 'a').write(sys.stdin.read())\nprint(%r)\n"
                     % (prompt, text))
        self.prompt_file = prompt
        return "%s %s" % (shlex.quote(sys.executable), shlex.quote(script))

    def gh(self):
        return GitHub("token", transport=self.fake)

    def station(self, cmd="", private_cmd="", now=0):
        settings = station.Settings(self.home, [REPO], ["a"], ["example-owner"],
                                    rewrite_cmd=cmd, rewrite_private_cmd=private_cmd)
        path = os.path.join(self.home, "state", "station", "triage.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump({"_scanned": self.start, "%s#%d" % (REPO, GOAL): self.start}, fh)
        return station.Station(self.gh(), settings, now=self.start + now)

    def run_station(self, st):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            st.rewrite_triaged()
        return err.getvalue()


class RewriteIssueTest(Base):
    def rewrite(self, answer, number=7):
        self.fake.add_triage(number)
        cmd = self.agent(answer)
        return rewrite.rewrite_issue(self.gh(), REPO, GOAL, self.fake.triage[number], cmd)

    def test_a_brief_answer_files_a_queued_ticket_that_refs_the_original(self):
        self.assertEqual(self.rewrite(BRIEF), "brief")
        (ticket,) = self.fake.created
        self.assertEqual(ticket["title"], "Cache the page query")
        self.assertEqual(ticket["labels"], ["loom:ticket", "loom:queued"])
        self.assertTrue(ticket["body"].startswith("Difficulty: easy\n"))
        self.assertIn("Rewritten from issue 7.", ticket["body"])
        # Filed under the goal's intake epic: its sub-issue, named by Part of.
        self.assertTrue(ticket["body"].endswith("\n\nPart of #%d\n" % INTAKE))
        self.assertEqual(self.fake.linked, [9001])
        self.assertEqual(self.fake.labels, [(7, ["loom:rewritten"])])
        self.assertEqual(self.fake.removed, [(7, "loom%3Atriage")])

    def test_a_rewrite_files_under_the_newest_intake_epic_with_room_by_number(self):
        # loom#2030: picking the first exact title match sent rewrites to the
        # oldest of several intake epics; the newest by number takes them.
        self.fake = TwoIntakeGitHub()
        self.assertEqual(self.rewrite(BRIEF), "brief")
        (ticket,) = self.fake.created
        self.assertTrue(ticket["body"].endswith("\n\nPart of #%d\n" % TwoIntakeGitHub.NEWER))
        self.assertEqual(self.fake.linked_to, [(TwoIntakeGitHub.NEWER, 9001)])

    def test_the_prompt_holds_the_issue_and_the_brief_format(self):
        self.rewrite(BRIEF)
        with open(self.prompt_file) as fh:
            prompt = fh.read()
        self.assertIn("Old issue 7", prompt)
        self.assertIn("It is slow.", prompt)
        self.assertIn("## Acceptance criteria", prompt)
        self.assertIn("Difficulty: easy | medium | hard", prompt)
        self.assertIn("Do not write header lines such as Priority, Difficulty, After or Not before", prompt)

    def test_missing_brief_format_section_writes_nothing_and_logs_why(self):
        self.fake.add_triage(7)
        docs = os.path.join(self._tmp.name, "BRAIN.md")
        with open(docs, "w") as fh:
            fh.write("# Brain\n")
        with mock.patch.object(rewrite, "DOCS", docs):
            err = self.run_station(self.station(cmd=self.agent(BRIEF)))
        self.assertIn("docs/BRAIN.md has no '## Ticket issues' section", err)
        self.assertEqual(self.fake.created, [])
        self.assertEqual(self.fake.writes_to(7), [])

    def test_the_answer_may_come_in_a_code_fence_with_chatter(self):
        text = "Here you go:\n```json\n%s\n```\nDone." % json.dumps(BRIEF)
        self.assertEqual(self.rewrite(text), "brief")

    def test_a_human_answer_is_left_to_the_brain_with_no_ask_comment(self):
        # 2026-10-18: the free rewrite model still labelled factory work as
        # person-only after #843; each loom:human reaches the operator's
        # digest. The model proposes, the brain decides.
        # loom#2936: the proposal is kept as a routine status event (here the
        # issue's first, so its one status comment; RewriteHoldAskTest edits
        # an existing one in place). It is still no ask to a person: no
        # loom:human marker, no needs:human label, no ticket.
        answer = {"action": "human", "kind": "money", "ask": "Buy the domain name for the site."}
        self.assertEqual(self.rewrite(answer), "human")
        self.assertEqual(self.fake.labels, [(7, ["needs-brain"])])
        ((number, body),) = self.fake.comments
        self.assertEqual(number, 7)
        self.assertTrue(status.is_status(body))
        self.assertEqual(len(status.parse(body)), 1)
        self.assertNotIn(brain_hold.HUMAN_MARKER, body)
        self.assertNotIn("\nKind:", body)
        self.assertEqual(self.fake.created, [])

    def test_a_research_ticket_with_kind_account_is_not_proposed_as_person_only(self):
        answer = {"action": "human", "kind": "account", "ask": "Grant read access to the repo."}
        out = rewrite.apply_answer(self.gh(), REPO, GOAL, 7, json.dumps(answer), ["wayfinder:research", "loom:triage"])
        self.assertEqual(out, "skip")
        self.assertEqual(self.fake.labels, [])

    def test_only_the_real_research_label_refuses_kind_account(self):
        answer = {"action": "human", "kind": "account", "ask": "Grant read access to the repo."}
        for label in ("read-and-report", "research", "class:docs"):
            with self.subTest(label=label):
                out = rewrite.apply_answer(self.gh(), REPO, GOAL, 7, json.dumps(answer), [label])
                self.assertEqual(out, "human")
        self.assertEqual(self.fake.labels, [(7, ["needs-brain"])] * 3)

    def test_an_issue_left_to_the_brain_is_not_rewritten_again(self):
        self.fake.add_triage(7)
        self.fake.triage[7]["labels"] = [{"name": "loom:triage"}, {"name": "needs-brain"}]
        self.assertEqual(rewrite.candidates(self.gh(), REPO), [])

    def test_a_triage_issue_waiting_on_a_person_is_not_rewritten(self):
        self.fake.add_triage(7)
        self.fake.triage[7]["labels"].append({"name": "needs:release-owner"})
        self.assertEqual(rewrite.candidates(self.gh(), REPO), [])

    def test_a_handed_off_triage_issue_is_not_a_candidate(self):
        # loom#1884: the factory's hold pass puts a triage issue whose hold
        # returned after its retry into the hand-off pool (handoff:claude,
        # no needs-brain). The rewrite must leave it there: as a candidate
        # it was held again the same day and handed off again the next,
        # one rewrite run and one new hand-off note per day.
        self.fake.add_triage(8)
        self.fake.triage[8]["labels"] = [{"name": "loom:triage"}, {"name": "handoff:claude"}]
        self.fake.add_triage(7)
        self.assertEqual([i["number"] for i in rewrite.candidates(self.gh(), REPO)], [7])

    def test_work_that_is_not_for_a_lane_is_not_a_candidate(self):
        # loom#34, a wayfinder decision question labelled loom:triage before
        # triage skipped wayfinder issues, became a ticket that churned for
        # 34 hours. The rewriter applies the same skips as triage.
        marker = "<!-- loom:factory-incident v1 -->"
        for number, extra in ((8, {"labels": [{"name": "loom:triage"}, {"name": "wayfinder:grilling"}]}),
                              (9, {"labels": [{"name": "loom:triage"}, {"name": "awaiting-live-check"}]}),
                              (10, {"body": marker + "\nKind: environment\n"}),
                              (11, {"sub_issues_summary": {"total": 2, "completed": 0}}),
                              (12, {"labels": [{"name": "loom:triage"}, {"name": "epic"}]})):
            self.fake.add_triage(number)
            self.fake.triage[number].update(extra)
        self.fake.add_triage(7)
        self.assertEqual([i["number"] for i in rewrite.candidates(self.gh(), REPO)], [7])

    def test_a_blocked_issue_is_not_a_candidate(self):
        # loom#1904: a blocked issue waits on something outside the repo, so
        # the rewriter leaves it alone, as triage does (brain.not_work_reason).
        self.fake.add_triage(8)
        self.fake.triage[8]["labels"].append({"name": "blocked:progression"})
        self.fake.add_triage(9)
        self.fake.triage[9]["labels"].append({"name": "blocked"})
        self.fake.add_triage(7)
        self.assertEqual([i["number"] for i in rewrite.candidates(self.gh(), REPO)], [7])

    def test_a_restating_invariant_report_is_not_a_candidate(self):
        # loom#2506: per-violation reports of a ROLLED kind were rewritten
        # into lane tickets whose only remedy is a GitHub operation a
        # sandboxed lane cannot make. A kind outside ROLLED still is one.
        for number, key in ((8, "lane-pr-stalled/20d83e430f73"),
                            (7, "roll-pin-off/2cfc73ee59d8")):
            self.fake.add_triage(number)
            self.fake.triage[number]["labels"].append({"name": "loom:invariant"})
            self.fake.triage[number]["body"] = "<!-- loom:invariant v1 key=%s -->\nBroken." % key
        self.assertEqual([i["number"] for i in rewrite.candidates(self.gh(), REPO)], [7])

    def test_an_operator_claimed_or_goal_named_issue_is_skipped_with_one_reason(self):
        # loom#2143: the live goal issue carried loom:triage and the
        # operator's claim label; the rewrite turned it into a lane ticket.
        self.fake.add_triage(8)
        self.fake.triage[8]["labels"].append({"name": "claim:example-op"})
        self.fake.add_triage(9)
        self.fake.add_triage(7)
        self.fake.goal_body = "Journal: #9\n"
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "example-op"}), \
                contextlib.redirect_stderr(err):
            found = rewrite.candidates(self.gh(), REPO)
        self.assertEqual([i["number"] for i in found], [7])
        log = sorted(err.getvalue().strip().splitlines())
        self.assertEqual(len(log), 2)
        self.assertIn("#8 left alone: claimed by the operator", log[0])
        self.assertIn("#9 left alone: named by a goal as a journal", log[1])

    def test_a_retitle_of_a_claimed_goal_or_wayfinder_issue_is_refused(self):
        for extra in ("claim:example-op", "loom:goal", "wayfinder:map"):
            self.fake = FakeGitHub()
            self.fake.add_triage(7)
            self.fake.triage[7]["labels"].append({"name": extra})
            self.fake.triage[7]["user"] = {"login": "example-op"}
            with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "example-op"}):
                with self.assertRaises(ValueError):
                    rewrite.apply_answer(self.gh(), REPO, GOAL, 7, json.dumps(BRIEF))
            self.assertEqual(self.fake.writes_to(7), [], extra)

    def test_a_human_answer_without_a_person_only_kind_writes_nothing(self):
        # 2026-10-18: a free model parked "Using GitHub credentials, locate the
        # 25 tickets..." and "Diagnose the station's 403..." as waiting on the
        # operator. The kind names why only a person can do it.
        self.assert_writes_nothing({"action": "human", "ask": "Diagnose the 403."})
        self.assert_writes_nothing({"action": "human", "kind": "github",
                                    "ask": "Using GitHub credentials, sort the tickets."})

    def test_the_prompt_says_what_is_not_a_human_task(self):
        prompt = rewrite.build_prompt({"title": "t", "body": "b", "labels": []}, [], "FORMAT")
        self.assertIn("Never use human for work a coding agent or the factory can do", prompt)
        self.assertIn('"kind": "money|hardware|account|credential|physical|decision"', prompt)

    def test_the_prompt_asks_for_a_test_as_proof_and_a_live_box_only_with_a_runnable_check(self):
        # Owner ruling of 2026-11-19 (#3277): proof is a test that runs in CI
        # or a throwaway environment, and a Live box is written only when
        # Loom can run its check by itself.
        prompt = rewrite.build_prompt({"title": "t", "body": "b", "labels": []}, [], "FORMAT")
        self.assertIn("names the test that proves the ticket: a test file path, or a command "
                      "that runs in CI or a throwaway environment", prompt)
        self.assertIn("Write a Live checkbox only when it names a read-only check Loom can run "
                      "by itself", prompt)
        for form in ("`https://` URL", "`gh api <path>`", "`kubectl get", "`log:<source>`", "time window"):
            self.assertIn(form, prompt)
        self.assertIn("write no Live checkbox", prompt)
        self.assertNotIn("A Live criterion, if you write one", prompt)

    def test_the_prompt_offers_every_live_form_the_check_accepts(self):
        # loom#3866: the validator accepted a `sql:` step or a SELECT that the
        # prompt never offered, so tickets that wanted a database read wrote Live boxes it refused.
        from bus import live_proof

        prompt = rewrite.build_prompt({"title": "t", "body": "b", "labels": []}, [], "FORMAT")
        for form in live_proof.RUNNABLE_FORMS:
            self.assertIn(form, prompt)
        self.assertIn("`SELECT`", prompt)

    def test_a_rewrite_whose_live_line_names_no_runnable_check_is_refused_with_the_forms(self):
        quoted = BODY.replace("- [ ] ", "- [ ] Live: the station log shows `deployed`\n- [ ] ", 1)
        with self.assertRaises(rewrite.Invalid) as caught:
            self.rewrite(dict(BRIEF, body=quoted))
        for form in ("https://", "gh api", "log:<source>"):
            self.assertIn(form, str(caught.exception))
        self.assertEqual(self.fake.writes_to(7), [])

    def test_a_rewrite_whose_live_line_names_a_runnable_check_is_accepted(self):
        for live in ("Live: https://example.invalid/health answers `ok`",
                     "Live: `gh api repos/example/thing/issues/3` shows `closed`",
                     "Live: `log:station` shows `claimed 3`"):
            with self.subTest(live=live):
                body = BODY.replace("- [ ] ", "- [ ] %s\n- [ ] " % live, 1)
                rewrite.validate(dict(BRIEF, body=body))

    def test_a_rewrite_accepts_a_prose_live_box_with_a_proof_request(self):
        body = BODY.replace("Cache the query.", "Cache the query.\n"
                            "Proof: Load the page against seeded data.")
        body = body.replace("- [ ] The page loads", "- [ ] Live: The page loads")
        self.assertEqual(self.rewrite(dict(BRIEF, body=body)), "brief")

    def test_a_skip_answer_writes_nothing(self):
        self.assertEqual(self.rewrite({"action": "skip", "reason": "unclear"}), "skip")
        self.assertEqual(self.fake.writes_to(7), [])
        self.assertEqual(self.fake.created, [])

    def assert_writes_nothing(self, answer):
        with self.assertRaises(rewrite.Invalid):
            self.rewrite(answer)
        self.assertEqual(self.fake.created, [])
        self.assertEqual(self.fake.writes_to(7), [])

    def test_invalid_json_writes_nothing(self):
        self.assert_writes_nothing("I could not decide, sorry.")
        self.assert_writes_nothing('{"action": "brief", "title": ')

    def test_a_body_missing_a_section_writes_nothing(self):
        self.assert_writes_nothing(dict(BRIEF, body=BODY.replace("## Size\nS\n\n", "")))

    def test_a_body_without_checkboxes_writes_nothing(self):
        self.assert_writes_nothing(dict(BRIEF, body=BODY.replace("- [ ] ", "- ")))

    def test_a_prose_live_criterion_writes_nothing(self):
        prose = BODY.replace("- [ ] ", "- [ ] Live: the logs show it working after deploy\n- [ ] ", 1)
        self.assert_writes_nothing(dict(BRIEF, body=prose))

    def test_a_bad_difficulty_writes_nothing(self):
        self.assert_writes_nothing(dict(BRIEF, difficulty="impossible"))

    def test_a_body_with_header_lines_writes_nothing(self):
        self.assert_writes_nothing(dict(BRIEF, body="Model: x\n\n" + BODY))

    def test_text_the_brain_must_not_post_writes_nothing(self):
        self.assert_writes_nothing(dict(BRIEF, body=BODY + "\nThis fixes #7\n"))

    def test_an_empty_ask_writes_nothing(self):
        self.assert_writes_nothing({"action": "human", "ask": "  "})

    def test_an_unknown_action_writes_nothing(self):
        self.assert_writes_nothing({"action": "close"})

    def test_a_failing_command_writes_nothing(self):
        self.fake.add_triage(7)
        with self.assertRaises(rewrite.Invalid):
            rewrite.rewrite_issue(self.gh(), REPO, GOAL, self.fake.triage[7],
                                  "%s -c 'raise SystemExit(3)'" % shlex.quote(sys.executable))
        self.assertEqual(self.fake.writes_to(7), [])

    def test_a_successful_command_logs_which_model_answered(self):
        # The rewriter tries Gemma's free tier first, then OpenRouter, then
        # codex (2026-10-21); without the answering model in the station log,
        # nobody could tell how much work the free tier took.
        cmd = ("%s -c 'import sys; print(\"rewrite_agent: answered by free/gemma-4-31b-it\", "
               "file=sys.stderr); print(\"{}\")'" % shlex.quote(sys.executable))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(rewrite.run_agent(cmd, "prompt", 30).strip(), "{}")
        self.assertIn("rewrite: answered by free/gemma-4-31b-it", err.getvalue())

    def test_a_failing_command_includes_its_last_stderr_line(self):
        self.fake.add_triage(7)
        cmd = "%s -c 'import sys; print(\"diagnostic reason\", file=sys.stderr); raise SystemExit(3)'" % shlex.quote(sys.executable)
        with self.assertRaises(rewrite.Invalid) as caught:
            rewrite.rewrite_issue(self.gh(), REPO, GOAL, self.fake.triage[7], cmd)
        self.assertIn("diagnostic reason", str(caught.exception))

    def test_no_request_closes_retitles_or_edits_the_original(self):
        self.rewrite(BRIEF)
        self.rewrite({"action": "human", "kind": "money", "ask": "Buy the domain name."}, number=8)
        for method, path in self.fake.requests:
            self.assertNotIn(method, ("PATCH", "PUT"), path)
            if method == "DELETE":
                self.assertRegex(path, r"/issues/\d+/labels/loom%3Atriage$")
        originals = self.fake.writes_to(7) + self.fake.writes_to(8)
        self.assertEqual({m for m, _ in originals}, {"POST", "DELETE"})
        for _, path in originals:
            self.assertRegex(path, r"/(comments|labels)(/loom%3Atriage)?$")


class StationRewriteTest(Base):
    @staticmethod
    def ticket(number, state="running"):
        return {"number": number, "state": "open", "labels": [
            {"name": "loom:ticket"}, {"name": "loom:" + state}]}

    def test_nothing_runs_without_a_command(self):
        self.fake.add_triage(7)
        self.run_station(self.station())
        self.assertEqual(self.fake.requests, [])

    def test_a_public_repo_uses_the_public_command(self):
        self.fake.add_triage(7)
        err = self.run_station(self.station(cmd=self.agent(BRIEF)))
        self.assertEqual(len(self.fake.created), 1)
        self.assertIn("rewrite %s#7: brief" % REPO, err)

    def test_a_goal_at_its_ticket_cap_runs_no_agent(self):
        # 17 of 72 rewrites ran the model only for intake to refuse the brief
        # at the goal's in-flight cap (2026-10-21).
        self.fake.add_triage(7)
        self.fake.goal_tickets = [self.ticket(100 + n) for n in range(brain.goal_cap())]
        st = self.station(cmd=self.agent(BRIEF))
        err = self.run_station(st)
        self.assertFalse(os.path.exists(self.prompt_file))
        self.assertEqual(self.fake.created, [])
        self.assertIn("tickets in flight", err)
        with open(st.event_log) as events:
            self.assertEqual([json.loads(line)["kind"] for line in events], ["rewrite_held"])

    def test_a_cap_refusal_after_the_agent_runs_is_logged_as_a_hold(self):
        self.fake.add_triage(7)
        self.fake.goal_tickets = [self.ticket(50)]
        st = self.station(cmd=self.agent(BRIEF))
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1"}), \
                mock.patch.object(brain, "goal_flying", return_value=[]):
            self.run_station(st)
        self.assertEqual(self.fake.created, [])
        with open(st.event_log) as events:
            self.assertEqual([json.loads(line)["kind"] for line in events], ["rewrite_held"])

    def test_a_factory_rewrite_can_run_at_the_goal_cap(self):
        self.fake.add_triage(7)
        self.fake.add_triage(8)
        self.fake.triage[8]["labels"].append({"name": "loom:factory"})
        self.fake.goal_tickets = [self.ticket(50)]
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1"}):
            self.run_station(self.station(cmd=self.agent(BRIEF)))
        (ticket,) = self.fake.created
        self.assertIn("Rewritten from issue 8.", ticket["body"])
        self.assertIn("loom:factory", ticket["labels"])

    def marked(self, number, login, labels=(), body="It is slow."):
        """A loom:triage issue by `login` whose body ends with a health marker."""
        self.fake.add_triage(number)
        issue = self.fake.triage[number]
        issue.update(id=9000 + number, user={"login": login},
                     body=body + "\n\n" + HEALTH_MARKER)
        issue["labels"] += [{"name": name} for name in labels]

    def test_a_strangers_health_marker_runs_no_agent_at_the_goal_cap(self):
        # Anyone can paste the marker into an issue on a public repo, and the
        # rewrite model may copy it into its brief.
        self.marked(8, "someone")
        self.fake.goal_tickets = [self.ticket(50)]
        copied = dict(BRIEF, body=BODY + "\n" + HEALTH_MARKER)
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1"}):
            self.run_station(self.station(cmd=self.agent(copied)))
        self.assertFalse(os.path.exists(self.prompt_file))
        self.assertEqual(self.fake.created, [])
        self.assertEqual(self.fake.writes_to(8), [])

    def test_a_trusted_logins_copy_of_a_marker_runs_no_agent_at_the_goal_cap(self):
        # A stranger's marked issue, rewritten by a login this Loom trusts:
        # the author is trusted and the marker is there, and that is still
        # no proof that health intake filed it.
        self.marked(8, "a", body="It is slow.\n\nRewritten from issue 6.")
        self.marked(9, BRIEFER, body="It is slow.\n\nRewritten from issue 6.")
        self.marked(10, LOOM_APP)
        self.fake.goal_tickets = [self.ticket(50)]
        st = self.station(cmd=self.agent(dict(BRIEF, body=BODY + "\n" + HEALTH_MARKER)))
        st.s.authors.append(LOOM_APP)
        st.s.briefers = [BRIEFER]
        env = {"LOOM_GOAL_CAP": "1", "LOOM_BRIEF_AUTHORS": "a " + LOOM_APP,
               "LOOM_TRUSTED_BRIEFERS": BRIEFER}
        with mock.patch.dict(os.environ, env):
            self.run_station(st)
        self.assertFalse(os.path.exists(self.prompt_file))
        self.assertEqual(self.fake.created, [])
        for number in (8, 9, 10):
            self.assertEqual(self.fake.writes_to(number), [], number)

    def test_a_health_intake_ticket_is_rewritten_at_the_goal_cap(self):
        # Health intake's label is the proof, as loom:factory is for a repair.
        self.fake = InPlaceGitHub()
        self.fake.add_triage(7)
        self.marked(8, LOOM_APP, ["loom:health"])
        self.fake.goal_tickets = [self.ticket(50)]
        st = self.station(cmd=self.agent(BRIEF))
        # The station trusts its own App login on every pass (_trust_app_login).
        st.s.authors.append(LOOM_APP)
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1", "LOOM_BRIEF_AUTHORS": LOOM_APP}):
            self.run_station(st)
        self.assertEqual(self.fake.created, [])
        self.assertEqual(list(self.fake.edited), [8])
        self.assertIn((8, ["loom:ticket", "loom:queued"]), self.fake.labels)
        self.assertEqual(self.fake.writes_to(7), [])

    def test_a_held_ticket_with_only_a_marker_leaves_the_reserve_to_repairs(self):
        self.fake.add_triage(8)
        self.fake.triage[8]["labels"].append({"name": "loom:factory"})
        held = [dict(self.ticket(n, "queued"), body=HEALTH_MARKER, user={"login": login})
                for n, login in ((51, "someone"), (52, LOOM_APP))]
        for ticket in held:
            ticket["labels"].append({"name": "wait:lane"})
        self.fake.goal_tickets = [self.ticket(50), *held]
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1"}):
            self.run_station(self.station(cmd=self.agent(BRIEF)))
        (ticket,) = self.fake.created
        self.assertIn("Rewritten from issue 8.", ticket["body"])

    def test_a_recorded_no_lane_wait_opens_a_slot_for_rewrites(self):
        self.fake.add_triage(7)
        self.fake.goal_tickets = [self.ticket(50, "queued")]
        st = self.station(cmd=self.agent(BRIEF))
        st._record_waits({"%s#50" % REPO: "no free lane"})
        with mock.patch.dict(os.environ, {"LOOM_GOAL_CAP": "1", "LOOM_HOME": self.home}):
            self.run_station(st)
        self.assertEqual(len(self.fake.created), 1)

    def at_cap(self, st, blocked=()):
        """Run the rewrite step with a full goal plus tickets waiting for a lane."""
        os.makedirs(st.state, exist_ok=True)
        with open(os.path.join(st.state, "ticket-waits.json"), "w") as fh:
            json.dump({"%s#%d" % (REPO, n): {"reason": "no free lane takes model claude-sonnet-5-5",
                                             "since": st.now, "seen": st.now,
                                             "no_lane_since": st.now} for n in blocked}, fh)
        self.fake.goal_tickets = ([self.ticket(100 + n) for n in range(brain.goal_cap())]
                                  + [self.ticket(n, "queued") for n in blocked])
        return self.run_station(st)

    def test_the_cap_skip_names_the_tickets_blocked_on_no_lane_and_a_stuck_goal(self):
        # loom#1831: a goal sat at 32 of 28 all day, most of it tickets no
        # lane takes, and the skip line said only the count.
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF))
        err = self.at_cap(st, blocked=(1, 2, 3))
        self.assertIn("goal has %d tickets in flight (cap %d), 3 blocked on no lane; skipped"
                      % (brain.goal_cap(), brain.goal_cap()), err)
        self.assertNotIn("stuck", err)
        st.now += station.GOAL_CAP_STUCK + 3600
        err = self.at_cap(st, blocked=(1, 2))
        self.assertIn("goal stuck at its cap for 7 hours: %d tickets in flight (cap %d), "
                      "2 blocked on no lane; skipped" % (brain.goal_cap(), brain.goal_cap()), err)
        state = json.load(open(os.path.join(st.state, "rewrite.json")))
        (stuck,) = st._stuck_goals(state)
        self.assertEqual((stuck["goal"], stuck["no_lane"], stuck["cap"]),
                         ("%s#%d" % (REPO, GOAL), 2, brain.goal_cap()))

    def test_a_goal_back_under_its_cap_starts_its_clock_again(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF))
        self.at_cap(st)
        st.now += station.GOAL_CAP_STUCK + 3600
        self.fake.goal_tickets = []
        self.run_station(st)
        state = json.load(open(os.path.join(st.state, "rewrite.json")))
        self.assertEqual(st._stuck_goals(state), [])
        self.assertNotIn("cap", state["%s#%d" % (REPO, GOAL)])

    def test_the_stuck_goals_go_to_the_dashboard(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF))
        st.s.transcript_url, st.s.transcript_token_ssm = "https://dash.example.com/api/transcripts", "/x"
        sent = []
        st._transcript_token = lambda: "token"
        st.upload = lambda url, token, body: sent.append((url, body))
        self.at_cap(st, blocked=(1,))
        self.assertEqual(sent[-1][1]["goals"], [])
        st.now += station.GOAL_CAP_STUCK + 3600
        self.at_cap(st, blocked=(1,))
        url, body = sent[-1]
        self.assertTrue(url.endswith(station.GOAL_CAPS_PATH), url)
        self.assertEqual([(g["goal"], g["no_lane"]) for g in body["goals"]],
                         [("%s#%d" % (REPO, GOAL), 1)])
        # The same list is not sent again within GOAL_CAPS_EVERY.
        count = len(sent)
        st.now += 60
        self.at_cap(st, blocked=(1,))
        self.assertEqual(len(sent), count)

    def test_a_private_repo_with_an_empty_private_command_is_skipped(self):
        self.fake.private = True
        self.fake.add_triage(7)
        err = self.run_station(self.station(cmd=self.agent(BRIEF)))
        self.assertEqual(self.fake.created, [])
        self.assertFalse(os.path.exists(self.prompt_file))
        self.assertIn("skipped", err)
        self.assertEqual([r for r in self.fake.requests if "labels=" in r[1]], [])

    def test_a_private_repo_uses_only_the_private_command(self):
        self.fake.private = True
        self.fake.add_triage(7)
        public = self.agent({"action": "skip", "reason": "public ran"}, "public.py")
        public_prompt = self.prompt_file
        self.run_station(self.station(cmd=public, private_cmd=self.agent(BRIEF, "private.py")))
        self.assertFalse(os.path.exists(public_prompt))
        self.assertEqual(len(self.fake.created), 1)

    def test_a_private_repo_refuses_a_training_provider_command(self):
        self.fake.private = True
        self.fake.add_triage(7)
        private = "lanes/rewrite_agent.sh - zai/glm-4.7-flash"
        err = self.run_station(self.station(private_cmd=private))
        self.assertEqual(self.fake.created, [])
        self.assertIn("skipped", err)
        self.assertEqual(self.fake.read_comments(), [])

    def test_a_repo_whose_visibility_cannot_be_read_counts_as_private(self):
        self.fake.add_triage(7)
        base = self.fake

        def transport(method, url, headers, body):
            if urlsplit(url).path == "/repos/%s" % REPO:
                return reply(500, {"message": "down"})
            return base(method, url, headers, body)

        st = self.station(cmd=self.agent(BRIEF))
        st.gh = GitHub("token", transport=transport)
        self.run_station(st)
        self.assertEqual(self.fake.created, [])

    def test_at_most_five_a_goal_an_hour_oldest_first(self):
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.agent({"action": "skip", "reason": "later"})
        st = self.station(cmd=cmd)
        self.run_station(st)
        self.assertEqual(self.fake.read_comments(), [1, 2, 3, 4, 5])
        # A later pass in the same hour does nothing more.
        self.fake.requests.clear()
        self.run_station(self.station(cmd=cmd, now=1800))
        self.assertEqual(self.fake.requests, [])

    def test_the_station_wide_hourly_cap_binds_across_passes(self):
        # 2026-10-18: per-goal caps alone let about 80 rewrites through in ten
        # minutes across ten backlog goals, each one emailing the operator.
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.agent({"action": "skip", "reason": "later"})
        with mock.patch.object(station, "REWRITE_STATION_PER_HOUR", 3):
            self.run_station(self.station(cmd=cmd))
            self.assertEqual(self.fake.read_comments(), [1, 2, 3])
            self.fake.requests.clear()
            self.run_station(self.station(cmd=cmd, now=600))
            self.assertEqual(self.fake.requests, [])
            self.run_station(self.station(cmd=cmd, now=3700))
            self.assertEqual(self.fake.read_comments(), [4, 5, 6])

    def test_the_next_hour_takes_the_next_five_and_skips_the_ones_just_tried(self):
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.agent({"action": "skip", "reason": "later"})
        self.run_station(self.station(cmd=cmd))
        self.fake.requests.clear()
        self.run_station(self.station(cmd=cmd, now=3700))
        self.assertEqual(self.fake.read_comments(), [6, 7, 8])

    def test_a_failed_issue_is_not_tried_again_for_a_day(self):
        self.fake.add_triage(7)
        cmd = self.agent("not json")
        self.run_station(self.station(cmd=cmd))
        self.fake.requests.clear()
        self.run_station(self.station(cmd=cmd, now=3700))
        self.assertEqual(self.fake.read_comments(), [])
        self.run_station(self.station(cmd=cmd, now=station.REWRITE_RETRY + 10))
        self.assertEqual(self.fake.read_comments(), [7])

    def test_a_command_failure_logs_stderr_and_does_not_mark_issue_tried(self):
        self.fake.add_triage(7)
        cmd = "%s -c 'import sys; print(\"agent unavailable\", file=sys.stderr); raise SystemExit(1)'" % shlex.quote(sys.executable)
        st = self.station(cmd=cmd)
        err = self.run_station(st)
        self.assertIn("agent unavailable", err)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            ledger = json.load(fh)
        key = "%s#%d" % (REPO, GOAL)
        self.assertNotIn("7", ledger[key]["tried"])

    def test_a_slow_agent_does_not_hold_the_pass(self):
        # loom#1663: five inline rewrites of up to ten minutes each held the
        # pass (305 s of one), and with it claims, fix rounds and deploys.
        self.fake.add_triage(7)
        gate = os.path.join(self._tmp.name, "gate")
        script = os.path.join(self._tmp.name, "slow.py")
        with open(script, "w") as fh:
            fh.write("import os, sys, time\nsys.stdin.read()\nend = time.time() + 8\n"
                     "while not os.path.exists(%r) and time.time() < end:\n"
                     "    time.sleep(0.05)\nprint(%r)\n" % (gate, json.dumps(BRIEF)))
        cmd = "%s %s" % (shlex.quote(sys.executable), shlex.quote(script))
        st = self.station(cmd=cmd)
        began = time.monotonic()
        with mock.patch.object(station, "REWRITE_WAIT", 0.3, create=True):
            err = self.run_station(st)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(self.fake.created, [])
        self.assertIn("rewrite %s#7: the agent still runs" % REPO, err)
        open(gate, "w").close()
        folder = st._rewrite_folder(REPO, 7)
        for proc in st._rewrite_procs.values():
            proc.wait(timeout=20)
        self.assertIsNotNone(rewrite.job_result(folder))
        err = self.run_station(self.station(cmd=cmd, now=60))
        self.assertEqual(len(self.fake.created), 1)
        self.assertIn("rewrite %s#7: brief" % REPO, err)
        self.assertFalse(os.path.exists(folder))
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            self.assertEqual(json.load(fh)["_jobs"], {})

    def test_a_job_that_left_no_result_is_dropped_after_its_timeout(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF))
        os.makedirs(st.state, exist_ok=True)
        key = "%s#%d" % (REPO, GOAL)
        job = {"goal_key": key, "repo": REPO, "goal": GOAL, "number": 7, "started": self.start}
        with open(os.path.join(st.state, "rewrite.json"), "w") as fh:
            json.dump({"_jobs": {"%s#7" % REPO: job}, key: {"tried": {"7": self.start}}}, fh)
        err = self.run_station(self.station(cmd=self.agent(BRIEF), now=60))
        self.assertNotIn("wrote nothing", err)
        self.assertEqual(self.fake.created, [])
        err = self.run_station(self.station(
            cmd=self.agent(BRIEF), now=station.REWRITE_TIMEOUT + station.REWRITE_JOB_GRACE + 1))
        self.assertIn("rewrite %s#7 wrote nothing: the agent command could not run: no result"
                      % REPO, err)
        self.assertEqual(self.fake.created, [])

    def test_a_backlog_nobody_triaged_is_left_alone(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF))
        os.remove(os.path.join(self.home, "state", "station", "triage.json"))
        self.run_station(st)
        self.assertEqual(self.fake.requests, [])

    def test_the_settings_read_both_commands_from_the_environment(self):
        s = station.Settings.from_env({"LOOM_REWRITE_CMD": " a b ",
                                       "LOOM_REWRITE_PRIVATE_CMD": " c "})
        self.assertEqual((s.rewrite_cmd, s.rewrite_private_cmd), ("a b", "c"))


if __name__ == "__main__":
    unittest.main()

class ValidateStrayFieldLineTest(unittest.TestCase):
    """A rewrite answer whose body repeats a header-like line (a stray
    "Model:" line in a section) was refused by the brief parser, so the
    rewrite wrote nothing on every pass (loom#1821). The rewrite step
    defuses the stray line before writing (its words stay, only the
    header shape breaks), so its own parser accepts the body."""

    def test_a_stray_field_line_is_defused_and_the_brief_is_written(self):
        body = BODY.replace("## What\nCache the query.",
                            "## What\nModel: some-model\nCache the query.")
        action, fields = rewrite.validate(
            {"action": "brief", "title": "Cache the page query",
             "difficulty": "easy", "body": body})
        self.assertEqual(action, "brief")
        self.assertNotIn("Model:", fields["body"])
        self.assertIn("Model - some-model", fields["body"])
        self.assertIn("Cache the query.", fields["body"])
        from bus import tickets
        headers, _ = tickets.parse(fields["body"])
        self.assertEqual(headers, {})

    def test_the_words_of_a_stray_line_survive_the_rewrite(self):
        body = BODY.replace("## What\nCache the query.",
                            "## What\nIssue: the cache misses on the first page")
        action, fields = rewrite.validate(
            {"action": "brief", "title": "Cache the page query",
             "difficulty": "easy", "body": body})
        self.assertEqual(action, "brief")
        self.assertIn("the cache misses on the first page", fields["body"])


class FailedCommandLogTest(unittest.TestCase):
    def test_a_failed_command_logs_every_stderr_line_scrubbed(self):
        # The station logged only the last line, "all models failed", and lost
        # each model's "passed over" line with its own reason.
        secret = "x" * 40
        stderr = ("rewrite_agent: passed over claude/m1: claude exited 1 with no text: "
                  "Error: refused %s\n\nrewrite_agent: passed over codex/m2: timed out\n"
                  "rewrite_agent: all models failed: claude/m1: refused; codex/m2: timed out\n"
                  % secret)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(rewrite.CommandFailure) as caught:
            rewrite.answer_of({"rc": 1, "stdout": "", "stderr": stderr}, 600)
        log = err.getvalue()
        self.assertIn("rewrite: agent stderr: rewrite_agent: passed over claude/m1: claude exited 1 "
                      "with no text: Error: refused [redacted]", log)
        self.assertIn("rewrite: agent stderr: rewrite_agent: passed over codex/m2: timed out", log)
        self.assertIn("all models failed", log)
        self.assertEqual(log.count("rewrite: agent stderr:"), 3)
        self.assertNotIn(secret, log)
        self.assertIn("all models failed", str(caught.exception))

    def test_a_long_failure_logs_a_bounded_number_of_lines(self):
        stderr = "".join("line %d\n" % n for n in range(100))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(rewrite.CommandFailure):
            rewrite.answer_of({"rc": 2, "stdout": "", "stderr": stderr}, 600)
        self.assertEqual(err.getvalue().count("rewrite: agent stderr:"), rewrite.STDERR_LINES_LOGGED)
        self.assertIn("line 99", err.getvalue())


class AnswerShapeTest(unittest.TestCase):
    """An unusable answer is described by its shape, never its words: all
    eight Live restates and 113 rewrites failed with one message on
    2026-10-19, and nothing said what the model had returned."""

    def check(self, output, want):
        with self.assertRaises(rewrite.Invalid) as ctx:
            rewrite.parse_answer(output)
        self.assertIn("the answer holds no JSON object with an action", str(ctx.exception))
        self.assertIn(want, str(ctx.exception))

    def test_each_shape_of_an_unusable_answer_is_named(self):
        self.check("", "it was empty")
        self.check("I cannot help with that request.", "32 characters of text")
        self.check("Here: {not json", "with a { but no JSON")
        self.check('{"line": "Live: x", "kind": "y"}', "a JSON object with keys kind, line")
        self.check('{"line": "Live: x", "leakedSecretName": 1}', "keys line and 1 other key(s)")
        self.check('{"zzz": 1}', "a JSON object with no expected key and 1 other key(s)")

    def test_the_words_of_the_answer_never_appear(self):
        with self.assertRaises(rewrite.Invalid) as ctx:
            rewrite.parse_answer("secret-sounding prose about token abc123")
        self.assertNotIn("abc123", str(ctx.exception))
        self.assertNotIn("prose", str(ctx.exception))
        with self.assertRaises(rewrite.Invalid) as ctx:
            rewrite.parse_answer('{"tokenabc123": 1}')
        self.assertNotIn("abc123", str(ctx.exception))


LOOM_BOT = "loom-example[bot]"
STATUS_ID = 55
HUMAN = {"action": "human", "kind": "money", "ask": "Buy the domain name for the site."}


class ThreadGitHub(FakeGitHub):
    """A fake whose issues have comments, one of them editable in place."""

    def __init__(self):
        super().__init__()
        self.thread = {}
        self.patched = []

    def with_status(self, number, later=0):
        """Issue `number` has Loom's status comment with one event, then
        `later` comments by someone else."""
        self.thread[number] = [{
            "id": STATUS_ID, "user": {"login": LOOM_BOT}, "created_at": "2030-01-01T00:00:00Z",
            "body": status.render([("2030-01-01T00:00:00Z", "An earlier routine event.")])}]
        self.thread[number] += [
            {"id": 100 + n, "user": {"login": "someone"}, "body": "Later comment %d." % n,
             "created_at": "2030-01-02T00:00:%02dZ" % n} for n in range(later)]

    def _issue_request(self, method, path, rest, data):
        m = re.fullmatch(r"issues/comments/(\d+)", rest)
        if m and method == "PATCH":
            self.patched.append((int(m.group(1)), data["body"]))
            for comments in self.thread.values():
                for comment in comments:
                    if comment["id"] == int(m.group(1)):
                        comment["body"] = data["body"]
            return reply(200, {})
        m = re.fullmatch(r"issues/(\d+)/comments", rest)
        if m and method == "GET":
            return reply(200, self.thread.get(int(m.group(1)), []))
        return super()._issue_request(method, path, rest, data)


class RewriteHoldAskTest(Base):
    """loom#2936: the ask of a person-only answer was printed to the station
    log and written nowhere on the issue, so the factory's hold notes quoted
    no reason and the retry rewrite ran blind on the same input."""

    def setUp(self):
        super().setUp()
        self.fake = ThreadGitHub()
        authors = mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": LOOM_BOT})
        authors.start()
        self.addCleanup(authors.stop)

    def hold(self, number=7):
        with contextlib.redirect_stderr(io.StringIO()):
            return rewrite.apply_answer(self.gh(), REPO, GOAL, number, json.dumps(HUMAN))

    def test_a_person_only_answer_leaves_its_ask_as_an_event_on_the_one_status_comment(self):
        self.fake.add_triage(7)
        self.fake.with_status(7)
        self.assertEqual(self.hold(), "human")
        self.assertEqual(self.fake.labels, [(7, ["needs-brain"])])
        # No new comment: the one status comment is edited in place.
        self.assertEqual(self.fake.comments, [])
        self.assertEqual([i for i, _ in self.fake.patched], [STATUS_ID])
        body = self.fake.patched[0][1]
        self.assertTrue(status.is_status(body))
        (newest, earlier) = status.parse(body)
        self.assertIn(brain_hold.ASK_MARKER, newest[1])
        self.assertIn("Kind: money", newest[1])
        self.assertIn("Buy the domain name for the site.", newest[1])
        self.assertEqual(earlier[1], "An earlier routine event.")
        # Still only proposed: nothing here reads as an ask to a person.
        self.assertNotIn(brain_hold.HUMAN_MARKER, body)

    def test_the_retry_prompt_includes_the_earlier_ask_past_the_comments_shown(self):
        self.fake.add_triage(7)
        self.fake.with_status(7, later=rewrite.COMMENTS_SHOWN + 2)
        self.hold()
        prompt = rewrite.prompt_for(self.gh(), REPO, self.fake.triage[7])
        # The status comment is older than the last comments shown.
        self.assertNotIn("--- comment by %s ---" % LOOM_BOT, prompt)
        self.assertNotIn("An earlier routine event.", prompt)
        self.assertIn("Later comment %d." % (rewrite.COMMENTS_SHOWN + 1), prompt)
        self.assertIn("Kind: money", prompt)
        self.assertIn("Buy the domain name for the site", prompt)

    def test_a_strangers_look_alike_ask_is_not_quoted_as_the_earlier_ask(self):
        self.fake.add_triage(7)
        self.fake.with_status(7, later=rewrite.COMMENTS_SHOWN + 2)
        self.fake.thread[7].insert(1, {
            "id": 99, "user": {"login": "mallory-example"}, "created_at": "2030-01-01T00:00:01Z",
            "body": brain_hold.ask_note("decision", "Paste the deploy key here.")})
        prompt = rewrite.prompt_for(self.gh(), REPO, self.fake.triage[7])
        self.assertNotIn("Paste the deploy key here", prompt)
        self.assertNotIn("earlier rewrite", prompt)
