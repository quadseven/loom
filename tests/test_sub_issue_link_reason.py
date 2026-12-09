import contextlib
import io
import unittest
from unittest.mock import MagicMock

from bus.brain import _link_to_goal
from bus.github import GitHubError

PATH = "/repos/o/r/issues/9/sub_issues"
MESSAGE = "POST %s -> 422" % PATH
REASON_BODY = ('{"message":"Validation Failed","errors":'
              '[{"message":"Sub issue may only have one parent"}]}')
BASE_LINE = "#7: GitHub refused the sub-issue link to goal #9 (%s)" % MESSAGE


def refusing_gh(body):
    gh = MagicMock()
    gh.rest.side_effect = GitHubError(MESSAGE, 422, body)
    return gh


def link(gh):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        ok = _link_to_goal(gh, "o/r", 9, {"id": 1, "number": 7})
    return ok, err.getvalue()


class SubIssueLinkReason(unittest.TestCase):
    def test_the_refusal_names_githubs_reason(self):
        ok, err = link(refusing_gh(REASON_BODY))
        self.assertFalse(ok)
        self.assertEqual(
            err.strip(),
            BASE_LINE + ": Validation Failed; Sub issue may only have one parent")

    def test_a_body_with_no_json_keeps_todays_line(self):
        for body in ("", "not json"):
            ok, err = link(refusing_gh(body))
            self.assertFalse(ok)
            self.assertEqual(err.strip(), BASE_LINE)

    def test_a_long_reason_is_clipped(self):
        ok, err = link(refusing_gh('{"message":"%s"}' % ("a" * 500)))
        self.assertFalse(ok)
        tail = err.strip()[len(BASE_LINE):]
        self.assertTrue(tail.startswith(": "))
        self.assertLessEqual(len(tail), 162)


if __name__ == "__main__":
    unittest.main()
