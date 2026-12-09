"""The rewrite step runs from the due-step path (loom#3791).

A full turn of the step rotation took 3.6 to 12 hours on 2026-11-30, and
rewrite_triaged ran once a turn: it started at most five jobs and wrote their
answers only on its next run, a turn later. Finished jobs are now collected on
every pass and the step starts jobs once an hour from Station._run_due_steps,
under the same caps. A failing agent command backs off instead of taking a
slot on every run, and one that fails across issues holds the repo's new
starts too (loom#3934).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_bus_rewrite import BRIEF, GOAL, REPO, Base  # noqa: E402
from bus import station  # noqa: E402

KEY = "%s#%d" % (REPO, GOAL)


def wait_results(st, numbers, limit=90):
    """The job runner writes result.json on real time, and a slow checkout
    mount can outlast the seconds these tests advance the fake clock; wait
    until each job has its result (or its folder was settled away), so the
    next pass reads a CommandFailure and not a no-result drop."""
    def done(number):
        folder = st._rewrite_folder(REPO, number)
        return (not os.path.exists(folder)
                or os.path.exists(os.path.join(folder, station.rewrite.JOB_RESULT)))
    deadline = time.time() + limit
    while time.time() < deadline and not all(done(n) for n in numbers):
        time.sleep(1)


class RewriteDueTest(Base):
    def due(self, st, paused=()):
        """Run the pass's due steps alone (the scorecard and sign-in probe
        are held out; they read nothing this test sets up)."""
        err = io.StringIO()
        with mock.patch.object(station.Station, "_tend_signin_due", lambda _s, _p: None), \
                mock.patch.object(station.scorecard.Scorecard, "due", lambda _s: False), \
                contextlib.redirect_stderr(err):
            st._run_due_steps(set(paused))
        return err.getvalue()

    def ledger(self, st):
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            return json.load(fh)

    def write_ledger(self, st, state):
        os.makedirs(st.state, exist_ok=True)
        with open(os.path.join(st.state, "rewrite.json"), "w") as fh:
            json.dump(state, fh)

    def finished_job(self, st, number, answer):
        """A job a rotation run started, whose command has since ended."""
        folder = st._rewrite_folder(REPO, number)
        os.makedirs(folder)
        with open(os.path.join(folder, "result.json"), "w") as fh:
            json.dump({"rc": 0, "stdout": json.dumps(answer), "stderr": ""}, fh)
        return {"goal_key": KEY, "repo": REPO, "goal": GOAL, "number": number,
                "started": self.start}

    def test_a_job_that_ends_between_rewrite_turns_is_written_on_the_next_pass(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF), now=60)
        # The step ran a minute ago, so it is not due: only the collect runs.
        self.write_ledger(st, {"_ran": self.start, "_station": [self.start],
                               "_jobs": {"%s#7" % REPO: self.finished_job(st, 7, BRIEF)},
                               KEY: {"runs": [self.start], "tried": {"7": self.start}}})
        err = self.due(st)
        self.assertEqual(len(self.fake.created), 1)
        self.assertIn("rewrite %s#7: brief" % REPO, err)
        self.assertEqual(self.ledger(st)["_jobs"], {})
        self.assertFalse(os.path.exists(st._rewrite_folder(REPO, 7)))
        self.assertFalse(os.path.exists(self.prompt_file), "no new job started")

    def test_the_collect_writes_at_most_a_pass_worth_of_answers(self):
        st = self.station(cmd=self.agent(BRIEF), now=60)
        jobs = {}
        for number in range(1, 9):
            self.fake.add_triage(number)
            jobs["%s#%d" % (REPO, number)] = self.finished_job(
                st, number, {"action": "skip", "reason": "later"})
        self.write_ledger(st, {"_ran": self.start, "_jobs": jobs})
        with mock.patch.object(station, "REWRITE_COLLECT_PER_PASS", 3):
            self.due(st)
        self.assertEqual(len(self.ledger(st)["_jobs"]), 5)

    def test_the_collect_waits_while_the_pass_is_deferred(self):
        self.fake.add_triage(7)
        st = self.station(cmd=self.agent(BRIEF), now=60)
        self.write_ledger(st, {"_ran": self.start,
                               "_jobs": {"%s#7" % REPO: self.finished_job(st, 7, BRIEF)}})
        # _run_due_steps returns at once when deferred; the collect checks
        # again before each answer it writes.
        err = io.StringIO()
        with mock.patch.object(station.Station, "_deferred", lambda _s: True), \
                contextlib.redirect_stderr(err):
            st.collect_rewrite_jobs()
        self.assertEqual(self.fake.created, [])
        self.assertIn("%s#7" % REPO, self.ledger(st)["_jobs"])

    def test_a_paused_rewrite_step_neither_collects_nor_starts(self):
        self.fake.add_triage(7)
        self.fake.add_triage(8)
        st = self.station(cmd=self.agent(BRIEF), now=60)
        self.write_ledger(st, {"_jobs": {"%s#7" % REPO: self.finished_job(st, 7, BRIEF)}})
        self.due(st, paused=("rewrite_triaged",))
        self.assertEqual(self.fake.requests, [])
        self.assertIn("%s#7" % REPO, self.ledger(st)["_jobs"])

    def test_the_step_starts_jobs_once_an_hour_has_passed_without_the_rotation(self):
        self.fake.add_triage(7)
        cmd = self.agent({"action": "skip", "reason": "later"})
        st = self.station(cmd=cmd)
        self.write_ledger(st, {"_ran": self.start - 600})
        err = self.due(st)
        self.assertEqual(self.fake.read_comments(), [], "not due within the hour")
        self.assertNotIn("due hourly", err)
        st = self.station(cmd=cmd)
        self.write_ledger(st, {"_ran": self.start - 3700})
        err = self.due(st)
        self.assertEqual(self.fake.read_comments(), [7])
        self.assertIn("step rewrite_triaged ran (due hourly)", err)
        self.assertEqual(self.ledger(st)["_ran"], st.now)

    def test_a_station_that_never_ran_the_step_starts_on_its_first_pass(self):
        self.fake.add_triage(7)
        self.due(self.station(cmd=self.agent({"action": "skip", "reason": "later"})))
        self.assertEqual(self.fake.read_comments(), [7])

    def test_no_agent_command_means_no_due_run_and_no_read(self):
        self.fake.add_triage(7)
        self.due(self.station())
        self.assertEqual(self.fake.requests, [])

    def test_the_hourly_cap_holds_across_the_due_path_and_the_rotation(self):
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.agent({"action": "skip", "reason": "later"})
        with mock.patch.object(station, "REWRITE_STATION_PER_HOUR", 3):
            self.due(self.station(cmd=cmd))
            self.assertEqual(self.fake.read_comments(), [1, 2, 3])
            self.fake.requests.clear()
            # The rotation comes round ten minutes later: the hour is spent.
            self.run_station(self.station(cmd=cmd, now=600))
            self.due(self.station(cmd=cmd, now=1200))
            self.assertEqual(self.fake.read_comments(), [])
            # The next hour, past the rotation's run at 600 too, the due path
            # starts the next three.
            self.due(self.station(cmd=cmd, now=4300))
            self.assertEqual(self.fake.read_comments(), [4, 5, 6])


class CommandFailureBackoffTest(Base):
    def failing(self):
        return ("%s -c 'import sys; print(\"agent unavailable\", file=sys.stderr); "
                "raise SystemExit(1)'" % shlex.quote(sys.executable))

    def test_a_failing_command_does_not_take_a_slot_every_run(self):
        # Five failing issues took all five slots of every run, and the
        # issues behind them were never tried. Now the burst holds the repo:
        # the next pass starts nothing, and only past the hold does the step
        # try again (loom#3934).
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.failing()
        st0 = self.station(cmd=cmd)
        err = self.run_station(st0)
        self.assertEqual(self.fake.read_comments(), [1, 2, 3, 4, 5])
        # The pass that starts the jobs waits a few seconds for them; the
        # failures land in this pass or the next, and the hold they set
        # stops the starts.
        wait_results(st0, range(1, 6))
        self.fake.requests.clear()
        st = self.station(cmd=cmd, now=3700)
        err += self.run_station(st)
        self.assertEqual(self.fake.read_comments(), [])
        self.assertIn("the agent command has failed for 5 issue(s)", err)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            held = json.load(fh)[KEY]["cmd_holds"][REPO]
        self.assertEqual(held["count"], 5)
        self.fake.requests.clear()
        # Past the hold its ladder set, and the hour of the second run, the
        # first five are tried again.
        later = held["until"] - self.start + 60
        self.assertGreater(later, 3700 + 3600)
        self.run_station(self.station(cmd=cmd, now=later))
        self.assertEqual(self.fake.read_comments(), [1, 2, 3, 4, 5])

    def test_the_backoff_grows_with_each_failure_and_stops_at_the_retry(self):
        self.fake.add_triage(7)
        cmd = self.failing()
        st = self.station(cmd=cmd)
        waits = []
        now = 0
        for _ in range(8):
            st = self.station(cmd=cmd, now=now)
            self.run_station(st)
            with open(os.path.join(st.state, "rewrite.json")) as fh:
                failed = json.load(fh)[KEY]["failed"]["7"]
            waits.append(failed["until"] - st.now)
            now = failed["until"] - self.start + 1
        self.assertEqual(waits[:3], [station.REWRITE_FAIL_BACKOFF,
                                     2 * station.REWRITE_FAIL_BACKOFF,
                                     4 * station.REWRITE_FAIL_BACKOFF])
        self.assertEqual(max(waits), station.REWRITE_RETRY)
        self.assertEqual(waits[-1], station.REWRITE_RETRY)

    def test_an_issue_in_its_backoff_is_not_started(self):
        self.fake.add_triage(7)
        cmd = self.failing()
        self.run_station(self.station(cmd=cmd))
        self.fake.requests.clear()
        self.run_station(self.station(cmd=cmd, now=station.REWRITE_FAIL_BACKOFF - 60))
        self.assertEqual(self.fake.read_comments(), [])

    def test_an_answer_clears_the_backoff(self):
        self.fake.add_triage(7)
        self.run_station(self.station(cmd=self.failing()))
        st = self.station(cmd=self.agent(BRIEF), now=station.REWRITE_FAIL_BACKOFF + 60)
        self.run_station(st)
        self.assertEqual(len(self.fake.created), 1)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            self.assertNotIn("7", json.load(fh)[KEY].get("failed", {}))

    def test_one_issue_failing_alone_sets_no_repo_hold(self):
        # The per-issue backoff is the whole answer to one failing issue: a
        # hold would stall every other issue of the repo for nothing. Round
        # after round of the same issue is still one distinct issue.
        self.fake.add_triage(7)
        cmd = self.failing()
        hour = station.REWRITE_FAIL_BACKOFF + 60
        for now in (0, hour, 2 * hour, 3 * hour):
            self.run_station(self.station(cmd=cmd, now=now))
        st = self.station(cmd=cmd, now=4 * hour)
        self.run_station(st)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            self.assertNotIn("cmd_holds", json.load(fh)[KEY])

    def test_a_second_distinct_failure_holds_the_repo_on_the_ladder(self):
        st = self.station(cmd=self.failing())
        rec: dict = {}
        st._rewrite_back_off(rec, 7)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            st._rewrite_cmd_hold(rec, REPO, 7)
            self.assertNotIn("cmd_holds", rec, "its own failure is not a second issue")
            # A second distinct issue inside the window holds the repo for
            # REWRITE_FAIL_BACKOFF, doubled per distinct failed issue.
            st._rewrite_back_off(rec, 8)
            st._rewrite_cmd_hold(rec, REPO, 8)
            self.assertEqual(rec["cmd_holds"][REPO],
                             {"count": 2, "until": st.now + station.REWRITE_FAIL_BACKOFF})
            self.assertIn("has failed for 2 issue(s)", err.getvalue())
            st._rewrite_back_off(rec, 9)
            st._rewrite_cmd_hold(rec, REPO, 9)
            self.assertEqual(rec["cmd_holds"][REPO],
                             {"count": 3, "until": st.now + 2 * station.REWRITE_FAIL_BACKOFF})
            # A wave that fails after the hold expired escalates by one
            # issue, and the ladder stops at REWRITE_RETRY.
            rec["failed"] = {}
            late = self.station(cmd=self.failing(), now=st.now + 3600)
            rec["cmd_holds"][REPO] = {"count": 2, "until": late.now - 60}
            late._rewrite_cmd_hold(rec, REPO, 11)
            self.assertEqual(rec["cmd_holds"][REPO],
                             {"count": 3, "until": late.now + 2 * station.REWRITE_FAIL_BACKOFF})
            rec["cmd_holds"][REPO] = {"count": 90, "until": late.now - 60}
            late._rewrite_cmd_hold(rec, REPO, 12)
            self.assertEqual(rec["cmd_holds"][REPO]["until"],
                             late.now + station.REWRITE_RETRY)
            # A live hold is never weakened by a later failure.
            rec["cmd_holds"][REPO] = {"count": 20, "until": late.now + 90000}
            rec["failed"] = {"13": {"count": 1, "until": late.now + 3600}}
            late._rewrite_cmd_hold(rec, REPO, 14)
            self.assertEqual(rec["cmd_holds"][REPO], {"count": 20, "until": late.now + 90000})

    def test_a_collected_answer_ends_the_hold(self):
        # The hold's release is the riskiest line of the fix (loom#3934): a
        # hold that never ends would stall the repo's intake for a day. Past
        # the hold the agent answers, the hold ends, and both issues start.
        for n in (7, 8):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        st0 = self.station(cmd=self.failing())
        err = self.run_station(st0)
        wait_results(st0, (7, 8))
        st = self.station(cmd=self.failing(), now=1000)
        err += self.run_station(st)
        self.assertIn("the agent command has failed for 2 issue(s)", err)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            held = json.load(fh)[KEY]["cmd_holds"][REPO]
        self.assertEqual(held["count"], 2)
        # Past the hold the agent answers; the collect that writes the
        # answers ends the hold.
        st = self.station(cmd=self.agent(BRIEF), now=held["until"] - self.start + 60)
        err = self.run_station(st)
        wait_results(st, (7, 8))
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            st.collect_rewrite_jobs()
        err += buf.getvalue()
        self.assertEqual(len(self.fake.created), 2)
        self.assertIn("its hold on new rewrites ends", err)
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            self.assertNotIn("cmd_holds", json.load(fh)[KEY])


# The station's real rewrite wrapper (lanes/rewrite_agent.sh) with a fake
# sandbox that keeps the process tree and a fake codex CLI: for the issue it
# is told is "Old issue 7" it holds 400 MB in a child process, for any other
# it answers at once.
WRAPPER = Path(__file__).resolve().parent.parent / "lanes" / "rewrite_agent.sh"
FAKE_SANDBOX = """#!/usr/bin/env bash
[ "$1" = -p ] || exit 2
shift 2
exec "$@"
"""
FAKE_CODEX = """#!/usr/bin/env bash
prompt="$(cat)"
case "$prompt" in
  *"Old issue 7"*) python3 -c 'import time; held = [b"x" * 1048576 for _ in range(400)]; time.sleep(90)' ;;
esac
printf '%s\\n' '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"skip\\",\\"reason\\":\\"fake\\"}"}}'
"""


class MemoryCapTest(Base):
    """A rewrite agent that runs away is stopped as one failed rewrite: the
    reason reaches the station's log line, the issue backs off, a sibling
    rewrite and the rest of the machine are untouched."""

    def setUp(self):
        super().setUp()
        self.bin = Path(self._tmp.name) / "bin"
        self.bin.mkdir()
        for name, body in (("sandbox-exec", FAKE_SANDBOX), ("codex", FAKE_CODEX)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        home = Path(self._tmp.name) / "home"
        home.mkdir()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(home), "LOOM_HOME": str(home / "loom"),
            "PATH": "%s:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin" % self.bin,
            "LOOM_REWRITE_MEM_GB": "0.15", "LOOM_AGENT_MEM_POLL": "1"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_runaway_rewrite_agent_fails_that_rewrite_with_the_cap_named_and_backs_off(self):
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; held = b'x' * (300 * 1048576); time.sleep(120)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.fake.add_triage(7)
        self.fake.add_triage(8)
        st = self.station(cmd="%s - codex/test-model" % shlex.quote(str(WRAPPER)))
        started = time.time()
        err = self.run_station(st)
        # A pass that started the jobs waits 10 seconds for them; a later
        # pass writes the answer of one that took longer.
        while time.time() - started < 60 and "_jobs" in self.ledger(st) and self.ledger(st)["_jobs"]:
            time.sleep(1)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                st.collect_rewrite_jobs()
            err += buf.getvalue()
        ledger = self.ledger(st)
        self.assertEqual(ledger["_jobs"], {}, err)
        self.assertRegex(err, r"rewrite %s#7 wrote nothing: the agent command exited 1: rewrite_agent: "
                              r"the rewrite agent's processes held \d+ MB, over the 153 MB cap "
                              r"\(LOOM_REWRITE_MEM_GB\)" % REPO)
        # Backed off like any failed command.
        failed = ledger[KEY]["failed"]
        self.assertEqual(failed["7"]["count"], 1)
        self.assertEqual(failed["7"]["until"], st.now + station.REWRITE_FAIL_BACKOFF)
        # The sibling job answered, and nothing outside the run was stopped.
        self.assertIn("rewrite %s#8: skip" % REPO, err)
        self.assertNotIn("8", failed)
        self.assertIsNone(other.poll(), "a process outside the run was stopped")
        self.assertEqual(os.listdir(os.path.join(st.state, station.REWRITE_JOBS_DIR)), [])

    def ledger(self, st):
        with open(os.path.join(st.state, "rewrite.json")) as fh:
            return json.load(fh)


if __name__ == "__main__":
    unittest.main()
