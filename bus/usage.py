"""Collect locally available provider usage limits for the Usage view."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from . import labels, spend


def _record(provider: str, lanes: List[str], window: str, used_pct: Optional[float],
            remaining: Optional[float], unit: Optional[str], resets_at: Optional[str],
            source: str, now: float, note: Optional[str] = None) -> Dict[str, Any]:
    return {"provider": provider, "lanes": lanes, "window": window,
            "used_pct": used_pct, "remaining": remaining, "unit": unit,
            "resets_at": resets_at, "source": source,
            "as_of": datetime.fromtimestamp(now, timezone.utc).isoformat(), "note": note}


def _utc_epoch(value: Any, now: float, relative: bool = True) -> Optional[str]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(now + value if relative else value, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
            except ValueError:
                from email.utils import parsedate_to_datetime
                try:
                    return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError, OverflowError):
                    return None
    return None


WINDOW_MINUTES = {"5-hour": 300, "weekly": 10080}
_CODEX_WINDOWS = (("primary", "5-hour"), ("secondary", "weekly"))
_CODEX_WINDOW_BY_MINUTES = {minutes: window for window, minutes in WINDOW_MINUTES.items()}


def _codex_window(label: str, minutes: Any) -> str:
    """Use the duration when a known window arrives under a different key."""
    return _CODEX_WINDOW_BY_MINUTES.get(_minutes(minutes), label)


def _codex_limits(item: Any, now: float) -> Dict[str, Dict[str, Any]]:
    payload = item.get("payload", item) if isinstance(item, dict) else {}
    # The current codex CLI puts rate_limits beside payload.info (token
    # counts); older ones put it inside info. Look in both.
    limits = None
    for holder in (payload, payload.get("info") if isinstance(payload, dict) else None):
        if isinstance(holder, dict) and isinstance(holder.get("rate_limits"), dict):
            limits = holder["rate_limits"]
            break
    if not isinstance(limits, dict):
        return {}
    observed = _observed(item)
    observed_at = _parse(observed)
    anchor = now if observed_at is None else observed_at
    found = {}
    for key, label in _CODEX_WINDOWS:
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            minutes = _minutes(window.get("window_minutes"))
            reset = window.get("resets_at")
            relative = reset is None
            if reset is None:
                reset = window.get("resets_in_seconds")
            reading = {"used": float(used), "reset": _utc_epoch(reset, anchor, relative),
                       "minutes": minutes, "observed": observed}
            reported_label = _CODEX_WINDOW_BY_MINUTES.get(minutes)
            # AI-REVIEW 2026-11-28 [claude-haiku-5-5] 7245907095 (Elder, PR #3711):
            # A positional fallback fills an empty window, while a reported length takes precedence.
            if reported_label is None:
                found.setdefault(label, reading)
            else:
                found[reported_label] = reading
    return found


def _minutes(value: Any) -> Optional[float]:
    """A window length in minutes, or None when codex did not give one."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _observed(item: Any) -> Optional[str]:
    """When codex wrote the session line, in UTC: the reading's real age. The
    record's as_of is when the station collected it, so a reading from a
    codex that last ran days ago looked minutes old on the Usage view."""
    stamp = item.get("timestamp") if isinstance(item, dict) else None
    moment = parse_time(stamp)
    return moment.isoformat() if moment is not None else None


# The newest reading is at the end of the newest session file. Reading every
# session on every station pass parsed 4.4 GB (770 files) on the lane machine
# on 2026-10-14, so only the newest files are opened, and only their tails.
SESSION_FILES = 8
SESSION_TAIL = 512 * 1024


def _newest_sessions(sessions: Path) -> List[Path]:
    dated = []
    for path in sessions.glob("**/*.jsonl"):
        try:
            dated.append((path.stat().st_mtime, str(path), path))
        except OSError:
            continue
    dated.sort(reverse=True)
    return [path for _, _, path in dated[:SESSION_FILES]]


def _tail_lines(path: Path) -> List[str]:
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - SESSION_TAIL))
        lines = stream.read().decode("utf-8", "replace").splitlines()
    # A tail that starts mid-file starts mid-line.
    return lines[1:] if size > SESSION_TAIL else lines


def _read_codex_sessions(sessions: Path, now: float) -> Dict[str, Dict[str, Any]]:
    """The newest reading of each window from the bounded session tails."""
    readings = {}
    for path in _newest_sessions(sessions):
        try:
            lines = _tail_lines(path)
        except OSError:
            continue
        for line in reversed(lines):
            try:
                found = _codex_limits(json.loads(line), now)
            except ValueError:
                continue
            for window, reading in found.items():
                readings.setdefault(window, reading)
            if len(readings) == len(_CODEX_WINDOWS):
                return readings
    return readings


def codex_records(lanes: List[str], sessions: Path, now: float,
                  home: Optional[str] = None) -> List[Dict[str, Any]]:
    sessions_dir_exists = sessions.is_dir()
    found = _read_codex_sessions(sessions, now) if sessions_dir_exists else {}
    records = []
    for window, data in found.items():
        record = _record("codex", lanes, window, data["used"], None, "percent", data["reset"],
                         "codex session logs", now)
        record["window_minutes"] = data["minutes"]
        record["observed_at"] = data["observed"]
        records.append(record)
    # Lane sessions can live outside the station's Codex home. Use the
    # forwarded reading for each window without a current local reading.
    if home is not None:
        records = with_forwarded_codex(home, records, lanes, now)
        if not sessions_dir_exists and len(records) < len(_CODEX_WINDOWS):
            records.extend(_unavailable_codex_meter_rows(home, records, lanes, now))
    note = ("rate-limit fields not found" if sessions_dir_exists
            else "no codex session logs on this machine")
    return records or [_record("codex", lanes, "all", None, None, None, None,
                               "codex session logs", now, note)]


# No Anthropic API reads the remaining prepaid credit: the Admin API's usage
# and cost reports give spend, not the balance, and need an admin key. The
# balance is the console's figure, set by the operator.
BUDGET_ASK = ("budget is not configured: no Anthropic API reads the prepaid credit balance, "
              "so set LOOM_ANTHROPIC_BUDGET_USD to the console's balance and "
              "LOOM_ANTHROPIC_BUDGET_SINCE to the day it was read, in the lane machine's "
              "environment (lanes/mac/install.sh)")
OUT_OF_CREDIT = "out of credit"


def anthropic_records(home: str, lanes: List[str], env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
    budget = spend.Budget.from_env(env)
    summary = spend.summarize(home, budget, now)
    if budget.usd is None:
        spent = "spent USD %.2f recorded" % summary.spent
        no_topup = [value.lower() for value in env.get("LOOM_NO_TOPUP", "").replace(",", " ").split()]
        if "anthropic" in no_topup:
            return [_record("anthropic", lanes, "credit", 100.0, 0.0, "USD", None,
                            "LOOM_NO_TOPUP", now,
                            "no top-up: anthropic credit is recorded as used up; %s" % spent)]
        if lanes and all(OUT_OF_CREDIT in (_limit_hold(home, lane, now) or {}).get("reason", "")
                         for lane in lanes):
            # The provider itself refused every slot for low credit: the
            # credit is used up, whatever the budget would have said.
            return [_record("anthropic", lanes, "credit", 100.0, 0.0, "USD", None,
                            "lane heartbeats", now,
                            "every anthropic slot reports out of credit; %s; %s" % (spent, BUDGET_ASK))]
        return [_record("anthropic", lanes, "credit", None, None, "USD", None,
                        "bus/spend.py", now, "%s; %s" % (BUDGET_ASK, spent))]
    pct = min(100.0, max(0.0, summary.spent / budget.usd * 100)) if budget.usd else 100.0
    return [_record("anthropic", lanes, "credit", pct, summary.remaining, "USD",
                    _utc_epoch(budget.expires, now) if budget.expires else None,
                    "bus/spend.py", now, "floor USD %.2f" % budget.floor)]


# -- limit holds from the lane heartbeats ---------------------------------
# The runner writes each lane's heartbeat (state/usage/<lane>.json): a lane
# held at a limit says "limit: <why>; ... until <time>" with retry_at, the
# reset its CLI printed (lanes/agent_cli.sh classify_failure). That is the
# fallback when no CLI usage meter is available. The last hold seen is kept
# beside the heartbeat so the Usage view can show it after the hold lifts.
HOLD_UNTIL = re.compile(r";\s*(?:lane waits|unavailable) until (\S+)")


def _beat(home: str, lane: str) -> Optional[Dict[str, Any]]:
    try:
        beat = json.loads((Path(home) / "state" / "usage" / (lane + ".json")).read_text())
    except (OSError, ValueError):
        return None
    return beat if isinstance(beat, dict) else None


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _limit_hold(home: str, lane: str, now: float) -> Optional[Dict[str, Any]]:
    """The lane's current limit hold, {"reason", "until", "at"}, or None."""
    beat = _beat(home, lane)
    if beat is None or beat.get("available") is not False:
        return None
    reason = beat.get("reason")
    if not isinstance(reason, str) or not reason.startswith("limit:"):
        return None
    until = _epoch(beat.get("retry_at"))
    if until is not None and until <= now:
        return None
    why = HOLD_UNTIL.sub("", reason[len("limit:"):]).strip() or "a provider limit"
    return {"reason": why[:300], "until": until, "at": _epoch(beat.get("at")) or now}


def _remember(home: str, lane: str, hold: Dict[str, Any], *, persist: bool = True) -> Dict[str, Any]:
    """Keep the hold as the lane's last limit; the same hold keeps the time it
    was first seen."""
    path = Path(home) / "state" / "usage" / (lane + ".last-limit.json")
    last = _last_limit(home, lane)
    if last and last.get("until") == hold["until"] and last.get("reason") == hold["reason"]:
        return last
    row = {"lane": lane, "reason": hold["reason"], "until": hold["until"], "seen": hold["at"]}
    if not persist:
        return row
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(row) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass
    return row


def _last_limit(home: str, lane: str) -> Optional[Dict[str, Any]]:
    try:
        row = json.loads((Path(home) / "state" / "usage" / (lane + ".last-limit.json")).read_text())
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and isinstance(row.get("reason"), str) else None


def _iso(at: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None


def limit_records(
    provider: str, *, persist: bool = True,
) -> Callable[[str, List[str], Dict[str, str], float], List[Dict[str, Any]]]:
    """A "limit" reading per lane: limited until the reset while the lane is
    held, else the last limit seen and when it lifted, else none seen."""
    def adapter(home: str, slots: List[str], _env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
        records = []
        for slot in slots:
            hold = _limit_hold(home, slot, now)
            last = _remember(home, slot, hold, persist=persist) if hold else _last_limit(home, slot)
            if hold:
                note = "limited: %s" % hold["reason"]
            elif last:
                note = "last limit: %s" % last["reason"]
            else:
                note = "no limit seen"
            row = _record(provider, [slot], "limit", None, None, None,
                          _iso(_epoch(last.get("until"))) if last else None,
                          "lane heartbeat", now, note)
            row["observed_at"] = _iso(_epoch(last.get("seen"))) if last else None
            records.append(row)
        return records
    return adapter


def _cli_meter_records(provider: str, home: str, slots: List[str], now: float, *,
                       persist: bool = True) -> List[Dict[str, Any]]:
    """Use a lane's latest CLI /usage reading; retain limit history if absent."""
    meter = _newest_meter(home, slots)
    if meter is None:
        rows = limit_records(provider, persist=persist)(home, slots, {}, now)
        for row in rows:
            if row.get("note") == "no limit seen":
                row["note"] = "no CLI /usage reading yet; no limit seen"
        return rows
    rows = _meter_records(provider, home, slots, now)
    if rows and rows[0].get("used_pct") is not None:
        return rows
    return [_record(provider, slots, "all", None, None, None, None,
                    str(meter.get("source") or "CLI /usage"), now,
                    "CLI usage read failed: %s" % (meter.get("error") or "no usage windows"))]


def _remote_records(home: str, slots: List[str], _env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
    """A remote lane (muse) reports only a heartbeat, which the station keeps
    in state/station/remote-status.json: no usage figure or limit reaches
    Loom, so the reading says so and how old the heartbeat is."""
    try:
        saved = json.loads((Path(home) / "state" / "station" / "remote-status.json").read_text())
    except (OSError, ValueError):
        saved = {}
    records = []
    for slot in slots:
        cached = saved.get(slot) if isinstance(saved, dict) else None
        at = _epoch(cached.get("heartbeat")) if isinstance(cached, dict) else None
        note = ("the remote lane reports no usage or limit to Loom; last heartbeat %s"
                % (_iso(at) if at is not None else "not seen"))
        row = _record(slot, [slot], "limit", None, None, None, None, "remote heartbeat", now, note)
        row["observed_at"] = _iso(at)
        records.append(row)
    return records


def _not_exposed(provider: str, lanes: List[str], now: float) -> List[Dict[str, Any]]:
    return [_record(provider, lanes, "all", None, None, None, None,
                    "not exposed", now, NO_METER.get(provider, "not exposed yet"))]


# Providers checked for a read-only usage, credit or rate-limit meter that the
# lane's own credentials can read, and found to have none (loom#812). The
# Usage view shows the reason instead of a bare unknown.
NO_METER = {
    "zai": ("no meter: provider exposes no usage. Z.ai documents no usage or quota endpoint "
            "for API keys; its quota monitor covers the GLM Coding Plan only"),
    "zen": ("no meter: provider exposes no usage. OpenCode Zen's free models run without "
            "a key and have no usage endpoint"),
    "copilot": ("no meter: provider exposes no meter for the lane's token; the lane holds "
                "itself when Copilot says the allowance is spent"),
}


def _newest_meter(home: str, slots: List[str]) -> Optional[Dict[str, Any]]:
    """The newest state/usage/<slot>.meter.json among SLOTS, or None."""
    usage_dir = Path(home) / "state" / "usage"
    found = []
    for slot in slots:
        try:
            row = json.loads((usage_dir / (slot + ".meter.json")).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and isinstance(row.get("at"), (int, float)):
            found.append(row)
    return max(found, key=lambda item: item["at"]) if found else None


def _meter_note(window: Dict[str, Any]) -> Optional[str]:
    used, limit = window.get("used"), window.get("limit")
    if not isinstance(used, (int, float)) or not isinstance(limit, (int, float)):
        return None
    return ("%s of %s %s used" % (_amount(used), _amount(limit), window.get("unit") or "")).strip()


def _daily_amount(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except OverflowError:
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def _meter_records(provider: str, home: str, slots: List[str], now: float) -> List[Dict[str, Any]]:
    """The meter the lane read with its own key (bus/meter.py writes
    state/usage/<slot>.meter.json): the newest file among the slots, one
    reading per window, or one reading that says why there is none."""
    row = _newest_meter(home, slots)
    if row is None:
        return [_record(provider, slots, "all", None, None, None, None, "lane meter", now,
                        "no meter reading yet: the lane reads it with its key on its next pass")]
    return _records_from_meter(provider, slots, now, row)


def _records_from_meter(provider: str, slots: List[str], now: float,
                        row: Dict[str, Any]) -> List[Dict[str, Any]]:
    source = str(row.get("source") or "lane meter")
    observed = datetime.fromtimestamp(row["at"], timezone.utc).isoformat()
    records = []
    for window in row.get("windows") or []:
        if not isinstance(window, dict) or not window.get("window"):
            continue
        label = str(window["window"])
        minutes = window.get("window_minutes")
        if provider == "codex" and label in WINDOW_MINUTES:
            label = _codex_window(label, minutes)
        record = _record(provider, slots, label, window.get("used_pct"),
                         window.get("remaining"), window.get("unit"),
                         _utc_epoch(window.get("resets_at"), now, relative=False),
                         source, now, _meter_note(window))
        if record["window"] == "daily":
            record.update(used=_daily_amount(window.get("used")), limit=_daily_amount(window.get("limit")))
        record["window_minutes"] = minutes
        # Legacy meters omitted the window timestamp and used the file's time.
        # An explicit null or invalid timestamp means the observation time is unknown.
        record["observed_at"] = _utc_epoch(window["at"], now, relative=False) if "at" in window else observed
        records.append(record)
    if records:
        return records
    error = row.get("error") if isinstance(row.get("error"), str) else None
    return [_record(provider, slots, "all", None, None, None, None, source, now,
                    "meter read failed: %s" % (error or "the answer had no meter"))]


def _unavailable_codex_meter_rows(home: str, records: List[Dict[str, Any]], slots: List[str],
                                  now: float) -> List[Dict[str, Any]]:
    """Keep known windows and meter errors visible on a station without session logs."""
    meter = _newest_meter(home, slots)
    if meter is None:
        return []
    try:
        candidates = _records_from_meter("codex", slots, now, meter)
    except (TypeError, ValueError, OverflowError, OSError):
        return []
    missing = {window for _, window in _CODEX_WINDOWS} - {row["window"] for row in records}
    if not records:
        missing.add("all")
    return [{**row, "used_pct": None} for row in candidates if row["window"] in missing]


def _codex_windows_needing_meter(records: List[Dict[str, Any]], now: float) -> Dict[str, Optional[int]]:
    missing: Dict[str, Optional[int]] = dict.fromkeys(window for _, window in _CODEX_WINDOWS)
    for index, row in enumerate(records):
        window = row.get("window")
        if row.get("provider") != "codex" or not isinstance(window, str) or window not in missing:
            continue
        if current_window_reading(row, now) is None:
            missing[window] = index
        else:
            del missing[window]
    return missing


def _matching_codex_meters(home: str, records: List[Dict[str, Any]], slots: List[str], now: float,
                           missing: Dict[str, Optional[int]]) -> Dict[str, tuple[float, Dict[str, Any]]]:
    available: Dict[str, tuple[float, Dict[str, Any]]] = {}
    for slot in slots:
        try:
            meter_rows = _meter_records("codex", home, [slot], now)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        for row in meter_rows:
            window = row["window"]
            if window not in missing:
                continue
            reading = current_window_reading(row, now)
            if reading is None:
                continue
            index = missing[window]
            if index is not None:
                minutes = _daily_amount(records[index].get("window_minutes"))
                if minutes and minutes != row["window_minutes"]:
                    continue
            _, observed, _, _ = reading
            if window not in available or observed > available[window][0]:
                available[window] = (observed, row)
    return available


def with_forwarded_codex(home: str, records: List[Dict[str, Any]], slots: List[str],
                         now: float) -> List[Dict[str, Any]]:
    """Fill missing or unusable Codex windows from the configured lane meters."""
    if not slots:
        return records
    missing = _codex_windows_needing_meter(records, now)
    if not missing:
        return records
    available = _matching_codex_meters(home, records, slots, now, missing)
    if not available:
        return records
    result = list(records)
    for window, (_, row) in available.items():
        index = missing[window]
        fields = {key: row[key] for key in ("used_pct", "resets_at", "observed_at", "window_minutes")}
        if index is None:
            template = _record("codex", slots, window, None, None, "percent", None,
                               "codex lane meter", now)
            template.update(host=this_host(), holds=lane_holds(home, slots))
            result.append({**template, **fields})
        else:
            result[index] = {**records[index], **fields, "source": "codex lane meter", "note": None}
    return [row for row in result if (row.get("provider"), row.get("window")) != ("codex", "all")]


def _amount(value: float) -> str:
    return ("%d" % value) if float(value).is_integer() else ("%.2f" % value)


def _provider_groups(lane_names: List[str]) -> Dict[str, List[str]]:
    grouped: Dict[str, List[str]] = {}
    for lane in lane_names:
        if lane in labels.REMOTE_LANES:
            provider = lane
        elif lane.startswith("anthropic"):
            provider = "anthropic"
        elif lane.startswith("codex"):
            provider = "codex"
        elif lane.startswith("opencode-go"):
            provider = "opencode-go"
        elif lane.startswith("spark"):
            provider = "spark"
        elif lane.startswith("free-"):
            provider = "free"
        elif lane.startswith("claude"):
            provider = "claude"
        else:
            provider = lane
        grouped.setdefault(provider, []).append(lane)
    return grouped


def _collect_provider(provider: str, slots: List[str], registry: Dict[str, Any],
                      home: str, env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
    adapter = registry.get(provider)
    if adapter:
        return adapter(home, slots, env, now)
    return _not_exposed(provider, slots, now)


def this_host() -> str:
    """The machine collecting, as its short name: a reading says where it was
    read, since codex's figures come from that machine's session logs."""
    return platform.node().split(".")[0][:100] or "unknown"


def collect(home: str, env: Optional[Dict[str, str]] = None, now: Optional[float] = None,
            lane_names: Optional[List[str]] = None,
            sessions: Optional[Path] = None,
            adapters: Optional[Dict[str, Callable[[str, List[str], Dict[str, str], float], List[Dict[str, Any]]]]] = None,
            host: Optional[str] = None) -> List[Dict[str, Any]]:
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    host = this_host() if host is None else host
    lane_names = labels.LANES if lane_names is None else lane_names
    grouped = _provider_groups(lane_names)
    records = []
    registry = {
        "anthropic": lambda _home, slots, settings, stamp: anthropic_records(_home, slots, settings, stamp),
        "codex": lambda _home, slots, settings, stamp: codex_records(
            slots, sessions or Path(settings.get("LOOM_CODEX_SESSIONS")
                                    or Path.home() / ".codex" / "sessions"), stamp, _home),
        "opencode-go": _opencode_records,
        "spark": _spark_records,
        "claude": lambda _home, slots, _settings, stamp: _cli_meter_records("claude", _home, slots, stamp),
        "agy": lambda _home, slots, _settings, stamp: _cli_meter_records("agy", _home, slots, stamp),
        "openrouter": lambda _home, slots, _settings, stamp: _meter_records("openrouter", _home, slots, stamp),
        "workersai": lambda _home, slots, _settings, stamp: _meter_records("workersai", _home, slots, stamp),
    }
    registry.update({lane: _remote_records for lane in labels.REMOTE_LANES})
    registry.update(adapters or {})
    for provider, slots in grouped.items():
        try:
            records.extend(_collect_provider(provider, slots, registry, home, env, now))
        except Exception as err:
            records.append(_record(provider, slots, "all", None, None, None, None,
                                   "adapter", now, "adapter error: %s" % type(err).__name__))
    records.extend(runner_resource_records(home, now))
    for record in records:
        record["holds"] = lane_holds(home, record.get("lanes") or [])
        record["host"] = host
    return records


def runner_resource_records(home: str, now: float) -> List[Dict[str, Any]]:
    """One reading per repo from the runner reports' resource files
    (logs/<slot>/<ticket>.resources.json, lanes/k8s/lane_job.py run):
    the largest peak memory, CPU and wall time seen for that repo, as a
    "run" window reading the Usage view shows per repo."""
    logs = Path(home) / "logs"
    best: Dict[str, Dict[str, Any]] = {}
    if not logs.is_dir():
        return []
    for path in sorted(logs.glob("*/*.resources.json")):
        try:
            row = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        repo = row.get("repo")
        if not isinstance(repo, str) or not repo:
            continue
        peak = row.get("peak_mem_mib")
        cores = row.get("peak_cpu_cores")
        wall = row.get("wall_s")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (peak, cores, wall)):
            continue
        at = row.get("at")
        at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else now
        lane = row.get("lane") if isinstance(row.get("lane"), str) and row.get("lane") else path.parent.name
        prev = best.get(repo)
        if prev is None or float(peak) > float(prev["peak_mem_mib"]):
            best[repo] = {"repo": repo, "lane": lane, "at": at, "peak_mem_mib": float(peak),
                          "peak_cpu_cores": float(cores), "wall_s": float(wall)}
    out = []
    for repo in sorted(best):
        item = best[repo]
        record = _record(repo, [item["lane"]], "run", None, None, None, None,
                         "runner cgroup", item["at"],
                         "peak %.0f MiB, %.2f cores, %.0fs" % (item["peak_mem_mib"],
                                                                 item["peak_cpu_cores"], item["wall_s"]))
        record.update(item)
        out.append(record)
    return out


def lane_holds(home: str, lanes: List[str]) -> Dict[str, str]:
    """Why each unavailable lane is held, from its own heartbeat file
    (state/usage/<lane>.json, written by lanes/run_lane.sh), for the
    dashboard's lane cards. Lanes that are available, or unreadable, are left
    out."""
    holds: Dict[str, str] = {}
    for lane in lanes:
        try:
            beat = json.loads((Path(home) / "state" / "usage" / (lane + ".json")).read_text())
        except (OSError, ValueError):
            continue
        reason = beat.get("reason") if isinstance(beat, dict) else None
        if isinstance(beat, dict) and beat.get("available") is False and isinstance(reason, str) and reason:
            holds[lane] = reason[:300]
    return holds


def _opencode_records(home: str, slots: List[str], _env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
    p = Path(home) / "state" / "usage"
    samples = []
    for slot in slots:
        try:
            row = json.loads((p / (slot + ".provider-limit.json")).read_text())
            samples.append(row)
        except (OSError, ValueError):
            pass
    records = _meter_records("opencode-go", home, slots, now) if _newest_meter(home, slots) else []
    if samples:
        row = max(samples, key=lambda x: x.get("at", 0))
        records.append(_record("opencode-go", slots, "last 429", None, None, None,
                               _utc_epoch(row.get("retry_after"), now), "lane probe", now,
                               "limitName: %s" % row.get("limit_name", "unknown")))
    return records or [_record("opencode-go", slots, "all", None, None, None, None,
                               "lane probe", now, "not exposed")]


def _spark_records(home: str, slots: List[str], _env: Dict[str, str], now: float) -> List[Dict[str, Any]]:
    usage_dir = Path(home) / "state" / "usage"
    records = []
    for slot in slots:
        source = "state/usage/%s.limit" % slot
        try:
            fields = (usage_dir / (slot + ".limit")).read_text().split()
            until = float(fields[0])
            if until <= now:
                raise ValueError("hold has expired")
            reason = " ".join(fields[1:]) or None
            records.append(_record("spark", [slot], "thermal hold", None, None, "seconds",
                                   _utc_epoch(until, now, relative=False), source, now, reason))
        except (OSError, ValueError, IndexError):
            records.append(_record("spark", [slot], "thermal hold", None, None, None, None,
                                   source, now, "no active hold"))
    return records


def write(home: str, records: List[Dict[str, Any]]) -> str:
    path = os.path.join(home, "state", "usage", "limits.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(records, stream, indent=2)
        stream.write("\n")
    os.replace(tmp, path)
    return path


# The snapshot the station uploads (POST /api/usage), kept on its own disk on
# every pass. In the cluster the station cannot reach the dashboard: its lane
# containers share its network, and the dashboard is one of their must-stay-
# closed egress probes (#3712). A relay in a pod of its own reads this file and
# uploads it. Host-local: state/usage/ stays a file under every state backend
# (bus/state_store.py HOST_LOCAL_PREFIXES).
SPOOL_FILE = "dashboard-upload.json"


def spool_path(home: str) -> str:
    return os.path.join(home, "state", "usage", SPOOL_FILE)


def write_spool(home: str, readings: List[Dict[str, Any]], now: float) -> str:
    """Replace the spool with this pass's upload body and the time it was made."""
    path = spool_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump({"written_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                   "readings": readings}, stream)
        stream.write("\n")
    os.replace(tmp, path)
    return path


def read_snapshot(home: str) -> List[Dict[str, Any]]:
    try:
        rows = json.loads((Path(home) / "state" / "usage" / "limits.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


# -- the command line -----------------------------------------------------
# A reading older than this, or from a window that has reset since, is not
# current.
STALE_AFTER = 2 * 3600
# A lane heartbeat this fresh means the lane runners write here: this is the
# lane machine (bus/station.py HEARTBEAT_MAX_AGE).
HEARTBEAT_FRESH = 600
LIVE_PATH = "/api/usage"


def parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.astimezone(timezone.utc) if moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def span(seconds: float) -> str:
    """A duration in its two largest units: 6d 6h, 3h 12m, 8m."""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return "%dd %dh" % (days, hours)
    if hours:
        return "%dh %dm" % (hours, minutes)
    return "%dm" % minutes if minutes else "under 1m"


def _parse(value: Any) -> Optional[float]:
    moment = parse_time(value)
    return moment.timestamp() if moment is not None else None


def observation_time(row: Dict[str, Any]) -> Optional[float]:
    """Use the collection time only for legacy rows with no observation field."""
    return _parse(row.get("observed_at", row.get("as_of")))


def current_window_reading(row: Dict[str, Any], now: float) -> Optional[tuple[float, float, float, float]]:
    """Return used share, observation, reset, and elapsed share for a current window."""
    # Meter timestamps are stored as ISO datetimes with microsecond precision.
    now = round(now, 6)
    used = _daily_amount(row.get("used_pct"))
    minutes = _daily_amount(row.get("window_minutes"))
    observed = observation_time(row)
    reset = _parse(row.get("resets_at"))
    if used is None or used > 100 or not minutes or observed is None or reset is None:
        return None
    length = minutes * 60
    if not math.isfinite(length):
        return None
    start = reset - length
    if now >= reset or not max(start, now - STALE_AFTER) <= observed <= now:
        return None
    return used, observed, reset, (now - start) / length * 100


def staleness_reason(used: Optional[float], reset: Optional[float], observed: Optional[float],
                     now: float, window: Optional[str] = None) -> Optional[str]:
    """Why a reading cannot be taken as current, or None."""
    if observed is None:
        return "observation time unknown" if used is not None else None
    if observed > now:
        return "observation time is in the future"
    if used is not None and reset is not None and reset <= now and window != "credit":
        # The window rolled over after the reading: its figure is history.
        ago = "now" if reset == now else span(now - reset) + " ago"
        return "the window reset %s, after this reading" % ago
    if now - observed > STALE_AFTER:
        return "read %s ago" % span(now - observed)
    return None


def stale_reason(row: Dict[str, Any], now: float) -> Optional[str]:
    """Why a reading's figure cannot be taken as current, or None."""
    return staleness_reason(
        row.get("used_pct"),
        _parse(row.get("resets_at")),
        observation_time(row),
        now,
        window=row.get("window"),
    )


def preferred_weekly_lanes(rows: List[Dict[str, Any]], now: float) -> set[str]:
    """Lanes with a fresh, under-half weekly window about to reset."""
    preferred, limited = set(), set()
    for row in rows:
        used = row.get("used_pct")
        reset = _parse(row.get("resets_at"))
        lanes = row.get("lanes")
        if (not isinstance(used, (int, float)) or isinstance(used, bool)
                or not isinstance(lanes, list) or stale_reason(row, now)):
            continue
        slots = {lane for lane in lanes if isinstance(lane, str)}
        if used >= 100:
            limited.update(slots)
        if row.get("window") == "weekly" and 0 <= used < 50 and reset is not None and 0 < reset - now < 86400:
            preferred.update(slots)
    return preferred - limited


def newest_heartbeat(home: str) -> Optional[float]:
    """The newest lane heartbeat time under home, or None."""
    newest = None
    for path in (Path(home) / "state" / "usage").glob("*.json"):
        if (path.name.endswith((".provider-limit.json", ".last-limit.json"))
                or path.name in ("limits.json", SPOOL_FILE)):
            continue
        try:
            beat = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        at = _epoch(beat.get("at")) if isinstance(beat, dict) else None
        if at is not None and (newest is None or at > newest):
            newest = at
    return newest


def table(records: List[Dict[str, Any]], now: float) -> List[str]:
    lines = ["provider\tlanes\twindow\tused\tremaining\tresets_at\tas_of\thost\tnote"]
    for row in records:
        stale = stale_reason(row, now)
        used = "unknown" if row.get("used_pct") is None else "%.1f%%" % row["used_pct"]
        lines.append("%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s" % (
            row.get("provider"), ",".join(row.get("lanes") or []), row.get("window"),
            used + (" (stale: %s)" % stale if stale else ""),
            "unknown" if row.get("remaining") is None else row["remaining"],
            row.get("resets_at") or "unknown", row.get("observed_at") or row.get("as_of") or "unknown",
            row.get("host") or "unknown", row.get("note") or ""))
    return lines


def fuel_line(rows: List[Dict[str, Any]], now: float) -> str:
    """A journal line from numeric weekly readings and their reset times."""
    figures = []
    for row in rows:
        used, lanes = row.get("used_pct"), row.get("lanes")
        if (row.get("window") != "weekly" or not isinstance(lanes, list)
                or not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= used <= 100):
            continue
        names = ", ".join(lane for lane in lanes if lane in labels.LANES)
        if not names:
            continue
        reset = _iso(_parse(row.get("resets_at")))
        stale = stale_reason(row, now)
        figures.append("%s weekly %g%% used, resets %s%s" % (
            names, used, reset.replace("+00:00", "Z") if reset else "at an unknown time",
            " (stale: %s)" % stale if stale else ""))
    return "- Fuel: " + " / ".join(figures) if figures else ""


def live_url(env: Dict[str, str]) -> str:
    """The dashboard's usage read, from LOOM_TRANSCRIPT_URL, or empty."""
    from .brain_memory import dashboard_url
    url = env.get("LOOM_TRANSCRIPT_URL", "").strip()
    return dashboard_url(url, LIVE_PATH) if url else ""


def _live_token(env: Dict[str, str]) -> str:
    """The read-only LOOM_HANDOFF_TOKEN a remote brain holds, else the upload
    token at LOOM_TRANSCRIPT_TOKEN_SSM, as the lane machine reads it."""
    token = env.get("LOOM_HANDOFF_TOKEN", "").strip()
    if token:
        return token
    ssm = env.get("LOOM_TRANSCRIPT_TOKEN_SSM", "").strip()
    if not ssm:
        return ""
    from . import station  # station imports this module
    return station.read_ssm(ssm, env.get("LOOM_AWS_REGION", "").strip() or "us-east-1")


def fetch_live(url: str, token: str, proxy: str = "") -> Dict[str, Any]:
    from .brain_memory import fetch_json
    return fetch_json(url, token, "usage", proxy)


def _live(env: Dict[str, str], now: float) -> int:
    url = live_url(env)
    proxy = env.get("LOOM_TAILNET_PROXY", "").strip()
    if not url:
        print("the live usage read needs LOOM_TRANSCRIPT_URL (the dashboard) and "
              "LOOM_HANDOFF_TOKEN or LOOM_TRANSCRIPT_TOKEN_SSM", file=sys.stderr)
        return 1
    try:
        token = _live_token(env)
        if not token:
            print("the live usage read needs LOOM_HANDOFF_TOKEN or LOOM_TRANSCRIPT_TOKEN_SSM",
                  file=sys.stderr)
            return 1
        # The dashboard is tailnet-only: a remote brain reads it through its
        # tailnet proxy, like its other tailnet reads (docs/MUSE.md).
        packet = fetch_live(url, token, proxy=proxy)
    # The fetch's errors never carry the URL, the proxy or the token.
    except OSError as err:
        print("could not read the live usage snapshot: %s%s" % (err, "" if proxy else (
            "; the dashboard is tailnet-only, so off the tailnet set LOOM_TAILNET_PROXY "
            "to the tailnet proxy for this read")), file=sys.stderr)
        return 1
    except subprocess.SubprocessError as err:
        print("could not read the dashboard token (%s)" % type(err).__name__, file=sys.stderr)
        return 1
    rows = [row for row in packet.get("readings") or [] if isinstance(row, dict)]
    received = _parse(packet.get("received_at"))
    if received is None:
        print("The dashboard holds no usage snapshot yet: the station has not uploaded one "
              "since the dashboard started.")
        return 1
    age = now - received
    print("Live snapshot the station uploaded at %s (%dm ago)%s." % (
        packet["received_at"], age // 60,
        "; over %dh old, so the station has stopped uploading" % (STALE_AFTER // 3600)
        if age > STALE_AFTER else ""))
    print("\n".join(table(rows, now)))
    fuel = fuel_line(rows, now)
    if fuel:
        print(fuel)
    return 0


def main(argv: Optional[List[str]] = None, env: Optional[Dict[str, str]] = None,
         now: Optional[float] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bus.usage")
    parser.add_argument("--live", action="store_true",
                        help="print the station's live snapshot from the dashboard (GET /api/usage), "
                             "through LOOM_TAILNET_PROXY when it is set")
    args = parser.parse_args(argv)
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    if args.live:
        return _live(env, now)
    home = env.get("LOOM_HOME") or os.path.join(os.path.expanduser("~"), "loom")
    newest = newest_heartbeat(home)
    if newest is None or now - newest > HEARTBEAT_FRESH:
        # Off the lane machine every file here is a leftover nothing
        # refreshes: printing it as current misled a remote brain (loom#813).
        print("No lane on this machine wrote a heartbeat in the last %d minutes (newest: %s), so "
              "this is not the lane machine and its usage files are not current. Read the live "
              "snapshot with `python3 -m bus.usage --live` or the dashboard's /usage page."
              % (HEARTBEAT_FRESH // 60, _iso(newest) or "none"))
        return 1
    records = collect(home, env=env, now=now)
    write(home, records)
    print("\n".join(table(records, now)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
