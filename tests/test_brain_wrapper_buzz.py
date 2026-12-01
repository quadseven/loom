"""lanes/mac/brain.sh finds the buzz CLI for the Step 0 direct-thread read
(loom#3798): LOOM_BUZZ_BIN first, then PATH. With buzz absent, the prompt
names the exact command and error once and tells the agent not to run the
read again, so the tick does not repeat the same failure."""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.test_brain_tick as tick_tests  # noqa: E402

FAKE_BUZZ = tick_tests.FAKE_BUZZ
THREAD_ARGS = tick_tests.DIRECT_THREAD_CMD[len("buzz "):]


class BrainWrapperBuzzTest(unittest.TestCase):
    # The process fixture of tests/test_brain_tick.py, borrowed by function
    # so its own tests are not collected a second time from this module.
    setUp = tick_tests.BrainTickTest.setUp
    usage = tick_tests.BrainTickTest.usage
    tick = tick_tests.BrainTickTest.tick
    agent_calls = tick_tests.BrainTickTest.agent_calls

    def path_without_buzz(self):
        parts = [str(self.tmp / "bin")]
        for entry in os.environ.get("PATH", "").split(":"):
            if entry and not (Path(entry) / "buzz").exists():
                parts.append(entry)
        return ":".join(parts)

    def configured_buzz(self):
        """A buzz outside every PATH entry, as a configured absolute path."""
        (self.tmp / "bin" / "buzz").unlink()
        tools = self.tmp / "tools"
        tools.mkdir()
        buzz = tools / "buzz"
        buzz.write_text(FAKE_BUZZ)
        buzz.chmod(0o755)
        return buzz

    def log_text(self):
        return (self.home / "logs" / "brain.log").read_text()

    def test_a_configured_buzz_runs_the_read_when_path_has_none(self):
        buzz = self.configured_buzz()
        run, calls = self.tick(PATH=self.path_without_buzz(), LOOM_BUZZ_BIN=str(buzz))
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("buzz " + THREAD_ARGS, calls)
        prompt, = self.agent_calls(calls, "claude")
        self.assertNotIn("Direct-thread reader unavailable", prompt)
        self.assertNotIn("direct-thread reader unavailable", self.log_text())

    def test_the_configured_buzz_wins_over_one_on_path(self):
        buzz = self.configured_buzz()
        buzz.write_text(FAKE_BUZZ.replace("printf 'buzz ", "printf 'configured-buzz "))
        on_path = self.tmp / "bin" / "buzz"
        on_path.write_text(FAKE_BUZZ)
        on_path.chmod(0o755)
        run, calls = self.tick(LOOM_BUZZ_BIN=str(buzz))
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("configured-buzz " + THREAD_ARGS, calls)
        self.assertNotIn("buzz " + THREAD_ARGS, calls)

    def test_a_missing_configured_buzz_is_named_and_not_run_again(self):
        missing = self.tmp / "nowhere" / "buzz"
        run, calls = self.tick(LOOM_BUZZ_BIN=str(missing))
        self.assertEqual(0, run.returncode, run.stderr)
        # The fake agent invocation records its whole prompt on one line, so
        # searching for the command text anywhere would match the instruction
        # that the reader is unavailable. Only a `buzz` entry proves a call ran.
        self.assertFalse(any(c.startswith("buzz messages thread ") for c in calls))
        cmd = "%s %s" % (missing, THREAD_ARGS)
        prompt, = self.agent_calls(calls, "claude")
        error = "LOOM_BUZZ_BIN=%s is not an executable file" % missing
        for text in (self.log_text(), prompt):
            self.assertEqual(1, text.count(cmd))
            self.assertEqual(1, text.count(error))
        self.assertIn("do not run it again this tick", prompt)

    def test_buzz_absent_everywhere_is_named_once_with_the_fix(self):
        (self.tmp / "bin" / "buzz").unlink()
        run, calls = self.tick(PATH=self.path_without_buzz())
        self.assertEqual(0, run.returncode, run.stderr)
        prompt, = self.agent_calls(calls, "claude")
        error = "buzz: command not found (not on PATH; set LOOM_BUZZ_BIN)"
        for text in (self.log_text(), prompt):
            self.assertEqual(1, text.count(tick_tests.DIRECT_THREAD_CMD))
            self.assertEqual(1, text.count(error))
            self.assertEqual(1, text.count("command not found"))
        self.assertIn("do not run it again this tick", prompt)
        self.assertIn("tick journal", prompt)


if __name__ == "__main__":
    unittest.main()
