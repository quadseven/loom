"""The journal and report comment formats from docs/BRAIN.md."""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import (Any, Callable, Collection, Dict, Iterable, Mapping, Optional, Sequence, Set,
                    Tuple, Union)

from . import answer as _answer
from . import decision_claim as _decision_claim
from . import handoff
from . import journal_check
from . import notify as _notify
from . import quiet as _quiet
from . import text as _text
from . import usage
from .github import GitHub
from .handoff import (EARLIER_CLOSE, EARLIER_OPEN, JOURNAL_MARKER as _MARKER, _TICK,
                      journal_holder, split_journal)

JOURNAL_MARKER = "<!-- loom:journal v1 -->"
REPORT_MARKER = "<!-- loom:report v1 -->"
# The brain's answer to an operator note; the station sends it to the
# Discord message it names (docs/LANES.md, "Talking to the brain").
REPLY_RE = re.compile(r"<!-- loom:reply v1 discord=([0-9]{1,20}) -->")
# Two loom:report comments on one goal home closer than this are one too many
# (the report-cadence invariant). The station's standup goes out as the Loom
# App once a goal's report is 1 hour 45 minutes old; a brain that trusted only
# the operator's login then posted its own report 7 to 70 minutes later, and
# thirteen invariants were filed for it on 2026-10-18.
REPORT_GAP = 90 * 60


# A real goal's report on GitHub (2026-10-25, "info overload"): its first line,
# at most this many lines after it, then "Needs you:" and "Waiting on you:".
# check_report refuses a longer one.
REPORT_LINES_MAX = 5


class ReportTooSoon(ValueError):
    """A report not posted: another went out on the goal home within REPORT_GAP."""


class ReportInvalid(ValueError):
    """A report not posted: its Needs you / Waiting on you lines contradict
    each other (loom#1775)."""


class ReportBacklog(ValueError):
    """A report not posted: the goal home is a per-repo backlog goal, whose
    status is one line in the station's twice-daily digest, never a comment."""


class ReportQuiet(ValueError):
    """A report not posted: the goal is quiet since its last report
    (bus/quiet.py), and its heartbeat is not due or has no report to edit."""


def quiet_message(still: "_quiet.Quiet") -> str:
    return ("quiet since %s: nothing in the goal's scope moved since its last report, so "
            "no report is owed; its heartbeat edits that report in place from %s"
            % (_when(still.since), _when(still.next_heartbeat())))


def _at(value: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def report_hold(comments: Iterable[Tuple[str, Any, Any]], now: datetime,
                trusted: Sequence[str] = ()) -> Optional[Tuple[str, datetime]]:
    """(login, createdAt) of the newest loom:report among (login, createdAt,
    body) comments that is less than REPORT_GAP old at `now`, else None.

    Any GitHub App's report counts (a "<slug>[bot]" login: the Loom App's
    standup, whether or not this brain trusts that login), and so does a
    `trusted` login's. With no trusted logins every author's report counts.
    Only a person outside the trust list is left out, so a stranger's comment
    on a public goal home cannot hold its reports back."""
    allowed = {a.lower() for a in trusted}
    newest: Optional[Tuple[str, datetime]] = None
    for login, created, body in comments:
        when = _at(created)
        name = str(login or "").lower()
        if (when is None or not str(body or "").lstrip().startswith(REPORT_MARKER)
                or (allowed and not name.endswith("[bot]") and name not in allowed)
                or (now - when).total_seconds() >= REPORT_GAP):
            continue
        if newest is None or when > newest[1]:
            newest = (str(login), when)
    return newest


def hold_message(held: Tuple[str, datetime], now: datetime) -> str:
    login, when = held
    return ("%s posted a report on this goal home at %s, %d minutes ago; reports on one "
            "goal home go out at least %d minutes apart, so the next may go out at %s"
            % (login, _when(when), max(0, int((now - when).total_seconds() // 60)),
               REPORT_GAP // 60, _when(when + timedelta(seconds=REPORT_GAP))))


def _when(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _items(value: Union[str, Iterable[str], None]) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        return value.strip() or "none"
    parts = [str(v) for v in value]
    return ", ".join(parts) if parts else "none"


def render_journal(when, holder, shipped, briefed, waiting, asks,
                   requests, minutes, measure=None, backlog=None) -> str:
    head = [JOURNAL_MARKER, "Tick %s, %s" % (_when(when), holder)]
    if measure is not None:
        head.append("- Measure: %s" % _items(measure))
    lines = ["- Shipped: %s" % _items(shipped)]
    if backlog is not None:
        lines.append("- Shipped backlog: %s" % backlog)
    return "\n".join(head + lines + [
        "- Briefed: %s" % _items(briefed),
        "- Waiting: %s" % _items(waiting),
        "- Asks: %s" % _items(asks),
        "- Cost: %s requests, %s minutes" % (requests, minutes),
    ])


def render_report(when, holder, measure, shipped, in_flight, blocked,
                  next_step) -> str:
    return "\n".join([
        REPORT_MARKER,
        "Report %s, %s" % (_when(when), holder),
        "- Measure: %s" % _items(measure),
        "- Shipped: %s" % _items(shipped),
        "- In flight: %s" % _items(in_flight),
        "- Blocked: %s" % _items(blocked),
        "- Next: %s" % _items(next_step),
    ])


def with_tick(text: str, holder: Optional[str], now: Optional[datetime] = None) -> str:
    """A journal with its "Tick <UTC time>, <holder>" line, which is how a
    peer brain tells whose journal it is (handoff.journal_holder). A journal
    without one counts as another brain's, so each brain read its own last
    tick as a peer's and kept itself to resume items for hours (2026-10-16:
    no tick journaled that line, and no brain merged, briefed or triaged).
    With a holder the line is added after the marker when missing; a line
    naming a different holder, or no line and no holder, is refused."""
    found = _TICK.search(text)
    if found:
        if holder is not None and found.group(1) != holder:
            raise ValueError("the journal's Tick line names %s, not %s" % (found.group(1), holder))
        return text
    rest = text[len(JOURNAL_MARKER):].lstrip("\r\n")
    loose = _LOOSE_TICK.match(rest)
    if loose:
        # A tick header the brain wrote by hand ("Tick 2026-10-20 23:07Z,
        # muse") is replaced, never stacked under the canonical line
        # (loom#1241: a project issue, 2026-10-20 23:12Z).
        named = loose.group(1)
        if named and holder is not None and named != holder:
            raise ValueError("the journal's Tick line names %s, not %s" % (named, holder))
        holder = holder if holder is not None else named
        rest = rest[loose.end():].lstrip("\r\n")
    if holder is None:
        raise ValueError("a journal needs the line \"Tick <UTC time>, <holder>\" after the "
                         "marker, or pass --holder to add it (docs/BRAIN.md)")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", holder):
        raise ValueError("holder must be letters, digits, dot, dash or underscore")
    tick = "Tick %s, %s" % (_when(now or datetime.now(timezone.utc)), holder)
    return "%s\n%s\n%s" % (JOURNAL_MARKER, tick, rest)


def with_shipped_backlog(text: str, now: Optional[datetime] = None) -> str:
    """Put the fresh station-stamped shipped count on the current journal tick."""
    if not text.startswith(JOURNAL_MARKER):
        return text
    from . import metrics

    when = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    home = os.environ.get("LOOM_HOME") or os.path.join(os.path.expanduser("~"), "loom")
    row = metrics.read_shipped_row(os.path.join(home, "state", "station"), when.timestamp())
    if row is None:
        value = "not read (no fresh station stamp)"
    elif row["n"] == 0:
        value = "0 waiting"
    else:
        value = "%d waiting, median wait %.1fh" % (row["n"], row["median_h"])
    line = "- Shipped backlog: " + value

    current, marker, earlier = text.partition(EARLIER_OPEN)
    found = re.search(r"(?m)^- Shipped backlog:.*$", current)
    if found:
        current = current[:found.start()] + line + current[found.end():]
    else:
        shipped = re.search(r"(?m)^- Shipped:.*$", current)
        if shipped:
            at = shipped.end()
            current = current[:at] + "\n" + line + current[at:]
        else:
            tick = re.search(r"(?m)^Tick .*?$", current)
            if tick is None:
                return text
            current = current.rstrip("\n") + "\n" + line + "\n"
    return current + (marker + earlier if marker else "")


def _with_fuel(text: str, now: Optional[datetime]) -> str:
    home = os.environ.get("LOOM_HOME") or os.path.join(os.path.expanduser("~"), "loom")
    line = usage.fuel_line(usage.read_snapshot(home), (now or datetime.now(timezone.utc)).timestamp())
    if not line:
        return text
    current, marker, earlier = text.partition(EARLIER_OPEN)
    found = re.search(r"(?m)^- Fuel:.*$", current)
    if found:
        current = current[:found.start()] + line + current[found.end():]
    else:
        current = current.rstrip("\n") + "\n" + line + "\n"
    return current + marker + earlier


# A handoff marker the brain wrote as a list item: GitHub hides the comment
# and shows an empty bullet (loom#3321: seven in one tick).
_MARKER_ITEM = re.compile(r"^[ \t]*[-*+][ \t]+(<!-- loom:(?:done|defer) v1 [^\n]*?-->)[ \t]*(?:\r?\n|$)", re.M)
# A goal-home issue or pull request named in words with a bare number, which
# GitHub does not link. "issue N of another repo" (_public_refs) stays words.
_BARE_REF = re.compile(r"\b(issue|pull request|PR) (\d{1,7})\b(?! of another repo)")


def tidy(text: str) -> str:
    """One journal tick as it should read on GitHub (loom#3321): handoff
    markers written as list items become bare lines after a blank line at
    the end of the tick, where handoff.marks still reads them, and a bare
    "issue N", "pull request N" or "PR N" becomes a #N link. Code spans and
    HTML comments are never rewritten."""
    found = _MARKER_ITEM.findall(text)
    if found:
        text = _MARKER_ITEM.sub("", text)
        text = re.sub(r"\n{3,}", "\n\n", text).rstrip("\n") + "\n\n" + "\n".join(found)
    parts = re.split(r"(`[^`\n]*`|<!--.*?-->)", text, flags=re.S)
    for i in range(0, len(parts), 2):
        parts[i] = _BARE_REF.sub(r"\1 #\2", parts[i])
    return "".join(parts)


_STEPS_LINE = re.compile(r"^[ \t]*-[ \t]+Steps:.*(?:\r?\n|$)", re.M)


def with_steps(text: str, line: Optional[str]) -> str:
    """The journal tick `text` with the station's per-step durations as its
    last line (loom#2104), in place of any "- Steps:" line already there.
    With no line the text is unchanged."""
    if not line:
        return text
    return "%s\n%s" % (_STEPS_LINE.sub("", text).rstrip("\n"), line)


# A first line that reads as a tick header but is not the canonical one:
# "Tick" and a time with a space in it, or no holder. Group 1 is the holder
# it names. Prose that only starts with the word ("Tick evidence: ...") is
# not a header.
_LOOSE_TICK = re.compile(r"Tick[ \t]+\d[^\n]*?(?:,[ \t]*([A-Za-z0-9._-]+))?[ \t]*(?:\r?\n|$)")


def as_journal(text: str, holder: Optional[str]) -> str:
    """`text` as a journal tick: a loom journal, report or reply comes back
    unchanged; plain prose gets the journal marker, so tick evidence edits
    the holder's journal of the day instead of becoming one more comment
    that emails the issue's watchers (loom#1241). Plain
    prose needs a holder, and any other HTML-comment marker is refused."""
    if text.startswith((JOURNAL_MARKER, REPORT_MARKER)) or REPLY_RE.match(text):
        return text
    if text.lstrip().startswith("<!--"):
        raise ValueError("comment must start with a loom journal, report or reply marker")
    if holder is None:
        raise ValueError("a comment with no loom marker is posted as a journal tick, which "
                         "needs --holder for its Tick line (docs/BRAIN.md)")
    return "%s\n%s" % (JOURNAL_MARKER, text.lstrip("\r\n"))


def _check_report_gap(gh: GitHub, repo: str, issue_number: int, now: datetime,
                      trusted: Sequence[str]) -> None:
    """Raise ReportTooSoon when a report went out on the goal home within
    REPORT_GAP. `since` filters on the update time, which is never before the
    creation time, so one page holds every comment created in the gap."""
    since = _when(now - timedelta(seconds=REPORT_GAP))
    found = gh.paginate("/repos/%s/issues/%d/comments?since=%s"
                        % (repo, int(issue_number), since))
    # A report edited in place counts from its edit (loom#1560).
    found = handoff.expand_journals([c for c in found if isinstance(c, dict)], at_key="created_at")
    held = report_hold(((str((c.get("user") or {}).get("login") or ""), c.get("created_at"),
                         c.get("body")) for c in found), now, trusted)
    if held is not None:
        raise ReportTooSoon(hold_message(held, now))


# GitHub refuses a comment over 65536 characters; an edited journal keeps
# under this by dropping its oldest ticks.
JOURNAL_MAX = 60000


def merged(new: str, old: str, limit: int = JOURNAL_MAX) -> str:
    """The journal `new` with the ticks of `old` (the holder's journal of the
    same day) below it under the Earlier block, newest first, dropping the
    oldest ticks until the whole fits `limit`."""
    earlier = [part[len(_MARKER):].strip("\n") for _, part in reversed(split_journal(old))]
    while earlier:
        body = "%s\n\n%s\n\n%s\n\n%s" % (new.rstrip("\n"), EARLIER_OPEN,
                                         "\n\n".join(earlier), EARLIER_CLOSE)
        if len(body) <= limit:
            return body
        earlier.pop()
    return new


def _public_refs(text: str, home: str) -> str:
    """`text` with every [owner/]name#N reference to a repo other than the
    goal home `home` (owner/name) written as "issue N of another repo", as
    lanes/run_lane.sh does for a lane PR body. The home's own refs stay, bare
    or owner-qualified. bus/text.py check() does not refuse the bare name#N
    form, and the App-boundary scrub rewrites only owner/name#N refs to
    private repos, so a journal named private repos' issues on a public goal
    home (loom#1750)."""
    from .bug_refs import SCAN_REF_RE
    owner, _, name = home.lower().partition("/")

    def words(m: "re.Match[str]") -> str:
        if m.group(2).lower() == name and (m.group(1) or owner).lower() == owner:
            return m.group(0)
        return "issue %s of another repo" % m.group(3)
    return SCAN_REF_RE.sub(words, text)


def _self_login(gh: GitHub) -> str:
    """The login this client posts as: the App's bot login, else
    LOOM_GITHUB_LOGIN (brain.sh sets it for an agent that holds only an
    installation token, which GET /user refuses), else the token's user (read
    once and kept on the client)."""
    return _decision_claim.client_login(gh)


def todays_journal(gh: GitHub, repo: str, issue_number: int,
                   text: str) -> Optional[Dict[str, Any]]:
    """This client's journal for the same holder and UTC day as the new tick."""
    return _journal_context(gh, repo, issue_number, text)[0]


def _journal_context(gh: GitHub, repo: str, issue_number: int,
                     text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Today's editable comment and the preceding own tick since yesterday.

    One bounded-date read covers midnight without treating another author,
    holder, a future tick or an unread older day as evidence of repetition.
    """
    tick = re.search(r"^Tick (\d{4}-\d{2}-\d{2})T\S*, (\S+)\s*$", text, re.M)
    if not tick:
        return None, ""
    day, holder = tick.group(1), tick.group(2)
    current = split_journal(text)[-1][0]
    since = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    me = _self_login(gh).lower()
    found = None
    previous = ("", "")
    for c in gh.paginate("/repos/%s/issues/%d/comments?since=%sT00:00:00Z&per_page=100"
                         % (repo, int(issue_number), since)):
        if _mine_today(c, me, day, holder) and (
                found is None or str(c.get("created_at")) > str(found.get("created_at"))):
            found = c
        previous = _previous_tick(c, me, holder, current, previous)
    return found, previous[1]


def _previous_tick(c: Any, me: str, holder: str, current: str,
                   previous: Tuple[str, str]) -> Tuple[str, str]:
    """Choose the immediately preceding attributed tick, not a historical match."""
    if not me or not isinstance(c, dict) or str((c.get("user") or {}).get("login") or "").lower() != me:
        return previous
    body = str(c.get("body") or "")
    if not body.startswith(JOURNAL_MARKER):
        return previous
    for at, part in split_journal(body):
        if previous[0] < at < current and journal_holder({"body": part}) == holder:
            previous = (at, part)
    return previous


def _mine_today(c: Any, me: str, day: str, holder: str) -> bool:
    """Whether comment c is this client's (login `me`) journal for `holder`,
    created on UTC `day`: never another login's or another holder's."""
    if not me or not isinstance(c, dict) or c.get("id") is None:
        return False
    body = str(c.get("body") or "")
    return (str((c.get("user") or {}).get("login") or "").lower() == me
            and body.startswith(_MARKER)
            and str(c.get("created_at") or "")[:10] == day
            and journal_holder({"body": body}) == holder)


def post(gh: GitHub, repo: str, issue_number: int, text: str,
         holder: Optional[str] = None, trusted: Sequence[str] = (),
         now: Optional[datetime] = None,
         quiet: Optional[Callable[[], Optional["_quiet.Quiet"]]] = None,
         backlog: Optional[Callable[[], bool]] = None,
         steps: Optional[str] = None):
    """Post a journal, report or reply. A journal edits this holder's journal
    of the same UTC day in place, newest tick first, and is posted new only
    for the day's first tick: each new comment emails the operator
    (2026-10-18). Plain prose with a holder is a journal tick (as_journal).
    A report is refused with ReportTooSoon, and nothing posted, when another
    report went out on the same goal home within REPORT_GAP (report_hold
    says whose count). `quiet` reads whether the goal is quiet since its last
    report (brain.goal_quiet): a quiet goal's report is refused with
    ReportQuiet, and once its last report is quiet.HEARTBEAT_EVERY old the
    report is that week's heartbeat, edited into this client's newest
    report instead of posted (loom#1534). `backlog` says whether the goal
    home is a backlog goal, whose report is refused with ReportBacklog.
    `steps` is the tick's "- Steps:" line (tick_clock.footer), put last in
    a journal tick and never in a report or reply."""
    text = _public_refs(as_journal(text, holder), repo)
    # A journal that says a person decided needs that person's record
    # (bus/decision_claim.py, loom#2089).
    _decision_claim.check(gh, repo, issue_number, text, list(trusted),
                          _answer.operators(None, list(trusted) or None))
    if text.startswith(JOURNAL_MARKER):
        text = with_tick(text, holder, now)
        text = with_shipped_backlog(text, now)
        text = _with_fuel(text, now)
        _text.check(text)
        mine, previous = _journal_context(gh, repo, issue_number, text)
        # The tick's step timings are a log line, not a comment on the goal
        # ticket (loom#2898).
        text = tidy(_STEPS_LINE.sub("", journal_check.annotate(text, previous)))
        if steps:
            print("journal %s#%d %s" % (repo, int(issue_number), steps), file=sys.stderr)
        if mine is not None:
            body = _public_refs(merged(text, str(mine.get("body") or "")), repo)
            _text.check(body)
            return gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, int(mine["id"])),
                           {"body": body})
    _text.check(text)
    if text.startswith(REPORT_MARKER):
        check_report(text)
        now = now or datetime.now(timezone.utc)
        _check_report_gap(gh, repo, issue_number, now, trusted)
        if backlog is not None and backlog():
            raise ReportBacklog("a backlog goal home posts no report; its status is one line "
                                "in the twice-daily digest")
        still = quiet() if quiet is not None else None
        if still is not None:
            if not still.heartbeat_due(now):
                raise ReportQuiet(quiet_message(still))
            return _heartbeat(gh, repo, issue_number, text, still, now)
        mine = _newest_report(gh, repo, issue_number) if _ask(text) is not None else None
        if mine is not None and _same_ask(text, str(mine.get("body") or "")):
            # Nothing new is asked of the operator: the report is edited into
            # the last one, as an edit sends no email (loom#1560).
            body = "%s\n%s" % (_REPORTED_RE.sub("", text).rstrip("\n"),
                                handoff.REPORTED_STAMP % _when(now))
            _text.check(body)
            return gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, int(mine["id"])),
                           {"body": body})
    if text.startswith(REPORT_MARKER):
        # Only an edit in place may carry an edit time (handoff.reported_at).
        text = _REPORTED_RE.sub("", text)
    return _notify.post(gh, repo, issue_number, text, _notify.JOURNAL)


def record_event(gh: GitHub, repo: str, issue_number: int, text: str,
                 holder: Optional[str] = None,
                 now: Optional[datetime] = None):
    """Append one non-terminal event to this holder's daily journal on the
    goal home (issue_number), by edit (loom#3856).

    This is the non-terminal channel of the notification diet: terminal
    kinds (notify.TERMINAL_KINDS) may email the operator, everything else
    lands here instead of as a new comment. Delegates to post(), so the
    event edits today's journal in place like any tick and is posted new
    only for the day's first entry. The event text is one journal line;
    blank or whitespace-only text records nothing."""
    event = " ".join(str(text or "").split())
    if not event:
        raise ValueError("a journal event needs text")
    when = now or datetime.now(timezone.utc)
    who = holder or _self_login(gh)
    if not who:
        raise ValueError("a journal event needs a holder for its Tick line")
    body = "%s\nTick %s, %s\n- %s" % (JOURNAL_MARKER, _when(when), who, event)
    return post(gh, repo, issue_number, body, holder=who, now=when)


def diverter(gh: GitHub, homes: Callable[[str], Optional[int]], holder: str,
             now: Optional[Callable[[], datetime]] = None
             ) -> Callable[[str, int, str, str], Optional[Any]]:
    """The journal route the station registers on its GitHub client as
    `journal_route` (notify.post, loom#3856). It takes (repo, number, body,
    kind) of a non-terminal note and appends one event line, naming the
    ticket and the kind and carrying the whole note, to `holder`'s daily
    journal on the repo's goal home. `homes(repo)` is that goal home's issue
    number, or None when the repo has none: the route then returns None and
    the note posts as a comment, so it is never dropped. A journal write that
    raises is the caller's to catch (notify.post falls back to the comment)."""
    def route(repo: str, number: int, body: str, kind: str) -> Optional[Any]:
        goal = homes(repo)
        if goal is None:
            return None
        # A marker is machine text; the journal line carries what a reader sees.
        seen = _notify.visible_text(body)
        if not seen:
            return None
        text = "%s#%d (%s): %s" % (repo, int(number), kind, seen)
        return record_event(gh, repo, int(goal), text, holder=holder,
                            now=now() if now is not None else None)
    return route


# [ \t] and not \s: a "Needs you:" with nothing after it must not read the
# next line (the "Waiting on you:" line) as its ask.
_NEEDS_YOU = re.compile(r"needs you:[ \t]*(.*)$", re.I | re.M)
_WAITING = re.compile(r"^[ \t]*(?:[-*][ \t]+)?waiting on you:[ \t]*(.*)$", re.I | re.M)
_REPORTED_RE = re.compile(r"^<!-- loom:reported [^>]*-->[ \t]*\n?", re.M)
# A count of open needs:human issues: the label and a number on one line.
_COMMENT_LINE = re.compile(r"^[ \t]*<!--.*-->[ \t]*$")
_HUMAN_COUNT = re.compile(r"(?:loom|needs):human", re.I)
_NOTHING = re.compile(r"(?:nothing|none|no one|n/a)\b", re.I)


def nameable_repos(home: str, private: Mapping[str, Optional[bool]]) -> Optional[Set[str]]:
    """The repos a report on `home` may name, for waiting_line. `private` maps
    a repo to its visibility, None when it could not be read. None (every
    repo) only on a home known to be private: an unreadable home may be
    public, so it counts as private for what it shows, as every repo does."""
    if private.get(home) is True:
        return None
    return {repo for repo, hidden in private.items() if hidden is False}


def waiting_line(by_repo: Dict[str, int], share: int = 0,
                 nameable: Optional[Collection[str]] = None) -> str:
    """The report's "Waiting on you:" line: the open needs:human issues by
    repo, how many of them sit under this goal, and where they are listed
    (the daily digest). "Waiting on you: nothing" when there are none. It is
    its own line, apart from "Needs you:", so that "nothing" never sits next
    to a non-zero count and a moving count never reads as a new ask (loom#1775).
    With `nameable` (nameable_repos), a repo outside it is not named: every such
    count folds into one "N in private repos" part, and the total stays."""
    counts = [(repo, int(n)) for repo, n in by_repo.items() if int(n) > 0]
    total = sum(n for _, n in counts)
    if total == 0:
        return "Waiting on you: nothing"
    counts.sort(key=lambda item: (-item[1], item[0]))
    parts = ["%d in %s" % (n, repo) for repo, n in counts if nameable is None or repo in nameable]
    folded = 0 if nameable is None else sum(n for repo, n in counts if repo not in nameable)
    if folded:
        parts.append("%d in private repos" % folded)
    return ("Waiting on you: %d open needs:human (%s; %d of them under this goal), listed in "
            "the daily digest" % (total, ", ".join(parts), int(share)))


def check_report(text: str) -> None:
    """Raise ReportInvalid when a report's "Needs you:" line carries a count of
    needs:human issues, or its "Waiting on you:" line says nothing beside a
    number. On 2026-10-25 a report ended "Needs you: nothing. needs:human: 28 in
    <repo>.", and the operator could not tell whether anything was needed. The
    count belongs on the "Waiting on you:" line (waiting_line), and "Needs you:"
    names only what only the operator can do for this goal."""
    body = _REPORTED_RE.sub("", text)
    said = [line for line in body.splitlines()
            if line.strip() and not _COMMENT_LINE.match(line)
            and not _NEEDS_YOU.search(line) and not _WAITING.match(line)]
    if len(said) > 1 + REPORT_LINES_MAX:
        raise ReportInvalid(
            "the report has %d lines besides \"Needs you:\"; write its first line and at most "
            "%d more (one line each for going well, not going well, still stuck and next), then "
            "\"Needs you:\" and \"Waiting on you:\" (docs/MUSE.md)" % (len(said), REPORT_LINES_MAX))
    needs = _NEEDS_YOU.findall(body)
    if needs and _HUMAN_COUNT.search(needs[-1]) and re.search(r"\d", needs[-1]):
        says = " says nothing is needed and" if _NOTHING.match(needs[-1].strip()) else ""
        raise ReportInvalid(
            "the \"Needs you:\" line%s carries a needs:human count. \"Needs you:\" names only "
            "what only the operator can do for this goal, or \"nothing new for this goal\"; "
            "put the count on its own line after it, \"Waiting on you: N open needs:human (...)\" "
            "or \"Waiting on you: nothing\" (docs/MUSE.md)" % says)
    waiting = _WAITING.findall(body)
    if waiting and not waiting[-1].strip():
        raise ReportInvalid(
            "the \"Waiting on you:\" line is blank, so the owner cannot tell \"nothing waits\" "
            "from a list that failed to render; paste the line `status` prints under "
            "\"## Waiting on you\", or write \"Waiting on you: nothing\" (loom#3506)")
    if waiting and _NOTHING.match(waiting[-1].strip()) and re.search(r"\d", waiting[-1]):
        raise ReportInvalid(
            "the \"Waiting on you:\" line says nothing next to a count; write "
            "\"Waiting on you: nothing\" only when no needs:human issue is open")


def _ask(body: str) -> Optional[str]:
    """What a report asks of the operator: its "Needs you:" text, compared
    without case, spacing or a closing period; None when it has none. Only
    that line: the "Waiting on you:" line below it moves with the count of
    open needs:human issues and is not an ask (loom#1775)."""
    found = _NEEDS_YOU.findall(_REPORTED_RE.sub("", body))
    if not found:
        return None
    return " ".join(found[-1].lower().split()).rstrip(". ")


def _same_ask(new: str, old: str) -> bool:
    asked = _ask(new)
    return asked is not None and asked == _ask(old)


def _newest_report(gh: GitHub, repo: str, issue_number: int) -> Optional[Dict[str, Any]]:
    """This client's newest report comment on the goal home, or None."""
    me = _self_login(gh).lower()
    mine = None
    for c in gh.paginate("/repos/%s/issues/%d/comments?per_page=100" % (repo, int(issue_number))):
        if (isinstance(c, dict) and c.get("id") is not None and me
                and str((c.get("user") or {}).get("login") or "").lower() == me
                and str(c.get("body") or "").startswith(REPORT_MARKER)
                and (mine is None or str(c.get("created_at")) >= str(mine.get("created_at")))):
            mine = c
    return mine


def _heartbeat(gh: GitHub, repo: str, issue_number: int, text: str,
               still: "_quiet.Quiet", now: datetime):
    """A quiet goal's weekly heartbeat: `text` edited into this client's
    newest report on the goal home, never a new comment (an edit sends no
    email). With no report of this client's there, ReportQuiet."""
    me = _self_login(gh).lower()
    mine = _newest_report(gh, repo, issue_number)
    if mine is None:
        raise ReportQuiet("%s; %s has no report on this goal home to edit, and a heartbeat "
                          "never posts a new one" % (quiet_message(still), me or "this client"))
    body = _quiet.heartbeat(text, now)
    _text.check(body)
    return gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, int(mine["id"])),
                   {"body": body})
