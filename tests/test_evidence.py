"""Read-only evidence endpoint behavior."""
import json
import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from lanes.evidence import serve
from lanes.evidence.serve import MAX_BYTES, MAX_ITEMS, _capped_payload, _safe_items, make_handler
from tests import sandbox_caps
from tests.local_http import LocalHTTPServer


class EvidenceTextSafetyTest(unittest.TestCase):
    def test_private_host_and_credential_lines_are_dropped_and_counted(self):
        safe, dropped = _safe_items([
            "ordinary evidence", "service.internal failed", "Bearer abcdefghijklmnop"])
        self.assertEqual(safe, ["ordinary evidence"])
        self.assertEqual(dropped, 2)

    def test_safe_items_stops_validating_once_limit_is_reached(self):
        items = [
            "Bearer abcdefghijklmnop",
            "ok-1",
            "service.internal failed",
            "ok-2",
            "ok-3",
            "tail-unvalidated",
        ]
        checked = []
        real_check = serve.text.check

        def spy_check(value):
            checked.append(value)
            return real_check(value)

        with patch.object(serve.text, "check", side_effect=spy_check):
            safe, dropped = _safe_items(items, limit=2)
        self.assertEqual(safe, ["ok-1", "ok-2"])
        self.assertEqual(dropped, 4)
        self.assertEqual(len(checked), 4)

    def test_safe_items_zero_or_negative_limit_skips_validation(self):
        with patch.object(serve.text, "check") as mocked_check:
            self.assertEqual(_safe_items(["a", "b"], limit=0), ([], 2))
            self.assertEqual(_safe_items(["a", "b"], limit=-5), ([], 2))
        mocked_check.assert_not_called()

    def test_item_cap_counts_omitted_lines(self):
        payload = _capped_payload("lines", ["event"] * 201, 0)
        self.assertEqual(len(payload["lines"]), 200)
        self.assertEqual(payload["dropped"], 1)

    def test_capped_payload_handles_dropped_digit_boundaries(self):
        # Empty envelope with 1-digit dropped: {"lines": [], "dropped": 9} (27 bytes).
        # With 2-digit dropped: {"lines": [], "dropped": 10} (28 bytes).
        # Case A: final_dropped stays 1 digit (9) while max_dropped is 2 digits (10).
        # A single item whose JSON length fills MAX_BYTES exactly for dropped=9 must be kept.
        overhead_one_digit = len(json.dumps({"lines": [], "dropped": 9}, ensure_ascii=True).encode("utf-8"))
        exact_item = "a" * (MAX_BYTES - overhead_one_digit - 2)
        payload = _capped_payload("lines", [exact_item], 9)
        self.assertEqual(payload["lines"], [exact_item])
        self.assertEqual(payload["dropped"], 9)
        self.assertEqual(len(json.dumps(payload, ensure_ascii=True).encode("utf-8")), MAX_BYTES)

        # Case B: base_dropped is 9 (1 digit), 2 items supplied so max_dropped is 11 (2 digits).
        # Item 1 fits at dropped=9 (exact MAX_BYTES), item 2 overflows, so final_dropped becomes 10
        # (+1 byte for the extra digit), forcing the guard loop to pop item 1.
        payload = _capped_payload("lines", [exact_item, "extra"], 9)
        self.assertEqual(payload["lines"], [])
        self.assertEqual(payload["dropped"], 11)
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=True).encode("utf-8")), MAX_BYTES)

        # Case C: Item 1 leaves 1 byte spare at dropped=9, so with dropped=10 it fits at exact MAX_BYTES.
        spare_item = "b" * (MAX_BYTES - overhead_one_digit - 3)
        payload = _capped_payload("lines", [spare_item, "extra"], 9)
        self.assertEqual(payload["lines"], [spare_item])
        self.assertEqual(payload["dropped"], 10)
        self.assertEqual(len(json.dumps(payload, ensure_ascii=True).encode("utf-8")), MAX_BYTES)

    def test_capped_payload_rejects_oversized_metadata_and_drops_oversized_first_item(self):
        with self.assertRaisesRegex(ValueError, "evidence response metadata exceeds the byte cap"):
            _capped_payload("lines", ["ok"], 0, extra="m" * MAX_BYTES)

        payload = _capped_payload("lines", ["x" * MAX_BYTES, "ok"], 3)
        self.assertEqual(payload["lines"], [])
        self.assertEqual(payload["dropped"], 5)
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=True).encode("utf-8")), MAX_BYTES)

    def test_capped_payload_bounds_json_dumps_calls_on_oversized_items(self):
        items = ["x" * 1000 for _ in range(MAX_ITEMS)]
        calls = 0
        real_dumps = serve.json.dumps

        def counting_dumps(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_dumps(*args, **kwargs)

        with patch.object(serve.json, "dumps", side_effect=counting_dumps):
            payload = _capped_payload("lines", items, 0)
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=True).encode("utf-8")), MAX_BYTES)
        self.assertEqual(len(payload["lines"]) + payload["dropped"], MAX_ITEMS)
        # Linear: 1 empty envelope + (len(kept) + 1) item measurements + 1-2 final guard checks.
        self.assertLessEqual(calls, len(payload["lines"]) + 4)


@unittest.skipUnless(sandbox_caps.LOCALHOST, sandbox_caps.NO_LOCALHOST)
class EvidenceEndpointTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.log = root / "service.log"
        self.log.write_text("ready\nfailed safely\n", encoding="utf-8")
        self.db = root / "evidence.sqlite"
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE runs (id INTEGER, state TEXT)")
            conn.execute("INSERT INTO runs VALUES (1, 'stalled')")
        self.config = {
            "logs": {"service": {"command": [
                sys.executable, "-c",
                "import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text(), end='')",
                str(self.log), "{since_hours}",
            ]}},
            "queries": {"runs": {
                "database": str(self.db),
                "sql": "SELECT id, state FROM runs WHERE state = :state",
                "params": {"state": "str"},
            }},
        }
        handler = make_handler(self.config, "test-bearer", logging.getLogger("evidence-test"))
        self.server = LocalHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    # The default is a test-only fixture matching the handler's bearer value.
    def get_json(self, path, token="test-bearer"):
        request = Request(self.base + path, headers={"Authorization": "Bearer " + token})  # noqa: S310 - URL uses this test's local server.
        with urlopen(request) as response:  # noqa: S310 - URL uses this test's local server.
            return response.status, json.loads(response.read())

    def test_named_log_source_and_query_return_capped_evidence(self):
        _, logs = self.get_json("/evidence/logs?source=service&match=failed&since=1")
        self.assertEqual(logs["lines"], ["failed safely"])
        _, rows = self.get_json("/evidence/query?name=runs&state=stalled")
        self.assertEqual(rows["rows"], [[1, "stalled"]])
        self.assertLessEqual(len(json.dumps(rows).encode()), 65536)

    def test_answers_are_limited_to_200_items_and_64_kibibytes(self):
        self.log.write_text("event\n" * 250, encoding="utf-8")
        _, result = self.get_json("/evidence/logs?source=service&match=event&since=1")
        self.assertEqual(len(result["lines"]), 200)
        self.assertEqual(result["dropped"], 50)
        self.assertLessEqual(len(json.dumps(result).encode()), 65536)
        self.log.write_text(("x" * 10000 + "\n") * 10, encoding="utf-8")
        _, result = self.get_json("/evidence/logs?source=service&match=x&since=1")
        self.assertLessEqual(len(json.dumps(result).encode()), 65536)
        self.assertGreater(result["dropped"], 0)

    def test_unnamed_sources_and_queries_are_refused(self):
        for path in ("/evidence/logs?source=unknown&match=x&since=1",
                     "/evidence/query?name=unknown"):
            with self.assertRaises(HTTPError) as caught:
                self.get_json(path)
            self.assertEqual(caught.exception.code, 404)

    def test_metacharacters_and_credential_lines_are_rejected_or_dropped(self):
        with self.assertRaises(HTTPError) as caught:
            self.get_json("/evidence/query?name=runs&state=x%3B%20DROP%20TABLE%20runs")
        self.assertEqual(caught.exception.code, 400)
        self.log.write_text("Bearer abcdefghijklmnop evidence\nordinary evidence\n", encoding="utf-8")
        _, result = self.get_json("/evidence/logs?source=service&match=evidence&since=1")
        self.assertEqual(result["lines"], ["ordinary evidence"])
        self.assertEqual(result["dropped"], 1)

    def test_wrong_token_unknown_route_and_bad_parameters_are_refused(self):
        cases = (("/evidence/logs?source=service&match=x&since=1", "wrong-bearer", 401),
                 ("/evidence/other", "test-bearer", 404),
                 ("/evidence/logs?source=service&match=x&since=999", "test-bearer", 400),
                 ("/evidence/query?name=runs", "test-bearer", 400))
        for path, token, code in cases:
            with self.assertRaises(HTTPError) as caught:
                self.get_json(path, token)
            self.assertEqual(caught.exception.code, code, path)

    def test_bearer_is_required_and_each_call_is_logged(self):
        calls = []

        def record(*args):
            # Each request runs on its own server thread and records its call
            # after it has answered, so a later request can record first.
            # Hold the unauthorized call back to force that order every run.
            if args[0] == "unknown":
                time.sleep(0.2)
            calls.append(args)

        handler = make_handler(self.config, "test-bearer", logging.getLogger("evidence-audit"),
                               audit_logger=record)
        server = LocalHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:%d/evidence/query?name=runs&state=stalled" % server.server_port
            with self.assertRaises(HTTPError) as caught:
                urlopen(url)  # noqa: S310 - URL uses this test's local server.
            self.assertEqual(caught.exception.code, 401)
            request = Request(url, headers={"Authorization": "Bearer test-bearer"})  # noqa: S310 - URL uses this test's local server.
            with urlopen(request) as response:  # noqa: S310 - URL uses this test's local server.
                response.read()
            deadline = time.monotonic() + 5
            while len(calls) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            # docs/EVIDENCE.md promises one audit line per request, not an
            # order across concurrent requests: match calls by kind.
            self.assertEqual(sorted(call[0] for call in calls), ["query", "unknown"])
            by_kind = {call[0]: call for call in calls}
            self.assertEqual(by_kind["unknown"][1:3], ("<invalid>", {}))
            self.assertEqual(by_kind["query"][1:3], ("runs", {"state": "stalled"}))
            self.assertGreater(by_kind["unknown"][3], 0)
            self.assertGreater(by_kind["query"][3], 0)
        finally:
            server.shutdown()
            server.server_close()
