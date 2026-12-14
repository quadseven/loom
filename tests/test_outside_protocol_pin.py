"""Tests for outside.protocol_pin (loom#4008)."""
import hashlib
import unittest

from outside.protocol_pin import check


class ProtocolPinTest(unittest.TestCase):
    def setUp(self):
        self.h = hashlib.sha256(b"hello\n").hexdigest()

    def test_ok_when_hash_matches_sums_and_pin(self):
        self.assertEqual(check(b"hello\n", self.h + "  protocol.txt\n", self.h), "ok")

    def test_ok_with_binary_mode_separator(self):
        self.assertEqual(check(b"hello\n", self.h + " *protocol.txt\n", self.h), "ok")

    def test_sums_missing_when_name_not_named(self):
        self.assertEqual(
            check(b"hello\n", self.h + "  versions/protocol.txt\n", self.h),
            "sums-missing",
        )

    def test_sums_mismatch_when_hash_differs(self):
        self.assertEqual(
            check(b"hello\n", "0" * 64 + "  protocol.txt\n", self.h), "sums-mismatch"
        )

    def test_version_changed_when_hash_matches_sums_but_not_pin(self):
        self.assertEqual(
            check(b"hello\n", self.h + "  protocol.txt\n", "1" * 64), "version-changed"
        )

    def test_case_insensitive(self):
        self.assertEqual(
            check(b"hello\n", self.h.upper() + "  protocol.txt\n", self.h.upper()),
            "ok",
        )

    def test_exact_name_picked_from_several_lines(self):
        self.assertEqual(
            check(
                b"hello\n",
                "0" * 64 + "  versions/protocol.txt\n" + self.h + "  protocol.txt\n",
                self.h,
            ),
            "ok",
        )


if __name__ == "__main__":
    unittest.main()
