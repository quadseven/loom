"""bus/lane_table.py and the dashboard's lane table section (loom#3526).

Expected numbers are worked by hand from the fixtures below, never taken from
the function under test.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bus import lane_state, lane_table  # noqa: E402
from dashboard.server import _lane_table_rows, _lane_view_data  # noqa: E402
from dashboard.views import LANES_MARKER, render_lanes  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 3600


def brief(lane, outcome, ago, limit=False):
    return {"lane": lane, "ticket": "t", "done": outcome == "done", "limit": limit,
            "at": NOW - ago, "outcome": outcome}


def lane(name, active=True, until=None, benched=False):
    return {"lane": name, "active": active, "limited_until": until, "benched": benched}


class Counts(unittest.TestCase):
    def setUp(self):
        # spark: 2 done inside, 1 done at 25h (outside), 1 model failure inside.
        # codex: 1 done at 23h inside, then an env failure at 1h (newest).
        # zen: only an env failure at 30h (outside the window).
        self.briefs = {
            "spark/a": brief("spark", "done", 1 * HOUR),
            "spark/b": brief("spark", "done", 20 * HOUR),
            "spark/c": brief("spark", "done", 25 * HOUR),
            "spark/d": brief("spark", "model_error", 2 * HOUR),
            "codex/a": brief("codex", "done", 23 * HOUR),
            "codex/b": brief("codex", "env_error", 1 * HOUR),
            "zen/a": brief("zen", "env_error", 30 * HOUR),
            "spark/e": brief("spark", "unknown", 1 * HOUR),
        }
        self.rows = {r["lane"]: r for r in lane_table.rows(
            [lane("spark"), lane("codex", until=NOW + HOUR), lane("zen", benched=True),
             lane("idle", active=False)], self.briefs, NOW)}

    def test_window_counts_only_the_last_24_hours(self):
        self.assertEqual((self.rows["spark"]["done"], self.rows["spark"]["failed"]), (2, 1))

    def test_env_error_is_on_the_env_side_and_not_a_model_failure(self):
        codex = self.rows["codex"]
        self.assertEqual((codex["done"], codex["failed"], codex["env_failed"]), (1, 0, 1))
        self.assertTrue(codex["env_broken"])
        self.assertFalse(self.rows["spark"]["env_broken"])
        self.assertEqual(self.rows["spark"]["env_failed"], 0)

    def test_env_failure_outside_the_window_is_not_counted(self):
        zen = self.rows["zen"]
        self.assertEqual((zen["done"], zen["failed"], zen["env_failed"], zen["env_broken"]),
                         (0, 0, 0, False))
        self.assertTrue(zen["benched"])

    def test_a_lane_with_no_briefs_shows_zeros_not_a_missing_row(self):
        self.assertEqual(list(self.rows), ["spark", "codex", "zen", "idle"])
        idle = self.rows["idle"]
        self.assertEqual((idle["done"], idle["failed"], idle["env_failed"]), (0, 0, 0))
        self.assertFalse(idle["active"])

    def test_a_later_done_clears_env_broken_and_a_limit_is_not_broken(self):
        briefs = {"a/1": brief("a", "env_error", 5 * HOUR), "a/2": brief("a", "done", 1 * HOUR),
                  "b/1": brief("b", "env_error", 1 * HOUR, limit=True)}
        got = {r["lane"]: r for r in lane_table.rows([lane("a"), lane("b")], briefs, NOW)}
        self.assertFalse(got["a"]["env_broken"])
        self.assertEqual(got["a"]["env_failed"], 1)
        self.assertFalse(got["b"]["env_broken"])
        self.assertEqual(got["b"]["env_failed"], 1)

    def test_a_numbered_slot_brief_counts_for_its_lane(self):
        got = lane_table.rows([lane("spark")], {"x": brief("spark-2", "done", HOUR)}, NOW)
        self.assertEqual(got[0]["done"], 1)


class Roundtrip(unittest.TestCase):
    def test_markdown_rows_parse_back_and_the_lane_state_reader_ignores_them(self):
        table = lane_table.rows([lane("spark", until=NOW + HOUR, benched=True)],
                                {"s/1": brief("spark", "done", HOUR),
                                 "s/2": brief("spark", "env_error", 2 * HOUR)}, NOW)
        text = "\n".join(lane_table.markdown(table))
        self.assertIn("| spark | yes | 2027-01-15 09:00:00Z | yes | no | 1 | 0 | 1 |", text)
        got = lane_table.parse_rows(text)
        self.assertEqual(got, [{"lane": "spark", "active": True,
                                "limited_until": "2027-01-15 09:00:00Z", "benched": True,
                                "env_broken": False, "done": 1, "failed": 0, "env_failed": 1}])
        self.assertEqual(lane_state.published_rows(text), [])

    def test_old_comment_without_the_table_has_no_rows(self):
        self.assertEqual(lane_table.parse_rows(LANES_MARKER + "\n| spark | serving | now | ok |"), [])


def page(rows):
    return render_lanes({"lanes": [], "scoreboard": {}, "lane_table": rows})


class Render(unittest.TestCase):
    def test_section_shows_each_lane_with_its_counts(self):
        html = page([{"lane": "spark", "active": True, "limited_until": "", "benched": False,
                      "env_broken": True, "done": 4, "failed": 1, "env_failed": 2}])
        self.assertIn('class="section lanes-table"', html)
        self.assertIn('<th scope="row">spark</th><td>yes</td><td>-</td><td>no</td><td>yes</td>'
                      '<td>4</td><td>1</td><td>2</td>', html)
        self.assertIn("1 env broken", html)

    def test_text_is_escaped(self):
        html = page([{"lane": "<img src=x>", "active": False, "limited_until": "<b>x</b>",
                      "benched": False, "env_broken": False, "done": 0, "failed": 0,
                      "env_failed": 0}])
        self.assertNotIn("<img src=x>", html)
        self.assertNotIn("<b>x</b>", html)
        self.assertIn("&lt;img src=x&gt;", html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)

    def test_older_status_comment_renders_as_before(self):
        old = {"body": LANES_MARKER + "\n| spark | serving | 2030-01-02 00:01:00Z | ok |"}
        with_key = render_lanes(_lane_view_data({"lanes": [old]}, []))
        self.assertNotIn("lanes-table", with_key)
        data = _lane_view_data({"lanes": [old]}, [])
        data.pop("lane_table")
        self.assertEqual(with_key, render_lanes(data))

    def test_dashboard_reads_the_newest_status_comment(self):
        newer = LANES_MARKER + "\n" + "\n".join(lane_table.markdown(
            lane_table.rows([lane("zen")], {}, NOW)))
        older = LANES_MARKER + "\n" + "\n".join(lane_table.markdown(
            lane_table.rows([lane("spark")], {}, NOW)))
        got = _lane_table_rows([{"body": older, "created_at": "2030-01-01T00:00:00Z"},
                                {"body": newer, "created_at": "2030-01-02T00:00:00Z"}])
        self.assertEqual([r["lane"] for r in got], ["zen"])
        self.assertEqual(got[0]["done"], 0)


if __name__ == "__main__":
    unittest.main()
