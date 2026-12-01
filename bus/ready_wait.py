"""Approved lane pull requests that wait to merge (loom#3534).

On 2026-11-24, 13 lane pull requests were approved, green and mergeable,
some for days, and nothing counted them. The factory now lands an ordinary
one itself (Factory._land), so one of those left waiting past WAIT_AGE is a
fault the dashboard shows. A pull request held for a person is a different
count: Loom never merges it on its own and is not meant to (docs/MUSE.md,
Merge by change class and Merge by risk tier):

- a class:sensitive pull request (the security tier, outside
  LOOM_AUTO_MERGE_TIERS by default);
- one that it or its ticket declares operator steps before merge for
  (bus/operator_hold.py);
- one whose ticket waits on a person or the brain (needs-brain, loom:human,
  needs:human, needs:<login>): the factory's operator and risk holds put
  the ticket there with one ask.

This module only counts. It merges nothing, and a pull request it reads as
approved is not thereby mergeable: the merge gate (bus/brain.py merge) reads
much more. "Approved" here is narrower than the gate, never wider: the review
check (LOOM_REVIEW_CHECK) concluded success on the head commit with no
partial or degraded result (neutral is not success), and every other check
run on the head completed green. The wait is counted from that review
check's completion on the head, so a station restart does not reset it and a
new head starts it over.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import labels, operator_hold

# An approved pull request waiting this long counts (the ticket's 2 hours).
WAIT_AGE = 2 * 3600
# The two counts: one Loom should have landed, and one only a person merges.
LAND, PERSON = "land", "person"
# Conclusions of a check other than the review check that read as green
# (as bus/factory.py GREEN).
GREEN = ("success", "neutral", "skipped")
# A ticket label that holds the merge for a person or the brain.
HOLD_LABEL = "needs-brain"
SENSITIVE_LABEL = "class:sensitive"
# A ticket whose work already merged: its open lane pull request is a
# leftover to close, not one Loom should land.
DONE_STATES = {"loom:merged", "loom:shipped", "loom:verified"}


def _ts(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _names(item: Optional[Mapping[str, Any]]) -> List[str]:
    return [str(x.get("name") if isinstance(x, dict) else x)
            for x in (item or {}).get("labels") or []]


def _partial(run: Mapping[str, Any]) -> bool:
    # Imported here: bus.factory imports this module.
    from .factory import degraded_review
    output = run.get("output") if isinstance(run.get("output"), dict) else {}
    return degraded_review(str(output.get("title") or ""), str(output.get("summary") or ""))


def approved_at(runs: Sequence[Mapping[str, Any]], check: str) -> float:
    """When the head was approved: the completion time of the review check
    `check` that concluded success on it, with no partial or degraded
    output, while every other check run on the head completed green. 0.0
    when it was not: no review check, a neutral, failed, partial or running
    one, or any other check not green."""
    review = [r for r in runs if isinstance(r, dict) and r.get("name") == check]
    if len(review) != 1:
        return 0.0
    run = review[0]
    if (run.get("status") != "completed" or run.get("conclusion") != "success"
            or _partial(run)):
        return 0.0
    for other in runs:
        if not isinstance(other, dict) or other is run:
            continue
        if other.get("status") != "completed" or other.get("conclusion") not in GREEN:
            return 0.0
    return _ts(run.get("completed_at"))


def held_for(pr: Mapping[str, Any], ticket: Optional[Mapping[str, Any]]) -> str:
    """Why only a person (or the brain) may merge this pull request, or ""
    when Loom lands it itself."""
    if SENSITIVE_LABEL in _names(pr):
        return "a sensitive change"
    if operator_hold.operator_steps(str(pr.get("body") or ""),
                                    str((ticket or {}).get("body") or "")):
        return "it declares operator steps before merge"
    names = _names(ticket)
    if HOLD_LABEL in names or labels.waiting_on_person(names):
        return "its ticket waits on a person"
    return ""


def kind(pr: Mapping[str, Any], ticket: Optional[Mapping[str, Any]],
         runs: Sequence[Mapping[str, Any]], check: str, now: float) -> str:
    """LAND or PERSON for an approved pull request that has waited WAIT_AGE
    or longer since its approval; "" for any other (not approved, younger,
    or approved at an unknown time)."""
    since = approved_at(runs, check)
    if not since or now - since < WAIT_AGE:
        return ""
    if set(_names(ticket)) & DONE_STATES:
        return ""  # a leftover: another pull request already merged the work
    return PERSON if held_for(pr, ticket) else LAND


def counts() -> Dict[str, int]:
    """A repo's counts of approved pull requests past WAIT_AGE."""
    return {LAND: 0, PERSON: 0}


def tally(items: Iterable[Tuple[Mapping[str, Any], Optional[Mapping[str, Any]],
                                Sequence[Mapping[str, Any]]]],
          check: str, now: float) -> Dict[str, int]:
    """One repo's counts from (pull request, ticket, head check runs)."""
    out = counts()
    for pr, ticket, runs in items:
        found = kind(pr, ticket, runs, check, now)
        if found:
            out[found] += 1
    return out
