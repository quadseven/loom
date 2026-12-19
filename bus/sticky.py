"""Text for the comments a lane edits in place instead of posting again.

A lane repeats the same facts: a fix round on one pull request, a factory
incident that is still failing, an expired key that is still expired. Each
repeat as a new comment emailed the author and every participant (about 60 a
day on pull requests, 13 on one incident). A lane keeps one comment per
subject, found by its marker, and this module builds that comment's next
body from the last one. The runner (lanes/run_lane.sh) reads and writes the
comments with gh; nothing here touches the network.

    python3 -m bus.sticky rounds  --marker M --now T --old FILE < entry
    python3 -m bus.sticky repeat  --marker M --now T --old FILE --headline H
                                  --items-label L --item I < detail
    python3 -m bus.sticky tail    --marker M --now T --headline H < log-tail
    python3 -m bus.sticky findings --marker M --now T --old FILE
                                   --head SHA --round N < rows.json

Each prints the new body on stdout. FILE holds the current comment body and
may be missing or empty, which starts a new comment.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Dict, List, Optional, Sequence, Tuple

# GitHub refuses a comment over 65536 characters; stay well under it.
MAX_BODY = 60000
MAX_ENTRY = 4000
MAX_ROUNDS = 12
MAX_ITEMS = 30
MAX_DETAIL = 1500
# The longest outcome line a parked ticket carries. A ticket gets one readable
# sentence, never lines of the run log (loom#3049 posted log tails; they put
# test fixture tables and other tasks' output on tickets).
MAX_OUTCOME = 300
OUTCOME_FOOTER = "The full run log stays on the lane host."
# The findings table: rows shown before the rest are counted, and the longest
# outcome cell. One round's replies file names a round's threads, so the
# table stays far under the comment size bound.
MAX_ROWS = 30
MAX_ROW = 240

ROUND_RE = re.compile(r"^<!-- loom:round ([0-9]+) -->$", re.M)
REPEAT_RE = re.compile(r"^(?P<headline>.*?): (?P<count>[0-9]+) times since (?P<first>\S+), "
                       r"last at (?P<last>\S+)\.$", re.M)
ITEMS_RE = re.compile(r"^(?P<label>[^:\n]+): (?P<items>.*)$", re.M)
DROPPED_RE = re.compile(r"^Earlier entries not listed: ([0-9]+)\.$", re.M)
DETAIL_HEAD = "Latest detail:"


def _clip(text: str, limit: int) -> str:
    # Entry text comes from a run; it must not open a marker of its own.
    text = text.replace("<!--", "<!- -").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


def _rounds_of(old: str) -> List[Tuple[int, str]]:
    """(number, text) for each round in a rounds comment, newest first."""
    parts = ROUND_RE.split(old)
    return [(int(parts[i]), parts[i + 1].strip("\n")) for i in range(1, len(parts) - 1, 2)]


def merge_round(old: Optional[str], marker: str, entry: str, now: str) -> str:
    """The rounds comment with this round on top: one heading per round,
    newest first. Older rounds past MAX_ROUNDS (or the size bound) fall off
    the end and are counted, so the list never outgrows the comment."""
    rounds = _rounds_of(old or "")
    number = max([n for n, _ in rounds], default=0) + 1
    rounds.insert(0, (number, "### Round %d, %s\n\n%s" % (number, now, _clip(entry, MAX_ENTRY))))
    kept = rounds[:MAX_ROUNDS]

    def render(shown: Sequence[Tuple[int, str]]) -> str:
        lines = [marker, "Lane rounds on this pull request, newest first.", ""]
        for n, text in shown:
            lines += ["<!-- loom:round %d -->" % n, text, ""]
        if number > len(shown):
            lines.append("Earlier rounds not shown: %d." % (number - len(shown)))
        return "\n".join(lines).rstrip("\n") + "\n"

    body = render(kept)
    while len(body) > MAX_BODY and len(kept) > 1:
        kept = kept[:-1]
        body = render(kept)
    return body


def _items_of(old: str, label: str) -> List[str]:
    for found in ITEMS_RE.finditer(old):
        if found.group("label") == label:
            return [x.strip() for x in found.group("items").split(",") if x.strip()]
    return []


def merge_repeat(old: Optional[str], marker: str, headline: str, items_label: str,
                 item: str, detail: str, now: str) -> str:
    """The repeat comment after one more repeat: a running count, when it was
    first and last seen, the items it was seen on (each once) and the latest
    detail. The count and first time come from the old body, so a run that
    reads a comment it did not write keeps counting."""
    old = old or ""
    count, first = 0, now
    found = REPEAT_RE.search(old)
    if found and found.group("headline") == headline:
        count, first = int(found.group("count")), found.group("first")
    items = _items_of(old, items_label)
    dropped = int(next(iter(DROPPED_RE.findall(old)), 0))
    if item and item not in items:
        items.append(item)
    if len(items) > MAX_ITEMS:
        dropped += len(items) - MAX_ITEMS
    shown = items[-MAX_ITEMS:]
    lines = [marker, "%s: %d times since %s, last at %s." % (headline, count + 1, first, now), ""]
    lines.append("%s: %s" % (items_label, ", ".join(shown)))
    if dropped:
        lines.append("Earlier entries not listed: %d." % dropped)
    if detail.strip():
        lines += ["", DETAIL_HEAD, "", _clip(detail, MAX_DETAIL)]
    return "\n".join(lines) + "\n"


def merge_outcome(old: Optional[str], marker: str, headline: str, text: str, now: str,
                  limit: int = MAX_OUTCOME) -> str:
    """The parked-run comment: one readable outcome line, replacing the last
    run's, so a ticket that fails again keeps one comment, not one per
    failure. Only the first non-blank line of the text is kept, up to the
    outcome limit, outside any code block. The old body is not read; it is a
    parameter so every mode has the same shape. The text cannot open a
    marker, mention anyone or start a code block."""
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    line = line.replace("`", "'").replace("@", "@ ")
    # The reason can carry agent text: no link, image, tag or emphasis renders.
    line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    line = re.sub(r"([\\\[\]()!*_|#~])", r"\\\1", line)
    if len(line) > limit:
        line = line[:limit].rstrip() + " ..."
    return "\n".join([marker, "%s, as of %s." % (headline, now), "", line, "", OUTCOME_FOOTER]) + "\n"


def _cell(text: str, limit: int = MAX_ROW, code: bool = False) -> str:
    """One table cell from run or agent text: one line, no pipe that breaks
    the table, and (plain cells) no marker, tag, link or emphasis that
    renders. A code cell holds only a backtick-free, one-line fragment: a
    code span decodes no entity or markdown escape, so its pipe is the only
    character that needs one."""
    text = " ".join(str(text).split()).replace("`", "'")
    if code:
        text = text.replace("|", "\\|")
    else:
        text = text.replace("@", "@ ")
        # The cell can carry agent text: no link, image, tag or emphasis renders.
        # Parentheses stay as written: with brackets escaped no link syntax can
        # form, and ordinary prose keeps its shape.
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = re.sub(r"([\\\[\]!*_|#~])", r"\\\1", text)
    if len(text) > limit:
        text = text[:limit].rstrip() + " ..."
    return text


def parse_rows(text: str) -> List[Dict[str, str]]:
    """The rows a findings-table comment carries, one JSON object per line
    (the runner's rows file, loom#3857), each {thread, path, outcome} with
    all three non-empty strings. Anything else is refused, so a bad rows
    file never posts a half-read table."""
    rows: List[Dict[str, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as err:
            raise ValueError("row %d is not JSON: %s" % (number, err)) from err
        if (not isinstance(item, dict)
                or not all(isinstance(item.get(k), str) and item.get(k)
                           for k in ("thread", "path", "outcome"))):
            raise ValueError("invalid findings row at line %d" % number)
        rows.append({k: item[k] for k in ("thread", "path", "outcome")})
    if not rows:
        raise ValueError("the rows file is empty")
    return rows


def merge_findings(old: Optional[str], marker: str, rows: Sequence[Dict[str, str]],
                   head: str, round_number: int) -> str:
    """The findings-table comment for one review head and fix round: a
    finding-to-fix table, one row per thread the round's replies file named.
    It replaces the per-thread replies a round used to post (loom#3857). The
    table is rebuilt from `rows` every time, so the runner's re-post of the
    same head and round (the comment is found by its marker) reads the newest
    state of every finding. Rows past MAX_ROWS are counted. The old body is
    not read; it is a parameter so every mode has the same shape."""
    shown = list(rows[:MAX_ROWS])
    lines = [marker,
             "Lane round %d answers the review findings of head %s: one row per thread "
             "its replies file names. This comment is edited in place; the round's "
             "threads resolve as their files change." % (round_number, head[:12]), "",
             "| Finding | File | Outcome |", "| --- | --- | --- |"]
    for row in shown:
        lines.append("| `%s` | `%s` | %s |" % (_cell(row["thread"], 120, code=True),
                                               _cell(row["path"], 200, code=True),
                                               _cell(row["outcome"])))
    if len(rows) > len(shown):
        lines.append("")
        lines.append("Rows not shown: %d." % (len(rows) - len(shown)))
    return "\n".join(lines) + "\n"


def _read(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="bus.sticky")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("rounds", "repeat", "outcome", "findings"):
        p = sub.add_parser(name)
        p.add_argument("--marker", required=True)
        p.add_argument("--now", required=True)
        p.add_argument("--old")
        if name in ("repeat", "outcome"):
            p.add_argument("--headline", required=True)
        if name == "outcome":
            p.add_argument("--operator-ask", action="store_true")
        if name == "repeat":
            p.add_argument("--items-label", required=True)
            p.add_argument("--item", default="")
        if name == "findings":
            p.add_argument("--head", required=True)
            p.add_argument("--round", required=True, type=int)
    args = parser.parse_args(argv)
    text = sys.stdin.read()
    old = _read(args.old)
    if args.command == "rounds":
        out = merge_round(old, args.marker, text, args.now)
    elif args.command == "outcome":
        out = merge_outcome(old, args.marker, args.headline, text, args.now,
                            MAX_ENTRY if args.operator_ask else MAX_OUTCOME)
    elif args.command == "findings":
        try:
            rows = parse_rows(text)
        except ValueError as err:
            parser.exit(2, "bus.sticky: %s\n" % err)
        out = merge_findings(old, args.marker, rows, args.head, args.round)
    else:
        out = merge_repeat(old, args.marker, args.headline, args.items_label,
                           args.item, text, args.now)
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
