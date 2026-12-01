"""Approved lane pull requests that wait to merge (loom#3534, bus/ready_wait.py).

The station counts them for the dashboard and asks a person, once per head,
to merge an approved sensitive one. It never merges one more than before:
these tests pin the hard stops around that path.
"""

import unittest

from bus import brain_hold, factory, github, provenance, ready_wait
from dashboard import needs_you
from tests.test_bus_factory import NOW, REPO, Base, FakeGitHub, iso

CHECK = factory.DEFAULT_REVIEW_CHECK
HOUR = 3600
STEPS_BODY = ("## Why\nx\n\n## Operator steps before merge\n"
              "- Resize the data volume first.\n")


def run(name, conclusion="success", ago=3 * HOUR, status="completed", title="", summary=""):
    return {"name": name, "status": status, "conclusion": conclusion,
            "completed_at": iso(ago), "output": {"title": title, "summary": summary}}


def approved(ago=3 * HOUR, review="success", title="", summary=""):
    """The head's runs: a green test and the review check `ago` seconds ago."""
    return [run("unittest", ago=ago), run(CHECK, review, ago, title=title, summary=summary)]


class ApprovedAt(unittest.TestCase):
    def test_success_with_every_check_green_is_approved_at_its_completion(self):
        self.assertEqual(ready_wait.approved_at(approved(), CHECK), NOW - 3 * HOUR)

    def test_a_neutral_review_check_is_not_approved(self):
        self.assertEqual(ready_wait.approved_at(approved(review="neutral"), CHECK), 0.0)

    def test_a_partial_or_degraded_review_is_not_approved_even_on_success(self):
        for title, summary in (("WARN Elder review coverage partial", ""),
                               ("Living Hunt a..b - WARN Grug eyes clouded", ""),
                               ("", "Degraded review (low_confidence_review): not a verdict.")):
            self.assertEqual(ready_wait.approved_at(
                approved(title=title, summary=summary), CHECK), 0.0, title or summary)

    def test_a_failing_or_running_other_check_or_no_review_check_is_not_approved(self):
        self.assertEqual(ready_wait.approved_at([run("unittest", "failure"), run(CHECK)], CHECK), 0.0)
        self.assertEqual(ready_wait.approved_at(
            [run("unittest", None, status="in_progress"), run(CHECK)], CHECK), 0.0)
        self.assertEqual(ready_wait.approved_at([run("unittest")], CHECK), 0.0)


class Kind(unittest.TestCase):
    TICKET = {"number": 5, "body": "## Why\nx\n", "labels": [{"name": "loom:pr"}]}

    def kind(self, pr, ticket=None, runs=None):
        return ready_wait.kind(pr, ticket or self.TICKET, runs or approved(), CHECK, NOW)

    def test_a_plain_approved_pull_request_past_two_hours_is_one_loom_should_land(self):
        self.assertEqual(self.kind({"body": ""}), ready_wait.LAND)

    def test_one_approved_under_two_hours_or_not_approved_is_not_counted(self):
        self.assertEqual(self.kind({"body": ""}, runs=approved(ago=HOUR)), "")
        self.assertEqual(self.kind({"body": ""}, runs=approved(review="neutral")), "")

    def test_a_sensitive_pull_request_is_held_for_a_person(self):
        self.assertEqual(self.kind({"body": "", "labels": [{"name": "class:sensitive"}]}),
                         ready_wait.PERSON)

    def test_operator_steps_in_the_pull_request_or_its_ticket_hold_it_for_a_person(self):
        self.assertEqual(self.kind({"body": STEPS_BODY}), ready_wait.PERSON)
        ticket = dict(self.TICKET, body="## Why\nx\n\nLeave the volume resize to the operator.\n")
        self.assertEqual(self.kind({"body": ""}, ticket),
                         ready_wait.PERSON)

    def test_a_ticket_waiting_on_a_person_or_the_brain_holds_it_for_a_person(self):
        for label in ("needs-brain", "needs:human", "loom:human", "needs:alice-example"):
            ticket = dict(self.TICKET, labels=[{"name": "loom:pr"}, {"name": label}])
            self.assertEqual(self.kind({"body": ""}, ticket), ready_wait.PERSON, label)


    def test_a_leftover_whose_ticket_already_merged_is_not_one_loom_should_land(self):
        # loom#3534: a lane pull request left open after another pull request
        # merged its ticket's work counted as "Loom should have landed".
        for state in ("merged", "shipped", "verified"):
            ticket = dict(self.TICKET, labels=[{"name": "loom:" + state}])
            self.assertEqual(self.kind({"body": ""}, ticket), "", state)


class SensitiveAsk(Base):
    """A clean sensitive pull request is never merged here; once it has been
    approved on its head for 2 hours, a person is asked to merge it, once."""

    def sensitive(self, runs, body=""):
        self.gh.ticket(5, "pr")
        self.gh.pull(50, 5, labels=("class:sensitive", "needs-brain"), body=body)
        self.gh.runs["sha50"] = runs

    def merge_writes(self):
        return [w for w in self.gh.writes if "/merge" in w[1]]

    def test_approved_over_two_hours_is_never_merged_and_a_person_is_asked_once_a_head(self):
        self.sensitive(approved())
        self.go()
        self.go()
        self.assertEqual((self.merged, self.fixed, self.merge_writes()), ([], [], []))
        self.assertEqual(len(self.humans), 1)
        number, ask = self.humans[0]
        self.assertEqual(number, 5)
        self.assertIn("Pull request #50 waits for you: Loom will not merge it", ask)
        self.assertIn("sensitive change", ask)
        self.assertIn(factory.SENSITIVE_ASK_MARKER % (50, "sha50"),
                      "".join(c["body"] for c in self.gh.comments[5]))

    def test_a_new_head_asks_once_more(self):
        self.sensitive(approved())
        self.go()
        pr = self.gh.pulls[50]
        pr["head"]["sha"] = self.gh.details[50]["headRefOid"] = "sha51"
        self.gh.runs["sha51"] = approved()
        self.go()
        self.assertEqual([n for n, _ in self.humans], [5, 5])
        self.assertEqual(self.merged, [])

    def test_approved_under_two_hours_asks_nobody(self):
        self.sensitive(approved(ago=HOUR))
        self.go()
        self.assertEqual((self.merged, self.humans), ([], []))

    def test_a_neutral_or_partial_review_is_not_approved_and_asks_nobody(self):
        for runs in (approved(review="neutral"),
                     approved(title="WARN Elder review coverage partial")):
            self.setUp()
            self.sensitive(runs)
            self.go()
            self.assertEqual((self.merged, self.humans, self.merge_writes()), ([], [], []))

    def test_its_only_write_to_the_branch_pins_the_head_it_judged(self):
        self.sensitive(approved())
        self.gh.behind[50] = 3
        self.go()
        self.assertEqual(self.merge_writes(), [])
        self.assertEqual([w for w in self.gh.writes if w[0] == "PUT"],
                         [("PUT", "/repos/%s/pulls/50/update-branch" % REPO,
                           {"expected_head_sha": "sha50"})])


class StampingGitHub(FakeGitHub):
    """The fake with GitHub.rest's provenance step (bus/provenance.py): a
    write is stored stamped, as GitHub keeps it, and every read sees it
    without the block, as the real client's reads do."""

    def __init__(self):
        super().__init__()
        self.client = github.GitHub("test", transport=lambda *_: (200, {}, b"{}"))
        self.client.provenance["lane"] = "station"

    def rest(self, method, path, body=None, etag=None, ok=()):
        body = self.client._with_provenance(method, path, body)
        return self.client._without_provenance(method, path, super().rest(method, path, body, etag, ok))

    def paginate(self, path):
        return provenance.unstamped(super().paginate(path))


class SensitiveAskStamped(Base):
    """The restored sensitive-merge ask posts through the client's stamping
    step like every other post (loom#3525): its note carries one block, and a
    second pass reads its own note back and does not post it again."""

    def setUp(self):
        super().setUp()
        self.gh = StampingGitHub()

    def test_the_ask_note_is_stamped_once_and_not_posted_again(self):
        self.gh.ticket(5, "pr")
        self.gh.pull(50, 5, labels=("class:sensitive", "needs-brain"))
        self.gh.runs["sha50"] = approved()
        self.go()
        self.go()
        marker = factory.SENSITIVE_ASK_MARKER % (50, "sha50")
        notes = [c["body"] for c in self.gh.comments[5] if marker in c["body"]]
        self.assertEqual(len(notes), 1, notes)
        self.assertEqual(notes[0].count(marker), 1)
        self.assertEqual(notes[0].count("Posted by:"), 1)
        self.assertEqual(provenance.parse(notes[0])["lane"], "station")
        self.assertEqual(len(self.humans), 1)
        self.assertEqual(self.merged, [])


class OperatorStepsNeverMerge(Base):
    def test_an_approved_green_pull_request_declaring_operator_steps_is_never_merged(self):
        # Operator steps mean a person acts before the merge (bus/operator_hold.py).
        self.gh.ticket(5, "pr")
        self.gh.pull(50, 5, body=STEPS_BODY)
        self.gh.runs["sha50"] = approved()
        self.go()
        self.go()
        self.assertEqual(self.merged, [])
        self.assertEqual([w for w in self.gh.writes if "/merge" in w[1]], [])


class Report(Base):
    def holds(self):
        f = factory.Factory(self.gh, [REPO], NOW, trusted=["Alice-Example"])
        return f.brain_holds(write=False)[REPO]

    def test_each_repos_approved_pull_requests_past_two_hours_are_counted_by_kind(self):
        self.gh.ticket(5, "pr")
        self.gh.pull(50, 5)
        self.gh.runs["sha50"] = approved()
        self.gh.ticket(6, "pr")
        self.gh.pull(60, 6, labels=("class:sensitive",))
        self.gh.runs["sha60"] = approved()
        self.gh.ticket(7, "pr")
        self.gh.pull(70, 7)
        self.gh.runs["sha70"] = approved(review="neutral")
        found = self.holds()
        self.assertEqual((found[brain_hold.READY_LAND], found[brain_hold.READY_PERSON]), (1, 1))
        rows = brain_hold.report_rows({REPO: found})
        self.assertEqual(rows[0][brain_hold.READY_LAND], 1)
        self.assertEqual(rows[0][brain_hold.READY_PERSON], 1)

    def test_the_dashboard_shows_both_counts_and_a_zero_reads_as_checked(self):
        stored = needs_you.brain_holds({"repos": [
            {"repo": REPO, "old": 0, "person": 0, "unknown": 0,
             "ready_land": 2, "ready_person": 1}]}, 100.0)
        text = needs_you.ready_waits_section(stored, 200.0)
        self.assertIn("2 Loom should have landed, 1 held for a person", text)
        empty = needs_you.brain_holds({"repos": []}, 100.0)
        self.assertIn("0 Loom should have landed, 0 held for a person",
                      needs_you.ready_waits_section(empty, 200.0))
        self.assertEqual(needs_you.ready_waits_section(
            empty, 100.0 + needs_you.BRAIN_HOLDS_MAX_AGE + 1), "")

    def test_a_report_from_an_older_station_reads_as_zero(self):
        stored = needs_you.brain_holds({"repos": [
            {"repo": REPO, "old": 3, "person": 1, "unknown": 0}]}, 100.0)
        self.assertEqual(stored["repos"][0]["ready_land"], 0)
        with self.assertRaises(ValueError):
            needs_you.brain_holds({"repos": [
                {"repo": REPO, "old": 0, "person": 0, "unknown": 0, "ready_land": "2"}]}, 1.0)


if __name__ == "__main__":
    unittest.main()
