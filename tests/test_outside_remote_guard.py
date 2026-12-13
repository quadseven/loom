"""Tests for outside.remote_guard."""

import unittest

from outside.remote_guard import allowed, repo_of


class RemoteGuardTests(unittest.TestCase):
    def test_repo_of_github_forms(self):
        self.assertEqual(repo_of("https://github.com/Owner/Repo.git"), "owner/repo")
        self.assertEqual(repo_of("git@github.com:owner/repo.git"), "owner/repo")
        self.assertEqual(repo_of("ssh://git@github.com/owner/repo"), "owner/repo")
        self.assertEqual(repo_of("https://github.com/owner/repo/"), "owner/repo")

    def test_repo_of_rejects_other(self):
        self.assertIsNone(repo_of("https://example.com/owner/repo"))
        self.assertIsNone(repo_of("https://github.com/owner/repo/tree/main"))
        self.assertIsNone(repo_of("https://github.com.example.net/owner/repo"))
        self.assertIsNone(repo_of("http://github.com/owner/repo"))
        self.assertIsNone(repo_of("https://github.com//repo"))

    def test_allowed(self):
        self.assertTrue(allowed("git@github.com:Owner/Repo.git", ["owner/repo", "fork/repo"]))
        self.assertFalse(allowed("https://github.com/other/repo", ["owner/repo"]))


if __name__ == "__main__":
    unittest.main()
