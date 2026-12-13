import hashlib
import unittest
from outside.protocol_pin import check


class TestOutsideProtocolPin(unittest.TestCase):
    def setUp(self):
        self.h = hashlib.sha256(b"hello\n").hexdigest()

    def test_ok_cases(self):
        self.assertEqual(
            check(b"hello\n", self.h + "  protocol.txt\n", self.h),
            "ok",
        )
        self.assertEqual(
            check(b"hello\n", self.h + " *protocol.txt\n", self.h),
            "ok",
        )

    def test_sums_missing(self):
        self.assertEqual(
            check(b"hello\n", self.h + "  versions/protocol.txt\n", self.h),
            "sums-missing",
        )

    def test_sums_mismatch(self):
        self.assertEqual(
            check(b"hello\n", "0" * 64 + "  protocol.txt\n", self.h),
            "sums-mismatch",
        )

    def test_version_changed(self):
        self.assertEqual(
            check(b"hello\n", self.h + "  protocol.txt\n", "1" * 64),
            "version-changed",
        )

    def test_case_insensitive(self):
        self.assertEqual(
            check(b"hello\n", self.h.upper() + "  protocol.txt\n", self.h.upper()),
            "ok",
        )

    def test_exact_name_from_multiple_lines(self):
        sums_text = "0" * 64 + "  versions/protocol.txt\n" + self.h + "  protocol.txt\n"
        self.assertEqual(check(b"hello\n", sums_text, self.h), "ok")


if __name__ == "__main__":
    unittest.main()