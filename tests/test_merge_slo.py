"""bus/merge_slo.py: a repo with a green, mergeable pull request and no merge
for two hours pages the merge rota once; the journal counts merges per repo
per UTC day, zeros included (loom#3861)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bus import merge_slo

ROOT = Path(__file__).resolve().parent.parent
HOUR = 3600


def at(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp()


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Resp:
    def __init__(self, data):
        self.data = data


class FakeGitHub:
    """Open and closed pull requests per repo, served like the REST API."""

    def __init__(self, open_pulls=None, closed=None):
        self.open_pulls = open_pulls or {}
        self.closed = closed or {}
        self.paths = []

    def rest(self, method, path):
        assert method == "GET"
        self.paths.append(path)
        repo = "/".join(path.split("/")[2:4])
        if "state=open" in path:
            return Resp([{k: v for k, v in pr.items() if k != "mergeable_state"}
                         for pr in self.open_pulls.get(repo, [])])
        if "state=closed" in path:
            page = int(path.rsplit("page=", 1)[1])
            items = self.closed.get(repo, [])
            return Resp(items[(page - 1) * 100:page * 100])
        number = int(path.rsplit("/", 1)[1])
        for pr in self.open_pulls.get(repo, []):
            if pr["number"] == number:
                return Resp(dict(pr, state="open"))
        return Resp({})


ROTA = "| Day | Owner |\n| --- | --- |\n| Wednesday | rota-wed |\n| Thursday | rota-thu |\n"


class Stalls(unittest.TestCase):
    def test_the_eight_hour_freeze_pages_at_two_hours_once(self):
        # The incident's shape: one repo's last merge at 06:00 with a green
        # pull request waiting from then on, while other repos keep merging.
        # It pages at the two-hour mark, not at the eight-hour discovery, and
        # once only across the hourly checks that follow.
        last = {"o/frozen": at("2026-12-02T06:00"), "o/busy": at("2026-12-02T13:50")}
        ready = {"o/frozen": [(41, at("2026-12-02T05:30"))],
                 "o/busy": [(7, at("2026-12-02T13:00"))]}
        paged, pages = [], []
        for minute in range(0, 9 * 60, 10):
            now = at("2026-12-02T06:00") + minute * 60
            found = merge_slo.stalls(last if minute < 8 * 60 else
                                     dict(last, **{"o/busy": now - 60}), ready, now)
            lines, paged = merge_slo.triage(found, paged, "rota-wed", now)
            pages += [(minute, line) for line in lines if line.startswith("PAGE")]
        self.assertEqual(len(pages), 1, pages)
        minute, line = pages[0]
        self.assertEqual(minute, 120)
        self.assertIn("PAGE merge rota (rota-wed): o/frozen has 1 green mergeable", line)
        self.assertIn("#41", line)
        self.assertIn("since 2026-12-02T06:00Z", line)

    def test_one_minute_short_of_two_hours_is_not_a_stall(self):
        now = at("2026-12-02T08:00") - 60
        self.assertEqual(merge_slo.stalls({"o/r": at("2026-12-02T06:00")},
                                          {"o/r": [(1, at("2026-12-02T05:00"))]}, now), [])

    def test_no_ready_pull_request_is_no_stall(self):
        self.assertEqual(merge_slo.stalls({"o/r": at("2026-11-01T00:00")}, {"o/r": []},
                                          at("2026-12-02T08:00")), [])

    def test_a_newly_ready_pull_request_dates_the_stall(self):
        # The repo last merged long ago, but its only ready pull request
        # opened an hour ago: nothing has waited two hours yet.
        now = at("2026-12-02T08:00")
        ready = {"o/r": [(9, now - HOUR)]}
        self.assertEqual(merge_slo.stalls({"o/r": now - 30 * HOUR}, ready, now), [])
        self.assertEqual(merge_slo.stalls({"o/r": None}, ready, now + HOUR)[0].since, now - HOUR)

    def test_a_repo_that_merges_and_stalls_again_pages_again(self):
        now = at("2026-12-02T12:00")
        first = merge_slo.stalls({"o/r": now - 3 * HOUR}, {"o/r": [(1, now - 4 * HOUR)]}, now)
        lines, kept = merge_slo.triage(first, [], "x", now)
        self.assertTrue(lines[0].startswith("PAGE"))
        lines, kept = merge_slo.triage(first, kept, "x", now + HOUR)
        self.assertTrue(lines[0].startswith("still stalled"))
        later = now + 5 * HOUR
        again = merge_slo.stalls({"o/r": later - 2 * HOUR}, {"o/r": [(2, later - 3 * HOUR)]}, later)
        lines, _ = merge_slo.triage(again, kept, "x", later)
        self.assertTrue(lines[0].startswith("PAGE"), lines)


class Rota(unittest.TestCase):
    def test_owner_by_utc_weekday(self):
        rota = merge_slo.read_rota(ROTA)
        self.assertEqual(merge_slo.owner_on(rota, at("2026-12-02T23:59")), "rota-wed")
        self.assertEqual(merge_slo.owner_on(rota, at("2026-12-03T00:00")), "rota-thu")
        self.assertIn("unassigned", merge_slo.owner_on(rota, at("2026-12-04T00:00")))

    def test_the_written_rota_names_an_owner_every_day(self):
        rota = merge_slo.read_rota(Path(merge_slo.ROTA_FILE).read_text(encoding="utf-8"))
        self.assertEqual(sorted(rota), sorted(merge_slo.WEEKDAYS))
        self.assertTrue(all(rota.values()))


class Journal(unittest.TestCase):
    def test_every_repo_every_day_with_zeros_and_utc_boundaries(self):
        repos = ["o/a", "o/b", "o/c"]
        merged = {"o/a": [at("2026-12-01T23:59"), at("2026-12-02T00:00"), at("2026-12-02T12:00")],
                  "o/b": [at("2026-11-30T00:00")],
                  # Today and before the window: not counted.
                  "o/c": [at("2026-12-03T00:30"), at("2026-11-26T12:00")]}
        rows = merge_slo.daily_counts(merged, repos, 7, at("2026-12-03T05:00"))
        self.assertEqual([day for day, _ in rows],
                         ["2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29",
                          "2026-11-30", "2026-12-01", "2026-12-02"])
        table = {day: dict(counts) for day, counts in rows}
        self.assertEqual(table["2026-12-02"], {"o/a": 2, "o/b": 0, "o/c": 0})
        self.assertEqual(table["2026-12-01"], {"o/a": 1, "o/b": 0, "o/c": 0})
        self.assertEqual(table["2026-11-30"], {"o/a": 0, "o/b": 1, "o/c": 0})
        self.assertEqual(table["2026-11-26"], {"o/a": 0, "o/b": 0, "o/c": 1})
        self.assertEqual(merge_slo.journal_lines(rows[-1:]),
                         ["- Merges 2026-12-02: a 2, b 0, c 0"])


class Reads(unittest.TestCase):
    def test_check_reads_github_and_keeps_the_paged_state(self):
        now = at("2026-12-02T10:00")
        gh = FakeGitHub(
            open_pulls={"o/frozen": [
                {"number": 41, "created_at": iso(now - 9 * HOUR), "mergeable_state": "clean"},
                {"number": 42, "created_at": iso(now - 8 * HOUR), "mergeable_state": "blocked"},
                {"number": 43, "created_at": iso(now - 7 * HOUR), "draft": True,
                 "mergeable_state": "clean"}],
                "o/quiet": []},
            closed={"o/frozen": [
                {"merged_at": iso(now - 4 * HOUR), "updated_at": iso(now - 4 * HOUR)},
                {"merged_at": None, "updated_at": iso(now - 5 * HOUR)}]})
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state", merge_slo.STATE_FILE)
            lines = merge_slo.check(gh, ["o/frozen", "o/quiet"], now, ROTA, state)
            self.assertEqual(len(lines), 1)
            self.assertIn("PAGE merge rota (rota-wed): o/frozen has 1 green", lines[0])
            self.assertIn("#41", lines[0])
            self.assertNotIn("#42", lines[0])
            self.assertIn("no merge for 4.0h", lines[0])
            with open(state, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["paged"], ["o/frozen@%d" % int(now - 4 * HOUR)])
            again = merge_slo.check(gh, ["o/frozen", "o/quiet"], now + HOUR, ROTA, state)
            self.assertTrue(again[0].startswith("still stalled (paged): o/frozen"), again)
        # The draft is never read for its mergeable state, and a repo with
        # nothing ready reads no merge history.
        self.assertFalse(any(p.endswith("/pulls/43") for p in gh.paths))
        self.assertFalse(any("o/quiet/pulls?state=closed" in p for p in gh.paths))

    def test_merged_since_stops_after_the_window(self):
        now = at("2026-12-02T10:00")
        closed = [{"merged_at": iso(now - i * HOUR), "updated_at": iso(now - i * HOUR)}
                  for i in range(250)]
        gh = FakeGitHub(closed={"o/r": closed})
        self.assertEqual(len(merge_slo.merged_since(gh, "o/r", now - 50 * HOUR)), 51)
        self.assertEqual(sum("state=closed" in p for p in gh.paths), 1)

    def test_no_repo_stalled_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = merge_slo.check(FakeGitHub(), ["o/a"], at("2026-12-02T10:00"), ROTA,
                                    os.path.join(tmp, "s.json"))
        self.assertEqual(lines, ["merge SLO: no repo stalled (1 read)"])


class Docs(unittest.TestCase):
    def test_muse_runs_the_check_and_the_journal(self):
        text = (ROOT / "docs" / "MUSE.md").read_text(encoding="utf-8")
        self.assertIn("python3 -m bus.merge_slo check", text)
        self.assertIn("python3 -m bus.merge_slo journal", text)


if __name__ == "__main__":
    unittest.main()
