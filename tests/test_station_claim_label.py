"""The station claim-label helper: a missing label is created before a claim."""

from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL = ROOT / "station" / "bin" / "claim-label"


class ClaimLabels(unittest.TestCase):
    """A lane claims with claim:<conf name>, and a missing label is created
    before the claim instead of failing it."""

    FAKE_GH = textwrap.dedent(
        """\
        #!/bin/sh
        echo "token=${GH_TOKEN:-none} $*" >>"$GH_LOG"
        case "$1 $2" in
          'label create')
            if grep -qx "$3 $5" "$LABELS" 2>/dev/null; then
              echo "label with name \\"$3\\" already exists; use --force" >&2; exit 1
            fi
            echo "$3 $5" >>"$LABELS" ;;
          *) exit 2 ;;
        esac
        """
    )
    RESERVED = {"quadseven", "ccqw", "claude", "rex"}

    def _env(self, root):
        fake_bin = root / "bin"
        fake_bin.mkdir()
        (fake_bin / "gh").write_text(self.FAKE_GH)
        (fake_bin / "gh").chmod(0o755)
        tokens = root / "tokens"
        tokens.mkdir()
        (tokens / "codex").write_text("t\n")
        (tokens / "claude").write_text("t\n")
        env = os.environ.copy()
        env.update(
            PATH=f"{fake_bin}:{env['PATH']}",
            GH_LOG=str(root / "gh.log"),
            LABELS=str(root / "labels"),
            LOOM_CLAIM_TOKEN_DIR=str(tokens),
        )
        return env

    def _label(self, env, *args):
        return subprocess.run(
            ["bash", str(LABEL), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_a_missing_label_is_created_once_and_an_existing_one_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            first = self._label(env, "codex-luna", "octo/example")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(first.stdout, "claim:codex-luna\n")
            self.assertEqual(
                (root / "labels").read_text(), "claim:codex-luna octo/example\n"
            )
            again = self._label(env, "codex-luna", "octo/example")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(
                (root / "labels").read_text(), "claim:codex-luna octo/example\n"
            )
            self.assertIn("--color 5319e7", (root / "gh.log").read_text())
            self.assertIn("Held by the Loom lane codex-luna", (root / "gh.log").read_text())

    def test_session_claims_are_never_a_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(Path(tmp))
            for name in sorted(self.RESERVED):
                with self.subTest(name=name):
                    result = self._label(env, name, "octo/example")
                    self.assertEqual(result.returncode, 2)
                    self.assertFalse((Path(tmp) / "labels").exists())

    def test_the_reserved_names_are_configurable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            env["LOOM_CLAIM_RESERVED"] = "other,third"
            allowed = self._label(env, "quadseven", "octo/example")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            refused = self._label(env, "other", "octo/example")
            self.assertEqual(refused.returncode, 2)

    def test_an_invalid_name_or_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            for args in (("Bad_Name", "octo/example"), ("ok", "not-a-repo")):
                with self.subTest(args=args):
                    result = self._label(env, *args)
                    self.assertEqual(result.returncode, 2)
                    self.assertFalse((root / "labels").exists())

    def test_codex_and_claude_choose_their_own_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            env["CODEX_THREAD_ID"] = "lane-1"
            codex = self._label(env, "codex-luna", "octo/example")
            self.assertEqual(codex.returncode, 0, codex.stderr)
            self.assertIn("token=t label create", (root / "gh.log").read_text())
            env.pop("CODEX_THREAD_ID")
            env["CLAUDECODE"] = "1"
            claude = self._label(env, "claude-cait", "octo/example")
            self.assertEqual(claude.returncode, 0, claude.stderr)

    def test_a_keyless_lane_without_its_token_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            env["LOOM_CLAIM_GROUP"] = "free"
            refused = self._label(env, "zen-free", "quadseven/loom")
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertIn("no keyless-lane token", refused.stderr)
            self.assertFalse((root / "gh.log").exists())
            (root / "tokens" / "free").write_text("ghs_free\n")
            ok = self._label(env, "zen-free", "quadseven/loom")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("ghs_free label create claim:zen-free", (root / "gh.log").read_text())

    def test_the_existing_deployment_names_still_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            env.pop("LOOM_CLAIM_TOKEN_DIR")
            env["REX_AGENT_TOKEN_DIR"] = str(root / "tokens")
            env["REX_AGENT_APP"] = "free"
            refused = self._label(env, "zen-free", "quadseven/loom")
            self.assertEqual(refused.returncode, 1, refused.stderr)
            (root / "tokens" / "free").write_text("ghs_free\n")
            ok = self._label(env, "zen-free", "quadseven/loom")
            self.assertEqual(ok.returncode, 0, ok.stderr)


if __name__ == "__main__":
    unittest.main()
