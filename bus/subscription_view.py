"""Read-only subscription rows from the station's existing usage files."""

import json
import math
import re
from typing import Callable, Optional

from . import labels, model_pick, pace, usage


SUBSCRIPTIONS = frozenset(("agy", "codex", "copilot", "opencode-go"))
# The two extra slots use the second subscription, as documented in labels.
_SHARED_SUBSCRIPTIONS = {"claude-3": "claude-2", "claude-4": "claude-2"}
_WINDOW = re.compile(r"[a-z0-9-]{1,24}", re.ASCII)


def _subscription_groups():
    grouped = usage._provider_groups(labels.LANES)
    groups = {provider: slots for provider, slots in grouped.items() if provider in SUBSCRIPTIONS}
    for slot in grouped.get("claude", []):
        groups.setdefault(_SHARED_SUBSCRIPTIONS.get(slot, slot), []).append(slot)
    return groups


def _longest(records, providers):
    selected = {}
    for record in records:
        provider = record.get("provider")
        window = record.get("window")
        if not isinstance(provider, str) or not isinstance(window, str) or not _WINDOW.fullmatch(window):
            continue
        provider = _SHARED_SUBSCRIPTIONS.get(provider, provider)
        if provider not in providers:
            continue
        if (provider == "opencode-go" and record.get("window_minutes") is None
                and window in model_pick.PACED):
            # The Go plan meter reports reset times but omits window lengths.
            record = {**record, "window_minutes": model_pick.PACED[window] / 60}
        minutes = pace._number(record.get("window_minutes"))
        if minutes is None or minutes <= 0:
            continue
        observed = usage.observation_time(record)
        rank = (minutes, observed if observed is not None else -math.inf)
        if provider not in selected or rank > selected[provider][0]:
            selected[provider] = (rank, record)
    return {provider: record for provider, (_, record) in selected.items()}


def _reading(record, now, points):
    reading = usage.current_window_reading(record, now)
    if reading is None:
        return dict.fromkeys(("used_pct", "elapsed_pct", "observed_at", "resets_at", "verdict"))
    used, observed, reset, elapsed = reading
    return {"used_pct": used, "elapsed_pct": elapsed, "observed_at": usage._iso(observed),
            "resets_at": usage._iso(reset), "verdict": pace.verdict(used, elapsed, points)}


def _requested(plan, row, now):
    at = pace._number(plan.get("at"))
    if at is None or not 0 <= now - at <= usage.HEARTBEAT_FRESH or row["verdict"] is None:
        return None
    decision = pace._providers(plan).get(row["provider"], {})
    if (decision.get("window"), decision.get("used"), decision.get("verdict"),
            decision.get("open"), decision.get("max")) != (
            row["window"], row["used_pct"], row["verdict"], row["running"], row["allowed"]):
        return None
    want = decision.get("want")
    return want if type(want) is int and row["running"] < want <= row["allowed"] else None


def _account_records(home, provider, now, *, persist):
    slots = [provider]
    try:
        records = usage._cli_meter_records(provider, home, slots, now, persist=persist)
    except (TypeError, ValueError, OverflowError, OSError):
        records = []
    records = [record for record in records if _WINDOW.fullmatch(record["window"])]
    if not records:
        records = [usage._record(provider, slots, "all", None, None, None,
                                 None, "lane meter", now, "invalid meter reading")]
    holds = usage.lane_holds(home, slots)
    host = usage.this_host()
    for record in records:
        pct = pace._number(record.get("used_pct"))
        if pct is None or not 0 <= pct <= 100:
            record["used_pct"] = None
        if len(record["source"]) > 200:
            record["source"] = "lane meter"
        record["holds"] = holds
        record["host"] = host
    return records


def dashboard_records(home, records, now, *, persist=False):
    """Read account windows separately, saving limit history only during collection."""
    groups = usage._provider_groups(labels.LANES)
    # Older snapshots may need the same per-window fallback used by collection.
    result = usage.with_forwarded_codex(
        home, [record for record in records if record.get("provider") != "claude"],
        groups.get("codex", []), now)
    for slot in groups.get("claude", []):
        result.extend(_account_records(home, slot, now, persist=persist))
    return result


def read(home, now, env, records=None, *, slot_running_until: Callable[[str], Optional[float]]):
    """One row per subscription, including providers without a current meter."""
    groups = _subscription_groups()
    if records is None:
        records = dashboard_records(home, usage.read_snapshot(home), now)
    readings = _longest(records, groups)
    plan = pace.read(home)
    points = pace.slack(env)
    result = []
    for provider, configured in sorted(groups.items()):
        separate_account = labels.base_lane(provider) == "claude"
        record = readings.get(provider, {})
        reported = record.get("lanes")
        slots = configured
        if not separate_account and isinstance(reported, list):
            slots = [slot for slot in configured if slot in reported] or configured
        expiries = [until for slot in slots if (until := slot_running_until(slot)) is not None]
        running_until = min(expiries, default=now + usage.HEARTBEAT_FRESH)
        row = {"provider": provider, "window": record.get("window"),
               "running": len(expiries), "running_until": usage._iso(running_until),
               "allowed": (len(slots) if separate_account
                           else pace._maximum(provider, slots, env)),
               **_reading(record, now, points)}
        # The pacing plan still aggregates Claude, so its request cannot be
        # attributed to one account from the shared record.
        row["requested"] = None if separate_account else _requested(plan, row, now)
        result.append(row)
    return result


def for_upload(records, subscriptions, now):
    """Add one summary per provider without rewriting the raw meter readings."""
    pending = {row["provider"]: {key: value for key, value in row.items() if key != "requested"}
               for row in subscriptions}
    payload = []
    for record in records:
        summary = pending.pop(record.get("provider"), None)
        payload.append({**record, "subscription_pace": summary} if summary is not None else record)
    groups = _subscription_groups()
    for provider, summary in pending.items():
        row = usage._record(provider, groups[provider], "all", None, None, None,
                            None, "subscription meter", now, "no reading")
        payload.append({**row, "subscription_pace": summary})
    return payload


def _cells(row):
    slots = "%d of %d" % (row["running"], row["allowed"])
    if row["requested"] is not None:
        slots += " (asks for %d)" % row["requested"]
    yield row["provider"]
    yield row["window"] or "-"
    if row["used_pct"] is None:
        yield from ("no reading", "-", "-", "-")
    else:
        yield f'{row["used_pct"]:.1f}'.removesuffix(".0") + "%"
        yield f'{row["elapsed_pct"]:.0f}%'
        yield row["resets_at"]
        yield row["verdict"]
    yield slots


def lines(rows):
    """Render a subscription table independently of the lane-state table."""
    return ["", "| subscription | window | used | elapsed | reset (UTC) | pace | slots |",
            "|---|---|---|---|---|---|---|",
            *("| " + " | ".join(_cells(row)) + " |" for row in rows)]


def signature(rows):
    """Publish changed readings or decisions without reacting to clock drift."""
    keys = ("provider", "window", "used_pct", "resets_at", "verdict", "running", "allowed", "requested")
    return json.dumps([[row[key] for key in keys] for row in rows])
