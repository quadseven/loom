"""The claim pass shares its request budget among the free lanes, so one lane
with many held tickets cannot leave the lanes after it with no brief
(loom#3210)."""
import contextlib
import io
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bus_station import BODY_WITH_CRITERIA, Base, REPO, GitHub, station


class ClaimBriefsTest(Base):
    def setUp(self):
        super().setUp()
        self.lanes = ("codex", "codex-2", "codex-3")
        for lane in self.lanes:
            self.heartbeat(lane)
        self.fake.default_body = BODY_WITH_CRITERIA
        for number, lane in enumerate(self.lanes, 12):
            self.fake.add(number, lane=lane)

    def claim(self, target):
        gh = GitHub("token", transport=self.fake, cache_dir=os.path.join(self.home, "etags"))
        gh.target = target
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            station.Station(gh, self.settings).claim_new()
        self.assertLessEqual(gh.counted, target // 2)
        return log.getvalue()

    def assert_briefs_written(self):
        for number, lane in enumerate(self.lanes, 12):
            self.assertIn("loom:running", self.fake.names(number))
            self.assertEqual(self.listing(lane), ["example-owner.example-repo-%d.md" % number])

    def test_idle_lanes_get_briefs_before_rewrite_reads_for_busy_lanes(self):
        self.heartbeat("codex-4")
        self.write(self.inbox("codex-4", "running.md"), "busy\n")
        for number in range(20, 90):
            self.fake.add(number, lane="codex-4")
            self.fake.issues[number]["labels"].append({"name": "loom:rewritten"})

        log = self.claim(120)

        self.assert_briefs_written()
        self.assertIn("3 ticket(s) claimed", log)
        busy_paths = {"/repos/%s/issues/%d/comments?per_page=100" % (REPO, n)
                      for n in range(20, 90)}
        self.assertTrue(busy_paths.isdisjoint(self.fake.paths("GET")))

    def test_a_long_comment_history_leaves_room_for_another_ticket_on_its_lane(self):
        self.fake.add(11, lane=self.lanes[0], created="2029-01-01T00:00:00Z")
        self.fake.comments[11] = [{"id": n, "body": "discussion"} for n in range(3000)]

        log = self.claim(120)

        self.assert_briefs_written()
        self.assertIn("loom:briefed", self.fake.names(11))
        self.assertIn("1 briefed ticket(s) left unclaimed for budget", log)
        prefix = "/repos/%s/issues/11/comments?" % REPO
        self.assertEqual(sum(path.startswith(prefix) for path in self.fake.paths("GET")), 4)

    def test_lanes_get_briefs_before_gate_checks_for_the_rest_of_the_queue(self):
        for number in range(20, 90):
            self.fake.add(number, lane=self.lanes[0],
                          body=BODY_WITH_CRITERIA + "\nPart of #%d\n" % (number + 100))

        self.claim(120)

        self.assert_briefs_written()

    def test_a_large_verification_read_leaves_room_for_idle_lanes(self):
        self.fake.add(20, state="shipped")
        self.fake.issues[20]["labels"].append({"name": "loom:rewritten"})
        self.fake.comments[20] = [{"id": n, "body": "discussion"} for n in range(10000)]

        log = self.claim(120)

        self.assert_briefs_written()
        self.assertIn("3 ticket(s) claimed", log)

    def test_deferred_comment_history_resumes_on_the_next_pass(self):
        self.fake.comments[12] = [{"id": n, "body": "discussion"} for n in range(500)]

        first = self.claim(120)
        self.assertIn("1 briefed ticket(s) left unclaimed for budget", first)
        self.assertEqual(self.listing(self.lanes[0]), [])
        self.fake.calls.clear()
        second = self.claim(120)

        self.assert_briefs_written()
        self.assertIn("0 briefed ticket(s) left unclaimed for budget", second)
        prefix = "/repos/%s/issues/12/comments?" % REPO
        self.assertEqual(sum(path.startswith(prefix) for path in self.fake.paths("GET")), 1)

    def test_a_live_runner_with_an_empty_inbox_is_busy(self):
        self.write(os.path.join(self.home, "run", self.lanes[0] + ".lock", "pid"),
                   str(os.getpid()))

        log = self.claim(120)

        self.assertIn("2 ticket(s) claimed", log)
        self.assertIn("loom:briefed", self.fake.names(12))
        self.assertEqual(self.listing(self.lanes[0]), [])


class ClaimIdleLanesTest(Base):
    def setUp(self):
        super().setUp()
        self.first, self.second = [l for l in station.LANES
                                   if l not in station.REMOTE_LANES][:2]
        for lane in (self.first, self.second):
            self.heartbeat(lane)
        self.fake.add(12, state="briefed")
        self.fake.comments[12] = [
            {"id": i, "body": "c%d" % i, "user": {"login": "alice-example"}}
            for i in range(10000)]
        self.fake.add(13, state="briefed")
        self.claimed = []

    def try_ticket(self, this, repo, lane, issue, free):
        if lane == self.first:
            # A lane that reads comments until the pass stops it.
            while True:
                this.gh.paginate("/repos/%s/issues/12/comments" % REPO)
        this.gh.paginate("/repos/%s/issues/13/comments" % REPO)
        self.claimed.append(lane)
        return True

    def run_claim(self):
        gh = GitHub("token", transport=self.fake)
        gh.target = 300
        st = station.Station(gh, self.settings)
        cands = {l: [(REPO, {"number": 12 + i, "labels": []})]
                 for i, l in enumerate((self.first, self.second))}
        err = io.StringIO()
        with mock.patch.object(station.Station, "_try_ticket",
                                  lambda this, *a: self.try_ticket(this, *a)), \
                mock.patch.object(station.Station, "_claim_candidates",
                                  lambda this, free: {l: cands[l] for l in free}), \
                mock.patch.object(station.Station, "_code_ready", lambda *a: True), \
                mock.patch.object(station.Station, "_hand_verifies", lambda *a: None), \
                mock.patch.object(station.Station, "_reserve_verify",
                                  lambda this, free: free), \
                mock.patch.object(station.Station, "_probe_incidents",
                                  lambda this, free: free), \
                mock.patch.object(station.Station, "_prioritize_verifies",
                                  lambda this, free: free), \
                mock.patch.object(station.Station, "_not_demoted",
                                  lambda this, free: free), \
                mock.patch.object(station.Station, "_release_dead_lane_runaways",
                                  lambda *a: None), \
                contextlib.redirect_stderr(err):
            st.claim_new()
        return err.getvalue()

    def test_a_lane_that_spends_its_slice_leaves_the_next_lane_a_turn(self):
        log = self.run_claim()
        self.assertEqual(self.claimed, [self.second])
        self.assertIn("1 briefed ticket(s) left unclaimed for budget", log)
