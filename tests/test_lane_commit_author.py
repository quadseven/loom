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

    def test_a_resolvable_author_still_pushes(self):
        self.drop_brief()
        self.run_lane(GIT_AUTHOR_EMAIL="42+lane[bot]@users.noreply.github.com",
                      GIT_COMMITTER_EMAIL="42+lane[bot]@users.noreply.github.com")
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.calls())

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
        self.drop_brief()
        env = self.lane_env(LOOM_APP_IDENTITY_CMD=self.identity_cmd(
            "printf '%s\\n' '" + self.BOT + "' '" + self.BOT_EMAIL + "'\n"))
        for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                     "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            env.pop(name)
        base.session_procs.run(["bash", str(base.RUNNER), "codex"], env=env, timeout=60)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.calls())
        self.assertTrue(self.pushed_authors())
        self.assertTrue(all(self.BOT_EMAIL in line for line in self.pushed_authors()))

    def test_a_configured_author_is_kept(self):
        self.drop_brief()
        used = base.Path(self._tmp.name) / "identity-used"
        self.run_lane(LOOM_APP_IDENTITY_CMD=self.identity_cmd("touch '%s'\n" % used))
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.calls())
        self.assertFalse(used.exists())
        self.assertEqual(set(self.pushed_authors()),
                         {"t t@example.invalid t t@example.invalid"})

    def refused_with_identity(self, script):
        self.drop_brief()
        self.run_lane(GIT_AUTHOR_EMAIL="loom-lane@local", GIT_COMMITTER_EMAIL="loom-lane@local",
                      LOOM_APP_IDENTITY_CMD=self.identity_cmd(script))
        self.assertIn("nothing pushed", self.failed_line())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_failed_bot_identity_read_still_refuses_a_local_author(self):
        self.refused_with_identity("exit 1\n")

    def test_a_malformed_bot_identity_still_refuses_a_local_author(self):
        self.refused_with_identity("printf '%s\\n' 'someone' 'someone@local'\n")


for _name in dir(base.LaneRunnerTest):
    if _name.startswith("test_") and _name not in LaneCommitAuthorTest.__dict__:
        setattr(LaneCommitAuthorTest, _name, None)

if __name__ == "__main__":
    unittest.main()
