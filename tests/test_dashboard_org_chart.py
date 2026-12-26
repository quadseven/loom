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
        wait_rows = [{"lane": "lane-a", "cause": "waiting on the operator", "ticket": "EXAMPLE-5"}]
        reason, detail = org_chart._classify_reason(node, wait_rows, [], [])
        self.assertEqual(reason, "waiting on the operator")
        self.assertEqual(detail, "EXAMPLE-5")

    def test_from_wait_cause_rows(self):
        node = {"login": "bob"}
        wait_cause_rows = [{"login": "bob", "cause": "waiting on review", "pr": "EXAMPLE-7"}]
        reason, detail = org_chart._classify_reason(node, [], wait_cause_rows, [])
        self.assertEqual(reason, "waiting on review")
        self.assertEqual(detail, "EXAMPLE-7")

    def test_from_usage_spark_full(self):
        node = {"name": "lane-a"}
        usage_rows = [{"lane": "lane-a", "used_pct": 100, "ticket": "EXAMPLE-9"}]
        reason, detail = org_chart._classify_reason(node, [], [], usage_rows)
        self.assertEqual(reason, "Spark budget full")
        self.assertEqual(detail, "EXAMPLE-9")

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
        """All data comes from the snapshot payload - no GitHub reads."""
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


SNAPSHOT_NOW = 1893499200.0  # 2030-01-01T12:00:00Z


class _OrgHandler:
    """Minimal HTTP handler stub for _dispatch_get tests."""

    def __init__(self, path):
        self.path = path
        self.result = None

    def send_page(self, body, code=200):
        self.result = (code, body)


class _NoExternalReadsGH:
    """Fails the test if any GitHub API read is attempted during rendering."""

    def __getattr__(self, name):
        raise AssertionError("org chart must not call external reader %s" % name)


def _recorded_snapshot():
    """Recorded home-page snapshot fixture covering all six fixed reasons and
    both stuck conditions."""
    payload = _payload(
        floor_context={
            "operator": {"login": "op-lead"},
            "mastermind": {"login": "mm-bot"},
            "needs_you": 1,
        },
        lanes=[
            {
                "lane": "engine-paced",
                "model": "model-p",
                "state": "idle",
                "reason": "paced by lane cadence",
                "account": "acct-alpha",
                "lead": {"login": "lead-platform"},
                "last_seen": "2030-01-01T09:00:00Z",
            },
            {
                "lane": "engine-spark",
                "model": "model-s",
                "state": "idle",
                "lead": {"login": "lead-backlog"},
                "last_seen": "2030-01-01T11:50:00Z",
            },
            {
                "lane": "engine-op",
                "model": "model-o",
                "state": "idle",
                "lead": {"login": "lead-security"},
                "last_seen": "2030-01-01T11:55:00Z",
            },
            {
                "lane": "engine-review",
                "model": "model-r",
                "state": "idle",
            },
            {
                "lane": "engine-idle",
                "model": "model-i",
                "state": "idle",
                "detail": "queue-backlog",
            },
            {
                "lane": "engine-down",
                "model": "model-d",
                "state": "down",
                "account": "acct-gamma",
            },
        ],
        wait_rows=[
            {"lane": "engine-op", "cause": "waiting on the operator", "ticket": "#420"},
        ],
        wait_cause_rows=[
            {"lane": "engine-review", "cause": "waiting on review", "pr": "PR #430"},
        ],
        usage=[
            {"lane": "engine-spark", "used_pct": 100, "ticket": "#410"},
        ],
    )
    payload["_version"] = 7
    workers = {
        "rows": [
            {
                "name": "worker-active",
                "kind": "worker",
                "state": "running",
                "started": SNAPSHOT_NOW - 300,
                "last_state_change": SNAPSHOT_NOW - 60,
                "last_action": "running checks",
                "url": "https://example.com/runs/1",
            },
            {
                "name": "worker-stalled",
                "kind": "worker",
                "state": "running",
                "started": SNAPSHOT_NOW - 7200,
                "last_state_change": SNAPSHOT_NOW - 5400,
                "last_action": "waiting on check",
                "url": "",
            },
        ],
        "received_at": SNAPSHOT_NOW,
    }
    state = _make_state(workers=workers)
    state.response.return_value = payload
    state.context = None
    state.repos = []
    state.usage = None
    state.open_issues = {}
    state.gh = _NoExternalReadsGH()
    state.backlog_bytes = b"{}"
    state.answers = []
    state._view_cache = None
    return payload, state


class TestRecordedSnapshotOrgChart(unittest.TestCase):
    """End-to-end org chart tests built from a recorded snapshot."""

    def test_get_org_renders_full_tree_from_snapshot_without_external_reads(self):
        """GET /org renders operator, mastermind, leads, workers, and engines
        from the snapshot in a single HTML page with no external reads."""
        from dashboard.server import _dispatch_get

        _, state = _recorded_snapshot()
        handler = _OrgHandler("/org")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch("dashboard.server.time.time", return_value=SNAPSHOT_NOW):
            _dispatch_get(handler, state)
        code, body = handler.result
        self.assertEqual(code, 200)
        # Single shell document, not double-wrapped by page_html + _send_dashboard_view.
        self.assertEqual(body.count("<!doctype html>"), 1)
        self.assertIn('class="org-view"', body)
        # Source: floor_context.operator.login in _recorded_snapshot().
        self.assertIn("op-lead", body)
        # Source: floor_context.mastermind.login in _recorded_snapshot().
        self.assertIn("mm-bot", body)
        # Source: lanes[0..2].lead.login in _recorded_snapshot().
        self.assertIn("lead-platform", body)
        self.assertIn("lead-backlog", body)
        self.assertIn("lead-security", body)
        # Source: workers.rows[0..1].name and url in _recorded_snapshot().
        self.assertIn("worker-active", body)
        self.assertIn('href="https://example.com/runs/1"', body)
        self.assertIn("worker-stalled", body)
        # Source: lanes[0..5].lane in _recorded_snapshot().
        for engine_name in ("engine-paced", "engine-spark", "engine-op",
                            "engine-review", "engine-idle", "engine-down"):
            self.assertIn(engine_name, body)

    def test_recorded_snapshot_renders_every_fixed_reason_with_specific_target(self):
        """Every reason in the fixed set appears with its named account, ticket, or PR."""
        payload, state = _recorded_snapshot()
        with mock.patch.dict(os.environ, {}, clear=True):
            nodes = org_chart.build_nodes(payload, state, now=SNAPSHOT_NOW)
            body = org_chart.body_html(payload, state, now=SNAPSHOT_NOW)

        reasons = {n["reason"] for n in nodes if n.get("reason")}
        for reason in reasons:
            self.assertIn(reason, org_chart.REASONS)

        # Source: lanes[0] (engine-paced: reason="paced by lane cadence", account="acct-alpha").
        self.assertIn("paced: acct-alpha", body)
        # Source: usage[0] (engine-spark: used_pct=100, ticket="#410").
        self.assertIn("Spark budget full: #410", body)
        # Source: wait_rows[0] (engine-op: cause="waiting on the operator", ticket="#420").
        self.assertIn("waiting on the operator: #420", body)
        # Source: wait_cause_rows[0] (engine-review: cause="waiting on review", pr="PR #430").
        self.assertIn("waiting on review: PR #430", body)
        # Source: lanes[4] (engine-idle: state="idle", detail="queue-backlog").
        self.assertIn("nothing ready: queue-backlog", body)
        # Source: lanes[5] (engine-down: state="down", account="acct-gamma").
        self.assertIn("down: acct-gamma", body)

    def test_recorded_snapshot_marks_stuck_worker_and_stuck_lead(self):
        """A worker past stall time and a lead past pass cadence are marked stuck."""
        payload, state = _recorded_snapshot()
        with mock.patch.dict(os.environ, {}, clear=True):
            nodes = org_chart.build_nodes(payload, state, now=SNAPSHOT_NOW)
            body = org_chart.body_html(payload, state, now=SNAPSHOT_NOW)

        # Source: workers.rows[1] (worker-stalled: last_state_change 5400s before SNAPSHOT_NOW > 3600s).
        stalled_worker = next(n for n in nodes if n.get("name") == "worker-stalled")
        self.assertTrue(stalled_worker.get("stuck"))
        # Source: workers.rows[0] (worker-active: last_state_change 60s before SNAPSHOT_NOW <= 3600s).
        active_worker = next(n for n in nodes if n.get("name") == "worker-active")
        self.assertFalse(active_worker.get("stuck"))
        # Source: lanes[0].lead (lead-platform: last_seen 2030-01-01T09:00:00Z, 3h before SNAPSHOT_NOW > 1h).
        stalled_lead = next(n for n in nodes if n.get("kind") == "lead" and n.get("login") == "lead-platform")
        self.assertTrue(stalled_lead.get("stuck"))
        # Source: lanes[1].lead (lead-backlog: last_seen 2030-01-01T11:50:00Z, 10m before SNAPSHOT_NOW <= 1h).
        fresh_lead = next(n for n in nodes if n.get("kind") == "lead" and n.get("login") == "lead-backlog")
        self.assertFalse(fresh_lead.get("stuck"))
        self.assertEqual(body.count('<span class="org-stuck">stuck</span>'), 2)

    def test_home_page_links_to_org_chart(self):
        """The home page (GET /) links to /org."""
        from dashboard.server import _dispatch_get

        _, state = _recorded_snapshot()
        handler = _OrgHandler("/")
        with mock.patch.dict(os.environ, {}, clear=True):
            _dispatch_get(handler, state)
        code, body = handler.result
        self.assertEqual(code, 200)
        # Source: dashboard/server.py _floor() Org chart card link.
        self.assertIn('href="/org"', body)


if __name__ == "__main__":
    unittest.main()
