"""Outage windows for the station report digest (loom#3854).

When the GitHub API is unavailable the station pauses work, and a digest
reader cannot tell whether quiet results came from an outage. This module
reads closed outage windows and any outage still open from a configured,
read-only shared history source and formats every window that overlaps the
digest period, with its duration.

The source is runtime configuration only: LOOM_GITHUB_OUTAGE_HISTORY names
a JSON file to read. Unset means the digest says nothing about outages.
The file holds one JSON list of window objects, each with a start and an
end. A missing or null end is an outage still open when the file was read.
Timestamps are epoch seconds or ISO 8601 strings with a zone. Detection
and the source access policy are out of scope here; this module only
reads what the configured source already recorded.

Parsing is strict on purpose: a file that cannot be read or parsed, or
whose shape is wrong, is reported in the digest as unreadable instead of
reading as empty history.
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime
from typing import Any, List, Mapping, Optional, Sequence, Tuple

HISTORY_ENV = "LOOM_GITHUB_OUTAGE_HISTORY"

Window = Tuple[float, Optional[float]]


class OutageHistoryError(ValueError):
    """The configured history source cannot be read or parsed."""


def history_path(env: Optional[Mapping[str, str]] = None) -> str:
    """The configured history file, or empty when none is configured."""
    values = os.environ if env is None else env
    return str(values.get(HISTORY_ENV) or "").strip()


def _stamp(value: Any, where: str) -> float:
    if isinstance(value, bool):
        raise OutageHistoryError("%s reads %r, not a time" % (where, value))
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise OutageHistoryError("%s reads %r, not a time" % (where, value))
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.timestamp()
    raise OutageHistoryError("%s reads %r, not a time" % (where, value))


def load_windows(path: str) -> List[Window]:
    """Every window in the history file at path, sorted by start.

    Raises OutageHistoryError when the file cannot be read or parsed or
    holds a window whose end is before its start."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as err:
        raise OutageHistoryError("%s (%s)" % (path, err.strerror or type(err).__name__)) from err
    except ValueError as err:
        raise OutageHistoryError("%s does not parse (%s)" % (path, type(err).__name__)) from err
    if not isinstance(data, list):
        raise OutageHistoryError("%s does not hold a list of windows" % path)
    windows: List[Window] = []
    for index, row in enumerate(data):
        where = "%s window %d" % (path, index)
        if not isinstance(row, dict) or "start" not in row:
            raise OutageHistoryError("%s has no start" % where)
        start = _stamp(row.get("start"), where + " start")
        end_value = row.get("end")
        end = None if end_value is None else _stamp(end_value, where + " end")
        if end is not None and end < start:
            raise OutageHistoryError("%s ends before it starts" % where)
        windows.append((start, end))
    windows.sort(key=lambda window: window[0])
    return windows


def overlapping(windows: Sequence[Window], since: float, now: float) -> List[Tuple[float, float, bool]]:
    """(start, effective_end, ongoing) for each window overlapping the
    period since..now, in start order. An ongoing window runs to now."""
    found: List[Tuple[float, float, bool]] = []
    for start, end in windows:
        effective = now if end is None else end
        if start <= now and effective >= since and start <= effective:
            found.append((start, effective, end is None))
    found.sort()
    return found


def format_duration(seconds: float) -> str:
    """A span as days, hours and minutes, largest parts first."""
    minutes = max(0, int(seconds)) // 60
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append("%dd" % days)
    if hours:
        parts.append("%dh" % hours)
    if mins or not parts:
        parts.append("%dm" % mins)
    return " ".join(parts)


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def window_lines(windows: Sequence[Window], since: float, now: float) -> List[str]:
    """Digest lines for the windows overlapping since..now; nothing when
    no window overlaps."""
    found = overlapping(windows, since, now)
    if not found:
        return []
    lines = ["GitHub outages overlapping since the last digest: %d." % len(found)]
    for start, effective, ongoing in found:
        span = format_duration(effective - start)
        if ongoing:
            lines.append("- outage since %s, still open (%s)." % (_when(start), span))
        else:
            lines.append("- outage %s to %s (%s)." % (_when(start), _when(effective), span))
    return lines


def digest_lines(since: float, now: float, path: Optional[str] = None,
                 env: Optional[Mapping[str, str]] = None) -> List[str]:
    """The digest's outage lines: nothing when no history source is
    configured, the overlapping windows when it reads, and one reported
    line when it cannot be read or parsed (never an empty answer)."""
    source = path or history_path(env)
    if not source:
        return []
    try:
        windows = load_windows(source)
    except OutageHistoryError as err:
        return ["GitHub outage history could not be read: %s." % err]
    return window_lines(windows, since, now)
