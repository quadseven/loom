"""HTML document shell shared by dashboard views."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
import re
import time
from typing import Any


NAV_GROUPS = (
    ("Action", (
        ("needs-you", "Needs you", "/needs-you"),
        ("review-queue", "Review queue", "/review-queue"),
        ("operators", "Operators", "/operators"),
        ("free", "Free to take", "/free"),
    )),
    ("Work", (
        ("floor", "Floor", "/"),
        ("backlog", "Backlog", "/backlog"),
        ("goals", "Goals", "/goals"),
        ("tree", "Tree", "/tree"),
        ("tickets", "Tickets", "/tickets"),
    )),
    ("Station", (
        ("chain", "Command chain", "/chain"),
        ("brain", "Brain", "/brain"),
        ("fleet", "Fleet timeline", "/fleet"),
        ("workers", "Workers and bots", "/workers"),
        ("brains", "Brains", "/brains"),
        ("roster", "Roster", "/roster"),
        ("hot-spots", "Hot spots", "/hot-spots"),
        ("org", "Org chart", "/org"),
    )),
    ("Capacity", (
        ("results", "Results", "/results"),
        ("improving", "Improving", "/improving"),
        ("lanes", "Lanes and models", "/lanes"),
        ("usage", "Usage", "/usage"),
        ("tiers", "Tiers and allowances", "/tiers"),
    )),
)
VIEWS = tuple(view for _, items in NAV_GROUPS for view in items)
MOBILE_TABS = ("floor", "needs-you", "goals", "tickets")
_VIEW_BY_KEY = {key: (label, href) for key, label, href in VIEWS}
_VALID_TICK_STATES = frozenset({"live", "stale", "error", "pending"})
_TICK_STATUS_RE = re.compile(
    r'<(div|span)\s+class="tick-status"\s+data-tick-status\b[^>]*>.*?</time></\1>',
    re.S,
)


@dataclass(frozen=True)
class TickStatus:
    """Normalized global tick freshness state for shell chrome and JSON APIs."""

    state: str
    label: str
    detail: str
    refreshed_at: float | None = None
    next_refresh_at: float | None = None
    stale: bool = False
    stale_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Serialize for /api/status and /api/floor/live."""
        return {
            "state": self.state,
            "label": self.label,
            "detail": self.detail,
            "ticket_refreshed_at": self.refreshed_at,
            "next_refresh_at": self.next_refresh_at,
            "stale": self.stale,
            "stale_reason": self.stale_reason,
        }


def _valid_timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _refreshed_timestamp(payload: Mapping[str, Any]) -> float | None:
    direct = _valid_timestamp(payload.get("ticket_refreshed_at"))
    if direct is not None:
        return direct
    source_read_at = payload.get("source_read_at")
    if not isinstance(source_read_at, Mapping):
        return None
    stamps = [stamp for value in source_read_at.values() if (stamp := _valid_timestamp(value)) is not None]
    return max(stamps) if stamps else None


def _short_age(seconds: float) -> str:
    whole = max(0, int(seconds))
    if whole < 60:
        return "<1m"
    if whole < 3600:
        return f"{whole // 60}m"
    if whole < 86400:
        return f"{whole // 3600}h"
    return f"{whole // 86400}d"


def _utc_clock(timestamp: float | None) -> str:
    if timestamp is None:
        return ""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%H:%M UTC")


def _iso_utc(timestamp: float | None) -> str:
    if timestamp is None:
        return ""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tick_detail(
    state: str,
    http_status: int,
    stale_reason: str,
    refreshed_at: float | None,
    next_refresh_at: float | None,
) -> str:
    parts = []
    if state == "error":
        parts.append(f"HTTP {http_status}: upstream source unavailable.")
    elif state == "stale":
        reason = stale_reason or "Snapshot is stale"
        parts.append(f"Stale: {reason}.")
    elif state == "pending":
        parts.append("Waiting for first refresh.")
    else:
        parts.append("Live.")
    last_clock = _utc_clock(refreshed_at)
    if last_clock:
        parts.append(f"Last refresh {last_clock}.")
    next_clock = _utc_clock(next_refresh_at)
    if next_clock:
        parts.append(f"Next refresh {next_clock}.")
    return " ".join(parts)


def tick_status(
    payload: Mapping[str, Any] | None,
    *,
    http_status: int = 200,
    now: float | None = None,
) -> TickStatus:
    """Derive normalized tick freshness state from TicketStore.response() and HTTP status."""
    data = payload if isinstance(payload, Mapping) else {}
    current_time = time.time() if now is None else float(now)
    refreshed_at = _refreshed_timestamp(data)
    next_refresh_at = _valid_timestamp(data.get("next_refresh_at"))
    stale = bool(data.get("stale"))
    stale_reason = str(data.get("stale_reason") or "").strip() if stale else ""

    if http_status >= 500:
        state = "error"
        label = "Error"
    elif stale:
        state = "stale"
        label = f"Stale {_short_age(current_time - refreshed_at)}" if refreshed_at is not None else "Stale"
    elif refreshed_at is None:
        state = "pending"
        label = "Waiting"
    else:
        state = "live"
        label = f"{_short_age(current_time - refreshed_at)} ago"

    detail = _tick_detail(state, http_status, stale_reason, refreshed_at, next_refresh_at)
    return TickStatus(
        state=state,
        label=label,
        detail=detail,
        refreshed_at=refreshed_at,
        next_refresh_at=next_refresh_at,
        stale=stale,
        stale_reason=stale_reason,
    )


def _coerce_tick(status: str | TickStatus, tick: TickStatus | None) -> TickStatus:
    if tick is not None:
        return tick
    if isinstance(status, TickStatus):
        return status
    raw = str(status or "").strip()
    lowered = raw.lower()
    if lowered == "stale":
        state = "stale"
    elif lowered in ("error", "unavailable"):
        state = "error"
    elif lowered in ("pending", "waiting", ""):
        state = "pending"
    else:
        state = "live"
    label = raw or "Waiting"
    return TickStatus(state=state, label=label, detail=f"Last tick: {label}.")


def render_tick_status(tick: TickStatus, *, tag: str = "div") -> str:
    """Render the shared Last tick indicator for desktop sidebar or mobile top bar."""
    state = tick.state if tick.state in _VALID_TICK_STATES else "pending"
    refreshed_attr = str(int(tick.refreshed_at)) if tick.refreshed_at is not None else ""
    next_attr = str(int(tick.next_refresh_at)) if tick.next_refresh_at is not None else ""
    iso_stamp = _iso_utc(tick.refreshed_at)
    datetime_attr = f' datetime="{escape(iso_stamp, quote=True)}"' if iso_stamp else ""
    detail_attr = escape(tick.detail, quote=True)
    aria_label = escape(f"Last tick: {tick.label}. {tick.detail}", quote=True)
    label_text = escape(tick.label)
    return (
        f'<{tag} class="tick-status" data-tick-status data-tick-state="{state}"'
        f' data-tick-refreshed-at="{refreshed_attr}"'
        f' data-tick-next-refresh-at="{next_attr}"'
        f' title="{detail_attr}" aria-label="{aria_label}">'
        f'<span class="status-dot status-dot--{state}" aria-hidden="true"></span>'
        f'<span class="tick-label">Last tick</span>'
        f'<time class="tick-value"{datetime_attr}>{label_text}</time>'
        f'</{tag}>'
    )


def update_tick_status(document: str, tick: TickStatus) -> str:
    """Stamp fresh tick markup into both desktop and mobile shell chrome on delivery."""
    if "data-tick-status" not in document:
        return document
    return _TICK_STATUS_RE.sub(
        lambda match: render_tick_status(tick, tag=match.group(1)),
        document,
    )


def _badge_count(badges: Mapping[str, int] | None, key: str) -> int:
    if not badges:
        return 0
    value = badges.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 0
    return value


def _badge_html(count: int) -> str:
    if count <= 0:
        return ""
    noun = "item" if count == 1 else "items"
    return (
        f'<span class="nav-badge" aria-hidden="true">{count}</span>'
        f'<span class="visually-hidden"> ({count} pending {noun})</span>'
    )


def _link(
    key: str,
    label: str,
    href: str,
    active: str,
    extra: str = "",
    badge: int = 0,
) -> str:
    current = ' aria-current="page"' if active == key else ""
    return (
        f'<a class="nav-row {extra}" href="{escape(href, quote=True)}"'
        f'{current}>{escape(label)}{_badge_html(badge)}</a>'
    )


def _render_groups(
    active: str,
    badges: Mapping[str, int] | None = None,
    exclude: tuple[str, ...] = (),
) -> str:
    sections = []
    for group_label, items in NAV_GROUPS:
        links = [
            _link(key, label, href, active, badge=_badge_count(badges, key))
            for key, label, href in items
            if key not in exclude
        ]
        if not links:
            continue
        escaped_group = escape(group_label, quote=True)
        sections.append(
            f'<div class="nav-group" role="group" aria-label="{escaped_group}">'
            f'<span class="nav-group-label label" aria-hidden="true">{escape(group_label)}</span>'
            + "\n".join(links)
            + "</div>"
        )
    return "\n".join(sections)


def inject_banner(document: str, notice: str) -> str:
    """Insert a shared banner right after the opening <main ...> tag."""
    if not notice:
        return document
    return re.sub(r"<main\b[^>]*>", lambda match: match.group(0) + notice, document, count=1)


def page(
    title: str,
    active: str,
    body: str,
    *,
    status: str | TickStatus = "",
    tick: TickStatus | None = None,
    badges: Mapping[str, int] | None = None,
) -> str:
    """Render a complete responsive dashboard page.

    ``body`` is trusted view markup; all shell-provided text and attributes are escaped.
    """
    title_text = escape(title)
    resolved_tick = _coerce_tick(status, tick)
    desktop_tick = render_tick_status(resolved_tick, tag="div")
    mobile_tick = render_tick_status(resolved_tick, tag="span")
    nav = _render_groups(active, badges)
    tabs = "\n".join(
        _link(
            key,
            _VIEW_BY_KEY[key][0],
            _VIEW_BY_KEY[key][1],
            active,
            "tab-link",
            badge=_badge_count(badges, key),
        )
        for key in MOBILE_TABS
    )
    more = _render_groups(active, badges, exclude=MOBILE_TABS)
    more_count = sum(_badge_count(badges, key) for key, _, _ in VIEWS if key not in MOBILE_TABS)
    more_badge = _badge_html(more_count)
    return f'''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark light">
  <title>{title_text} - Loom</title>
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
  <link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
  <link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
  <link rel="stylesheet" href="/static/loom.css">
  <script src="/static/loom.js" defer></script>
</head>
<body>
  <a class="skip-link" href="#main-content">Skip to main content</a>
  <aside class="desktop-nav" aria-label="Main navigation">
    <a class="brand" href="/">loom.</a>
    <nav>{nav}</nav>
    {desktop_tick}
    <button class="theme-toggle" type="button" data-theme-toggle aria-label="Light theme (dark theme is on)">Light</button>
  </aside>
  <header class="mobile-topbar">
    <a class="brand" href="/">loom.</a>
    {mobile_tick}
    <button class="theme-toggle" type="button" data-theme-toggle aria-label="Light theme (dark theme is on)">Light</button>
  </header>
  <main class="page-content" id="main-content" tabindex="-1">
    <h1 class="page-title">{title_text}</h1>
    {body}
  </main>
  <nav class="mobile-tabs" aria-label="Primary navigation">
    {tabs}
    <button class="tab-link" type="button" data-more-open aria-controls="more-sheet" aria-expanded="false">More{more_badge}</button>
  </nav>
  <div class="sheet-backdrop" data-more-close hidden></div>
  <section class="more-sheet" id="more-sheet" role="dialog" aria-modal="true" aria-label="More views" hidden>
    <div class="sheet-handle" aria-hidden="true"></div>
    <div class="sheet-heading"><h2>More views</h2><button type="button" class="icon-button" data-more-close aria-label="Close menu">Close</button></div>
    <nav aria-label="More navigation">{more}</nav>
  </section>
</body>
</html>'''
