"""HTML document shell shared by dashboard views."""

from collections.abc import Mapping
from html import escape
import re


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
    status: str,
    badges: Mapping[str, int] | None = None,
) -> str:
    """Render a complete responsive dashboard page.

    ``body`` is trusted view markup; all shell-provided text and attributes are escaped.
    """
    title_text = escape(title)
    status_text = escape(status)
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
    <div class="tick-status"><span class="status-dot" aria-hidden="true"></span><span>Last tick</span><strong>{status_text}</strong></div>
    <button class="theme-toggle" type="button" data-theme-toggle aria-label="Light theme (dark theme is on)">Light</button>
  </aside>
  <header class="mobile-topbar">
    <a class="brand" href="/">loom.</a>
    <span class="tick-status"><span class="status-dot" aria-hidden="true"></span><span>Last tick</span><strong>{status_text}</strong></span>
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
