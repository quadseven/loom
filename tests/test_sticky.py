"""The comments a lane edits in place: fix rounds and repeated failures."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import sticky  # noqa: E402

ROUNDS = "<!-- loom:lane-round v1 -->"
REPEAT = "<!-- loom:incident-repeat v1 -->"
TAIL = "<!-- loom:lane-log-tail v1 -->"


class RoundTests(unittest.TestCase):
    def test_two_rounds_leave_one_comment_listing_both_newest_first(self):
        first = sticky.merge_round(None, ROUNDS, "Lane a pushed 1 commit for: lint", "2030-01-01T10:00:00Z")
        second = sticky.merge_round(first, ROUNDS, "Lane b answered the review threads for: x",
                                    "2030-01-01T11:00:00Z")
        self.assertTrue(second.startswith(ROUNDS + "\n"))
        self.assertEqual(second.count(ROUNDS), 1)
        self.assertIn("### Round 1, 2030-01-01T10:00:00Z", second)
        self.assertIn("### Round 2, 2030-01-01T11:00:00Z", second)
        self.assertLess(second.index("Round 2"), second.index("Round 1"))
        self.assertIn("pushed 1 commit for: lint", second)
        self.assertIn("answered the review threads for: x", second)

    def test_old_rounds_fall_off_the_end_and_are_counted(self):
        body = None
        for n in range(sticky.MAX_ROUNDS + 3):
            body = sticky.merge_round(body, ROUNDS, "round text %d" % n, "t%d" % n)
        self.assertIn("### Round %d," % (sticky.MAX_ROUNDS + 3), body)
        self.assertNotIn("### Round 1,", body)
        self.assertIn("Earlier rounds not shown: 3.", body)
        self.assertEqual(body.count("<!-- loom:round "), sticky.MAX_ROUNDS)

    def test_the_comment_stays_under_the_size_bound(self):
        body = None
        for n in range(sticky.MAX_ROUNDS):
            body = sticky.merge_round(body, ROUNDS, "x" * 10000, "t%d" % n)
        self.assertLessEqual(len(body), sticky.MAX_BODY)
        self.assertIn("### Round %d," % sticky.MAX_ROUNDS, body)

    def test_entry_text_cannot_open_a_marker(self):
        body = sticky.merge_round(None, ROUNDS, "<!-- loom:round 99 -->\nhi", "t")
        self.assertEqual(body.count("<!-- loom:round "), 1)
        again = sticky.merge_round(body, ROUNDS, "next", "t2")
        self.assertIn("### Round 2,", again)


class RepeatTests(unittest.TestCase):
    def repeat(self, old, item, detail="the check is red", now="2030-01-01T10:00:00Z"):
        return sticky.merge_repeat(old, REPEAT, "Still failing", "Tickets seen", item, detail, now)

    def test_a_second_repeat_edits_the_count_and_keeps_the_first_time(self):
        first = self.repeat(None, "T001-a", now="2030-01-01T10:00:00Z")
        second = self.repeat(first, "T002-b", now="2030-01-01T11:00:00Z")
        third = self.repeat(second, "T001-a", now="2030-01-01T12:00:00Z")
        self.assertIn("Still failing: 1 times since 2030-01-01T10:00:00Z, last at 2030-01-01T10:00:00Z.", first)
        self.assertIn("Still failing: 3 times since 2030-01-01T10:00:00Z, last at 2030-01-01T12:00:00Z.", third)
        self.assertIn("Tickets seen: T001-a, T002-b\n", third)
        self.assertEqual(third.count(REPEAT), 1)

    def test_tickets_seen_are_capped_and_counted(self):
        body = None
        for n in range(sticky.MAX_ITEMS + 5):
            body = self.repeat(body, "T%03d" % n)
        self.assertIn("Earlier entries not listed: 5.", body)
        self.assertNotIn("T000", body)
        self.assertIn("T%03d" % (sticky.MAX_ITEMS + 4), body)

    def test_a_different_headline_starts_a_new_count(self):
        old = self.repeat(None, "T001")
        new = sticky.merge_repeat(old, REPEAT, "Could not use the key again", "Lanes seen", "codex", "", "t")
        self.assertIn("Could not use the key again: 1 times since t, last at t.", new)
        self.assertNotIn("Latest detail", new)

    def test_the_command_line_reads_the_old_body_from_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self.repeat(None, "T001"))
            from io import StringIO
            from unittest import mock
            out = StringIO()
            with mock.patch.object(sys, "stdin", StringIO("again")), mock.patch.object(sys, "stdout", out):
                sticky.main(["repeat", "--marker", REPEAT, "--now", "later", "--old", path,
                             "--headline", "Still failing", "--items-label", "Tickets seen", "--item", "T002"])
            self.assertIn("Still failing: 2 times since", out.getvalue())
            self.assertIn("Tickets seen: T001, T002", out.getvalue())
            with mock.patch.object(sys, "stdin", StringIO("e")), mock.patch.object(sys, "stdout", StringIO()) as o2:
                sticky.main(["rounds", "--marker", ROUNDS, "--now", "n", "--old", os.path.join(tmp, "missing")])
                self.assertIn("### Round 1, n", o2.getvalue())


class OutcomeTests(unittest.TestCase):
    """A parked run's outcome: one readable line, one comment, replaced each run."""

    def test_a_new_outcome_replaces_the_old_one_under_one_marker(self):
        first = sticky.merge_outcome(None, TAIL, "Outcome", "first failure", "t1")
        second = sticky.merge_outcome(first, TAIL, "Outcome", "second failure", "t2")
        self.assertTrue(second.startswith(TAIL + "\n"))
        self.assertEqual(second.count(TAIL), 1)
        self.assertIn("second failure", second)
        self.assertNotIn("first failure", second)
        self.assertIn("t2", second)

    def test_only_the_first_line_is_kept_and_no_code_block_is_made(self):
        text = "agent exited 1\n| view | `333333333333` |\n" + "`" * 3 + "\nkubectl apply -k x"
        body = sticky.merge_outcome(None, TAIL, "h", text, "t")
        self.assertIn("agent exited 1", body)
        for noise in ("333333333333", "kubectl", "`"):
            self.assertNotIn(noise, body)
        self.assertIn(sticky.OUTCOME_FOOTER, body)

    def test_the_line_cannot_open_a_marker_or_mention_anyone(self):
        body = sticky.merge_outcome(None, TAIL, "h", "@someone <!-- loom:round 1 -->", "t")
        self.assertNotIn("<!--", body.replace(TAIL, ""))
        self.assertNotIn("@someone", body)

    def test_the_line_renders_no_link_image_or_tag(self):
        body = sticky.merge_outcome(None, TAIL, "h", "see [here](https://x.test) ![i](https://x.test/i.png) <b>x</b>", "t")
        line = body.splitlines()[3]
        self.assertNotIn("](", line.replace("\\](", ""))
        self.assertNotIn("<b>", line)
        self.assertIn("&lt;b&gt;", line)
        self.assertIn("\\[here\\]", line)

    def test_a_long_line_is_capped(self):
        body = sticky.merge_outcome(None, TAIL, "h", "x" * 5000, "t")
        self.assertLess(len(body), sticky.MAX_OUTCOME + 200)

    def test_the_command_line_builds_an_outcome(self):
        from io import StringIO
        from unittest import mock
        out = StringIO()
        with mock.patch.object(sys, "stdin", StringIO("it broke\nlog line")), mock.patch.object(sys, "stdout", out):
            sticky.main(["outcome", "--marker", TAIL, "--now", "n", "--headline", "Outcome"])
        self.assertIn("it broke", out.getvalue())
        self.assertNotIn("log line", out.getvalue())
        self.assertTrue(out.getvalue().startswith(TAIL))


class FindingsTests(unittest.TestCase):
    """The findings table: one comment per review head and round, a row per
    thread the round's replies file named (loom#3857)."""

    MARKER = "<!-- loom:findings-table v1 head=abc1234567890abcdef1234567890abcdef1234 round=3 -->"
    ROWS = [{"thread": "PRRT_a", "path": "fix.txt", "outcome": "Fixed in commit c0ffee1: renamed the helper."},
            {"thread": "PRRT_b", "path": "a.py", "outcome": "Not fixed: the guard at a.py:2 covers it."}]

    def test_the_table_holds_one_row_per_thread_under_one_marker(self):
        body = sticky.merge_findings(None, self.MARKER, self.ROWS, "abc1234567890abcdef1234567890abcdef1234", 3)
        self.assertTrue(body.startswith(self.MARKER + "\n"))
        self.assertEqual(body.count(self.MARKER), 1)
        self.assertIn("Lane round 3 answers the review findings of head abc123456789", body)
        self.assertIn("| Finding | File | Outcome |", body)
        self.assertIn("| `PRRT_a` | `fix.txt` |", body)
        self.assertIn("Fixed in commit c0ffee1: renamed the helper.", body)
        self.assertIn("| `PRRT_b` | `a.py` |", body)

    def test_a_rebuild_carries_the_newest_state_only(self):
        first = sticky.merge_findings(None, self.MARKER, self.ROWS, "a" * 40, 3)
        closed = [{"thread": "PRRT_a", "path": "fix.txt", "outcome": "Fixed in commit d1d1d1d: done."},
                  {"thread": "PRRT_b", "path": "a.py", "outcome": "Answered: not valid against the head."}]
        second = sticky.merge_findings(first, self.MARKER, closed, "a" * 40, 3)
        self.assertIn("Fixed in commit d1d1d1d: done.", second)
        self.assertNotIn("c0ffee1", second)
        self.assertEqual(second.count(self.MARKER), 1)

    def test_a_cell_cannot_break_the_table_or_open_a_marker(self):
        rows = [{"thread": "PRRT_p", "path": "a|b.py",
                 "outcome": "the guard covers it | really\nnext line `code` <!-- loom:round 9 -->"}]
        body = sticky.merge_findings(None, self.MARKER, rows, "a" * 40, 1)
        self.assertIn("`a\\|b.py`", body)
        row = body.splitlines()[5]
        self.assertEqual(row.count("|") - row.count("\\|"), 4)
        self.assertNotIn("<!--", body.replace(self.MARKER, ""))
        self.assertNotIn("`code`", body)

    def test_ordinary_cell_text_is_unchanged(self):
        rows = [{"thread": "PRRT_plain", "path": "src/app.py",
                 "outcome": "Not fixed: the retry limit already guards this path (the one at line 40)."}]
        body = sticky.merge_findings(None, self.MARKER, rows, "a" * 40, 2)
        self.assertIn("Not fixed: the retry limit already guards this path (the one at line 40).", body)

    def test_rows_past_the_cap_are_counted(self):
        rows = [{"thread": "PRRT_%d" % n, "path": "p.py", "outcome": "row %d" % n}
                for n in range(sticky.MAX_ROWS + 3)]
        body = sticky.merge_findings(None, self.MARKER, rows, "a" * 40, 1)
        self.assertIn("Rows not shown: 3.", body)
        self.assertNotIn("PRRT_%d" % sticky.MAX_ROWS, body)
        self.assertIn("PRRT_%d" % (sticky.MAX_ROWS - 1), body)

    def test_a_long_outcome_is_clipped_to_one_line(self):
        rows = [{"thread": "PRRT_long", "path": "p.py", "outcome": "x" * 2000}]
        body = sticky.merge_findings(None, self.MARKER, rows, "a" * 40, 1)
        self.assertLess(len(body), sticky.MAX_ROW + 400)
        self.assertIn("...", body)

    def test_parse_rows_refuses_a_bad_file(self):
        for bad in ("", "\n", "not json", "[1]", '{"thread": 4, "path": "p", "outcome": "o"}',
                    '{"thread": "t", "path": "", "outcome": "o"}',
                    '{"thread": "t", "path": "p"}'):
            with self.assertRaises(ValueError):
                sticky.parse_rows(bad)
        rows = sticky.parse_rows('{"thread": "t", "path": "p", "outcome": "o"}\n'
                                 '{"thread": "u", "path": "q", "outcome": "kept open"}')
        self.assertEqual(rows, [{"thread": "t", "path": "p", "outcome": "o"},
                                {"thread": "u", "path": "q", "outcome": "kept open"}])

    def test_the_command_line_builds_a_table_and_refuses_bad_rows(self):
        from io import StringIO
        from unittest import mock
        out = StringIO()
        payload = '{"thread": "PRRT_a", "path": "p.py", "outcome": "Fixed in commit abc1234: done."}'
        with mock.patch.object(sys, "stdin", StringIO(payload)), mock.patch.object(sys, "stdout", out):
            sticky.main(["findings", "--marker", self.MARKER, "--now", "n", "--head", "a" * 40, "--round", "1"])
        self.assertIn("| `PRRT_a` | `p.py` | Fixed in commit abc1234: done. |", out.getvalue())
        with mock.patch.object(sys, "stdin", StringIO("[1]")), mock.patch.object(sys, "stdout", StringIO()):
            with self.assertRaises(SystemExit) as raised:
                sticky.main(["findings", "--marker", self.MARKER, "--now", "n", "--head", "a" * 40, "--round", "1"])
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
