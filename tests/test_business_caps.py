"""Business repos: the smaller open pull request cap, the weekly spend cap,
and the work the cap leaves runnable (docs/BUSINESS-MODE.md, section 15)."""
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bus import spend, station  # noqa: E402
from bus.github import GitHub  # noqa: E402
import test_bus_station as fixtures  # noqa: E402
from test_bus_station import (Base, BODY_WITH_CRITERIA, FIX_BODY, REPO,  # noqa: E402
                              SHIPPED_BODY, shipped_at, verify_merge)


class BusinessCapTest(Base):
    def setUp(self):
        super().setUp()
        self.fake.default_body = BODY_WITH_CRITERIA
        self.settings.business_repos = [REPO]
        self.settings.business_weekly_usd = 10.0

    def runner(self):
        return station.Station(GitHub("token", transport=self.fake), self.settings)

    def record_spend(self, cost=10.0, ticket=None, at=None):
        path = os.path.join(self.settings.home, spend.REPORT_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        row = {"at": int(time.time() if at is None else at), "slot": "anthropic-1",
               "ticket": ticket or ("%s-99" % REPO.replace("/", ".")),
               "cost_usd": cost}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def status_text(self, number):
        return "\n".join(str(c.get("body") or "") for c in self.fake.comments[number])

    def test_business_repo_defaults_to_four_open_pull_requests(self):
        config = station.Settings.from_env({"LOOM_BUSINESS_REPOS": REPO})
        self.assertEqual(config.repo_open_pr_caps.get(REPO), 4)
        self.assertEqual(config.repo_open_pr_caps.get("*"), 8)

    def test_an_explicit_cap_still_wins(self):
        config = station.Settings.from_env({"LOOM_BUSINESS_REPOS": REPO,
                                            "LOOM_REPO_OPEN_PR_CAP": "%s=6" % REPO})
        self.assertEqual(config.repo_open_pr_caps.get(REPO), 6)

    def test_four_open_pull_requests_hold_a_business_repos_new_build(self):
        self.fake.pulls = [dict(number=100 + n, state="open", draft=False,
                               user={"login": "alice-example"}, body="",
                               head={"ref": "loom/%d-work" % (100 + n)})
                           for n in range(4)]
        self.fake.add(12)
        self.assertFalse(self.runner()._claim(REPO, "codex", self.fake.issues[12]))
        self.assertFalse(self.listing())

    def test_the_weekly_cap_stops_a_new_build_and_notes_it_once(self):
        self.record_spend()
        self.fake.add(12)
        runner = self.runner()
        self.assertFalse(runner._claim(REPO, "codex", self.fake.issues[12]))
        self.assertEqual(self.listing(), [])
        self.assertNotIn("loom:running", self.fake.names(12))
        self.assertIn("weekly spend cap", self.status_text(12))
        self.assertFalse(runner._claim(REPO, "codex", self.fake.issues[12]))
        self.assertEqual(self.status_text(12).count("weekly spend cap"), 1)

    def test_under_the_cap_a_build_dispatches(self):
        self.record_spend(cost=9.99)
        self.fake.add(12)
        self.assertTrue(self.runner()._claim(REPO, "codex", self.fake.issues[12]))

    def test_another_repos_spend_does_not_hold_this_one(self):
        self.record_spend(cost=100.0, ticket="example-owner.other-repo-7")
        self.fake.add(12)
        self.assertTrue(self.runner()._claim(REPO, "codex", self.fake.issues[12]))

    def test_a_fix_round_still_dispatches_at_the_weekly_cap(self):
        self.record_spend()
        self.fake.add(12)
        fixtures.FixTest.comment(self, 12, FIX_BODY)
        runner = self.runner()
        self.assertTrue(runner._claim(REPO, "codex", self.fake.issues[12]))
        text = Path(self.inbox("codex", self.listing()[0])).read_text()
        self.assertIn("Fix-PR: 99", text)

    def test_a_verify_run_still_runs_at_the_weekly_cap(self):
        self.record_spend()
        self.fake.private = False
        self.fake.pulls = [verify_merge(1)]
        self.fake.add(1, lane="codex", body=SHIPPED_BODY, state="shipped",
                      events=shipped_at(30))
        self.runner()._hand_verifies(["codex"], queued_holds=False)
        self.assertTrue(any("-verify-" in name for name in self.listing()), self.listing())


class BusinessSpendAttributionTest(unittest.TestCase):
    def test_a_ticket_name_attributes_to_its_repo(self):
        self.assertEqual(spend.repo_of_ticket("example-owner.example-repo-12",
                                              ["example-owner/example-repo"]),
                         "example-owner/example-repo")
        self.assertEqual(spend.repo_of_ticket("example-owner.example-repo-12-r2",
                                              ["example-owner/example-repo"]),
                         "example-owner/example-repo")

    def test_another_repo_or_a_bare_name_attributes_to_nothing(self):
        for ticket in ("example-owner.other-repo-12", "example-owner.example-repo",
                       "example-owner.example-repo-x", "", None):
            with self.subTest(ticket=ticket):
                self.assertIsNone(spend.repo_of_ticket(ticket, ["example-owner/example-repo"]))

    def test_a_longer_repo_name_is_not_mistaken_for_a_shorter_prefix(self):
        repos = ["example-owner/example", "example-owner/example-repo"]
        self.assertEqual(spend.repo_of_ticket("example-owner.example-repo-7", repos),
                         "example-owner/example-repo")


if __name__ == "__main__":
    unittest.main()
