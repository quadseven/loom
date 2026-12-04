"""The write-time text check for gh-path lane writers (loom#3845).

A lane that posts with the gh CLI never passes through the bus write guard
(loom#3843). bus/check_text.py, run through lanes/public_text.sh, refuses a
title, body or comment that breaks the guard's rules before any API write,
naming the rule and never the matched text.

The deny-list contents never appear here: the names are invented
placeholders, and every reference is built, never written as a literal
`owner/name#N` (the leak scan refuses that shape in fixtures).
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bus import github, text
from bus.github import GitHub

ROOT = Path(__file__).resolve().parent.parent
TRACKER = "hidden-tracker"
NAME = "Placeholdername"
OWNER = "example-owner"
DENY = "%s\n%s\n" % (NAME, TRACKER)


def ref(repo, number):
    return "%s#%d" % (repo, number)


class PublicWriteRuleTest(unittest.TestCase):
    def test_each_rule_is_named_and_never_the_text(self):
        cases = {
            "See " + ref(OWNER + "/" + TRACKER, 4) + " for the cause.": "private tracker reference",
            "See " + ref(TRACKER, 4) + " for the cause.": "private tracker reference",
            "Asked %s about it." % NAME.lower(): "deny-listed identifier",
            "token=" + "x" * 20: "credential shape",
            "It runs on box.internal now.": "private hostname",
        }
        for value, rule in cases.items():
            with self.subTest(rule=rule):
                found = text.public_write_rule(value, [NAME, TRACKER])
                self.assertEqual(found, rule)
                self.assertNotIn(NAME.lower(), found.lower())
                self.assertNotIn(TRACKER, found)

    def test_clean_text_and_a_term_inside_a_longer_word_pass(self):
        self.assertIsNone(text.public_write_rule("Refs #12. The lane opened a PR.", [NAME, TRACKER]))
        self.assertIsNone(text.public_write_rule("x" + NAME + "y is one word.", [NAME]))


def fake_aws(folder, deny):
    """An AWS CLI stand-in that prints the deny-list, or fails when deny is None."""
    path = Path(folder) / "aws"
    if deny is None:
        path.write_text("#!/bin/sh\necho ParameterNotFound >&2\nexit 254\n")
    else:
        (Path(folder) / "deny").write_text(deny)
        path.write_text('#!/bin/sh\ncat "%s"\n' % (Path(folder) / "deny"))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class CheckTextCliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, name, value):
        path = self.tmp / name
        path.write_text(value)
        return str(path)

    def run_cli(self, *args, deny=DENY):
        env = dict(os.environ, LOOM_AWS_CLI=str(fake_aws(self.tmp, deny)),
                   PYTHONPATH=str(ROOT))
        return subprocess.run([sys.executable, "-B", "-m", "bus.check_text", *args],
                              cwd=str(ROOT), env=env, capture_output=True, text=True)

    def test_a_deny_listed_title_is_refused_naming_the_rule_only(self):
        result = self.run_cli("--title-file", self.write("t", "Fix the %s import" % NAME),
                              "--body-file", self.write("b", "Refs #12"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("the title holds a deny-listed identifier", result.stderr)
        self.assertNotIn(NAME, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_a_tracker_reference_in_a_body_is_refused(self):
        body = "Evidence sits in " + ref(OWNER + "/" + TRACKER, 42) + "."
        result = self.run_cli("--title-file", self.write("t", "Fix the import"),
                              "--body-file", self.write("b", body))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("the body holds a private tracker reference", result.stderr)
        self.assertNotIn(TRACKER, result.stderr)

    def test_comment_text_gets_the_same_checks(self):
        result = self.run_cli("--comment-file", self.write("c", "Seen in " + ref(TRACKER, 7)))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("the comment holds a private tracker reference", result.stderr)
        result = self.run_cli("--comment-file", self.write("c2", "The lane parked: tests failed."))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_unreadable_deny_list_checks_nothing_and_fails(self):
        result = self.run_cli("--comment-file", self.write("c", "Clean text."), deny=None)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("could not read the leak-scan deny-list", result.stderr)

    def test_no_text_given_is_a_usage_failure(self):
        self.assertEqual(self.run_cli().returncode, 2)


class SharedHelperShellTest(unittest.TestCase):
    """lanes/public_text.sh stops the write before gh runs."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        fake_aws(self.tmp, DENY)
        self.calls = self.tmp / "gh.calls"
        gh = self.tmp / "gh"
        gh.write_text('#!/bin/sh\nprintf "gh %%s\\n" "$*" >> "%s"\n' % self.calls)
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)

    def post_comment(self, body):
        (self.tmp / "comment").write_text(body)
        script = ('. "%s/lanes/public_text.sh"\ncd /\n'
                  'public_text_ok --comment-file "$1" && gh issue comment 3 --body-file "$1"\n' % ROOT)
        env = dict(os.environ, PATH="%s:%s" % (self.tmp, os.environ.get("PATH", "")))
        env.pop("LOOM_ROOT", None)
        env.pop("LOOM_SSM_DIR", None)
        return subprocess.run(["bash", "-c", script, "bash", str(self.tmp / "comment")],
                              env=env, capture_output=True, text=True)

    def test_a_deny_listed_comment_never_reaches_gh(self):
        result = self.post_comment("Asked %s to look." % NAME)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deny-listed identifier", result.stderr)
        self.assertNotIn(NAME, result.stderr)
        self.assertFalse(self.calls.exists(), "gh ran after a refusal")

    def test_a_clean_comment_is_posted(self):
        result = self.post_comment("The lane parked: tests failed.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh issue comment 3", self.calls.read_text())

    def test_the_opencode_lane_checks_its_pr_text_before_creating_the_pr(self):
        script = (ROOT / "lanes" / "opencode" / "run.sh").read_text()
        self.assertIn("public_text.sh", script)
        check = script.index("public_text_ok --title-file")
        self.assertLess(check, script.index("gh pr create"))


class SameDenyListTest(unittest.TestCase):
    def test_the_bus_guard_and_the_cli_read_one_loader(self):
        gh = GitHub("test-token")
        with mock.patch("bus.github.read_ssm", return_value=DENY) as read:
            self.assertEqual(gh._deny_terms_for_public_post(), [NAME, TRACKER])
            self.assertEqual(github.public_deny_terms(), [NAME, TRACKER])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len({c.args for c in read.call_args_list}), 1)


if __name__ == "__main__":
    unittest.main()
