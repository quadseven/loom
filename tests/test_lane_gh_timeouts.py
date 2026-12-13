"""Every gh call the lane runner makes is bounded (loom#3996).

The runner put `timeout "$NET_TIMEOUT"` in front of nearly every gh call,
but the calls that file and settle factory issues (the needs:human ask for
an expired key or a lapsed sign-in, the factory incident, their duplicate
checks and closes) had none. The gh CLI sets no overall limit on a request,
so a stalled connection left the runner waiting with no end while it held
its lane lock, and the lane took no more tickets until someone killed it.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests import session_procs

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "lanes" / "run_lane.sh"

# A gh subcommand that reaches GitHub, as a shell command word.
GH_CALL = re.compile(r"(?:^|[\s($`|&;])gh\s+(?:api|issue|pr|search|label|repo|release|run|workflow)\b")


def functions(*names: str) -> str:
    text = RUNNER.read_text()
    found = []
    for name in names:
        match = re.search(r"^%s\(\) \{.*?^\}\n" % re.escape(name), text, re.S | re.M)
        if match is None:
            raise AssertionError("lanes/run_lane.sh has no %s()" % name)
        found.append(match.group(0))
    return "".join(found)


class EveryGhCallIsBoundedTest(unittest.TestCase):
    def test_every_gh_call_in_the_runner_runs_under_timeout(self):
        unbounded = []
        for number, line in enumerate(RUNNER.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            code = line.split(" #", 1)[0]
            # A log line that names a gh command runs nothing.
            if re.match(r"\s*(echo|printf)\b", code):
                continue
            if GH_CALL.search(code) and "timeout " not in code:
                unbounded.append("run_lane.sh:%d: %s" % (number, code.strip()[:100]))
        self.assertEqual(unbounded, [])


class StalledGhTest(unittest.TestCase):
    def test_an_ask_filed_while_gh_never_answers_returns_within_the_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            # exec, so the timeout's signal reaches the waiting process itself.
            gh.write_text('#!/usr/bin/env bash\nprintf "gh %s\\n" "$*" >> "$CALLS"\nexec sleep 300\n')
            gh.chmod(0o755)
            calls = Path(tmp, "calls")
            log = Path(tmp, "run.log")
            script = (
                "set -uo pipefail\n"
                'FACTORY_REPO=example-owner/factory SLOT=codex NET_TIMEOUT=2 LOG="%s"\n'
                'KEY_REPEAT_MARKER="<!-- m -->"\n'
                "signed() { printf '%%s' \"$1\"; }\n"
                "sign_tail() { :; }\n"
                "public_write_ok() { :; }\n"
                "upsert_sticky_comment() { cat > /dev/null; }\n" % log
                + functions("open_issue", "settle_ask", "file_ask")
                + 'file_ask "Lane codex sign-in lapsed" "body" "Sign-in failed again"\n'
                + 'echo "rc=$?"\n')
            started = time.monotonic()
            try:
                # A session of its own, emptied at the end, so a stalled gh
                # stand-in never outlives the test.
                result = session_procs.run(
                    ["bash", "-c", script, "bash"], timeout=60,
                    env={"PATH": "%s:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin" % bin_dir,
                         "CALLS": str(calls), "HOME": tmp})
            except subprocess.TimeoutExpired:
                self.fail("file_ask still waited on a gh call that never answered after 60s")
            elapsed = time.monotonic() - started
            self.assertIn("rc=0", result.stdout, result.stderr)
            self.assertLess(elapsed, 45)
            # The search and the create were both tried, each cut off.
            tried = calls.read_text().splitlines()
            self.assertTrue(any(c.startswith("gh search issues") for c in tried), tried)
            self.assertTrue(any(c.startswith("gh issue create") for c in tried), tried)
            self.assertIn("needs:human ask filing failed", log.read_text())


if __name__ == "__main__":
    unittest.main()
