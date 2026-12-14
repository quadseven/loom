"""One status comment per ticket, edited in place for routine events.

Routine ticket events (a lane given, a claim, a stall or limit move, a rung
climb, an equivalent-model move, an automatic retry, a lane failure or factory
hold the factory acts on itself, a fix round's push, a ready mark) were each a
new comment, and every new
comment emails the operator: zippie#264 carried 77 of them on 2026-10-18. They
now go into one comment per ticket, newest first, which the station edits; an
edit sends no email (loom#866). Outcomes (a pull request, merged, shipped,
verified, an ask, a runaway hold for the brain) stay new comments.

Each event keeps its original text, so readers see the same bodies they read
before: the GitHub client expands a status comment in any issue-comment list
into one pseudo-comment per event (expand), timed by the event's own line.

The first routine event on a ticket had no comment to edit, so it posted a new
one and emailed the operator once per ticket (loom#1341). A client that reads
events back from the issue body (it sets `status_in_body`) now keeps them in a
marked section at the end of the body instead: a body edit sends no email
either. A ticket that already has a status comment keeps using it.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, Any, Iterable, List, Optional, Tuple

from . import notify

MARKER = "<!-- loom:status v1 -->"
HEAD = ("Loom status for this ticket, newest first. Routine events are edited in "
        "here instead of posted as new comments.")
# GitHub's limit is 65536 characters; the oldest events are dropped first.
MAX_CHARS = 60000
_EVENT_RE = re.compile(r"^- ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z) (.*)$")
_CONT = "  "
# An issue's comment list, as a path or a full API URL.
COMMENTS_RE = re.compile(r"/repos/[^/]+/[^/]+/issues/[0-9]+/comments(?:\?|$)")
# Pseudo-comments made by expand carry this key, so a list is re-sorted once.
EXPANDED = "_loom_status_event"
# An event read from an issue body section also carries this key: it names no
# comment, so nothing may edit it as one.
FROM_BODY = "_loom_status_body"
# The section of an issue body that holds the routine events, each marker alone
# on its line (a quoted copy of a body, "> <!-- ...", is not a section).
BODY_BEGIN = "<!-- loom:status-body v1 begin -->"
BODY_END = "<!-- loom:status-body v1 end -->"
BODY_HEAD = ("Loom status for this ticket, newest first. Routine events are kept "
             "in this section instead of posted as comments.")
_SECTION_RE = re.compile(r"^%s[ \t]*\n(.*?)^%s[ \t]*$\n?" % (
    re.escape(BODY_BEGIN), re.escape(BODY_END)), re.M | re.S)
# GitHub's limit for an issue body is 65536 characters.
BODY_MAX_CHARS = 65000
# Fresh read: a conditional request that matches nothing, so GitHub answers in full.
FRESH = '"loom-status-fresh"'


class OwnBody(dict):
    """The body of a PATCH that writes the status section itself, so the
    client does not graft the section it just read over it."""


def is_status(body: Any) -> bool:
    return str(body or "").lstrip().startswith(MARKER)


def parse(body: str) -> List[Tuple[str, str]]:
    """(UTC time, event text) for each event of a status comment, newest
    first as written. A continuation line belongs to the event above it."""
    events: List[Tuple[str, List[str]]] = []
    for line in str(body or "").splitlines():
        match = _EVENT_RE.match(line)
        if match:
            events.append((match.group(1), [match.group(2)]))
        elif events and line.startswith(_CONT):
            events[-1][1].append(line[len(_CONT):])
    return [(at, "\n".join(lines)) for at, lines in events]


_TRUNCATED = " ... [truncated]"


def _event_block(at: str, text: str) -> List[str]:
    first, *rest = str(text).splitlines() or [""]
    return ["- %s %s" % (at, first)] + [_CONT + x for x in rest]


def _truncation_notice(dropped: int) -> str:
    noun = "event" if dropped == 1 else "events"
    return "Older status %s truncated (%d omitted to fit size limit)." % (noun, dropped)


def _clamp_block(at: str, text: str, budget: int) -> List[str]:
    """Clamp one oversized event so its lines fit within `budget` characters
    (including trailing newlines) while preserving _EVENT_RE / _CONT structure."""
    if budget <= 0:
        return []
    block = _event_block(at, text)
    prefix = "- %s " % at
    out: List[str] = []
    used = 0
    for line in block:
        need = len(line) + 1
        if used + need > budget:
            break
        out.append(line)
        used += need
    room = budget - used - 1
    min_prefix = prefix if not out else _CONT
    if len(out) < len(block) and block and room >= len(min_prefix) + len(_TRUNCATED):
        out.append(block[len(out)][:room - len(_TRUNCATED)] + _TRUNCATED)
        return out
    while out:
        last = out.pop()
        used -= len(last) + 1
        last_min = prefix if not out else _CONT
        room = budget - used - 1
        if room >= len(last_min) + len(_TRUNCATED):
            out.append(last[:room - len(_TRUNCATED)] + _TRUNCATED)
            return out
    return [block[0][:max(0, budget - 1)]] if budget > 1 else []


def _flatten_blocks(kept: List[Tuple[List[str], int]]) -> List[str]:
    lines: List[str] = []
    for block, _ in kept:
        lines.extend(block)
    return lines


def _clamp_first_event(events: List[Tuple[str, str]],
                       budget: int) -> Tuple[List[str], int]:
    """Clamp the newest event into `budget` alongside any older-event notice."""
    older = len(events) - 1
    notice = _truncation_notice(older) if older else ""
    notice_cost = (len(notice) + 1) if notice else 0
    clamped = _clamp_block(events[0][0], events[0][1], budget - notice_cost)
    if not clamped:
        return [], 0
    return clamped + ([notice] if notice else []), 1


def _pack_events(events: List[Tuple[str, str]], budget: int,
                 clamp_first: bool = False) -> Tuple[List[str], int]:
    """Pack newest-first events into `budget` characters, appending an ASCII
    truncation notice when older events are dropped. Returns (lines, kept)."""
    if not events:
        return [], 0
    kept: List[Tuple[List[str], int]] = []
    used = 0
    for at, text in events:
        block = _event_block(at, text)
        cost = sum(len(x) + 1 for x in block)
        if used + cost > budget:
            break
        kept.append((block, cost))
        used += cost
    dropped = len(events) - len(kept)
    if not dropped:
        return _flatten_blocks(kept), len(kept)
    while kept and used + len(_truncation_notice(dropped)) + 1 > budget:
        _, cost = kept.pop()
        used -= cost
        dropped += 1
    if not kept:
        return _clamp_first_event(events, budget) if clamp_first else ([], 0)
    lines = _flatten_blocks(kept)
    lines.append(_truncation_notice(dropped))
    return lines, len(kept)


def merge_events(*groups: Iterable[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Combine event sequences in order, deduplicating by (timestamp, text)."""
    seen = set()
    merged: List[Tuple[str, str]] = []
    for group in groups:
        for at, text in group:
            key = (at, text)
            if key not in seen:
                seen.add(key)
                merged.append(key)
    return merged


def render(events: List[Tuple[str, str]]) -> str:
    """The comment body for events, newest first, dropping the oldest past
    MAX_CHARS with a truncation notice and clamping an oversized newest event."""
    header = [MARKER, HEAD, ""]
    budget = MAX_CHARS - sum(len(x) + 1 for x in header)
    packed, _ = _pack_events(events, budget, clamp_first=True)
    return "\n".join(header + packed) + "\n"


def _author(comment: Dict[str, Any]) -> str:
    user = comment.get("user")
    return str(user.get("login") or "").lower() if isinstance(user, dict) else ""


def expand(items: Any, authors: Iterable[str] = ()) -> Any:
    """An issue-comment list with each status comment written by one of
    `authors` replaced by one pseudo-comment per event (its body the event's
    text, its created_at and updated_at the event's time, everything else the
    comment's), sorted by time when any was expanded. A status-looking comment
    by anyone else stays one opaque comment: its event times are its own
    words, and expanding them would let a stranger forge when a claim or a
    retry happened. Any other value passes through unchanged."""
    allowed = {a.lower() for a in authors if a}
    if not allowed or not isinstance(items, list) or not any(
            isinstance(c, dict) and is_status(c.get("body")) and _author(c) in allowed
            for c in items):
        return items
    out: List[Any] = []
    for comment in items:
        if not (isinstance(comment, dict) and is_status(comment.get("body"))
                and _author(comment) in allowed):
            out.append(comment)
            continue
        for at, text in reversed(parse(str(comment.get("body") or ""))):
            item: Dict[str, Any] = dict(comment)
            item.update(body=text, created_at=at, updated_at=at)
            item[EXPANDED] = True
            out.append(item)
    return resort(out)


def resort(items: List[Any]) -> List[Any]:
    """The list sorted by created_at when it holds expanded events (a
    stable sort, so comments at the same second keep their order)."""
    if not any(isinstance(c, dict) and c.get(EXPANDED) for c in items):
        return items
    return sorted(items, key=lambda c: str(c.get("created_at") or "") if isinstance(c, dict) else "")


def _utc(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _login(comment: Any) -> str:
    user = comment.get("user") if isinstance(comment, dict) else None
    return str((user or {}).get("login") or "").lower() if isinstance(user, dict) else ""


def logins(gh: Any, trusted: Iterable[str] = ()) -> set:
    """Who may write status events this client edits: the trusted logins and
    this client's own App login."""
    allowed = {str(t).lower() for t in trusted if t}
    own = getattr(gh, "_status_logins", None)
    if callable(own):
        allowed |= {str(t).lower() for t in own()}
    return allowed


def find(gh: Any, repo: str, number: int,
         trusted: Iterable[str] = ()) -> Optional[Tuple[int, List[Tuple[str, str]]]]:
    """(id, events newest first) of the ticket's status comment, the first
    one by a trusted login or this client's own (its App bot login); None
    when it has none yet, and None when no login is allowed: a writer with
    the right to edit any comment must never take a stranger's look-alike as
    its own (security review, 2026-10-18). The list may come back expanded
    (the GitHub client expands status comments) or raw; both name the
    comment's id and author."""
    allowed = logins(gh, trusted)
    if not allowed:
        return None
    items = gh.paginate("/repos/%s/issues/%d/comments" % (repo, number))
    events: dict = {}
    order: List[int] = []
    for comment in items if isinstance(items, list) else []:
        if not isinstance(comment, dict) or _login(comment) not in allowed:
            continue
        ident = comment.get("id")
        if not isinstance(ident, int) or isinstance(ident, bool) or comment.get(FROM_BODY):
            continue
        if is_status(comment.get("body")):
            events.setdefault(ident, []).extend(parse(str(comment.get("body") or "")))
        elif comment.get(EXPANDED):
            events.setdefault(ident, []).append(
                (str(comment.get("created_at") or ""), str(comment.get("body") or "")))
        else:
            continue
        if ident not in order:
            order.append(ident)
    if not order:
        return None
    first = order[0]
    return first, sorted(events[first], key=lambda e: e[0], reverse=True)


def add(gh: Any, repo: str, number: int, text: str, now: float,
        trusted: Iterable[str] = ()) -> None:
    """Put one routine event at the top of the ticket's status: edit its
    status comment in place when it has one, else add it to the status section
    of the issue body (a client that reads that back, loom#1341), else post the
    comment the first time (migrating any trusted body events and stripping the
    old body section)."""
    at = _utc(now)
    found = find(gh, repo, number, trusted)
    if found is None:
        allowed = logins(gh, trusted)
        written, migrated = _add_to_body(gh, repo, number, at, text, allowed)
        if written:
            return
        merged = merge_events([(at, text)], migrated)
        notify.post(gh, repo, number, render(merged), notify.STATUS)
        if migrated:
            _strip_body_section(gh, repo, number, allowed)
        return
    ident, events = found
    gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, ident),
            {"body": render(merge_events([(at, text)], events))})


BODY_TRIES = 3


def _add_to_body(gh: Any, repo: str, number: int, at: str, text: str,
                 allowed: set) -> Tuple[bool, List[Tuple[str, str]]]:
    """Add the event to the issue body's status section; returns (written,
    migrated_events). When written is False (the client does not read the
    section back, a login of ours did not write the issue, the section does not
    fit, or the body kept changing under the write), the caller posts a comment
    instead and migrates any trusted body events returned here.

    A body edit sends no email. GitHub has no conditional write for an issue,
    so the body is read in full, the section merged in, and the body read again
    just before the write: if it moved meanwhile the merge starts over, and
    after BODY_TRIES moves the event goes to a comment rather than risk
    overwriting an edit made at the same time. Only a write within one request
    of the second read can still lose to an edit."""
    if not getattr(gh, "status_in_body", False) or not allowed:
        return False, []
    path = "/repos/%s/issues/%d" % (repo, number)
    migrated: List[Tuple[str, str]] = []
    for _ in range(BODY_TRIES):
        issue = gh.rest("GET", path, etag=FRESH).data
        if not _ours(issue, allowed):
            return False, []
        body = str(issue.get("body") or "")
        migrated = body_events(body)
        try:
            new = with_body_events(body, merge_events([(at, text)], migrated))
        except ValueError:
            return False, migrated
        again = gh.rest("GET", path, etag=FRESH).data
        if not _ours(again, allowed):
            return False, []
        again_body = str(again.get("body") or "")
        if again_body != body:
            migrated = body_events(again_body)
            continue
        gh.rest("PATCH", path, OwnBody(body=new))
        return True, []
    return False, migrated


def _strip_body_section(gh: Any, repo: str, number: int, allowed: set) -> bool:
    """Strip the old status section from the issue body after migrating its
    events to a status comment. Uses the same double-read check as
    _add_to_body and aborts rather than overwriting a concurrent edit."""
    if not getattr(gh, "status_in_body", False) or not allowed:
        return False
    path = "/repos/%s/issues/%d" % (repo, number)
    for _ in range(BODY_TRIES):
        issue = gh.rest("GET", path, etag=FRESH).data
        if not _ours(issue, allowed):
            return False
        body = str(issue.get("body") or "")
        if not body_events(body):
            return True
        cleaned = strip_body(body)
        again = gh.rest("GET", path, etag=FRESH).data
        if not _ours(again, allowed):
            return False
        if str(again.get("body") or "") != body:
            continue
        gh.rest("PATCH", path, OwnBody(body=cleaned))
        return True
    return False


def _ours(issue: Any, allowed: set) -> bool:
    """Whether issue is an issue (not a pull request) one of ours wrote."""
    return (isinstance(issue, dict) and "pull_request" not in issue
            and isinstance(issue.get("body") or "", str) and _login(issue) in allowed)


# -- the section in an issue body (loom#1341) ---------------------------------

def _section(body: Any) -> Optional["re.Match[str]"]:
    matches = list(_SECTION_RE.finditer(str(body or "").replace("\r\n", "\n")))
    return matches[-1] if matches else None


def body_events(body: Any) -> List[Tuple[str, str]]:
    """(UTC time, event text) for each event in the issue body's status
    section, newest first as written; empty when the body has none."""
    found = _section(body)
    return parse(found.group(1)) if found else []


def strip_body(body: Any) -> str:
    """The issue body without its status section (unchanged when it has none)."""
    text = str(body or "").replace("\r\n", "\n")
    found = _section(text)
    if not found:
        return str(body or "")
    parts = (text[:found.start()].strip("\n"), text[found.end():].strip("\n"))
    return "\n\n".join(x for x in parts if x)


def with_body_events(body: Any, events: List[Tuple[str, str]]) -> str:
    """The issue body with its status section replaced by events (newest
    first) at the end, dropping the oldest events past BODY_MAX_CHARS with a
    truncation notice. Raises ValueError when not even the newest fits."""
    base = strip_body(body)
    prefix = base + "\n\n" if base.strip() else ""
    header = [BODY_BEGIN, "---", "", BODY_HEAD, ""]
    overhead = len(prefix) + sum(len(x) + 1 for x in header) + len(BODY_END) + 1
    packed, kept = _pack_events(events, BODY_MAX_CHARS - overhead, clamp_first=False)
    if events and not kept:
        raise ValueError("the status section does not fit in the issue body")
    return prefix + "\n".join(header + packed + [BODY_END]) + "\n"
