"""A release from an incident hold keeps an operator session's claim (loom#2975)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_bus_station as base  # noqa: E402
from shadow_env import setUpModule, tearDownModule  # noqa: E402,F401

REPO, labeled = base.REPO, base.labeled


def claimed(login, when):
    event = labeled("claim:" + login, login)
    event["created_at"] = when
    return event


class ReleaseKeepsOperatorClaim(base.FactoryNoIncidentHoldTest):
    NOW = 1700000000.0
    BEFORE = "2023-11-14T18:00:00Z"
    AFTER = "2023-11-14T22:00:00Z"
    LANE_OPERATOR, SESSION_OPERATOR = base.AUTHORS

    def closed_hold(self):
        incident = "%s#99" % REPO
        self.held(at=self.NOW - 3 * 3600, lane="codex", incident=incident)
        self.fake.issues[12]["labels"].append({"name": "wait:incident"})
        self.fake.comments[12].append({"body": "Lane codex held: factory incident " + incident})
        self.fake.issues[99] = {"number": 99, "state": "closed", "closed_at": self.AFTER,
                                "body": base.station.INCIDENT_MARKER, "labels": []}

    def claim(self, login, when):
        self.fake.issues[12]["labels"].append({"name": "claim:" + login})
        self.fake.events[12].append(claimed(login, when))

    def test_a_claim_added_after_the_hold_began_is_kept_and_not_requeued(self):
        self.closed_hold()
        self.claim(self.SESSION_OPERATOR, self.AFTER)
        self.run_pass()
        self.run_pass()
        names = self.fake.names(12)
        self.assertIn("claim:" + self.SESSION_OPERATOR, names)
        self.assertNotIn("loom:queued", names)
        self.assertNotIn("%s#12" % REPO, self.held_entry() or {})
        self.assertEqual(self.status_boxes().count("operator session claimed"), 1)

    def test_a_claim_left_from_before_the_hold_is_stripped_as_before(self):
        self.closed_hold()
        self.claim(self.LANE_OPERATOR, self.BEFORE)
        # The session claim came and went during the hold. Only the lane's
        # claim remains on the issue when the incident closes.
        previous = claimed(self.SESSION_OPERATOR, self.AFTER)
        self.fake.events[12].extend([previous, dict(previous, event="unlabeled")])
        self.release(self.NOW)
        self.assertEqual(self.fake.names(12), ["loom:ticket", "loom:queued"])
        self.assertIn("back in the queue", self.status_boxes())


class DispatchKeepsOperatorClaim(base.Base):
    def test_the_lane_picks_unclaimed_work_past_each_operator_claim(self):
        logins = [*base.AUTHORS, "outside-operator"]
        for number, login in enumerate(logins, start=12):
            self.fake.add(number, body=base.BODY_WITH_CRITERIA)
            self.fake.issues[number]["labels"].append({"name": "claim:" + login})
        self.fake.add(15, body=base.BODY_WITH_CRITERIA)

        self.run_pass()

        self.assertEqual(self.listing(), ["example-owner.example-repo-15.md"])
        for number, login in enumerate(logins, start=12):
            self.assertIn("loom:briefed", self.fake.names(number))
            self.assertIn("claim:" + login, self.fake.names(number))

    def test_recovering_a_half_written_brief_respects_a_session_claim(self):
        self.fake.add(12, body=base.BODY_WITH_CRITERIA)
        claim = "claim:" + base.AUTHORS[0]
        self.fake.issues[12]["labels"].append({"name": claim})
        self.write(self.inbox("codex", "example-owner.example-repo-12.claiming"),
                   "Issue: %s#12\n" % REPO)

        self.run_pass()

        self.assertEqual(self.listing(), [])
        self.assertIn("loom:briefed", self.fake.names(12))
        self.assertIn(claim, self.fake.names(12))


if __name__ == "__main__":
    unittest.main()
