"""The memo discussion chain (docs/BUSINESS-MODE.md section 10, loom#3071):
a critic lane of another provider attacks a decision memo, the author lane
answers every objection, the critic gives a final stance, the chain stops
after two rounds and the open rows reach the owner as one ask."""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bus import factory, memo_chain, text
import test_bus_factory as factory_fixtures
import test_bus_station as station_fixtures
import test_business_repo_prose as prose_fixtures

ACCEPTANCE = ("## Acceptance criteria\n"
              "- [ ] A test fails without the fix and passes with it.\n")


def chain_body(author_lane, step="critic", round_=1, of=5):
    return ("Difficulty: medium\nMemo of: #%d\nMemo step: %s\nMemo round: %d\n"
            "Author lane: %s\n\n## Why\nA second provider attacks the memo.\n\n"
            "## What\nWrite the critique.\n\n%s" % (of, step, round_, author_lane, ACCEPTANCE))


class CriticClaim(station_fixtures.Base):
    """The station's claim is the last step before a lane runs a ticket: a
    critic or stance ticket never runs on a lane of the author's provider."""

    def claim(self, lane, author, step="critic"):
        self.heartbeat(lane)
        self.fake.add(12, lane=lane, body=chain_body(author, step))
        self.run_pass()

    def test_a_critic_ticket_is_never_briefed_to_a_lane_of_the_authors_provider(self):
        self.claim("codex-2", "codex")
        self.assertEqual(self.listing("codex-2"), [])
        names = self.fake.names(12)
        self.assertNotIn("lane:codex-2", names)
        self.assertNotIn("loom:running", names)
        self.assertIn("loom:queued", names)

    def test_a_stance_ticket_is_never_briefed_to_the_authors_lane(self):
        self.claim("codex", "codex", step="stance")
        self.assertEqual(self.listing("codex"), [])
        self.assertIn("loom:queued", self.fake.names(12))

    def test_a_critic_ticket_is_briefed_to_a_lane_of_another_provider(self):
        self.claim("claude", "codex")
        self.assertEqual(len(self.listing("claude")), 1)

    def test_a_response_ticket_runs_on_the_authors_own_provider(self):
        self.claim("codex", "codex", step="response")
        self.assertEqual(len(self.listing("codex")), 1)


class CriticLanePick(factory_fixtures.Base):
    """The factory never offers a critic ticket a lane of the author's
    provider, so a claim refusal cannot send it round in a cycle."""

    def queued(self, author):
        self.gh.private = True
        self.gh.ticket(7, "queued", body=chain_body(author))
        self.gh.issues[7]["labels"] = [x for x in self.gh.issues[7]["labels"]
                                       if not x["name"].startswith("lane:")]

    def test_a_queued_critic_ticket_skips_the_authors_provider(self):
        self.queued("codex")
        worker = factory.Factory(self.gh, [factory_fixtures.REPO], factory_fixtures.NOW,
                                 trusted=["alice-example"],
                                 available=["codex", "codex-2", "claude"])
        worker.assign_queued()
        self.assertEqual(self.lane(7), "claude")

    def test_a_queued_ordinary_ticket_keeps_the_cheapest_lane(self):
        self.gh.private = True
        self.gh.ticket(7, "queued", body="Difficulty: medium\n\n## Why\nx\n\n" + ACCEPTANCE)
        self.gh.issues[7]["labels"] = [x for x in self.gh.issues[7]["labels"]
                                       if not x["name"].startswith("lane:")]
        worker = factory.Factory(self.gh, [factory_fixtures.REPO], factory_fixtures.NOW,
                                 trusted=["alice-example"],
                                 available=["codex", "codex-2", "claude"])
        worker.assign_queued()
        self.assertEqual(self.lane(7), "codex")


class ChainRules(unittest.TestCase):
    def test_the_critic_lane_is_of_another_provider(self):
        self.assertEqual(memo_chain.critic_lane("codex", ["codex", "codex-3", "claude"]), "claude")
        self.assertEqual(memo_chain.critic_lane("anthropic-2", ["anthropic", "codex"]), "codex")

    def test_no_critic_lane_when_every_candidate_shares_the_authors_provider(self):
        self.assertIsNone(memo_chain.critic_lane("codex", ["codex", "codex-2"]))
        self.assertIsNone(memo_chain.critic_lane("", ["claude"]))

    def test_the_chain_order_and_the_two_round_stop(self):
        self.assertEqual(memo_chain.next_step(None, 0, []), ("critic", 1))
        self.assertEqual(memo_chain.next_step("critic", 1, []), ("response", 1))
        self.assertEqual(memo_chain.next_step("response", 1, ["C2"]), ("critic", 2))
        self.assertEqual(memo_chain.next_step("response", 1, []), ("stance", 1))
        self.assertEqual(memo_chain.next_step("critic", 2, []), ("response", 2))
        # Objections remain after the second round: the critic's final stance, no third round.
        self.assertEqual(memo_chain.next_step("response", 2, ["C2", "C4"]), ("stance", 2))
        self.assertIsNone(memo_chain.next_step("stance", 2, ["C2"]))

    def test_open_ids_come_from_the_disagreements_table(self):
        memo = memo_text([("C1", "accepted: changed", "resolved"),
                          ("C2", "rejected: the price stands", "open"),
                          ("C3", "rejected: out of scope", "open")])
        self.assertEqual(memo_chain.open_ids(memo), ["C2", "C3"])

    def test_the_owner_ask_names_each_open_id(self):
        ask = memo_chain.owner_ask("memos/2026-12-20-supplier.md", 5, ["C2", "C3"])
        self.assertTrue(ask.startswith("Kind: decision\n"))
        self.assertIn("C2, C3", ask)
        self.assertIn("memos/2026-12-20-supplier.md", ask)
        self.assertIn("proposed", ask)
        text.check(ask)  # the ask writer (brain.human) refuses nothing in it

    def test_a_lane_is_refused_only_for_a_critic_step_on_the_authors_provider(self):
        self.assertIsNotNone(memo_chain.lane_refused("codex-4", chain_body("codex")))
        self.assertIsNone(memo_chain.lane_refused("claude", chain_body("codex")))
        self.assertIsNone(memo_chain.lane_refused("codex", chain_body("codex", "response")))
        self.assertIsNone(memo_chain.lane_refused("codex", "Difficulty: medium\n\n## Why\nx\n"))


def memo_text(rows, status="proposed", extra=""):
    """A complete memo whose Disagreements table holds rows of
    (id, author position, status)."""
    table = ["| Id | Author position | Critic position | Evidence | Status |",
             "|---|---|---|---|---|"]
    table += ["| %s | %s | The objection stands as written. | Reviewed record [S1] | %s |"
              % row for row in rows]
    disagreements = "\n".join(table) if rows else "No critique has been written yet."
    if extra:
        disagreements += "\n\n" + extra
    text = prose_fixtures.fixture_document("memo").replace(
        "status: proposed", "status: " + status, 1)
    old = "## Disagreements\n\n" + prose_fixtures.DEFAULT_CONTENT
    assert old in text
    return text.replace(old, "## Disagreements\n\n" + disagreements, 1)


def critique_text(ids, round_=1, status="answered", memo="memos/example.md"):
    rows = "\n".join("| %s | %d | important | The cost estimate is old [S1]. | [S1] |"
                     % (ident, round_) for ident in ids)
    return ("---\nkind: critique\nmemo: %s\ncritic_lane: claude\nround: %d\nstatus: %s\n---\n\n"
            "## Objections\n\n| Id | Round | Severity | Objection | Source |\n|---|---|---|---|---|\n"
            "%s\n\n## Sources\n\n%s\n" % (memo, round_, status, rows, prose_fixtures.SOURCES_TABLE))


class ProseCheck(unittest.TestCase):
    """The kit's prose check reads a critique beside its memo."""

    def run_check(self, memo, critique=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "memos").mkdir()
            (root / "memos" / "example.md").write_text(memo)
            if critique is not None:
                (root / "memos" / "example.critique.md").write_text(critique)
            return subprocess.run([sys.executable, str(prose_fixtures.SCRIPT), "--all"],
                                  cwd=root, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, check=False)

    def assert_passes(self, memo, critique=None):
        result = self.run_check(memo, critique)
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_rule(self, rule, memo, critique=None):
        result = self.run_check(memo, critique)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(rule, result.stderr)
        return result.stderr

    def test_a_memo_with_every_critique_id_answered_passes(self):
        memo = memo_text([("C1", "accepted: the estimate is updated", "resolved"),
                          ("C2", "rejected: the price is current", "open")])
        self.assert_passes(memo, critique_text(["C1", "C2"]))

    def test_a_memo_whose_critique_has_an_unanswered_id_fails(self):
        memo = memo_text([("C1", "accepted: the estimate is updated", "resolved")])
        stderr = self.assert_rule("critique_unanswered", memo, critique_text(["C1", "C2"]))
        self.assertIn("C2", stderr)

    def test_a_row_that_neither_accepts_nor_rejects_is_unanswered(self):
        memo = memo_text([("C1", "we will look at it", "open")])
        self.assert_rule("critique_unanswered", memo, critique_text(["C1"]))

    def test_a_row_with_an_unknown_status_fails(self):
        memo = memo_text([("C1", "accepted: done", "closed")])
        self.assert_rule("disagreement_status", memo, critique_text(["C1"]))

    def test_an_open_critique_waits_for_the_response_only_on_a_draft_memo(self):
        self.assert_passes(memo_text([], status="draft"), critique_text(["C1"], status="open"))
        self.assert_rule("critique_open", memo_text([]), critique_text(["C1"], status="open"))

    def test_a_memo_with_an_open_disagreement_merges_only_as_proposed(self):
        memo = memo_text([("C1", "rejected: the price is current", "open")], status="accepted")
        self.assert_rule("memo status must be proposed", memo, critique_text(["C1"]))

    def test_a_third_round_fails(self):
        memo = memo_text([("C1", "accepted: done", "resolved")])
        self.assert_rule("critique_rounds", memo, critique_text(["C1"], round_=3))

    def test_open_rows_after_two_rounds_need_the_stop_line(self):
        rows = [("C1", "rejected: the price is current", "open")]
        self.assert_rule("discussion_stop_unstated", memo_text(rows), critique_text(["C1"], round_=2))
        self.assert_passes(memo_text(rows, extra=memo_chain.STOP_LINE + "."),
                           critique_text(["C1"], round_=2))

    def test_a_critique_without_its_memo_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "memos").mkdir()
            (root / "memos" / "other.critique.md").write_text(
                critique_text(["C1"], memo="memos/other.md"))
            result = subprocess.run([sys.executable, str(prose_fixtures.SCRIPT), "--all"],
                                    cwd=root, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("critique_orphan", result.stderr)

    def test_a_memo_with_no_critique_still_passes(self):
        self.assert_passes(memo_text([]))

    def test_the_kit_stop_line_matches_the_chain(self):
        script = prose_fixtures.SCRIPT.read_text()
        line = 'STOP_LINE = "%s"' % memo_chain.STOP_LINE
        self.assertTrue(line in script, "the kit's check_prose.py lacks " + line)


class Data:
    def __init__(self, data):
        self.data = data


class ChainGitHub:
    """Issues and open pull requests of one business repo, as the chain reads them."""

    REPO = "example-owner/example-business"

    def __init__(self):
        self.issues = {}
        self.pulls = []
        self.files = {}
        self.contents = {}
        self.posted = []
        self.patched = {}

    def issue(self, number, body, lane=None, state="open", title="Choose a supplier"):
        names = ["loom:ticket", "kind:memo"] + (["lane:" + lane] if lane else [])
        self.issues[number] = {"number": number, "title": title, "body": body, "state": state,
                               "labels": [{"name": x} for x in names]}

    def pull(self, number, ticket, files, memo=None):
        sha = "sha%d" % number
        self.pulls.append({"number": number, "state": "open",
                           "head": {"ref": "loom/%d-step" % ticket, "sha": sha}})
        self.files[number] = [{"filename": f} for f in files]
        if memo is not None:
            self.contents[(files[0], sha)] = memo

    def paginate(self, path):
        if path.startswith("/repos/%s/issues?" % self.REPO):
            return list(self.issues.values())
        if path.startswith("/repos/%s/pulls?" % self.REPO):
            return list(self.pulls)
        number = int(path.split("/pulls/")[1].split("/")[0])
        return self.files[number]

    def rest(self, method, path, body=None):
        if method == "POST" and path == "/repos/%s/issues" % self.REPO:
            number = 100 + len(self.posted)
            self.posted.append(dict(body, number=number))
            self.issue(number, body["body"], title=body["title"])
            self.issues[number]["labels"] = [{"name": x} for x in body["labels"]]
            return Data({"number": number})
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[1])
            self.issues[number]["body"] = body["body"]
            self.patched[number] = body["body"]
            return Data({})
        if method == "GET" and "/contents/" in path:
            name, ref = path.split("/contents/")[1].split("?ref=")
            text = self.contents[(name, ref)]
            return Data({"encoding": "base64",
                         "content": base64.b64encode(text.encode()).decode()})
        raise AssertionError((method, path))


AUTHOR = ("Kind: memo\n\n## Decision needed\nWhich supplier.\n\n" + ACCEPTANCE)
OPEN_MEMO = memo_text([("C1", "accepted: updated", "resolved"),
                       ("C2", "rejected: the price is current", "open")])
CLOSED_MEMO = memo_text([("C1", "accepted: updated", "resolved")])


class ChainAdvance(unittest.TestCase):
    """The station's pass over a business repo files the next ticket."""

    def setUp(self):
        self.gh = ChainGitHub()
        self.asks = []
        self.gh.issue(5, AUTHOR, lane="codex")

    def advance(self, lanes=("codex", "codex-2", "claude")):
        return memo_chain.advance(self.gh, ChainGitHub.REPO, list(lanes),
                                  lambda gh, repo, number, text: self.asks.append((number, text)))

    def filed(self):
        return [memo_chain.chain_headers(p["body"]) for p in self.gh.posted
                if memo_chain.chain_headers(p["body"])]

    def test_an_open_memo_pull_request_gets_a_critic_ticket_of_another_provider(self):
        self.gh.pull(40, 5, ["memos/example.md"])
        self.advance()
        self.assertEqual(self.filed(), [{"of": 5, "step": "critic", "round": 1, "author": "codex"}])
        posted = self.gh.posted[0]
        self.assertIn("lane:claude", posted["labels"])
        self.assertNotIn("lane:codex", posted["labels"])
        self.assertIn("Builds on #40", posted["body"])
        self.assertIn("- [ ] " + memo_chain.HOLD_BOX, self.gh.issues[5]["body"])

    def test_the_critic_ticket_is_filed_once(self):
        self.gh.pull(40, 5, ["memos/example.md"])
        self.advance()
        self.advance()
        self.assertEqual(len(self.filed()), 1)

    def test_no_critic_ticket_without_a_lane_of_another_provider(self):
        self.gh.pull(40, 5, ["memos/example.md"])
        notes = self.advance(lanes=("codex", "codex-2"))
        self.assertEqual(self.gh.posted, [])
        self.assertTrue(any("no independent critic" in n for n in notes), notes)

    def test_open_rows_after_the_first_response_start_round_two(self):
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.issue(7, chain_body("codex", "response", 1), lane="codex")
        self.gh.pull(42, 7, ["memos/example.md"], memo=OPEN_MEMO)
        self.advance()
        self.assertEqual(self.filed(), [{"of": 5, "step": "critic", "round": 2, "author": "codex"}])
        self.assertIn("lane:claude", self.gh.posted[0]["labels"])

    def test_the_chain_stops_after_two_rounds_even_with_objections_left(self):
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.issue(7, chain_body("codex", "response", 1), lane="codex")
        self.gh.issue(8, chain_body("codex", "critic", 2), lane="claude")
        self.gh.issue(9, chain_body("codex", "response", 2), lane="codex")
        self.gh.pull(44, 9, ["memos/example.md"], memo=OPEN_MEMO)
        self.advance()
        self.assertEqual(self.filed(), [{"of": 5, "step": "stance", "round": 2, "author": "codex"}])
        self.assertIn(memo_chain.STOP_LINE, self.gh.posted[0]["body"])

    def test_the_end_of_the_chain_opens_one_owner_ask_naming_the_open_ids(self):
        self.gh.issue(5, AUTHOR + "\n- [ ] " + memo_chain.HOLD_BOX + "\n", lane="codex")
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.issue(7, chain_body("codex", "response", 1), lane="codex")
        self.gh.issue(8, chain_body("codex", "stance", 1), lane="claude")
        self.gh.pull(45, 8, ["memos/example.md"], memo=OPEN_MEMO)
        self.advance()
        self.advance()
        self.assertEqual(len(self.asks), 1)
        number, text = self.asks[0]
        self.assertTrue(text.startswith("Kind: decision\n"))
        self.assertIn("C2", text)
        self.assertNotIn("C1", text)
        self.assertIn("- [x] " + memo_chain.HOLD_BOX, self.gh.issues[5]["body"])

    def test_a_chain_that_resolves_every_row_opens_no_ask(self):
        self.gh.issue(5, AUTHOR + "\n- [ ] " + memo_chain.HOLD_BOX + "\n", lane="codex")
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.issue(7, chain_body("codex", "response", 1), lane="codex")
        self.gh.issue(8, chain_body("codex", "stance", 1), lane="claude")
        self.gh.pull(45, 8, ["memos/example.md"], memo=CLOSED_MEMO)
        self.advance()
        self.assertEqual(self.asks, [])
        self.assertIn("- [x] " + memo_chain.HOLD_BOX, self.gh.issues[5]["body"])

    def test_a_step_merged_into_the_stack_continues_from_the_open_pull_request_below(self):
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.issue(7, chain_body("codex", "response", 1), lane="codex")
        self.gh.issues[7]["labels"].append({"name": "loom:merged"})
        self.gh.pull(40, 5, ["memos/example.md"], memo=CLOSED_MEMO)
        self.advance()
        self.assertEqual(self.filed(), [{"of": 5, "step": "stance", "round": 1, "author": "codex"}])
        self.assertIn("Builds on #40", self.gh.posted[0]["body"])

    def test_a_step_still_running_waits(self):
        self.gh.issue(6, chain_body("codex", "critic", 1), lane="claude")
        self.gh.pull(40, 5, ["memos/example.md"])
        self.advance()
        self.assertEqual(self.gh.posted, [])

    def test_a_ticket_without_a_pull_request_waits(self):
        self.advance()
        self.assertEqual(self.gh.posted, [])


if __name__ == "__main__":
    unittest.main()
