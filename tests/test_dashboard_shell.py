import unittest
import re
from html.parser import HTMLParser
from pathlib import Path

from dashboard import server
from dashboard.shell import VIEWS, page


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
