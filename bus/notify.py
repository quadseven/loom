"""The one place Loom posts a new comment on an issue or pull request.

Every new comment emails the operator: Loom posted 9,738 of them on the
quadseven repos in the 7 days to 2026-10-21, about 600 a day by email. Each
routine kind was moved into the ticket's status comment by its own ticket
(loom#844, #1241, #1244, #1372), but nothing stopped the next raw
`POST /repos/<r>/issues/<n>/comments` from appearing, so new kinds kept
growing. A new comment now goes through `post`, which takes a `kind` from the
closed set below and refuses any other before it calls GitHub.

A routine event (a lane given, a claim, a stall, a retry, a lane failure the
factory acts on by itself, a fix round's push, a first pull request) is not a
kind: it is an edit of the status comment (`status.add`), which sends no email.
Add a kind only for an outcome a person reads, or a record Loom reads back,
and add its row to docs/BRAIN.md ("Where a new comment is posted"); a test
fails when a kind has no row there. tests/test_notify_gateway.py also fails on
any direct post to an issue's comments outside this module and its allowlist.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from typing import Any

# Outcomes a person reads.
FAILURE = "failure"
ASK = "ask"
RUNAWAY = "runaway"
PROOF_REFUSED = "proof-refused"
FIX_BRIEF = "fix-brief"
MERGED = "merged"
SHIPPED = "shipped"
VERIFIED = "verified"
PROOF = "proof"
AUDIT = "audit"
HELD = "held"
CLOSED = "closed"
REOPENED = "reopened"
SOURCE = "source"
REPAIR = "repair"
REVIEW_REQUEST = "review-request"
REPORT = "report"
DIGEST = "digest"
NOTE = "note"
# Records Loom reads back, or that carry the ticket's own history.
JOURNAL = "journal"
EVIDENCE = "evidence"
STATUS = "status"
RECORD = "record"
# An operator's answer to an ask, posted from the dashboard (bus/answer.py).
ANSWER = "answer"

KINDS = {
    FAILURE: "a red merge, a revert, or a lane's hand-back that a person may need to read",
    ASK: "the exact thing only a person can do (needs:human)",
    RUNAWAY: "a hold or release of a ticket that ran past its attempts",
    PROOF_REFUSED: "the station stops handing a ticket out to verify after refused proofs",
    FIX_BRIEF: "a loom:fix brief (the station edits later rounds into it, bus/fixrounds.py)",
    MERGED: "a pull request merged, or a ticket moved to loom:merged",
    SHIPPED: "a ticket moved to loom:shipped",
    VERIFIED: "a ticket moved to loom:verified",
    PROOF: "the proof record of a verified or shipped move",
    AUDIT: "the result of a proof audit",
    HELD: "a ticket held apart from open work, with what it waits for",
    CLOSED: "why an issue or pull request was closed",
    REOPENED: "why an issue was opened again",
    SOURCE: "a note on the source issue of a rewritten ticket",
    REPAIR: "the factory edited text instead of sending a pull request back",
    REVIEW_REQUEST: "a request to the review bot to review again",
    REPORT: "a goal's report to its author",
    DIGEST: "a digest page",
    NOTE: "a note the brain writes with a change it makes",
    JOURNAL: "a journal or report an agent writes to its goal",
    EVIDENCE: "evidence a scan adds to the issue it files",
    STATUS: "the first status comment of a ticket (later events edit it)",
    RECORD: "a marker comment Loom reads back (a claim, a heartbeat, a handoff packet)",
    ANSWER: "an operator's answer to an ask, posted from the dashboard's Needs you page",
}

# The notification diet (loom#3856): only these kinds announce an outcome a
# person must read now, so only they may reach the operator by email. The
# ticket's terminal events map onto them as: a pull request merged
# (MERGED, then SHIPPED and VERIFIED as it moves), an issue closed
# (CLOSED), blocked (HELD, FAILURE, RUNAWAY, PROOF_REFUSED) and
# needs-human (ASK). A pull request opened has no kind by design: it is a
# status event, and it reaches a person only when it needs one
# (REVIEW_REQUEST is not terminal; an ask is). Every other kind is
# non-terminal: a routine one edits the ticket's status comment
# (`status.add`), and a free-standing non-terminal event goes to the
# daily journal by edit (`journal.record_event`), never as a new comment
# that emails the operator. `docs/BRAIN.md` ("Where a new comment is
# posted") carries the same set for lane authors.
TERMINAL_KINDS = frozenset((FAILURE, ASK, RUNAWAY, PROOF_REFUSED, MERGED,
                            SHIPPED, VERIFIED, HELD, CLOSED))


def is_terminal(kind: str) -> bool:
    """Whether a comment of this kind may notify the operator by email."""
    return kind in TERMINAL_KINDS


# The free-standing non-terminal kinds: a note a person would read, which no
# Loom code reads back as a comment. When the station has registered its
# journal route on the GitHub client, `post` appends one of these to the
# daily journal by edit instead of posting a comment that emails the
# operator (loom#3856). Every other non-terminal kind is a record Loom reads
# back in place (record, status, journal, evidence, fix-brief, proof, audit),
# a request the review bot answers (review-request), or a page a person opens
# (report, digest, answer, reopened), and always posts.
JOURNAL_KINDS = frozenset((NOTE, SOURCE, REPAIR))


class UnknownKind(ValueError):
    """A comment was offered under a kind outside KINDS."""


class EmptyComment(ValueError):
    """A comment body that renders as nothing on GitHub. GitHub still emails
    the operator a blank notification for it, so it is never posted."""


# An HTML comment, or an unclosed one that hides the rest of the body.
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
# The tags of a <details> or <summary> shell; any text inside them stays.
_SHELL_TAG = re.compile(r"</?(?:details|summary)\b[^>]*>", re.I)
# Characters GitHub renders as nothing.
_INVISIBLE = re.compile("[%s]|&nbsp;|&#160;|&ZeroWidthSpace;" % "".join(map(chr, (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))))


def visible_text(body: Any) -> str:
    """What a reader sees of `body`: the text left after HTML comments,
    <details>/<summary> tags and invisible characters are removed."""
    text = _HTML_COMMENT.sub("", str(body or ""))
    text = _INVISIBLE.sub("", _SHELL_TAG.sub("", text))
    return text.strip()


def check_visible(body: Any, where: str = "a comment") -> None:
    """Raise EmptyComment, after a line on stderr, when `body` shows nothing.
    Every new comment Loom posts passes here first."""
    if visible_text(body):
        return
    head = " ".join(str(body or "").split())[:120]
    print("notify: refused %s with no visible text: %r" % (where, head), file=sys.stderr)
    raise EmptyComment("%s has no visible text (only markers, empty <details> or "
                       "whitespace): %r; add a line a reader sees" % (where, head))


class Diverted:
    """The response for a note sent to the daily journal: no comment was made."""
    data: dict = {}
    status = 0

    def __init__(self, response: Any = None) -> None:
        self.response = response

    def __bool__(self) -> bool:
        return False


def journal_route(gh: Any) -> Any:
    """The journal route registered on this client, or None. Only the client's
    own attribute counts, so a test double never grows one by accident."""
    route = getattr(gh, "__dict__", {}).get("journal_route")
    return route if callable(route) else None


def _divert(gh: Any, repo: str, number: Any, body: str, kind: str) -> Any:
    """The journal route's response when it took the note, else None (no
    route, no goal home for the repo, or a failed write): the caller then
    posts the comment, so a note is never dropped."""
    route = journal_route(gh)
    if route is None:
        return None
    try:
        taken = route(repo, int(number), body, kind)
    # Deliberately broad: whatever the journal write raised, the note posts.
    except Exception as err:  # noqa: BLE001
        print("notify: the journal route failed for %s#%s (%s: %s); posting the comment"
              % (repo, number, type(err).__name__, err), file=sys.stderr)
        return None
    return Diverted(taken) if taken is not None else None


def post(gh: Any, repo: str, number: Any, body: str, kind: str,
         divert: bool = True) -> Any:
    """Post a new comment on issue or pull request `number` of `repo`.

    `kind` must be a key of KINDS: any other raises UnknownKind and nothing is
    sent. A body with no visible text raises EmptyComment and nothing is sent.
    A kind in JOURNAL_KINDS goes to the daily journal instead, and the result
    is a falsy Diverted(), when the client has a journal route that takes it;
    a caller that reads its comment back passes `divert=False`.
    Returns the GitHub client's response, or a falsy Skipped() with empty
    data when a person-read note is already on the issue. Read the result
    as ``(resp.data or {})`` or check ``if not resp`` first.
    """
    if kind not in KINDS:
        raise UnknownKind("%r is not a comment kind (%s); a routine event is a status "
                          "event, see bus/notify.py" % (kind, ", ".join(sorted(KINDS))))
    check_visible(body, "a %s comment on %s#%s" % (kind, repo, number))
    if divert and kind in JOURNAL_KINDS:
        taken = _divert(gh, repo, number, body, kind)
        if taken is not None:
            return taken
    path = "/repos/%s/issues/%d/comments" % (repo, int(number))
    ledger = ledger_path() if kind in REPEAT_KINDS else ""
    if not ledger:
        return gh.rest("POST", path, {"body": body})
    key = note_key(repo, int(number), body)
    # The lock spans the check, the POST and the record, so two passes that
    # share LOOM_HOME cannot both find no record and both post.
    with _ledger_lock(ledger):
        if posted_before(ledger, key):
            # The same note is already on this issue: another copy only emails the
            # operator again (one stop note went out 19 times in 16 hours, 2026-12-01).
            print("notify: %s#%s already has this %s comment; not posting it again"
                  % (repo, number, kind), file=sys.stderr)
            return Skipped()
        resp = gh.rest("POST", path, {"body": body})
        _append(ledger, key)
    return resp


REPEAT_WINDOW = 7 * 86400
# Only notes a person reads are checked. Records, journals, evidence, proofs and
# other machine-read comments repeat by design and their callers need the new
# comment, so they always post.
REPEAT_KINDS = frozenset((NOTE, FAILURE, HELD, RUNAWAY, PROOF_REFUSED))


class Skipped:
    """The response for a note not posted again: no comment was made."""
    data: dict = {}
    status = 0

    def __bool__(self) -> bool:
        return False
LEDGER_LINES = 20000
_FOOTER = re.compile(r"^\s*Posted by:.*$", re.M)


def ledger_path() -> str:
    """The station's record of posted notes, $LOOM_HOME/state/notify-posted.jsonl;
    "" when LOOM_HOME is unset (tests, a bare CLI), which turns the check off."""
    home = os.environ.get("LOOM_HOME", "")
    return os.path.join(home, "state", "notify-posted.jsonl") if home else ""


def note_key(repo: str, number: int, body: str) -> str:
    """One note on one issue, the "Posted by:" footer aside, whitespace collapsed."""
    text = " ".join(_FOOTER.sub("", body or "").split())
    return hashlib.sha256(("%s#%d\n%s" % (repo, number, text)).encode()).hexdigest()


def posted_before(path: str, key: str, now: float | None = None) -> bool:
    """Whether `key` was posted within REPEAT_WINDOW. An unreadable ledger
    answers False, so a note is never lost to it."""
    cutoff = (time.time() if now is None else now) - REPEAT_WINDOW
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("key") == key and float(row.get("at", 0)) >= cutoff:
                    return True
    except OSError:
        return False
    return False


@contextlib.contextmanager
def _ledger_lock(path: str):
    """Hold an exclusive lock on the ledger; yields even if the lock cannot be made."""
    lock = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = open(path + ".lock", "a", encoding="utf-8")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError as err:
        print("notify: could not lock the note ledger (%s)" % err, file=sys.stderr)
    try:
        yield
    finally:
        if lock is not None:
            lock.close()


def _append(path: str, key: str, now: float | None = None) -> None:
    """Add one row under a lock the caller holds, keeping the newest LEDGER_LINES rows."""
    try:
        folder = os.path.dirname(path)
        rows = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                rows = handle.readlines()[-(LEDGER_LINES - 1):]
        rows.append(json.dumps({"key": key, "at": time.time() if now is None else now}) + "\n")
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".notify-posted.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.writelines(rows)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    except OSError as err:
        print("notify: could not record a posted note (%s)" % err, file=sys.stderr)


def remember(path: str, key: str, now: float | None = None) -> None:
    """Record a posted note under the ledger lock."""
    with _ledger_lock(path):
        _append(path, key, now)
