"""RateLimited and GitHubOutage propagation tests and AST lint check."""
from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bus import brain, deploy_watch, factory, health, shadow, station  # noqa: E402
from bus.github import AppToken, GitHub, GitHubError, GitHubOutage, RateLimited  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "rate_limited_lint_baseline.txt"
EXAMPLE_REPO = "example-owner/example-repo"
EXAMPLE_PATH = "/repos/%s/issues/7" % EXAMPLE_REPO

# Explicitly isolated: code search has its own budget apart from the core API
# budget, so a refused search zeroes reads["searches"] without aborting the pass.
ALLOWLIST = frozenset({
    "bus/station.py:Station._code_search_hits",
})


def _catches(handler: ast.ExceptHandler, name: str) -> bool:
    if handler.type is None:
        return False
    if isinstance(handler.type, ast.Name):
        return handler.type.id == name
    if isinstance(handler.type, ast.Attribute):
        return handler.type.attr == name
    if isinstance(handler.type, ast.Tuple):
        return any(
            (isinstance(elt, ast.Name) and elt.id == name)
            or (isinstance(elt, ast.Attribute) and elt.attr == name)
            for elt in handler.type.elts
        )
    return False


def _reraises(handler: ast.ExceptHandler) -> bool:
    return (bool(handler.body)
            and isinstance(handler.body[-1], ast.Raise)
            and handler.body[-1].exc is None)


def _qualname(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    cur: ast.AST | None = node
    names: list[str] = []
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(cur.name)
    return ".".join(reversed(names)) or "<module>"


def scan_source(source: str, rel_path: str) -> list[tuple[int, str]]:
    """Return (lineno, qualname) for each unguarded except GitHubError in source."""
    tree = ast.parse(source, filename=rel_path)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        guarded = False
        for handler in node.handlers:
            if _catches(handler, "RateLimited") and _reraises(handler):
                guarded = True
            if _catches(handler, "GitHubError") and not guarded and not _reraises(handler):
                found.append((handler.lineno, _qualname(node, parents)))
    return sorted(found)


def scan_bus_modules(root: Path = REPO) -> dict[str, list[int]]:
    """Map 'bus/<file>.py:<qualname>' -> sorted line numbers of unguarded handlers."""
    found: dict[str, list[int]] = {}
    for path in sorted((root / "bus").glob("*.py")):
        rel = path.relative_to(root).as_posix()
        for lineno, qualname in scan_source(path.read_text(), rel):
            found.setdefault("%s:%s" % (rel, qualname), []).append(lineno)
    return found


def read_baseline(path: Path = BASELINE) -> set[str]:
    return {
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _rate_limited(msg: str = "rate limited") -> RateLimited:
    return RateLimited(msg, 403, "API rate limit exceeded", 1_900_000_000)


def _outage(msg: str = "GitHub outage") -> GitHubOutage:
    return GitHubOutage(msg, 503, "", 1_900_000_000)


class RateLimitedAstLintTest(unittest.TestCase):
    def test_no_unguarded_github_error_outside_allowlist_and_baseline(self):
        found = scan_bus_modules()
        baseline = read_baseline()
        permitted = baseline | ALLOWLIST
        unexpected = {k: v for k, v in found.items() if k not in permitted}
        self.assertFalse(
            unexpected,
            "unguarded except GitHubError handlers in bus/ (add `except RateLimited: raise`):\n"
            + "\n".join(
                "%s (lines %s)" % (key, ", ".join(str(n) for n in lines))
                for key, lines in sorted(unexpected.items())
            ),
        )
        stale = sorted(baseline - set(found))
        self.assertFalse(
            stale,
            "baseline entries now clean; delete them from tests/rate_limited_lint_baseline.txt:\n"
            + "\n".join(stale),
        )

    def test_fixture_flags_unguarded_handler_and_accepts_guarded_handler(self):
        bad = (
            "def f(gh):\n"
            "    try:\n"
            "        gh.rest('GET', '/repos/a/b')\n"
            "    except GitHubError:\n"
            "        return None\n"
        )
        good = (
            "def f(gh):\n"
            "    try:\n"
            "        gh.rest('GET', '/repos/a/b')\n"
            "    except RateLimited:\n"
            "        raise\n"
            "    except GitHubError:\n"
            "        return None\n"
        )
        self.assertEqual(scan_source(bad, "bus/example.py"), [(4, "f")])
        self.assertEqual(scan_source(good, "bus/example.py"), [])

    def test_fixture_scans_temporary_bus_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bus").mkdir()
            (root / "bus" / "sample.py").write_text(
                "def read(gh):\n"
                "    try:\n"
                "        gh.rest('GET', '/x')\n"
                "    except (GitHubError, ValueError):\n"
                "        return []\n"
            )
            self.assertEqual(scan_bus_modules(root), {"bus/sample.py:read": [4]})


class GitHubClientGuardsTest(unittest.TestCase):
    def test_exception_inheritance_stays_intact(self):
        self.assertTrue(issubclass(RateLimited, GitHubError))
        self.assertTrue(issubclass(GitHubOutage, RateLimited))

    def test_repo_visibility_does_not_cache_none_on_rate_limit_and_recovers(self):
        responses = [
            (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "100"}, b'{"message": "rate limit"}'),
            (200, {}, b'{"private": false}'),
            (201, {}, b'{"id": 1}'),
        ]
        transport = mock.Mock(side_effect=responses)
        gh = GitHub("t", transport=transport)
        gh._sleep = lambda _s: None
        with self.assertRaises(RateLimited):
            gh._repo_is_private_for_post(EXAMPLE_REPO)
        self.assertNotIn(EXAMPLE_REPO, gh._repo_private_cache)

        gh.limited_until = None
        self.assertFalse(gh._repo_is_private_for_post(EXAMPLE_REPO))
        self.assertIs(gh._repo_private_cache[EXAMPLE_REPO], False)
        with mock.patch.object(gh, "_deny_terms_for_public_post", return_value=[]), \
                mock.patch.object(gh, "_private_tracker_terms_for_public_post", return_value=["private-only"]):
            resp = gh.rest("POST", "/repos/%s/issues/7/comments" % EXAMPLE_REPO, {"body": "clean note"})
        self.assertEqual(resp.status, 201)

    def test_other_client_guards_propagate_rate_limited(self):
        gh = GitHub("t", transport=mock.Mock(side_effect=_rate_limited()))
        gh._sleep = lambda _s: None
        app = AppToken("123", "456", lambda: "unused", sign=lambda *_: b"sig")
        app_gh = GitHub(app, transport=mock.Mock(side_effect=_rate_limited()))
        app_gh._sleep = lambda _s: None

        with self.assertRaises(RateLimited):
            app_gh._guard_public_graphql_reply(
                "mutation { addPullRequestReviewThreadReply }",
                {"id": "PRRT_1", "body": "reply text"},
            )

        with self.assertRaises(RateLimited):
            gh._leave_thread(
                "/repos/%s/issues/7/comments" % EXAMPLE_REPO,
                {"id": 1},
            )
        self.assertEqual(gh.unsubscribe_failures, [])

        req = shadow.Request(action="close", repo=EXAMPLE_REPO, number=7, kind="issue", detail="", check=True)
        with self.assertRaises(RateLimited):
            gh._shadow_item(req)

        with self.assertRaises(RateLimited):
            app_gh._status_logins()


class StationPauseOnRateLimitTest(unittest.TestCase):
    def test_run_pass_skips_disk_guard_ask_on_rate_limit(self):
        gh = GitHub("t", transport=mock.Mock(side_effect=_rate_limited()))
        with tempfile.TemporaryDirectory() as tmp:
            st = station.Station(gh, station.Settings(tmp, [EXAMPLE_REPO], [], []))
            with mock.patch.multiple(
                st,
                start_remote_check_ticker=mock.DEFAULT,
                capture_pod_logs=mock.DEFAULT,
                sample_operator_budget=mock.DEFAULT,
                _budget_exhausted=mock.Mock(return_value=False),
                check_repo_access=mock.Mock(return_value=True),
                ask_operator_login=mock.Mock(side_effect=_rate_limited()),
                prune_trees=mock.DEFAULT,
                tend_watchdog=mock.DEFAULT,
                tend_disk=mock.DEFAULT,
                _check_disk_guard_ask=mock.DEFAULT,
                _tend_usage=mock.DEFAULT,
            ) as calls, self.assertRaises(RateLimited):
                st.run_pass()
            for step in ("prune_trees", "tend_watchdog", "tend_disk"):
                calls[step].assert_called_once_with()
            calls["_tend_usage"].assert_called_once_with(now=mock.ANY)
            calls["_check_disk_guard_ask"].assert_not_called()

    def test_locked_pass_skips_beat_renew_on_rate_limit_without_setting_github_outage(self):
        gh = GitHub("t", transport=mock.Mock(return_value=(200, {}, b"[]")))
        err = io.StringIO()
        outcome: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(station.station_beat.Guard, "verdict", return_value=""), \
                mock.patch.object(station.station_beat.Guard, "stamp"), \
                mock.patch.object(station.station_beat.Guard, "renew") as renew, \
                mock.patch.object(station.Station, "run_pass", side_effect=_rate_limited()), \
                contextlib.redirect_stderr(err):
            settings = station.Settings(tmp, [EXAMPLE_REPO], [], [], status_repo=EXAMPLE_REPO)
            code = station._locked_pass(settings, tmp, gh, {}, (), outcome)
        self.assertEqual(code, 0)
        renew.assert_not_called()
        self.assertNotIn("github_outage", outcome)
        self.assertIn("the pass stopped there", err.getvalue())

    def test_code_search_hits_remains_isolated_on_rate_limit(self):
        gh = GitHub("t", transport=mock.Mock(side_effect=_rate_limited()))
        with tempfile.TemporaryDirectory() as tmp:
            st = station.Station(gh, station.Settings(tmp, [EXAMPLE_REPO], [], []))
            reads = {"searches": 3}
            self.assertIsNone(st._code_search_hits(EXAMPLE_REPO, "needle", reads))
            self.assertEqual(reads["searches"], 0)


class DownstreamModulesPropagationTest(unittest.TestCase):
    def test_deploy_watch_propagates_rate_limit_and_outage_without_mutating_state(self):
        for err_factory in (_rate_limited, _outage):
            with self.subTest(err=err_factory.__name__), tempfile.TemporaryDirectory() as tmp:
                gh = mock.Mock()
                gh.rest.side_effect = err_factory()
                gh.paginate.side_effect = err_factory()
                watch = deploy_watch.Watch(
                    gh, [EXAMPLE_REPO], 10_000.0, ["alice-example"], tmp,
                    page=lambda _msg: None, env={},
                )
                watch.span = 60
                key = "%s#5" % EXAMPLE_REPO
                entry = {
                    "repo": EXAMPLE_REPO,
                    "pr": 5,
                    "sha": "a" * 40,
                    "merged_at": 1_000.0,
                    "title": "example change",
                    "ticket": 12,
                    "ticket_body": "",
                    "state": deploy_watch.WATCHING,
                }
                watch.ledger["merges"][key] = dict(entry)
                with mock.patch.object(watch, "discover"), \
                        self.assertRaises(RateLimited):
                    watch.run()
                stored = watch.ledger["merges"][key]
                self.assertEqual(stored["state"], deploy_watch.WATCHING)
                self.assertNotIn("read_at", stored)

    def test_deploy_watch_persists_earlier_entry_progress_when_later_entry_rate_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh = mock.Mock()
            gh.rest.side_effect = _rate_limited()
            gh.paginate.side_effect = _rate_limited()
            paged_messages: list[str] = []
            watch = deploy_watch.Watch(
                gh, [EXAMPLE_REPO], 10_000.0, ["alice-example"], tmp,
                page=lambda msg: paged_messages.append(msg) or True, env={},
            )
            watch.span = 60
            key_a = "%s#1" % EXAMPLE_REPO
            key_b = "%s#2" % EXAMPLE_REPO
            watch.ledger["merges"][key_a] = {
                "repo": EXAMPLE_REPO,
                "pr": 1,
                "sha": "a" * 40,
                "merged_at": 1_000.0,
                "title": "first change",
                "ticket": 11,
                "ticket_body": "",
                "state": deploy_watch.UNVERIFIED,
                "page": "first deploy unverified",
            }
            watch.ledger["merges"][key_b] = {
                "repo": EXAMPLE_REPO,
                "pr": 2,
                "sha": "b" * 40,
                "merged_at": 1_000.0,
                "title": "second change",
                "ticket": 12,
                "ticket_body": "",
                "state": deploy_watch.WATCHING,
            }
            with mock.patch.object(watch, "discover"), \
                    self.assertRaises(RateLimited):
                watch.run()
            self.assertEqual(paged_messages, ["first deploy unverified"])
            with open(os.path.join(tmp, deploy_watch.LEDGER), encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertTrue(saved["merges"][key_a]["paged"])
            self.assertEqual(saved["merges"][key_b]["state"], deploy_watch.WATCHING)
            self.assertNotIn("read_at", saved["merges"][key_b])

    def test_health_intake_propagates_rate_limit_and_outage_without_advancing_last(self):
        for err_factory in (_rate_limited, _outage):
            with self.subTest(err=err_factory.__name__):
                gh = mock.Mock()
                state: dict[str, object] = {"last": 100.0}
                intake = health.Intake(
                    gh, state, 2_000.0, "2026-12-13T00:00:00Z",
                    say=lambda _msg: None,
                    read=lambda _url: {
                        "checked_at": "2026-12-13T00:00:00Z",
                        "findings": [],
                    },
                )
                source = health.Source(EXAMPLE_REPO, 1, "https://example.com/health.json")
                with mock.patch.object(intake, "_source", side_effect=err_factory()), \
                        self.assertRaises(RateLimited):
                    intake.run([source])
                self.assertEqual(state["last"], 100.0)

    def test_station_health_intake_persists_earlier_source_state_without_advancing_last_on_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = health.ledger_path(tmp)
            os.makedirs(os.path.dirname(ledger), exist_ok=True)
            with open(ledger, "w", encoding="utf-8") as fh:
                json.dump({"last": 100.0}, fh)

            source_1 = "%s#%d" % (EXAMPLE_REPO, 1)
            source_2 = "%s#%d" % (EXAMPLE_REPO, 2)
            health_urls = "%s=https://example.com/health-1.json %s=https://example.com/health-2.json" % (
                source_1, source_2,
            )
            finding_key = "queue-worker-stalled"
            expected_digest = hashlib.sha1(finding_key.encode("utf-8"), usedforsecurity=False).hexdigest()
            doc_1 = {
                "checked_at": "2026-12-13T00:00:00Z",
                "findings": [{
                    "key": finding_key,
                    "title": "Queue worker stalled",
                    "area": "queue",
                    "affected": 5,
                    "hours": 2,
                    "evidence": "five jobs waited without progress",
                    "since": "2026-12-13T00:00:00Z",
                }],
            }
            doc_2 = {
                "checked_at": "2026-12-13T00:00:00Z",
                "findings": [],
            }
            gh = mock.Mock()
            gh.paginate.side_effect = [[], _rate_limited()]
            st = station.Station(
                gh,
                station.Settings(tmp, [EXAMPLE_REPO], [], [], health_urls=health_urls, health_every=60),
                now=2_000.0,
            )
            ticket_url = "https://github.com/%s/issues/99" % EXAMPLE_REPO

            def _fake_fetch(url: str) -> dict[str, object]:
                return doc_1 if url.endswith("health-1.json") else doc_2

            real_intake = health.Intake

            def _make_intake(client, state, now, stamp, say):
                return real_intake(
                    client, state, now, stamp, say,
                    read=_fake_fetch,
                    brief=lambda *args, **kwargs: ticket_url,
                )

            with mock.patch.object(health, "Intake", side_effect=_make_intake), \
                    self.assertRaises(RateLimited):
                st.health_intake()

            with open(ledger, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["last"], 100.0)
            self.assertEqual(saved["keys"][source_1][expected_digest]["ticket"], 99)

    def test_brain_merge_gates_propagate_rate_limit_and_outage_not_value_error(self):
        for err_factory in (_rate_limited, _outage):
            with self.subTest(err=err_factory.__name__):
                gh = mock.Mock()
                with mock.patch.object(brain, "_goal_rule_results", side_effect=err_factory()), \
                        self.assertRaises(RateLimited):
                    brain._refuse_merge_constraints(gh, EXAMPLE_REPO, 9, (EXAMPLE_REPO, 12), {})

                with mock.patch.object(brain.operator_hold, "pull_files", side_effect=err_factory()), \
                        self.assertRaises(RateLimited):
                    brain._risk_tier(gh, EXAMPLE_REPO, 9, {}, {}, {})

    def test_factory_guarded_propagates_rate_limit_and_outage(self):
        for err_factory in (_rate_limited, _outage):
            with self.subTest(err=err_factory.__name__):
                step = mock.Mock(side_effect=err_factory())
                with self.assertRaises(RateLimited):
                    factory.Factory._guarded(step, EXAMPLE_REPO, {"number": 42})


if __name__ == "__main__":
    unittest.main()
