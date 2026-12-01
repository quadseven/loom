"""Tests for kind labels and brief check rules (loom#3069).

The Ticket kinds table in docs/BUSINESS-MODE.md is the source of truth: each
kind carries a `Kind:` header and required sections, except a memo whose
Owner decision section must be present and empty (the owner fills it in
after review). A kind ticket missing required sections is held by
bus.brief_check.kind_required_sections; a ticket with no Kind: header is
never held by this rule, and an unsupported Kind: value behaves the same way.
"""
from __future__ import annotations

import re
import unittest

import bus.labels
import bus.tickets
from bus import brief_check

KINDS = ["research", "study", "memo", "outreach", "plan"]


class TestKindLabels(unittest.TestCase):
    """Tests for kind label presence."""

    def test_kinds_in_labels(self):
        """Each kind label is defined in bus/labels.py."""
        for kind in KINDS:
            self.assertIn("kind:%s" % kind, bus.labels.LABELS,
                          "kind:%s label not found in bus.labels.LABELS" % kind)

    def test_kinds_are_strong_types(self):
        """A Kind: header value and a kind: label must match exactly.

        Substring matching is never accepted: a near-miss header is not
        treated as the kind it resembles, and a near-miss label is not a
        label Loom manages.
        """
        for kind in KINDS:
            self.assertIsNone(bus.tickets.kind_of("Kind: %sx\n" % kind),
                              "Kind: %sx must not be read as %s" % (kind, kind))
            self.assertIsNone(bus.tickets.kind_of("Kind: %s\n" % kind.upper()),
                              "Kind: %s must not be read as %s" % (kind.upper(), kind))
        for bogus in ("bane", "researchx", "RESEARCH", "kind:research"):
            self.assertIsNone(bus.tickets.kind_of("Kind: %s\n" % bogus))
        with self.assertRaises(ValueError):
            bus.labels.spec("kind:researchx")

    def test_unknown_kind_header_behaves_as_no_kind(self):
        """An unsupported Kind: value does not make the brief unreadable."""
        unsupported = bus.tickets.parse(
            "Kind: novel\nDifficulty: medium\n\n## Why\nA ticket.\n")
        no_kind = bus.tickets.parse(
            "Difficulty: medium\n\n## Why\nA ticket.\n")
        self.assertEqual(unsupported, no_kind)


class TestKindBriefCheck(unittest.TestCase):
    """Tests for kind-specific brief check rules."""

    def test_no_kind_behaves_as_before(self):
        """A ticket with no Kind: header is never held by the kind rule."""
        body = self._make_body_no_kind()
        self.assertIsNone(brief_check.kind_required_sections(body))

    def test_kind_required_sections(self):
        """Each kind is held when its required sections are missing."""
        for kind in KINDS:
            with self.subTest(kind=kind):
                verdict = brief_check.kind_required_sections(
                    self._make_body_minimal(kind))
                self.assertIsNotNone(verdict, "%s ticket with no sections should be held" % kind)
                self.assertEqual(verdict.kind, "kind")
                self.assertIn(kind, verdict.reason)

    def test_kind_complete_body_passes(self):
        """A complete body of every kind is dispatchable."""
        for kind in KINDS:
            with self.subTest(kind=kind):
                body = self._make_body_with_kind("kind:%s" % kind)
                self.assertIsNone(brief_check.kind_required_sections(body),
                                   "complete %s ticket should pass" % kind)

    def test_kind_outreach_missing_recipient_purpose(self):
        """A kind:outreach ticket whose Why this recipient section is empty
        names neither a recipient nor a purpose and is held."""
        body_no_recipient = self._make_body_with_kind(
            "kind:outreach", recipient="", purpose="")
        verdict = brief_check.kind_required_sections(body_no_recipient)
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict.kind, "kind")

        body_with_recipient = self._make_body_with_kind(
            "kind:outreach", recipient="alice@example.com", purpose="partnership")
        self.assertIsNone(brief_check.kind_required_sections(body_with_recipient))

    def test_kind_study_missing_not_verified(self):
        """A kind:study ticket with empty Not verified is held."""
        body_no_not_verified = self._make_body_with_kind("kind:study", not_verified="")
        verdict = brief_check.kind_required_sections(body_no_not_verified)
        self.assertIsNotNone(verdict)
        self.assertIn("Not verified", verdict.reason)

        body_with_not_verified = self._make_body_with_kind(
            "kind:study", not_verified="This claim is not verified.")
        self.assertIsNone(brief_check.kind_required_sections(body_with_not_verified))

    def test_kind_memo_owner_decision(self):
        """A memo's Owner decision must be present and empty: the owner
        fills it in after review. An owner-filled memo is held."""
        body_empty = self._make_body_with_kind("kind:memo", owner_decision="")
        self.assertIsNone(brief_check.kind_required_sections(body_empty))

        body_filled = self._make_body_with_kind("kind:memo", owner_decision="Approved")
        verdict = brief_check.kind_required_sections(body_filled)
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict.kind, "kind")
        self.assertIn("owner decision", verdict.reason.lower())

        body_missing = self._make_body_with_kind("kind:memo", omit_owner_decision_heading=True)
        verdict = brief_check.kind_required_sections(body_missing)
        self.assertIsNotNone(verdict)
        self.assertIn("Owner decision", verdict.reason)

    def test_kind_plan_missing_metric(self):
        """A kind:plan ticket with empty Goal and metric is held."""
        body_no_metric = self._make_body_with_kind("kind:plan", metric="")
        verdict = brief_check.kind_required_sections(body_no_metric)
        self.assertIsNotNone(verdict)
        self.assertIn("Goal and metric", verdict.reason)

        body_with_metric = self._make_body_with_kind(
            "kind:plan", metric="Increase sales by 10% by Q4")
        self.assertIsNone(brief_check.kind_required_sections(body_with_metric))

    def _make_body_no_kind(self) -> str:
        """A body with no kind label or Kind: header."""
        return """## Why
This ticket is about something.

## What
We want to change X.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

    def _make_body_minimal(self, kind: str) -> str:
        """A body carrying only the kind header and a Summary section, so
        every kind's required sections are missing."""
        return """Kind: %s
## Summary
A one-line summary.
""" % kind

    def _make_body_with_kind(self, kind_label: str, **kwargs) -> str:
        """A complete body of the given kind.

        Overrides:
        - recipient / purpose: outreach; an empty recipient makes the
          Why this recipient section empty
        - not_verified: study
        - owner_decision: memo; empty renders an empty Owner decision
          section (the owner fills it later); omit_owner_decision_heading
          removes the section entirely
        - metric: plan; empty renders an empty Goal and metric section
        """
        kind = kind_label.split(":", 1)[1]

        if kind == "outreach":
            recipient = kwargs.get("recipient", "alice@example.com")
            purpose = kwargs.get("purpose", "partnership")
            why = "We are reaching out to %s for %s." % (recipient, purpose) if recipient else ""
            return f"""Kind: outreach
## Why this recipient
{why}

## Message
We would like to establish a partnership and discuss collaboration opportunities. Please let us know if you are interested in moving forward.

## What we ask for
We are seeking {purpose} from {recipient or 'the recipient'}.

## Facts used in the message
- We have verified that {recipient or 'the recipient'} is the appropriate contact for our request.
- Our company has successfully collaborated with similar organizations in the past.

## Notes for the sender
Please ensure you have obtained the recipient's consent before sending this message. Follow local data protection regulations.

## Follow-up plan
We will follow up in 5 business days if we do not receive a response.

## Not verified
This message has not been verified by our legal team.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        if kind == "study":
            not_verified = kwargs.get("not_verified", "This claim is not verified.")
            return f"""Kind: study
## Summary
This study examines the competitor's market positioning, pricing strategy, and key differentiators.

## Subject and why it matters
We are studying the competitor's page to understand how they compete with us and identify potential market opportunities.

## Offer, positioning and pricing
Observed on the competitor's page, 2026-11-20: the entry plan lists one seat at $10 per month, the team plan at $30 per month.

## Channels and messaging
We analyzed their messaging across multiple channels including social media, website, and marketing materials. Key quotes:
- "We are focused on delivering exceptional value to our customers."
- "Our product is designed to solve the most complex problems in the industry."

## Strengths and gaps against us
Strengths:
- Strong brand recognition
- Competitive pricing
- Good customer satisfaction scores

Gaps:
- Limited feature set
- Slower product development cycle

## Confidence
We have medium confidence in our findings based on the limited data we were able to gather.

## Not verified
{not_verified}

## Sources
- Company website: https://competitor.com
- Social media posts: 5 total
- Customer reviews: 12 reviews analyzed

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        if kind == "memo":
            owner_decision = kwargs.get("owner_decision", "")
            omit = kwargs.get("omit_owner_decision_heading", False)
            owner = "" if omit else "## Owner decision\n%s\n\n" % owner_decision
            return f"""Kind: memo
## Decision needed
We need to decide whether to invest in the new marketing initiative proposed by the team.

## Options
1. Option 1: Proceed with full investment in the marketing initiative
2. Option 2: Proceed with a smaller pilot program
3. Option 3: Defer the decision for now

## Criteria
- Cost-benefit analysis
- Timeline feasibility
- Alignment with company goals

## Evidence per option
Option 1: Would require $500,000 investment, expected to generate $2M in revenue over 12 months
Option 2: Would require $100,000 investment, expected to generate $300,000 in revenue over 12 months
Option 3: Would defer the decision until Q4, allowing more time for analysis

## Recommendation
Based on our analysis, we recommend Option 2 with a plan to review performance after 6 months.

## Risks
- Risk of missing the market window if we wait too long
- Risk of underinvesting if the pilot proves successful

## Disagreements
Team A argues for Option 1 to maximize market share
Team B argues for Option 2 to minimize risk

## Not verified
We have not verified the actual market response to similar initiatives.

## Sources
- Internal financial projections: Q1 financial report
- Team meeting notes: November 30, 2026
- Competitive analysis report: November 2026

{owner}
## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        if kind == "plan":
            metric = kwargs.get("metric", "Increase sales by 10% by Q4")
            goal = "Goal: %s\nMetric: Total revenue (measured quarterly)" % metric if metric else ""
            return f"""Kind: plan
## Goal and metric
{goal}

## Audience
Primary: Existing customers
Secondary: Potential customers in our target market

## Channels and tactics
- Social media advertising
- Email marketing campaigns
- Content marketing through blog and social media
- Industry conferences and events

## Budget
- Social media: $50,000 (estimate)
- Email marketing: $25,000 (estimate)
- Content creation: $30,000 (estimate)
- Conference participation: $15,000 (estimate)
- Total: $120,000 (estimate)

## Timeline
- Q1: Campaign design and content creation
- Q2: Initial campaign launch
- Q3: Ongoing campaigns and adjustments
- Q4: Final evaluation and reporting

## Risks
- Campaign performance may not meet targets
- Market conditions may change during the period
- Budget may need to be adjusted

## Assumptions to test
- Customer response rates will be within expected ranges
- Competitors will not significantly change their strategies

## What we will not do
- Direct sales outreach (will focus on brand awareness and engagement)
- International marketing campaigns (domestic focus only)
- Paid search advertising (will focus on social media and content)

## Sources
- Internal sales data from Q1-Q3 2026
- Customer feedback from surveys
- Industry reports from third-party research firms

## Not verified
We have not verified the actual performance of similar campaigns.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        if kind == "research":
            return """Kind: research
## Summary
This research brief examines the impact of remote work on team productivity and collaboration.

## Question and scope
Question: How does remote work affect team productivity?
Scope: Examining teams that have transitioned to remote work within the past year.

## Findings
- Teams report higher productivity when working remotely
- Communication has improved but requires more intentional effort
- Collaboration tools are essential for remote work success

## Estimates and assumptions
- Assumes data from 10 different companies (assumption)
- Based on surveys completed by 500 employees (estimate)

## Confidence
We have high confidence in our findings based on the sample size and response rates.

## Not verified
We have not verified the accuracy of the survey responses.

## Sources
- Company survey data: October 2026
- Employee feedback from company forums: October 2026
- Industry reports on remote work trends: September 2026

## Next questions
- How long should a remote work arrangement last before returning to office?
- What is the optimal mix of remote and in-person work?

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        raise ValueError("unknown kind label %s" % kind_label)


if __name__ == "__main__":
    unittest.main()
