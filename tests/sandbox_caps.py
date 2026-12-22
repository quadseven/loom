"""What the process running the tests may do.

A lane's pre-PR check (.loom/validation.conf) runs this suite inside the lane
sandbox that lanes/run_lane.sh builds in check mode. That sandbox cannot start
a sandbox of its own, run ps, or connect to a localhost port, so the tests
that need one skip there. CI runs outside it and fails on any skip, so a
probe that is wrong on CI shows up as a failed CI run, never a hidden test.
The Linux CI job and the cluster lanes' pre-ticket check run with
--allow-skips: off macOS the seatbelt and keychain tests skip on SEATBELT.
"""

import os
import shutil
import socket
import subprocess
import tempfile


def _runs(argv):
    try:
        return subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _connects_to_localhost():
    try:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=5):
                return True
    except OSError:
        return False


def _binds_unix_socket():
    # A short name in a temp directory: AF_UNIX paths top out near 104 bytes.
    try:
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(os.path.join(directory, "s"))
                return True
    except (OSError, AttributeError):
        return False


# macOS sandbox-exec is on PATH (it need not work: the lane check sandbox has
# it but cannot nest it). Off macOS there is none, nor the security keychain.
SEATBELT = bool(shutil.which("sandbox-exec"))
NESTED_SANDBOX = SEATBELT and _runs(
    ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"])
PROCESS_TABLE = _runs(["ps", "-o", "pid=", "-p", "1"])
LOCALHOST = _connects_to_localhost()
# Independent of LOCALHOST: a sandbox may allow TCP binds and deny AF_UNIX binds.
UNIX_SOCKET = _binds_unix_socket()

def macos_only(test):
    """Mark a test or test class that needs macOS (sandbox-exec, codesign or the keychain).

    The macOS job runs only the marked tests (.github/unittest_parallel.py); every
    other test runs on Linux. Every skip gate on a macOS-only capability carries
    this marker, and tests/test_unittest_macos_selection.py fails when one does not."""
    test.loom_macos_only = True
    return test


NO_SEATBELT = "needs macOS sandbox-exec and the security keychain, which only the Mac lanes have"
NO_NESTED_SANDBOX = "needs a working sandbox-exec: none on this host, or inside the lane check sandbox"
NO_PROCESS_TABLE = "needs ps, which the lane check sandbox cannot run"
NO_LOCALHOST = "needs a localhost connection, which the lane check sandbox denies"
NO_UNIX_SOCKET = "needs to bind a Unix socket, which the lane check sandbox denies"
