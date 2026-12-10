"""`linked_tickets` reads a Refs: or Part of: line with a colon too."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bus import hold_boxes


class RefsColonTests(unittest.TestCase):
    def test_a_refs_line_with_a_colon_names_its_ticket(self):
        self.assertEqual(hold_boxes.linked_tickets("Refs: #12", "o/r"), [("o/r", 12)])
        self.assertEqual(hold_boxes.linked_tickets("Part of: #12", "o/r"), [("o/r", 12)])

    def test_a_colon_refs_line_blocks_the_merge_on_a_hold_box(self):
        def read(ticket):
            self.assertEqual(ticket, ("o/r", 12))
            return {"body": "- [ ] Do not merge until the deploy window opens", "labels": []}

        reason = hold_boxes.refusal("Refs: #12", "o/r", read)
        self.assertTrue(reason.startswith("blocked: o/r#12 "), reason)

    def test_refs_lines_without_a_colon_keep_their_reading(self):
        self.assertEqual(hold_boxes.linked_tickets("Refs #12", "o/r"), [("o/r", 12)])
        self.assertEqual(hold_boxes.linked_tickets("Part of #12", "o/r"), [("o/r", 12)])
        self.assertEqual(
            hold_boxes.linked_tickets("Refs quadseven/loom#12, #13", "o/r"),
            [("quadseven/loom", 12), ("o/r", 13)],
        )
        self.assertEqual(
            hold_boxes.linked_tickets("refs #12 and #14", "o/r"), [("o/r", 12)]
        )
        self.assertEqual(hold_boxes.linked_tickets("", "o/r"), [])


if __name__ == "__main__":
    unittest.main()
