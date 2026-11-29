"""Tests for confidential repo lane allowlist and fail-closed routing (#3063)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bus import brain, confidential, factory, incident_probe, invariants, rewrite, runners, station
from bus.github import Response


class _FakeGH:
    """Minimal GitHub stub for factory, station, brain and invariant tests."""

    def __init__(self, issues=None, comments=None, private_repos=None, pulls=None):
        self.issues = dict(issues or {})
        self.comments = dict(comments or {})
        self.private_repos = set(private_repos or ())
        self.pulls = dict(pulls or {})
        self.posts = []
        self.puts = []
        self.patches = []
        self.created_issues = []
        self.status_in_body = False
        self.api = "https://api.github.com"

    def rest(self, method, path, body=None, ok=()):
        if method == "GET" and path.startswith("/repos/") and path.count("/") == 3:
            repo = path[len("/repos/"):]
            return Response(200, {"id": 987654, "private": repo in self.private_repos}, {})
        if method == "GET" and "/issues/" in path and path.endswith("/comments"):
            parts = path.split("/")
            key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
            return Response(200, list(self.comments.get(key, [])), {})
        if method == "GET" and "/issues/" in path:
            parts = path.split("/")
            key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
            issue = self.issues.get(key, {})
            return Response(200 if issue else 404, issue, {})
        if method == "GET" and "/pulls/" in path:
            parts = path.split("/")
            key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
            return Response(200, self.pulls.get(key, {}), {})
        if method == "PUT":
            self.puts.append((path, body))
            if "/issues/" in path and path.endswith("/labels"):
                parts = path.split("/")
                key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
                if key in self.issues:
                    self.issues[key]["labels"] = [{"name": n} for n in body.get("labels", [])]
            return Response(200, body or {}, {})
        if method == "PATCH":
            self.patches.append((path, body))
            return Response(200, body or {}, {})
        if method == "POST":
            self.posts.append((path, body))
            if path.endswith("/issues"):
                num = 100 + len(self.created_issues)
                rec = {"number": num, "title": body.get("title", ""), "body": body.get("body", ""),
                       "labels": [{"name": n} for n in body.get("labels", [])], "state": "open"}
                self.created_issues.append(rec)
                return Response(201, rec, {})
            if "/issues/" in path and path.endswith("/comments"):
                parts = path.split("/")
                key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
                cid = 500 + len(self.posts)
                comment = {"id": cid, "body": body.get("body", ""),
                           "user": {"login": "loom-station[bot]"},
                           "created_at": "2026-11-29T12:00:00Z"}
                self.comments.setdefault(key, []).append(comment)
                return Response(201, comment, {})
            return Response(200, body or {}, {})
        return Response(200, {}, {})

    def paginate(self, path, params=None):
        if "/issues/" in path and path.endswith("/comments"):
            parts = path.split("/")
            key = ("%s/%s" % (parts[2], parts[3]), int(parts[5]))
            return list(self.comments.get(key, []))
        if "/issues?" in path or path.endswith("/issues"):
            parts = path.split("/")
            repo = "%s/%s" % (parts[2], parts[3])
            return [v for (r, _), v in self.issues.items() if r == repo]
        if "/pulls" in path:
            parts = path.split("/")
            repo = "%s/%s" % (parts[2], parts[3])
            return [v for (r, _), v in self.pulls.items() if r == repo]
        return []


def _ticket_issue(number: int, state: str = "loom:queued", lane: str = "",
                  body: str = "", extra_labels=()) -> dict:
    labs = ["loom:ticket", state] + (["lane:" + lane] if lane else []) + list(extra_labels)
    if not body:
        body = (
            "Difficulty: medium\nBase: main\n\n"
            "## Why\nThis confidential ticket explains why the change is needed.\n\n"
            "## What\nImplement the scoped confidential change cleanly.\n\n"
            "## Acceptance criteria\n- [ ] `pytest tests/test_confidential.py` passes.\n\n"
            "## Size\nS\n\n## Out of scope\nUnrelated refactors outside this change.\n"
        )
    return {
        "number": number,
        "title": "Confidential ticket #%d" % number,
        "state": "open",
        "body": body,
        "labels": [{"name": n} for n in labs],
        "user": {"login": "loom-brain[bot]"},
        "created_at": "2026-11-29T00:00:00Z",
        "updated_at": "2026-11-29T00:00:00Z",
        "comments": 0,
    }


class TestConfidentialRule(unittest.TestCase):
    def test_unlisted_and_empty_allowlist_fail_closed(self):
        env = {"LOOM_CONFIDENTIAL_REPOS": "acme/secret-biz", "LOOM_CONFIDENTIAL_LANES": ""}
        for lane in ("anthropic", "claude", "codex", "spark", "opencode-go", "agy"):
            self.assertFalse(confidential.lane_may_read(lane, "acme/secret-biz", private=True, env=env), lane)
            self.assertFalse(confidential.lane_may_read(lane, "acme/secret-biz", private=False, env=env), lane)

    def test_allowlist_permits_listed_lanes_and_slots_only(self):
        env = {
            "LOOM_CONFIDENTIAL_REPOS": "acme/secret-biz",
            "LOOM_CONFIDENTIAL_LANES": "acme/secret-biz=anthropic,codex",
        }
        self.assertTrue(confidential.lane_may_read("anthropic", "acme/secret-biz", env=env))
        self.assertTrue(confidential.lane_may_read("anthropic-2", "acme/secret-biz", env=env))
        self.assertTrue(confidential.lane_may_read("codex", "acme/secret-biz", env=env))
        self.assertTrue(confidential.lane_may_read("codex-3", "acme/secret-biz", env=env))
        self.assertFalse(confidential.lane_may_read("claude", "acme/secret-biz", env=env))
        self.assertFalse(confidential.lane_may_read("claude-2", "acme/secret-biz", env=env))
        self.assertFalse(confidential.lane_may_read("spark", "acme/secret-biz", env=env))

    def test_slot_specific_allowlist_does_not_widen_to_sibling_slots(self):
        env = {
            "LOOM_CONFIDENTIAL_REPOS": "acme/secret-biz",
            "LOOM_CONFIDENTIAL_LANES": "acme/secret-biz=codex-2",
        }
        self.assertTrue(confidential.lane_may_read("codex-2", "acme/secret-biz", env=env))
        self.assertFalse(confidential.lane_may_read("codex", "acme/secret-biz", env=env))
        self.assertFalse(confidential.lane_may_read("codex-3", "acme/secret-biz", env=env))

    def test_always_refused_lanes_blocked_even_if_allowlisted(self):
        mistaken = [
            "zen", "zai", "copilot", "agy", "muse",
            "free-ollama", "free-gemma", "free-nvidia", "free-kilo", "free-groq", "free-openrouter",
            "openrouter", "workersai", "tinker",
            "opencode-go", "opencode-go-1", "opencode-go-2", "opencode-go-3", "opencode-go-4",
            "codex-5", "codex-6",
        ]
        env = {
            "LOOM_CONFIDENTIAL_REPOS": "acme/secret-biz",
            "LOOM_CONFIDENTIAL_LANES": "acme/secret-biz=" + ",".join(mistaken),
            "LOOM_RUNNER_SLOTS": "codex-5",
            "LOOM_PUBLIC_ONLY_SLOTS": "codex-6",
        }
        for lane in mistaken:
            self.assertFalse(confidential.lane_may_read(lane, "acme/secret-biz", env=env), lane)

    def test_non_confidential_repo_preserves_existing_behavior(self):
        env = {
            "LOOM_CONFIDENTIAL_REPOS": "acme/secret-biz",
            "LOOM_CONFIDENTIAL_LANES": "acme/secret-biz=anthropic",
        }
        # Non-confidential private repo still allows claude, codex, spark, opencode-go (non-contributor)
        self.assertTrue(confidential.lane_may_read("claude", "acme/other-priv", private=True, env=env))
        self.assertTrue(confidential.lane_may_read("opencode-go", "acme/other-priv", private=True,
                                                   model="opencode-go/kimi", env=env))
        self.assertFalse(confidential.lane_may_read("agy", "acme/other-priv", private=True, env=env))
        # Non-confidential public repo allows all lanes
        self.assertTrue(confidential.lane_may_read("agy", "acme/other-pub", private=False, env=env))
        self.assertTrue(confidential.lane_may_read("zen", "acme/other-pub", private=False, env=env))


class TestFactoryConfidentialRouting(unittest.TestCase):
    def _make_factory(self, gh, repo, available):
        f = factory.Factory(
            gh, [repo],
            available=set(available),
            trusted={"loom-brain[bot]", "loom-station[bot]"},
            now=1700000000.0,
        )
        return f

    def test_empty_allowlist_zero_dispatches_and_single_status_line(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(10, state="loom:queued")
        gh = _FakeGH(issues={(repo, 10): issue}, private_repos={repo})
        env = {"LOOM_CONFIDENTIAL_REPOS": repo, "LOOM_CONFIDENTIAL_LANES": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            f = self._make_factory(gh, repo, ["anthropic", "claude", "codex", "spark"])
            f.assign_queued()
            f.assign_queued()
        # No lane label assigned, still queued
        labels = [x["name"] for x in gh.issues[(repo, 10)]["labels"]]
        self.assertIn("loom:queued", labels)
        self.assertFalse(any(x.startswith("lane:") for x in labels))
        # Exactly one refusal status line recorded across two passes
        refusals = [c for c in gh.comments.get((repo, 10), [])
                    if confidential.CONFIDENTIAL_REFUSAL_PREFIX in c.get("body", "")]
        self.assertEqual(len(refusals), 1)

    def test_queued_and_rung_climb_stay_within_allowlist(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(11, state="loom:queued")
        gh = _FakeGH(issues={(repo, 11): issue}, private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            f = self._make_factory(gh, repo, ["spark", "claude", "anthropic", "codex"])
            f.assign_queued()
            labels = [x["name"] for x in gh.issues[(repo, 11)]["labels"]]
            self.assertIn("lane:codex", labels)
            # Every CLIMB rung returned by _rung_lanes contains only codex slots
            for n in range(1, len(factory.CLIMB) + 1):
                for lane in f._rung_lanes(repo, n):
                    self.assertTrue(lane == "codex" or lane.startswith("codex-"), lane)

    def test_fix_round_never_falls_back_to_unlisted_lane(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(12, state="loom:pr", lane="claude")
        gh = _FakeGH(issues={(repo, 12): issue}, private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        fix_calls = []
        with mock.patch.dict(os.environ, env, clear=False):
            f = self._make_factory(gh, repo, ["spark", "claude", "codex"])
            f.fix = lambda *args, **kw: (fix_calls.append(kw.get("lane")), True)[1]
            f._open_round(repo, 99, issue, "fix review threads")
        self.assertEqual(fix_calls, ["codex"])

    def test_fix_round_refused_when_allowlist_empty(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(13, state="loom:pr", lane="claude")
        gh = _FakeGH(issues={(repo, 13): issue}, private_repos={repo})
        env = {"LOOM_CONFIDENTIAL_REPOS": repo, "LOOM_CONFIDENTIAL_LANES": ""}
        fix_calls = []
        with mock.patch.dict(os.environ, env, clear=False):
            f = self._make_factory(gh, repo, ["spark", "claude", "codex"])
            f.fix = lambda *args, **kw: (fix_calls.append(kw.get("lane")), True)[1]
            res = f._open_round(repo, 99, issue, "fix review threads")
        self.assertFalse(res)
        self.assertEqual(fix_calls, [])

    def test_climb_only_picks_allowlisted_lane_and_refuses_empty(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(14, state="loom:briefed", lane="codex")
        gh = _FakeGH(issues={(repo, 14): issue}, private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            f = self._make_factory(gh, repo, ["spark", "claude", "anthropic", "codex"])
            picked = f._climb(repo, issue, [], "failed on rung 1")
            self.assertTrue(picked == "codex" or (picked and picked.startswith("codex-")), picked)
            labels = [x["name"] for x in gh.issues[(repo, 14)]["labels"]]
            self.assertFalse(any(x.startswith("lane:claude") or x.startswith("lane:spark") for x in labels))
        # Empty allowlist refuses to climb anywhere
        issue_empty = _ticket_issue(15, state="loom:briefed", lane="codex")
        gh_empty = _FakeGH(issues={(repo, 15): issue_empty}, private_repos={repo})
        with mock.patch.dict(os.environ, {"LOOM_CONFIDENTIAL_REPOS": repo, "LOOM_CONFIDENTIAL_LANES": ""}, clear=False):
            f_empty = self._make_factory(gh_empty, repo, ["spark", "claude", "anthropic", "codex"])
            self.assertIsNone(f_empty._climb(repo, issue_empty, [], "failed"))


class TestStationConfidentialClaimAndRetry(unittest.TestCase):
    def _make_station(self, home, gh, repo):
        settings = station.Settings(
            home=home,
            repos=[repo],
            authors=["loom-brain[bot]", "loom-station[bot]"],
            owners=["acme"],
            self_repo="quadseven/loom",
        )
        return station.Station(gh, settings, now=1700000000.0)

    def test_claim_refuses_unlisted_lane_and_requeues_with_status_line(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(20, state="loom:briefed", lane="claude")
        gh = _FakeGH(issues={(repo, 20): issue}, private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, env, clear=False):
            st = self._make_station(home, gh, repo)
            st._check_trust = lambda r, i: (True, "")
            claimed = st._try_ticket(repo, "claude", issue, ["claude", "codex"])
        self.assertFalse(claimed)
        labels = [x["name"] for x in gh.issues[(repo, 20)]["labels"]]
        self.assertIn("loom:queued", labels)
        self.assertNotIn("lane:claude", labels)
        refusals = [c for c in gh.comments.get((repo, 20), [])
                    if confidential.CONFIDENTIAL_REFUSAL_PREFIX in c.get("body", "")]
        self.assertEqual(len(refusals), 1)

    def test_retry_eligible_never_picks_unlisted_lane(self):
        repo = "acme/secret-biz"
        gh = _FakeGH(private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=anthropic,codex" % repo,
        }
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, env, clear=False):
            st = self._make_station(home, gh, repo)
            st._code_ready = lambda lane, model: True
            st._heartbeat_ok = lambda lane: True
            self.assertTrue(st._retry_eligible(repo, "anthropic", "codex", "logic", "", {}))
            self.assertFalse(st._retry_eligible(repo, "claude", "codex", "logic", "", {}))
            self.assertFalse(st._retry_eligible(repo, "spark", "codex", "logic", "", {}))
            self.assertFalse(st._retry_eligible(repo, "opencode-go", "codex", "logic", "", {}))

    def test_runner_dispatch_refuses_confidential_repo_even_if_public(self):
        repo = "acme/secret-biz"
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex-5" % repo,
            "LOOM_RUNNER_SLOTS": "codex-5",
        }
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, env, clear=False):
            inbox = Path(home) / "briefs" / "codex-5"
            inbox.mkdir(parents=True)
            (inbox / "acme.secret-biz-1.md").write_text("Repo: %s\nTicket: 1\n" % repo, encoding="utf-8")
            gh = _FakeGH(private_repos=set())
            d = runners.Runners(gh, home, "quadseven/loom", ["codex-5"], env,
                                public=lambda r: True, say=lambda msg: None,
                                actor="loom-station[bot]")
            ledger = d.load()
            d._dispatch(ledger, "codex-5", "acme.secret-biz-1")
            self.assertEqual(ledger["runs"]["codex-5/acme.secret-biz-1"]["state"], "refused")

    def test_runaway_release_and_queued_lanes_respect_allowlist(self):
        repo = "acme/secret-biz"
        issue = _ticket_issue(21, state="loom:queued", extra_labels=(station.RUNAWAY,))
        gh = _FakeGH(
            issues={(repo, 21): issue},
            comments={(repo, 21): [{
                "id": 1,
                "body": "<!-- loom:dead-lane -->\nHeld on dead lane claude (0 of 3 runs succeeded).",
                "user": {"login": "loom-station[bot]"},
                "created_at": "2026-11-29T10:00:00Z",
            }]},
            private_repos={repo},
        )
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, env, clear=False):
            st = self._make_station(home, gh, repo)
            with mock.patch("bus.factory.dead_lane", return_value="claude"):
                st._release_one_runaway(repo, issue, ["claude", "spark", "codex"], {"claude": (9, "dead")}, set())
            labels = [x["name"] for x in gh.issues[(repo, 21)]["labels"]]
            self.assertIn("lane:codex", labels)
            self.assertNotIn("lane:claude", labels)

            q_issue = _ticket_issue(22, state="loom:queued")
            gh.issues[(repo, 22)] = q_issue
            qlanes = st._queued_lanes(repo, [q_issue], {})
            self.assertTrue(qlanes)
            self.assertTrue(all(x == "codex" or x.startswith("codex-") for x in qlanes), qlanes)
            inv_q = st._invariant_queued()
            for _, lanes in inv_q:
                self.assertTrue(all(x == "codex" or x.startswith("codex-") for x in lanes), lanes)


class TestBrainStepsAndInvariant(unittest.TestCase):
    def test_triage_rewrite_filters_to_listed_lanes_and_fails_closed(self):
        repo = "acme/secret-biz"
        pub_cmd = "lanes/rewrite_agent.sh - zen/free"
        priv_cmd = "lanes/rewrite_agent.sh - codex/gpt-6,claude/claude-opus-5-5,opencode-go/kimi"
        env_codex = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        self.assertEqual(
            rewrite.command_for(pub_cmd, priv_cmd, private=True, repo=repo, env=env_codex),
            "lanes/rewrite_agent.sh - codex/gpt-6",
        )
        # Even if private=False is passed, confidential repo still enforces allowlist
        self.assertEqual(
            rewrite.command_for(pub_cmd, priv_cmd, private=False, repo=repo, env=env_codex),
            "lanes/rewrite_agent.sh - codex/gpt-6",
        )
        # Empty allowlist fails closed
        env_empty = {"LOOM_CONFIDENTIAL_REPOS": repo, "LOOM_CONFIDENTIAL_LANES": ""}
        self.assertEqual(
            rewrite.command_for(pub_cmd, priv_cmd, private=True, repo=repo, env=env_empty),
            "",
        )

    def test_brain_ladder_for_briefing_and_digest_uses_listed_lanes_only(self):
        repo = "acme/secret-biz"
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        self.assertEqual(
            confidential.filter_brain_lanes(["claude", "codex", "spark"], ["acme/pub", repo], env=env),
            ["codex"],
        )
        # Empty allowlist yields zero brain lanes (fails closed)
        env_empty = {"LOOM_CONFIDENTIAL_REPOS": repo, "LOOM_CONFIDENTIAL_LANES": ""}
        self.assertEqual(
            confidential.filter_brain_lanes(["claude", "codex", "spark"], ["acme/pub", repo], env=env_empty),
            [],
        )
        # CLI helper used by lanes/mac/brain.sh
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "bus.confidential", "brain-lanes",
             "--repos", "acme/pub %s" % repo, "--ladder", "claude codex spark"],
            capture_output=True, text=True, check=True,
            env={**os.environ, **env},
        )
        self.assertEqual(proc.stdout.strip(), "codex")

    def test_brain_brief_refuses_unlisted_lane_on_confidential_repo(self):
        repo = "acme/secret-biz"
        gh = _FakeGH(private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        body = (
            "## Why\nThis confidential ticket explains why the change is needed.\n\n"
            "## What\nImplement the scoped confidential change cleanly.\n\n"
            "## Acceptance criteria\n- [ ] `pytest tests/test_confidential.py` passes.\n\n"
            "## Size\nS\n\n## Out of scope\nUnrelated refactors outside this change.\n"
        )
        with self.assertRaises(ValueError) as ctx:
            brain.brief(gh, repo, 1, "Test title", body, lane="claude", difficulty="medium", env=env)
        self.assertIn("confidential allowlist", str(ctx.exception))

    def test_invariant_files_alias_only_incident_for_unlisted_lane_run(self):
        repo = "acme/secret-biz"
        alias = incident_probe.repo_alias(987654)
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        facts = invariants.Facts(
            now=1700000000.0,
            runs=[
                invariants.Run("codex", True, 1699999000.0, "", repo=repo, model="gpt-6", alias=alias),
                invariants.Run("claude", True, 1699999500.0, "", repo=repo, model="claude-opus-5-5", alias=alias),
            ],
        )
        with mock.patch.dict(os.environ, env, clear=False):
            breaches = invariants.confidential_unlisted_lane(facts)
        self.assertEqual(len(breaches), 1)
        b = breaches[0]
        self.assertEqual(b.invariant, invariants.CONFIDENTIAL_UNLISTED_LANE)
        # Alias appears, raw repo name never appears in title, evidence, or subject
        self.assertIn(alias, b.title)
        joined = "\n".join([b.title, b.subject, b.where] + list(b.evidence))
        self.assertNotIn("acme", joined)
        self.assertNotIn("secret-biz", joined)

        # Filing through Filer produces an alias-only issue with zero repo leakage
        gh = _FakeGH()
        filer = invariants.Filer(gh, "quadseven/loom", 1, {}, now=1700000000.0,
                                 say=lambda msg: None)
        filer.run(breaches)
        self.assertEqual(len(gh.created_issues), 1)
        created = gh.created_issues[0]
        self.assertIn(alias, created["title"])
        self.assertIn("private repo %s" % alias, created["body"])
        self.assertNotIn("acme", created["title"] + created["body"])
        self.assertNotIn("secret-biz", created["title"] + created["body"])

    def test_station_invariant_runs_reads_brief_repo_and_runner_ledger(self):
        repo = "acme/secret-biz"
        alias = incident_probe.repo_alias(987654)
        gh = _FakeGH(private_repos={repo})
        env = {
            "LOOM_CONFIDENTIAL_REPOS": repo,
            "LOOM_CONFIDENTIAL_LANES": "%s=codex" % repo,
        }
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, env, clear=False):
            done_dir = Path(home) / "briefs" / "claude" / "done"
            done_dir.mkdir(parents=True)
            brief = done_dir / "acme.secret-biz-42.md"
            brief.write_text("Repo: %s\nModel: claude-opus-5-5\n" % repo, encoding="utf-8")
            os.utime(brief, (1699999500.0, 1699999500.0))

            runner_dir = Path(home) / "state" / "runners"
            runner_dir.mkdir(parents=True)
            (runner_dir / "runs.json").write_text(json.dumps({
                "runs": {
                    "codex-5/acme.secret-biz-43": {
                        "slot": "codex-5", "repo": repo, "at": 1699999600.0, "state": "dispatched",
                    }
                }
            }), encoding="utf-8")

            settings = station.Settings(
                home=home, repos=[repo],
                authors=["loom-brain[bot]", "loom-station[bot]"],
                owners=["acme"],
                self_repo="quadseven/loom",
            )
            st = station.Station(gh, settings, now=1700000000.0)
            runs = st._invariant_runs()
            facts = invariants.Facts(now=1700000000.0, runs=runs)
            breaches = invariants.confidential_unlisted_lane(facts)
        self.assertEqual(len(breaches), 2)
        for b in breaches:
            self.assertIn(alias, b.title)
            self.assertNotIn("secret-biz", b.title + "\n".join(b.evidence))


if __name__ == "__main__":
    unittest.main()
