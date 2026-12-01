"""The dashboard's lane table (loom#3526).

Read-only reporting: per lane, whether it is active, until when it is
limited, whether its model is benched, whether its environment is broken, and
the last 24 hours of finished briefs. It changes no dispatch, tier choice,
benching or demotion.

The counts come from the briefs bus/scorecard.py keeps (lane, outcome, done,
at). An environment failure (outcome env_error: setup, base check, sandbox,
network, limit) is counted on the lane's environment side and never as a
failed brief, so it is never charged to a model. A brief whose outcome is
unknown (its log was pruned) is counted nowhere.

A lane's environment is broken when its newest finished brief in the window is
an environment failure that was not a usage limit (a limit shows as limited).
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Mapping, Sequence

from . import labels

WINDOW = 86400
DONE, ENV_ERROR, MODEL_ERROR = "done", "env_error", "model_error"
TABLE_HEAD = ("| table lane | active | limited until (UTC) | benched | env broken "
              "| done 24h | failed 24h | env failed 24h |")
ROW_RE = re.compile(r"^\| (?!table lane)([a-z0-9_.-]+) \| (yes|no) \| ([^|]*) \| (yes|no) \| (yes|no)"
                    r" \| ([0-9]+) \| ([0-9]+) \| ([0-9]+) \|$")


def _in_lane(entry_lane: str, lane: str) -> bool:
    return entry_lane == lane or labels.base_lane(entry_lane) == lane


def _lane_entries(briefs: Mapping[str, Any], name: str, since: float) -> List[Mapping[str, Any]]:
    """The lane's briefs finished at or after `since` whose outcome is known,
    oldest first (a brief with an unknown outcome is counted nowhere)."""
    found = []
    for entry in (briefs or {}).values():
        if not isinstance(entry, dict) or not _in_lane(str(entry.get("lane") or ""), name):
            continue
        try:
            at = float(entry.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if at >= since and entry.get("outcome") in (DONE, ENV_ERROR, MODEL_ERROR):
            found.append((at, entry))
    return [entry for _, entry in sorted(found, key=lambda pair: pair[0])]


def _counts(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    outcomes = [entry["outcome"] for entry in entries]
    newest = entries[-1] if entries else {}
    return {"done": outcomes.count(DONE), "failed": outcomes.count(MODEL_ERROR),
            "env_failed": outcomes.count(ENV_ERROR),
            "env_broken": newest.get("outcome") == ENV_ERROR and not newest.get("limit")}


def rows(lanes: Sequence[Mapping[str, Any]], briefs: Mapping[str, Any], now: float
         ) -> List[Dict[str, Any]]:
    """One row per lane given ({lane, active, limited_until, benched}), in
    that order, with its 24-hour brief counts. A lane with no briefs gets
    zeros."""
    out = []
    for lane in lanes:
        name = str(lane["lane"])
        until = lane.get("limited_until")
        out.append({"lane": name, "active": bool(lane.get("active")),
                    "limited_until": float(until) if until else None,
                    "benched": bool(lane.get("benched")),
                    **_counts(_lane_entries(briefs, name, now - WINDOW))})
    return out


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def markdown(table: Sequence[Mapping[str, Any]]) -> List[str]:
    """The lane table for the lane status comment."""
    lines = ["", "Lane table: each lane's state now and its finished briefs over the last 24 "
             "hours. An environment failure is counted on env failed and can mark the lane "
             "env broken; it is never counted as a failed brief or against a model.",
             "", TABLE_HEAD, "|---|---|---|---|---|---|---|---|"]
    for row in table:
        until = row.get("limited_until")
        lines.append("| %s | %s | %s | %s | %s | %d | %d | %d |" % (
            row["lane"], _yes(row["active"]),
            time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(until)) if until else "-",
            _yes(row["benched"]), _yes(row["env_broken"]),
            row["done"], row["failed"], row["env_failed"]))
    return lines


def parse_rows(body: str) -> List[Dict[str, Any]]:
    """The lane table rows of a lane status comment (the dashboard's read);
    none for a comment written before the table existed."""
    out = []
    for line in str(body or "").splitlines():
        found = ROW_RE.match(line.strip())
        if found:
            until = found.group(3).strip()
            out.append({"lane": found.group(1), "active": found.group(2) == "yes",
                        "limited_until": "" if until == "-" else until,
                        "benched": found.group(4) == "yes", "env_broken": found.group(5) == "yes",
                        "done": int(found.group(6)), "failed": int(found.group(7)),
                        "env_failed": int(found.group(8))})
    return out
