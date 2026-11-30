"""tests/session_procs.py: a run's session is emptied when it ends or times
out, also a process that moved to a group of its own, and also when ps cannot
run (loom#2438)."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import session_procs

# A shell that starts a job-control subshell (a process group of its own, as
# lanes/run_lane.sh starts its agent and watchdog) that records its pid and
# sleeps, then sleeps itself.
SCRIPT = 'set -m; (exec sh -c \'echo $$ > "$1"; exec sleep 60\' sh "$1") & sleep "$2"'


class SessionProcsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pidfile = Path(self._tmp.name) / "child.pid"

    def child(self):
        for _ in range(50):
            if self.pidfile.exists() and self.pidfile.read_text().strip():
                return int(self.pidfile.read_text())
            time.sleep(0.1)
        self.fail("the child never started")

    def gone(self, pid):
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        return False

    def run_script(self, wait, timeout):
        return session_procs.run(["bash", "-c", SCRIPT, "bash", str(self.pidfile), str(wait)],
                                 timeout=timeout)

    def test_a_timed_out_run_leaves_no_process_in_another_group(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_script(60, 2)
        self.assertTrue(self.gone(self.child()))

    def test_a_finished_run_leaves_no_process_in_another_group(self):
        result = self.run_script(1, 30)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.gone(self.child()))

    def test_without_ps_the_session_is_still_found_and_emptied(self):
        real = subprocess.run

        def no_ps(argv, *args, **kw):
            if argv[:1] == ["ps"]:
                raise OSError("ps cannot run here")
            return real(argv, *args, **kw)

        with mock.patch.object(session_procs.subprocess, "run", side_effect=no_ps):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_script(60, 2)
        self.assertTrue(self.gone(self.child()))


# A process in a session of its own whose child exits at once and is never
# reaped: the child stays a zombie while the parent sleeps.
ZOMBIE_PARENT = """
import os, sys, time
child = os.fork()
if child == 0:
    os._exit(0)
with open(sys.argv[1], "w") as handle:
    handle.write(str(child))
time.sleep(60)
"""


class ZombieTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_zombie_in_the_session_is_not_a_live_process(self):
        # A zombie has already exited and holds no directory or file; where
        # nothing reaps it promptly, counting it made every run wait out the
        # whole kill loop (#3662).
        pidfile = self.root / "zombie.pid"
        parent = subprocess.Popen([sys.executable, "-c", ZOMBIE_PARENT, str(pidfile)],
                                  start_new_session=True)
        self.addCleanup(parent.wait)
        self.addCleanup(session_procs.kill_session, parent.pid)
        zombie = None
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                zombie = int(pidfile.read_text())
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(zombie)],
                                       capture_output=True, text=True).stdout.strip()
                if state.startswith("Z"):
                    break
            time.sleep(0.05)
        else:
            self.fail("the child never became a zombie")
        self.assertEqual(session_procs.session_pids(parent.pid), [parent.pid])

    def test_a_zombie_line_from_ps_is_left_out(self):
        listing = subprocess.CompletedProcess(["ps"], 0, "  101 Ss\n  102 Z\n  103 Z+\n  104 R+\n", "")
        with mock.patch.object(session_procs.subprocess, "run", return_value=listing), \
                mock.patch.object(session_procs, "_in_session", return_value=True):
            self.assertEqual(session_procs.session_pids(7), [101, 104])

    def test_without_ps_a_zombie_in_proc_is_left_out(self):
        proc = self.root / "proc"
        for pid, state in ((201, "S"), (202, "Z"), (203, "R")):
            (proc / str(pid)).mkdir(parents=True)
            # A command name may hold spaces and parentheses; the state
            # follows its last closing parenthesis.
            (proc / str(pid) / "stat").write_text("%d (a (b) c) %s 1 2 3\n" % (pid, state))
        with mock.patch.object(session_procs.subprocess, "run", side_effect=OSError("no ps")), \
                mock.patch.object(session_procs, "PROC", str(proc)), \
                mock.patch.object(session_procs, "_in_session", return_value=True):
            self.assertEqual(sorted(session_procs.session_pids(7)), [201, 203])

    def test_a_killed_process_is_seen_gone_well_before_the_whole_wait(self):
        # Three tenth-of-a-second rounds made every run with a process left
        # behind (a lane run's watchdog) wait at least 0.1 s; the loop now
        # looks again after 10 ms.
        listings = iter([[301], []])
        sleeps = []
        with mock.patch.object(session_procs, "session_pids", side_effect=lambda sid: next(listings)), \
                mock.patch.object(session_procs.os, "killpg"), \
                mock.patch.object(session_procs.os, "kill"), \
                mock.patch.object(session_procs.os, "getpgid", return_value=301), \
                mock.patch.object(session_procs.time, "sleep", side_effect=sleeps.append):
            self.assertEqual(session_procs.kill_session(7), [])
        self.assertEqual(sleeps, [0.01])

    def test_a_process_that_never_leaves_is_still_waited_on_as_long(self):
        sleeps = []
        with mock.patch.object(session_procs, "session_pids", return_value=[301]), \
                mock.patch.object(session_procs.os, "killpg"), \
                mock.patch.object(session_procs.os, "kill"), \
                mock.patch.object(session_procs.os, "getpgid", return_value=301), \
                mock.patch.object(session_procs.time, "sleep", side_effect=sleeps.append):
            self.assertEqual(session_procs.kill_session(7), [301])
        # KILL_WAIT in all, no more and no less, in pauses of at most 0.1 s.
        self.assertAlmostEqual(sum(sleeps), session_procs.KILL_WAIT)
        self.assertLessEqual(max(sleeps), 0.1)


if __name__ == "__main__":
    unittest.main()
