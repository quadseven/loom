"""Unit and integration tests for bus/lane_ops.py batched lane helpers."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Tuple
import unittest
from unittest.mock import patch

from bus import lane_ops
from tests import test_run_lane as base

BRIEF_TEXT = (
    "Ticket: T042-fix-the-thing\n"
    "Repo: example/repo\n"
    "Branch: loom/T042-fix-the-thing\n"
    "Difficulty: medium\n\n"
    "## Why\n"
    "The thing is broken for every user.\n\n"
    "## What\n"
    "Make the thing work.\n\n"
    "## Acceptance criteria\n"
    "- [ ] The thing works\n"
    "- [ ] A test covers the thing\n"
    "- [ ] Nothing else changes\n\n"
    "## Size\n"
    "S\n\n"
    "## Out of scope\n"
    "- Other things\n"
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_repo(root: Path, filename: str = "fix.txt",
               content: str = "fixed\n") -> Tuple[Path, str]:
    tree = root / "tree"
    tree.mkdir()
    _git(tree, "init", "-q", "-b", "main")
    (tree / "README.md").write_text("seed\n", encoding="utf-8")
    (tree / "fix.txt").write_text("todo\n", encoding="utf-8")
    _git(tree, "add", "README.md", "fix.txt")
    _git(tree, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-qm", "seed")
    base_sha = _git(tree, "rev-parse", "HEAD")
    target = tree / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(tree, "add", filename)
    _git(tree, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-qm", "fix")
    return tree, base_sha


class PreRunOpsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.loom_home = self.root / "loom"
        self.loom_home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_pre_run_fails_closed_without_loom_home(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOM_HOME", None)
            rc = lane_ops.run_pre_run("codex", True, "")
        self.assertEqual(rc, 2)

    def test_pre_run_writes_heartbeat_and_skips_meter(self):
        with patch.dict(os.environ, {"LOOM_HOME": str(self.loom_home)}):
            rc = lane_ops.main([
                "pre-run", "--slot", "codex", "--available", "true",
                "--reason", "", "--models", "", "--meter-mode", "skip",
            ])
        self.assertEqual(rc, 0)
        beat = json.loads((self.loom_home / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])
        self.assertEqual(beat["lane"], "codex")
        self.assertFalse((self.loom_home / "state" / "usage" / "codex.meter.json").exists())

    def test_pre_run_batches_heartbeat_and_codex_meter(self):
        sessions = self.root / "codex" / "sessions" / "2026" / "11" / "26"
        sessions.mkdir(parents=True)
        (sessions / "rollout.jsonl").write_text(json.dumps({
            "timestamp": "2026-11-26T14:40:00Z", "type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"secondary": {
                    "used_percent": 7, "window_minutes": 10080, "resets_at": 1795000000}}}}) + "\n")
        meter_out = self.loom_home / "state" / "usage" / "codex.meter.json"
        with patch.dict(os.environ, {"LOOM_HOME": str(self.loom_home)}):
            rc = lane_ops.run_pre_run(
                "codex", True, "", meter_mode="codex",
                codex_sessions=str(self.root / "codex" / "sessions"),
                meter_out=str(meter_out), now=1794000000.0,
            )
        self.assertEqual(rc, 0)
        beat = json.loads((self.loom_home / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])
        meter_data = json.loads(meter_out.read_text())
        self.assertEqual(meter_data["windows"][0]["used_pct"], 7.0)

    def test_pre_run_api_meter_reads_key_from_stdin_and_meter_error_is_non_fatal(self):
        meter_out = self.loom_home / "state" / "usage" / "openrouter.meter.json"
        stderr = io.StringIO()
        with patch.dict(os.environ, {"LOOM_HOME": str(self.loom_home)}), \
             patch("sys.stderr", stderr), \
             patch("bus.meter.read", side_effect=lane_ops.meter.MeterError("network down")) as fake_read:
            rc = lane_ops.run_pre_run(
                "openrouter", True, "", meter_mode="api",
                meter_lane="openrouter", meter_out=str(meter_out),
                stdin=io.StringIO("test-key\nacc-123\n"),
                now=1794000000.0,
            )
        self.assertEqual(rc, 0)
        fake_read.assert_called_once()
        self.assertEqual(fake_read.call_args[0][1], "test-key")
        self.assertEqual(fake_read.call_args[0][2], "acc-123")
        self.assertNotIn("test-key", stderr.getvalue())
        beat = json.loads((self.loom_home / "state" / "usage" / "openrouter.json").read_text())
        self.assertTrue(beat["available"])

    def test_pre_run_rejects_malformed_or_invalid_models_before_writing_heartbeat(self):
        bad_inputs = [
            '"broken":',
            '"bad model key": 1795000000',
            '"gpt-5": "not-an-epoch"',
            '"gpt-5": true',
            '"gpt-5": -1',
        ]
        beat_path = self.loom_home / "state" / "usage" / "codex.json"
        with patch.dict(os.environ, {"LOOM_HOME": str(self.loom_home)}):
            for bad in bad_inputs:
                with self.subTest(models=bad):
                    rc = lane_ops.run_pre_run("codex", True, "", models=bad)
                    self.assertEqual(rc, 2)
                    self.assertFalse(beat_path.exists())

    def test_pre_run_accepts_valid_limited_models_json(self):
        with patch.dict(os.environ, {"LOOM_HOME": str(self.loom_home)}):
            rc = lane_ops.run_pre_run(
                "codex", True, "", models='"gpt-5": 1795000000', now=1794000000.0,
            )
        self.assertEqual(rc, 0)
        beat = json.loads((self.loom_home / "state" / "usage" / "codex.json").read_text())
        self.assertEqual(beat["limited_models"], {"gpt-5": 1795000000})


class EpicCheckTest(unittest.TestCase):
    """The runner's own ask of the review bot's blocking epic question
    (loom#3848): one cold python process that fetches each named ticket's
    facts through gh and exits 1 only when a ticket belongs to no epic."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.body = Path(self._tmp.name) / "body.md"
        self.repo = "example/repo"

    def tearDown(self):
        self._tmp.cleanup()

    def run_check(self, body, reads):
        """Run epic-check with gh reads answered from READS: a JSON ticket,
        or a failed read, for the issue; a parent link or a 404 for the
        parent."""
        answers = {}
        for path, answer in reads.items():
            if path.endswith("/parent"):
                answers[path] = (bool(answer), answer if answer else "",
                                 "" if answer else "HTTP 404: Not Found (gh: Not Found)")
            elif answer:
                answers[path] = (True, json.dumps(answer), "")
            else:
                answers[path] = (False, "", "HTTP 502: server error")

        def fake_gh(arguments):
            return answers[arguments[1]]

        self.body.write_text(body, encoding="utf-8")
        out = io.StringIO()
        with patch.object(lane_ops, "_gh_json", fake_gh), \
                contextlib.redirect_stdout(out):
            rc = lane_ops.main(["epic-check", str(self.body), "--repo", self.repo])
        return rc, out.getvalue()

    def ticket(self, **over):
        facts = {"number": 42, "title": "Fix the thing", "state": "open",
                 "body": "", "labels": []}
        facts.update(over)
        return facts

    def test_an_orphan_ticket_exits_one_and_names_the_remedy(self):
        reads = {"repos/example/repo/issues/42": self.ticket(),
                 "repos/example/repo/issues/42/parent": False}
        rc, out = self.run_check("## Why\nIt broke.\n\nRefs #42\n", reads)
        self.assertEqual(rc, 1)
        self.assertIn("#42 belongs to no epic", out)
        self.assertIn("Part of #", out)

    def test_a_ticket_under_an_epic_passes(self):
        reads = {"repos/example/repo/issues/42": self.ticket(),
                 "repos/example/repo/issues/42/parent": json.dumps({"number": 7})}
        rc, out = self.run_check("Refs #42\n", reads)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_an_epic_ticket_needs_no_parent(self):
        reads = {"repos/example/repo/issues/42": self.ticket(labels=[{"name": "epic"}]),
                 "repos/example/repo/issues/42/parent": False}
        rc, out = self.run_check("Refs #42\n", reads)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_a_ticket_declared_in_its_own_body_under_an_epic_passes(self):
        reads = {"repos/example/repo/issues/42": self.ticket(body="Part of #7\n"),
                 "repos/example/repo/issues/42/parent": False}
        rc, out = self.run_check("Refs #42\n", reads)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_an_unreadable_ticket_fails_open(self):
        reads = {"repos/example/repo/issues/42": False,
                 "repos/example/repo/issues/42/parent": False}
        rc, out = self.run_check("Refs #42\n", reads)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")


class PublishOpsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out_dir = self.root / "out"
        self.out_dir.mkdir()
        self.brief = self.root / "T042-fix-the-thing.md"
        self.brief.write_text(BRIEF_TEXT, encoding="utf-8")
        self.log = self.root / "run.log"
        self.log.write_text("agent ran cleanly\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _base_argv(self, tree: Path, base_sha: str, *extra: str) -> list[str]:
        return [
            "publish",
            "--tree", str(tree),
            "--base", base_sha,
            "--scan-range", base_sha + "..HEAD",
            "--repo", "example/repo",
            "--brief", str(self.brief),
            "--slot", "codex",
            "--lane", "codex",
            "--model", "gpt-test-default",
            "--ticket", "T042-fix-the-thing",
            "--out-dir", str(self.out_dir),
            "--log", str(self.log),
            "--log-start", "0",
            *extra,
        ]

    def test_publish_happy_path_composes_signs_and_probes_live_cluster(self):
        # Under bus/change_class.py's documented rule, a diff touching only
        # docs/ or *.md classifies as "docs".
        tree, base_sha = _make_repo(self.root, "docs/guide.md", "updated\n")
        other_ref = "%s/%s#%d" % ("other", "repo", 9)
        self.brief.write_text(BRIEF_TEXT.replace(
            "The thing is broken for every user.",
            "The thing is broken for every user, see %s." % other_ref), encoding="utf-8")
        rc = lane_ops.main(self._base_argv(tree, base_sha, "--dropped-files", ".test_write"))
        self.assertEqual(rc, 0)
        self.assertEqual((self.out_dir / "intent_class").read_text(), "docs")
        self.assertTrue((self.out_dir / "intent_tier").read_text().startswith("tier:"))
        body = (self.out_dir / "pr_body").read_text()
        signed = (self.out_dir / "pr_body_signed").read_text()
        self.assertIn("Dropped sandbox probe files: .test_write", body)
        self.assertIn("issue 9 of another repo", body)
        self.assertNotIn(other_ref, body)
        self.assertNotIn("Signed: lane-codex", body)
        self.assertIn("Signed: lane-codex, model gpt-test-default", signed)
        self.assertEqual((self.out_dir / "plan_gaps").read_text(), "")
        self.assertEqual((self.out_dir / "live_cluster_status").read_text(), "clean")

    def test_publish_risk_line_failure_degrades_gracefully(self):
        tree, base_sha = _make_repo(self.root)
        with patch("bus.risk_line.compute", side_effect=RuntimeError("boom")):
            rc = lane_ops.main(self._base_argv(tree, base_sha))
        self.assertEqual(rc, 0)
        self.assertEqual((self.out_dir / "intent_tier").read_text(), "")
        self.assertIn("risk_line: no Risk line", (self.out_dir / "log").read_text())
        self.assertIn("## Why", (self.out_dir / "pr_body").read_text())

    def test_publish_fails_closed_when_live_proof_log_cannot_be_read(self):
        tree, base_sha = _make_repo(self.root)
        missing_log = self.root / "missing.log"
        argv = self._base_argv(tree, base_sha)
        argv[argv.index("--log") + 1] = str(missing_log)
        rc = lane_ops.main(argv)
        self.assertEqual(rc, lane_ops.LIVE_PROOF_ERROR_EXIT)
        self.assertFalse((self.out_dir / "pr_body").exists())

    def test_publish_rebuilds_body_when_plan_checks_fail(self):
        tree, base_sha = _make_repo(self.root)
        summary = self.root / "summary.md"
        summary.write_text(
            "Fix the thing\n\n## Acceptance criteria\n"
            "- [x] The thing works\n- [x] A test covers the thing\n",
            encoding="utf-8",
        )
        rc = lane_ops.main(self._base_argv(tree, base_sha, "--summary", str(summary)))
        self.assertEqual(rc, 0)
        self.assertEqual((self.out_dir / "plan_gaps").read_text(), "")
        self.assertIn("- [ ] Nothing else changes", (self.out_dir / "pr_body").read_text())
        self.assertIn("pull request body rebuilt from the brief",
                      (self.out_dir / "log").read_text())

    def test_publish_marks_live_cluster_pending_when_k8s_manifest_touched(self):
        manifest = (
            "apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: web\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      nodeSelector:\n"
            "        role: edge\n"
        )
        tree, base_sha = _make_repo(self.root, "k8s/deploy.yaml", manifest)
        rc = lane_ops.main(self._base_argv(tree, base_sha))
        self.assertEqual(rc, 0)
        self.assertEqual((self.out_dir / "live_cluster_status").read_text(), "pending")


MULTI_SCANNER = """#!/usr/bin/env python3
# multi-target leak scanner fixture
import os, re, subprocess, sys
args = sys.argv[1:]
with open(os.environ['FAKE_LOG'] + '.scanner', 'a', encoding='utf-8') as calls:
    calls.write(' '.join(args) + '\\n')
if '--deny-list-ssm' in args and os.environ.get('FAKE_DENY_UNREADABLE'):
    print('FATAL: could not read deny-list from SSM', file=sys.stderr)
    sys.exit(2)
chunks = []
for i, arg in enumerate(args):
    if arg == '--diff':
        chunks.append(subprocess.run(['git', 'diff', '-U0', args[i + 1]],
                                     capture_output=True, text=True, check=True).stdout)
    elif arg == '--text-file':
        chunks.append(open(args[i + 1], encoding='utf-8').read())
for text in chunks:
    for number, line in enumerate(text.splitlines(), 1):
        if re.search(r'\\b10\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\b', line):
            print(f'BLOCKED: private identifier found\\n  target:{number} [rfc1918-ip]', file=sys.stderr)
            sys.exit(1)
print('leak guard: clean (multi-target)')
"""


class LaneRunnerBatchingIntegrationTest(base.LaneRunnerTest):
    def test_happy_path_codex_spawns_six_or_fewer_cold_python_processes(self):
        spawns = self.python_spawns()
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        started = [c for c in spawns.read_text().splitlines()
                   if "claim_guard.py" not in c and c.startswith("-B")]
        self.assertLessEqual(len(started), 6, started)

    def test_multi_target_scanner_batches_diff_and_body_into_one_invocation(self):
        self.scanner.write_text(MULTI_SCANNER, encoding="utf-8")
        self.scanner.chmod(0o755)
        spawns = self.python_spawns()
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        calls = self.scanner_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("--diff", calls[0])
        self.assertIn("--text-file", calls[0])
        self.assertTrue(calls[0].endswith(self.DENY), calls[0])
        started = [c for c in spawns.read_text().splitlines()
                   if "claim_guard.py" not in c and c.startswith("-B")]
        self.assertLessEqual(len(started), 5, started)

    def test_multi_target_scanner_fails_closed_on_unreadable_deny_list(self):
        self.scanner.write_text(MULTI_SCANNER, encoding="utf-8")
        self.scanner.chmod(0o755)
        self.drop_brief()
        result = self.run_lane(FAKE_DENY_UNREADABLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.failure_line().startswith("[transient] public repo leak scan could not run"))


for _name in dir(base.LaneRunnerTest):
    if _name.startswith("test_") and _name not in LaneRunnerBatchingIntegrationTest.__dict__:
        setattr(LaneRunnerBatchingIntegrationTest, _name, None)

if __name__ == "__main__":
    unittest.main()
