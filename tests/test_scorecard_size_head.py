"""The size scorecard table heads its first column with what the column
holds: a lane. The header once read `size lane` over a column of lane
names, and `size` already heads the third column, so these tests pin the
header the table renders and its shape.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bus import scorecard_size  # noqa: E402

EXPECTED_HEAD = ("| lane | model | size | taken | merged | clean merge | first pass "
                 "| median fix rounds | revert rate |")
PLACEHOLDER_ROW = "| - | - | - | 0 | 0 | - | - | 0 | - |"


class TableHeadCase(unittest.TestCase):
    def test_the_first_column_is_headed_lane(self):
        self.assertIn(EXPECTED_HEAD, scorecard_size.markdown({}, 0))

    def test_the_header_has_one_cell_per_row_cell(self):
        lines = scorecard_size.markdown({}, 0)
        self.assertIn(scorecard_size.TABLE_HEAD, lines)
        self.assertIn(PLACEHOLDER_ROW, lines)
        for line in (scorecard_size.TABLE_HEAD, PLACEHOLDER_ROW):
            self.assertEqual(len(line.strip("|").split("|")), 9)

    def test_the_status_comment_header_is_the_constant(self):
        self.assertIn(scorecard_size.TABLE_HEAD, scorecard_size.markdown({}, 0))


if __name__ == "__main__":
    unittest.main()
