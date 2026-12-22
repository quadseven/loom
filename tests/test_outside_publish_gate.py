"""Tests for outside.publish_gate (loom#4012)."""
import unittest

from outside.publish_gate import may_publish, same_tree


class PublishGateTest(unittest.TestCase):
    def test_may_publish_ok_when_approved_and_head_matches(self):
        self.assertEqual(may_publish("abc", "abc", "APPROVED"), "ok")

    def test_may_publish_stale_approval_when_head_differs(self):
        self.assertEqual(may_publish("abc", "abd", "APPROVED"), "stale-approval")

    def test_may_publish_not_approved_when_not_approved(self):
        self.assertEqual(may_publish("abc", "abc", "CHANGES_REQUESTED"), "not-approved")

    def test_may_publish_not_approved_when_no_review(self):
        self.assertEqual(may_publish("abc", None, None), "not-approved")

    def test_same_tree_ok_when_equal(self):
        self.assertEqual(same_tree("t1", "t1"), "ok")

    def test_same_tree_mismatch_when_different(self):
        self.assertEqual(same_tree("t1", "t2"), "tree-mismatch")

    def test_same_tree_not_pushed_when_none(self):
        self.assertEqual(same_tree("t1", None), "not-pushed")


if __name__ == "__main__":
    unittest.main()
