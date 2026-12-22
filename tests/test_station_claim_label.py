"""The station claim-label helper: a missing label is created before a claim.

Expected exit codes, settings and defaults come from the header comment of
station/bin/claim-label. "already exists" is the text gh prints for a label
the repo already has.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

LABEL = Path(__file__).resolve().parents[1] / "station" / "bin" / "claim-label"
REPO = "octo/example"

FAKE_GH = textwrap.dedent(
    """\
    #!/bin/sh
    echo "token=${GH_TOKEN:-none} $*" >>"$GH_LOG"
    [ -z "${GH_HANG:-}" ] || exec sleep "$GH_HANG"
    [ -z "${GH_FAIL:-}" ] || { echo "$GH_FAIL" >&2; exit 1; }
    [ "$1 $2" = 'label create' ] || exit 2
    if grep -qxF -- "$3 $5" "$LABELS" 2>/dev/null; then
      echo "label with name \\"$3\\" already exists; use --force" >&2; exit 1
    fi
    echo "$3 $5" >>"$LABELS"
    """
)


class ClaimLabel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.tokens = self.root / "tokens"
        self.tokens.mkdir()
        (self.tokens / "codex").write_text("token-codex\n")
        (self.tokens / "claude").write_text("token-claude\n")
        self.log = self.root / "gh.log"
        self.labels = self.root / "labels"
        # Built from nothing, so a setting of the machine running the test
        # cannot change the result.
        self.env = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "GH_LOG": str(self.log),
            "LABELS": str(self.labels),
            "LOOM_CLAIM_RESERVED": "alice-session,watcher",
            "LOOM_CLAIM_TOKEN_DIR": str(self.tokens),
        }

    def run_label(self, *args, **settings):
        env = {**self.env, **settings}
        return subprocess.run(
            ["bash", str(LABEL), *args],
            env={k: v for k, v in env.items() if v is not None},
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_a_name_alone_prints_the_label_and_calls_nothing(self):
        result = self.run_label("fast-lane")
        self.assertEqual((result.returncode, result.stdout), (0, "claim:fast-lane\n"))
        self.assertFalse(self.log.exists())

    def test_a_missing_label_is_created_once_and_an_existing_one_is_kept(self):
        for _ in range(2):
            result = self.run_label("fast-lane", REPO)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "claim:fast-lane\n")
            self.assertEqual(self.labels.read_text(), "claim:fast-lane octo/example\n")
        self.assertIn("--color 5319e7", self.log.read_text())
        self.assertIn("Held by the Loom lane fast-lane", self.log.read_text())

    def test_the_color_is_a_setting(self):
        result = self.run_label("fast-lane", REPO, LOOM_CLAIM_COLOR="00ff00")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--color 00ff00", self.log.read_text())

    def test_a_reserved_name_is_refused(self):
        for reserved in ("alice-session,watcher", "alice-session watcher"):
            for name in ("alice-session", "watcher"):
                with self.subTest(reserved=reserved, name=name):
                    result = self.run_label(name, REPO, LOOM_CLAIM_RESERVED=reserved)
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertIn("reserved", result.stderr)
        self.assertFalse(self.log.exists())

    def test_no_reserved_list_refuses_every_name(self):
        for reserved in (None, "", " , ", "Not*Valid", "a\\b"):
            with self.subTest(reserved=reserved):
                result = self.run_label("fast-lane", REPO, LOOM_CLAIM_RESERVED=reserved)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn("LOOM_CLAIM_RESERVED", result.stderr)
        self.assertFalse(self.log.exists())

    def test_an_invalid_name_repo_or_setting_is_refused(self):
        cases = (
            ((), {}),
            (("Bad_Name", REPO), {}),
            (("a" * 64, REPO), {}),
            (("fast-lane", "not-a-repo"), {}),
            (("fast-lane", "../example"), {}),
            (("fast-lane", "octo/.."), {}),
            (("fast-lane", "octo/example/labels"), {}),
            (("fast-lane", REPO), {"LOOM_CLAIM_COLOR": "purple"}),
            (("fast-lane", REPO), {"LOOM_CLAIM_ONLY_APP": "../codex"}),
            (("fast-lane", REPO), {"LOOM_NET_TIMEOUT": "0"}),
            (("fast-lane", REPO), {"LOOM_NET_TIMEOUT": "soon"}),
        )
        for args, settings in cases:
            with self.subTest(args=args, settings=settings):
                result = self.run_label(*args, **settings)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertFalse(self.log.exists())

    def test_each_engine_uses_its_own_token(self):
        cases = (
            ({}, "token-codex"),
            ({"CLAUDECODE": "1"}, "token-claude"),
            ({"CLAUDECODE": "1", "CODEX_THREAD_ID": "t1"}, "token-codex"),
        )
        for settings, token in cases:
            with self.subTest(settings=settings):
                self.log.unlink(missing_ok=True)
                result = self.run_label("fast-lane", REPO, **settings)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.log.read_text().startswith(f"token={token} "))

    def test_a_missing_or_empty_token_never_falls_back_to_the_sign_in_of_gh(self):
        (self.tokens / "claude").unlink()
        (self.tokens / "codex").write_text("")
        for app, settings in (("claude", {"CLAUDECODE": "1"}), ("codex", {})):
            with self.subTest(app=app):
                result = self.run_label("fast-lane", REPO, **settings)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"no token for app {app}; refused", result.stderr)
        self.assertFalse(self.log.exists())

    def test_without_a_token_directory_gh_uses_its_own_sign_in(self):
        result = self.run_label("fast-lane", REPO, LOOM_CLAIM_TOKEN_DIR=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.log.read_text().startswith("token=none "))

    def test_a_lane_held_to_one_app_never_uses_another_sign_in(self):
        held = {"LOOM_CLAIM_ONLY_APP": "keyless", "CODEX_THREAD_ID": "t1"}
        for token_dir in (str(self.tokens), None):
            with self.subTest(token_dir=token_dir):
                refused = self.run_label(
                    "fast-lane", REPO, **held, LOOM_CLAIM_TOKEN_DIR=token_dir
                )
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("no token for app keyless; refused", refused.stderr)
                self.assertFalse(self.log.exists())
        (self.tokens / "keyless").write_text("token-keyless\n")
        allowed = self.run_label("fast-lane", REPO, **held)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(self.log.read_text().startswith("token=token-keyless "))

    def test_a_failed_create_is_reported(self):
        result = self.run_label("fast-lane", REPO, GH_FAIL="HTTP 403: forbidden")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not create claim:fast-lane", result.stderr)
        self.assertIn("HTTP 403: forbidden", result.stderr)

    def test_a_create_that_hangs_is_cut_off_and_reported(self):
        # 124 is the status coreutils timeout documents for a command it stopped.
        result = self.run_label("fast-lane", REPO, GH_HANG="15", LOOM_NET_TIMEOUT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not create claim:fast-lane", result.stderr)
        self.assertIn("exit 124", result.stderr)


if __name__ == "__main__":
    unittest.main()
