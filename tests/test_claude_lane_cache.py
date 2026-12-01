"""A claude lane agent's caches stay bounded or per-run.

The claude agent runs unsandboxed with the lane's real home and used to write
every package install and tool download into ~/.cache and ~/.local on the
lane's home volume, which grew until the pod was evicted. It now gets the
repo's size-capped shared uv cache (the one the codex lane already uses) and
an XDG cache folder in the per-run agent home that the runner removes. The
managed Pythons stay out of its reach, and HOME is not moved.
"""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT_CLI = ROOT / "lanes" / "agent_cli.sh"
RUNNER = ROOT / "lanes" / "run_lane.sh"

FAKE_CLI = """#!/usr/bin/env bash
cat > /dev/null
printf 'home=%s uv_cache=%s uv_python=%s xdg=%s offline=%s downloads=%s\\n' \\
  "${HOME:-unset}" "${UV_CACHE_DIR:-unset}" "${UV_PYTHON_INSTALL_DIR:-unset}" \\
  "${XDG_CACHE_HOME:-unset}" "${UV_OFFLINE:-unset}" "${UV_PYTHON_DOWNLOADS:-unset}" > "$FAKE_SEEN"
"""


class AgentEnvironmentTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in (("claude", FAKE_CLI), ("codex", FAKE_CLI),
                           ("timeout", '#!/bin/sh\nshift\nexec "$@"\n')):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.seen = self.root / "seen.txt"
        self.agent_home = self.root / "run" / "slot-home"
        self.uv_dir = self.root / "run" / "uv-shared" / "repos" / "example_repo"
        (self.uv_dir / "cache").mkdir(parents=True)
        self.token = self.root / "token"
        self.token.write_text("token-for-test\n")

    def tearDown(self):
        self._tmp.cleanup()

    def agent(self, lane, uv=True, home=True, auth=True):
        script = ('. "$1"; MODEL=m; AGENT_TIMEOUT=30; AGENT_UV_DIR="$2" AGENT_UV_PYTHON="$3"; '
                  'agent_cli "$4" lane "do the brief" < /dev/null')
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.root / "home"),
               "FAKE_SEEN": str(self.seen), "CODEX_HOME": str(self.root / "codex"),
               "LOOM_ROOT": str(ROOT)}
        if home:
            env["AGENT_HOME"] = str(self.agent_home)
        if auth:
            env["LOOM_CLAUDE_AUTH_FILE"] = str(self.token)
        (self.root / "codex").mkdir(exist_ok=True)
        result = subprocess.run(
            ["/bin/bash", "-c", script, "run", str(AGENT_CLI),
             str(self.uv_dir) if uv else "", str(self.root / "run" / "uv-shared" / "python") if uv else "", lane],
            capture_output=True, text=True, env=env, timeout=60, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.seen.read_text().strip()

    def test_a_claude_agent_gets_the_shared_cache_and_a_per_run_xdg_cache(self):
        seen = self.agent("claude")
        shared = self.root / "run" / "uv-shared"
        self.assertIn("uv_cache=%s " % (self.uv_dir / "cache"), seen)
        self.assertIn("xdg=%s " % (self.agent_home / "cache"), seen)
        self.assertTrue((self.agent_home / "cache").is_dir())
        # The managed Pythons stay as they were; the sign-in home is not moved.
        self.assertIn("uv_python=unset", seen)
        self.assertNotIn(str(shared / "python"), seen)
        self.assertIn("home=%s " % (self.root / "home"), seen)
        # It has the network: uv is not told to stay offline.
        self.assertIn("offline=unset downloads=unset", seen)

    def test_each_claude_run_starts_with_an_empty_xdg_cache(self):
        stale = self.agent_home / "cache" / "left-by-last-run"
        stale.parent.mkdir(parents=True)
        stale.write_text("x")
        self.agent("claude")
        self.assertFalse(stale.exists())

    def test_a_claude_agent_with_no_repo_cache_still_gets_the_xdg_cache(self):
        seen = self.agent("claude", uv=False)
        self.assertIn("uv_cache=unset", seen)
        self.assertIn("xdg=%s " % (self.agent_home / "cache"), seen)

    def test_a_claude_agent_with_no_agent_home_keeps_its_environment(self):
        self.assertIn("xdg=unset", self.agent("claude", home=False))

    def test_a_claude_agent_without_a_token_gets_the_same_caches(self):
        seen = self.agent("claude", auth=False)
        self.assertIn("uv_cache=%s " % (self.uv_dir / "cache"), seen)
        self.assertIn("xdg=%s " % (self.agent_home / "cache"), seen)

    def test_a_codex_agent_environment_is_unchanged(self):
        seen = self.agent("codex")
        self.assertIn("uv_cache=%s " % (self.uv_dir / "cache"), seen)
        self.assertIn("uv_python=%s " % (self.root / "run" / "uv-shared" / "python"), seen)
        self.assertIn("xdg=unset", seen)
        self.assertIn("offline=1 downloads=never", seen)
        self.assertFalse((self.agent_home / "cache").exists())


class AgentUvCacheTest(unittest.TestCase):
    """agent_uv_cache picks the directories agent_cli hands the agent."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.shared = Path(self._tmp.name) / "run" / "uv-shared"

    def tearDown(self):
        self._tmp.cleanup()

    def pick(self, lane, contract="1", repo="Example/Repo", populate=False):
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{[^\n]*\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("check_uv_key", "agent_uv_cache"))
        if populate:
            (self.shared / "repos" / "example_repo" / "cache").mkdir(parents=True, exist_ok=True)
            (self.shared / "repos" / "example_repo" / "cache" / "pkg").write_text("x")
        script = ('CHECK_UV_DIR="$1" LANE="$2" HAS_CONTRACT="$3" REPO="$4"\n'
                  'agent_uv_cache\nprintf "%s\\n%s" "$AGENT_UV_DIR" "$AGENT_UV_PYTHON"\n')
        result = subprocess.run(["bash", "-c", funcs + script, "test", str(self.shared), lane, contract, repo],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split("\n")

    def test_claude_gets_the_repo_cache_directory_and_no_python_directory(self):
        repo_dir = self.shared / "repos" / "example_repo"
        self.assertEqual(self.pick("claude"), [str(repo_dir), ""])
        self.assertTrue((repo_dir / "cache").is_dir())

    def test_codex_still_needs_a_populated_cache_and_gets_the_pythons(self):
        self.assertEqual(self.pick("codex"), ["", ""])
        repo_dir = self.shared / "repos" / "example_repo"
        self.assertEqual(self.pick("codex", populate=True), [str(repo_dir), str(self.shared / "python")])

    def test_another_lane_or_a_repo_with_no_contract_gets_nothing(self):
        self.assertEqual(self.pick("zen", populate=True), ["", ""])
        self.assertEqual(self.pick("claude", contract=""), ["", ""])
        self.assertEqual(self.pick("claude", repo="not a repo"), ["", ""])


if __name__ == "__main__":
    unittest.main()
