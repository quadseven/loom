import unittest
from outside.paths import disallowed


class TestOutsidePaths(unittest.TestCase):
    def test_allowed_paths(self):
        self.assertEqual(
            disallowed(["findings/a.md", "findings/x/y.md"], ["findings/*"]),
            [],
        )
        self.assertEqual(disallowed([], ["findings/*"]), [])

    def test_disallowed_paths(self):
        self.assertEqual(
            disallowed(["README.md", "findings/a.md"], ["findings/*"]),
            ["README.md"],
        )
        self.assertEqual(
            disallowed(["Findings/a.md"], ["findings/*"]),
            ["Findings/a.md"],
        )
        self.assertEqual(disallowed(["notes/a.md"], []), ["notes/a.md"])

    def test_unsafe_paths_refused(self):
        self.assertEqual(
            disallowed(["findings/../README.md"], ["findings/*"]),
            ["findings/../README.md"],
        )
        self.assertEqual(
            disallowed(["/etc/hosts", ""], ["*"]),
            ["/etc/hosts", ""],
        )


if __name__ == "__main__":
    unittest.main()