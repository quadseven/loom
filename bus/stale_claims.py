"""Release another operator's claim once its claimer has left the issue alone.

An issue labelled claim:<login>, or assigned to that login, belongs to that
operator's Loom (tickets.owned_elsewhere), and this Loom never touches it. A
claim nobody works held its issue forever: the operator asked for claims left
idle to come back to this Loom (2026-10-21). The station's
release_stale_claims step reads each such open issue at most once an hour.
When neither the claim nor anything its claimer did on the issue (a comment, a
label, an assignment, a reference from their pull request) is newer than
LOOM_CLAIM_IDLE_HOURS (default 24; 0 turns the step off), and no open pull
request of theirs names the issue, the station removes the claim label and
unassigns the claimer. A label removal and an unassignment send no email; the
issue's timeline records who released it. The issue is then this Loom's
backlog like any other.

The same step lapses this Loom's own claim the same way (loom#1217). A ticket
carrying this Loom's claim:<login> label and a Loom label (loom:*, wait:*,
needs-brain) that has had no event on its timeline, no run (loom:running), and
no open pull request updated within LOOM_CLAIM_IDLE_HOURS loses the claim
label, and this operator's assignment, with a status note naming why. A claim
no lane works locked every other operator's Loom out of the ticket while its
claimer waited on a model limit or a brain.

Timeline events made by this Loom's own App logins do not count as activity
for that lapse: the station relabels a waiting ticket every few hours, and a
ticket that moves between lanes and the brain never looked idle (loom#1393).
The claim is also dropped the moment its run ends or its ticket closes
(without_own_claim): it marks a run in progress, not a ticket's whole life.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

from . import human_claims

CLAIM_PREFIX = "claim:"
# Outside work under the Overflow ledger. A person's claim, not an engine's: it
# never expires, nothing removes it, and every path that briefs, escalates or
# moves a ticket skips it (tickets.owned_elsewhere). Here, not in bus/labels.py,
# because that module imports the GitHub client, which imports bus/tickets.py.
OVERFLOW_CLAIM = "claim:overflow"
IDLE_HOURS = 24
EVERY = 3600
PER_RUN = 20
STATE_FILE = "stale-claims.json"


def outside_hold(issue: Dict[str, Any]) -> Optional[str]:
    """The label that keeps this Loom off an issue offered to outside work:
    claim:overflow, or an `overflow:` price with no `overflow paid:` label yet."""
    names = [str(x.get("name") if isinstance(x, dict) else x or "").lower()
             for x in issue.get("labels") or []]
    if OVERFLOW_CLAIM in names:
        return OVERFLOW_CLAIM
    if any(n.startswith("overflow paid:") for n in names):
        return None
    return next((n for n in names if n.startswith("overflow:")), None)


def idle_hours(raw: str) -> int:
    """LOOM_CLAIM_IDLE_HOURS: whole hours; 0 is off; anything else is the
    default."""
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else IDLE_HOURS


def _login(value: Any) -> str:
    return str(value.get("login") or "").lower() if isinstance(value, dict) else ""


def _stamp(value: Any) -> Optional[float]:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _touched_by(event: Dict[str, Any], login: str) -> bool:
    """The claimer acted in this timeline event: wrote it, or referenced the
    issue from an issue or pull request they wrote."""
    if login in (_login(event.get("actor")), _login(event.get("user"))):
        return True
    source = (event.get("source") or {}).get("issue") if isinstance(event.get("source"), dict) else None
    return isinstance(source, dict) and _login(source.get("user")) == login


def _open_pull_of(event: Dict[str, Any], login: str) -> bool:
    """An open pull request by the claimer references the issue."""
    source = (event.get("source") or {}).get("issue") if isinstance(event.get("source"), dict) else None
    return (event.get("event") == "cross-referenced" and isinstance(source, dict)
            and "pull_request" in source and source.get("state") == "open"
            and _login(source.get("user")) == login)


def _event_at(event: Dict[str, Any]) -> Optional[float]:
    """The latest moment an event shows: a comment edited in place counts at its
    edit (loom#3851, one status comment per agent per ticket), anything else at
    its creation. None when neither stamp reads."""
    known = [t for t in (_stamp(event.get("created_at")), _stamp(event.get("updated_at")))
             if t is not None]
    return max(known) if known else None


def last_touch(timeline: Iterable[Any], login: str) -> Optional[float]:
    """When the claimer last acted on the issue, None when never."""
    login = login.lower()
    times = [_event_at(e) for e in timeline
             if isinstance(e, dict) and _touched_by(e, login)]
    known = [t for t in times if t is not None]
    return max(known) if known else None


def _claimed_at(timeline: Iterable[Dict[str, Any]], label: str) -> Optional[float]:
    """When the claim label was last put on, by anyone."""
    times = [_stamp(e.get("created_at")) for e in timeline
             if e.get("event") == "labeled" and label
             and str((e.get("label") or {}).get("name") or "").lower() == label.lower()]
    known = [t for t in times if t is not None]
    return max(known) if known else None


def stale(issue: Dict[str, Any], timeline: Iterable[Any], login: str, label: str,
          now: float, idle_seconds: float) -> bool:
    """The claim is idle: no act of the claimer's on the issue, the claim
    label's last putting-on, nor the issue's creation is within idle_seconds,
    and no open pull request of theirs names it. A person's session's claim
    (bus/human_claims.py: an assignment or its claim comment) is never
    stale."""
    events = [e for e in timeline if isinstance(e, dict)]
    if human_claims.holder(issue, events):
        return False
    if any(_open_pull_of(e, login.lower()) for e in events):
        return False
    newest = [t for t in (last_touch(events, login), _claimed_at(events, label),
                          _stamp(issue.get("created_at"))) if t is not None]
    return bool(newest) and now - max(newest) >= idle_seconds


def claimers(issue: Dict[str, Any], ours: Iterable[str],
             operators: Iterable[str] = ()) -> Dict[str, str]:
    """{login: the claim label naming it, or "" when only assigned} for each
    other operator who owns the issue: a `claim:<login>` label not ours, or an
    assignment to one of `operators` (LOOM_TRUSTED_BRIEFERS) or to a login a
    claim label names. Empty when the issue is also assigned to anyone else:
    a person this Loom knows nothing of owns it, and it is never released.
    Empty under outside_hold too: no claim on a held issue is released. Empty
    on an issue assigned to a person's session's claim login
    (bus/human_claims.py): that login is never unassigned."""
    if outside_hold(issue) or human_claims.assigned(issue):
        return {}
    mine = {x.lower() for x in ours}
    known = {x.lower() for x in operators}
    found: Dict[str, str] = {}
    for label in issue.get("labels") or []:
        name = str(label.get("name") or "") if isinstance(label, dict) else ""
        if name.lower().startswith(CLAIM_PREFIX):
            login = name[len(CLAIM_PREFIX):].strip().lower()
            if login and login not in mine:
                found[login] = name
    for person in issue.get("assignees") or []:
        login = _login(person)
        if not login or login in mine:
            continue
        if login not in known and login not in found:
            return {}
        found.setdefault(login, "")
    return found


def without_own_claim(names: Iterable[str], ours: Iterable[str]) -> list:
    """`names` without any claim:<login> label naming one of `ours` (this
    Loom's own logins). A claim:<login> label of another login stays: it is
    that operator's, and this Loom never touches it."""
    mine = {x.lower() for x in ours}
    return [n for n in names
            if not (str(n).lower().startswith(CLAIM_PREFIX)
                    and str(n)[len(CLAIM_PREFIX):].strip().lower() in mine)]


def claim_labels_not_ours(names: Iterable[str], ours: Iterable[str]) -> list:
    """The claim:<login> labels in `names` that name none of `ours`: another
    login's claim, which this Loom never takes for its own."""
    kept = without_own_claim(names, ours)
    return [n for n in kept if str(n).lower().startswith(CLAIM_PREFIX)]


def own_claims(issue: Dict[str, Any], ours: Iterable[str]) -> Dict[str, str]:
    """{login: the claim label naming it} for each claim:<login> label on the
    issue naming one of `ours` (this Loom's own logins). Empty on outside
    work: the lapse step takes nothing off a ticket someone outside holds."""
    mine = {x.lower() for x in ours}
    if outside_hold(issue) or any(
            login and login not in mine and not login.endswith("[bot]")
            for login in (_login(x) for x in issue.get("assignees") or [])):
        return {}
    found: Dict[str, str] = {}
    for label in issue.get("labels") or []:
        name = str(label.get("name") or "") if isinstance(label, dict) else ""
        if name.lower().startswith(CLAIM_PREFIX):
            login = name[len(CLAIM_PREFIX):].strip().lower()
            if login in mine:
                found[login] = name
    return found


def loom_managed(issue: Dict[str, Any]) -> bool:
    """The issue carries a label the Loom puts on its tickets (loom:*, wait:*,
    needs-brain). A claim with none is an operator's own session's, which the
    claimed-issue settle (bus/claimed.py) handles; it never lapses here."""
    names = [str(x.get("name") or "").lower() for x in issue.get("labels") or []
             if isinstance(x, dict)]
    return any(n.startswith(("loom:", "wait:")) or n == "needs-brain" for n in names)


def running(issue: Dict[str, Any]) -> bool:
    """A lane run for the issue is in progress."""
    return any(isinstance(x, dict) and str(x.get("name") or "").lower() == "loom:running"
               for x in issue.get("labels") or [])


def _made_by(event: Dict[str, Any], logins: Iterable[str]) -> bool:
    """A timeline event one of `logins` made (its actor, or the author of a
    comment)."""
    mine = {x.lower() for x in logins}
    return bool(mine) and (_login(event.get("actor")) in mine or _login(event.get("user")) in mine)


def lapsed(issue: Dict[str, Any], timeline: Iterable[Any], pull_updates: Iterable[Any],
           label: str, now: float, idle_seconds: float,
           own_apps: Iterable[str] = ()) -> bool:
    """This Loom's own claim is not being worked: the issue is Loom-managed
    and no run is in progress, and nothing on its timeline (any event, the
    claim label's last putting-on among them), no open pull request naming
    it (`pull_updates`: their updated_at stamps) and not its creation is
    within idle_seconds. Events made by `own_apps` (this Loom's App logins)
    are not activity, except the claim label's own putting-on: the station's
    relabels of a waiting ticket kept a claim alive for days (loom#1393)."""
    if not loom_managed(issue) or running(issue):
        return False
    events = [e for e in timeline if isinstance(e, dict)]
    seen = [_event_at(e) for e in events if not _made_by(e, own_apps)]
    seen += [_stamp(x) for x in pull_updates]
    seen += [_claimed_at(events, label), _stamp(issue.get("created_at"))]
    known = [t for t in seen if t is not None]
    return bool(known) and now - max(known) >= idle_seconds
