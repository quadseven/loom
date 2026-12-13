import unittest
from unittest.mock import MagicMock, patch

from bus import evidence_close, station
from bus.station import Station


def _resp(data):
    return type("Response", (), {"data": data})()


class TestEvidenceCloseUnmergedLink(unittest.TestCase):
    def _setup(self, pr7, pr8=None, numbers=None):
        if numbers is None:
            numbers = [7, 8]
        station_obj = Station(MagicMock(), MagicMock())
        station_obj.gh._status_logins = lambda: set()
        # evidence_close.ticket_pull_numbers patched
        patcher_tp = patch.object(evidence_close, "ticket_pull_numbers",
                                  return_value=list(numbers))
        patcher_tp.start()
        self.addCleanup(patcher_tp.stop)
        patcher_sl = patch.object(station.status, "logins", return_value=set())
        patcher_sl.start()
        self.addCleanup(patcher_sl.stop)

        def rest(method, path):
            if path == "/repos/o/r/pulls/7":
                return _resp(pr7)
            if path == "/repos/o/r/pulls/8":
                return _resp(pr8)
            raise AssertionError(path)

        station_obj.gh.rest = rest
        return station_obj

    def test_a_closed_unmerged_link_is_skipped(self):
        pr7 = {"number": 7, "state": "closed", "merged_at": None,
               "merge_commit_sha": None, "body": "Refs o/r#5",
               "head": {"ref": "loom/5-a"}}
        pr8 = {"number": 8, "state": "closed",
               "merged_at": "2030-01-02T00:00:00Z",
               "merge_commit_sha": "c" * 40, "body": "Refs o/r#5",
               "head": {"ref": "loom/5-b"}}
        station_obj = self._setup(pr7, pr8)
        result = station_obj._pulls_for_facts("o/r", {"number": 5, "body": ""}, True)
        self.assertEqual([pr["number"] for pr in result], [8])

    def test_an_open_link_still_raises(self):
        pr7 = {"number": 7, "state": "open", "merged_at": None,
               "merge_commit_sha": None, "body": "Refs o/r#5",
               "head": {"ref": "loom/5-a"}}
        pr8 = {"number": 8, "state": "closed",
               "merged_at": "2030-01-02T00:00:00Z",
               "merge_commit_sha": "c" * 40, "body": "Refs o/r#5",
               "head": {"ref": "loom/5-b"}}
        station_obj = self._setup(pr7, pr8)
        with self.assertRaises(ValueError) as ctx:
            station_obj._pulls_for_facts("o/r", {"number": 5, "body": ""}, True)
        self.assertEqual(str(ctx.exception), "linked pull request has no confirmed merge")

    def test_only_a_closed_unmerged_link_leaves_none(self):
        pr7 = {"number": 7, "state": "closed", "merged_at": None,
               "merge_commit_sha": None, "body": "Refs o/r#5",
               "head": {"ref": "loom/5-a"}}
        station_obj = self._setup(pr7, None, numbers=[7])

        def rest(method, path):
            if path == "/repos/o/r/pulls/7":
                return _resp(pr7)
            raise AssertionError(path)

        station_obj.gh.rest = rest
        result = station_obj._pulls_for_facts("o/r", {"number": 5, "body": ""}, True)
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
