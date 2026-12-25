import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path

from bus import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_spool_holds_the_upload_body_and_when_it_was_made(self):
        path = usage.write_spool(self.home, [{"provider": "codex"}], 1_700_000_000)
        self.assertEqual(path, os.path.join(self.home, "state", "usage", usage.SPOOL_FILE))
        spool = json.loads(Path(path).read_text())
        self.assertEqual(spool, {"written_at": "2023-11-14T22:13:20+00:00",
                                 "readings": [{"provider": "codex"}]})
        self.assertFalse(os.path.exists(path + ".tmp"))

    def test_the_spool_is_not_taken_for_a_lane_heartbeat(self):
        usage.write_spool(self.home, [{"at": 1_700_000_000}], 1_700_000_000)
        self.assertIsNone(usage.newest_heartbeat(self.home))

    def test_codex_session_rate_limits_produce_five_hour_and_weekly_records(self):
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        (sessions / "sample.jsonl").write_text(json.dumps({
            "type": "event_msg", "payload": {"rate_limits": {
                "primary": {"used_percent": 21, "window_minutes": 300, "resets_in_seconds": 1800},
                "secondary": {"used_percent": 67, "window_minutes": 10080, "resets_in_seconds": 7200},
            }}
        }) + "\n")
        rows = usage.codex_records(["codex", "codex-2"], sessions, 1000)
        self.assertEqual([row["window"] for row in rows], ["5-hour", "weekly"])
        self.assertEqual([row["used_pct"] for row in rows], [21, 67])
        self.assertEqual([row["resets_at"] for row in rows], [
            "1970-01-01T00:46:40+00:00", "1970-01-01T02:16:40+00:00"])

    def test_codex_keeps_weekly_reading_when_a_newer_event_has_only_the_short_window(self):
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        (sessions / "sample.jsonl").write_text(
            '{"timestamp":"2027-01-15T05:00:00Z","type":"event_msg","payload":'
            '{"type":"token_count","rate_limits":{"primary":{"used_percent":12},'
            '"secondary":{"used_percent":37,"window_minutes":10080,"resets_in_seconds":18000}}}}\n'
            '{"timestamp":"2027-01-15T07:50:00Z","type":"event_msg","payload":'
            '{"type":"token_count","rate_limits":{"primary":{"used_percent":19,'
            '"window_minutes":300,"resets_at":1800003600},"secondary":null}}}\n')
        now = 1_800_000_000
        rows = usage.codex_records(["codex"], sessions, now)
        by_window = {row["window"]: row for row in rows}
        self.assertEqual(set(by_window), {"5-hour", "weekly"})
        self.assertEqual(by_window["5-hour"]["used_pct"], 19)
        weekly = by_window["weekly"]
        self.assertEqual(weekly["used_pct"], 37)
        self.assertEqual(weekly["resets_at"], "2027-01-15T10:00:00+00:00")
        self.assertEqual(usage.stale_reason(weekly, now), "read 3h 0m ago")

    def _limit_line(self, used):
        return json.dumps({"type": "event_msg", "payload": {"rate_limits": {
            "primary": {"used_percent": used, "window_minutes": 300, "resets_in_seconds": 60}}}})

    def test_codex_reads_only_the_newest_reading_from_the_tail_of_the_newest_files(self):
        # 2026-10-14: every station pass parsed all 770 session files (4.4 GB)
        # for a reading that sits at the end of the newest one.
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        old = sessions / "old.jsonl"
        old.write_text(self._limit_line(10) + "\n")
        os.utime(old, (1000, 1000))
        new = sessions / "new.jsonl"
        filler = ("x" * 1000 + "\n") * 2000  # 2 MB of lines before the reading
        complete = json.loads(self._limit_line(55))
        complete["payload"]["rate_limits"]["secondary"] = {
            "used_percent": 32, "window_minutes": 10080, "resets_at": 5000}
        new.write_text(self._limit_line(40) + "\n" + filler + json.dumps(complete) + "\n")
        os.utime(new, (2000, 2000))
        opened = []
        real_open = Path.open

        def counting_open(path, *args, **kwargs):
            opened.append(path.name)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", counting_open):
            rows = usage.codex_records(["codex"], sessions, 1000)
        self.assertEqual([row["used_pct"] for row in rows], [55, 32])
        self.assertEqual(opened, ["new.jsonl"])  # the older file is never opened

    def test_codex_falls_back_to_an_older_file_when_the_newest_has_no_reading(self):
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        older = sessions / "older.jsonl"
        older.write_text(self._limit_line(30) + "\n")
        os.utime(older, (1000, 1000))
        newest = sessions / "newest.jsonl"
        newest.write_text('{"type": "other"}\nnot json\n')
        os.utime(newest, (2000, 2000))
        self.assertEqual([row["used_pct"] for row in usage.codex_records(["codex"], sessions, 1000)], [30])

    def test_codex_reads_rate_limits_beside_token_info_as_the_current_cli_writes_them(self):
        # The current CLI's token_count event: payload.info holds token counts
        # and payload.rate_limits sits beside it. The reader looked only inside
        # info, missed every current line and reported a stale older reading.
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        (sessions / "current.jsonl").write_text(json.dumps({
            "timestamp": "2026-10-14T13:35:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5}},
                        "rate_limits": {"limit_id": "codex",
                                        "primary": {"used_percent": 63.0, "window_minutes": 300,
                                                    "resets_at": 1792005045},
                                        "secondary": {"used_percent": 86.0, "window_minutes": 10080,
                                                      "resets_at": 1792472636}}}}) + "\n")
        rows = usage.codex_records(["codex"], sessions, 1791990000)
        self.assertEqual([(row["window"], row["used_pct"]) for row in rows],
                         [("5-hour", 63.0), ("weekly", 86.0)])

    def test_codex_records_carry_when_codex_wrote_the_reading_and_the_window_length(self):
        # as_of is when the station collected the reading; a codex that last
        # ran hours ago wrote it then, and the Usage view must say so.
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        (sessions / "current.jsonl").write_text(json.dumps({
            "timestamp": "2026-10-14T17:35:00.250Z", "type": "event_msg",
            "payload": {"rate_limits": {"primary": {"used_percent": 5.0, "window_minutes": 300,
                                                    "resets_at": 1792005045}}}}) + "\n")
        row = usage.codex_records(["codex"], sessions, 1792000000)[0]
        self.assertEqual(row["observed_at"], "2026-10-14T17:35:00.250000+00:00")
        self.assertEqual(row["window_minutes"], 300)
        self.assertEqual(row["as_of"], "2026-10-14T17:46:40+00:00")

    def test_codex_reading_without_a_timestamp_has_no_observed_time(self):
        sessions = Path(self.home) / "sessions"
        sessions.mkdir()
        (sessions / "old.jsonl").write_text(self._limit_line(12) + "\n")
        row = usage.codex_records(["codex"], sessions, 1000)[0]
        self.assertIsNone(row["observed_at"])
        self.assertEqual(row["window_minutes"], 300)

    def test_each_record_carries_why_its_held_lanes_are_held(self):
        state = Path(self.home) / "state" / "usage"
        state.mkdir(parents=True)
        (state / "zen.json").write_text(json.dumps(
            {"lane": "zen", "available": False, "reason": "limit: out of credit; unavailable until 2030-01-02T00:00:00Z"}))
        (state / "zai.json").write_text(json.dumps({"lane": "zai", "available": True, "reason": "ready"}))
        (state / "workersai.json").write_text("not json")
        rows = usage.collect(self.home, now=1000, lane_names=["zen", "zai", "workersai"])
        holds = {lane: reason for row in rows for lane, reason in row["holds"].items()}
        self.assertEqual(holds, {"zen": "limit: out of credit; unavailable until 2030-01-02T00:00:00Z"})

    def test_unexposed_provider_and_raising_adapter_are_reported(self):
        def broken(_home, _lanes, _env, _now):
            raise RuntimeError("details are not included")
        rows = usage.collect(self.home, now=1000, lane_names=["mystery", "zen"],
                             adapters={"zen": broken})
        by_provider = {row["provider"]: row for row in rows}
        self.assertIsNone(by_provider["mystery"]["used_pct"])
        self.assertIn("not exposed", by_provider["mystery"]["note"])
        self.assertEqual(by_provider["zen"]["note"], "adapter error: RuntimeError")

    def test_anthropic_record_uses_spend_fixture_and_budget(self):
        directory = Path(self.home) / "state" / "usage"
        directory.mkdir(parents=True)
        (directory / "spend.jsonl").write_text(json.dumps({
            "at": 900, "slot": "anthropic", "cost_usd": 2.5
        }) + "\n")
        row = usage.anthropic_records(self.home, ["anthropic", "anthropic-2"], {
            "LOOM_ANTHROPIC_BUDGET_USD": "10",
            "LOOM_ANTHROPIC_BUDGET_SINCE": "1970-01-01",
            "LOOM_ANTHROPIC_FLOOR_USD": "1",
        }, 1000)[0]
        self.assertEqual(row["used_pct"], 25)
        self.assertEqual(row["remaining"], 7.5)
        self.assertEqual(row["note"], "floor USD 1.00")

    def test_anthropic_no_topup_without_budget_reads_as_used_up(self):
        row = usage.anthropic_records(self.home, ["anthropic", "anthropic-2"], {
            "LOOM_NO_TOPUP": "codex,anthropic",
        }, 1000)[0]
        self.assertEqual(row["used_pct"], 100.0)
        self.assertEqual(row["remaining"], 0.0)
        self.assertIn("no top-up", row["note"])

    def test_spark_hold_uses_absolute_end_time(self):
        directory = Path(self.home) / "state" / "usage"
        directory.mkdir(parents=True)
        now = 1_800_000_000
        end = now + 600
        (directory / "spark.limit").write_text("%s endpoint refused\n" % end)

        row = usage._spark_records(self.home, ["spark"], {}, now)[0]

        self.assertEqual(row["resets_at"], "2027-01-15T08:10:00+00:00")
        self.assertEqual(row["note"], "endpoint refused")

    def test_expired_spark_hold_is_reported_as_no_active_hold(self):
        directory = Path(self.home) / "state" / "usage"
        directory.mkdir(parents=True)
        now = 1_800_000_000
        (directory / "spark.limit").write_text("%s endpoint refused\n" % (now - 3600))

        row = usage._spark_records(self.home, ["spark"], {}, now)[0]

        self.assertIsNone(row["used_pct"])
        self.assertIsNone(row["resets_at"])
        self.assertEqual(row["note"], "no active hold")

    def test_spark_slots_read_their_own_limit_files(self):
        directory = Path(self.home) / "state" / "usage"
        directory.mkdir(parents=True)
        now = 1_800_000_000
        (directory / "spark.limit").write_text("%s reason one\n" % (now + 600))
        (directory / "spark-2.limit").write_text("%s reason two\n" % (now + 1200))

        rows = usage._spark_records(self.home, ["spark", "spark-2"], {}, now)

        self.assertEqual([row["lanes"] for row in rows], [["spark"], ["spark-2"]])
        self.assertEqual([row["source"] for row in rows], [
            "state/usage/spark.limit", "state/usage/spark-2.limit"])
        self.assertEqual([row["resets_at"] for row in rows], [
            "2027-01-15T08:10:00+00:00", "2027-01-15T08:20:00+00:00"])
        self.assertEqual([row["note"] for row in rows], ["reason one", "reason two"])


    # -- limit holds, host, credit settings and the command line (loom#813) --
    def _beat(self, lane, **fields):
        state = Path(self.home) / "state" / "usage"
        state.mkdir(parents=True, exist_ok=True)
        beat = {"lane": lane, "at": fields.pop("at", 1_800_000_000)}
        beat.update(fields)
        (state / (lane + ".json")).write_text(json.dumps(beat))

    def test_claude_and_agy_read_limited_until_from_their_heartbeat_then_keep_the_last_limit(self):
        now = 1_800_000_000
        self._beat("claude", available=False, retry_at=now + 3600,
                   reason="limit: provider limit reached; lane waits until 2027-01-15T09:00:00Z")
        self._beat("agy", available=True, reason="")
        rows = usage.collect(self.home, now=now, lane_names=["claude", "agy"], host="lanes")
        by = {row["provider"]: row for row in rows}
        self.assertEqual(by["claude"]["window"], "limit")
        self.assertEqual(by["claude"]["resets_at"], "2027-01-15T09:00:00+00:00")
        self.assertEqual(by["claude"]["note"], "limited: provider limit reached")
        self.assertEqual(by["claude"]["observed_at"], "2027-01-15T08:00:00+00:00")
        self.assertEqual(by["agy"]["note"], "no CLI /usage reading yet; no limit seen")
        self.assertIsNone(by["agy"]["resets_at"])
        # The hold lifts: the reading keeps the last limit and when it was seen.
        self._beat("claude", at=now + 4000, available=True, reason="")
        row = usage.collect(self.home, now=now + 4000, lane_names=["claude"], host="lanes")[0]
        self.assertEqual(row["note"], "last limit: provider limit reached")
        self.assertEqual(row["resets_at"], "2027-01-15T09:00:00+00:00")
        self.assertEqual(row["observed_at"], "2027-01-15T08:00:00+00:00")

    def test_claude_and_agy_use_their_latest_lane_meter(self):
        state = Path(self.home) / "state" / "usage"
        state.mkdir(parents=True)
        (state / "agy.meter.json").write_text(json.dumps({
            "at": 1_800_000_000, "source": "agy /usage", "windows": [{
                "window": "weekly", "used_pct": 42, "remaining": 58,
                "unit": "percent", "resets_at": "2027-01-22T08:00:00Z",
                "window_minutes": 10080}]}))
        row = usage.collect(self.home, now=1_800_000_000, lane_names=["agy"])[0]
        self.assertEqual((row["used_pct"], row["remaining"], row["resets_at"]),
                         (42, 58, "2027-01-22T08:00:00+00:00"))
        self.assertEqual(row["observed_at"], "2027-01-15T08:00:00+00:00")
        self.assertEqual(row["source"], "agy /usage")

    def test_a_hold_whose_retry_time_passed_is_not_a_current_limit(self):
        now = 1_800_000_000
        self._beat("agy", available=False, retry_at=now - 60, reason="limit: quota; lane waits until x")
        row = usage.collect(self.home, now=now, lane_names=["agy"], host="lanes")[0]
        self.assertEqual(row["note"], "no CLI /usage reading yet; no limit seen")

    def test_muse_says_it_reports_no_limit_and_how_old_its_heartbeat_is(self):
        station = Path(self.home) / "state" / "station"
        station.mkdir(parents=True)
        (station / "remote-status.json").write_text(json.dumps(
            {"muse": {"checked_at": 1_800_000_000, "heartbeat": 1_799_999_400, "claims": 0}}))
        row = usage.collect(self.home, now=1_800_000_000, lane_names=["muse"], host="lanes")[0]
        self.assertEqual((row["provider"], row["window"]), ("muse", "limit"))
        self.assertIn("reports no usage or limit to Loom", row["note"])
        self.assertEqual(row["observed_at"], "2027-01-15T07:50:00+00:00")

    def test_anthropic_without_a_budget_names_the_settings_and_the_spend(self):
        directory = Path(self.home) / "state" / "usage"
        directory.mkdir(parents=True)
        (directory / "spend.jsonl").write_text(json.dumps({"at": 900, "slot": "anthropic", "cost_usd": 2.5}) + "\n")
        row = usage.anthropic_records(self.home, ["anthropic"], {}, 1000)[0]
        self.assertIsNone(row["used_pct"])
        self.assertIn("budget is not configured", row["note"])
        self.assertIn("LOOM_ANTHROPIC_BUDGET_USD", row["note"])
        self.assertIn("LOOM_ANTHROPIC_BUDGET_SINCE", row["note"])
        self.assertIn("spent USD 2.50 recorded", row["note"])

    def test_anthropic_credit_reads_used_up_when_every_slot_reports_out_of_credit(self):
        now = 1_800_000_000
        for lane in ("anthropic", "anthropic-2"):
            self._beat(lane, available=False, retry_at=now + 3600,
                       reason="limit: out of credit; unavailable until 2027-01-15T09:00:00Z")
        row = usage.anthropic_records(self.home, ["anthropic", "anthropic-2"], {}, now)[0]
        self.assertEqual((row["used_pct"], row["remaining"]), (100.0, 0.0))
        self.assertEqual(row["source"], "lane heartbeats")
        self.assertIn("every anthropic slot reports out of credit", row["note"])
        # One slot still working: the credit is not known to be gone.
        self._beat("anthropic-2", available=True, reason="")
        row = usage.anthropic_records(self.home, ["anthropic", "anthropic-2"], {}, now)[0]
        self.assertIsNone(row["used_pct"])

    def test_runner_resources_are_collected_per_repo_for_the_usage_view(self):
        logs = Path(self.home) / "logs" / "opencode-go-2"
        logs.mkdir(parents=True)
        (logs / "owner.app-7.resources.json").write_text(json.dumps({
            "repo": "owner/app", "lane": "opencode-go-2", "at": 1000,
            "peak_mem_mib": 2048.0, "peak_cpu_cores": 1.5, "wall_s": 120.0}))
        rows = [r for r in usage.collect(self.home, now=1000, lane_names=[]) if r.get("repo") == "owner/app"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["peak_mem_mib"], 2048.0)
        self.assertEqual(rows[0]["peak_cpu_cores"], 1.5)
        self.assertEqual(rows[0]["wall_s"], 120.0)

    def test_codex_on_a_machine_without_session_logs_says_so(self):
        rows = usage.codex_records(["codex"], Path(self.home) / "no-sessions", 1000)
        self.assertIsNone(rows[0]["used_pct"])
        self.assertEqual(rows[0]["note"], "no codex session logs on this machine")

    def test_every_record_names_the_machine_that_collected_it(self):
        rows = usage.collect(self.home, now=1000, lane_names=["zen", "claude"], host="lane-box")
        self.assertEqual({row["host"] for row in rows}, {"lane-box"})

    def test_the_table_marks_an_old_or_reset_figure_stale(self):
        now = 1_800_000_000
        old = {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 40.0,
               "remaining": None, "resets_at": "2027-01-20T00:00:00+00:00",
               "observed_at": "2027-01-14T00:00:00+00:00", "as_of": "2027-01-15T08:00:00+00:00",
               "host": "lane-box", "note": None}
        reset = dict(old, observed_at="2027-01-15T07:30:00+00:00", resets_at="2027-01-15T07:50:00+00:00")
        fresh = dict(old, observed_at="2027-01-15T07:30:00+00:00")
        lines = usage.table([old, reset, fresh], now)
        self.assertIn("40.0% (stale: read 1d 8h ago)", lines[1])
        self.assertIn("40.0% (stale: the window reset 10m ago, after this reading)", lines[2])
        self.assertIn("\t40.0%\t", lines[3])
        self.assertIn("lane-box", lines[3])

    def test_stale_reason_parity_and_edge_cases(self):
        now = 1_800_000_000  # 2027-01-15T08:00:00Z
        base = {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 40.0,
                "resets_at": "2027-01-20T00:00:00+00:00",
                "observed_at": "2027-01-15T07:50:00+00:00", "as_of": "2027-01-15T08:00:00+00:00"}
        # Future observation timestamp is rejected for metered and unmetered rows.
        future = dict(base, observed_at="2027-01-15T08:05:00+00:00")
        self.assertEqual(usage.stale_reason(future, now), "observation time is in the future")
        self.assertEqual(usage.stale_reason(dict(future, used_pct=None), now),
                         "observation time is in the future")
        # Expired credit window is exempt from expired-reset staleness.
        credit = dict(base, window="credit", resets_at="2027-01-15T07:00:00+00:00")
        self.assertIsNone(usage.stale_reason(credit, now))
        # Exact reset == now uses "now" wording instead of "0m ago".
        reset_now = dict(base, resets_at="2027-01-15T08:00:00+00:00")
        self.assertEqual(usage.stale_reason(reset_now, now),
                         "the window reset now, after this reading")
        # Missing observation time on any metered row (with or without observed_at key).
        no_obs = {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 40.0,
                  "resets_at": "2027-01-20T00:00:00+00:00"}
        self.assertEqual(usage.stale_reason(no_obs, now), "observation time unknown")
        self.assertEqual(usage.stale_reason(dict(base, observed_at=None), now),
                         "observation time unknown")
        self.assertIsNone(usage.stale_reason(dict(no_obs, used_pct=None), now))
        # Unmetered row with an old observation time renders cleanly in table().
        old_unmetered = dict(base, used_pct=None, observed_at="2027-01-15T04:30:00+00:00")
        self.assertEqual(usage.stale_reason(old_unmetered, now), "read 3h 30m ago")
        self.assertIn("\tunknown (stale: read 3h 30m ago)\t", usage.table([old_unmetered], now)[1])

    def test_parse_time_rejects_naive_and_out_of_range_iso_without_overflow(self):
        self.assertIsNone(usage.parse_time("2027-01-15T08:00:00"))
        self.assertIsNone(usage.parse_time("0001-01-01T00:00:00+05:00"))
        self.assertIsNone(usage.parse_time("9999-12-31T23:59:59-05:00"))
        self.assertIsNone(usage._parse("0001-01-01T00:00:00+05:00"))
        self.assertIsNotNone(usage.parse_time("2027-01-15T08:00:00Z"))

    def test_hold_until_regex_strips_full_clause_and_captures_timestamp(self):
        text = "provider limit reached; lane waits until 2027-01-15T09:00:00Z"
        match = usage.HOLD_UNTIL.search(text)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "2027-01-15T09:00:00Z")
        self.assertEqual(usage.HOLD_UNTIL.sub("", text).strip(), "provider limit reached")

    def test_preferred_weekly_lanes_rejects_future_observation_time(self):
        now = 1_800_000_000
        fresh = {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 20.0,
                 "resets_at": "2027-01-15T20:00:00+00:00",
                 "observed_at": "2027-01-15T07:50:00+00:00"}
        future = dict(fresh, lanes=["codex-2"], observed_at="2027-01-15T08:05:00+00:00")
        self.assertEqual(usage.preferred_weekly_lanes([fresh, future], now), {"codex"})

    def test_the_command_off_the_lane_machine_prints_no_figures_as_current(self):
        # A remote brain ran bus.usage on its own machine, read a folder
        # nothing refreshed there, and took it as the usage (loom#813).
        now = 1_800_000_000
        self._beat("codex", at=now - 86400, available=True, reason="")
        limits = Path(self.home) / "state" / "usage" / "limits.json"
        limits.write_text("[]\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = usage.main([], env={"LOOM_HOME": self.home}, now=now)
        self.assertEqual(code, 1)
        self.assertIn("this is not the lane machine", out.getvalue())
        self.assertIn("python3 -m bus.usage --live", out.getvalue())
        self.assertNotIn("provider\tlanes", out.getvalue())
        self.assertEqual(limits.read_text(), "[]\n")

    def test_the_command_on_the_lane_machine_writes_and_prints_the_readings(self):
        now = 1_800_000_000
        self._beat("claude", at=now - 30, available=True, reason="")
        out = io.StringIO()
        with redirect_stdout(out):
            code = usage.main([], env={"LOOM_HOME": self.home}, now=now)
        self.assertEqual(code, 0)
        self.assertIn("provider\tlanes", out.getvalue())
        self.assertTrue((Path(self.home) / "state" / "usage" / "limits.json").exists())

    def test_live_reads_the_dashboard_snapshot_with_the_read_token(self):
        now = 1_800_000_000
        seen = []
        packet = {"received_at": "2027-01-15T07:55:00+00:00", "readings": [
            {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 40.0,
             "remaining": None, "resets_at": "2027-01-20T00:00:00+00:00",
             "observed_at": "2027-01-15T07:50:00+00:00", "as_of": "2027-01-15T07:55:00+00:00",
             "host": "lane-box", "note": None}]}
        env = {"LOOM_TRANSCRIPT_URL": "https://dashboard.example.com/api/transcripts",
               "LOOM_HANDOFF_TOKEN": "YOUR_HANDOFF_TOKEN_HERE"}
        out = io.StringIO()
        with mock.patch.object(usage, "fetch_live", lambda url, token, proxy="": seen.append((url, token)) or packet), \
                redirect_stdout(out):
            code = usage.main(["--live"], env=env, now=now)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [("https://dashboard.example.com/api/usage", "YOUR_HANDOFF_TOKEN_HERE")])
        self.assertIn("uploaded at 2027-01-15T07:55:00+00:00 (5m ago)", out.getvalue())
        self.assertIn("\t40.0%\t", out.getvalue())
        self.assertIn("- Fuel: codex weekly 40% used, resets 2027-01-20T00:00:00Z", out.getvalue())
        self.assertNotIn("YOUR_HANDOFF_TOKEN_HERE", out.getvalue())

    def test_live_without_the_dashboard_settings_names_them(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = usage.main(["--live"], env={}, now=1000)
        self.assertEqual(code, 1)
        self.assertIn("LOOM_TRANSCRIPT_URL", err.getvalue())

    def test_live_goes_through_the_tailnet_proxy_when_set(self):
        # The dashboard is tailnet-only; a remote brain whose shell proxy
        # cannot reach the tailnet read "failed to connect" every tick.
        seen = []
        env = {"LOOM_TRANSCRIPT_URL": "https://dashboard.example.com/api/transcripts",
               "LOOM_HANDOFF_TOKEN": "YOUR_HANDOFF_TOKEN_HERE",
               "LOOM_TAILNET_PROXY": " http://proxy.example.test:3130 "}

        def fetch(url, token, proxy=""):
            seen.append(proxy)
            return {"readings": [], "received_at": None}
        with mock.patch.object(usage, "fetch_live", fetch), redirect_stdout(io.StringIO()):
            usage.main(["--live"], env=env, now=1000)
        self.assertEqual(seen, ["http://proxy.example.test:3130"])

    def test_live_connect_failure_without_a_proxy_names_the_tailnet_proxy(self):
        env = {"LOOM_TRANSCRIPT_URL": "https://dashboard.example.com/api/transcripts",
               "LOOM_HANDOFF_TOKEN": "YOUR_HANDOFF_TOKEN_HERE"}

        def fetch(url, token, proxy=""):
            raise OSError("the usage read failed to connect")
        err = io.StringIO()
        with mock.patch.object(usage, "fetch_live", fetch), redirect_stderr(err):
            code = usage.main(["--live"], env=env, now=1000)
        self.assertEqual(code, 1)
        self.assertIn("failed to connect", err.getvalue())
        self.assertIn("LOOM_TAILNET_PROXY", err.getvalue())
        self.assertNotIn("dashboard.example.com", err.getvalue())

    def test_live_with_an_empty_dashboard_says_no_snapshot_yet(self):
        env = {"LOOM_TRANSCRIPT_URL": "https://dashboard.example.com/api/transcripts",
               "LOOM_HANDOFF_TOKEN": "YOUR_HANDOFF_TOKEN_HERE"}
        out = io.StringIO()
        with mock.patch.object(usage, "fetch_live", lambda url, token, proxy="": {"readings": [], "received_at": None}), \
                redirect_stdout(out):
            code = usage.main(["--live"], env=env, now=1000)
        self.assertEqual(code, 1)
        self.assertIn("holds no usage snapshot yet", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class UtcEpochTest(unittest.TestCase):
    def test_an_out_of_range_stamp_is_unreadable_not_an_error(self):
        # float("1e999") is inf, and fromtimestamp raises OverflowError, which
        # collect() turned into an adapter error for the whole provider.
        self.assertIsNone(usage._utc_epoch("1e999", 0.0))
        self.assertIsNone(usage._utc_epoch(10 ** 20, 0.0, relative=False))
        self.assertTrue(usage._utc_epoch(60, 0.0).startswith("1970-01-01T00:01:00"))
