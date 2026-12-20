"""The human line beyond GitHub (bus/human_line.py, docs/HUMAN-LINE.md,
loom#3849): a Claude lane's agent sends every Bash command through a
PreToolUse hook, and a permanent deletion through a cloud or cluster CLI does
not run. It is recorded with its full command for the operator to clear or
deny, and the hold fails closed when its own state cannot be read.
"""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import human_line  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# Each a permanent deletion through a covered CLI, however it is wrapped.
HELD = (
    "aws s3 rm s3://bucket/key",
    "aws s3 rb s3://bucket --force",
    "aws s3 sync ./site s3://bucket --delete",
    "aws ssm delete-parameter --name /app/key",
    "aws --region us-east-1 ec2 terminate-instances --instance-ids i-0abc",
    "aws ecr batch-delete-image --repository-name app --image-ids imageTag=v1",
    "aws kms schedule-key-deletion --key-id k",
    "kubectl delete namespace app",
    "kubectl -n app delete pod web-0",
    "kubectl apply -f deploy.yaml --prune -l app=web",
    "kubectl replace --force -f deploy.yaml",
    "oc delete project app",
    "helm uninstall web",
    "helm del web",
    "gcloud compute instances delete vm-1 --zone z",
    "gcloud beta sql instances delete db",
    "gsutil rm gs://bucket/key",
    "az group delete --name rg --yes",
    "az storage blob delete-batch --source c",
    "oci os object bulk-delete --bucket-name b",
    "doctl compute droplet delete 123",
    "terraform destroy -auto-approve",
    "terraform apply -destroy",
    "tofu destroy",
    "pulumi destroy --yes",
    "pulumi stack rm dev",
    "crane delete registry.example.com/app:v1",
    "skopeo delete docker://registry.example.com/app:v1",
    "rclone purge remote:bucket",
    "rclone sync ./a remote:b",
    "mc rb --force local/bucket",
    "/usr/local/bin/aws s3 rm s3://bucket/key",
    "sudo -u root aws s3 rm s3://bucket/key",
    "env AWS_PROFILE=x aws s3 rm s3://bucket/key",
    "timeout 30 kubectl delete pod web-0",
    "FOO=1 nohup helm uninstall web &",
    "cat ids | xargs -n1 kubectl delete pod",
    "bash -lc 'helm uninstall web'",
    "sh -c \"aws s3 rm s3://bucket/key\"",
    "eval 'aws s3 rm s3://bucket/key'",
    "echo \"$(gcloud compute instances delete vm-1)\"",
    "out=$(aws s3 rm s3://bucket/key); echo $out",
    "`kubectl delete pod web-0`",
    "ls 2>&1 | aws s3 rm s3://bucket/key",
    "make build && kubectl delete pod web-0",
    "true\nkubectl delete pod web-0",
    "if true; then helm uninstall web; fi",
)

# Ordinary lane work and cloud reads: none of these may be held.
PASS = (
    "python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_human_line",
    "git status && git diff --stat",
    "git push origin --delete old-branch",
    "git commit -m 'delete the old aws code and kubectl notes'",
    "rm -rf build dist",
    "grep -rn delete src | head -20",
    "echo aws s3 rm is held",
    "aws s3 ls s3://bucket",
    "aws s3 cp s3://bucket/delete-me.txt .",
    "aws ssm get-parameter --name /app/key",
    "kubectl get pods -n app",
    "kubectl logs deploy/web --since=1h",
    "kubectl describe pod web-0",
    "helm list -A",
    "terraform plan",
    "gcloud compute instances list",
    "docker rm old-container",
    "npm uninstall left-pad",
    "pip uninstall -y pkg",
    "python3 -m bus.human_line list",
    "sed -i 's/delete/remove/' notes.md",
    "find . -name '*.pyc' -delete",
)


class Classify(unittest.TestCase):
    def test_every_deletion_through_a_covered_cli_is_held(self):
        for command in HELD:
            with self.subTest(command=command):
                found = human_line.classify(command)
                self.assertIsNotNone(found)
                self.assertEqual(found.kind, human_line.DELETION)

    def test_reads_and_ordinary_lane_commands_run(self):
        for command in PASS:
            with self.subTest(command=command):
                self.assertIsNone(human_line.classify(command))

    def test_the_held_record_names_the_program_and_the_verb(self):
        self.assertEqual(human_line.classify("aws ssm delete-parameter --name /a"),
                         human_line.Held(human_line.DELETION, "aws", "delete-parameter"))
        self.assertEqual(human_line.classify("sudo helm uninstall web"),
                         human_line.Held(human_line.DELETION, "helm", "uninstall"))

    def test_the_agent_cannot_clear_or_deny_its_own_call(self):
        for command in ("python3 -m bus.human_line clear 0123456789ab",
                        "cd /loom && python3 -m bus.human_line deny 0123456789ab"):
            with self.subTest(command=command):
                self.assertEqual(human_line.classify(command).kind, human_line.SELF_CLEAR)

    def test_a_command_it_cannot_split_is_held_when_it_names_a_deletion(self):
        self.assertEqual(human_line.classify("aws 'unclosed s3 rm s3://b").kind, human_line.UNREADABLE)
        self.assertIsNone(human_line.classify("echo 'unclosed quote"))


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "human-line", "ledger.jsonl")

    def events(self):
        return [json.loads(line) for line in Path(self.path).read_text().splitlines()]

    def test_a_held_call_is_recorded_once_with_its_full_command(self):
        command = "aws ssm delete-parameter --name /app/key --region us-east-1"
        for _ in range(3):
            allowed, reason = human_line.decide(command, "/work/tree", "lane-claude", self.path)
            self.assertFalse(allowed)
            self.assertIn("did not run", reason)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "held")
        self.assertEqual(events[0]["command"], command)
        self.assertEqual(events[0]["cwd"], "/work/tree")
        self.assertEqual(events[0]["source"], "lane-claude")
        self.assertEqual(events[0]["class"], human_line.DELETION)
        self.assertRegex(events[0]["id"], r"^[0-9a-f]{12}$")
        self.assertIn(events[0]["id"], reason)

    def test_a_command_outside_the_class_writes_nothing(self):
        self.assertEqual(human_line.decide("kubectl get pods", "/w", "s", self.path), (True, ""))
        self.assertFalse(os.path.exists(self.path))

    def test_a_cleared_call_runs_once_then_is_held_again(self):
        command = "kubectl delete pod web-0"
        human_line.decide(command, "/w", "s", self.path)
        ident = self.events()[0]["id"]
        self.assertIn("cleared", human_line.answer(self.path, ident, "clear"))
        self.assertEqual(human_line.decide(command, "/w", "s", self.path), (True, ""))
        allowed, _ = human_line.decide(command, "/w", "s", self.path)
        self.assertFalse(allowed)
        self.assertEqual([e["event"] for e in self.events()], ["held", "clear", "used", "held"])

    def test_a_clearance_is_for_that_command_in_that_folder_only(self):
        human_line.decide("kubectl delete pod web-0", "/w", "s", self.path)
        human_line.answer(self.path, self.events()[0]["id"], "clear")
        self.assertFalse(human_line.decide("kubectl delete pod web-1", "/w", "s", self.path)[0])
        self.assertFalse(human_line.decide("kubectl delete pod web-0", "/other", "s", self.path)[0])

    def test_a_denied_call_stays_held_and_says_so(self):
        command = "helm uninstall web"
        human_line.decide(command, "/w", "s", self.path)
        ident = self.events()[0]["id"]
        human_line.answer(self.path, ident, "deny")
        allowed, reason = human_line.decide(command, "/w", "s", self.path)
        self.assertFalse(allowed)
        self.assertIn("denied", reason)
        self.assertEqual([e["event"] for e in self.events()], ["held", "deny"])

    def test_only_a_held_call_can_be_answered(self):
        with self.assertRaises(ValueError):
            human_line.answer(self.path, "0123456789ab", "clear")
        with self.assertRaises(ValueError):
            human_line.answer(self.path, "not-an-id", "clear")

    def test_list_shows_the_waiting_calls_with_their_command(self):
        human_line.decide("helm uninstall web", "/w", "lane-claude", self.path)
        human_line.decide("kubectl delete pod web-0", "/w", "lane-claude", self.path)
        human_line.answer(self.path, self.events()[1]["id"], "deny")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(human_line.main(["list", "--ledger", self.path]), 0)
        self.assertIn("helm uninstall web", out.getvalue())
        self.assertNotIn("kubectl delete pod web-0", out.getvalue())


class FailsClosed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "ledger.jsonl")

    def test_a_ledger_line_that_is_not_json_holds_even_a_cleared_call(self):
        command = "aws s3 rm s3://bucket/key"
        human_line.decide(command, "/w", "s", self.path)
        ident = json.loads(Path(self.path).read_text())["id"]
        human_line.answer(self.path, ident, "clear")
        with open(self.path, "a") as handle:
            handle.write("{not json\n")
        allowed, reason = human_line.decide(command, "/w", "s", self.path)
        self.assertFalse(allowed)
        self.assertIn("cannot read its state", reason)

    def test_a_ledger_line_that_is_not_an_event_holds(self):
        Path(self.path).write_text(json.dumps(["held"]) + "\n")
        self.assertFalse(human_line.decide("helm uninstall web", "/w", "s", self.path)[0])

    def test_a_ledger_that_cannot_be_opened_holds(self):
        Path(self.tmp.name, "file").write_text("")
        for path in (self.path, os.path.join(self.tmp.name, "file", "ledger.jsonl")):
            if path == self.path:
                os.mkdir(path)
            with self.subTest(path=path):
                allowed, reason = human_line.decide("helm uninstall web", "/w", "s", path)
                self.assertFalse(allowed)
                self.assertIn("cannot read its state", reason)

    def test_no_ledger_path_holds_every_call_in_the_class(self):
        self.assertIsNone(human_line.ledger_path({}))
        allowed, reason = human_line.decide("helm uninstall web", "/w", "s", None)
        self.assertFalse(allowed)
        self.assertIn("not set", reason)
        self.assertEqual(human_line.decide("helm list", "/w", "s", None), (True, ""))

    def test_a_ledger_that_cannot_be_written_still_holds(self):
        with mock.patch.object(human_line, "append_event", side_effect=PermissionError):
            allowed, reason = human_line.decide("helm uninstall web", "/w", "s", self.path)
        self.assertFalse(allowed)
        self.assertIn("could not be written", reason)

    def test_a_clearance_whose_use_cannot_be_recorded_holds(self):
        human_line.decide("helm uninstall web", "/w", "s", self.path)
        human_line.answer(self.path, json.loads(Path(self.path).read_text())["id"], "clear")
        with mock.patch.object(human_line, "append_event", side_effect=PermissionError):
            allowed, reason = human_line.decide("helm uninstall web", "/w", "s", self.path)
        self.assertFalse(allowed)
        self.assertIn("cannot be recorded", reason)

    def test_a_command_naming_the_ledger_is_held(self):
        allowed, _ = human_line.decide("echo '{}' >> %s" % self.path, "/w", "s", self.path)
        self.assertFalse(allowed)

    def test_hook_input_it_cannot_read_is_held(self):
        for stdin in ("", "not json", "[1]", json.dumps({"tool_name": "Bash"}),
                      json.dumps({"tool_input": {"command": "ls"}})):
            with self.subTest(stdin=stdin):
                self.assertEqual(human_line.hook(stdin, "s", self.path)[0], 2)

    def test_another_tool_is_not_the_hook_s_business(self):
        stdin = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "x"}})
        self.assertEqual(human_line.hook(stdin, "s", self.path), (0, ""))

    def test_a_hook_that_crashes_holds(self):
        with mock.patch.object(human_line, "hook", side_effect=RuntimeError("boom")), \
                mock.patch.object(sys, "stdin", io.StringIO("{}")), redirect_stderr(io.StringIO()):
            self.assertEqual(human_line._entry(["hook", "--ledger", self.path]), 2)


class HookCommand(unittest.TestCase):
    """The hook as Claude Code runs it: the settings JSON's command in a shell,
    Claude Code's JSON on stdin, exit 2 to block. The harness below runs the
    Bash command only when the hook exits 0, as the PreToolUse contract says."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.ledger = str(self.dir / "state" / "ledger.jsonl")
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.ran = self.dir / "ran"
        stub = self.bin / "aws"
        stub.write_text("#!/bin/sh\necho \"$@\" >> %s\n" % shlex.quote(str(self.ran)))
        stub.chmod(0o755)
        self.env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        self.env.pop("LOOM_HOME", None)
        self.env.pop(human_line.LEDGER, None)

    def hook_command(self, root: str = str(ROOT)) -> str:
        made = json.loads(human_line.settings(root, "lane-claude", self.ledger))
        entry = made["hooks"]["PreToolUse"][0]
        self.assertEqual(entry["matcher"], "Bash")
        return entry["hooks"][0]["command"]

    def run_tool(self, command: str, hook_command: str = "") -> subprocess.CompletedProcess:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                              "cwd": str(self.dir), "hook_event_name": "PreToolUse"})
        hooked = subprocess.run(["sh", "-c", hook_command or self.hook_command()], input=payload,
                                env=self.env, capture_output=True, text=True, timeout=60)
        if hooked.returncode == 0:
            subprocess.run(["sh", "-c", command], env=self.env, cwd=self.dir, timeout=60, check=False)
        return hooked

    def test_a_held_deletion_never_reaches_the_cli(self):
        hooked = self.run_tool("aws s3 rm s3://bucket/key")
        self.assertEqual(hooked.returncode, 2)
        self.assertIn("did not run", hooked.stderr)
        self.assertFalse(self.ran.exists())
        lines = Path(self.ledger).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["command"], "aws s3 rm s3://bucket/key")

    def test_a_read_runs(self):
        self.assertEqual(self.run_tool("aws s3 ls s3://bucket").returncode, 0)
        self.assertEqual(self.ran.read_text(), "s3 ls s3://bucket\n")

    def test_the_operator_clears_it_and_it_runs_once(self):
        self.run_tool("aws s3 rm s3://bucket/key")
        ident = json.loads(Path(self.ledger).read_text())["id"]
        cleared = subprocess.run([sys.executable, "-m", "bus.human_line", "clear", ident, "--ledger", self.ledger],
                                 cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(self.run_tool("aws s3 rm s3://bucket/key").returncode, 0)
        self.assertEqual(self.run_tool("aws s3 rm s3://bucket/key").returncode, 2)
        self.assertEqual(self.ran.read_text(), "s3 rm s3://bucket/key\n")

    def test_a_hook_that_cannot_start_holds(self):
        broken = self.dir / "python-bin"
        broken.mkdir()
        python = broken / "python3"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        self.env["PATH"] = "%s:%s" % (broken, self.env["PATH"])
        hooked = self.run_tool("aws s3 rm s3://bucket/key")
        self.assertEqual(hooked.returncode, 2)
        self.assertFalse(self.ran.exists())

    def test_settings_refuse_a_root_or_source_they_cannot_trust(self):
        with self.assertRaises(ValueError):
            human_line.settings(str(self.dir), "lane-claude")
        with self.assertRaises(ValueError):
            human_line.settings(str(ROOT), "lane; rm -rf /")
        with self.assertRaises(ValueError):
            human_line.settings(str(ROOT), "lane-claude", "relative/ledger.jsonl")


if __name__ == "__main__":
    unittest.main()
