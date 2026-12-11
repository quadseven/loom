import unittest
from bus import brain

class TestReparentedBody(unittest.TestCase):
    def test_the_goal_line_names_the_epic(self):
        self.assertEqual(brain._reparented_body("Why\n\nPart of #12", 12, 40), "Why\n\nPart of #40")
        self.assertEqual(brain._reparented_body("Why\n\nPart of #12  ", 12, 40), "Why\n\nPart of #40")

    def test_a_body_with_no_part_of_line_gets_one(self):
        self.assertEqual(brain._reparented_body("Why", 12, 40), "Why\n\nPart of #40\n")

    def test_a_longer_number_is_not_rewritten(self):
        self.assertEqual(
            brain._reparented_body("Why\n\nPart of #120", 12, 40),
            "Why\n\nPart of #120\n\nPart of #40\n"
        )
