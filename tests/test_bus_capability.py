"""One standing issue per missing capability (loom#3858): a burst of
hand-offs for one capability collapses to one issue with every task listed,
and nothing is lost when it closes."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus import capability  # noqa: E402

REPO = "example-owner/project"
CAPABILITY = "Grant the deployment App access to the operator token"
BURST = (
    "the deployment App cannot read the operator token",
    "granting the token to the deployment App was refused",
    "the App needs the operator token for its release step",
    "the token grant is not visible from the deployment App",
    "the release App cannot mint the operator token",
    "the deployment App should be allowed to spend the operator token",
)


def handoff(text, named_capability=CAPABILITY):
    body = "## What\n\n%s\n" % text
    return body + ("\nCapability: %s\n" % named_capability if named_capability else "")


def url(number):
    return "https://github.com/%s/issues/%d" % (REPO, number)


def standing_issue(number=100, body="", state="open"):
    return {"number": number, "state": state, "body": body}


class Fingerprint(unittest.TestCase):
    def test_the_same_capability_written_differently_shares_a_key(self):
        self.assertEqual(capability.key("Grant the deployment App the operator token"),
                         capability.key("grant operator token to the deployment App"))

    def test_different_capabilities_differ(self):
        self.assertNotEqual(capability.key("Grant the App a token"),
                            capability.key("Add the App to the release group"))

    def test_the_body_line_is_read_bulleted_or_not(self):
        self.assertEqual((CAPABILITY, capability.key(CAPABILITY)),
                         capability.named(handoff("x")))
        self.assertEqual(("Grant a token", capability.key("Grant a token")),
                         capability.named("- Capability: Grant a token\n"))

    def test_a_body_without_the_line_names_no_capability(self):
        self.assertEqual(("", ""), capability.named("just a hand-off\n"))

    def test_the_marker_wins_over_the_line(self):
        body = "Capability: something else\n" + capability.marker("0123456789abcdef")
        self.assertEqual("0123456789abcdef", capability.key_of(body))


class Replay(unittest.TestCase):
    """The burst shape: six hand-offs, one missing capability."""

    def replay(self, handoffs=BURST):
        issues = []
        new = 0
        for text in handoffs:
            new += 1
            found = capability.plan(issues, handoff(text), text, ref=url(new))
            if found.issue is None:
                issues.append(standing_issue(100 + len(issues), found.body))
            else:
                for issue in issues:
                    if issue["number"] == found.issue:
                        issue["body"] = found.body
        return issues

    def test_six_handoffs_collapse_to_one_issue_with_six_tasks(self):
        issues = self.replay()
        self.assertEqual(1, len(issues))
        self.assertEqual(6, len(capability.tasks(issues[0]["body"])))
        self.assertEqual(6, len(capability.references(issues[0]["body"])))

    def test_the_issue_carries_the_key_of_the_capability(self):
        body = self.replay()[0]["body"]
        self.assertEqual(capability.key(CAPABILITY), capability.key_of(body))

    def test_a_replayed_handoff_adds_nothing(self):
        issues = self.replay()
        body = issues[0]["body"]
        again = capability.plan(issues, handoff(BURST[0]), BURST[0], ref=url(1))
        self.assertEqual(issues[0]["number"], again.issue)
        self.assertEqual("", again.task)
        self.assertEqual(body, again.body)

    def test_a_paraphrased_task_is_not_listed_again(self):
        listed = "the deployment App cannot read the operator token"
        body, added = capability.attach("## Blocked tasks\n\n- [ ] %s\n" % listed,
                                        listed + " at all")
        self.assertFalse(added)
        self.assertEqual(1, len(capability.tasks(body)))

    def test_another_capability_gets_its_own_issue(self):
        issues = self.replay()
        other = capability.plan(issues, handoff("add the App to a group", "Add the App to "
                                               "the release group"), "add the App to a group")
        self.assertIsNone(other.issue)
        self.assertNotEqual(capability.key(CAPABILITY), other.key)

    def test_a_closed_standing_issue_is_not_attached_to(self):
        body = capability.new_body(CAPABILITY, capability.key(CAPABILITY), BURST[0])
        issues = [standing_issue(100, body, state="closed")]
        self.assertIsNone(capability.plan(issues, handoff(BURST[1]), BURST[1]).issue)

    def test_a_pull_request_is_never_a_standing_issue(self):
        body = capability.new_body(CAPABILITY, capability.key(CAPABILITY), BURST[0])
        issues = [dict(standing_issue(100, body), pull_request={"url": "x"})]
        self.assertIsNone(capability.plan(issues, handoff(BURST[1]), BURST[1]).issue)

    def test_a_handoff_naming_no_capability_files_as_before(self):
        found = capability.plan([], handoff(BURST[0], named_capability=None), BURST[0])
        self.assertEqual(capability.Plan("", "", None, "", ""), found)


class Requeue(unittest.TestCase):
    def test_every_waiting_task_and_reference_comes_back_once(self):
        body = Replay().replay()[0]["body"]
        found = capability.requeue(body)
        self.assertEqual(12, len(found))
        self.assertEqual(12, len(set(found)))
        for listed in capability.tasks(body) + capability.references(body):
            self.assertIn(listed, found)

    def test_a_finished_task_is_not_requeued(self):
        body = "## Blocked tasks\n\n- [ ] still waiting\n- [x] done\n"
        self.assertEqual(["still waiting"], capability.requeue(body))

    def test_checkboxes_outside_the_blocked_section_are_not_tasks(self):
        body = ("## Acceptance criteria\n\n"
                "- [ ] the deployment App cannot read the operator token\n\n"
                "## Blocked tasks\n\n"
                "- [ ] mint the release credential\n\n"
                "## Out of scope\n\n"
                "- [ ] grant any other access\n")
        self.assertEqual(["mint the release credential"], capability.tasks(body))
        self.assertEqual(["mint the release credential"], capability.requeue(body))

    def test_a_body_with_no_blocked_section_lists_no_tasks(self):
        body = "## Acceptance criteria\n\n- [ ] still waiting\n"
        self.assertEqual([], capability.tasks(body))
        self.assertEqual([], capability.requeue(body))

    def test_an_acceptance_line_does_not_suppress_a_real_task(self):
        listed = "the deployment App cannot read the operator token"
        body = ("## Acceptance criteria\n\n- [ ] %s\n\n"
                "## Blocked tasks\n\n- [ ] mint the release credential\n" % listed)
        body, added = capability.attach(body, listed)
        self.assertTrue(added)
        self.assertEqual(["mint the release credential", listed],
                         capability.tasks(body))

    def test_a_prose_mention_of_the_heading_is_not_a_section(self):
        body, added = capability.attach(
            "see ## Blocked tasks in the standing issue\n", "mint the credential")
        self.assertTrue(added)
        self.assertEqual(["mint the credential"], capability.tasks(body))


class Rollup(unittest.TestCase):
    def test_open_standing_issues_are_counted_by_capability(self):
        one, two = capability.key("grant a token"), capability.key("join a group")
        issues = [standing_issue(1, capability.marker(one)),
                  standing_issue(2, capability.marker(one)),
                  standing_issue(3, capability.marker(two)),
                  standing_issue(4, capability.marker(two), state="closed"),
                  dict(standing_issue(5, capability.marker(two)), pull_request={"url": "x"}),
                  standing_issue(6, "an ordinary ticket")]
        self.assertEqual([(one, [1, 2]), (two, [3])], capability.rollup(issues))


if __name__ == "__main__":
    unittest.main()
