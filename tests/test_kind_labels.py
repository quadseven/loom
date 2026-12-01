"""Tests for kind labels and brief check rules (loom#3069)."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from bus import brief_check
from bus.brief_check import Verdict


class TestKindLabels(unittest.TestCase):
    """Tests for kind label presence."""

    def test_kinds_in_labels(self):
        """Each kind label is defined in bus/labels.py."""
        import bus.labels
        kinds = ["kind:research", "kind:study", "kind:memo", "kind:outreach", "kind:plan"]
        for kind in kinds:
            self.assertIn(kind, bus.labels.LABELS,
                         f"{kind} label not found in bus.labels.LABELS")

    def test_kinds_are_strong_types(self):
        """Each kind label is a strong type: a substring match fails."""
        import bus.labels
        for kind in ["kind:research", "kind:study", "kind:memo", "kind:outreach", "kind:plan"]:
            # Any label that starts with "kind:" but isn't exact should fail
            for label in bus.labels.LABELS:
                if label.startswith("kind:"):
                    if label == kind:
                        continue  # exact match is fine
                    self.fail(f"Label '{label}' matches 'kind:research' substring")


class TestKindBriefCheck(unittest.TestCase):
    """Tests for kind-specific brief check rules."""

    def test_kind_required_sections(self):
        """A kind ticket must have question, scope, output path, acceptance criteria."""
        kinds = [
            ("kind:research", "research brief"),
            ("kind:study", "competitor or brand study"),
            ("kind:memo", "decision memo"),
            ("kind:outreach", "outreach draft"),
            ("kind:plan", "marketing or other plan"),
        ]

        for kind_label, kind_name in kinds:
            with self.subTest(kind=kind_label):
                # A brief with no kind should pass (no restriction)
                body_no_kind = self._make_body_no_kind()
                self.assertIsNone(brief_check.kind_required_sections(body_no_kind),
                                 f"No kind should pass without kind: {body_no_kind[:100]}")

                # A brief with a kind but missing required sections should be held
                body_minimal = self._make_body_with_kind(kind_label)
                verdict = brief_check.kind_required_sections(body_minimal)
                self.assertIsNotNone(verdict, f"{kind_name} ticket should be held without required sections")
                self.assertEqual(verdict.kind, "kind", f"Verdict should be 'kind' kind, not {verdict.kind}")

    def test_kind_outreach_missing_recipient_purpose(self):
        """A kind:outreach ticket without recipient and purpose is held."""
        body_no_recipient = self._make_body_with_kind("kind:outreach", recipient="", purpose="")
        verdict = brief_check.kind_required_sections(body_no_recipient)
        self.assertIsNotNone(verdict, "kind:outreach ticket without recipient and purpose should be held")
        self.assertEqual(verdict.kind, "kind", "Verdict should be 'kind' kind")

        body_with_recipient = self._make_body_with_kind("kind:outreach", recipient="alice@example.com", purpose="partnership")
        verdict = brief_check.kind_required_sections(body_with_recipient)
        self.assertIsNone(verdict, "kind:outreach ticket with recipient and purpose should pass")

    def test_kind_study_missing_not_verified(self):
        """A kind:study ticket with empty Not verified section is held."""
        body_no_not_verified = self._make_body_with_kind("kind:study", not_verified="")
        verdict = brief_check.kind_required_sections(body_no_not_verified)
        self.assertIsNotNone(verdict, "kind:study ticket without Not verified should be held")

        body_with_not_verified = self._make_body_with_kind("kind:study", not_verified="This is not verified")
        verdict = brief_check.kind_required_sections(body_with_not_verified)
        self.assertIsNone(verdict, "kind:study ticket with non-empty Not verified should pass")

    def test_kind_memo_missing_owner_decision(self):
        """A kind:memo ticket with empty Owner decision is held."""
        body_no_owner_decision = self._make_body_with_kind("kind:memo", owner_decision="")
        verdict = brief_check.kind_required_sections(body_no_owner_decision)
        self.assertIsNotNone(verdict, "kind:memo ticket without Owner decision should be held")

        body_with_owner_decision = self._make_body_with_kind("kind:memo", owner_decision="Approved")
        verdict = brief_check.kind_required_sections(body_with_owner_decision)
        self.assertIsNone(verdict, "kind:memo ticket with Owner decision should pass")

    def test_kind_plan_missing_metric(self):
        """A kind:plan ticket without metric is held."""
        body_no_metric = self._make_body_with_kind("kind:plan", metric="")
        verdict = brief_check.kind_required_sections(body_no_metric)
        self.assertIsNotNone(verdict, "kind:plan ticket without metric should be held")

        body_with_metric = self._make_body_with_kind("kind:plan", metric="Increase sales by 10% by Q4")
        verdict = brief_check.kind_required_sections(body_with_metric)
        self.assertIsNone(verdict, "kind:plan ticket with metric should pass")

    def test_kind_without_kind_label_behaves_as_before(self):
        """A ticket with no kind label behaves exactly as before (no new holds)."""
        body = self._make_body_no_kind()
        verdict = brief_check.kind_required_sections(body)
        self.assertIsNone(verdict, "Ticket without kind label should not be held")

    def _make_body_no_kind(self) -> str:
        """A body without any kind label or Kind: header."""
        return """## Why
This ticket is about something.

## What
We want to change X.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

    def _make_body_with_kind(self, kind_label: str, **kwargs) -> str:
        """A body with a kind label and minimal required sections.

        Keyword args override defaults:
        - recipient: for kind:outreach
        - purpose: for kind:outreach
        - not_verified: for kind:study
        - owner_decision: for kind:memo
        - metric: for kind:plan
        """
        base_body = """## Why
This ticket is about something.

## What
We want to change X.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        if kind_label == "kind:outreach":
            recipient = kwargs.get("recipient", "alice@example.com")
            purpose = kwargs.get("purpose", "partnership")
            output_path = kwargs.get("output_path", "outbox/drafts/draft.md")
            return f"""Kind: outreach
## Why this recipient
We are reaching out to {recipient} for {purpose}.

## Message
We would like to establish a partnership and discuss collaboration opportunities. Please let us know if you are interested in moving forward.

## What we ask for
We are seeking {purpose} from {recipient}.

## Facts used in the message
- We have verified that {recipient} is the appropriate contact for our request.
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

        elif kind_label == "kind:study":
            not_verified = kwargs.get("not_verified", "I have not verified this claim.")
            output_path = kwargs.get("output_path", "research/2026/competitor-study.md")
            return f"""Kind: study
## Summary
This study examines the competitor's market positioning, pricing strategy, and key differentiators.

## Subject and why it matters
We are studying {output_path} to understand how they compete with us and identify potential market opportunities.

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

        elif kind_label == "kind:memo":
            owner_decision = kwargs.get("owner_decision", "To be decided")
            output_path = kwargs.get("output_path", "memos/2026-12-01-decision-memo.md")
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
- Risk of missing market window if we wait too long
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

## Owner decision
{owner_decision}

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""

        elif kind_label == "kind:plan":
            metric = kwargs.get("metric", "Increase sales by 10% by Q4")
            output_path = kwargs.get("output_path", "plans/2026-12-01-marketing-plan.md")
            return f"""Kind: plan
## Goal and metric
Goal: Increase sales by 10% by Q4
Metric: Total revenue (measured quarterly)

## Audience
Primary: Existing customers
Secondary: Potential customers in our target market

## Channels and tactics
- Social media advertising
- Email marketing campaigns
- Content marketing through blog and social media
- Industry conferences and events

## Budget (estimates)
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

        else:
            # kind:research - no special required fields beyond basic
            output_path = kwargs.get("output_path", "research/2026/research-brief.md")
            return f"""Kind: research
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


if __name__ == "__main__":
    unittest.main()
