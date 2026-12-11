import unittest
from bus.ask_state import _visible_lines

class TestVisibleLinesFences(unittest.TestCase):
    def test_a_longer_fence_is_not_closed_by_a_shorter_one(self):
        body = '````\nhidden\n```\n````\nshown'
        self.assertEqual(_visible_lines(body), ['shown'])

    def test_a_fence_line_with_an_info_string_does_not_close_the_block(self):
        body = '```\n```python\nhidden\n```\nshown'
        self.assertEqual(_visible_lines(body), ['shown'])

    def test_a_tilde_line_does_not_close_a_backtick_block(self):
        body = '```\nhidden\n~~~\n```\nshown'
        self.assertEqual(_visible_lines(body), ['shown'])

    def test_a_plain_block_still_closes(self):
        body = '```\nhidden\n```\nshown'
        self.assertEqual(_visible_lines(body), ['shown'])
