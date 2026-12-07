"""The brief's per-run budget: minutes and page fetches.

A brief carries a `Budget:` header (docs/BRIEF_FORMAT.md): `Budget: 45m 40f`
is at most 45 minutes of agent time and 40 page reads through the fetch
broker. The runner bounds the agent with the minutes, sets the fetch log and
fetch budget the broker reads, and a run that hits either parks as a work
failure naming the budget (docs/BUSINESS-MODE.md, section 15).

    python3 -m bus.run_budget parse "45m 40f"     # prints "45 40"
    python3 -m bus.run_budget over --minutes 45 --seconds 2701 --fetches 40 --used-fetches 41
"""
from __future__ import annotations

import argparse
import re
import sys
from typing import List, Optional, Tuple

LINE_RE = re.compile(r"([1-9][0-9]*)m ([1-9][0-9]*)f")


def parse(value: str) -> Tuple[int, int]:
    """(minutes, fetches) from a Budget header value. Raises ValueError,
    naming the shape, for anything else."""
    match = LINE_RE.fullmatch(str(value or "").strip())
    if match is None:
        raise ValueError("a Budget: line is '<minutes>m <fetches>f', like '45m 40f', not %r"
                         % value)
    return int(match.group(1)), int(match.group(2))


def over(minutes: int, seconds: int, fetches: int, used_fetches: int) -> Optional[str]:
    """The budget a run has spent, named, or None while both are under. A
    minute budget is spent when the run reached it (the runner stops the
    agent there), a fetch budget when the log holds more reads than it
    allows. A zero budget is off."""
    reasons: List[str] = []
    if minutes and seconds >= minutes * 60:
        reasons.append("the run reached its %d minute budget" % minutes)
    if fetches and used_fetches > fetches:
        reasons.append("the run used %d page fetches of its %d fetch budget"
                       % (used_fetches, fetches))
    return "run budget: " + ", and ".join(reasons) if reasons else None


def count_fetches(path: str) -> int:
    """The fetch broker's reads: one non-blank line per read in its log. A
    missing log is no reads, and an unreadable one raises OSError."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
    except FileNotFoundError:
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m bus.run_budget")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("parse", help="print the minutes and fetches of a Budget: value")
    s.add_argument("line")
    o = sub.add_parser("over", help="exit 1 with the budget named when a run spent one")
    o.add_argument("--minutes", type=int, default=0)
    o.add_argument("--seconds", type=int, default=0)
    o.add_argument("--fetches", type=int, default=0)
    o.add_argument("--used-fetches", type=int, default=0)
    args = p.parse_args(argv)
    if args.command == "parse":
        try:
            print("%d %d" % parse(args.line))
        except ValueError as err:
            print(err)
            return 1
        return 0
    why = over(args.minutes, args.seconds, args.fetches, args.used_fetches)
    if why:
        print(why)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
