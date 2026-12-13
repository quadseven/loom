"""Outside remote guard (loom#4011): repo_of and allowed for lane push targets."""
import unittest

from outside.remote_guard import allowed, repo_of


class RepoOfTest(unittest.TestCase):
    def test_https_with_git_suffix_and_mixed_case(self):
        self.assertEqual(repo_of("https://github.com/Owner/Repo.git"), "owner/repo")

    def test_scp_style_with_git_suffix(self):
        self.assertEqual(repo_of("git@github.com:owner/repo.git"), "owner/repo")

    def test_ssh_style(self):
        self.assertEqual(repo_of("ssh://git@github.com/owner/repo"), "owner/repo")

    def test_https_with_trailing_slash(self):
        self.assertEqual(repo_of("https://github.com/owner/repo/"), "owner/repo")

    def test_https_with_git_suffix_and_trailing_slash(self):
        self.assertEqual(repo_of("https://github.com/owner/repo.git/"), "owner/repo")

    def test_another_host_returns_none(self):
        self.assertIsNone(repo_of("https://example.com/owner/repo"))

    def test_extra_path_segments_return_none(self):
        self.assertIsNone(repo_of("https://github.com/owner/repo/tree/main"))

    def test_host_that_only_starts_with_github_com_returns_none(self):
        self.assertIsNone(repo_of("https://github.com.example.net/owner/repo"))

    def test_plain_http_returns_none(self):
        self.assertIsNone(repo_of("http://github.com/owner/repo"))

    def test_empty_owner_returns_none(self):
        self.assertIsNone(repo_of("https://github.com//repo"))

    def test_trailing_newline_returns_none(self):
        for url in (
            "https://github.com/owner/repo\n",
            "https://github.com/owner/repo.git\n",
            "git@github.com:owner/repo\n",
            "ssh://git@github.com/owner/repo/\n",
        ):
            with self.subTest(url=url):
                self.assertIsNone(repo_of(url))

    def test_empty_repo_name_dot_git_returns_none(self):
        for url in (
            "https://github.com/owner/.git",
            "https://github.com/owner/.git/",
            "git@github.com:owner/.git",
            "ssh://git@github.com/owner/.git",
        ):
            with self.subTest(url=url):
                self.assertIsNone(repo_of(url))

    def test_dot_prefixed_repo_name_like_dot_github_is_allowed(self):
        self.assertEqual(repo_of("https://github.com/owner/.github"), "owner/.github")
        self.assertEqual(repo_of("https://github.com/owner/.github.git"), "owner/.github")


class AllowedTest(unittest.TestCase):
    def test_allowed_when_repo_matches_one_of_two(self):
        self.assertTrue(allowed("git@github.com:Owner/Repo.git", ["owner/repo", "fork/repo"]))

    def test_not_allowed_when_repo_does_not_match(self):
        self.assertFalse(allowed("https://github.com/other/repo", ["owner/repo"]))

    def test_not_allowed_when_url_is_invalid(self):
        self.assertFalse(allowed("https://example.com/owner/repo", ["owner/repo"]))

    def test_not_allowed_with_trailing_newline_or_empty_dot_git(self):
        self.assertFalse(allowed("https://github.com/owner/repo\n", ["owner/repo"]))
        self.assertFalse(allowed("https://github.com/owner/.git", ["owner/.git"]))


