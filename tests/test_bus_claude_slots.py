"""claude-2 is a second Claude subscription on its own slot: the station
claims for it, gives it work where claude takes work, and maps it back to
the claude runner."""
import unittest

from bus import factory, labels, station


class ClaudeSlotsTest(unittest.TestCase):
    def test_claude_2_is_a_lane_of_the_claude_runner(self):
        self.assertIn("claude-2", labels.LANES)
        self.assertEqual(labels.base_lane("claude-2"), "claude")
        self.assertIn("lane:claude-2", labels.LABELS)

    def test_claude_2_takes_work_where_claude_does(self):
        # A slot missing from LANE_ORDER or a rung beats available and idles.
        slots = [x for x in labels.LANES if labels.base_lane(x) == "claude"]
        self.assertEqual(slots, ["claude", "claude-2", "claude-3", "claude-4"])
        self.assertEqual(factory.CLAUDE, ("claude", "claude-2", "claude-3", "claude-4"))
        for slot in slots:
            self.assertIn(slot, factory.LANE_ORDER)
        order = factory.LANE_ORDER
        start = order.index("claude")
        self.assertEqual(order[start:start + 4], factory.CLAUDE)

    def test_the_ladder_rungs_still_name_claude_alone(self):
        # A ticket climbing the ladder stays on claude: claude-2 takes queued
        # work by LANE_ORDER only, so the rung behaviour the factory tests pin
        # (a one-lane rung at its limit waits or climbs) does not change.
        for model in ("claude-sonnet-5-5", "claude-opus-5-5"):
            rung = next(lanes for lanes, m in factory.LADDER if m == model)
            self.assertIn("claude", rung, model)
            for extra in factory.CLAUDE[1:]:
                self.assertNotIn(extra, rung, model)

    def test_the_extra_slots_run_the_claude_models_and_never_a_retry(self):
        for slot in factory.CLAUDE[1:]:
            self.assertEqual(labels.base_lane(slot), "claude")
            self.assertIn("lane:%s" % slot, labels.LABELS)
            self.assertTrue(station.lane_takes_model(slot, "claude-opus-5-5"), slot)
            self.assertFalse(station.lane_takes_model(slot, "gpt-6-luna"), slot)
            # claude is never chosen to retry: it spends a subscription.
            self.assertNotIn(slot, station.RETRY_ORDER)
            self.assertIn(slot, station.model_lanes("claude-opus-5-5"))
            self.assertIn(slot, station.model_lanes("claude-sonnet-5-5"))


if __name__ == "__main__":
    unittest.main()
