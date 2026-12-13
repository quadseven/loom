import unittest
from unittest.mock import MagicMock
from bus.station import Station
from bus.evidence_close import pulls_verdict

class TestMergedPullFactsReason(unittest.TestCase):
    def test_value_error_message(self):
        station = Station(MagicMock(), MagicMock())
        station._default_branch = MagicMock(return_value="main")
        station._pulls_for_facts = MagicMock(side_effect=ValueError("unreadable linked pull request"))
        
        _, _, error = station._merged_pull_facts("repo", {})
        self.assertEqual(error, "ValueError: unreadable linked pull request")

    def test_pulls_verdict_reason(self):
        verdict, why = pulls_verdict([], "ValueError: too many linked pull requests")
        self.assertEqual(why, "its pull requests could not be read (ValueError: too many linked pull requests)")

    def test_error_message_clipping(self):
        station = Station(MagicMock(), MagicMock())
        station._default_branch = MagicMock(return_value="main")
        long_msg = "A" * 500
        station._pulls_for_facts = MagicMock(side_effect=ValueError(long_msg))
        
        _, _, error = station._merged_pull_facts("repo", {})
        self.assertTrue(error.startswith("ValueError: "))
        # 120 chars for message, plus "ValueError: " (12 chars) = 132 max
        self.assertLessEqual(len(error), 132)

if __name__ == "__main__":
    unittest.main()
