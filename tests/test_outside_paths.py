"""Tests for outside.paths.disallowed (loom#4010)."""
import unittest

from outside.paths import disallowed


class OutsidePathsTest(unittest.TestCase):
    def test_all_matching_paths_are_allowed(self):
        self.assertEqual(
            disallowed(["findings/a.md", "findings/x/y.md"], ["findings/*"]),
            [],
        )

    def test_empty_input_returns_empty(self):
        self.assertEqual(disallowed([], ["findings/*"]), [])

    def test_non_matching_path_is_disallowed(self):
        self.assertEqual(
            disallowed(["README.md", "findings/a.md"], ["findings/*"]),
            ["README.md"],
        )

    def test_matching_is_case_sensitive(self):
        self.assertEqual(
            disallowed(["Findings/a.md"], ["findings/*"]),
            ["Findings/a.md"],
        )

    def test_empty_patterns_disallow_everything(self):
        self.assertEqual(disallowed(["notes/a.md"], []), ["notes/a.md"])

    def test_unsafe_paths_are_refused_even_when_a_pattern_matches(self):
        self.assertEqual(
            disallowed(["findings/../README.md"], ["findings/*"]),
            ["findings/../README.md"],
        )

    def test_absolute_and_empty_paths_are_refused_even_with_star(self):
        self.assertEqual(
            disallowed(["/etc/hosts", ""], ["*"]),
            ["/etc/hosts", ""],
        )


if __name__ == "__main__":
    unittest.main()
