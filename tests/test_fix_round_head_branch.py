from shadow_env import setUpModule, tearDownModule  # noqa: F401
import unittest

import tests.test_bus_station as tbs

from tests.test_bus_station import HandBackTest
import bus.tickets as tickets


class _SetupOnly(HandBackTest):
    """Setup-only base: inherit setUp/run_hand_back but not the inherited tests."""

    pass


# Drop every inherited test_* method so the module only runs the two new ones.
for _name in [n for n in list(_SetupOnly.__dict__) if n.startswith("test_")]:
    delattr(_SetupOnly, _name)


class TestFixRoundHeadBranch(_SetupOnly):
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
        fix_comments = [c for c in self.gh.comments
                        if str(c.get("body") or "").startswith(tickets.FIX_MARKER)]
        self.assertEqual(len(fix_comments), 1)
        self.assertIn("loom:briefed", names)


if __name__ == "__main__":
    unittest.main()
