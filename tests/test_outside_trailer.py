"""Outside trailer commit-message check (loom#4009)."""
import unittest

from outside.trailer import check_message

OK = ("Fix a typo\n\nLonger body.\n\n"
      "Agent: freehand/model-a\n"
      "Task: TASK-003153\n"
      "Signed-off-by: A Person <1+someone@users.noreply.github.com>\n")


class OutsideTrailerTest(unittest.TestCase):
    def test_valid_message_returns_empty(self):
        self.assertEqual(check_message(OK), [])
        self.assertEqual(check_message(OK.replace("Task: TASK-003153", "Task: none")), [])

    def test_missing_signed_off_by(self):
        without = "Fix a typo\n\nLonger body.\n\nAgent: freehand/model-a\nTask: TASK-003153"
        self.assertEqual(check_message(without), ["trailer-missing"])

    def test_swapped_agent_and_task(self):
        swapped = ("Fix a typo\n\nLonger body.\n\n"
                   "Task: TASK-003153\n"
                   "Agent: freehand/model-a\n"
                   "Signed-off-by: A Person <1+someone@users.noreply.github.com>")
        self.assertEqual(check_message(swapped), ["trailer-order"])

    def test_trailing_text(self):
        self.assertEqual(check_message(OK + "thanks\n"), ["trailer-order"])

    def test_task_format(self):
        self.assertEqual(check_message(OK.replace("Task: TASK-003153", "Task: 3153")), ["task-format"])

    def test_agent_format(self):
        self.assertEqual(check_message(OK.replace("Agent: freehand/model-a", "Agent: freehand")), ["agent-format"])

    def test_signoff_format(self):
        without_email = ("Fix a typo\n\nLonger body.\n\n"
                         "Agent: freehand/model-a\n"
                         "Task: TASK-003153\n"
                         "Signed-off-by: A Person")
        self.assertEqual(check_message(without_email), ["signoff-format"])

    def test_signoff_rejects_whitespace_only_name(self):
        for bad_name in (" ", "  ", "\t", " \t "):
            msg = OK.replace("Signed-off-by: A Person ", f"Signed-off-by: {bad_name} ")
            with self.subTest(bad_name=bad_name):
                self.assertEqual(check_message(msg), ["signoff-format"])

    def test_signoff_accepts_single_character_name(self):
        msg = OK.replace("Signed-off-by: A Person ", "Signed-off-by: A ")
        self.assertEqual(check_message(msg), [])

    def test_agent_and_task_format(self):
        both = OK.replace("Agent: freehand/model-a", "Agent: x").replace("Task: TASK-003153", "Task: 1")
        self.assertEqual(check_message(both), ["agent-format", "task-format"])
