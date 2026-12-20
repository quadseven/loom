"""The memo discussion chain (docs/BUSINESS-MODE.md section 10, loom#3071).

A decision memo is attacked by a second lane of another provider before the
owner reads it. For a `kind:memo` ticket in a business repo the station files
chained tickets, each stacked (`Builds on`) on the pull request before it:

1. critic: a lane of a different provider adds `<memo>.critique.md` beside the
   memo with numbered objections (C1, C2, ...), each with a severity and a
   cited source or a named gap, sets the critique `status: open` and the memo
   `status: draft`.
2. response: the author's lane answers every id in the memo's Disagreements
   table (accepted or rejected, with reasons), edits the memo, sets the
   critique `status: answered` and the memo back to `proposed`.
3. When rows stay open after the first response, a second critic round and a
   second response follow. There is never a third round.
4. stance: the critic lane records its final stance per id in the
   Disagreements table (critic position, status open or resolved).

While the chain runs the author ticket carries an unticked hold box, so the
factory leaves its pull request alone (Factory._ticket_hold_stands). When the
chain ends the box is ticked and, when rows are still open, one owner ask
names them: those rows are the decision the owner makes.

Every critic and stance ticket names its author lane, and no lane of that
provider may take it: the factory's lane picks skip such lanes and the
station's claim refuses them (lane_refused).
"""
from __future__ import annotations

import base64
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import tickets

STEPS = ("critic", "response", "stance")
# The steps a critic lane runs: never on the author's provider.
CRITIC_STEPS = ("critic", "stance")
MAX_ROUNDS = 2
LABEL = "kind:memo"
# The memo says this in its Disagreements section when rows stay open after
# the second round. templates/business-repo/scripts/check_prose.py holds the
# same words (tests/test_memo_chain.py keeps them equal).
STOP_LINE = "Discussion stopped after two rounds"
# The author ticket's hold box while the chain runs (bus/hold_boxes.py reads
# "do not merge" as a hold).
HOLD_BOX = "Memo discussion: do not merge the memo until its discussion ends."
ASK_MARKER = "<!-- loom:memo-ask #%d -->"
CRITIQUE_SUFFIX = ".critique.md"
_PULL_HEAD_RE = re.compile(r"^loom/([1-9][0-9]*)(?:-|$)")
_ROW_ID_RE = re.compile(r"^C[1-9][0-9]*$")

Ask = Callable[[Any, str, int, str], Any]


def _provider(lane: str) -> str:
    # The station's rule (anthropic-2 -> anthropic), read late: the station
    # imports this module.
    from .station import provider
    return provider(lane)


def chain_headers(body: Optional[str]) -> Optional[Dict[str, Any]]:
    """The chain headers of a critic, response or stance ticket, else None:
    {"of": the author ticket, "step", "round", "author": the author lane}."""
    try:
        headers, _ = tickets.parse(body)
    except ValueError:
        return None
    if "Memo step" not in headers:
        return None
    return {"of": int(headers.get("Memo of", "#0").lstrip("#")),
            "step": headers["Memo step"], "round": int(headers.get("Memo round", "1")),
            "author": headers.get("Author lane", "")}


def lane_refused(lane: str, body: Optional[str]) -> Optional[str]:
    """Why `lane` may not run this ticket, or None: a critic or stance ticket
    never runs on a lane of its author lane's provider, nor on any lane when
    it names no author lane (fails closed)."""
    chain = chain_headers(body)
    if chain is None or chain["step"] not in CRITIC_STEPS:
        return None
    if not chain["author"]:
        return "a memo %s ticket that names no author lane" % chain["step"]
    if _provider(lane) == _provider(chain["author"]):
        return ("lane %s shares provider %s with the memo's author lane %s"
                % (lane, _provider(lane), chain["author"]))
    return None


def critic_lane(author_lane: str, candidates: Sequence[str]) -> Optional[str]:
    """The first candidate of a different provider than the author's, or None
    (no independent critic: the chain waits, it never falls back)."""
    if not author_lane:
        return None
    return next((lane for lane in candidates
                 if _provider(lane) != _provider(author_lane)), None)


def next_step(step: Optional[str], round_: int, open_rows: Sequence[str]
              ) -> Optional[Tuple[str, int]]:
    """The chain's next (step, round) after `step` of `round_` (None: the
    author's memo), or None when the chain has ended. A response with open
    rows starts another round only below MAX_ROUNDS; past it the critic gives
    its final stance even if objections remain."""
    if step is None:
        return ("critic", 1)
    if step == "critic":
        return ("response", round_)
    if step == "response":
        if open_rows and round_ < MAX_ROUNDS:
            return ("critic", round_ + 1)
        return ("stance", round_)
    return None


def _section(text: str, title: str) -> str:
    match = re.search(r"(?m)^##\s+%s\s*$" % re.escape(title), text or "")
    if not match:
        return ""
    rest = text[match.end():]
    end = re.search(r"(?m)^##\s+", rest)
    return rest[:end.start()] if end else rest


def disagreement_rows(memo: str) -> Dict[str, Dict[str, str]]:
    """The Disagreements table rows by id: author, critic, evidence, status."""
    rows: Dict[str, Dict[str, str]] = {}
    for line in _section(memo, "Disagreements").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 5 and _ROW_ID_RE.match(cells[0]):
            rows[cells[0]] = {"author": cells[1], "critic": cells[2],
                              "evidence": cells[3], "status": cells[4].lower()}
    return rows


def open_ids(memo: str) -> List[str]:
    """The ids of the memo's open disagreements, in id order."""
    rows = disagreement_rows(memo)
    return sorted((i for i, row in rows.items() if row["status"] == "open"),
                  key=lambda i: int(i[1:]))


def owner_ask(memo_path: str, author: int, ids: Sequence[str]) -> str:
    """The owner ask for a memo whose discussion ended with open rows."""
    return ("Kind: decision\nThe memo %s (ticket #%d) merges as proposed with open "
            "disagreements %s. Each open row of its Disagreements table is yours to decide: "
            "record the decision in the memo's Owner decision section, or answer here with an "
            "Operator answer line." % (memo_path, author, ", ".join(ids)))


_STEP_WORK = {
    "critic": ("A lane of another provider than the author's attacks the memo, so the "
               "owner sees the disagreements instead of one model agreeing with itself.",
               "Add `<memo>.critique.md` beside the memo: front matter `kind: critique`, "
               "`memo: <memo path>`, `critic_lane`, `round: {round}` and `status: open`; an "
               "`## Objections` table (Id, Round, Severity, Objection, Source) whose new ids "
               "continue the numbering (C1, C2, ...), each severity blocking, important or "
               "minor and each source a `[S<n>]` from the critique's `## Sources` table or "
               "`gap: <what is missing>`. Set the memo's `status: draft`. Do not edit the "
               "memo's text otherwise."),
    "response": ("The author answers every objection, so no critique id reaches the owner "
                 "unanswered.",
                 "Answer every critique id in the memo's Disagreements table (Id, Author "
                 "position, Critic position, Evidence, Status): the author position starts "
                 "with `accepted:` or `rejected:` and gives the reason, the status is `open` "
                 "or `resolved`. Edit the memo for each accepted id. Set the critique's "
                 "`status: answered` and the memo's `status: proposed`."),
    "stance": ("The critic gives a final stance on every id, so the open rows are the "
               "owner's decision.",
               "For every row of the memo's Disagreements table, write the critic's final "
               "position and set the status to `resolved` when the answer settles it, "
               "else `open`. Keep the memo's `status: proposed`."),
}


def ticket_body(author: int, author_lane: str, step: str, round_: int, builds_on: int,
                epic: Optional[int]) -> str:
    """The body of one chain ticket, stacked on pull request `builds_on`."""
    why, what = _STEP_WORK[step]
    what = what.format(round=round_)
    if round_ >= MAX_ROUNDS and step != "critic":
        what += (" This is the last round: when any row stays open, add the line \"%s.\" "
                 "to the Disagreements section." % STOP_LINE)
    lines = ["Difficulty: medium", "Memo of: #%d" % author, "Memo step: %s" % step,
             "Memo round: %d" % round_, "Author lane: %s" % author_lane, "",
             "Builds on #%d" % builds_on, "", "## Why", "", why, "", "## What", "", what, "",
             "## Acceptance criteria", "",
             "- [ ] `python3 -B scripts/check_prose.py` passes on the branch.",
             "- [ ] Only the memo and its critique file change.", "",
             "## Out of scope", "", "- Setting the memo's status to accepted.",
             "- Any other document."]
    if epic:
        lines += ["", "Part of #%d" % epic]
    return "\n".join(lines) + "\n"


def _labels(issue: Dict[str, Any]) -> List[str]:
    return [str(x.get("name") if isinstance(x, dict) else x) for x in issue.get("labels") or []]


def _lane_label(issue: Dict[str, Any]) -> str:
    return next((n[len("lane:"):] for n in _labels(issue) if n.startswith("lane:")), "")


def _epic(issue: Dict[str, Any]) -> Optional[int]:
    match = re.search(r"(?m)^Part of #([1-9][0-9]*)\s*$", str(issue.get("body") or ""))
    if match:
        return int(match.group(1))
    match = re.search(r"/issues/([1-9][0-9]*)$", str(issue.get("parent_issue_url") or ""))
    return int(match.group(1)) if match else None


DONE_LABELS = ("loom:merged", "loom:shipped", "loom:verified")


def _done(issue: Dict[str, Any]) -> bool:
    """Whether a chain ticket's work has landed: closed, or merged and on."""
    return issue.get("state") == "closed" or any(n in DONE_LABELS for n in _labels(issue))


def _pull_for(pulls: Sequence[Dict[str, Any]], number: int) -> Optional[Dict[str, Any]]:
    for pr in pulls:
        match = _PULL_HEAD_RE.match(str((pr.get("head") or {}).get("ref") or ""))
        if match and int(match.group(1)) == number:
            return pr
    return None


def _memo_path(gh: Any, repo: str, pr: Dict[str, Any]) -> str:
    names = [str(f.get("filename") or "") for f in
             gh.paginate("/repos/%s/pulls/%d/files" % (repo, int(pr["number"])))
             if isinstance(f, dict)]
    memos = [n for n in names if n.startswith("memos/") and n.endswith(".md")]
    plain = [n for n in memos if not n.endswith(CRITIQUE_SUFFIX)]
    if plain:
        return plain[0]
    return memos[0][:-len(CRITIQUE_SUFFIX)] + ".md" if memos else ""


def _memo_text(gh: Any, repo: str, pr: Dict[str, Any], path: str) -> str:
    sha = str((pr.get("head") or {}).get("sha") or "")
    data = gh.rest("GET", "/repos/%s/contents/%s?ref=%s" % (repo, path, sha)).data or {}
    if data.get("encoding") != "base64":
        raise ValueError("%s at %s is not a file" % (path, sha))
    return base64.b64decode(str(data.get("content") or "")).decode("utf-8")


def _order(chain: Dict[str, Any]) -> Tuple[int, int]:
    return chain["round"], STEPS.index(chain["step"]) if chain["step"] in STEPS else 0


def _with_hold(body: str, ticked: bool) -> str:
    unticked, done = "- [ ] " + HOLD_BOX, "- [x] " + HOLD_BOX
    if ticked:
        return body.replace(unticked, done)
    if unticked in body or done in body:
        return body
    return body.rstrip("\n") + "\n\n" + unticked + "\n"


def _set_body(gh: Any, repo: str, issue: Dict[str, Any], body: str) -> bool:
    if body == str(issue.get("body") or ""):
        return False
    gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, int(issue["number"])), {"body": body})
    issue["body"] = body
    return True


def advance(gh: Any, repo: str, candidates: Sequence[str], ask: Ask) -> List[str]:
    """One pass of the chain over a business repo: for each open memo ticket
    whose latest step has an open pull request, file the next step's ticket,
    or end the chain (tick the hold box and ask the owner about open rows).
    `candidates` are the lanes a critic may come from, in order. Returns what
    it did, one line each."""
    issues = [i for i in gh.paginate("/repos/%s/issues?labels=%s&state=all&per_page=100"
                                     % (repo, LABEL))
              if isinstance(i, dict) and "pull_request" not in i]
    pulls = [p for p in gh.paginate("/repos/%s/pulls?state=open&per_page=100" % repo)
             if isinstance(p, dict)]
    said: List[str] = []
    for author in issues:
        if author.get("state") != "open" or tickets.kind_of(str(author.get("body") or "")) != "memo":
            continue
        number = int(author["number"])
        chain = sorted(((c, h) for c in issues for h in [chain_headers(c.get("body"))]
                        if h and h["of"] == number), key=lambda pair: _order(pair[1]))
        said += _advance_one(gh, repo, author, chain, issues, pulls, candidates, ask)
    return said


def _advance_one(gh: Any, repo: str, author: Dict[str, Any],
                 chain: List[Tuple[Dict[str, Any], Dict[str, Any]]],
                 issues: List[Dict[str, Any]], pulls: List[Dict[str, Any]],
                 candidates: Sequence[str], ask: Ask) -> List[str]:
    number = int(author["number"])
    last, headers = chain[-1] if chain else (author, None)
    pr = _pull_for(pulls, int(last["number"]))
    if pr is None and chain and _done(last):
        # The step's pull request merged into the branch below it: the
        # nearest open pull request of the chain now holds its work.
        pr = next((found for issue in [author] + [c for c, _ in chain[:-1]][::-1]
                   for found in [_pull_for(pulls, int(issue["number"]))] if found), None)
    if pr is None:
        return []  # the latest step has no pull request yet
    author_lane = headers["author"] if headers else _lane_label(author)
    step, round_ = (headers["step"], headers["round"]) if headers else (None, 0)
    memo_path, rows = "", []
    if step in ("response", "stance"):
        memo_path = _memo_path(gh, repo, pr)
        if not memo_path:
            return ["#%d: pull request #%d changes no memo" % (number, int(pr["number"]))]
        rows = open_ids(_memo_text(gh, repo, pr, memo_path))
    nxt = next_step(step, round_, rows)
    if nxt is None:
        return _finish(gh, repo, author, issues, memo_path, rows, ask)
    lane = _step_lane(nxt[0], author_lane, chain, candidates)
    if not lane:
        return ["#%d: no independent critic: no candidate lane of another provider than %s"
                % (number, author_lane or "an unknown author lane")]
    body = ticket_body(number, author_lane, nxt[0], nxt[1], int(pr["number"]), _epic(author))
    title = "Memo %s, round %d: %s" % (nxt[0], nxt[1], str(author.get("title") or "")[:80])
    gh.rest("POST", "/repos/%s/issues" % repo, {
        "title": title, "body": body,
        "labels": ["loom:ticket", "loom:briefed", "lane:" + lane, LABEL]})
    _set_body(gh, repo, author, _with_hold(str(author.get("body") or ""), ticked=False))
    return ["#%d: filed the memo %s ticket, round %d, on lane %s" % (number, nxt[0], nxt[1], lane)]


def _step_lane(step: str, author_lane: str,
               chain: List[Tuple[Dict[str, Any], Dict[str, Any]]],
               candidates: Sequence[str]) -> str:
    """The lane a step is pinned to: the author's for a response, else the
    latest critic ticket's lane when it is still of another provider, else
    the first candidate of another provider."""
    if step == "response":
        return author_lane
    critics = [_lane_label(c) for c, h in chain if h["step"] in CRITIC_STEPS]
    if critics and critics[-1] and author_lane and \
            _provider(critics[-1]) != _provider(author_lane):
        return critics[-1]
    return critic_lane(author_lane, candidates) or ""


def _finish(gh: Any, repo: str, author: Dict[str, Any], issues: List[Dict[str, Any]],
            memo_path: str, rows: List[str], ask: Ask) -> List[str]:
    """End the chain: tick the hold box, and ask the owner once about the
    rows still open."""
    number = int(author["number"])
    said = []
    if _set_body(gh, repo, author, _with_hold(str(author.get("body") or ""), ticked=True)):
        said.append("#%d: the memo discussion ended; its pull request may merge" % number)
    marker = ASK_MARKER % number
    if not rows or any(marker in str(i.get("body") or "") for i in issues):
        return said
    text = owner_ask(memo_path, number, rows)
    made = gh.rest("POST", "/repos/%s/issues" % repo, {
        "title": "Owner decision on memo #%d: open disagreements %s" % (number, ", ".join(rows)),
        "body": marker + "\n" + text.split("\n", 1)[1] + "\n", "labels": [LABEL]}).data or {}
    if "number" not in made:
        raise ValueError("no owner ask was created for #%d" % number)
    issues.append({"number": made["number"], "body": marker})
    ask(gh, repo, int(made["number"]), text)
    said.append("#%d: asked the owner about %s" % (number, ", ".join(rows)))
    return said


__all__ = ["STEPS", "CRITIC_STEPS", "MAX_ROUNDS", "STOP_LINE", "HOLD_BOX", "chain_headers",
           "lane_refused", "critic_lane", "next_step", "disagreement_rows", "open_ids",
           "owner_ask", "ticket_body", "advance"]
