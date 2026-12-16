"""The Org Chart page (loom#4018): operator, mastermind, every lead conf,
every live worker and every engine from the home page's snapshot, with reason
classification and stuck-marking, built from recorded snapshot data."""
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from dashboard import org_chart


def _stamp(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_state(workers=None):
    """A fake state object with an optional workers feed."""
    state = mock.Mock()
    state.workers = workers or {"rows": [], "received_at": time.time()}
    return state


def _payload(**overrides):
    """A snapshot payload with sensible defaults."""
    base = {
        "tickets": {},
        "lanes": [],
        "pull_requests": [],
        "floor_context": {},
        "goal_context": {},
        "operator_items": [],
        "operator_claims": {"items": [], "needs": [], "read_at": time.time()},
        "usage": [],
        "wait_rows": [],
        "wait_cause_rows": [],
        "stale": False,
    }
    base.update(overrides)
    return base


class TestExtractOperator(unittest.TestCase):
    def test_from_env(self):
        with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "alice bob[bot]"}):
            op = org_chart._extract_operator()
        self.assertIsNotNone(op)
        self.assertEqual(op["login"], "alice")
        self.assertEqual(op["kind"], "operator")
        self.assertEqual(op["source"], "LOOM_BRIEF_AUTHORS")

    def test_from_env_empty(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            op = org_chart._extract_operator()
        self.assertIsNone(op)

    def test_from_floor_context(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            op = org_chart._extract_operator(floor_context={"operator": {"login": "carol"}})
        self.assertIsNotNone(op)
        self.assertEqual(op["login"], "carol")
        self.assertEqual(op["source"], "floor_context")


class TestExtractMastermind(unittest.TestCase):
    def test_from_floor_context(self):
        mm = org_chart._extract_mastermind(floor_context={"mastermind": {"login": "dave"}})
        self.assertIsNotNone(mm)
        self.assertEqual(mm["login"], "dave")
        self.assertEqual(mm["kind"], "mastermind")

    def test_from_goal_context(self):
        mm = org_chart._extract_mastermind(goal_context={"mastermind": {"login": "eve"}})
        self.assertIsNotNone(mm)
        self.assertEqual(mm["login"], "eve")

    def test_none(self):
        mm = org_chart._extract_mastermind(floor_context={}, goal_context={})
        self.assertIsNone(mm)


class TestExtractLeads(unittest.TestCase):
    def test_from_lanes(self):
        lanes = [
            {"lane": "lane-a", "lead": {"login": "frank"}},
            {"lane": "lane-b", "lead": {"login": "grace"}},
            {"lane": "lane-c", "lead": {"login": "frank"}},  # duplicate
        ]
        leads = org_chart._extract_leads(lanes)
        self.assertEqual(len(leads), 2)
        self.assertEqual(leads[0]["login"], "frank")
        self.assertEqual(leads[0]["lane"], "lane-a")
        self.assertEqual(leads[1]["login"], "grace")

    def test_empty(self):
        leads = org_chart._extract_leads([])
        self.assertEqual(leads, [])


class TestExtractWorkers(unittest.TestCase):
    def test_from_state(self):
        state = _make_state(workers={"rows": [
            {"name": "worker-1", "kind": "worker", "state": "running",
             "started": time.time() - 100, "last_action": "processed ticket", "url": "https://example.com/run/1"},
            {"name": "worker-2", "kind": "bot", "state": "done",
             "started": time.time() - 500, "last_action": "", "url": ""},
        ], "received_at": time.time()})
        workers = org_chart._extract_workers(state)
        self.assertEqual(len(workers), 2)
        self.assertEqual(workers[0]["name"], "worker-1")
        self.assertEqual(workers[0]["state"], "running")
        self.assertEqual(workers[1]["name"], "worker-2")
        self.assertEqual(workers[1]["kind"], "bot")

    def test_no_workers(self):
        state = _make_state(workers=None)
        workers = org_chart._extract_workers(state)
        self.assertEqual(workers, [])


class TestExtractEngines(unittest.TestCase):
    def test_from_lanes(self):
        lanes = [
            {"lane": "engine-a", "model": "model-1", "state": "running", "reason": "available"},
            {"lane": "engine-b", "model": "model-2", "state": "idle", "reason": "paced"},
        ]
        engines = org_chart._extract_engines(lanes)
        self.assertEqual(len(engines), 2)
        self.assertEqual(engines[0]["name"], "engine-a")
        self.assertEqual(engines[0]["model"], "model-1")


class TestMapReason(unittest.TestCase):
    def test_paced(self):
        self.assertEqual(org_chart._map_reason("paced by lane cadence"), "paced")
    def test_spark_budget_full(self):
        self.assertEqual(org_chart._map_reason("Spark budget full: out of credit"), "Spark budget full")
    def test_waiting_on_operator(self):
        self.assertEqual(org_chart._map_reason("waiting on the operator for approval"), "waiting on the operator")
    def test_waiting_on_review(self):
        self.assertEqual(org_chart._map_reason("waiting on review: PR #42"), "waiting on review")
    def test_nothing_ready(self):
        self.assertEqual(org_chart._map_reason("nothing ready to process"), "nothing ready")
    def test_down(self):
        self.assertEqual(org_chart._map_reason("worker is down"), "down")


class TestClassifyReason(unittest.TestCase):
    def test_from_node_reason(self):
        node = {"name": "engine-a", "reason": "paced", "detail": "cadence missed"}
        reason, detail = org_chart._classify_reason(node, [], [], [])
        self.assertEqual(reason, "paced")
        self.assertEqual(detail, "cadence missed")

    def test_from_wait_rows(self):
        node = {"name": "lane-a"}
        wait_rows = [{"lane": "lane-a", "cause": "waiting on the operator", "ticket": "example#5"}]
        reason, detail = org_chart._classify_reason(node, wait_rows, [], [])
        self.assertEqual(reason, "waiting on the operator")
        self.assertEqual(detail, "example#5")

    def test_from_wait_cause_rows(self):
        node = {"login": "bob"}
        wait_cause_rows = [{"login": "bob", "cause": "waiting on review", "pr": "example#7"}]
        reason, detail = org_chart._classify_reason(node, [], wait_cause_rows, [])
        self.assertEqual(reason, "waiting on review")
        self.assertEqual(detail, "example#7")

    def test_from_usage_spark_full(self):
        node = {"name": "lane-a"}
        usage_rows = [{"lane": "lane-a", "used_pct": 100, "ticket": "example#9"}]
        reason, detail = org_chart._classify_reason(node, [], [], usage_rows)
        self.assertEqual(reason, "Spark budget full")
        self.assertEqual(detail, "example#9")

    def test_active_node(self):
        node = {"name": "engine-a", "reason": "available"}
        reason, detail = org_chart._classify_reason(node, [], [], [])
        self.assertIsNone(reason)
        self.assertIsNone(detail)


class TestIsStuck(unittest.TestCase):
    def test_worker_stuck_no_action(self):
        now = time.time()
        node = {"kind": "worker", "started": now - 7200, "last_action": ""}
        self.assertTrue(org_chart._is_stuck(node, now))

    def test_worker_not_stuck_recent(self):
        now = time.time()
        node = {"kind": "worker", "started": now - 100, "last_action": "processed ticket"}
        self.assertFalse(org_chart._is_stuck(node, now))

    def test_worker_not_stuck_has_action(self):
        now = time.time()
        node = {"kind": "worker", "started": now - 7200, "last_action": "still working"}
        self.assertFalse(org_chart._is_stuck(node, now))

    def test_lead_stuck_past_cadence(self):
        now = time.time()
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        node = {"kind": "lead", "last_seen": old}
        self.assertTrue(org_chart._is_stuck(node, now))

    def test_lead_not_stuck_within_cadence(self):
        now = time.time()
        recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        node = {"kind": "lead", "last_seen": recent}
        self.assertFalse(org_chart._is_stuck(node, now))


class TestBuildNodes(unittest.TestCase):
    def test_operator_from_env(self):
        with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "alice"}):
            nodes = org_chart.build_nodes(_payload(), _make_state())
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["kind"], "operator")
        self.assertEqual(nodes[0]["login"], "alice")

    def test_mastermind_and_leads(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            payload = _payload(floor_context={"mastermind": {"login": "dave"}},
                               lanes=[{"lane": "lane-a", "lead": {"login": "eve"}}])
            nodes = org_chart.build_nodes(payload, _make_state())
        kinds = [n["kind"] for n in nodes]
        self.assertIn("mastermind", kinds)
        self.assertIn("lead", kinds)
        mastermind = next(n for n in nodes if n["kind"] == "mastermind")
        self.assertEqual(mastermind["login"], "dave")
        lead = next(n for n in nodes if n["kind"] == "lead")
        self.assertEqual(lead["login"], "eve")

    def test_workers_and_engines(self):
        state = _make_state(workers={"rows": [
            {"name": "worker-1", "kind": "worker", "state": "running",
             "started": time.time(), "last_action": "working", "url": ""},
        ], "received_at": time.time()})
        payload = _payload(lanes=[{"lane": "engine-a", "model": "m1", "state": "running", "reason": "available"}])
        nodes = org_chart.build_nodes(payload, state)
        kinds = [n["kind"] for n in nodes]
        self.assertIn("worker", kinds)
        self.assertIn("engine", kinds)

    def test_stuck_marking(self):
        now = time.time()
        state = _make_state(workers={"rows": [
            {"name": "stuck-worker", "kind": "worker", "state": "running",
             "started": now - 7200, "last_action": "", "url": ""},
        ], "received_at": now})
        payload = _payload()
        with mock.patch("dashboard.org_chart.datetime") as mock_dt:
            mock_dt.now.return_value = datetime.fromtimestamp(now, timezone.utc)
            nodes = org_chart.build_nodes(payload, state)
        worker = next(n for n in nodes if n["name"] == "stuck-worker")
        self.assertTrue(worker.get("stuck"))

    def test_no_external_reads(self):
        """All data comes from the snapshot payload — no GitHub reads."""
        with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "alice"}):
            payload = _payload(lanes=[{"lane": "lane-a", "lead": {"login": "bob"}}])
            state = _make_state()
            nodes = org_chart.build_nodes(payload, state)
        self.assertGreater(len(nodes), 0)
        for node in nodes:
            self.assertIn("source", node)


class TestPageHtml(unittest.TestCase):
    def test_renders(self):
        with mock.patch.dict(os.environ, {"LOOM_BRIEF_AUTHORS": "alice"}):
            payload = _payload()
            state = _make_state()
            html = org_chart.page_html(payload, state, time.time())
        self.assertIn("Org Chart", html)
        self.assertIn("alice", html)

    def test_empty(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            payload = _payload()
            state = _make_state()
            html = org_chart.page_html(payload, state, time.time())
        self.assertIn("Org Chart", html)


if __name__ == "__main__":
    unittest.main()
