"""The 14-day scorecard per lane, model and ticket size (loom#3526).

Read-only reporting over the records bus/scorecard.py already keeps: one
record per closed lane pull request, with the review outcome, the fix briefs
sent back, merged and reverted. Nothing here changes dispatch, tier choice or
demotion.

A failed brief that never opened a pull request (a base check, sandbox or
network failure) has no record, so an environment failure is never charged to
a model here; the lane's own brief counts (Scorecard.brief_counts) keep it.

Per (lane, model, size) over the last REPORT_DAYS days:

- taken: lane pull requests closed in the window; merged: how many merged;
- clean merge: merged with no review-bot finding, over taken;
- first pass: no review finding and no fix brief sent back, over taken;
- median fix rounds: the median of the fix briefs sent back per pull request;
- revert rate: merged pull requests later reverted (or whose deploy was
  reverted), over merged ("-" when none merged).

The size is the pull request's `Size:` line (XS to XL), recorded when the
record is first read; a record from before sizes were kept shows "unknown".
"""
from __future__ import annotations

import statistics
from typing import Any, Dict, List, Mapping, Optional, Tuple

REPORT_DAYS = 14
UNKNOWN = "unknown"
SIZES = ("XS", "S", "M", "L", "XL")
TABLE_HEAD = ("| size lane | model | size | taken | merged | clean merge | first pass "
              "| median fix rounds | revert rate |")


def size_of(body: Any) -> str:
    """The size a pull request body states (XS, S, M, L), or "" when it
    states none readable."""
    from . import hunt_plan
    stated = hunt_plan.stated_size(str(body or ""))
    if not stated:
        return ""
    try:
        return hunt_plan.size_letter(stated).upper()
    except ValueError:
        return ""


def report(records: Mapping[str, Mapping[str, Any]], since: float
           ) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """Counts per (lane, model, size) for the records at or after `since`."""
    rows: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    rounds: Dict[Tuple[str, str, str], List[int]] = {}
    for record in records.values():
        if float(record.get("at") or 0) < since:
            continue
        key = (str(record.get("lane")), str(record.get("model")),
               str(record.get("size") or UNKNOWN))
        row = rows.setdefault(key, {"prs": 0, "merged": 0, "clean_merged": 0,
                                    "first_pass": 0, "reverted": 0})
        sent_back = int(record.get("sent_back") or 0)
        clean = (record.get("review") or "clean") == "clean"
        merged = bool(record.get("merged"))
        row["prs"] += 1
        row["merged"] += int(merged)
        row["clean_merged"] += int(merged and clean)
        row["first_pass"] += int(clean and sent_back == 0)
        row["reverted"] += int(merged and bool(record.get("reverted")))
        rounds.setdefault(key, []).append(sent_back)
    for key, row in rows.items():
        row["median_rounds"] = statistics.median(rounds[key])
    return rows


def _pct(count: int, total: int) -> str:
    return "-" if not total else "%d%%" % round(100 * count / total)


def _order(size: str) -> int:
    return SIZES.index(size) if size in SIZES else len(SIZES)


def markdown(records: Mapping[str, Mapping[str, Any]], now: float,
             days: Optional[int] = None) -> List[str]:
    """The size table for the lane status comment."""
    days = REPORT_DAYS if days is None else days
    rows = report(records, now - days * 86400)
    lines = ["", "Size scorecard: the last %d days of lane pull requests per lane, model and "
             "ticket size. Failed briefs that opened no pull request (environment failures) "
             "are not counted against a model. Clean merge is merged with no review finding; "
             "first pass is no finding and no fix brief; revert rate is over merged." % days,
             "", TABLE_HEAD, "|---|---|---|---|---|---|---|---|---|"]
    for (lane, model, size), row in sorted(rows.items(),
                                           key=lambda kv: (kv[0][0], kv[0][1], _order(kv[0][2]), kv[0][2])):
        lines.append("| %s | %s | %s | %d | %d | %s | %s | %g | %s |" % (
            lane, model or "-", size, row["prs"], row["merged"],
            _pct(row["clean_merged"], row["prs"]), _pct(row["first_pass"], row["prs"]),
            row["median_rounds"], _pct(row["reverted"], row["merged"])))
    if not rows:
        lines.append("| - | - | - | 0 | 0 | - | - | 0 | - |")
    return lines
