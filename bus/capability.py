"""Standing capability issues: one issue per missing capability (loom#3858).

A hand-off is a blocked task: a lane or a brain could not do something and
asks for it. A hand-off body names what it could not do on a `Capability:`
line, and bus/friction.py's fingerprint gives that line a stable key: the
same capability written a little differently shares one key. A hand-off
whose key matches an open standing issue attaches to it as a blocked task
instead of filing a new ticket, so a burst of six hand-offs for one missing
access profile reads as one need with six tasks, not six tickets that each
email the operator.

A standing issue carries its key as `<!-- loom:capability key=... -->` in
its body, lists each blocked task as a `- [ ]` line under `## Blocked
tasks`, and names the blocked item's ticket as a `Blocked item reference:`
line. When the capability lands and the standing issue closes, requeue
hands back every task and reference it still lists, so no blocked task is
lost with it.

This module decides what to write; the caller writes it: the lane that
files a hand-off, and whoever closes the standing issue.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from .friction import fingerprint, jaccard, words

# The key is the head of the fingerprint: long enough that two capabilities do
# not collide by accident, short enough to read inside a body.
KEY_LEN = 16
MARKER = "<!-- loom:capability key=%s -->"
MARKER_RE = re.compile(r"<!-- loom:capability key=([0-9a-f]{%d}) -->" % KEY_LEN)
# A hand-off body's line, bulleted or not: "Capability: grant the App a token".
_LINE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?Capability:[ \t]*(\S.*?)[ \t]*$", re.I | re.M)
TASK_HEADING = "## Blocked tasks"
_TASK_SECTION = re.compile(r"^%s[ \t]*$" % re.escape(TASK_HEADING), re.M)
# The next level-two heading ends the section; a deeper heading stays inside it.
_NEXT_HEADING = re.compile(r"^##(?!#)", re.M)
_TASK = re.compile(r"^[ \t]*- \[( |x|X)\] (\S.*?)[ \t]*$", re.M)
REFERENCE = "Blocked item reference: %s"
_REFERENCE = re.compile(r"^[ \t]*Blocked item reference:[ \t]*(\S.*?)[ \t]*$", re.M)
# Two tasks whose topic words overlap this much say the same thing.
SIMILAR = 0.6


def key(text: str) -> str:
    """The stable key of a capability: the same words in any order and case
    share it, as two hand-offs for one missing capability should."""
    return fingerprint(text)[1][:KEY_LEN]


def marker(found_key: str) -> str:
    """The line that ties a standing issue to its capability key."""
    return MARKER % found_key


def named(body: str) -> Tuple[str, str]:
    """(the capability a hand-off body names, its key); ("", "") when none."""
    found = _LINE.search(str(body or ""))
    if not found:
        return "", ""
    text = " ".join(found.group(1).split())
    return text, key(text)


def key_of(body: str) -> str:
    """The capability key a body carries: its marker's, else its
    `Capability:` line's, else ""."""
    found = MARKER_RE.search(str(body or ""))
    return found.group(1) if found else named(body)[1]


def task(text: str) -> str:
    """One blocked task as the checkbox line a standing issue lists."""
    return "- [ ] " + " ".join(str(text or "").split())


def _blocked_section(body: str) -> str:
    """The blocked-tasks section of a body, through the next level-two
    heading; "" when the body has no such section."""
    found = _TASK_SECTION.search(body)
    if not found:
        return ""
    rest = body[found.end():]
    following = _NEXT_HEADING.search(rest)
    return rest[:following.start()] if following else rest


def tasks(body: str, open_only: bool = True) -> List[str]:
    """The blocked tasks a body lists under its blocked-tasks section, in
    order: only unchecked ones by default (what still waits), every box
    with open_only False. Checkboxes elsewhere, such as acceptance
    criteria, are not blocked tasks, and a body with no section lists
    none."""
    section = _blocked_section(str(body or ""))
    return [found.group(2) for found in _TASK.finditer(section)
            if not open_only or found.group(1) == " "]


def references(body: str) -> List[str]:
    """Every blocked item reference a body names, in order."""
    return _REFERENCE.findall(str(body or ""))


def _listed(body: str, line: str) -> str:
    """`body` with `line` added under its blocked-tasks section: after the
    section's last task, or right under the heading when it lists none yet.
    A body with no section gets one."""
    found = _TASK_SECTION.search(body)
    if not found:
        return body.rstrip("\n") + "\n\n" + TASK_HEADING + "\n\n" + line + "\n"
    head, tail = body[:found.end()], body[found.end():]
    lines = tail.split("\n")
    last = None
    for index, old in enumerate(lines):
        if old.startswith("#"):
            break
        if _TASK.match(old):
            last = index
    at = last + 1 if last is not None else (2 if lines[:2] == ["", ""] else 1)
    lines.insert(at, line)
    return head + "\n".join(lines)


def attach(body: str, text: str, ref: str = "") -> Tuple[str, bool]:
    """(body, added): `body` with blocked task `text` listed once and its
    ticket `ref` named once. A task already listed, by the same words or at
    SIMILAR overlap, is not listed again, so a replayed hand-off adds
    nothing."""
    body = str(body or "")
    want = " ".join(str(text or "").split())
    added = False
    listed = tasks(body, open_only=False)
    same = any(" ".join(old.lower().split()) == want.lower() for old in listed) \
        or any(jaccard(words(old), words(want)) >= SIMILAR for old in listed)
    if want and not same:
        body = _listed(body, task(want))
        added = True
    if ref and ref not in references(body):
        body = body.rstrip("\n") + "\n\n" + REFERENCE % ref + "\n"
    return body, added


def new_body(what: str, found_key: str, text: str, ref: str = "") -> str:
    """The body of a new standing issue: its key, what is missing, and the
    first blocked task."""
    lines = [marker(found_key), "", "Missing capability: %s" % what, "",
             "Hand-offs naming this capability attach here as blocked tasks, so one "
             "burst reads as one need. When it closes, each blocked task re-queues.",
             "", TASK_HEADING, "", task(text)]
    if ref:
        lines += ["", REFERENCE % ref]
    return "\n".join(lines) + "\n"


def standing(issues: Iterable[Dict[str, Any]], found_key: str) -> Optional[Dict[str, Any]]:
    """The open standing issue for a key, or None. A pull request is never
    one, and a closed issue stops holding the key: its tasks were requeued."""
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("pull_request") \
                or issue.get("state", "open") != "open":
            continue
        if key_of(str(issue.get("body") or "")) == found_key:
            return issue
    return None


class Plan(NamedTuple):
    """The one write a hand-off needs."""
    key: str
    capability: str
    issue: Optional[int]  # the standing issue to attach to; None files a new one
    body: str             # the body to write
    task: str             # the task line added, "" when it was already listed


def plan(issues: Sequence[Dict[str, Any]], handoff_body: str, text: str,
         ref: str = "") -> Plan:
    """The write one hand-off needs: attach it to the open standing issue for
    its capability, or file one with it as the first task. A hand-off naming
    no capability gets Plan("", "", None, "", ""): it files as before."""
    what, found_key = named(handoff_body)
    if not found_key:
        return Plan("", "", None, "", "")
    issue = standing(issues, found_key)
    if issue is not None:
        body, added = attach(str(issue.get("body") or ""), text, ref)
        return Plan(found_key, what, int(issue.get("number") or 0), body,
                    task(text) if added else "")
    return Plan(found_key, what, None, new_body(what, found_key, text, ref), task(text))


def requeue(body: str) -> List[str]:
    """What a closing standing issue hands back: every unchecked task and
    every blocked item reference it still lists, in order, once each."""
    found = tasks(body) + references(body)
    return list(dict.fromkeys(found))


def rollup(issues: Iterable[Dict[str, Any]]) -> List[Tuple[str, List[int]]]:
    """Open standing issues grouped by capability key, the most issues first:
    a needs-human count read as a capability list instead of a task list."""
    grouped: Dict[str, List[int]] = {}
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("pull_request") \
                or issue.get("state", "open") != "open":
            continue
        found_key = key_of(str(issue.get("body") or ""))
        if found_key:
            grouped.setdefault(found_key, []).append(int(issue.get("number") or 0))
    return sorted(grouped.items(), key=lambda pair: (-len(pair[1]), pair[0]))
