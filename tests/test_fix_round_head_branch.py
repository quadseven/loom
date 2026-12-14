from shadow_env import setUpModule, tearDownModule  # noqa: F401
from tests.test_bus_station import HandBackTest
import bus.tickets as tickets


class TestFixRoundHeadBranch(HandBackTest):
    def test_a_non_loom_head_gets_no_fix_round(self):
        self.gh.pr["head"]["ref"] = "agy/12-fix"
        self.run_hand_back(checks=[("lint", "failed")])
        names = [x["name"] for x in self.gh.issue["labels"]]
        self.assertFalse(any(str(c.get("body") or "").startswith(tickets.FIX_MARKER)
                             for c in self.gh.comments))
        self.assertNotIn("loom:briefed", names)
        self.assertIn("loom:pr", names)

    def test_a_loom_head_still_gets_its_fix_round(self):
        self.run_hand_back(checks=[("lint", "failed")])
        names = [x["name"] for x in self.gh.issue["labels"]]
        self.assertTrue(any(str(c.get("body") or "").startswith(tickets.FIX_MARKER)
                            for c in self.gh.comments))
        self.assertIn("loom:briefed", names)


if __name__ == "__main__":
    import unittest
    unittest.main()
