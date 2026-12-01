"""The lane-machine brain wrapper resolves the direct-thread Buzz CLI."""

import importlib
import unittest


class BrainWrapperBuzzTest(unittest.TestCase):
    def setUp(self):
        self.fixture_module = importlib.import_module("test_brain_tick")
        self.fixture = self.fixture_module.BrainTickTest(
            "test_the_scheduled_tick_runs_the_documented_direct_thread_reader"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_configured_buzz_binary_takes_priority_over_path(self):
        configured = self.fixture.tmp / "configured" / "buzz"
        configured.parent.mkdir()
        configured.write_text(
            self.fixture_module.FAKE_BUZZ.replace("buzz %s", "configured-buzz %s")
        )
        configured.chmod(0o755)

        run, calls = self.fixture.tick(LOOM_BUZZ_BIN=str(configured))

        self.assertEqual(0, run.returncode, run.stderr)
        self.assertTrue(any(call.startswith("configured-buzz messages thread")
                            for call in calls))
        self.assertFalse(any(call.startswith("buzz messages thread")
                             for call in calls))

    def test_missing_buzz_names_the_command_and_error_once_in_the_prompt(self):
        (self.fixture.tmp / "bin" / "buzz").unlink()

        run, calls = self.fixture.tick(PATH=self.fixture._path_without_buzz())

        self.assertEqual(0, run.returncode, run.stderr)
        prompt, = self.fixture.agent_calls(calls, "claude")
        self.assertEqual(1, prompt.count(self.fixture_module.DIRECT_THREAD_CMD))
        self.assertEqual(1, prompt.count("buzz: command not found (not on PATH)"))
        self.assertIn("tick journal", prompt)


if __name__ == "__main__":
    unittest.main()
