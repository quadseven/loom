"""The org chart page (/org): the operator, the mastermind, every lead conf,
every live worker and every engine from the home page's snapshot.

Reads only from the snapshot the dashboard already holds - no new external
reads. Each idle or blocked node shows one reason from the fixed set
(paced, Spark budget full, waiting on the operator, waiting on review,
nothing ready, down) with the specific account, ticket or PR named. A worker
with no state change past its stall time and a lead past its pass cadence are
marked as stuck.
"""
from __future__ import annotations

import html
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Fixed set of reasons an idle or blocked node can carry.
REASONS = ("paced", "Spark budget full", "waiting on the operator",
           "waiting on review", "nothing ready", "down")


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _login(value: Any) -> str:
    """The lower-case login of a user object or login string, or ""."""
    if isinstance(value, dict):
        value = value.get("login")
    login = str(value or "").strip().lower()
    return login


def _trusted_logins(env: Optional[Dict[str, str]] = None) -> List[str]:
    """The operator logins from LOOM_BRIEF_AUTHORS."""
    env = env or os.environ
    raw = str(env.get("LOOM_BRIEF_AUTHORS") or "")
    logins = []
    for token in raw.replace(",", " ").split():
        token = token.strip()
        if token:
            logins.append(token.lower())
    return logins


def _stamp(value: Any) -> Optional[datetime]:
    """A UTC datetime from an ISO stamp, an epoch number, or None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        import re
        if re.fullmatch(r"[0-9]{9,}(?:\.[0-9]+)?", text):
            return datetime.fromtimestamp(float(text), timezone.utc)
        return datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T", 1))
    except (ValueError, OverflowError, OSError):
        return None


def _ago(then: Optional[datetime], now: float) -> str:
    if then is None:
        return "never"
    seconds = max(0, int(now - then.timestamp()))
    if seconds < 90:
        return "just now"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return "%d %s ago" % (seconds // size, unit)
    return "just now"


def _ticket_href(repo: str, number: int) -> str:
    from urllib.parse import quote
    return "/t/%s/%d" % (quote(str(repo), safe="/"), int(number))


def _extract_operator(env: Optional[Dict[str, str]] = None,
                      floor_context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The operator from LOOM_BRIEF_AUTHORS, or the floor context's operator."""
    env = env or os.environ
    logins = _trusted_logins(env)
    if logins:
        return {"login": logins[0], "kind": "operator", "source": "LOOM_BRIEF_AUTHORS"}
    if floor_context:
        op = floor_context.get("operator")
        if op:
            return {"login": _login(op), "kind": "operator", "source": "floor_context"}
    return None


def _extract_mastermind(floor_context: Optional[Dict[str, Any]] = None,
                        goal_context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The mastermind from the floor or goal context."""
    for ctx in (floor_context, goal_context):
        if not ctx:
            continue
        mm = ctx.get("mastermind")
        if mm:
            return {"login": _login(mm), "kind": "mastermind", "source": "context"}
    return None


def _extract_leads(lanes: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Lead confs from lane data. Each lane row may name a lead."""
    leads = []
    seen = set()
    for item in lanes or []:
        if not isinstance(item, dict):
            continue
        lead = item.get("lead") or item.get("owner")
        lead_login = _login(lead)
        if lead_login and lead_login not in seen:
            seen.add(lead_login)
            entry: Dict[str, Any] = {
                "login": lead_login,
                "kind": "lead",
                "lane": item.get("lane", ""),
                "source": "lanes",
            }
            for key in ("last_seen", "cadence_seconds"):
                if item.get(key) is not None:
                    entry[key] = item[key]
            leads.append(entry)
    return leads


def _extract_workers(state: Any) -> List[Dict[str, Any]]:
    """Live workers from the state's workers feed (POST /api/workers)."""
    stored = getattr(state, "workers", None)
    if not isinstance(stored, dict):
        return []
    rows = stored.get("rows") or []
    workers = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        entry: Dict[str, Any] = {
            "name": row.get("name", ""),
            "kind": row.get("kind", "worker"),
            "state": row.get("state", ""),
            "started": row.get("started", 0),
            "last_action": row.get("last_action", ""),
            "url": row.get("url", ""),
            "source": "workers feed",
        }
        for key in ("last_state_change", "stall_seconds", "reason", "detail",
                    "account", "ticket", "pr"):
            if row.get(key) is not None:
                entry[key] = row[key]
        workers.append(entry)
    return workers


def _extract_engines(lanes: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Engines from lane data. Each lane row is an engine."""
    engines = []
    for item in lanes or []:
        if not isinstance(item, dict):
            continue
        engines.append({
            "name": item.get("lane", item.get("name", "")),
            "kind": "engine",
            "model": item.get("model", ""),
            "state": item.get("state", ""),
            "reason": item.get("reason", ""),
            "detail": item.get("detail", ""),
            "account": item.get("account", ""),
            "ticket": item.get("ticket"),
            "pr": item.get("pr", ""),
            "source": "lanes",
        })
    return engines


def _detail_from(row: Dict[str, Any]) -> str:
    """The specific account, ticket, PR, or detail string carried by a row."""
    for key in ("detail", "account", "ticket", "pr"):
        value = row.get(key)
        if value:
            return str(value)
    return ""


def _node_reason(node: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The node's own reason mapped into REASONS, if not a neutral state."""
    reason = node.get("reason")
    if reason and reason not in ("available", "no reason", ""):
        return (_map_reason(str(reason)), _detail_from(node))
    return (None, None)


def _reason_from_wait_rows(name: str,
                           wait_rows: Iterable[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Look up a wait reason for a node name in the wait rows."""
    for row in wait_rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("lane") == name or row.get("login") == name or row.get("name") == name:
            cause = row.get("cause") or row.get("reason") or "waiting"
            return (_map_reason(cause), _detail_from(row))
    return (None, None)


def _reason_from_wait_cause_rows(name: str,
                                 wait_cause_rows: Iterable[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Look up a wait reason for a node name in the wait cause rows."""
    for row in wait_cause_rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("lane") == name or row.get("login") == name or row.get("name") == name:
            return (_map_reason(row.get("cause") or "waiting"), _detail_from(row))
    return (None, None)


def _reason_from_usage(name: str,
                       usage_rows: Iterable[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Check usage rows for a Spark budget full condition on a node."""
    for row in usage_rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("lane") == name or row.get("provider") == name:
            used = row.get("used_pct")
            if used is not None and float(used) >= 100:
                return ("Spark budget full", _detail_from(row))
    return (None, None)


def _reason_from_state(node: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Fallback reason for an idle, paced, blocked, or down node."""
    state = str(node.get("state") or "").strip().lower()
    if state in ("idle", "down", "failed", "paced", "blocked"):
        return (_map_reason(state), _detail_from(node))
    return (None, None)


def _classify_reason(node: Dict[str, Any],
                     wait_rows: Iterable[Dict[str, Any]],
                     wait_cause_rows: Iterable[Dict[str, Any]],
                     usage_rows: Iterable[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Classify why a node is idle or blocked. Returns (reason, detail) or
    (None, None) when the node is active."""
    reason, detail = _node_reason(node)
    if reason:
        return (reason, detail)

    name = node.get("login") or node.get("name") or node.get("lane", "")
    reason, detail = _reason_from_wait_rows(name, wait_rows)
    if reason:
        return (reason, detail)

    reason, detail = _reason_from_wait_cause_rows(name, wait_cause_rows)
    if reason:
        return (reason, detail)

    reason, detail = _reason_from_usage(name, usage_rows)
    if reason:
        return (reason, detail)

    return _reason_from_state(node)


def _map_reason(cause: str) -> str:
    """Map a free-text cause to the fixed reason set."""
    cause = str(cause or "").lower()
    if "pace" in cause or "paced" in cause:
        return "paced"
    if "spark" in cause and ("budget" in cause or "full" in cause or "credit" in cause):
        return "Spark budget full"
    if "operator" in cause:
        return "waiting on the operator"
    if "review" in cause:
        return "waiting on review"
    if "nothing" in cause or "ready" in cause or "idle" in cause:
        return "nothing ready"
    return "down"


def _worker_stuck(node: Dict[str, Any], now: float, stall_seconds: int) -> bool:
    """True when a worker has gone past its stall time without a state change."""
    stall = node.get("stall_seconds") or stall_seconds
    changed = _stamp(node.get("last_state_change"))
    if changed is not None:
        return now - changed.timestamp() > stall
    started = node.get("started")
    if started and isinstance(started, (int, float)):
        return now - started > stall and not node.get("last_action", "")
    return False


def _lead_stuck(node: Dict[str, Any], now: float, cadence_seconds: int) -> bool:
    """True when a lead's last seen time is past its pass cadence."""
    cadence = node.get("cadence_seconds") or cadence_seconds
    then = _stamp(node.get("last_seen"))
    return bool(then is not None and now - then.timestamp() > cadence)


def _is_stuck(node: Dict[str, Any], now: float,
              stall_seconds: int = 3600,
              cadence_seconds: int = 3600) -> bool:
    """True when a worker has no state change past its stall time, or a lead
    is past its pass cadence."""
    kind = node.get("kind", "")
    if kind == "worker":
        return _worker_stuck(node, now, stall_seconds)
    if kind == "lead":
        return _lead_stuck(node, now, cadence_seconds)
    return False


def _add_classified_node(nodes: List[Dict[str, Any]],
                         node: Optional[Dict[str, Any]],
                         wait_rows: Iterable[Dict[str, Any]],
                         wait_cause_rows: Iterable[Dict[str, Any]],
                         usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Classify a node's reason and append it to the node list."""
    if node is None:
        return
    reason, detail = _classify_reason(node, wait_rows, wait_cause_rows, usage_rows)
    if reason:
        node["reason"] = reason
        node["detail"] = detail
    nodes.append(node)


def _add_operator_node(nodes: List[Dict[str, Any]],
                       env: Dict[str, str],
                       floor_context: Dict[str, Any],
                       wait_rows: Iterable[Dict[str, Any]],
                       wait_cause_rows: Iterable[Dict[str, Any]],
                         usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Add the operator node from LOOM_BRIEF_AUTHORS or the floor context."""
    operator = _extract_operator(env, floor_context)
    _add_classified_node(nodes, operator, wait_rows, wait_cause_rows, usage_rows)


def _add_mastermind_node(nodes: List[Dict[str, Any]],
                         floor_context: Dict[str, Any],
                         goal_context: Dict[str, Any],
                         wait_rows: Iterable[Dict[str, Any]],
                         wait_cause_rows: Iterable[Dict[str, Any]],
                         usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Add the mastermind node from the floor or goal context."""
    mastermind = _extract_mastermind(floor_context, goal_context)
    _add_classified_node(nodes, mastermind, wait_rows, wait_cause_rows, usage_rows)


def _add_lead_nodes(nodes: List[Dict[str, Any]],
                    lanes: Iterable[Dict[str, Any]],
                    wait_rows: Iterable[Dict[str, Any]],
                    wait_cause_rows: Iterable[Dict[str, Any]],
                    usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Add lead conf nodes from lane data."""
    for lead in _extract_leads(lanes):
        _add_classified_node(nodes, lead, wait_rows, wait_cause_rows, usage_rows)


def _add_worker_nodes(nodes: List[Dict[str, Any]],
                      state: Any,
                      wait_rows: Iterable[Dict[str, Any]],
                      wait_cause_rows: Iterable[Dict[str, Any]],
                      usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Add live worker nodes from the state's workers feed."""
    for worker in _extract_workers(state):
        _add_classified_node(nodes, worker, wait_rows, wait_cause_rows, usage_rows)


def _add_engine_nodes(nodes: List[Dict[str, Any]],
                      lanes: Iterable[Dict[str, Any]],
                      wait_rows: Iterable[Dict[str, Any]],
                      wait_cause_rows: Iterable[Dict[str, Any]],
                      usage_rows: Iterable[Dict[str, Any]]) -> None:
    """Add engine nodes from lane data."""
    for engine in _extract_engines(lanes):
        _add_classified_node(nodes, engine, wait_rows, wait_cause_rows, usage_rows)


def _mark_stuck_nodes(nodes: List[Dict[str, Any]], now: float) -> None:
    """Mark workers with no state change past stall time and leads past their
    pass cadence as stuck."""
    for node in nodes:
        if _is_stuck(node, now):
            node["stuck"] = True


def build_nodes(payload: Dict[str, Any], state: Any,
                env: Optional[Dict[str, str]] = None,
                now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Build the org chart's node list from the snapshot payload."""
    env = env or os.environ
    floor_context = payload.get("floor_context", {}) or {}
    goal_context = payload.get("goal_context", {}) or {}
    lanes = payload.get("lanes", []) or []
    wait_rows = payload.get("wait_rows", []) or []
    wait_cause_rows = payload.get("wait_cause_rows", []) or []
    usage_rows = payload.get("usage", []) or []

    nodes: List[Dict[str, Any]] = []

    _add_operator_node(nodes, env, floor_context, wait_rows, wait_cause_rows, usage_rows)
    _add_mastermind_node(nodes, floor_context, goal_context, wait_rows, wait_cause_rows, usage_rows)
    _add_lead_nodes(nodes, lanes, wait_rows, wait_cause_rows, usage_rows)
    _add_worker_nodes(nodes, state, wait_rows, wait_cause_rows, usage_rows)
    _add_engine_nodes(nodes, lanes, wait_rows, wait_cause_rows, usage_rows)

    current = datetime.now(timezone.utc).timestamp() if now is None else now
    _mark_stuck_nodes(nodes, current)

    return nodes


def _node_html(node: Dict[str, Any], now: float) -> str:
    """Render one org chart node as HTML."""
    esc = _esc
    kind = node.get("kind", "node")
    name = esc(node.get("login") or node.get("name") or node.get("lane", ""))
    source = esc(node.get("source", ""))
    parts = ['<div class="org-node org-%s">' % esc(kind)]
    parts.append('<span class="org-name">%s</span>' % name)
    parts.append('<span class="org-source muted">%s</span>' % source)

    reason = node.get("reason")
    if reason:
        detail = esc(node.get("detail", ""))
        parts.append('<span class="org-reason">%s: %s</span>' % (esc(reason), detail))

    if node.get("stuck"):
        parts.append('<span class="org-stuck">stuck</span>')

    state = node.get("state")
    if state:
        parts.append('<span class="org-state">%s</span>' % esc(state))

    last_action = node.get("last_action")
    if last_action:
        parts.append('<span class="org-action">%s</span>' % esc(last_action))

    url = node.get("url")
    if url:
        parts.append('<a href="%s" class="org-link">open</a>' % esc(url))

    started = node.get("started")
    if started and isinstance(started, (int, float)):
        parts.append('<span class="org-time">%s</span>' % _ago(datetime.fromtimestamp(started, timezone.utc), now))

    parts.append('</div>')
    return "".join(parts)


def body_html(payload: Dict[str, Any], state: Any,
              now: Optional[float] = None,
              env: Optional[Dict[str, str]] = None) -> str:
    """The Org Chart view fragment rendered inside the dashboard shell."""
    env = env or os.environ
    current = datetime.now(timezone.utc).timestamp() if now is None else now
    nodes = build_nodes(payload, state, env, now=current)
    esc = html.escape

    by_kind: Dict[str, List[Dict[str, Any]]] = {}
    for node in nodes:
        by_kind.setdefault(node.get("kind", "node"), []).append(node)

    sections = []
    for kind in ("operator", "mastermind", "lead", "worker", "engine"):
        items = by_kind.get(kind, [])
        if not items:
            continue
        rows = "".join(_node_html(node, current) for node in items)
        sections.append(
            '<section class="org-section"><h2 class="org-label">%s</h2><div class="org-grid">%s</div></section>'
            % (esc(kind.title()), rows))

    if not sections:
        sections.append('<p class="empty-state">No org data available yet.</p>')

    return '<section class="org-view">%s</section>' % "".join(sections)


def page_html(payload: Dict[str, Any], state: Any,
              now: Optional[float] = None,
              env: Optional[Dict[str, str]] = None) -> str:
    """The whole Org Chart page wrapped in the dashboard shell."""
    from .shell import page
    return page("Org Chart", "org", body_html(payload, state, now=now, env=env),
                status="stale" if payload.get("stale") else "live")
