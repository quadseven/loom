"""The claim pass leaves the step rotation room, and a due hourly step runs
ahead of the rotation (loom#3014): on 2026-11-11 claim_new spent about 1000
requests against a 500 target, the rotation then ran a step or two a pass,
and the hourly scorecard refresh went 4.5 hours without running."""
import contextlib
import io
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bus_station import Base, REPO, SHIPPED_BODY, GitHub, station
from bus import proof, scorecard
from bus.github import TargetReached


def spend_comments(this, free):
    """A claim read that would spend far more than the pass target: each call
    pages 100 requests of comments, and a call past the target carries over."""
    for _ in range(20):
        this.gh.paginate("/repos/%s/issues/12/comments" % REPO)
    return free


class ClaimBudgetTest(Base):
    def setUp(self):
        super().setUp()
        self.fake.add(12, state="briefed")
        self.fake.comments[12] = [
            {"id": i, "body": "c%d" % i, "user": {"login": "alice-example"}}
            for i in range(10000)]

    def rotation(self):
        path = os.path.join(self.home, "state", "station", station.STEP_ROTATION_FILE)
        with open(path) as fh:
            return json.load(fh)

    def seed_rotation(self, step):
        self.write(os.path.join(self.home, "state", "station", station.STEP_ROTATION_FILE),
                   json.dumps({"next": step}))

    def test_a_claim_pass_over_the_target_still_leaves_a_rotation_step(self):
        first = mock.Mock(__name__="roll_source_pins")
        err = io.StringIO()
        with mock.patch.object(station.Station, "_reserve_verify", spend_comments), \
                mock.patch.object(station.Station, "roll_source_pins", first), \
                contextlib.redirect_stderr(err):
            self.run_pass()
        first.assert_called()
        self.assertRegex(err.getvalue(), r"claim pass: \d+ of \d+ requests")

    def test_a_due_score_lanes_runs_though_the_rotation_stands_far_from_it(self):
        refresh = mock.Mock(__name__="score_lanes")
        self.seed_rotation(0)
        with mock.patch.object(station, "PASS_STEP_BUDGET", 0), \
                mock.patch.object(station.Station, "score_lanes", refresh):
            self.run_pass()
        refresh.assert_called_once()
        self.assertEqual(self.rotation()["next"], 1)

    def test_a_scorecard_refreshed_within_the_hour_is_not_run_ahead(self):
        refresh = mock.Mock(__name__="score_lanes")
        st = station.Station(GitHub("token", transport=self.fake), self.settings)
        card = scorecard.Scorecard(st.state, st.now)
        card.data["refreshed"] = st.now
        card.save()
        self.seed_rotation(0)
        with mock.patch.object(station, "PASS_STEP_BUDGET", 0), \
                mock.patch.object(station.Station, "score_lanes", refresh):
            self.run_pass()
        refresh.assert_not_called()


class IdleClaimBudgetTest(Base):
    def add_proven_ticket(self, number):
        self.fake.add(number, state="shipped", body=SHIPPED_BODY)
        self.fake.comments[number] = [{
            "body": proof.PROOF_MARKER + "\n```json\n{}\n```",
            "user": {"login": self.settings.authors[0]},
        }]

    def test_a_free_lane_with_only_proven_tickets_leaves_half_the_target(self):
        for number in range(10, 270):
            self.add_proven_ticket(number)
        # The separately scheduled missing-evidence scan already ran this hour.
        self.write(os.path.join(self.home, "state", "station", station.VERIFY_NOTE_FILE),
                   json.dumps({"_at": time.time() - 1}))
        err = io.StringIO()
        first = mock.Mock(__name__="roll_source_pins")
        with mock.patch.object(station.Station, "roll_source_pins", first), \
                contextlib.redirect_stderr(err):
            self.run_pass()
        line = next(line for line in err.getvalue().splitlines() if "claim pass:" in line)
        spent, target = map(int, re.search(r"claim pass: (\d+) of (\d+) requests", line).groups())
        self.assertLessEqual(spent, target // 2, line)
        self.assertIn("largest read: comments", line)
        self.assertEqual(self.listing(), [])
        self.assertEqual(first.call_count, 1, err.getvalue())

    def test_claim_log_names_its_largest_read_kind(self):
        gh = GitHub("token", transport=self.fake)
        self.add_proven_ticket(12)
        for _ in range(10):
            gh.paginate("/repos/%s/issues/12/events" % REPO)
        runner = station.Station(gh, self.settings)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner.claim_new()
        line = next(line for line in err.getvalue().splitlines() if "claim pass:" in line)
        self.assertRegex(line, r"\(issues list \d+, comments \d+\)")
        self.assertIn("largest read: issues list", line)
        self.assertNotIn("events", line)

    def test_proof_comments_and_their_issue_body_share_the_claim_target(self):
        for number in range(12, 16):
            self.add_proven_ticket(number)
        gh = GitHub("token", transport=self.fake, target=14)
        gh.status_in_body = True
        runner = station.Station(gh, self.settings)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(TargetReached):
            runner.claim_new()
        self.assertEqual(gh.counted, 7)
        self.assertEqual(gh.target, 14)
