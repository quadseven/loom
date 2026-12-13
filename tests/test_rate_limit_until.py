"""Direct unit tests for `rate_limit_until` (#3968).

Each branch of the decision: a status GitHub never refuses for budget, a
spent primary budget answered by its reset time, a 403 that is a missing
grant rather than a budget refusal, retry-after winning over the reset,
and the one-minute floor when GitHub names no usable time.
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bus.github import rate_limit_until

NOW = 1000.0
SECONDARY = "You have exceeded a secondary rate limit"
MISSING_GRANT = "Resource not accessible by integration"


class RateLimitUntilTests(unittest.TestCase):
    def test_a_status_other_than_403_or_429_is_never_a_budget_refusal(self):
        self.assertIsNone(rate_limit_until(
            200, {"x-ratelimit-remaining": "0",
                  "x-ratelimit-reset": "2000"}, "", NOW))

    def test_a_spent_primary_budget_waits_for_the_reset(self):
        self.assertEqual(rate_limit_until(
            403, {"x-ratelimit-remaining": "0",
                  "x-ratelimit-reset": "2000"}, "", NOW), 2000)

    def test_a_403_for_a_missing_grant_is_not_a_budget_refusal(self):
        # The words name the grant, not the budget, and remaining is not 0.
        self.assertIsNone(rate_limit_until(
            403, {"x-ratelimit-remaining": "12"}, MISSING_GRANT, NOW))
        # No rate limit headers at all: still only a missing grant.
        self.assertIsNone(rate_limit_until(403, {}, MISSING_GRANT, NOW))

    def test_retry_after_wins_over_the_reset(self):
        # A secondary rate limit with a retry-after: the client is told to
        # wait that many seconds from now, the reset header is ignored.
        self.assertEqual(rate_limit_until(
            403, {"x-ratelimit-remaining": "12", "retry-after": "30"},
            SECONDARY, NOW), 1030)
        # Even with a perfectly good reset in the future, retry-after wins.
        self.assertEqual(rate_limit_until(
            429, {"x-ratelimit-remaining": "0",
                  "x-ratelimit-reset": "2000", "retry-after": "30"},
            "", NOW), 1030)

    def test_no_usable_time_waits_one_minute(self):
        # A secondary rate limit with no retry-after header.
        self.assertEqual(rate_limit_until(
            403, {"x-ratelimit-remaining": "12"}, SECONDARY, NOW), 1060)
        # A spent budget whose reset is already in the past.
        self.assertEqual(rate_limit_until(
            429, {"x-ratelimit-remaining": "0",
                  "x-ratelimit-reset": "500"}, "", NOW), 1060)


if __name__ == "__main__":
    unittest.main()
