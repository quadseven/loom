"""The rewrite step runs from the due-step path (loom#3791).

A full turn of the step rotation took 3.6 to 12 hours on 2026-11-30, and
rewrite_triaged ran once a turn: it started at most five jobs and wrote their
answers only on its next run, a turn later. Finished jobs are now collected on
every pass and the step starts jobs once an hour from Station._run_due_steps,
under the same caps. A failing agent command backs off instead of taking a
slot on every run.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_bus_rewrite import BRIEF, GOAL, REPO, Base  # noqa: E402
from bus import station  # noqa: E402

KEY = "%s#%d" % (REPO, GOAL)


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
        # issues behind them were never tried.
        for n in range(1, 9):
            self.fake.add_triage(n, created="2030-01-%02dT00:00:00Z" % n)
        cmd = self.failing()
        self.run_station(self.station(cmd=cmd))
        self.assertEqual(self.fake.read_comments(), [1, 2, 3, 4, 5])
        self.fake.requests.clear()
        self.run_station(self.station(cmd=cmd, now=3700))
        self.assertEqual(self.fake.read_comments(), [6, 7, 8])
        self.fake.requests.clear()
        # Past the first backoff, and the hour of the second run, the first
        # five are tried again; the last three still wait.
        later = max(station.REWRITE_FAIL_BACKOFF, 3700 + 3600) + 60
        self.assertLess(later, 3700 + station.REWRITE_FAIL_BACKOFF)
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


if __name__ == "__main__":
    unittest.main()
