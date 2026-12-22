"""bus/scorecard.py: each lane and model keeps a scorecard, and a lane that
ships bad work is demoted.

Built from the 2026-10-22 audit's per-lane counts (bus/scorecard.AUDIT,
aggregated, no repo names): the lanes whose damaging verdicts reach the
threshold are demoted, and lane pull requests read from GitHub (a bad-work
finding, a revert, a failed deploy) demote a lane the same way.
"""
from __future__ import annotations

import contextlib
import io
import os
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bus import factory, scorecard, scorecard_size  # noqa: E402
from bus.github import GitHub  # noqa: E402
from dashboard import views  # noqa: E402
from test_bus_factory import Base as FactoryBase, iso as factory_iso  # noqa: E402
from test_bus_factory import NOW as FACTORY_NOW, REPO as FACTORY_REPO  # noqa: E402

AUDIT_AT = scorecard._ts(scorecard.AUDIT_AT)
NOW = AUDIT_AT + 86400
REPO = "example-owner/example-app"
BOT = "grug-tribe"
LANES_LOGIN = "loom-lanes[bot]"
# The lanes the audit's damaging verdicts reach at the default threshold of 3.
# The audit's opencode-go records name their models, which each fall short.
DEMOTED_AT_3 = {"claude", "codex", "spark", "free"}


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def card(now=NOW, env=None, state=None):
    return scorecard.Scorecard(state or tempfile.mkdtemp(), now, env=env or {})


def quiet(fn, *args, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kw)


def audit_records(at):
    """The audit's damaging verdicts per lane and model, as records the
    station would keep: one bad-work finding each, merged at `at`."""
    records = {}
    for (lane, model), (_, _, damaging) in scorecard.AUDIT.items():
        for n in range(damaging):
            records["example-owner/r#%s-%s-%d" % (lane, model, n)] = {
                "lane": lane, "model": model or "unknown", "at": at, "review": "bad-work",
                "merged": True, "sent_back": 0}
    return records


class AuditCounts(unittest.TestCase):
    def seeded(self, now=NOW, env=None, state=None):
        got = card(now=now, env=env, state=state)
        got.data["records"] = audit_records(AUDIT_AT)
        return got

    def test_the_audits_damaging_lanes_are_demoted_at_the_threshold(self):
        got = self.seeded()
        self.assertEqual(set(quiet(got.demote)), DEMOTED_AT_3)
        self.assertIn("8 bad-work findings", got.demoted()["claude"])
        self.assertEqual(set(quiet(self.seeded(env={"LOOM_LANE_DEMOTE_AT": "7"}).demote)),
                         {"claude", "codex"})

    def test_outcomes_past_the_window_demote_nothing(self):
        self.assertEqual(quiet(self.seeded(now=AUDIT_AT + 8 * 86400).demote), [])

    def test_the_audits_verdicts_are_shown_and_do_not_demote_on_their_own(self):
        got = card()
        self.assertEqual(quiet(got.demote), [])
        self.assertEqual(got.table()[("claude", "claude-opus-5-5")]["audit damaging"], 3)

    def test_a_demotion_stays_until_the_operator_clears_it(self):
        state = tempfile.mkdtemp()
        first = self.seeded(state=state)
        quiet(first.demote)
        first.save()
        later = card(now=AUDIT_AT + 30 * 86400, state=state)
        self.assertIn("codex", later.demoted())
        self.assertTrue(later.clear("codex"))
        quiet(later.demote)
        self.assertNotIn("codex", later.demoted())
        # Clearing forgets the outcomes before it, inside the window too.
        again = self.seeded()
        again.clear("spark")
        self.assertNotIn("spark", quiet(again.demote))

    def test_the_cli_clears_a_lane(self):
        state = tempfile.mkdtemp()
        first = self.seeded(state=state)
        quiet(first.demote)
        first.save()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            scorecard.main(["clear", "codex-2", "--state", state])
        self.assertIn("cleared lane codex-2", out.getvalue())
        self.assertNotIn("codex", card(state=state).demoted())

    def test_a_demotion_on_a_picking_lane_binds_to_the_model(self):
        got = card()
        got.data["records"] = {
            "r%d" % i: {"lane": lane, "model": model, "at": NOW - 60, "review": scorecard.BAD_WORK}
            for i, (lane, model) in enumerate((("opencode-go", "opencode-go/beam-free"),
                                               ("opencode-go-2", "opencode-go/beam-free"),
                                               ("opencode-go", "opencode-go/beam-free"),
                                               ("opencode-go-3", "opencode-go/gpt-6-luna")))}
        self.assertEqual(quiet(got.demote), ["model:opencode-go/beam-free"])
        slots = scorecard.demoted_slots(got.demoted(), ["opencode-go", "opencode-go-2", "opencode-go-3"])
        self.assertEqual(slots, {})
        self.assertTrue(got.clear("model:opencode-go/beam-free"))
        self.assertEqual(got.demoted(), {})

    def test_failed_proof_audits_still_demote_a_picking_lane(self):
        got = card()
        got.data["audits"] = {"a%d" % i: {"lane": "opencode-go", "at": NOW - 60} for i in range(3)}
        self.assertEqual(quiet(got.demote), ["opencode-go"])

    def test_a_record_with_no_model_counts_against_a_picking_lane(self):
        got = card()
        got.data["records"] = {"r%d" % i: {"lane": "opencode-go", "model": "unknown", "at": NOW - 60,
                                           "review": scorecard.BAD_WORK} for i in range(3)}
        self.assertEqual(quiet(got.demote), ["opencode-go"])

    def test_a_slot_that_does_not_pick_is_still_demoted_by_lane(self):
        got = card()
        got.data["records"] = {"r%d" % i: {"lane": "codex", "model": "gpt-6-luna", "at": NOW - 60,
                                           "review": scorecard.BAD_WORK} for i in range(3)}
        self.assertEqual(quiet(got.demote), ["codex"])

    def test_the_brief_line_names_demoted_models_or_says_the_card_is_unreadable(self):
        state = tempfile.mkdtemp()
        got = card(state=state)
        self.assertEqual(scorecard.demoted_models_line(got), "none")
        got.data["demoted"]["model:opencode-go/beam-free"] = {"why": "x"}
        got.data["demoted"]["codex"] = {"why": "y"}
        self.assertEqual(scorecard.demoted_models_line(got), "opencode-go/beam-free")
        with open(os.path.join(state, scorecard.FILE), "w") as out:
            out.write("{broken")
        self.assertEqual(scorecard.demoted_models_line(card(state=state)), "unreadable")

    def test_demoted_lanes_cover_their_slots(self):
        slots = scorecard.demoted_slots({"codex": "x", "free": "y", "opencode-go": "z"},
                                        ["codex", "codex-2", "free-kilo", "opencode-go-3",
                                         "claude", "zen"])
        self.assertEqual(slots, {"codex": "x", "codex-2": "x", "free-kilo": "y",
                                 "opencode-go-3": "z"})

    def test_a_tinker_pull_request_counts_on_its_own_row(self):
        # loom#3579: the tinker lane's merges are scored apart from openrouter's.
        body = ("## Why\nx\n\n---\nLoom ticket quadseven/loom#1, lane tinker, model "
                "tinker/thinkingmachines/Inkling-2-Mini:peft:65536:free.\n")
        self.assertEqual(scorecard.footer(body),
                         ("tinker", "tinker/thinkingmachines/Inkling-2-Mini:peft:65536:free"))
        self.assertEqual(scorecard.labels.base_lane("tinker"), "tinker")
        self.assertEqual(factory.lane_kind("tinker"), "free")


def runs(lane, total, bad, at, model="gpt-6-luna"):
    """`total` lane pull requests in the window, `bad` of them bad-work."""
    return {"%s-%d" % (lane, n): {"lane": lane, "model": model, "at": at, "merged": True,
                                  "review": scorecard.BAD_WORK if n < bad else scorecard.CLEAN}
            for n in range(total)}


class DemoteRate(unittest.TestCase):
    """loom#2683: a lane is demoted on a bad-outcome rate with a minimum
    count, so a busy lane is not benched for a few findings."""

    def test_three_bad_in_ninety_runs_is_not_demoted_and_three_in_five_is(self):
        got = card()
        got.data["records"] = {**runs("busy", 90, 3, NOW - 60), **runs("sloppy", 5, 3, NOW - 60)}
        newly = quiet(got.demote)
        self.assertIn("sloppy", newly)
        self.assertNotIn("busy", newly)
        self.assertIn("3 bad outcomes in 5 runs", got.demoted()["sloppy"])

    def test_the_rate_is_set_by_the_environment(self):
        got = card(env={"LOOM_LANE_DEMOTE_RATE": "0.03"})
        got.data["records"] = runs("busy", 90, 3, NOW - 60)
        self.assertIn("busy", quiet(got.demote))

    def test_a_count_demotion_under_the_rate_lifts_on_the_next_refresh(self):
        got = card()
        got.data["records"] = runs("codex", 90, 3, NOW - 60)
        got.data["demoted"]["codex"] = {"at": NOW - 3600, "why": "3 bad outcomes",
                                        "kind": "bad-outcomes"}
        quiet(got.demote)
        self.assertNotIn("codex", got.demoted())

    def test_a_model_is_rated_on_its_own_runs(self):
        got = card()
        got.data["records"] = {**runs("opencode-go", 90, 3, NOW - 60, model="go/a"),
                               **runs("opencode-go-2", 4, 3, NOW - 60, model="go/b")}
        newly = quiet(got.demote)
        self.assertIn("model:go/b", newly)
        self.assertNotIn("model:go/a", newly)


def finding(rule, severity="medium"):
    return {"isResolved": True, "comments": {"nodes": [{
        "author": {"__typename": "Bot", "login": BOT}, "createdAt": iso(NOW),
        "body": "* %s | _general_ | `%s` | quick" % (severity, rule)}]}}


class Route:
    def __init__(self, routes, threads):
        self.routes, self.threads, self.fail = routes, threads, set()

    def __call__(self, method, url, headers, body):
        path = url.split("api.github.com")[-1]
        if path == "/graphql":
            number = json.loads(body)["variables"]["number"]
            return 200, {}, json.dumps({"data": {"repository": {"pullRequest": {
                "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                                  "nodes": self.threads.get(number, [])}}}}}).encode()
        for prefix in sorted(self.routes, key=len, reverse=True):
            if path.startswith(prefix):
                if prefix in self.fail:
                    return 422, {}, b'{"message": "no"}'
                return 200, {}, json.dumps(self.routes[prefix]).encode()
        return 404, {}, b"{}"


def lane_pr(number, lane="spark-2", model="nemotron-3.5-super-vl", merged=True, title=None,
            body=None, ago=3600):
    return {"number": number, "title": title or "Change %d" % number,
            "user": {"login": LANES_LOGIN}, "head": {"ref": "loom/%d-x" % (number + 100)},
            "merge_commit_sha": "%040d" % number, "closed_at": iso(NOW - ago),
            "merged_at": iso(NOW - ago) if merged else None,
            "body": body if body is not None else
            "Refs %s#%d\n\n---\nLoom ticket %s#%d, lane %s, model %s.\n"
            % (REPO, number + 100, REPO, number + 100, lane, model)}


class Records(unittest.TestCase):
    def setUp(self):
        self.pulls = [lane_pr(1), lane_pr(2), lane_pr(3), lane_pr(4, lane="codex", model="gpt-6-luna"),
                      # A revert of #2 merged.
                      {"number": 9, "title": 'Revert "Change 2"', "user": {"login": "someone"},
                       "head": {"ref": "revert-2"}, "merged_at": iso(NOW - 60),
                       "closed_at": iso(NOW - 60), "merge_commit_sha": "9" * 40, "body": ""}]
        self.fake = Route({"/repos/%s/pulls?state=closed" % REPO: self.pulls,
                           "/repos/%s/issues/" % REPO: []},
                          {1: [finding("dead-code")], 4: [finding("naming", "low")]})
        self.fake.routes["/repos/%s/issues/101/comments" % REPO] = [
            {"body": "<!-- loom:fix v1 -->\nfix it"}, {"body": "<!-- loom:fix v1 -->\nagain"}]

    def refresh(self, got, deploys=None, audits=None):
        quiet(got.refresh, GitHub("t", transport=self.fake), [REPO], [LANES_LOGIN], BOT,
              audits or {}, deploys or {})
        return got

    def test_outcomes_are_recorded_per_lane_and_model(self):
        got = self.refresh(card())
        table = got.table()
        spark = table[("spark", "nemotron-3.5-super-vl")]
        self.assertEqual((spark["prs"], spark["bad-work"], spark["clean"], spark["reverted"],
                          spark["merged"], spark["sent back"]), (3, 1, 2, 1, 3, 2))
        self.assertEqual(table[("codex", "gpt-6-luna")]["findings"], 1)

    def test_a_bad_work_finding_a_revert_and_a_failed_deploy_demote_a_lane(self):
        state = tempfile.mkdtemp()
        env = {"LOOM_LANE_DEMOTE_AT": "3"}
        later = NOW + 30 * 86400
        for pr in self.pulls:
            for key in ("closed_at", "merged_at"):
                if pr.get(key):
                    pr[key] = iso(later - 3600)
        got = self.refresh(card(now=later, env=env, state=state))
        self.assertNotIn("spark", got.demoted())  # one bad-work finding, one revert
        deploys = {"%s#3" % REPO: {"state": "reverted", "failure": "rollout-aborted: x"}}
        got = self.refresh(card(now=later + scorecard.REFRESH, env=env, state=state), deploys)
        self.assertIn("spark", got.demoted())
        self.assertIn("1 bad-work findings, 2 reverts, 1 failed deploys", got.demoted()["spark"])
        self.assertNotIn("codex", got.demoted())

    def test_a_repo_that_cannot_be_read_keeps_its_records_and_demotions(self):
        state = tempfile.mkdtemp()
        first = self.refresh(card(state=state))
        first.save()
        self.fake.fail.add("/repos/%s/pulls?state=closed" % REPO)
        got = self.refresh(card(now=NOW + scorecard.REFRESH, state=state))
        self.assertEqual(len(got.data["records"]), 4)
        self.assertEqual(set(got.demoted()), set(first.demoted()))

    def test_failed_proof_audits_count_against_their_lane(self):
        later = NOW + 30 * 86400
        got = self.refresh(card(now=later, env={"LOOM_LANE_DEMOTE_AT": "2"}),
                           audits={"zen": later + 3600, "zen-x": later})
        self.assertEqual(got.table()[("zen", "")]["audit failed"], 1)
        self.assertNotIn("zen", got.demoted())


def size_record(size, review="clean", sent_back=0, merged=True, reverted=False, ago=3600,
                lane="spark", model="m1"):
    rec = {"lane": lane, "model": model, "review": review, "sent_back": sent_back,
           "merged": merged, "reverted": reverted, "at": NOW - ago}
    if size is not None:
        rec["size"] = size
    return rec


class SizeScorecard(unittest.TestCase):
    """The 14-day scorecard per (lane, model, ticket size). Expected numbers
    are worked by hand from the fixture below."""

    def setUp(self):
        self.got = card()
        day = 86400
        self.got.data["records"] = {
            # spark/m1, size S: five pull requests in the window.
            "r#1": size_record("S"),
            "r#2": size_record("S", sent_back=2),
            "r#3": size_record("S", review="findings", sent_back=1),
            "r#4": size_record("S", reverted=True),
            "r#5": size_record("S", review="bad-work", sent_back=3, merged=False),
            # 15 days old: outside the 14-day window.
            "r#6": size_record("S", ago=15 * day),
            # 13 days old: inside it, though outside the 7-day demotion window.
            "r#7": size_record("M", ago=13 * day),
            "r#8": size_record("M", sent_back=1),
            # codex/m2 recorded before sizes were kept.
            "r#9": size_record(None, lane="codex", model="m2"),
        }
        # Environment failures are briefs, not records: no model is charged.
        self.got.record_brief("spark", "t1", done=False, outcome=scorecard.ENV_ERROR)
        self.got.record_brief("spark", "t2", done=False, outcome=scorecard.ENV_ERROR)
        self.rows = scorecard_size.report(
            self.got.data["records"], NOW - scorecard_size.REPORT_DAYS * 86400)

    def test_every_lane_model_and_size_in_the_window_is_listed_once(self):
        self.assertEqual(sorted(self.rows), [("codex", "m2", "unknown"), ("spark", "m1", "M"),
                                             ("spark", "m1", "S")])

    def test_counts_for_size_s(self):
        row = self.rows[("spark", "m1", "S")]
        # 5 taken; merged r1 r2 r3 r4 = 4; merged and clean r1 r2 r4 = 3;
        # clean with no send-back r1 r4 = 2; send-backs 0,2,1,0,3 -> median 1;
        # 1 of 4 merged reverted.
        self.assertEqual((row["prs"], row["merged"]), (5, 4))
        self.assertEqual((row["clean_merged"], row["first_pass"]), (3, 2))
        self.assertEqual(row["median_rounds"], 1)
        self.assertEqual(row["reverted"], 1)

    def test_counts_for_size_m_use_the_window_not_the_demotion_window(self):
        row = self.rows[("spark", "m1", "M")]
        # 2 taken, both merged and clean; one clean with no send-back;
        # send-backs 0,1 -> median 0.5.
        self.assertEqual((row["prs"], row["merged"], row["clean_merged"], row["first_pass"]),
                         (2, 2, 2, 1))
        self.assertEqual(row["median_rounds"], 0.5)
        self.assertEqual(row["reverted"], 0)

    def test_environment_failures_do_not_change_any_row(self):
        self.assertEqual(self.rows[("spark", "m1", "S")]["prs"], 5)
        self.assertEqual(sum(r["prs"] for r in self.rows.values()), 8)

    def test_markdown_shows_percentages_and_a_dash_for_an_empty_denominator(self):
        lines = scorecard_size.markdown(self.got.data["records"], NOW)
        self.assertIn("| spark | m1 | S | 5 | 4 | 60% | 40% | 1 | 25% |", lines)
        self.assertIn("| spark | m1 | M | 2 | 2 | 100% | 50% | 0.5 | 0% |", lines)
        # Nothing merged, so there is no revert rate: "-", not 0%.
        only = {"r#1": size_record("L", merged=False, review="bad-work")}
        self.assertIn("| spark | m1 | L | 1 | 0 | 0% | 0% | 0 | - |",
                      scorecard_size.markdown(only, NOW))

    def test_the_status_comment_carries_the_table_and_the_old_rows_still_parse(self):
        body = "\n".join(self.got.markdown())
        self.assertIn(scorecard_size.TABLE_HEAD, body)
        self.assertEqual(scorecard.parse_rows(body), scorecard.parse_rows(
            body.replace(scorecard_size.TABLE_HEAD, "")))

    def test_a_record_keeps_the_size_its_pull_request_states(self):
        pulls = []
        for number, text in ((1, "Size: M"), (2, "**Size:** S"), (3, "")):
            pr = lane_pr(number)
            pr["body"] = "## Why\n\nx\n\n%s\n\n%s" % (text, pr["body"])
            pulls.append(pr)
        fake = Route({"/repos/%s/pulls?state=closed" % REPO: pulls, "/repos/%s/issues/" % REPO: []}, {})
        got = card()
        quiet(got.refresh, GitHub("t", transport=fake), [REPO], [LANES_LOGIN], BOT, {}, {})
        sizes = {k: v.get("size") for k, v in got.data["records"].items()}
        self.assertEqual(sizes, {"%s#1" % REPO: "M", "%s#2" % REPO: "S", "%s#3" % REPO: ""})


LIVE_CRITERION = "Live: the nightly job's report shows the new row within 24 hours"
CODE_CRITERION = "tests/test_report.py covers the new row"


def mismatch(*criteria, rule="intent-mismatch"):
    """An Elder finding that names ticket criteria the diff cannot meet, in
    the review bot's own quoting: `#N criterion K "text"`."""
    named = "; ".join('#201 criterion %d "%s"' % (n + 1, text) for n, text in enumerate(criteria))
    return {"isResolved": True, "comments": {"nodes": [{
        "author": {"__typename": "Bot", "login": BOT}, "createdAt": iso(NOW),
        "body": "* high | _general_ | `%s` | heavy lift\n\n**What Elder sees**\n\n"
                "No hunk in this diff can satisfy %s. The PR says \"Change 101\"." % (rule, named)}]}}


class LiveOnlyCriteria(unittest.TestCase):
    """loom#3625: a ticket whose criteria only a live result can meet fails
    every lane's review on intent-mismatch. That finding is the ticket's,
    not the lane's, when every criterion it names is one the brief marks
    live (bus/criteria_gate.py kind, the brief's Proof checks)."""

    def outcome(self, threads):
        body = ("## Acceptance criteria\n\n- [ ] %s\n- [ ] %s\n" % (LIVE_CRITERION, CODE_CRITERION))
        fake = Route({"/repos/%s/pulls?state=closed" % REPO: [lane_pr(101)],
                      "/repos/%s/issues/201/comments" % REPO: [],
                      "/repos/%s/issues/201" % REPO: {"number": 201, "body": body}},
                     {101: threads})
        got = card()
        quiet(got.refresh, GitHub("t", transport=fake), [REPO], [LANES_LOGIN], BOT, {}, {})
        return got.data["records"]["%s#101" % REPO]["review"], got.bad("spark")[0]

    def test_the_brief_marks_the_same_criterion_live(self):
        from bus import tickets
        body = "## Acceptance criteria\n\n- [ ] %s\n- [ ] %s\n" % (LIVE_CRITERION, CODE_CRITERION)
        self.assertEqual(tickets.proof_checks(body),
                         [(LIVE_CRITERION, tickets.PROOF_CHECK_BY_KIND["live"]),
                          (CODE_CRITERION, tickets.PROOF_CHECK_BY_KIND["code"])])

    def test_an_intent_mismatch_on_a_live_criterion_leaves_the_bad_work_count_unchanged(self):
        self.assertEqual(self.outcome([mismatch(LIVE_CRITERION)]), (scorecard.FINDINGS, 0))

    def test_an_intent_mismatch_on_a_code_criterion_still_counts(self):
        self.assertEqual(self.outcome([mismatch(LIVE_CRITERION, CODE_CRITERION)]),
                         (scorecard.BAD_WORK, 1))

    def test_an_intent_mismatch_naming_no_criterion_still_counts(self):
        self.assertEqual(self.outcome([mismatch()]), (scorecard.BAD_WORK, 1))

    def test_another_bad_work_finding_beside_it_still_counts(self):
        self.assertEqual(self.outcome([mismatch(LIVE_CRITERION), finding("dead-code")]),
                         (scorecard.BAD_WORK, 1))

    def test_another_rule_on_a_live_criterion_still_counts(self):
        self.assertEqual(self.outcome([mismatch(LIVE_CRITERION, rule="unmet-criterion")]),
                         (scorecard.BAD_WORK, 1))

    def test_a_criterion_the_ticket_does_not_carry_still_counts(self):
        self.assertEqual(self.outcome([mismatch("Live: some other box seen in the logs")]),
                         (scorecard.BAD_WORK, 1))


class Table(unittest.TestCase):
    def test_the_status_table_round_trips_and_the_dashboard_shows_it(self):
        got = card()
        got.data["records"] = audit_records(AUDIT_AT)
        quiet(got.demote)
        body = "\n".join(["<!-- loom:lanes v1 -->", "| lane | available | heartbeat (UTC) |",
                          "|---|---|---|", "| codex | yes | now |"] + got.markdown())
        rows = scorecard.parse_rows(body)
        claude = next(r for r in rows if (r["lane"], r["model"]) == ("claude", "claude-opus-5-5"))
        self.assertEqual((claude["counts"]["audit damaging"], claude["counts"]["bad-work"]), (3, 3))
        self.assertTrue(claude["demoted"])
        self.assertEqual([r["lane"] for r in views.parse_lane_rows(body)], ["codex"])
        page = views.render_lanes({"lanes": [], "scorecard": rows})
        self.assertIn("Scorecard", page)
        self.assertIn("4 demoted", page)
        # The demoted lanes come first.
        self.assertIn('<tbody><tr class="scorecard-demoted"><th scope="row">claude', page)


class StationStep(unittest.TestCase):
    def test_the_station_scores_hourly_and_keeps_demoted_lanes_from_build_claims(self):
        from bus import station
        fake = Route({"/repos/%s/pulls?state=closed" % REPO: [], "/repos/%s/issues" % REPO: [],
                      "/search/issues": {"total_count": 0, "items": []}}, {})
        home = tempfile.mkdtemp()
        settings = station.Settings(home, [REPO], [LANES_LOGIN], ["example-owner"],
                                    factory_on=True)
        st = station.Station(GitHub("t", transport=fake), settings, now=NOW)
        seed = scorecard.Scorecard(st.state, NOW)
        seed.data["records"] = audit_records(AUDIT_AT)
        seed.save()
        quiet(st.score_lanes)
        demoted = st.demoted_lanes()
        self.assertIn("codex-2", demoted)
        self.assertNotIn("zen", demoted)
        self.assertEqual(st._factory().demoted, demoted)
        refreshed = scorecard.Scorecard(st.state, NOW).data["refreshed"]
        st.now = NOW + 60
        quiet(st.score_lanes)
        self.assertEqual(scorecard.Scorecard(st.state, NOW).data["refreshed"], refreshed)
        self.assertIn("| scorecard lane | model |", "\n".join(st._scorecard_lines()))


class ZeroDoneDemotion(unittest.TestCase):
    def test_unchanged_base_failure_is_recorded_without_demoting_the_lane(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            failed = root / "briefs" / "spark" / "failed"
            logs = root / "logs" / "spark"
            failed.mkdir(parents=True)
            logs.mkdir(parents=True)
            brief = failed / "example-app-1.md"
            brief.write_text("Model: example-model\n")
            os.utime(brief, (NOW, NOW))
            (logs / "example-app-1.log").write_text(
                "[%s] example-app-1 failed: [factory] setup failed: base check exited 1 "
                "on the unmodified repo at abc123; the agent did not run\n" % iso(NOW)
            )
            state = root / "state" / "station"
            sc = scorecard.Scorecard(str(state), NOW, {"LOOM_LANE_ZERO_DONE_BRIEFS": "1"})
            quiet(sc.refresh, None, [], [], BOT)
            sc.save()

            saved = scorecard.Scorecard(str(state), NOW)
            self.assertEqual(saved.data["briefs"]["spark/example-app-1"]["outcome"], "env_error")
            self.assertNotIn("spark", saved.demoted())
            self.assertEqual(saved.brief_counts("spark"), (0, 0, 0))

            (logs / "example-app-1.log").unlink()
            saved.scan_briefs()
            self.assertEqual(saved.data["briefs"]["spark/example-app-1"]["outcome"], "env_error")

    def test_only_model_failures_count_toward_zero_done_demotion(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            failed = root / "briefs" / "spark" / "failed"
            logs = root / "logs" / "spark"
            failed.mkdir(parents=True)
            logs.mkdir(parents=True)
            reasons = {
                "setup": "[work] setup failed: dependency install exited 1; the agent did not run",
                "sandbox": "[factory] validation environment unavailable: sandbox refusal",
                "network": "[transient] clone or branch failed",
                "quota": "[limit] out of credit",
                "work": "[work] validation failed: the check exited 1 (base check exited 0)",
            }
            for name, reason in reasons.items():
                brief = failed / (name + ".md")
                brief.touch()
                os.utime(brief, (NOW, NOW))
                (logs / (name + ".log")).write_text("[%s] %s failed: %s\n" % (iso(NOW), name, reason))
            unknown = failed / "unknown.md"
            unknown.touch()
            os.utime(unknown, (NOW, NOW))
            sc = card(env={"LOOM_LANE_ZERO_DONE_BRIEFS": "2"})
            sc.scan_briefs(home)

            self.assertEqual(sc.brief_counts("spark"), (1, 0, 1))
            self.assertNotIn("spark", quiet(sc.demote))
            self.assertEqual(sc.data["briefs"]["spark/work"]["outcome"], "model_error")
            self.assertEqual(sc.data["briefs"]["spark/sandbox"]["outcome"], "env_error")

    def test_lane_with_20_finished_briefs_and_0_done_is_demoted_and_gets_at_most_one_probe_brief_an_hour(self):
        """A test: a lane with 20 finished briefs and 0 done is demoted and gets at
        most one probe brief an hour; it fails on main."""
        from bus import station
        home = tempfile.mkdtemp()
        state = os.path.join(home, "state", "station")
        settings = station.Settings(home, [REPO], [LANES_LOGIN], ["example-owner"],
                                    factory_on=True)
        st = station.Station(GitHub("t", transport=Route({}, {})), settings, now=NOW)
        sc = scorecard.Scorecard(st.state, NOW)
        for i in range(20):
            sc.record_brief("zen", "ticket-%d" % i, done=False, limit=False, at=NOW - 3600)
        quiet(sc.demote)
        sc.save()
        self.assertIn("zen", sc.demoted())
        self.assertIn("zen", st.demoted_lanes())

        # At NOW: zen may receive one probe brief
        st.now = NOW
        self.assertEqual(st._not_demoted(["zen"]), ["zen"])
        self.assertTrue(st._can_claim("zen"))

        # Once probed, zen gets at most one probe brief an hour
        sc.note_probe("zen")
        st.now = NOW + 60
        self.assertEqual(st._not_demoted(["zen"]), [])
        self.assertFalse(st._can_claim("zen"))
        self.assertFalse(st._claim(REPO, "zen", {"number": 1}))

        # After an hour has passed, zen may receive another probe brief
        st.now = NOW + 3601
        self.assertEqual(st._not_demoted(["zen"]), ["zen"])
        self.assertTrue(st._can_claim("zen"))

    def test_limit_park_does_not_count_toward_the_rule_and_one_done_brief_clears_the_demotion(self):
        """A test: a limit park does not count toward the rule, and one done brief
        clears the demotion."""
        state = tempfile.mkdtemp()
        sc = scorecard.Scorecard(state, NOW)
        # 19 work failures and 5 limit parks
        for i in range(19):
            sc.record_brief("zen", "failed-%d" % i, done=False, limit=False, at=NOW - 3600)
        for i in range(5):
            sc.record_brief("zen", "limit-%d" % i, done=False, limit=True, at=NOW - 3600)
        sc.save()
        quiet(sc.demote)
        # Limit park does not count toward the 20 finished briefs rule:
        self.assertNotIn("zen", sc.demoted())

        # The 20th non-limit failure triggers demotion:
        sc.record_brief("zen", "failed-19", done=False, limit=False, at=NOW - 3600)
        quiet(sc.demote)
        self.assertIn("zen", sc.demoted())

        # One done brief clears the demotion:
        sc.record_brief("zen", "done-1", done=True, limit=False, at=NOW)
        quiet(sc.demote)
        self.assertNotIn("zen", sc.demoted())

    def test_scan_briefs_from_disk_identifies_done_and_limit_parks(self):
        home = tempfile.mkdtemp()
        state = os.path.join(home, "state", "station")
        os.makedirs(os.path.join(home, "briefs", "zen", "done"), exist_ok=True)
        os.makedirs(os.path.join(home, "briefs", "zen", "failed"), exist_ok=True)
        os.makedirs(os.path.join(home, "logs", "zen"), exist_ok=True)
        with open(os.path.join(home, "briefs", "zen", "done", "t1.md"), "w") as fh:
            fh.write("done\n")
        with open(os.path.join(home, "briefs", "zen", "failed", "t2.md"), "w") as fh:
            fh.write("limit\n")
        with open(os.path.join(home, "logs", "zen", "t2.log"), "w") as fh:
            fh.write("[%s] t2 failed: [limit] out of credit\n" % iso(NOW))
        with open(os.path.join(home, "briefs", "zen", "failed", "t3.md"), "w") as fh:
            fh.write("work\n")
        with open(os.path.join(home, "logs", "zen", "t3.log"), "w") as fh:
            fh.write("[%s] t3 failed: [limit] out of credit\n" % iso(NOW - 3600))
            fh.write("[%s] t3 failed: [work] validation failed: syntax error\n" % iso(NOW))
        sc = scorecard.Scorecard(state, NOW)
        sc.scan_briefs(home)
        total, done, limit = sc.brief_counts("zen")
        self.assertEqual((total, done, limit), (2, 1, 1))


class BriefModelIdentity(unittest.TestCase):
    def test_scan_records_the_brief_header_model_and_nothing_from_the_body(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            done = root / "briefs" / "spark" / "done"
            failed = root / "briefs" / "spark" / "failed"
            logs = root / "logs" / "spark"
            for path in (done, failed, logs):
                path.mkdir(parents=True)
            briefs = {
                failed / "t7.md": ("# Brief: t7\n\nLane: spark\nModel: some-model\n\n"
                                   "# T7: A ticket\n\nModel: decoy-model\n"),
                done / "t8.md": ("# Brief: t8\n\nLane: spark\nModel: done-model\n\n"
                                 "# T8: Another ticket\n"),
                failed / "t9.md": ("# Brief: t9\n\nLane: spark\n\n"
                                   "# T9: An unpinned ticket\n\nModel: decoy-model\n"),
                failed / "t10.md": ("# Brief: t10\n\nLane: spark\nModel: ignored-model\n\n"
                                    "# T10: A ticket whose lane picks its own model\n"),
            }
            for path, text in briefs.items():
                path.write_text(text)
                os.utime(path, (NOW, NOW))
            for name in ("t7", "t9"):
                (logs / (name + ".log")).write_text(
                    "[%s] %s failed: [work] validation failed: syntax error\n"
                    % (iso(NOW), name))
            (logs / "t10.log").write_text(
                "[%s] t10 ignores the brief's Model: ignored-model: "
                "lane spark picks free models first\n"
                "[%s] t10 failed: [work] validation failed: syntax error\n"
                % (iso(NOW), iso(NOW)))
            sc = card()
            sc.scan_briefs(home)

            self.assertEqual(sc.data["briefs"]["spark/t7"]["outcome"], "model_error")
            self.assertEqual(sc.data["briefs"]["spark/t7"]["model"], "some-model")
            self.assertEqual(sc.data["briefs"]["spark/t8"]["model"], "done-model")
            self.assertEqual(sc.data["briefs"]["spark/t9"]["model"], "")
            self.assertEqual(sc.data["briefs"]["spark/t10"]["model"], "")

            (logs / "t7.log").unlink()
            quiet(sc.scan_briefs, home)
            self.assertEqual(sc.data["briefs"]["spark/t7"]["outcome"], "model_error")
            self.assertEqual(sc.data["briefs"]["spark/t7"]["model"], "some-model")


class FailClosed(unittest.TestCase):
    def test_a_scorecard_file_that_cannot_be_read_demotes_every_lane(self):
        from bus import station
        home = tempfile.mkdtemp()
        settings = station.Settings(home, [REPO], [LANES_LOGIN], ["example-owner"],
                                    factory_on=True)
        st = station.Station(GitHub("t", transport=Route({}, {})), settings, now=NOW)
        os.makedirs(st.state, exist_ok=True)
        with open(os.path.join(st.state, scorecard.FILE), "w") as fh:
            fh.write('{"demoted": {"codex"')
        demoted = quiet(st.demoted_lanes)
        self.assertIn("zen", demoted)
        self.assertIn("cannot be read", demoted["codex-2"])
        with self.assertRaises(ValueError):
            scorecard.Scorecard(st.state, NOW).save()

    def test_a_review_that_cannot_be_read_records_nothing_yet(self):
        fake = Route({"/repos/%s/pulls?state=closed" % REPO: [lane_pr(1)]}, {})
        got = card()

        def broken(*args, **kw):
            raise ValueError("could not read every review thread")
        with mock.patch("bus.merge_tier.review_threads", broken):
            quiet(got.refresh, GitHub("t", transport=fake), [REPO], [LANES_LOGIN], BOT, {}, {})
        self.assertEqual(got.data["records"], {})


class FactoryStepAside(FactoryBase):
    def test_a_ticket_on_a_demoted_lane_steps_aside_and_says_why(self):
        self.gh.ticket(7, "briefed", lane="spark-2", body="Difficulty: medium\n\n## Why\nx\n")
        self.gh.events[7] = [{"event": "labeled", "label": {"name": "loom:briefed"},
                              "created_at": factory_iso(60)}]
        why = "3 bad outcomes in 7 days (1 reverts, 2 failed deploys)"
        with mock.patch("bus.factory._say"):
            self.go(demoted={"spark-2": why},
                    available=[x for x in factory.LANE_ORDER if x != "spark-2"])
        self.assertNotEqual(self.lane(7), "spark-2")
        self.assertIn("lane spark-2 is demoted (%s; the operator clears it)" % why,
                      self.gh.comments[7][-1]["body"])

    def queued(self, number, body="Difficulty: medium\n\n## Why\nx\n"
               "\n## Acceptance criteria\n\n- [ ] tests/test_x.py passes\n"):
        self.gh.ticket(number, "queued", body=body)
        self.gh.issues[number]["labels"] = [{"name": "loom:ticket"}, {"name": "loom:queued"}]
        self.gh.issues[number]["created_at"] = factory_iso(0)

    def notes(self, number):
        return "\n".join(str(c.get("body") or "") for c in self.gh.comments[number])

    def test_a_demoted_lane_with_a_fresh_heartbeat_is_never_given_a_queued_ticket(self):
        # loom#2430: _up read only limited and available, so a demoted lane
        # with a fresh heartbeat took a queued ticket, and the same pass's
        # step-aside moved it straight back ("The station gave this queued
        # ticket lane X" then "Not a failure (lane X is demoted ...)").
        self.queued(7)
        first = factory.LANE_ORDER[0]
        why = "3 bad outcomes in 7 days (1 reverts, 2 failed deploys)"
        worker = factory.Factory(self.gh, [FACTORY_REPO], FACTORY_NOW, trusted=["alice-example"],
                                 available=list(factory.LANE_ORDER),
                                 demoted={first: why})
        with mock.patch("bus.factory._say"):
            worker.assign_queued()
            worker.run()
        self.assertEqual(factory._state(self.gh.issues[7]), "briefed")
        self.assertNotEqual(self.lane(7), first)
        self.assertIn("The station gave this queued ticket lane %s" % self.lane(7), self.notes(7))
        self.assertNotIn("is demoted", self.notes(7))

    def test_a_queued_ticket_whose_only_up_lane_is_demoted_waits(self):
        self.queued(7)
        first = factory.LANE_ORDER[0]
        worker = factory.Factory(self.gh, [FACTORY_REPO], FACTORY_NOW, trusted=["alice-example"],
                                 available=[first], demoted={first: "bad work"})
        with mock.patch("bus.factory._say"):
            worker.assign_queued()
        self.assertEqual(factory._state(self.gh.issues[7]), "queued")
        self.assertNotIn("lane:" + first, [x["name"] for x in self.gh.issues[7]["labels"]])

    def test_a_step_aside_never_moves_a_ticket_onto_a_demoted_lane(self):
        # The lane move off a limited lane skipped only limited and
        # unavailable lanes: it picked the demoted one, which bounced it on.
        self.gh.ticket(7, "briefed", lane="codex", body="Difficulty: medium\n\n## Why\nx\n")
        self.gh.events[7] = [{"event": "labeled", "label": {"name": "loom:briefed"},
                              "created_at": factory_iso(60)}]
        first = factory.LANE_ORDER[0]
        with mock.patch("bus.factory._say"):
            self.go(limited=["codex"], demoted={first: "bad work"},
                    available=list(factory.LANE_ORDER))
        self.assertNotIn(self.lane(7), (first, "codex"))
        self.assertNotIn("is demoted", self.notes(7))


if __name__ == "__main__":
    unittest.main()
