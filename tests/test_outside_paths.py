import unittest
from outside.paths import disallowed

class TestOutsidePaths(unittest.TestCase):
    def test_disallowed(self):
        # [ ] A new test module `tests/test_outside_paths.py` asserts `disallowed(["findings/a.md", "findings/x/y.md"], ["findings/*"]) == []` and `disallowed([], ["findings/*"]) == []`.
        self.assertEqual(disallowed(["findings/a.md", "findings/x/y.md"], ["findings/*"]), [])
        self.assertEqual(disallowed([], ["findings/*"]), [])

        # [ ] The module asserts `disallowed(["README.md", "findings/a.md"], ["findings/*"]) == ["README.md"]`, `disallowed(["Findings/a.md"], ["findings/*"]) == ["Findings/a.md"]` and `disallowed(["notes/a.md"], []) == ["notes/a.md"]`.
        self.assertEqual(disallowed(["README.md", "findings/a.md"], ["findings/*"]), ["README.md"])
        self.assertEqual(disallowed(["Findings/a.md"], ["findings/*"]), ["Findings/a.md"])
        self.assertEqual(disallowed(["notes/a.md"], []), ["notes/a.md"])

        # [ ] The module asserts unsafe paths are refused even when a pattern matches: `disallowed(["findings/../README.md"], ["findings/*"]) == ["findings/../README.md"]` and `disallowed(["/etc/hosts", ""], ["*"]) == ["/etc/hosts", ""]`.
        self.assertEqual(disallowed(["findings/../README.md"], ["findings/*"]), ["findings/../README.md"])
        self.assertEqual(disallowed(["/etc/hosts", ""], ["*"]), ["/etc/hosts", ""])

if __name__ == '__main__':
    unittest.main()
