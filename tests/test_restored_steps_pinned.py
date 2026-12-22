"""Guard: the steps a stale squash once deleted stay in the tree.

A squash merge built from a branch whose tree predated two merged pull
requests (3793, 3794) took the old side and deleted their work without the
pull request text saying so. These source pins fail CI if a later stale
squash removes any of them again: the hourly due step and the
collect-every-pass step of the triage rewriter, its failure backoff, and the
ask that sends a clean sensitive pull request to a person.

A deliberate removal changes this file in the same pull request, so the
removal is visible to its review.
"""
import ast
import functools
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@functools.lru_cache(maxsize=None)
def source(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        return fh.read()


@functools.lru_cache(maxsize=None)
def _tree(path):
    return ast.parse(source(path))


@functools.lru_cache(maxsize=None)
def defined(path):
    """Names a module defines at its top level or in its classes."""
    tree = _tree(path)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for leaf in ast.walk(target):
                    if isinstance(leaf, ast.Name):
                        names.add(leaf.id)
    return frozenset(names)


@functools.lru_cache(maxsize=None)
def _calls_by_func(path):
    by_func = {}
    for node in ast.walk(_tree(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found = by_func.setdefault(node.name, set())
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call):
                    fn = inner.func
                    if isinstance(fn, ast.Attribute):
                        found.add(fn.attr)
                    elif isinstance(fn, ast.Name):
                        found.add(fn.id)
                # A step passed as a callable (self._timed(self.step)).
                if isinstance(inner, ast.Attribute):
                    found.add(inner.attr)
    return {name: frozenset(found) for name, found in by_func.items()}


def calls(path, caller):
    """The attribute and plain names `caller` calls, by its own body."""
    return _calls_by_func(path).get(caller, frozenset())


class RewriteStepsStay(unittest.TestCase):
    def test_the_station_defines_the_hourly_due_step_collect_step_and_backoff(self):
        names = defined("bus/station.py")
        for name in ("_rewrite_due", "_rewrite_due_now", "collect_rewrite_jobs",
                     "_rewrite_backoffs", "_rewrite_back_off", "REWRITE_DUE_EVERY",
                     "REWRITE_RAN_KEY", "REWRITE_COLLECT_PER_PASS", "REWRITE_FAIL_BACKOFF"):
            self.assertIn(name, names, "bus/station.py lost %s" % name)

    def test_the_due_step_runs_every_pass_and_starts_jobs_hourly(self):
        from bus import station
        self.assertEqual(station.REWRITE_DUE_EVERY, 3600)
        self.assertIn("_rewrite_due", calls("bus/station.py", "_run_due_steps"))
        due = calls("bus/station.py", "_rewrite_due")
        for name in ("collect_rewrite_jobs", "_rewrite_due_now", "rewrite_triaged"):
            self.assertIn(name, due, "_rewrite_due no longer reaches %s" % name)

    def test_a_failed_rewrite_backs_off(self):
        text = source("bus/station.py")
        self.assertIn('rec["failed"]', text, "the per-issue failure record is gone")
        # A job that fails to start and a job that ended failed both back off;
        # a goal skips an issue still inside its backoff.
        for caller in ("_rewrite_goal", "_collect_rewrite"):
            self.assertIn("_rewrite_back_off", calls("bus/station.py", caller),
                          "%s no longer records a failed rewrite for its backoff" % caller)
        self.assertIn("_rewrite_backoffs", calls("bus/station.py", "_rewrite_goal"))

    def test_their_tests_stay(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "tests", "test_station_rewrite_due.py")))


class SensitiveAskStays(unittest.TestCase):
    def test_the_ready_wait_module_and_its_tests_stay(self):
        for path in ("bus/ready_wait.py", "tests/test_ready_wait.py"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, path)), "%s was deleted" % path)
        names = defined("bus/ready_wait.py")
        for name in ("approved_at", "kind", "tally", "WAIT_AGE", "LAND", "PERSON"):
            self.assertIn(name, names, "bus/ready_wait.py lost %s" % name)

    def test_the_factory_asks_a_person_for_a_clean_sensitive_pull_request(self):
        names = defined("bus/factory.py")
        for name in ("_ask_sensitive", "_ready_waits", "SENSITIVE_ASK_MARKER", "SENSITIVE_WHY"):
            self.assertIn(name, names, "bus/factory.py lost %s" % name)
        self.assertIn("_ready_waits", calls("bus/factory.py", "brain_holds"))
        self.assertTrue(any("_ask_sensitive" in calls("bus/factory.py", fn)
                            for fn in defined("bus/factory.py")),
                        "nothing in the factory calls _ask_sensitive")

    def test_the_brain_hold_report_counts_waiting_pull_requests(self):
        from bus import brain_hold
        self.assertEqual((brain_hold.READY_LAND, brain_hold.READY_PERSON),
                         ("ready_land", "ready_person"))
        self.assertIn("READY_LAND", source("bus/station.py"))


if __name__ == "__main__":
    unittest.main()
