"""Dashboard usage upload and rendering behavior."""
import io
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard import usage
from dashboard.server import _dispatch_get, _handler_for
from dashboard.usage import Store

NOW = datetime(2026, 10, 18, 14, 30, tzinfo=timezone.utc)


def reading(provider, lanes, window, used=None, resets_at=None, age=timedelta(minutes=8),
            source="fixture", note="", **extra):
    row = {"provider": provider, "lanes": lanes, "window": window, "used_pct": used,
           "remaining": None, "unit": "percent" if used is not None else None,
           "resets_at": resets_at, "source": source, "as_of": (NOW - age).isoformat(),
           "note": note, "holds": {}}
    row.update(extra)
    return row


def subscription_reading(**changes):
    reset = (NOW + timedelta(days=4)).isoformat()
    pace = {"provider": "example-subscription", "window": "weekly", "used_pct": 41,
            "elapsed_pct": 43, "resets_at": reset,
            "observed_at": (NOW - timedelta(minutes=8)).isoformat(),
            "verdict": "on", "running": 2, "allowed": 5,
            "running_until": (NOW + timedelta(minutes=1)).isoformat()}
    pace.update(changes)
    return reading("example-subscription", ["example-slot"], "weekly", 41, reset,
                   subscription_pace=pace)



def allowance_reading(provider="openrouter", **changes):
    reset = "2026-10-19T00:00:00+00:00"
    allowance = {"provider": provider, "unit": "requests" if provider == "openrouter" else "neurons",
                 "used": 0, "limit": 1000, "resets_at": reset,
                 "observed_at": (NOW - timedelta(minutes=8)).isoformat(),
                 "target_hour": 18, "target_share": 90, "slack": 10}
    allowance.update(changes)
    return reading(provider, [provider], "daily", 0, reset, daily_allowance=allowance)

def section(body, heading_id):
    """The markup of one section of the Usage view, by its heading id."""
    # AI-REVIEW 2026-11-27 [nemotron-3.5-super-vl] PRRT_kwDOVESCW8683UZU (Elder, PR #3668):
    # Assert missing markup explicitly in both normal and unreadable meter cases.
    start = body.find('aria-labelledby="%s"' % heading_id)
    if start < 0:
        raise AssertionError("no Usage section for %s" % heading_id)
    end = body.find("</section>", start)
    if end < 0:
        raise AssertionError("no closing tag for Usage section %s" % heading_id)
    return body[start:end]


def provider_row(body, name):
    """The markup of one provider row, by its name."""
    match = re.search(r'<li class="u[pq]"><div class="u[pq]-head"><h3 class="up-name">%s</h3>.*?</div></li>'
                      % re.escape(name), body, re.S)
    if not match:
        raise AssertionError("no provider row for %s" % name)
    return match.group(0)


class UsageDashboardTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"LOOM_DASHBOARD_TZ": "UTC"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_subscription_summary_uses_the_station_verdict(self):
        for verdict in ("behind", "on", "ahead"):
            with self.subTest(verdict=verdict):
                page = usage.render(usage.build([subscription_reading(verdict=verdict)], NOW))
                summary = section(page, "usage-subscriptions")
                self.assertIn(f"41% used, 43% elapsed, {verdict} pace", summary)

    def test_subscription_meter_can_be_unreadable_while_slot_counts_are_fresh(self):
        cases = {
            "missing": dict(window=None, used_pct=None, elapsed_pct=None, resets_at=None,
                            observed_at=None, verdict=None),
            "stale": {"observed_at": (NOW - timedelta(hours=3)).isoformat()},
            "reset": {"resets_at": NOW.isoformat()},
            "future": {"observed_at": (NOW + timedelta(minutes=1)).isoformat()},
            "malformed": {"used_pct": True},
            "out-of-range timestamp": {"observed_at": "0001-01-01T00:00:00+01:00"},
        }
        for reason, changes in cases.items():
            with self.subTest(reason=reason):
                page = usage.render(usage.build([subscription_reading(**changes)], NOW))
                summary = section(page, "usage-subscriptions")
                self.assertIn("No reading", summary)
                self.assertIn("2 of 5 slots running", summary)
                self.assertNotIn("% used", summary)
                self.assertNotIn("% elapsed", summary)

    def test_subscription_summary_ages_with_the_uploaded_snapshot(self):
        row = subscription_reading()
        store = Store()
        store.upload([row], now=NOW)
        summary = section(usage.render(usage.build(store.snapshot()["readings"],
                                                   NOW + timedelta(hours=3))),
                          "usage-subscriptions")
        self.assertIn("No reading", summary)
        self.assertIn("Slot counts unknown", summary)
        self.assertNotIn("2 of 5", summary)

    def test_runner_evidence_expires_before_the_subscription_meter(self):
        view = usage.build([subscription_reading()], NOW + timedelta(seconds=61))
        summary = section(usage.render(view), "usage-subscriptions")
        self.assertIn("41% used", summary)
        self.assertIn("5 slots allowed, running unknown", summary)
        self.assertNotIn("2 of 5 slots running", summary)

    def test_unknown_slot_counts_are_independent_of_a_valid_meter(self):
        cases = (
            (None, None, "Slot counts unknown"),
            (0, None, "0 slots running, allowed unknown"),
            (True, 5, "5 slots allowed, running unknown"),
        )
        for running, allowed, expected in cases:
            with self.subTest(running=running, allowed=allowed):
                row = subscription_reading(running=running, allowed=allowed)
                summary = section(usage.render(usage.build([row], NOW)), "usage-subscriptions")
                self.assertIn("41% used", summary)
                self.assertIn(expected, summary)

    def test_legacy_or_mismatched_metadata_does_not_add_a_subscription(self):
        rows = [reading("example-service", [], "weekly", 15),
                subscription_reading(provider="another-subscription")]
        page = usage.render(usage.build(rows, NOW))
        self.assertNotIn('aria-labelledby="usage-subscriptions"', page)
        self.assertIn("15% used", provider_row(page, "example-service"))

    def test_daily_allowance_shows_zero_and_keeps_counts_without_a_target(self):
        rows = [allowance_reading(), allowance_reading("workersai", used=2999.5, limit=10000,
                                                       target_hour=None, target_share=None)]
        summary = section(usage.render(usage.build(rows, NOW)), "usage-daily-allowances")
        self.assertIn("OpenRouter", summary)
        self.assertIn("0 of 1000 requests used", summary)
        self.assertIn("Resets 2026-10-19 00:00 UTC", summary)
        self.assertIn("Behind pace, target 90% by 18:00 UTC", summary)
        self.assertIn("Workers AI", summary)
        self.assertIn("2999.50 of 10000 Neurons used", summary)
        self.assertEqual(summary.count("target 90%"), 1)

    def test_daily_allowances_include_missing_providers_in_partial_uploads(self):
        legacy = reading("openrouter", ["openrouter"], "daily", 0)
        for row, expected in ((legacy, "No reading."),
                              (allowance_reading(), "0 of 1000 requests used")):
            with self.subTest(row=row):
                store = Store()
                store.upload([row], now=NOW)
                page = usage.render(usage.build(store.snapshot()["readings"], NOW))
                daily = section(page, "usage-daily-allowances")
                self.assertIn(expected, provider_row(daily, "OpenRouter"))
                self.assertIn("No reading.", provider_row(daily, "Workers AI"))

    def test_daily_allowance_is_reaged_on_read(self):
        near_midnight = NOW.replace(hour=23, minute=59)
        cases = (
            (allowance_reading(), NOW + timedelta(hours=3)),
            (allowance_reading(observed_at=near_midnight.isoformat()), near_midnight + timedelta(minutes=1)),
            (allowance_reading(used=None), NOW),
            (allowance_reading(used=True), NOW),
        )
        for row, now in cases:
            with self.subTest(row=row, now=now):
                store = Store()
                store.upload([row], now=NOW)
                summary = section(usage.render(usage.build(store.snapshot()["readings"], now)),
                                  "usage-daily-allowances")
                self.assertIn("No reading", summary)
                self.assertNotIn("requests used", summary)
                self.assertNotIn("90%", summary)

    def test_unknown_usage_with_an_old_observation_is_labeled_stale(self):
        row = reading("claude", ["claude"], "all", age=timedelta(minutes=5),
                      observed_at=(NOW - timedelta(days=7)).isoformat(),
                      note="no CLI usage reading yet")
        page = usage.render(usage.build([row], NOW))
        self.assertIn("STALE: read 7d 0h ago", page)
        self.assertIn("up-status up-warn\">stale", provider_row(page, "claude"))

    def test_authenticated_upload_renders_the_usage_page_worst_first(self):
        class State:
            pass

        state = State()
        handler_type = _handler_for(state)
        now = datetime.now(timezone.utc)
        stamp = now.isoformat()
        readings = [
            {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 65,
             "remaining": None, "unit": "percent", "resets_at": (now + timedelta(days=3)).isoformat(),
             "source": "session fixture", "as_of": stamp, "note": ""},
            {"provider": "anthropic", "lanes": ["anthropic"], "window": "credit", "used_pct": 90,
             "remaining": 2, "unit": "USD", "resets_at": (now + timedelta(hours=2)).isoformat(),
             "source": "budget fixture", "as_of": stamp, "note": ""},
            {"provider": "spark", "lanes": ["spark"], "window": "all", "used_pct": None,
             "remaining": None, "unit": None, "resets_at": None, "source": "not exposed",
             "as_of": stamp, "note": "adapter unavailable"},
        ]
        with patch.dict(os.environ, {"LOOM_UPLOAD_TOKEN": "YOUR_UPLOAD_TOKEN_HERE"}):
            def post(auth):
                handler = handler_type.__new__(handler_type)
                handler.path = "/api/usage"
                handler.headers = Message()
                raw = json.dumps(readings).encode()
                handler.headers["Content-Length"] = str(len(raw))
                if auth:
                    handler.headers["Authorization"] = auth
                handler.rfile = io.BytesIO(raw)
                result = []
                handler.send_json = lambda code, value: result.append((code, value))
                handler.do_POST()
                return result[0]
            self.assertEqual(post("")[0], 401)
            self.assertEqual(post("Bearer YOUR_UPLOAD_TOKEN_HERE")[0], 201)

        class Handler:
            path = "/usage"

            def send_page(self, body, code=200):
                self.result = (code, body)
        handler = Handler()
        _dispatch_get(handler, state)
        code, body = handler.result
        self.assertEqual(code, 200)
        limits = section(body, "usage-providers")
        # The fullest meter comes first; a provider with no figure is in its own section.
        self.assertLess(limits.index(">anthropic<"), limits.index(">codex<"))
        self.assertNotIn(">spark<", limits)
        self.assertIn(">spark<", section(body, "usage-quiet"))
        anthropic = provider_row(body, "anthropic")
        self.assertIn("<strong>90%</strong> used", anthropic)
        self.assertIn("<strong>10%</strong> left", anthropic)
        self.assertIn("(USD 2.00 left)", anthropic)
        self.assertIn("near limit", anthropic)
        self.assertIn("Expires ", anthropic)
        self.assertIn("budget fixture", anthropic)
        self.assertIn("anthropic credit is 90% used.", section(body, "usage-asks"))
        self.assertIn("Adapter unavailable.", provider_row(body, "spark"))
        self.assertIn("Snapshot read", body)

    def test_the_page_answers_used_left_reset_pace_and_lanes_from_fixture_data(self):
        rows = [
            # 18 hours into a 7-day window at 33%: the pace runs it out early.
            reading("codex", ["codex", "codex-2"], "weekly", 33.0,
                    (NOW + timedelta(days=6, hours=6)).isoformat(), source="codex session logs",
                    window_minutes=10080),
            # 1h 14m into a 5-hour window at 10%: it lasts to the reset.
            reading("codex", ["codex", "codex-2"], "5-hour", 10.0,
                    (NOW + timedelta(hours=3, minutes=38)).isoformat(), source="codex session logs"),
        ]
        prs = [{"body": "Loom ticket quadseven.loom-%d, lane codex, model gpt-6-sol." % n,
                "created_at": (NOW - timedelta(days=n)).isoformat()} for n in (1, 2, 30)]
        body = usage.render(usage.build(rows, NOW, prs=prs))
        codex = provider_row(body, "codex")
        self.assertIn("2 of 2 lanes free", codex)
        self.assertIn('aria-label="33% used, 67% left"', codex)
        self.assertIn("Resets 2026-10-24 20:30 UTC (in 6d 6h).", codex)
        self.assertIn("runs out early", codex)
        self.assertRegex(codex, r"Pace 1\.\d+%/h since the window opened: runs out")
        self.assertIn("lasts to the reset, about", codex)
        self.assertIn('class="um-proj"', codex)
        # The lanes that spend it, their model, and their pull requests this week.
        self.assertIn("codex, codex-2", codex)
        self.assertIn("gpt-6-sol / 2 PRs in 7d", codex)
        self.assertIn("codex weekly: at this pace it runs out in ", section(body, "usage-asks"))
        self.assertIn("Tightest meter: codex weekly at 33% used.", body)

    def test_missing_usage_shows_no_reading_and_keeps_the_explanation(self):
        rows = [reading("claude", ["claude"], "all", source="not exposed", note="not exposed yet"),
                reading("anthropic", ["anthropic"], "credit", source="bus/spend.py",
                        note="budget is not configured")]
        rows[0]["holds"] = {"anthropic": "limit: out of credit; unavailable until 2026-10-19T00:11:00Z"}
        body = usage.render(usage.build(rows, NOW))
        anthropic = provider_row(body, "anthropic")
        self.assertIn('<div class="um-bar um-unknown" aria-hidden="true"></div>', anthropic)
        self.assertIn('<p class="um-fig">No reading</p>', anthropic)
        self.assertIn("Budget is not configured.", anthropic)
        self.assertNotIn("% used", anthropic)
        self.assertIn("out of credit until 2026-10-19 00:11 UTC (in 9h 41m)", anthropic)
        self.assertIn(">held<", anthropic)
        claude = provider_row(body, "claude")
        self.assertIn("Not exposed yet.", claude)
        self.assertNotIn("Source: not exposed", claude)
        asks = section(body, "usage-asks")
        self.assertIn("anthropic: 1 lane out of credit until", asks)
        self.assertIn("no API reads the prepaid balance, so set LOOM_ANTHROPIC_BUDGET_USD", asks)
        self.assertIn("LOOM_ANTHROPIC_BUDGET_SINCE", asks)
        self.assertIn("1 of 2 lanes can take work: 1 held at a limit.", body)

    def test_a_snapshot_older_than_two_hours_is_marked_stale_everywhere(self):
        rows = [reading("codex", ["codex"], "weekly", 50, (NOW + timedelta(days=2)).isoformat(),
                        age=timedelta(hours=19)),
                reading("zen", ["zen"], "all", age=timedelta(hours=19), note="not exposed yet")]
        body = usage.render(usage.build(rows, NOW))
        self.assertIn("<strong>Stale snapshot.</strong>", body)
        self.assertIn("2026-10-17 19:30 UTC (19h 0m ago)", body)
        self.assertNotIn("Snapshot read", body)
        codex = provider_row(body, "codex")
        self.assertIn(">stale<", codex)
        self.assertIn("um-bar um-unknown", codex)
        self.assertIn('<p class="um-fig">No reading</p>', codex)
        self.assertNotIn("50%", codex)
        self.assertIn("Stale: read 19h 0m ago.", codex)
        self.assertNotIn("Pace", codex)
        asks = section(body, "usage-asks")
        self.assertIn("The usage snapshot is 19h 0m old", asks)
        # One ask for the whole snapshot, not one per reading.
        self.assertEqual(asks.count("<li"), 1)
        # A stale figure never names the tightest meter.
        self.assertNotIn("Tightest meter", body)
        # A fresh unknown provider remains in the quiet list.
        quiet = usage.render(usage.build([reading("zen", ["zen"], "all")], NOW))
        self.assertIn(">zen<", section(quiet, "usage-quiet"))
        self.assertIn("STALE: read 19h 0m ago", provider_row(body, "zen"))

    def test_one_stale_reading_in_a_fresh_snapshot_is_flagged_on_its_own(self):
        rows = [reading("codex", ["codex"], "weekly", 40, (NOW + timedelta(days=2)).isoformat(),
                        observed_at=(NOW - timedelta(hours=5)).isoformat()),
                reading("zen", ["zen"], "all")]
        body = usage.render(usage.build(rows, NOW))
        self.assertIn("Snapshot read 2026-10-18 14:22 UTC (8m ago)", body)
        self.assertIn("codex weekly: reading is stale (read 5h 0m ago).", section(body, "usage-asks"))
        self.assertIn("codex last reported 2026-10-18 09:30 UTC (5h 0m ago)", provider_row(body, "codex"))

    def test_a_window_that_reset_after_its_reading_is_history_not_a_figure(self):
        rows = [reading("codex", ["codex"], "5-hour", 97, (NOW - timedelta(minutes=20)).isoformat(),
                        age=timedelta(minutes=50))]
        body = usage.render(usage.build(rows, NOW))
        codex = provider_row(body, "codex")
        self.assertIn("Stale: the window reset 20m ago, after this reading.", codex)
        self.assertIn('<p class="um-fig">No reading</p>', codex)
        self.assertNotIn("97%", codex)
        self.assertNotIn("near limit", codex)
        self.assertNotIn("is 97% used", body)

    def test_staleness_parity_with_bus_usage_for_credit_reset_now_and_reexports(self):
        from bus import usage as bus_usage

        self.assertIs(usage.STALE_AFTER, bus_usage.STALE_AFTER)
        self.assertIs(usage.WINDOW_MINUTES, bus_usage.WINDOW_MINUTES)
        self.assertIs(usage.HOLD_UNTIL, bus_usage.HOLD_UNTIL)
        self.assertIs(usage.parse_time, bus_usage.parse_time)
        self.assertIs(usage.span, bus_usage.span)

        credit = reading("anthropic", ["anthropic"], "credit", 45,
                         (NOW - timedelta(hours=1)).isoformat(),
                         observed_at=(NOW - timedelta(minutes=10)).isoformat())
        self.assertIsNone(usage.read_window(credit, NOW)["stale"])
        self.assertIsNone(bus_usage.stale_reason(credit, NOW.timestamp()))

        reset_now = reading("codex", ["codex"], "5-hour", 50, NOW.isoformat(),
                            observed_at=(NOW - timedelta(minutes=10)).isoformat())
        self.assertEqual(usage.read_window(reset_now, NOW)["stale"],
                         "the window reset now, after this reading")
        self.assertEqual(bus_usage.stale_reason(reset_now, NOW.timestamp()),
                         "the window reset now, after this reading")

        future = reading("codex", ["codex"], "weekly", 50, (NOW + timedelta(days=1)).isoformat(),
                         observed_at=(NOW + timedelta(minutes=5)).isoformat())
        self.assertEqual(usage.read_window(future, NOW)["stale"],
                         bus_usage.stale_reason(future, NOW.timestamp()))

        missing_obs = {"provider": "codex", "lanes": ["codex"], "window": "weekly", "used_pct": 50,
                       "resets_at": (NOW + timedelta(days=1)).isoformat()}
        self.assertEqual(usage.read_window(missing_obs, NOW)["stale"],
                         bus_usage.stale_reason(missing_obs, NOW.timestamp()))

    def test_a_meter_with_an_unknown_observation_time_hides_its_figure(self):
        for observation in (None, "invalid", (NOW + timedelta(minutes=1)).isoformat()):
            with self.subTest(observation=observation):
                record = reading("codex", ["codex"], "weekly", 53,
                                 (NOW + timedelta(days=1)).isoformat(), observed_at=observation)
                store = Store()
                store.upload([record], now=NOW)
                page = usage.render(usage.build(store.snapshot()["readings"], NOW))
                codex = provider_row(page, "codex")
                self.assertIn('<p class="um-fig">No reading</p>', codex)
                self.assertNotIn("53%", codex)

    def test_lanes_group_by_state_and_holds_read_in_the_dashboard_timezone(self):
        rows = [reading("spark", [lane], "thermal hold", source="state/usage/%s.limit" % lane,
                        note="no active hold") for lane in ("spark", "spark-2", "spark-3")]
        rows[0]["holds"] = {"spark-2": "the spark endpoint did not answer (curl exit 28)",
                            "spark-3": "limit: provider limit reached; lane waits until 2026-10-18T14:00:00Z"}
        with patch.dict(os.environ, {"LOOM_DASHBOARD_TZ": "America/New_York"}):
            body = usage.render(usage.build(rows, NOW))
        spark = provider_row(body, "spark")
        self.assertIn("none active on 3 lanes", spark)
        self.assertEqual(spark.count("Thermal hold"), 1)
        self.assertIn("partly down", spark)
        self.assertIn("ul ul-down", spark)
        self.assertIn("down: the spark endpoint did not answer (curl exit 28)", spark)
        # spark-3's hold ended 30m ago: it no longer holds the lane.
        self.assertIn("free: its hold (provider limit reached) ended 2026-10-18 10:00 EDT (30m ago)", spark)
        self.assertIn("state/usage/spark.limit, state/usage/spark-2.limit, state/usage/spark-3.limit", spark)

    def test_a_published_state_outside_the_known_four_falls_back_to_the_hold(self):
        rows = [reading("spark", ["spark", "spark-2", "spark-3"], "thermal hold")]
        rows[0]["holds"] = {"spark": "the spark endpoint did not answer (curl exit 28)"}
        lane_rows = [{"lane": "spark", "state": "busy", "reason": "on a ticket"},
                     {"lane": "spark-2", "state": "parked"},
                     {"lane": "spark-3", "state": "serving", "reason": "Accepting work"}]
        data = usage.build(rows, NOW, lane_rows=lane_rows)
        groups = {g["kind"]: g for g in data["providers"][0]["groups"]}
        # spark's unknown state is ignored for its own hold; spark-2 has no reason.
        self.assertEqual(sorted(groups), ["down", "free"])
        self.assertEqual(sorted(lane for g in data["providers"][0]["groups"]
                                if g["kind"] == "down" for lane in g["lanes"]),
                         ["spark", "spark-2"])
        self.assertEqual(groups["free"]["lanes"], ["spark-3"])
        self.assertIn("spark", usage.render(data))

    def test_a_hold_that_has_ended_stops_counting_the_lane_down(self):
        # The live page showed a spark lane "down" from a hold that ended over
        # an hour before, because the lane had written no heartbeat since.
        rows = [reading("spark", ["spark", "spark-2"], "all", note="not exposed")]
        rows[0]["holds"] = {"spark": "limit: the spark endpoint answered 503; unavailable until 2026-10-18T13:25:00Z",
                            "spark-2": "limit: the spark endpoint answered 503; unavailable until 2026-10-18T15:00:00Z"}
        data = usage.build(rows, NOW)
        spark = data["providers"][0]
        self.assertEqual((data["free"], data["down"], data["held"]), (1, 1, 0))
        self.assertEqual(spark["status"], "partly down")
        kinds = {lane: g["kind"] for g in spark["groups"] for lane in g["lanes"]}
        self.assertEqual(kinds, {"spark": "free", "spark-2": "down"})
        asks = " ".join(text for _, text in data["asks"])
        self.assertIn("spark: 1 lane down: the spark endpoint answered 503 until 2026-10-18 15:00 UTC (in 30m).", asks)
        self.assertNotIn("ended", asks)
        body = usage.render(data)
        self.assertIn("free: its hold (the spark endpoint answered 503) ended 2026-10-18 13:25 UTC (1h 5m ago)",
                      provider_row(body, "spark"))

    def test_every_lane_whose_hold_ended_is_free_not_down(self):
        rows = [reading("spark", ["spark"], "all", note="not exposed")]
        rows[0]["holds"] = {"spark": "limit: the spark endpoint answered 503; unavailable until 2026-10-18T13:25:00Z"}
        data = usage.build(rows, NOW)
        self.assertEqual(data["providers"][0]["status"], "no meter")
        self.assertEqual((data["free"], data["down"]), (1, 0))
        self.assertIn("1 of 1 lane can take work.", usage.render(data))

    def test_no_snapshot_says_what_is_missing_and_when_it_fills(self):
        body = usage.render(usage.build([], NOW))
        self.assertIn('class="empty-state"', body)
        self.assertIn("No usage snapshot has arrived since the dashboard started", body)
        self.assertIn("after its next pass", body)
        self.assertNotIn('aria-labelledby="usage-daily-allowances"', body)

    def test_nothing_to_ask_says_so(self):
        rows = [reading("codex", ["codex"], "weekly", 10, (NOW + timedelta(days=1)).isoformat())]
        body = usage.render(usage.build(rows, NOW))
        self.assertIn("Nothing: no lane is held", section(body, "usage-asks"))
        self.assertIn(">ok<", provider_row(body, "codex"))

    def test_upload_keeps_valid_observed_time_and_window_length_and_drops_bad_ones(self):
        good = reading("codex", ["codex"], "weekly", 10, observed_at="2026-10-18T14:00:00Z",
                       window_minutes=10080)
        bad = reading("codex", ["codex"], "5-hour", 10, observed_at="yesterday", window_minutes=True)
        rows = usage.validate([good, bad])
        self.assertEqual((rows[0]["observed_at"], rows[0]["window_minutes"]), ("2026-10-18T14:00:00Z", 10080))
        self.assertEqual((rows[1]["observed_at"], rows[1]["window_minutes"]), (None, None))

    def test_store_keeps_the_newest_upload_per_provider(self):
        store = Store()
        store.upload([reading("codex", ["codex"], "weekly", 10), reading("zen", ["zen"], "all")])
        store.upload([reading("codex", ["codex"], "weekly", 20)])
        self.assertEqual(store.providers["codex"][0]["used_pct"], 20)
        self.assertIn("zen", store.providers)


    def test_a_limit_reading_says_held_until_the_reset_or_when_the_last_limit_lifted(self):
        rows = [reading("claude", ["claude"], "limit", resets_at=(NOW + timedelta(hours=2)).isoformat(),
                        source="lane heartbeat", note="limited: provider limit reached",
                        observed_at=(NOW - timedelta(minutes=30)).isoformat()),
                reading("agy", ["agy"], "limit", resets_at=(NOW - timedelta(hours=1)).isoformat(),
                        source="lane heartbeat", note="last limit: quota",
                        observed_at=(NOW - timedelta(hours=5)).isoformat()),
                reading("zai", ["zai"], "limit", source="lane heartbeat", note="no limit seen")]
        rows[0]["holds"] = {"claude": "limit: provider limit reached; lane waits until 2026-10-18T16:30:00Z"}
        body = usage.render(usage.build(rows, NOW))
        claude = provider_row(body, "claude")
        self.assertIn(">Limit<", claude)
        self.assertIn("claude limited until 2026-10-18 16:30 UTC (in 2h 0m): provider limit reached.", claude)
        agy = provider_row(body, "agy")
        self.assertIn("STALE: read 5h 0m ago.", agy)
        self.assertIn("agy last limited 5h 0m ago, lifted 2026-10-18 13:30 UTC (1h 0m ago): quota.", agy)
        self.assertIn("zai: no limit seen in its heartbeat.", provider_row(body, "zai"))

    def test_each_provider_names_the_machine_its_readings_came_from(self):
        rows = usage.validate([reading("codex", ["codex"], "weekly", 10,
                                       (NOW + timedelta(days=1)).isoformat(), host="lane-box"),
                               reading("zen", ["zen"], "all", host=7)])
        self.assertEqual((rows[0]["host"], rows[1]["host"]), ("lane-box", None))
        body = usage.render(usage.build(rows, NOW))
        self.assertIn("collected on lane-box", provider_row(body, "codex"))
        self.assertNotIn("collected on", provider_row(body, "zen"))

    def test_runner_resources_render_per_repo_on_the_usage_view(self):
        row = reading("owner/app", ["opencode-go-2"], "run", source="runner cgroup",
                      peak_mem_mib=2048.0, peak_cpu_cores=1.5, wall_s=120.0, repo="owner/app")
        body = usage.render(usage.build([row], NOW))
        cell = provider_row(body, "owner/app")
        self.assertIn("2048", cell)
        self.assertIn("1.5", cell)
        self.assertIn("120", cell)

    def test_get_api_usage_serves_the_live_snapshot_to_the_read_token_only(self):
        class State:
            pass

        state = State()
        state.usage = Store()
        state.usage.upload([reading("codex", ["codex"], "weekly", 10)], now=NOW)

        def get(auth):
            handler = type("Handler", (), {})()
            handler.path = "/api/usage"
            handler.headers = Message()
            if auth:
                handler.headers["Authorization"] = auth
            result = []
            handler.send_json = lambda code, value: result.append((code, value))
            handler.send_text = lambda code, value: result.append((code, value))
            _dispatch_get(handler, state)
            return result[0]
        with patch.dict(os.environ, {"LOOM_HANDOFF_TOKEN": "YOUR_HANDOFF_TOKEN_HERE",
                                     "LOOM_UPLOAD_TOKEN": "YOUR_UPLOAD_TOKEN_HERE"}):
            self.assertEqual(get("")[0], 401)
            self.assertEqual(get("Bearer wrong")[0], 401)
            code, packet = get("Bearer YOUR_HANDOFF_TOKEN_HERE")
        self.assertEqual(code, 200)
        self.assertEqual(packet["received_at"], NOW.isoformat())
        self.assertEqual([row["used_pct"] for row in packet["readings"]], [10])


if __name__ == "__main__":
    unittest.main()
