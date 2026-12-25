import os
import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from dashboard import server
from dashboard.shell import MOBILE_TABS, NAV_GROUPS, VIEWS, page


ROOT = Path(__file__).parents[1]


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.nav_labels = []
        self.current = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            self.links.append(attributes)
            self.current.append([])
        if tag == "nav":
            self.nav_labels.append([])

    def handle_data(self, data):
        if self.current:
            self.current[-1].append(data)


def _blocks(css):
    dark = re.search(r":root\s*\{(.*?)\n\}", css, re.S).group(1)
    light = re.search(r"@media \(prefers-color-scheme: light\)\s*\{\s*:root[^\{]*\{(.*?)\n  \}", css, re.S).group(1)
    return dark, light


def _vars(block):
    return dict(re.findall(r"--([\w-]+):\s*([^;]+);", block))


def _resolve(value, variables):
    while "var(" in value:
        key = re.search(r"var\(--([\w-]+)\)", value).group(1)
        value = variables[key]
    return value.strip()


def _luminance(hex_color):
    channels = [int(hex_color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [part / 12.92 if part <= .04045 else ((part + .055) / 1.055) ** 2.4 for part in channels]
    return sum(weight * part for weight, part in zip((.2126, .7152, .0722), linear, strict=True))


def _contrast(foreground, background):
    first, second = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (first + .05) / (second + .05)


class ShellTests(unittest.TestCase):
    """The shell checks, as TestCase methods so unittest collects them (#2521)."""

    def test_page_renders_all_views_as_links_with_one_active_view(self):
        html = page("Floor", "floor", "<p>Content</p>", status="OK")
        parser = Links()
        parser.feed(html)
        hrefs = {link["href"] for link in parser.links}
        assert {href for _, _, href in VIEWS} <= hrefs
        active = [link for link in parser.links if link.get("aria-current") == "page"]
        assert len(active) == 2  # Desktop navigation and the compact mobile tabs.
        assert all(link["href"] == "/" for link in active)
        assert 'class="mobile-tabs"' in html
        assert 'data-more-open' in html

    def test_theme_toggle_names_the_theme_it_switches_to_and_the_current_one(self):
        html = page("Floor", "floor", "<p>Content</p>", status="OK")
        buttons = re.findall(r'<button class="theme-toggle"[^>]*aria-label="([^"]+)"[^>]*>([^<]+)</button>', html)
        assert len(buttons) == 2  # Desktop sidebar and mobile top bar.
        for label, text in buttons:
            assert text in ("Light", "Dark")
            assert label.startswith(text)  # The accessible name contains the visible word.
            assert "theme is on" in label

    def test_text_background_token_pairs_meet_wcag_aa_in_both_themes(self):
        css = (ROOT / "dashboard/static/loom.css").read_text()
        dark_block, light_block = _blocks(css)
        pairs = {
            "text-on-bg": "bg", "body-on-bg": "bg", "muted-on-bg": "bg",
            "dim-on-bg": "bg", "text-on-surface": "surface", "body-on-row": "row",
            "muted-on-raised": "raised", "accent-on-bg": "bg", "good-on-bg": "bg",
            "bad-on-bg": "bg", "info-on-bg": "bg",
        }
        dark_vars = _vars(dark_block)
        for block in (dark_block, light_block):
            variables = {**dark_vars, **_vars(block)}
            for foreground, background in pairs.items():
                ratio = _contrast(_resolve(variables[foreground], variables), _resolve(variables[background], variables))
                assert ratio >= 4.5, f"{foreground} on {background} is {ratio:.2f}:1"

    def test_shared_interactive_components_have_44px_minimum_targets(self):
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        for selector in (".nav-row", ".chip", ".filter-chip", ".segment-tab", ".theme-toggle", ".icon-button", ".tab-link",
                         ".attempt-chip", ".page-content h2 > a", ".page-content li > a", ".page-content p > a",
                         ".section-head a", ".ticket-topline a", ".improvement-meta a", ".page-content details > summary"):
            declarations = [
                body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                if selector in [part.strip() for part in selectors.split(",")]
            ]
            assert declarations, f"missing CSS rule for {selector}"
            assert any("min-height: 44px" in body for body in declarations), f"{selector} is too short"
            # No later or more specific rule (a media query, a descendant selector) may shrink it again.
            overrides = [
                body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                if any(part.strip().split()[-1:] == [selector] for part in selectors.split(","))
            ]
            for body in overrides:
                for prop, size in re.findall(r"(?<![\w-])(min-height|height|min-width|width):\s*(\d+)px", body):
                    assert int(size) >= 44, f"{selector} has {prop}: {size}px"


class PageWidth(unittest.TestCase):
    def test_page_content_fills_the_window_beside_the_nav(self):
        # A width cap on the content column left a third of a widescreen empty
        # (2026-10-17: 1320px of a 2056px window).
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        rules = [body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                 if ".page-content" in [part.strip() for part in selectors.split(",")]]
        self.assertTrue(rules, "missing CSS rule for .page-content")
        for body in rules:
            self.assertNotRegex(body, r"(?<![\w-])(max-width|width):\s*(min\(|\d+px)",
                                ".page-content caps its width: %s" % body.strip())


class LabelSize(unittest.TestCase):
    def test_section_labels_inside_cards_stay_at_the_label_size(self):
        # A card's h2 rule (16px) used to outweigh .label (11px), so the Brain
        # and Hot spots section labels rendered as large uppercase headings.
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        rules = [body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                 if ".brain-layout h2.label" in selectors]
        self.assertTrue(any("11px" in body for body in rules))


class KeyboardAccessibilityTests(unittest.TestCase):
    def test_skip_link_is_first_focusable_child_and_targets_main_content(self):
        html = page("Floor", "floor", "<p>Content</p>", status="OK")
        body = html.split("<body>", 1)[1]
        skip_tag = '<a class="skip-link" href="#main-content">Skip to main content</a>'
        self.assertIn(skip_tag, body)
        self.assertLess(body.index(skip_tag), body.index('<aside class="desktop-nav"'))
        self.assertIn('<main class="page-content" id="main-content" tabindex="-1">', body)

        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        skip_rules = [body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                      if ".skip-link" in [part.strip() for part in selectors.split(",")]]
        self.assertTrue(skip_rules, "missing CSS rule for .skip-link")
        skip_body = " ".join(skip_rules)
        self.assertIn("min-height: 44px", skip_body)
        self.assertIn("position: fixed", skip_body)
        z_match = re.search(r"z-index:\s*(\d+)", skip_body)
        self.assertIsNotNone(z_match, "missing z-index on .skip-link")
        self.assertGreater(int(z_match.group(1)), 12)
        focus_rules = [body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
                       if ".skip-link:focus" in selectors or ".skip-link:focus-visible" in selectors]
        self.assertTrue(any("translateY(0)" in body for body in focus_rules))

    def test_stale_notice_injects_inside_main_content_with_attributes(self):
        rendered = page("Floor", "floor", "<p>Content</p>", status="OK")
        sent = {}

        class StaleState:
            stale = True

            def response(self):
                return {
                    "ticket_refreshed_at": 1000,
                    "stale_reason": "GitHub rate limit",
                    "next_refresh_at": 2000,
                }

        handler_cls = server._handler_for(StaleState())
        handler = handler_cls.__new__(handler_cls)
        handler.send_bytes = lambda code, body, content_type, extra_headers=None: sent.update(
            code=code, body=body.decode("utf-8"), content_type=content_type
        )
        handler.send_page(rendered)
        self.assertEqual(sent["code"], 200)
        main_open = '<main class="page-content" id="main-content" tabindex="-1">'
        self.assertIn(main_open + '<p class="stale-note">', sent["body"])

        class FreshState:
            stale = False

        sent.clear()
        fresh_cls = server._handler_for(FreshState())
        fresh_handler = fresh_cls.__new__(fresh_cls)
        fresh_handler.send_bytes = lambda code, body, content_type, extra_headers=None: sent.update(
            code=code, body=body.decode("utf-8"), content_type=content_type
        )
        fresh_handler.send_page(rendered)
        self.assertNotIn("stale-note", sent["body"])

    def test_active_nav_uses_inset_shadow_instead_of_outline(self):
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        active_rules = [
            body for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", css)
            if '.nav-row[aria-current="page"]' in [part.strip() for part in selectors.split(",")]
        ]
        self.assertTrue(active_rules, 'missing CSS rule for .nav-row[aria-current="page"]')
        combined = " ".join(active_rules)
        self.assertNotRegex(combined, r"(?<![\w-])outline\s*:")
        self.assertIn("box-shadow: inset 0 0 0 1px var(--line-strong)", combined)

    def test_focus_ring_tokens_meet_non_text_contrast_in_both_themes(self):
        css = (ROOT / "dashboard/static/loom.css").read_text()
        dark_block, media_light_block = _blocks(css)
        attr_light_block = re.search(r':root\[data-theme="light"\]\s*\{(.*?)\n\}', css, re.S).group(1)
        dark_vars = _vars(dark_block)
        for name, block in (("dark", dark_block), ("media-light", media_light_block), ("attr-light", attr_light_block)):
            block_vars = _vars(block)
            self.assertIn("focus-ring", block_vars, f"missing --focus-ring in {name} theme")
            self.assertIn("focus-ring-offset", block_vars, f"missing --focus-ring-offset in {name} theme")
            variables = {**dark_vars, **block_vars}
            ring = _resolve(variables["focus-ring"], variables)
            for surface in ("bg", "surface", "row", "raised", "focus-ring-offset"):
                ratio = _contrast(ring, _resolve(variables[surface], variables))
                self.assertGreaterEqual(ratio, 3.0, f"{name} --focus-ring on --{surface} is {ratio:.2f}:1")

    def test_global_focus_visible_and_fleet_focus_use_shared_tokens(self):
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        rules = re.findall(r"([^{}]+)\{([^{}]+)\}", css)
        required_controls = (
            "a:focus-visible",
            "button:focus-visible",
            "input:focus-visible",
            "select:focus-visible",
            "textarea:focus-visible",
            "summary:focus-visible",
            '[tabindex]:not([tabindex="-1"]):focus-visible',
        )
        matched_body = None
        for selectors, body in rules:
            parts = [part.strip() for part in selectors.split(",")]
            if all(control in parts for control in required_controls):
                matched_body = body
                break
        self.assertIsNotNone(matched_body, "missing global :focus-visible rule covering all interactive controls")
        self.assertIn("var(--focus-ring)", matched_body)
        self.assertIn("var(--focus-ring-offset)", matched_body)

        fleet_focus = [
            body for selectors, body in rules
            if ".fleet-ev:focus-visible" in selectors and ".fleet-miss:focus-visible" in selectors
        ]
        self.assertTrue(fleet_focus, "missing :focus-visible rule for .fleet-ev and .fleet-miss")
        self.assertIn("var(--focus-ring)", fleet_focus[0])
        self.assertIn("var(--focus-ring-offset)", fleet_focus[0])
        self.assertIn(".fleet-ev:focus .fleet-gist", css)
        self.assertIn(".fleet-miss:focus .fleet-gist", css)

    def test_mobile_scroll_padding_clears_fixed_bars_and_ticket_segments(self):
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "dashboard/static/loom.css").read_text(), flags=re.S)
        mobile_match = re.search(
            r"@media\s*\(max-width:\s*959px\)\s*\{(.*?\.mobile-topbar.*?)\n\}",
            css,
            re.S,
        )
        self.assertIsNotNone(mobile_match, "missing @media (max-width: 959px) mobile chrome block")
        mobile_block = mobile_match.group(1)
        rules = {
            selectors.strip(): body
            for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", mobile_block)
        }
        self.assertIn("html", rules)
        top_match = re.search(r"scroll-padding-top:\s*(\d+)px", rules["html"])
        self.assertIsNotNone(top_match)
        self.assertGreaterEqual(int(top_match.group(1)), 64)
        self.assertIn("scroll-padding-bottom: calc(88px + env(safe-area-inset-bottom))", rules["html"])
        self.assertIn("html:has(.ticket-segments)", rules)
        seg_top = re.search(r"scroll-padding-top:\s*(\d+)px", rules["html:has(.ticket-segments)"])
        self.assertIsNotNone(seg_top)
        self.assertGreaterEqual(int(seg_top.group(1)), 120)


class SharedDegradedBannerTests(unittest.TestCase):
    def _state(self, payload_overrides):
        base = {
            "tickets": {"example-owner/sample": []},
            "errors": {},
            "repeated_failures": [],
            "stale": False,
            "auth": "none",
            "ticket_refreshed_at": 1_900_000_000,
            "next_refresh_at": 1_900_003_600,
            "stale_reason": "",
            "improving": {"journals": [], "metrics_comments": []},
            "improving_built": None,
            "lanes": [],
            "pull_requests": [],
            "footer_models": {},
            "footer_runs": {},
            "newest_lane_models": {},
            "scoreboard": {},
            "fix_round_refs": {},
            "all_tickets": [],
            "models_resolved": True,
            "_version": 1,
            "latest_runs": {},
            "state_entered": {},
            "wait_rows": [],
            "wait_cause_rows": [],
            "wait_bottleneck": None,
            "floor_context": {},
            "goal_context": {},
            "goal_context_error": "",
            "operator_items": [],
            "dashboard_errors": [],
            "brain_step": None,
            "brain_step_error": "",
            "issue_comments": [],
            "review_comments": [],
            "hot_spots_error": "",
            "source_read_at": {},
            "sources_carried": [],
            "operator_claims": {},
            "usage": [],
        }
        base.update(payload_overrides)

        class State:
            repos = ["example-owner/sample"]
            data = base["tickets"]
            errors = base["errors"]
            stale = base["stale"]
            ready = True
            operator_items = []
            human_counts = {}
            operator_error = ""
            waits = {}
            waits_error = ""
            open_issues = {}
            open_issues_error = ""
            open_issues_read_at = 0
            _station_state_bg = True

            def response(self):
                return dict(base)

        return State()

    def _render_route(self, state, path):
        sent = {}
        handler_cls = server._handler_for(state)
        handler = handler_cls.__new__(handler_cls)
        handler.path = path
        handler.headers = {}
        handler.send_bytes = lambda code, body, content_type, extra_headers=None: sent.update(
            code=code, body=body.decode("utf-8"), content_type=content_type
        )
        server._dispatch_get(handler, state)
        return sent["code"], sent["body"]

    def test_all_21_views_render_shared_banner_on_per_repo_error(self):
        state = self._state({
            "stale": True,
            "errors": {"example-owner/broken": "502 bad gateway"},
            "stale_reason": "GitHub could not refresh ticket data",
        })
        main_open = '<main class="page-content" id="main-content" tabindex="-1">'
        self.assertEqual(len(VIEWS), 22)
        for _, _, path in VIEWS:
            with self.subTest(path=path):
                _, body = self._render_route(state, path)
                self.assertIn(main_open + '<p class="stale-note">', body)
                self.assertIn("example-owner/broken (502 bad gateway)", body)
                self.assertIn("refreshes at", body)

    def test_all_21_views_render_escaped_dashboard_errors_without_duplicate_footer(self):
        state = self._state({
            "stale": False,
            "dashboard_errors": ["repeated failure invariants: <script>alert(1)</script>"],
        })
        main_open = '<main class="page-content" id="main-content" tabindex="-1">'
        for _, _, path in VIEWS:
            with self.subTest(path=path):
                _, body = self._render_route(state, path)
                self.assertIn(main_open + '<p class="stale-note">', body)
                self.assertIn("repeated failure invariants: &lt;script&gt;alert(1)&lt;/script&gt;", body)
                self.assertNotIn("<script>alert(1)</script>", body)
                if path in ("/improving", "/lanes"):
                    self.assertNotIn("Some dashboard sources could not be read:", body)

    def test_all_21_views_render_carried_sources_with_read_timestamps(self):
        # 2030-01-31 10:05 UTC
        stamp = 1_896_084_300
        state = self._state({
            "stale": True,
            "stale_reason": "GitHub's request budget ran low",
            "sources_carried": ["pull_requests", "comments"],
            "source_read_at": {"pull_requests": stamp, "comments": stamp},
        })
        main_open = '<main class="page-content" id="main-content" tabindex="-1">'
        for _, _, path in VIEWS:
            with self.subTest(path=path):
                _, body = self._render_route(state, path)
                self.assertIn(main_open + '<p class="stale-note">', body)
                self.assertIn("Carried forward: pull requests (last read 10:05 UTC), issue comments (last read 10:05 UTC).", body)


class SidebarNavigationAndBadgeTests(unittest.TestCase):
    def test_grouped_navigation_places_operator_queues_first_in_desktop_and_more_sheet(self):
        self.assertEqual([key for key, _, _ in VIEWS[:4]], ["needs-you", "review-queue", "operators", "free"])
        self.assertEqual([name for name, _ in NAV_GROUPS], ["Action", "Work", "Station", "Capacity"])
        self.assertIn("needs-you", MOBILE_TABS)

        html = page("Floor", "floor", "<p>Body</p>", status="OK")
        desktop = re.search(r'<aside class="desktop-nav".*?</aside>', html, re.S).group(0)
        desktop_hrefs = re.findall(r'href="(/[^"]*)"', desktop.split("<nav>", 1)[1].split("</nav>", 1)[0])
        self.assertEqual(desktop_hrefs[:4], ["/needs-you", "/review-queue", "/operators", "/free"])
        self.assertEqual(len(desktop_hrefs), 22)
        for label in ("Action", "Work", "Station", "Capacity"):
            self.assertIn(f'role="group" aria-label="{label}"', desktop)

        more_sheet = re.search(r'<section class="more-sheet".*?</section>', html, re.S).group(0)
        more_hrefs = re.findall(r'href="(/[^"]*)"', more_sheet)
        self.assertEqual(more_hrefs[:3], ["/review-queue", "/operators", "/free"])
        self.assertNotIn("/needs-you", more_hrefs)

    def test_badges_render_accessible_counts_and_omit_zero_or_unavailable(self):
        html = page(
            "Floor",
            "floor",
            "<p>Body</p>",
            status="OK",
            badges={
                "needs-you": 1,
                "review-queue": 3,
                "operators": 0,
                "free": -2,
                "floor": True,
                "goals": None,
            },
        )
        self.assertIn(
            'href="/needs-you">Needs you<span class="nav-badge" aria-hidden="true">1</span>'
            '<span class="visually-hidden"> (1 pending item)</span></a>',
            html,
        )
        self.assertIn(
            'href="/review-queue">Review queue<span class="nav-badge" aria-hidden="true">3</span>'
            '<span class="visually-hidden"> (3 pending items)</span></a>',
            html,
        )
        self.assertIn('href="/operators">Operators</a>', html)
        self.assertIn('href="/free">Free to take</a>', html)
        self.assertIn('href="/" aria-current="page">Floor</a>', html)
        self.assertIn('href="/goals">Goals</a>', html)

    def test_mobile_tabs_show_needs_you_badge_and_more_aggregate_badge(self):
        html = page(
            "Floor",
            "floor",
            "<p>Body</p>",
            status="OK",
            badges={"needs-you": 2, "review-queue": 3, "operators": 1, "free": 4},
        )
        mobile_tabs = re.search(r'<nav class="mobile-tabs".*?</nav>', html, re.S).group(0)
        self.assertIn(
            'href="/needs-you">Needs you<span class="nav-badge" aria-hidden="true">2</span>'
            '<span class="visually-hidden"> (2 pending items)</span></a>',
            mobile_tabs,
        )
        self.assertIn(
            '>More<span class="nav-badge" aria-hidden="true">8</span>'
            '<span class="visually-hidden"> (8 pending items)</span></button>',
            mobile_tabs,
        )

        no_hidden = page("Floor", "floor", "<p>Body</p>", status="OK", badges={"needs-you": 2})
        mobile_no_hidden = re.search(r'<nav class="mobile-tabs".*?</nav>', no_hidden, re.S).group(0)
        self.assertIn('>More</button>', mobile_no_hidden)

    def test_desktop_nav_scroll_and_badge_contrast_rules(self):
        raw_css = (ROOT / "dashboard/static/loom.css").read_text()
        css = re.sub(r"/\*.*?\*/", "", raw_css, flags=re.S)
        rules = re.findall(r"([^{}]+)\{([^{}]+)\}", css)

        nav_scroll = [
            body for selectors, body in rules
            if ".desktop-nav > nav" in [part.strip() for part in selectors.split(",")]
        ]
        self.assertTrue(nav_scroll, "missing CSS rule for .desktop-nav > nav")
        combined_nav = " ".join(nav_scroll)
        self.assertIn("overflow-y: auto", combined_nav)
        self.assertIn("min-height: 0", combined_nav)
        self.assertRegex(combined_nav, r"flex:\s*1\b")

        pinned = [
            body for selectors, body in rules
            if ".desktop-nav > .tick-status" in [part.strip() for part in selectors.split(",")]
        ]
        self.assertTrue(any("flex-shrink: 0" in body for body in pinned))

        dark_block, light_block = _blocks(raw_css)
        dark_vars = _vars(dark_block)
        for name, block in (("dark", dark_block), ("light", light_block)):
            variables = {**dark_vars, **_vars(block)}
            ratio = _contrast(_resolve(variables["accent"], variables), _resolve(variables["surface"], variables))
            self.assertGreaterEqual(ratio, 4.5, f"{name} badge contrast --accent on --surface is {ratio:.2f}:1")

    def test_all_21_routes_render_cached_server_badges_without_github_calls(self):
        helper = SharedDegradedBannerTests()
        state = helper._state({
            "_version": 7,
            "operator_claims": {
                "read_at": 1_900_000_000,
                "every": 600,
                "items": [{
                    "repo": "example-owner/sample",
                    "number": 10,
                    "title": "Claimed work",
                    "owners": [{"login": "op-one", "known": True}],
                }],
                "needs": [{
                    "repo": "example-owner/sample",
                    "number": 11,
                    "title": "Waiting ask",
                    "waiting_on": ["op-one"],
                    "labels": ["needs:op-one"],
                }],
            },
        })
        state.operator_items = [
            {
                "repo": "example-owner/sample",
                "number": 12,
                "title": "Held PR",
                "labels": ["needs-operator", "loom:pr"],
            },
        ]
        state.open_issues = {
            "example-owner/sample": [
                {
                    "number": 20,
                    "title": "Free issue",
                    "state": "open",
                    "labels": [],
                    "assignees": [],
                    "user": {"login": "contributor"},
                    "sub_issues_summary": {"total": 0},
                },
            ],
        }
        state.open_issues_read_at = 1_900_000_000

        badges = server._nav_badges(state)
        self.assertEqual(badges, {"needs-you": 2, "review-queue": 1, "operators": 2, "free": 1})
        self.assertIs(server._nav_badges(state), badges)

        for _, _, path in VIEWS:
            with self.subTest(path=path):
                _, body = helper._render_route(state, path)
                self.assertIn(
                    '>Needs you<span class="nav-badge" aria-hidden="true">2</span>'
                    '<span class="visually-hidden"> (2 pending items)</span></a>',
                    body,
                )
                self.assertIn(
                    '>Review queue<span class="nav-badge" aria-hidden="true">1</span>'
                    '<span class="visually-hidden"> (1 pending item)</span></a>',
                    body,
                )
                self.assertIn(
                    '>Operators<span class="nav-badge" aria-hidden="true">2</span>'
                    '<span class="visually-hidden"> (2 pending items)</span></a>',
                    body,
                )
                self.assertIn(
                    '>Free to take<span class="nav-badge" aria-hidden="true">1</span>'
                    '<span class="visually-hidden"> (1 pending item)</span></a>',
                    body,
                )
                self.assertIn(
                    '>More<span class="nav-badge" aria-hidden="true">4</span>'
                    '<span class="visually-hidden"> (4 pending items)</span></button>',
                    body,
                )

    def test_nav_badges_cache_hits_with_file_backed_backlog_source(self):
        helper = SharedDegradedBannerTests()
        state = helper._state({"_version": 11})
        with tempfile.TemporaryDirectory() as tmpdir:
            backlog_file = Path(tmpdir) / "backlog.json"
            backlog_file.write_text('{"needs_operator": []}', encoding="utf-8")
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": str(backlog_file)}):
                first = server._nav_badges(state)
                second = server._nav_badges(state)
        self.assertIs(first, second)
        self.assertEqual(list(state._view_cache[1].keys()), [("nav_badges", 11, 0, 0)])

    def test_free_badge_count_counts_free_bucket_entries_and_handles_empty(self):
        helper = SharedDegradedBannerTests()
        bare = helper._state({"_version": 1})
        bare.open_issues = {}
        self.assertEqual(server._free_badge_count(bare, {}), 0)

        bare.open_issues = {
            "example-owner/sample": [
                {
                    "number": 30,
                    "title": "Unclaimed free issue",
                    "state": "open",
                    "labels": [],
                    "assignees": [],
                    "user": {"login": "contributor"},
                    "sub_issues_summary": {"total": 0},
                },
                {
                    "number": 31,
                    "title": "Taken issue",
                    "state": "open",
                    "labels": [{"name": "claim:op-one"}],
                    "assignees": [],
                    "user": {"login": "contributor"},
                    "sub_issues_summary": {"total": 0},
                },
            ],
        }
        self.assertEqual(server._free_badge_count(bare, {"tickets": {}, "issue_comments": []}), 1)

    def test_nav_badges_exclude_markup_payloads_and_render_only_integer_counts(self):
        helper = SharedDegradedBannerTests()
        script_payload = "<script>alert(1)</script>"
        img_payload = "<img src=x onerror=alert(1)>"
        state = helper._state({
            "_version": 21,
            "operator_claims": {
                "read_at": 1_900_000_000,
                "every": 600,
                "items": [{
                    "repo": "example-owner/sample",
                    "number": 41,
                    "title": script_payload,
                    "owners": [{"login": img_payload, "known": True}],
                }],
                "needs": [{
                    "repo": "example-owner/sample",
                    "number": 42,
                    "title": img_payload,
                    "waiting_on": [script_payload],
                    "labels": [f"needs:{script_payload}"],
                }],
            },
        })
        backlog_json = (
            '{"needs_operator": [{"repo": "example-owner/sample", "number": 43, '
            '"title": "<script>alert(1)</script>", "labels": ["needs-operator"]}]}'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            backlog_file = Path(tmpdir) / "backlog.json"
            backlog_file.write_text(backlog_json, encoding="utf-8")
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": str(backlog_file)}):
                badges = server._nav_badges(state)
                _, body = helper._render_route(state, "/")
        for key, value in badges.items():
            self.assertIsInstance(value, int, f"badge {key} must be int")
            self.assertNotIsInstance(value, bool, f"badge {key} must not be bool")
            self.assertGreaterEqual(value, 0, f"badge {key} must be non-negative")
        self.assertEqual(badges["needs-you"], 2)
        self.assertEqual(badges["operators"], 2)
        self.assertNotIn(script_payload, body)
        self.assertNotIn(img_payload, body)
        rendered_badges = re.findall(r'<span class="nav-badge" aria-hidden="true">([^<]*)</span>', body)
        self.assertTrue(rendered_badges)
        for text in rendered_badges:
            self.assertRegex(text, r"^\d+$")

    def test_nav_badges_ignores_malformed_claims_posted_and_control_char_source(self):
        helper = SharedDegradedBannerTests()
        state = helper._state({
            "_version": 22,
            "operator_claims": {
                "items": [
                    "<script>alert(1)</script>",
                    42,
                    None,
                    {
                        "repo": "example-owner/sample",
                        "number": 51,
                        "title": "Valid claim",
                        "owners": [{"login": "op-one", "known": True}],
                    },
                ],
                "needs": [
                    "<img src=x onerror=alert(1)>",
                    ["nested"],
                    {
                        "repo": "example-owner/sample",
                        "number": 52,
                        "title": "Valid need",
                        "waiting_on": ["op-one"],
                        "labels": ["needs:op-one"],
                    },
                ],
            },
        })
        with patch.object(server.answers_view, "posted", return_value="malformed-posted"):
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": "bad\nbacklog.json"}):
                self.assertIsNone(server._cached_backlog_raw(state))
                badges = server._nav_badges(state)
        self.assertEqual(badges, {"needs-you": 1, "review-queue": 0, "operators": 2, "free": 0})
        for invalid_source in ("bad\rbacklog.json", "bad\x1bbacklog.json", "http://[invalid"):
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": invalid_source}):
                self.assertIsNone(server._cached_backlog_raw(state))


class TickModelAndPollingTests(unittest.TestCase):
    """Centralized shell tick model, /api/status, /api/floor/live, and CSS/JS hooks."""

    def test_tick_status_derives_live_stale_error_pending_and_source_fallback(self):
        from dashboard.shell import tick_status

        now = 1_900_000_600
        live = tick_status(
            {"stale": False, "ticket_refreshed_at": now - 120, "next_refresh_at": now + 300},
            now=now,
        )
        self.assertEqual(live.state, "live")
        self.assertEqual(live.label, "2m ago")
        self.assertIn("Live.", live.detail)
        self.assertIn("Last refresh", live.detail)
        self.assertIn("Next refresh", live.detail)

        stale = tick_status(
            {
                "stale": True,
                "ticket_refreshed_at": now - 2700,
                "next_refresh_at": now + 600,
                "stale_reason": "GitHub rate limit",
            },
            now=now,
        )
        self.assertEqual(stale.state, "stale")
        self.assertEqual(stale.label, "Stale 45m")
        self.assertIn("GitHub rate limit", stale.detail)
        self.assertIn("Next refresh", stale.detail)

        err = tick_status({"stale": False, "ticket_refreshed_at": now - 60}, http_status=503, now=now)
        self.assertEqual(err.state, "error")
        self.assertEqual(err.label, "Error")
        self.assertIn("HTTP 503", err.detail)

        pending = tick_status({"stale": False, "ticket_refreshed_at": None}, now=now)
        self.assertEqual(pending.state, "pending")
        self.assertEqual(pending.label, "Waiting")
        self.assertIn("Waiting for first refresh", pending.detail)

        fallback = tick_status(
            {"stale": False, "ticket_refreshed_at": None, "source_read_at": {"lanes": now - 30}},
            now=now,
        )
        self.assertEqual(fallback.state, "live")
        self.assertEqual(fallback.label, "<1m ago")
        self.assertEqual(fallback.refreshed_at, float(now - 30))

    def test_page_renders_semantic_tick_markup_and_escapes_detail(self):
        from dashboard.shell import tick_status

        now = 1_900_000_600
        tick = tick_status(
            {
                "stale": True,
                "ticket_refreshed_at": now - 120,
                "next_refresh_at": now + 600,
                "stale_reason": 'bad "reason" <script>',
            },
            now=now,
        )
        html = page("Floor", "floor", "<p>Body</p>", tick=tick)
        self.assertEqual(html.count('data-tick-state="stale"'), 2)
        self.assertEqual(html.count('class="status-dot status-dot--stale"'), 2)
        self.assertEqual(html.count('<time class="tick-value" datetime="'), 2)
        self.assertEqual(html.count('>Stale 2m</time>'), 2)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_all_views_render_stale_dot_and_timestamp_when_store_is_stale(self):
        helper = SharedDegradedBannerTests()
        now = 1_900_003_600
        state = helper._state({
            "stale": True,
            "ticket_refreshed_at": now - 1800,
            "next_refresh_at": now + 600,
            "stale_reason": "GitHub rate limit",
        })
        with tempfile.TemporaryDirectory() as tmpdir:
            backlog_file = Path(tmpdir) / "backlog.json"
            backlog_file.write_text('{"epics": [], "needs_operator": []}', encoding="utf-8")
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": str(backlog_file)}):
                with patch("dashboard.shell.time.time", return_value=now):
                    for _, _, path in VIEWS:
                        with self.subTest(path=path):
                            code, body = helper._render_route(state, path)
                            self.assertEqual(code, 200)
                            self.assertEqual(body.count('data-tick-state="stale"'), 2)
                            self.assertEqual(body.count('status-dot--stale'), 2)
                            self.assertEqual(body.count('>Stale 30m</time>'), 2)
                            self.assertEqual(body.count('<time class="tick-value" datetime="'), 2)

    def test_backlog_503_renders_error_dot_and_label(self):
        helper = SharedDegradedBannerTests()
        state = helper._state({"stale": False, "ticket_refreshed_at": 1_900_000_000})
        with patch.object(server, "_backlog_raw", return_value=None):
            code, body = helper._render_route(state, "/backlog")
        self.assertEqual(code, 503)
        self.assertEqual(body.count('data-tick-state="error"'), 2)
        self.assertEqual(body.count('class="status-dot status-dot--error"'), 2)
        self.assertEqual(body.count('>Error</time>'), 2)

    def test_ticket_detail_page_renders_live_and_stale_tick_status(self):
        helper = SharedDegradedBannerTests()
        now = 1_900_000_600
        ticket = {
            "repo": "example-owner/sample",
            "number": 7,
            "title": "Sample ticket",
            "state": "running",
            "open": True,
            "labels": ["loom:ticket", "loom:running"],
            "body": "",
        }
        state = helper._state({
            "tickets": {"example-owner/sample": [ticket]},
            "stale": True,
            "ticket_refreshed_at": now - 300,
            "stale_reason": "rate limit",
        })
        with patch("dashboard.shell.time.time", return_value=now):
            code, body = helper._render_route(state, "/t/example-owner/sample/7")
        self.assertEqual(code, 200)
        self.assertEqual(body.count('data-tick-state="stale"'), 2)
        self.assertEqual(body.count('status-dot--stale'), 2)
        self.assertEqual(body.count('>Stale 5m</time>'), 2)

    def test_cached_view_stamps_fresh_tick_status_on_delivery(self):
        helper = SharedDegradedBannerTests()
        now = 1_900_000_600
        payload = {
            "_version": 42,
            "stale": False,
            "ticket_refreshed_at": now - 120,
            "next_refresh_at": now + 600,
            "stale_reason": "",
        }
        state = helper._state(payload)
        with patch("dashboard.shell.time.time", return_value=now):
            code_live, body_live = helper._render_route(state, "/")
        self.assertEqual(code_live, 200)
        self.assertEqual(body_live.count('data-tick-state="live"'), 2)
        self.assertEqual(body_live.count('>2m ago</time>'), 2)

        # Flip state to stale with the same _version so _cached_view serves cached HTML.
        original_response = state.response
        state.stale = True
        state.response = lambda: {
            **original_response(),
            "stale": True,
            "stale_reason": "rate limited",
        }
        with patch("dashboard.shell.time.time", return_value=now + 600):
            code_stale, body_stale = helper._render_route(state, "/")
        self.assertEqual(code_stale, 200)
        self.assertEqual(body_stale.count('data-tick-state="stale"'), 2)
        self.assertEqual(body_stale.count('status-dot--stale'), 2)
        self.assertEqual(body_stale.count('>Stale 12m</time>'), 2)

    def test_access_labels_stay_in_view_body_not_global_tick(self):
        helper = SharedDegradedBannerTests()
        now = 1_900_000_600
        state = helper._state({"stale": False, "ticket_refreshed_at": now - 120})
        with tempfile.TemporaryDirectory() as tmpdir:
            backlog_file = Path(tmpdir) / "backlog.json"
            backlog_file.write_text('{"epics": [], "needs_operator": []}', encoding="utf-8")
            with patch.dict(os.environ, {"LOOM_BACKLOG_SOURCE": str(backlog_file)}):
                with patch("dashboard.shell.time.time", return_value=now):
                    for path in ("/backlog", "/needs-you", "/review-queue", "/free"):
                        with self.subTest(path=path):
                            code, body = helper._render_route(state, path)
                            self.assertEqual(code, 200)
                            self.assertIn('class="page-access machine-fact"', body)
                            self.assertEqual(body.count('>2m ago</time>'), 2)

    def test_api_status_and_floor_live_return_tick_metadata(self):
        import json as json_lib

        helper = SharedDegradedBannerTests()
        now = 1_900_000_600
        state = helper._state({
            "stale": True,
            "ticket_refreshed_at": now - 600,
            "next_refresh_at": now + 300,
            "stale_reason": "GitHub rate limit",
        })
        with patch("dashboard.shell.time.time", return_value=now):
            code, raw = helper._render_route(state, "/api/status")
            self.assertEqual(code, 200)
            status_payload = json_lib.loads(raw)
            self.assertEqual(status_payload["state"], "stale")
            self.assertEqual(status_payload["label"], "Stale 10m")
            self.assertEqual(status_payload["ticket_refreshed_at"], float(now - 600))
            self.assertEqual(status_payload["next_refresh_at"], float(now + 300))
            self.assertTrue(status_payload["stale"])
            self.assertEqual(status_payload["stale_reason"], "GitHub rate limit")

            live_code, live_raw = helper._render_route(state, "/api/floor/live")
            self.assertEqual(live_code, 200)
            live_payload = json_lib.loads(live_raw)
            self.assertEqual(live_payload["tick"]["state"], "stale")
            self.assertEqual(live_payload["tick"]["stale_reason"], "GitHub rate limit")

    def test_css_status_dot_modifiers_and_js_polling_hooks(self):
        css = (ROOT / "dashboard/static/loom.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.status-dot\s*\{[^}]*background:\s*var\(--good\)")
        self.assertRegex(css, r"\.status-dot--live\s*\{[^}]*background:\s*var\(--good\)")
        self.assertRegex(css, r"\.status-dot--stale\s*\{[^}]*background:\s*var\(--accent\)")
        self.assertRegex(css, r"\.status-dot--error\s*\{[^}]*background:\s*var\(--bad\)")
        self.assertRegex(css, r"\.status-dot--pending\s*\{[^}]*background:\s*var\(--muted\)")

        js = (ROOT / "dashboard/static/loom.js").read_text(encoding="utf-8")
        self.assertIn("window.loomPoll('/api/status', 30000, applyTickStatus, false)", js)
        self.assertIn("if (payload.tick) applyTickStatus(payload.tick);", js)
        self.assertIn("document.querySelectorAll('[data-tick-status]')", js)
        self.assertIn("if (!document.hidden)", js)


