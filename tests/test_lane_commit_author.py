"""A lane refuses to push a commit whose author email ends in @local."""
import unittest

from tests import test_run_lane as base


class LaneCommitAuthorTest(base.LaneRunnerTest):
    def test_a_local_author_is_refused_before_the_push(self):
        self.drop_brief()
        self.run_lane(GIT_AUTHOR_EMAIL="loom-lane@local", GIT_COMMITTER_EMAIL="loom-lane@local")
        failed = self.failed_line()
        self.assertIn("nothing pushed", failed)
        self.assertIn("@local", failed)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def _run_author_seam(self, *, unset_author=False, **overrides):
        """Test resolve_lane_author and check_local_authors directly via source_functions."""
        tree = base.Path(self._tmp.name) / "author-tree"
        tree.mkdir()
        base.git("init", "-q", "-b", "main", str(tree))
        (tree / "fix.txt").write_text("seed\n")
        base.git("add", "fix.txt", cwd=tree)
        base.git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-qm", "seed", cwd=tree)
        base_sha = base.subprocess.run(
            ["git", "-C", str(tree), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True).stdout.strip()
        (tree / "fix.txt").write_text("fixed\n")
        env = self.lane_env(**overrides)
        env["TREE"] = str(tree)
        env["BASE"] = base_sha
        env["SLOT"] = "codex"
        env["LOG"] = str(base.Path(self._tmp.name) / "author.log")
        if unset_author:
            for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                         "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
                env.pop(name, None)
        script = (
            'safe_git() { git -C "$TREE" "$@"; }\n'
            + self.source_functions("resolve_lane_author", "check_local_authors")
            + 'resolve_lane_author\n'
            + 'git -C "$TREE" add fix.txt\n'
            + 'git -C "$TREE" commit -qm "fix"\n'
            + 'check_local_authors "$BASE" HEAD\n'
            + 'printf "LOCAL=%s\\n" "$LOCAL_AUTHORS"\n'
            + 'git -C "$TREE" log -1 --format="AUTHOR=%an %ae %cn %ce"\n'
        )
        res = base.subprocess.run(["bash", "-c", script], env=env,
                                  capture_output=True, text=True, check=True)
        lines = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
        return lines.get("LOCAL", "").strip(), lines.get("AUTHOR", "").strip()

    def test_a_resolvable_author_still_pushes(self):
        local_authors, author = self._run_author_seam(
            GIT_AUTHOR_EMAIL="42+lane[bot]@users.noreply.github.com",
            GIT_COMMITTER_EMAIL="42+lane[bot]@users.noreply.github.com")
        self.assertEqual(local_authors, "")
        self.assertIn("42+lane[bot]@users.noreply.github.com", author)

    # loom#3616: the lane's git identity comes from its App's bot login.
    BOT = "lanes-app[bot]"
    BOT_EMAIL = "42+lanes-app[bot]@users.noreply.github.com"

    def identity_cmd(self, script):
        cmd = base.Path(self._tmp.name) / "app-identity"
        self.write_tool(cmd, "#!/usr/bin/env bash\n" + script)
        return str(cmd)

    def pushed_authors(self):
        heads = base.subprocess.run(
            ["git", "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)",
             "refs/heads/"], capture_output=True, text=True, check=True).stdout.split()
        lanes = [h for h in heads if h not in ("refs/heads/main", "refs/heads/master")]
        return base.subprocess.run(
            ["git", "--git-dir", str(self.remote), "log", "--format=%an %ae %cn %ce"]
            + lanes + ["--not", "refs/heads/main"],
            capture_output=True, text=True, check=True).stdout.splitlines()

    def test_a_local_host_author_commits_as_the_apps_bot_login(self):
        self.drop_brief()
        self.run_lane(GIT_AUTHOR_EMAIL="loom-lane@local", GIT_COMMITTER_EMAIL="loom-lane@local",
                      LOOM_APP_IDENTITY_CMD=self.identity_cmd(
                          "printf '%s\\n' '" + self.BOT + "' '" + self.BOT_EMAIL + "'\n"))
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.calls())
        authors = self.pushed_authors()
        self.assertTrue(authors)
        bot = "%s %s" % (self.BOT, self.BOT_EMAIL)
        self.assertEqual(set(authors), {"%s %s" % (bot, bot)})

    def test_an_unset_author_commits_as_the_apps_bot_login(self):
        local_authors, author = self._run_author_seam(
            unset_author=True,
            LOOM_APP_IDENTITY_CMD=self.identity_cmd(
                "printf '%s\\n' '" + self.BOT + "' '" + self.BOT_EMAIL + "'\n"))
        self.assertEqual(local_authors, "")
        self.assertIn(self.BOT_EMAIL, author)

    def test_a_configured_author_is_kept(self):
        used = base.Path(self._tmp.name) / "identity-used"
        local_authors, author = self._run_author_seam(
            LOOM_APP_IDENTITY_CMD=self.identity_cmd("touch '%s'\n" % used))
        self.assertEqual(local_authors, "")
        self.assertFalse(used.exists())
        self.assertEqual(author, "t t@example.invalid t t@example.invalid")

    def refused_with_identity(self, script):
        local_authors, _ = self._run_author_seam(
            GIT_AUTHOR_EMAIL="loom-lane@local", GIT_COMMITTER_EMAIL="loom-lane@local",
            LOOM_APP_IDENTITY_CMD=self.identity_cmd(script))
        self.assertTrue(local_authors)

    def test_a_failed_bot_identity_read_still_refuses_a_local_author(self):
        self.refused_with_identity("exit 1\n")

    def test_a_malformed_bot_identity_still_refuses_a_local_author(self):
        self.refused_with_identity("printf '%s\\n' 'someone' 'someone@local'\n")


for _name in dir(base.LaneRunnerTest):
    if _name.startswith("test_") and _name not in LaneCommitAuthorTest.__dict__:
        setattr(LaneCommitAuthorTest, _name, None)

if __name__ == "__main__":
    unittest.main()
