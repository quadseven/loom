"""lanes/mac/brain.sh Step 0: the `buzz` CLI is resolved from LOOM_BUZZ_BIN
(a configured absolute path) before falling back to PATH, and when buzz is
absent the tick names the missing binary once in the log and the prompt."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

LANES = Path(__file__).resolve().parent.parent / "lanes"
SCRIPT = LANES / "mac" / "brain.sh"

FAKE_PYTHON = """#!/usr/bin/env bash
printf 'python3 %s\\n' "$*" >> "$FAKE_LOG"
if [ "$2" = bus.shadow ]; then
  # No real shadow scope: the prompt falls back to shadow for every repo.
  exit 1
fi
if [ "$3 $4" = "app token" ]; then
  [ -n "${FAKE_APP_TOKEN:-}" ] || { echo "no App key" >&2; exit 2; }
  printf '%s\\n' "$FAKE_APP_TOKEN"; exit 0
fi
if [ "$3 $4" = "app login" ]; then
  printf '%s\\n' "${FAKE_APP_LOGIN:-loom-brain[bot]}"; exit 0
fi
if [ "$3" = lock ]; then
  [ -z "${FAKE_LOCK:-}" ] || exit "${FAKE_LOCK}"
  exit 0
fi
[ "$3" = yielded ] && exit "${FAKE_YIELD:-0}"
exit 0
"""

FAKE_AGENT = """#!/usr/bin/env bash
printf 'claude %s\\n' "$*" >> "$FAKE_LOG"
exit "${FAKE_CLAUDE_EXIT:-0}"
"""

FAKE_GH = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >> "$FAKE_LOG"
exit 0
"""

FAKE_BUZZ = """#!/usr/bin/env bash
printf 'buzz %s\\n' "$*" >> "$FAKE_LOG"
exit "${FAKE_BUZZ_EXIT:-0}"
"""

DIRECT_THREAD_CMD = (
    "buzz messages thread "
    "--channel 116b0815-4938-4486-a5b6-e213f6a24d1f "
    "--event 4835ea7e5bd9abda0b1c28934e8e91d98ad4a417ef541737478e6f1275c5a70d"
)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class BrainWrapperBuzzTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.tmp)
        self.root = self.tmp / "root"
        (self.root / "lanes" / "mac").mkdir(parents=True)
        shutil.copy(SCRIPT, self.root / "lanes" / "mac" / "brain.sh")
        for shared in ("agent_cli.sh", "agent_sandbox.sh", "github_auth.sh", "fleet-token"):
            if (LANES / shared).exists():
                shutil.copy(LANES / shared, self.root / "lanes" / shared)
        shutil.copytree(LANES / "github-bin", self.root / "lanes" / "github-bin")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "MUSE.md").write_text("# Muse tick instructions\n")
        git("init", "-q", "-b", "main", cwd=self.root)
        git("add", ".", cwd=self.root)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "init", cwd=self.root)
        git("remote", "add", "origin", str(remote), cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.log = self.tmp / "calls.log"
        for name, body in (("python3", FAKE_PYTHON), ("gh", FAKE_GH),
                           ("buzz", FAKE_BUZZ), ("claude", FAKE_AGENT)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.home = self.tmp / "loom"
        self.env = {
            "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
            "HOME": str(self.tmp),
            "LOOM_HOME": str(self.home),
            "LOOM_REPOS": "example/project",
            "LOOM_STATUS_REPO": "example/loom",
            "FAKE_LOG": str(self.log),
            "LOOM_BRAIN_YIELD_AT": "",
            "LOOM_GITHUB_APP_ID": "123",
            "FAKE_APP_TOKEN": "ghs_brain.tok-en",
        }
        usage = self.home / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / "claude.json").write_text(json.dumps(
            {"lane": "claude", "at": int(time.time()), "available": True,
             "reason": ""}) + "\n")

    def tick(self, **env):
        run = subprocess.run(
            ["bash", str(self.root / "lanes" / "mac" / "brain.sh")],
            env={**self.env, **env}, capture_output=True, text=True, timeout=60,
        )
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return run, calls

    def claude_prompt(self, calls):
        return [c for c in calls if c.startswith("claude ")][0]

    def _path_without_buzz(self):
        # Keep bash and the fakes on PATH, just with no `buzz` (bin_dir's buzz
        # is unlinked by each test).
        empty = self.tmp / "empty"
        empty.mkdir()
        return "%s:%s:%s" % (self.tmp / "bin", empty, os.environ["PATH"])

    def test_configured_buzz_bin_is_used_before_path(self):
        # LOOM_BUZZ_BIN points at a buzz that is not on PATH; the wrapper uses
        # it and reports no missing-binary error.
        configured = self.tmp / "buzz-bin" / "buzz"
        configured.parent.mkdir()
        configured.write_text(FAKE_BUZZ)
        configured.chmod(0o755)
        (self.tmp / "bin" / "buzz").unlink()
        run, calls = self.tick(LOOM_BUZZ_BIN=str(configured),
                               PATH=self._path_without_buzz())
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn(DIRECT_THREAD_CMD, calls)
        self.assertNotIn("buzz: command not found",
                         "\n".join(calls))
        self.assertNotIn("direct-thread reader unavailable",
                         (self.home / "logs" / "brain.log").read_text())

    def test_absent_buzz_names_missing_binary_once(self):
        # No buzz anywhere and no LOOM_BUZZ_BIN: the tick names the exact
        # command and the missing-binary error once, in the log and the prompt.
        (self.tmp / "bin" / "buzz").unlink()
        run, calls = self.tick(PATH=self._path_without_buzz())
        self.assertEqual(0, run.returncode)
        log = (self.home / "logs" / "brain.log").read_text()
        prompt = self.claude_prompt(calls)
        self.assertEqual(1, log.count("buzz: command not found"))
        self.assertIn(DIRECT_THREAD_CMD, log)
        self.assertEqual(1, prompt.count("buzz: command not found"))
        self.assertIn(DIRECT_THREAD_CMD, prompt)
        self.assertIn("tick journal", prompt)


if __name__ == "__main__":
    unittest.main()
