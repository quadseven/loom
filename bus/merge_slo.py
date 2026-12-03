"""The merge-queue SLO (loom#3861): a repo that has a green, mergeable pull
request and no merge for two hours pages the merge rota, and the journal
carries merges per repo per UTC day.

Aggregate throughput hides a local freeze: on one day a repo merged nothing
for over eight hours while the organisation merged over a hundred pull
requests, and the stall surfaced late, as a hand-off. Here a stall is per
repo, so a frozen repo is a page at the two-hour mark and a visible zero in
the journal.

A stall: the repo has at least one open, non-draft pull request whose
mergeable state is "clean" (mergeable, required checks green), and both its
newest merge and the oldest such pull request's opening are at least
STALL_AFTER old. The page names the day's owner from docs/MERGE_ROTA.md. A
stall pages once: the paged (repo, since) pairs are kept in
state/merge-slo.json, and later checks report it as still stalled.

    python3 -m bus.merge_slo check [REPO ...]       page lines for stalled repos
    python3 -m bus.merge_slo journal [--days N] [REPO ...]
                                                     merges per repo per UTC day

Repos default to LOOM_REPOS (space separated OWNER/NAME).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

STALL_AFTER = 2 * 3600
ROTA_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "docs", "MERGE_ROTA.md")
STATE_FILE = "merge-slo.json"
# Open pull requests read per repo for their mergeable state (one request
# each): the oldest first, since the oldest ready one dates the stall.
READY_READS = 30
# Pages of closed pull requests read per repo, newest update first.
CLOSED_PAGES = 10
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
ROTA_ROW = re.compile(r"^\|\s*(%s)\s*\|\s*([^|]*?)\s*\|" % "|".join(WEEKDAYS))


def stamp(value: Any) -> float:
    """Epoch seconds of a GitHub timestamp, or 0.0."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _short(repo: str) -> str:
    return repo.split("/", 1)[-1]


@dataclass(frozen=True)
class Stall:
    repo: str
    since: float
    ready: Tuple[int, ...]

    def key(self) -> str:
        return "%s@%d" % (self.repo, int(self.since))


def stalls(last_merge: Mapping[str, Optional[float]],
           ready: Mapping[str, Sequence[Tuple[int, float]]],
           now: float, after: int = STALL_AFTER) -> List[Stall]:
    """The stalled repos at `now`. `last_merge` maps a repo to its newest
    merge time (None when none was read); `ready` maps it to its green,
    mergeable pull requests as (number, opened at). A repo with no ready
    pull request is never stalled: nothing is waiting on a merge."""
    found = []
    for repo in sorted(ready):
        pulls = sorted(ready[repo], key=lambda p: (p[1], p[0]))
        if not pulls:
            continue
        since = max(last_merge.get(repo) or 0.0, pulls[0][1])
        if now - since >= after:
            found.append(Stall(repo, since, tuple(number for number, _ in pulls)))
    return found


def read_rota(text: str) -> Dict[str, str]:
    """Weekday -> owner, from the rota table's `| Monday | owner |` rows."""
    rota = {}
    for line in text.splitlines():
        match = ROTA_ROW.match(line.strip())
        if match and match.group(2):
            rota[match.group(1)] = match.group(2)
    return rota


def owner_on(rota: Mapping[str, str], now: float) -> str:
    day = WEEKDAYS[datetime.fromtimestamp(now, timezone.utc).weekday()]
    return rota.get(day) or "unassigned (docs/MERGE_ROTA.md has no %s row)" % day


def page_line(stall: Stall, owner: str, now: float) -> str:
    shown = ", ".join("#%d" % n for n in stall.ready[:5])
    more = " and %d more" % (len(stall.ready) - 5) if len(stall.ready) > 5 else ""
    return ("PAGE merge rota (%s): %s has %d green mergeable pull request(s) (%s%s) "
            "and no merge for %.1fh, since %s"
            % (owner, stall.repo, len(stall.ready), shown, more,
               (now - stall.since) / 3600, _iso(stall.since)))


def triage(found: Sequence[Stall], paged: Iterable[str], owner: str,
           now: float) -> Tuple[List[str], List[str]]:
    """(lines, keys to keep): a stall not paged before gets a PAGE line, one
    already paged a `still stalled` line. Only the current stalls' keys are
    kept, so a repo that merged and stalls again pages again."""
    before = set(paged)
    lines = []
    for stall in found:
        if stall.key() in before:
            lines.append("still stalled (paged): %s, %.1fh since %s"
                         % (stall.repo, (now - stall.since) / 3600, _iso(stall.since)))
        else:
            lines.append(page_line(stall, owner, now))
    return lines, [stall.key() for stall in found]


def day_of(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def daily_counts(merged: Mapping[str, Iterable[float]], repos: Sequence[str],
                 days: int, now: float) -> List[Tuple[str, List[Tuple[str, int]]]]:
    """Merges per repo for each of the `days` whole UTC days before `now`'s
    day, oldest first: [(day, [(repo, count), ...]), ...]. Every repo has a
    count on every day, zero included."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    wanted = [(today - timedelta(days=back)).isoformat() for back in range(days, 0, -1)]
    table: Dict[str, Dict[str, int]] = {day: {repo: 0 for repo in repos} for day in wanted}
    for repo in repos:
        for when in merged.get(repo, ()):
            day = day_of(when)
            if day in table:
                table[day][repo] += 1
    return [(day, [(repo, table[day][repo]) for repo in repos]) for day in wanted]


def journal_lines(rows: Sequence[Tuple[str, Sequence[Tuple[str, int]]]]) -> List[str]:
    return ["- Merges %s: %s" % (day, ", ".join("%s %d" % (_short(repo), count)
                                                for repo, count in counts))
            for day, counts in rows]


# Reading GitHub.

def merged_since(gh: Any, repo: str, since: float) -> List[float]:
    """Merge times of the repo's pull requests merged at or after `since`,
    newest update first, stopping at the first page past it."""
    found: List[float] = []
    for page in range(1, CLOSED_PAGES + 1):
        pulls = gh.rest("GET", "/repos/%s/pulls?state=closed&sort=updated&direction=desc"
                        "&per_page=100&page=%d" % (repo, page)).data or []
        for pr in pulls:
            merged = stamp(pr.get("merged_at"))
            if merged >= since:
                found.append(merged)
        if len(pulls) < 100 or stamp(pulls[-1].get("updated_at")) < since:
            break
    return found


def ready_pulls(gh: Any, repo: str) -> List[Tuple[int, float]]:
    """(number, opened at) of the repo's open, non-draft pull requests whose
    mergeable state is clean, reading at most READY_READS, oldest first."""
    pulls = gh.rest("GET", "/repos/%s/pulls?state=open&sort=created&direction=asc"
                    "&per_page=100" % repo).data or []
    ready = []
    for pr in [p for p in pulls if not p.get("draft")][:READY_READS]:
        full = gh.rest("GET", "/repos/%s/pulls/%d" % (repo, int(pr["number"]))).data or {}
        if full.get("state") == "open" and full.get("mergeable_state") == "clean":
            ready.append((int(pr["number"]), stamp(pr.get("created_at"))))
    return ready


def _load(path: str) -> List[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return [str(k) for k in data.get("paged", [])] if isinstance(data, dict) else []


def _save(path: str, keys: Sequence[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"paged": list(keys)}, fh)
    os.replace(tmp, path)


def check(gh: Any, repos: Sequence[str], now: float, rota_text: str,
          state_path: str) -> List[str]:
    last: Dict[str, Optional[float]] = {}
    ready: Dict[str, List[Tuple[int, float]]] = {}
    for repo in repos:
        ready[repo] = ready_pulls(gh, repo)
        if ready[repo]:
            # Only a repo with something waiting needs its merge history.
            times = merged_since(gh, repo, now - 7 * 86400)
            last[repo] = max(times) if times else None
    found = stalls(last, ready, now)
    lines, keep = triage(found, _load(state_path), owner_on(read_rota(rota_text), now), now)
    _save(state_path, keep)
    return lines or ["merge SLO: no repo stalled (%d read)" % len(repos)]


def journal(gh: Any, repos: Sequence[str], days: int, now: float) -> List[str]:
    start = datetime.fromtimestamp(now, timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days)
    merged = {repo: merged_since(gh, repo, start.timestamp()) for repo in repos}
    return journal_lines(daily_counts(merged, repos, days, now))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bus.merge_slo")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("check", help="page lines for repos stalled two hours or more")
    one.add_argument("repos", nargs="*")
    two = sub.add_parser("journal", help="merges per repo per UTC day")
    two.add_argument("--days", type=int, default=1)
    two.add_argument("repos", nargs="*")
    args = parser.parse_args(argv)
    repos = args.repos or os.environ.get("LOOM_REPOS", "").split()
    if not repos:
        print("error: name repos or set LOOM_REPOS", file=sys.stderr)
        return 2
    from .github import GitHub, GitHubError, auth_from_env
    home = os.environ.get("LOOM_HOME") or os.path.join(os.path.expanduser("~"), "loom")
    try:
        gh = GitHub(auth_from_env(), cache_dir=os.path.join(home, "state", "github-cache"))
        now = time.time()
        if args.command == "check":
            with open(ROTA_FILE, encoding="utf-8") as fh:
                rota_text = fh.read()
            lines = check(gh, repos, now, rota_text, os.path.join(home, "state", STATE_FILE))
        else:
            lines = journal(gh, repos, max(1, args.days), now)
    except (ValueError, OSError, GitHubError) as err:
        print("error: %s" % err, file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
