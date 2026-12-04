"""Loom refuses a write onto a pull request another agent has claimed.

Every agent marks the pull request it works with its own claim:<name> label.
The fleet's one guard, lanes/github-bin/claim_guard.py (a byte-identical copy
of the canonical one its header names), runs in the gh wrapper before
`gh pr edit|merge|close|ready|update-branch|review` and `gh api`, and in the
lane runner before its push (tests/test_run_lane.py). A Loom station's lanes
are the identity loom:<operator login>, which owns claim:<operator login>.
"""

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from bus import tickets

LANES = Path(__file__).resolve().parent.parent / "lanes"
WRAPPER = LANES / "github-bin" / "gh"
GUARD = LANES / "github-bin" / "claim_guard.py"
AUTH = LANES / "github_auth.sh"

# The real gh: `api repos/O/R/pulls/N` answers $FAKE_PULL (a JSON file), a
# branch listing answers $FAKE_PULLS, and $FAKE_API_FAIL fails every read.
# Every call is logged, so a test sees whether the write itself ran.
REAL_GH = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >> "$FAKE_LOG"
if [ "$1" = api ]; then
  [ -z "${FAKE_API_FAIL:-}" ] || { echo "HTTP 502: Bad Gateway" >&2; exit 1; }
  case "$2" in
    repos/*/issues/[0-9]*) cat "$FAKE_PULL"; exit 0 ;;
    repos/*/pulls\\?*) cat "$FAKE_PULLS"; exit 0 ;;
  esac
fi
exit 0
"""


def stamp(seconds_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))


class LaneClaimGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "calls.log"
        (self.bin / "gh").write_text(REAL_GH)
        (self.bin / "gh").chmod(0o755)
        self.config = self.tmp / "gh-config"
        self.config.mkdir()
        self.pull(["claim:claude"])
        (self.tmp / "pulls.json").write_text("[]")

    def pull(self, labels, seconds_ago=60, state="open"):
        (self.tmp / "pull.json").write_text(json.dumps({
            "number": 7, "state": state, "updated_at": stamp(seconds_ago), "pull_request": {},
            "labels": [{"name": name} for name in labels]}))

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def env(self, **extra):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.tmp),
               "TMPDIR": str(self.tmp), "FAKE_LOG": str(self.log),
               "FAKE_PULL": str(self.tmp / "pull.json"),
               "FAKE_PULLS": str(self.tmp / "pulls.json"),
               "CLAIM_GUARD_CACHE": str(self.tmp / "cache"),
               "GH_TOKEN": "ghs_app", "GH_CONFIG_DIR": str(self.config),
               "LOOM_REAL_GH": str(self.bin / "gh"),
               "FLEET_CLAIM_IDENTITY": "loom:operator"}
        env.update(extra)
        return env

    def wrapped(self, *args, **env):
        return subprocess.run([str(WRAPPER), *args], env=self.env(**env), capture_output=True,
                              text=True, timeout=60)

    # the gh wrapper

    def test_a_merge_on_a_pull_request_another_agent_claimed_is_refused_before_gh_runs(self):
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo", "--squash")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("is claimed by claim:claude", run.stderr)
        self.assertIn("gh pr merge refused", run.stderr)
        self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7"])

    def test_flags_before_the_command_cannot_hide_a_merge(self):
        # The guard admits only listed shapes: a flag before the command or
        # subcommand is refused outright, and gh never runs.
        for n, args in enumerate((("--repo", "example/repo", "pr", "merge", "7"),
                                  ("pr", "-R", "example/repo", "merge", "7"),
                                  ("pr", "merge", "loom/7-branch", "-R", "example/repo"))):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                run = self.wrapped(*args, CLAIM_GUARD_CACHE=str(self.tmp / ("g%d" % n)))
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn("claim guard", run.stderr)
                self.assertNotIn("gh pr merge", "\n".join(self.calls()))
                self.assertNotIn("gh --repo", "\n".join(self.calls()))

    def test_a_missing_guard_refuses_every_call(self):
        bare = self.tmp / "bare-bin"
        bare.mkdir()
        shutil.copy(WRAPPER, bare / "gh")
        for args in (("pr", "merge", "7"), ("--repo", "example/repo", "issue", "close", "7"),
                     ("api", "-X", "PUT", "repos/example/repo/pulls/7/merge"), ("api", "user")):
            with self.subTest(args=args):
                run = subprocess.run([str(bare / "gh"), *args], env=self.env(), capture_output=True,
                                     text=True, timeout=60)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn("the claim guard", run.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_stdin_body_is_checked_and_handed_on(self):
        run = subprocess.run([str(WRAPPER), "api", "-X", "PATCH", "repos/example/repo/pulls/7",
                              "--input", "-"], env=self.env(), input='{"state": "closed"}',
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7"])
        self.pull(["claim:operator"])
        run = subprocess.run([str(WRAPPER), "api", "-X", "PATCH", "repos/example/repo/pulls/7",
                              "--input", "-"], env=self.env(CLAIM_GUARD_CACHE=str(self.tmp / "c2")),
                             input='{"state": "closed"}', capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(self.calls()[-1].startswith("gh api -X PATCH repos/example/repo/pulls/7 --input "),
                        self.calls())

    def test_issue_close_on_a_claimed_pull_request_is_refused(self):
        run = self.wrapped("issue", "close", "7", "-R", "example/repo")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7"])

    def test_every_guarded_write_is_refused_on_a_foreign_claim(self):
        for n, args in enumerate((("pr", "edit", "7", "-R", "example/repo", "--add-label", "x"),
                                  ("pr", "close", "7", "-R", "example/repo"),
                                  ("pr", "ready", "7", "-R", "example/repo"),
                                  ("pr", "update-branch", "7", "-R", "example/repo"),
                                  ("pr", "review", "7", "-R", "example/repo", "--approve"),
                                  ("api", "-X", "PUT", "repos/example/repo/pulls/7/merge"))):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                run = self.wrapped(*args, CLAIM_GUARD_CACHE=str(self.tmp / ("cache%d" % n)))
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7"])

    def test_the_stations_own_claim_is_admitted(self):
        self.pull(["claim:Operator"])
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7",
                                        "gh pr merge 7 -R example/repo"])

    def test_a_claim_idle_for_a_day_is_stale_and_admitted(self):
        self.pull(["claim:claude"], seconds_ago=25 * 3600)
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("which is stale; taking it over", run.stderr)
        self.assertIn("gh pr merge 7 -R example/repo", self.calls())

    def test_no_open_pull_request_is_admitted(self):
        self.pull(["claim:claude"], state="closed")
        run = self.wrapped("api", "-X", "PUT", "repos/example/repo/pulls/7/update-branch")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("gh api -X PUT repos/example/repo/pulls/7/update-branch", self.calls())

    def test_an_open_pull_request_with_no_claim_is_admitted(self):
        self.pull(["loom:pr", "class:logic"])
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls(), ["gh api repos/example/repo/issues/7",
                                        "gh pr merge 7 -R example/repo"])

    def test_a_github_read_that_fails_refuses_the_write(self):
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo", FAKE_API_FAIL="1")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("could not be read", run.stderr)
        self.assertNotIn("gh pr merge 7 -R example/repo", self.calls())

    def test_no_identity_owns_no_claim(self):
        self.pull(["claim:operator"])
        run = self.wrapped("pr", "merge", "7", "-R", "example/repo", FLEET_CLAIM_IDENTITY="")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertNotIn("gh pr merge 7 -R example/repo", self.calls())

    def test_reads_and_other_commands_run_without_a_claim_read(self):
        for args in (("api", "repos/example/repo/pulls/7"), ("pr", "view", "7"),
                     ("pr", "review", "7", "-R", "example/repo", "--comment", "--body", "note"),
                     ("issue", "view", "7")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                run = self.wrapped(*args)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.calls(), ["gh %s" % " ".join(args)])

    # the runner's push check and its identity

    def sourced(self, script, **env):
        body = '. %s\ngithub_auth_init %s || exit 7\n%s' % (AUTH, LANES, script)
        full = self.env(**env)
        for name in ("GH_TOKEN", "GH_CONFIG_DIR", "LOOM_REAL_GH", "FLEET_CLAIM_IDENTITY"):
            full.pop(name)
        full.update(env)
        return subprocess.run(["bash", "-c", body], env=full, capture_output=True, text=True,
                              timeout=60)

    def test_init_takes_the_identity_from_the_first_person_brief_author(self):
        for authors, want in (("loom-lanes[bot], Operator other", "loom:operator"),
                              ("operator", "loom:operator"),
                              ("loom-lanes[bot]", "unset"), ("", "unset")):
            with self.subTest(authors=authors):
                run = self.sourced('echo "${FLEET_CLAIM_IDENTITY-unset}"',
                                   LOOM_BRIEF_AUTHORS=authors)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.strip(), want)

    def test_a_claim_label_sets_the_identity_and_anything_else_unsets_it(self):
        run = self.sourced('github_auth_claim claim:Lane-Op; echo "$FLEET_CLAIM_IDENTITY"\n'
                           'github_auth_claim "claim:a b"; echo "${FLEET_CLAIM_IDENTITY-unset}"\n'
                           'github_auth_claim operator; echo "${FLEET_CLAIM_IDENTITY-unset}"',
                           LOOM_BRIEF_AUTHORS="operator")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["loom:lane-op", "unset", "unset"])

    def test_the_push_check_refuses_a_branch_another_agent_claimed(self):
        (self.tmp / "pulls.json").write_text(json.dumps([{
            "number": 7, "state": "open", "updated_at": stamp(60),
            "labels": [{"name": "claim:claude"}]}]))
        check = ('github_auth_claim_guard check --repo example/repo --branch loom/7-x'
                 ' --action "push to loom/7-x"; echo "rc=$?"')
        run = self.sourced(check, LOOM_BRIEF_AUTHORS="operator")
        self.assertIn("rc=1", run.stdout)
        self.assertIn("push to loom/7-x refused", run.stderr)
        (self.tmp / "pulls.json").write_text("[]")
        run = self.sourced(check, LOOM_BRIEF_AUTHORS="operator",
                           CLAIM_GUARD_CACHE=str(self.tmp / "cache2"))
        self.assertIn("rc=0", run.stdout, run.stderr)

    # the brief

    def test_a_brief_names_the_stations_claim_and_a_ticket_cannot(self):
        issue = {"number": 42, "title": "Fix it", "labels": [],
                 "body": "Claim: claim:claude\nDifficulty: medium\n\n## Why\nBroken.\n"}
        brief = tickets.render_brief("example/repo", issue, "codex", 1, claim="claim:operator")
        head = brief.split("\n\n")[1].splitlines()
        self.assertIn("Claim: claim:operator", head)
        self.assertNotIn("claim:claude", brief.split("\n\n# T42")[0])
        bare = tickets.render_brief("example/repo", issue, "codex", 1)
        self.assertFalse(any(line.startswith("Claim:") for line in bare.split("\n\n")[1].splitlines()))

    def test_the_guard_is_the_canonical_copy(self):
        text = GUARD.read_text()
        self.assertTrue(any(line.startswith("Canonical copy: ")
                            for line in text.splitlines()[:5]), text[:300])
        self.assertIn('LOOM = re.compile(r"loom:([a-z0-9][a-z0-9-]*)")', text)


if __name__ == "__main__":
    unittest.main()
