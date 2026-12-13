"""bus/criteria_gate.py: a ticket closes only when every criterion has evidence.

The fixtures are acceptance criteria of tickets an audit of 2026-10-22 found
closed as completed with their live criteria never checked, with names made
generic: a release roller "enabled" while it stayed paused, a cost run-rate
"recorded" by a runbook that says the run never happened, a model verdict
from a simulated run, an RBAC check against a service account that does not
exist, a gateway hint nobody tried on a long thread, a connector whose round
trip was never run, a service that must survive a reboot.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bus import brain, criteria_gate, factory, station, status  # noqa: E402
from bus.github import GitHub, GitHubError  # noqa: E402
import test_bus_factory as tbs_factory  # noqa: E402
import test_bus_station as tbs  # noqa: E402
from shadow_env import setUpModule, tearDownModule  # noqa: E402,F401

REPO = tbs.REPO

# Criteria of the audit's wrongly closed tickets: each needed a live system.
AUDIT_LIVE = (
    "A queued release rolls within the window only when the stated 60-minute "
    "interval gates pass.",
    "The first automatic roll's gate readings at merge time, running image digest, and "
    "verification evidence are recorded in the ticket.",
    "Calculate the seven-day run-rate and record the measurement period, result, and whether "
    "it is below $3/month in the issue.",
    "Retrieve daily `EstimatedCharges` datapoints for a seven-day window using a read-only "
    "method.",
    "The same judge dataset is scored on the incumbent and a second servable model through a "
    "non-vendor path.",
    "Verify the tenant's service account is denied get, list, and create access in the runner "
    "namespaces.",
    "Verify an over-budget pod is rejected with a quota error.",
    "Verify a long chat thread that previously truncated completes using the per-request hint.",
    "The pod obtains the required credentials, sends logs and metrics, and has working probes.",
    "The connector uses the gateway for inference and completes a verified request round trip.",
    "The autoconnect service starts the VPN with the required flags and succeeds across reboot.",
    "Live: the daily line shows it",
)
AUDIT_CODE = (
    "Requests without the hint retain the existing behavior.",
    "A test covers the history transition and fails on main.",
    "Provide a CI-runnable guard for these isolation checks.",
    "Any difference between the runs other than the model is explicitly documented.",
)
AUDIT_OPERATOR = (
    "Verified on a handset that an appliance call stops ringing.",
    "The operator signs off on the decision record before it is marked Accepted.",
)


def body(*criteria, ticked=False):
    box = "- [x] " if ticked else "- [ ] "
    return ("Difficulty: medium\n\n## Why\nx\n\n## Acceptance criteria\n"
            + "".join(box + c + "\n" for c in criteria))


class Kinds(unittest.TestCase):
    def test_each_audit_criterion_gets_its_kind(self):
        for kind, texts in ((criteria_gate.LIVE, AUDIT_LIVE), (criteria_gate.CODE, AUDIT_CODE),
                            (criteria_gate.OPERATOR, AUDIT_OPERATOR)):
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(criteria_gate.kind(text), kind)

    def test_a_tick_is_nobodys_evidence(self):
        ticked = body(AUDIT_LIVE[0], AUDIT_CODE[0], AUDIT_OPERATOR[0], ticked=True)
        self.assertEqual([k for k, _ in criteria_gate.unverified(ticked, [])],
                         [criteria_gate.LIVE, criteria_gate.OPERATOR])
        # A passing station check clears a live criterion, never an operator one.
        passed = [criteria_gate.key(AUDIT_LIVE[0]), criteria_gate.key(AUDIT_OPERATOR[0])]
        self.assertEqual([k for k, _ in criteria_gate.unverified(ticked, passed)],
                         [criteria_gate.OPERATOR])

    def test_the_lanes_ticks_of_live_criteria_are_found(self):
        ticket = body(AUDIT_LIVE[6], AUDIT_CODE[1])
        pull = body(AUDIT_LIVE[6], AUDIT_CODE[1], ticked=True)
        self.assertEqual(criteria_gate.lane_ticks(ticket, pull), [AUDIT_LIVE[6]])


class Checks(unittest.TestCase):
    def test_runnable_checks_and_what_they_expect(self):
        for text, want in (
                ("Live: `https://status.example.com/healthz` serves `ok`",
                 ("url", "https://status.example.com/healthz", ("ok",))),
                ("Live: https://status.example.com/v1 answers \"ready\".",
                 ("url", "https://status.example.com/v1", ("ready",))),
                ("`gh api repos/example-owner/example-repo/actions/variables/ROLLER` shows "
                 "`\"false\"`", ("gh", "/repos/example-owner/example-repo/actions/variables/ROLLER",
                                 ('"false"',))),
                ("`kubectl get cronjob roller -n dev -o jsonpath={.spec.suspend}` prints `false`",
                 ("kubectl", "kubectl get cronjob roller -n dev -o jsonpath={.spec.suspend}",
                  ("false",)))):
            with self.subTest(text=text):
                self.assertEqual(tuple(criteria_gate.check_of(text)), want)

    def test_a_write_a_secret_or_a_shell_is_never_run(self):
        for text in ("`gh api -X DELETE repos/o/r/hooks/1` succeeds",
                     "`gh api repos/o/r/hooks -f url=x` succeeds",
                     "`kubectl get secret app -o yaml` shows the key",
                     "`kubectl exec deploy/app -- sh` works",
                     "`kubectl delete pod app` restarts it",
                     "`kubectl get pods --kubeconfig /tmp/x` lists it",
                     "`kubectl get pods -s https://192.0.2.1:1 --insecure-skip-tls-verify` prints `ok`",
                     "`kubectl get pods -shttps://192.0.2.1:1` prints `ok`",
                     "`kubectl get pods --server=https://192.0.2.1:1` prints `ok`",
                     "`kubectl get --raw /api/v1/se%63rets` prints `ok`",
                     "`kubectl get \"sec\"\"ret\" demo-app -o json` prints `ok`",
                     "`kubectl get pods --\"kubeconfig\" /tmp/x` prints `ok`",
                     "`kubectl get pods --context other` prints `ok`",
                     "`kubectl get pods --cluster other` prints `ok`",
                     "`kubectl get pods --user other` prints `ok`",
                     "`kubectl get pods --as admin --as-group wheel --as-uid 0` prints `ok`",
                     "`kubectl get pods --token tok` prints `ok`",
                     "`kubectl get pods --username u --password p` prints `ok`",
                     "`kubectl get pods --client-key k --client-certificate c` prints `ok`",
                     "`kubectl get pods --certificate-authority ca --tls-server-name s` prints `ok`",
                     "`kubectl get -f /tmp/pod.yaml` prints `ok`",
                     "`kubectl get --filename=/tmp/pod.yaml` prints `ok`",
                     "`kubectl get pods -o go-template-file=/etc/passwd` prints `ok`",
                     "`kubectl get pods -ogo-template-file=/etc/passwd` prints `ok`",
                     "`kubectl get pods --output=custom-columns-file=/etc/passwd` prints `ok`",
                     "`kubectl get pods,secrets -n dev` prints `ok`",
                     "`kubectl rollout status secret/app -n dev` prints `ok`",
                     "`curl http://192.0.2.1/` answers",
                     "the roller is enabled"):
            with self.subTest(text=text):
                self.assertIsNone(criteria_gate.check_of(text))

    def test_allowed_kubectl_reads_are_accepted(self):
        for cmd in (
                "kubectl get pods -n dev -o wide",
                "kubectl get pods -ndev --selector app=web -o name",
                "kubectl get deploy web --namespace=dev -l app=web --field-selector=status.phase=Running -o json",
                "kubectl get cronjob roller -n dev -o jsonpath={.spec.suspend}",
                "kubectl get pods,deployments -n dev --timeout=30s -o yaml",
                "kubectl rollout status deploy/app -n dev --timeout=60s",
                "kubectl rollout status deployment app -n dev",
        ):
            with self.subTest(cmd=cmd):
                check = criteria_gate.check_of("Verify `%s` prints `ok`" % cmd)
                self.assertEqual(check, criteria_gate.Check("kubectl", cmd, ("ok",)))

    def test_run_revalidates_hand_built_kubectl_checks(self):
        def refuse(*args, **kwargs):
            self.fail("disallowed kubectl command ran: %r" % (args,))

        for cmd in (
                "kubectl get pods -s https://192.0.2.1:1 --insecure-skip-tls-verify",
                "kubectl get --raw /api/v1/se%63rets",
                'kubectl get "sec""ret" demo-app -o json',
                'kubectl get pods --"kubeconfig" /tmp/x',
                "kubectl get pods,secrets -n dev",
                "kubectl get pods -o go-template-file=/etc/passwd",
        ):
            with self.subTest(cmd=cmd):
                check = criteria_gate.Check("kubectl", cmd, ("ok",))
                self.assertEqual(
                    criteria_gate.run(check, None, runner=refuse),
                    (False, "the check could not run (ValueError)"))

    def test_a_check_passes_only_with_every_expected_string(self):
        check = criteria_gate.check_of("Live: `https://status.example.com/` serves `ok` and `v2`")
        self.assertEqual(criteria_gate.run(check, None, fetch=lambda u, t: (200, "ok v2", "")),
                         (True, "HTTP 200, found `ok`, `v2`"))
        self.assertEqual(criteria_gate.run(check, None, fetch=lambda u, t: (200, "ok", "")),
                         (False, "HTTP 200, missing `v2`"))

        def broken(url, timeout):
            raise OSError("no route to 192.0.2.7")
        self.assertEqual(criteria_gate.run(check, None, fetch=broken),
                         (False, "the check could not run (OSError)"))

        # Security review: a redirect is not followed, so a 3xx (a login or
        # error page behind it) never passes unless the criterion names it.
        for status in (301, 302):
            with self.subTest(status=status):
                self.assertEqual(
                    criteria_gate.run(check, None, fetch=lambda u, t, code=status: (
                        code, "ok v2", "https://login.example.com/")),
                    (False, "HTTP %d (redirect not followed)" % status))
        named = criteria_gate.check_of("Live: `https://old.example.com/` answers `301` to "
                                       "`https://new.example.com/`")
        self.assertEqual(criteria_gate.run(named, None, fetch=lambda u, t: (
            301, "", "https://new.example.com/")),
            (True, "HTTP 301, found `301`, `https://new.example.com/`"))
        self.assertFalse(criteria_gate.run(named, None, fetch=lambda u, t: (
            302, "", "https://new.example.com/"))[0])

        def garbled(url, timeout):
            raise http.client.BadStatusLine("x")
        self.assertEqual(criteria_gate.run(check, None, fetch=garbled),
                         (False, "the check could not run (BadStatusLine)"))
        gh = SimpleNamespace(rest=lambda m, p: SimpleNamespace(data={"value": "false"}))
        gh_check = criteria_gate.check_of("`gh api repos/o/r/actions/variables/X` shows `false`")
        self.assertEqual(criteria_gate.run(gh_check, gh), (True, "GitHub answered, found `false`"))
        kube = criteria_gate.check_of("`kubectl rollout status deploy/app -n dev` says "
                                      "`successfully rolled out`")
        ran = []

        def runner(argv, **kw):
            ran.append(argv)
            return SimpleNamespace(returncode=1, stdout="Waiting for rollout")
        self.assertEqual(criteria_gate.run(kube, None, runner=runner),
                         (False, "exit 1, missing `successfully rolled out`"))
        self.assertEqual(ran, [["kubectl", "rollout", "status", "deploy/app", "-n", "dev"]])


class FactoryTicks(unittest.TestCase):
    def test_a_lane_is_not_asked_to_tick_a_live_or_operator_criterion(self):
        ticket = body(AUDIT_LIVE[6], AUDIT_OPERATOR[1], AUDIT_CODE[1])
        self.assertEqual(factory.missing_criteria(ticket, body(AUDIT_CODE[1])), [AUDIT_CODE[1]])


class FactoryLaneTicks(tbs_factory.Base):
    def test_a_lane_that_ticks_a_live_criterion_is_sent_back(self):
        # 2026-10-22 audit: lane bodies ticked live boxes nothing had checked.
        ticket = body(AUDIT_LIVE[6], AUDIT_CODE[1])
        self.gh.ticket(5, "pr", body=ticket)
        self.gh.pull(50, 5, body=body(AUDIT_LIVE[6], AUDIT_CODE[1], ticked=True),
                     files=("bus/a.py", "tests/test_a.py"))
        f = self.go()
        self.assertEqual(self.merged, [])
        self.assertIn(factory.TICKED_HEADING + "\n\n- " + AUDIT_LIVE[6], f.notes)
        self.assertIn("Untick each one", f.notes)
        self.setUp()
        self.gh.ticket(5, "pr", body=ticket)
        self.gh.pull(50, 5, body=body(AUDIT_CODE[1], ticked=True) + "- [ ] " + AUDIT_LIVE[6] + "\n",
                     files=("bus/a.py", "tests/test_a.py"))
        self.go()
        self.assertEqual(len(self.merged), 1)


class Fetch(unittest.TestCase):
    def test_only_https_is_fetched(self):
        for url in ("file:///etc/passwd", "http://192.0.2.1/", "ftp://example.com/x"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    criteria_gate._fetch(url, 1)


class DoneClose(tbs.Base):
    """The station's done close keeps a ticket with unverified criteria open."""

    def close(self, *bodies, fetch=None):
        self.fake.private = False
        for n, text in enumerate(bodies, 1):
            self.fake.add(n, lane="codex", body=text, state="shipped")
        st = station.Station(GitHub("token", transport=self.fake), self.settings)
        with mock.patch.object(criteria_gate, "_fetch", fetch or (lambda u, t: (200, "ok", ""))):
            st.close_done_tickets()
        return st

    def asks(self, number):
        return [c["body"] for c in self.fake.comments[number] if "Kind: decision" in c["body"]]

    def notes(self, number):
        return "\n".join(c["body"] for c in self.fake.comments[number]
                         if status.is_status(c["body"]))

    def test_live_criteria_without_a_check_stay_shipped_with_one_note(self):
        # Each closed as completed by the done close with live criteria unmet.
        roller = body(AUDIT_CODE[1], AUDIT_LIVE[0], AUDIT_LIVE[1])
        cost = body(AUDIT_LIVE[3], AUDIT_LIVE[2])
        rbac = body(AUDIT_LIVE[5], AUDIT_LIVE[6], AUDIT_CODE[2])
        self.close(roller, cost, rbac)
        for n in (1, 2, 3):
            self.assertEqual(self.fake.issues[n]["state"], "open")
            self.assertIn("loom:shipped", self.fake.names(n))
            self.assertNotIn("needs:human", self.fake.names(n))
            self.assertEqual(self.asks(n), [])
        note = self.notes(1)
        self.assertIn("Missing evidence:", note)
        self.assertIn("no check Loom can run", note)
        st = station.Station(GitHub("token", transport=self.fake), self.settings)
        st.close_done_tickets()
        self.assertEqual(self.notes(1), note)

    def test_a_passing_check_closes_and_a_failing_check_records_the_finding(self):
        # Not a Live line: a Live line with strings waits for a verify run.
        live = "Verify `https://status.example.com/healthz` serves `ok` after the deploy."
        self.close(body(AUDIT_CODE[1], live))
        self.assertEqual(self.fake.issues[1]["state"], "closed")
        state = json.load(open(os.path.join(self.home, "state", "station",
                                            station.LIVE_CHECKS_FILE)))
        self.assertEqual(state["%s#1" % REPO][criteria_gate.key(live)]["result"], "pass")
        self.setUp()
        self.close(body(AUDIT_CODE[1], live), fetch=lambda u, t: (503, "down", ""))
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assertIn("loom:shipped", self.fake.names(1))
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertEqual(self.asks(1), [])
        self.assertIn("HTTP 503, missing `ok`", self.notes(1))

    def test_an_operator_criterion_never_closes_on_its_own(self):
        st = self.close(body(AUDIT_LIVE[0], AUDIT_OPERATOR[0]),
                        body(AUDIT_OPERATOR[0], ticked=True))
        st.close_done_tickets()
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assertEqual(len(self.asks(1)), 1)
        self.assertIn("an operator action", self.asks(1)[0])
        self.assertNotIn(AUDIT_LIVE[0], self.asks(1)[0])
        self.assertEqual(self.fake.issues[2]["state"], "open")
        self.assertNotIn("needs:human", self.fake.names(2))
        self.assertEqual(self.asks(2), [])

    def test_asks_are_capped_an_hour(self):
        self.close(*[body(AUDIT_OPERATOR[0])] * (station.LIVE_ASKS_PER_HOUR + 2))
        asked = [n for n in range(1, station.LIVE_ASKS_PER_HOUR + 3) if self.asks(n)]
        self.assertEqual(len(asked), station.LIVE_ASKS_PER_HOUR)

    def test_the_operator_box_is_asked_while_a_live_box_waits_for_verification(self):
        self.close(body("Live: prints `daily status ready`", AUDIT_OPERATOR[0]))
        self.assertEqual(len(self.asks(1)), 1)
        self.assertIn(AUDIT_OPERATOR[0], self.asks(1)[0])
        self.assertNotIn("daily status ready", self.asks(1)[0])


class LiveWaitAsk(tbs.Base):
    """loom#2805: the done close does not send a live wait back to a person,
    nor re-add a person label a brain removed while the criteria stand."""

    close = DoneClose.close
    asks = DoneClose.asks

    def label(self, number, *names):
        self.fake.issues[number]["labels"] += [{"name": n} for n in names]

    def unlabel(self, number, name):
        self.fake.issues[number]["labels"] = [
            x for x in self.fake.issues[number]["labels"] if x["name"] != name]

    def again(self):
        st = station.Station(GitHub("token", transport=self.fake), self.settings)
        with mock.patch.object(criteria_gate, "_fetch", lambda u, t: (200, "ok", "")):
            st.close_done_tickets()

    def test_a_ticket_awaiting_a_live_check_gets_no_person_label(self):
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_CODE[1], AUDIT_LIVE[0]), state="shipped")
        self.label(1, "awaiting-live-check")
        self.again()
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertEqual(self.asks(1), [])

    def test_a_wait_label_or_a_waiting_line_holds_the_ask_too(self):
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_LIVE[0]), state="shipped")
        self.label(1, "wait:live-event")
        self.fake.add(2, lane="codex", body=body(AUDIT_LIVE[0]) + "\nwaiting: the next roll",
                      state="shipped")
        self.again()
        for n in (1, 2):
            self.assertNotIn("needs:human", self.fake.names(n))
            self.assertEqual(self.asks(n), [])

    def test_an_operator_box_is_still_asked_on_a_ticket_awaiting_a_live_check(self):
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_LIVE[0], AUDIT_OPERATOR[0]),
                      state="shipped")
        self.label(1, "awaiting-live-check")
        self.again()
        self.assertIn("needs:human", self.fake.names(1))
        self.assertNotIn("needs-brain", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 1)

    def test_an_explicit_wait_holds_the_operator_ask(self):
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_OPERATOR[0]), state="shipped")
        self.label(1, "wait:blocked")
        self.again()
        self.assertEqual(self.asks(1), [])

    def test_a_removed_label_is_not_re_added_until_the_criteria_change(self):
        text = body(AUDIT_CODE[1], AUDIT_OPERATOR[0])
        self.close(text)
        self.assertIn("needs:human", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 1)
        # A brain records a decision and takes the label off; the body is unchanged.
        self.unlabel(1, "needs:human")
        self.again()
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 1)
        # The criteria change: the gate may ask again.
        self.fake.issues[1]["body"] = body(AUDIT_CODE[1], AUDIT_OPERATOR[0], AUDIT_OPERATOR[1])
        self.again()
        self.assertIn("needs:human", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 2)

    def test_a_failed_comment_read_defers_the_ask_to_the_next_pass(self):
        # A transient read failure must not re-add a label a brain removed
        # (the bug), so it holds without asking, says so, and the next pass asks.
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_OPERATOR[0]), state="shipped")
        real = GitHub.paginate

        def flaky(gh, path, *a, **k):
            if path.endswith("/issues/1/comments"):
                raise GitHubError("HTTP 502 reading comments")
            return real(gh, path, *a, **k)

        with mock.patch.object(GitHub, "paginate", flaky), \
                mock.patch.object(station, "_say") as said:
            self.again()
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertTrue(any("could not read the comments" in str(c) for c in said.call_args_list))
        self.again()
        self.assertIn("needs:human", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 1)

    def test_an_ask_made_before_the_station_kept_state_is_not_repeated(self):
        self.fake.private = False
        self.fake.add(1, lane="codex", body=body(AUDIT_OPERATOR[0]), state="shipped")
        self.fake.comments[1].append({
            "body": "<!-- loom:human v1 -->\n%s: x\nKind: decision" % criteria_gate.OPERATOR_ASK_OPENING,
            "user": {"login": self.fake.bot}})
        self.again()
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertEqual(len(self.asks(1)), 1)  # the earlier ask alone


class RewrittenSourceAsk(tbs.Base):
    asks = DoneClose.asks

    def setUp(self):
        super().setUp()
        self.fake.private = False
        self.fake.add(1, body=body(AUDIT_OPERATOR[0]), state="shipped", author=self.fake.bot)
        self.fake.issues[1]["labels"].append({"name": "loom:rewritten"})
        self.fake.add(2, body=body(AUDIT_OPERATOR[0]) + "\nRewritten from issue 1.\n",
                      state="queued", author=self.fake.bot)
        self.fake.comments[1].append({
            "body": brain.TRIAGE_MARKER + "\nRewritten as ticket #2, which refs this issue.",
            "user": {"login": self.fake.bot}})
        self.gh = GitHub("token", transport=self.fake)

    def test_the_criteria_gate_does_not_ask_on_the_source_of_an_open_ticket(self):
        station.Station(self.gh, self.settings).close_done_tickets()
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assertNotIn("needs:human", self.fake.names(1))
        self.assertEqual(self.asks(1), [])

    def test_the_station_leaves_a_briefed_source_unclaimed(self):
        issue = self.fake.issues[1]
        issue["body"] = tbs.BODY_WITH_CRITERIA
        issue["labels"] = [{"name": n} for n in ("loom:ticket", "loom:briefed", "lane:codex",
                                                "loom:rewritten")]
        station.Station(self.gh, self.settings).claim_new()
        self.assertEqual(self.listing(), [])
        self.assertIn("loom:briefed", self.fake.names(1))
        self.assertEqual(len(self.fake.comments[1]), 1)

    def test_the_verify_sweep_leaves_a_shipped_source_unclaimed(self):
        self.fake.issues[1]["body"] = tbs.SHIPPED_BODY
        self.fake.events[1] = tbs.shipped_at(30)
        self.fake.pulls = [tbs.verify_merge(1)]
        self.fake.issues[2]["labels"] = [{"name": "loom:ticket"}, {"name": "loom:merged"}]
        station.Station(self.gh, self.settings).claim_new()
        self.assertEqual(self.listing(), [])
        self.assertEqual(len(self.fake.comments[1]), 1)

    def test_the_station_leaves_a_queued_source_unassigned(self):
        issue = self.fake.issues[1]
        issue["body"] = tbs.BODY_WITH_CRITERIA
        issue["labels"] = [{"name": n} for n in ("loom:ticket", "loom:queued", "loom:rewritten")]
        self.settings.factory_on = True
        station.Station(self.gh, self.settings).assign_queued()
        self.assertEqual(self.fake.names(1), ["loom:ticket", "loom:queued", "loom:rewritten"])
        self.assertEqual(len(self.fake.comments[1]), 1)

    def seed_gate_ask(self):
        self.fake.issues[1]["labels"] = [{"name": "loom:rewritten"}, {"name": "loom:human"}]
        self.fake.comments[1].append({
            "body": "%s\n%s\nKind: decision" % (brain.HUMAN_MARKER, criteria_gate.ASK_OPENING),
            "user": {"login": self.fake.bot}})
        return list(self.fake.comments[1])

    def assert_withdrawal_note(self, seeded_comments):
        self.assertEqual(self.fake.comments[1], seeded_comments + [{
            "body": ("Verification ask withdrawn. Ticket #2 is open and carries the work "
                     "from this source issue."),
            "user": {"login": self.fake.bot}}])

    def test_the_station_withdraws_an_existing_gate_ask_on_the_first_pass(self):
        seeded_comments = self.seed_gate_ask()
        station.Station(self.gh, self.settings).settle_orphan_sources()
        self.assertEqual(self.fake.names(1), ["loom:rewritten"])
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assert_withdrawal_note(seeded_comments)

    def test_the_station_withdraws_a_gate_operator_ask_on_a_rewritten_source(self):
        original_labels = self.fake.names(1)
        brain.human(self.gh, REPO, 1, criteria_gate.ask([AUDIT_OPERATOR[0]]))
        self.assertIn("needs:human", self.fake.names(1))
        seeded_comments = list(self.fake.comments[1])
        station.Station(self.gh, self.settings).settle_orphan_sources()
        self.assertEqual(self.fake.names(1), original_labels)
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assert_withdrawal_note(seeded_comments)

    def test_the_station_withdraws_an_existing_gate_ask_once(self):
        seeded_comments = self.seed_gate_ask()
        st = station.Station(self.gh, self.settings)
        rest = self.gh.rest

        def fail_delete(method, *args, **kwargs):
            if method == "DELETE":
                raise GitHubError("label removal refused", 502)
            return rest(method, *args, **kwargs)

        with mock.patch.object(self.gh, "rest", side_effect=fail_delete):
            st.settle_orphan_sources()
        self.assertIn("loom:human", self.fake.names(1))
        self.assert_withdrawal_note(seeded_comments)
        st.now += station.SETTLE_EVERY
        st.settle_orphan_sources()
        self.assertEqual(self.fake.names(1), ["loom:rewritten"])
        self.assertEqual(self.fake.issues[1]["state"], "open")
        self.assert_withdrawal_note(seeded_comments)
        st.now += station.SETTLE_EVERY
        st.settle_orphan_sources()
        self.assert_withdrawal_note(seeded_comments)


class LaneProof(tbs.Base):
    """A verify lane's proof may not pass a live criterion the station never checked."""

    good = tbs.VerifyResultTest.good

    def setUp(self):
        super().setUp()
        self.fake.add(5, lane="codex", body=tbs.SHIPPED_BODY, state="shipped",
                      events=tbs.shipped_at(30))

    def test_a_lane_proof_passing_an_unchecked_live_criterion_is_refused(self):
        rbac = AUDIT_LIVE[5]
        self.fake.issues[5]["body"] = body("A test passes", rbac,
                                           "Live: prints `daily status ready`")
        criteria = self.good()["criteria"]
        criteria.insert(1, {"criterion": rbac, "result": "pass",
                            "evidence": "denied for the account, seen at 2026-10-20T10:00Z"})
        st = station.Station(GitHub("token", transport=self.fake), self.settings, now=time.time())
        with mock.patch("bus.station._say") as say:
            st._apply_proof("codex", REPO, 5, self.good(criteria=criteria), "model-x")
        self.assertNotIn("loom:verified", self.fake.names(5))
        self.assertEqual(self.fake.issues[5]["state"], "open")
        said = " ".join(str(c) for c in say.call_args_list)
        self.assertIn("a verify lane may not pass a live or operator criterion", said)

    def test_a_live_line_the_station_logs_found_still_verifies(self):
        st = station.Station(GitHub("token", transport=self.fake), self.settings, now=time.time())
        st._apply_proof("codex", REPO, 5, self.good(), "model-x")
        self.assertIn("loom:verified", self.fake.names(5))


if __name__ == "__main__":
    unittest.main()
