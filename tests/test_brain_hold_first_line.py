"""`_first_line` reads past a multi-line HTML comment at the top of a note."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bus import brain_hold


class FirstLineTest(unittest.TestCase):
    def test_a_multi_line_comment_before_the_text_is_skipped(self):
        self.assertEqual(
            brain_hold._first_line("<!--\nmarker: x\n-->\nThe real reason"),
            "The real reason",
        )
        self.assertEqual(brain_hold._first_line("<!-- a\nb -->\n## Why\nfoo"), "Why")

    def test_a_hold_note_opening_with_a_multi_line_marker_gives_its_text_as_the_reason(self):
        note = {
            "body": "<!-- loom:needs-brain\nstate: x\n-->\n"
            "Waiting on the deploy window to open.",
            "created_at": "2026-12-09T12:00:00Z",
        }
        at = brain_hold._ts("2026-12-09T12:00:00Z")
        self.assertEqual(
            brain_hold.reason([note], at, "needs-brain"),
            "Waiting on the deploy window to open.",
        )

    def test_one_line_comments_headings_and_quotes_keep_their_reading(self):
        note = {
            "body": "<!-- marker -->\nWaiting on the deploy window to open.",
            "created_at": "2026-12-09T12:00:00Z",
        }
        at = brain_hold._ts("2026-12-09T12:00:00Z")
        self.assertEqual(
            brain_hold.reason([note], at, "needs-brain"),
            "Waiting on the deploy window to open.",
        )
        self.assertEqual(brain_hold._first_line("<!-- one line --> Real"), "Real")
        self.assertEqual(brain_hold._first_line("## Why\nfoo"), "Why")
        self.assertEqual(brain_hold._first_line("> quoted `code` @me"), "quoted code me")
        self.assertEqual(brain_hold._first_line(""), "")


if __name__ == "__main__":
    unittest.main()
