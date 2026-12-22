"""Unit tests for #more-sheet focus trapping and inert background landmarks."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

from dashboard.shell import MOBILE_TABS, VIEWS, page

ROOT = Path(__file__).resolve().parent.parent
LOOM_JS = ROOT / "dashboard/static/loom.js"

NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const scriptPath = process.argv[1];
const mode = process.argv[2];
const code = fs.readFileSync(scriptPath, 'utf8');

class Element {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.hidden = Object.prototype.hasOwnProperty.call(attrs, 'hidden');
    this.inert = false;
    this.disabled = Object.prototype.hasOwnProperty.call(attrs, 'disabled');
    this.style = {};
    this.dataset = {};
    this.textContent = '';
    this.classList = { toggle() {} };
  }

  append(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }

  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }

  hasAttribute(name) {
    if (name === 'hidden') return this.hidden;
    if (name === 'inert') return this.inert;
    if (name === 'disabled') return this.disabled;
    return Object.prototype.hasOwnProperty.call(this.attrs, name);
  }

  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }

  dispatchEvent(event) {
    for (const fn of this.listeners[event.type] || []) fn(event);
  }

  click() {
    this.dispatchEvent({ type: 'click', target: this, preventDefault() {} });
  }

  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  closest(selector) {
    const parts = selector.split(',').map((s) => s.trim());
    let cur = this;
    while (cur) {
      for (const part of parts) {
        if (part === '[hidden]' && cur.hidden) return cur;
        if (part === '[inert]' && cur.inert) return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  getClientRects() {
    if (this.hidden || this.style.display === 'none') return [];
    return [{ width: 100, height: 44 }];
  }

  matchesSelector(selector) {
    return selector.split(',').some((raw) => {
      const part = raw.trim();
      if (part === '#more-sheet') return this.attrs.id === 'more-sheet';
      if (part === '.sheet-backdrop') return this.attrs.class === 'sheet-backdrop';
      if (part === '[data-more-open]') return Object.prototype.hasOwnProperty.call(this.attrs, 'data-more-open');
      if (part === '[data-more-close]') return Object.prototype.hasOwnProperty.call(this.attrs, 'data-more-close');
      if (part === 'button') return this.tagName === 'BUTTON';
      if (part === 'a') return this.tagName === 'A';
      if (part === 'a[href]') return this.tagName === 'A' && Boolean(this.attrs.href);
      if (part === 'button:not([disabled])') return this.tagName === 'BUTTON' && !this.disabled;
      if (part === '[tabindex]:not([tabindex="-1"])') {
        return this.attrs.tabindex !== undefined && this.attrs.tabindex !== '-1';
      }
      return false;
    });
  }

  querySelectorAll(selector) {
    const found = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (child.matchesSelector(selector)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  focus() {
    // Browsers ignore focus() on elements inside an inert subtree or hidden element.
    if (this.hidden || this.disabled || this.closest('[hidden], [inert]')) return;
    document.activeElement = this;
  }
}

const body = new Element('body');
const skipLink = body.append(new Element('a', { class: 'skip-link', href: '#main-content' }));
const desktopNav = body.append(new Element('aside', { class: 'desktop-nav' }));
const mobileTopbar = body.append(new Element('header', { class: 'mobile-topbar' }));
const pageContent = body.append(new Element('main', { class: 'page-content' }));
const mobileTabs = body.append(new Element('nav', { class: 'mobile-tabs' }));
const opener = mobileTabs.append(new Element('button', { 'data-more-open': '', 'aria-expanded': 'false' }));
const backdrop = body.append(new Element('div', { class: 'sheet-backdrop', 'data-more-close': '', hidden: '' }));
const sheet = body.append(new Element('section', { id: 'more-sheet', class: 'more-sheet', hidden: '' }));

const closeButton = sheet.append(new Element('button', { 'data-more-close': '', 'aria-label': 'Close menu' }));
const nav = sheet.append(new Element('nav'));
const links = [];
for (let i = 0; i < 17; i += 1) {
  links.push(nav.append(new Element('a', { class: 'nav-row', href: `/view-${i}` })));
}
const hiddenLink = nav.append(new Element('a', { class: 'nav-row', href: '/hidden', hidden: '' }));
const disabledButton = nav.append(new Element('button', { disabled: '' }));

const docListeners = {};
const document = {
  body,
  documentElement: { dataset: {} },
  cookie: '',
  hidden: false,
  activeElement: opener,
  querySelector: (s) => body.querySelector(s),
  querySelectorAll: (s) => body.querySelectorAll(s),
  addEventListener(type, fn) {
    (docListeners[type] = docListeners[type] || []).push(fn);
  },
  removeEventListener() {},
  dispatchEvent(event) {
    for (const fn of docListeners[event.type] || []) fn(event);
  },
};

const window = {
  document,
  location: { href: 'http://example.com/', pathname: '/' },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener() {},
  getComputedStyle: (el) => ({
    display: el.style.display || 'block',
    visibility: el.style.visibility || 'visible',
  }),
};

const sandbox = {
  window,
  document,
  matchMedia: window.matchMedia,
  history: { pushState() {} },
  localStorage: { getItem: () => '', setItem() {} },
  URL,
  console,
  setInterval,
  clearInterval,
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: scriptPath });

function sendKey(key, opts = {}) {
  let defaultPrevented = false;
  document.dispatchEvent({
    type: 'keydown',
    key,
    shiftKey: Boolean(opts.shiftKey),
    altKey: Boolean(opts.altKey),
    ctrlKey: Boolean(opts.ctrlKey),
    metaKey: Boolean(opts.metaKey),
    preventDefault() { defaultPrevented = true; },
  });
  return defaultPrevented;
}

const siblings = {
  skipLink,
  desktopNav,
  mobileTopbar,
  pageContent,
  mobileTabs,
};

function inertState() {
  return {
    skipLink: skipLink.inert,
    desktopNav: desktopNav.inert,
    mobileTopbar: mobileTopbar.inert,
    pageContent: pageContent.inert,
    mobileTabs: mobileTabs.inert,
    backdrop: backdrop.inert,
    sheet: sheet.inert,
  };
}

if (mode === 'open_and_trap') {
  const closedTabPrevented = sendKey('Tab');

  opener.click();
  const afterOpen = {
    sheetHidden: sheet.hidden,
    backdropHidden: backdrop.hidden,
    ariaExpanded: opener.getAttribute('aria-expanded'),
    overflow: body.style.overflow,
    activeIsClose: document.activeElement === closeButton,
    inert: inertState(),
  };

  // Shift+Tab on first control (Close) wraps to the last visible link, skipping hidden/disabled controls.
  const shiftWrapPrevented = sendKey('Tab', { shiftKey: true });
  const afterShiftWrap = {
    activeIsLastLink: document.activeElement === links[links.length - 1],
    activeIsHidden: document.activeElement === hiddenLink,
    activeIsDisabled: document.activeElement === disabledButton,
  };

  // Tab on last visible link wraps back to Close.
  const forwardWrapPrevented = sendKey('Tab');
  const afterForwardWrap = {
    activeIsClose: document.activeElement === closeButton,
  };

  // Tab on an interior link lets native browser tab order proceed (does not preventDefault).
  links[0].focus();
  const middleTabPrevented = sendKey('Tab');
  const middleShiftTabPrevented = sendKey('Tab', { shiftKey: true });

  // Ctrl+Tab is not hijacked.
  links[links.length - 1].focus();
  const ctrlTabPrevented = sendKey('Tab', { ctrlKey: true });

  // Focus outside the sheet is pulled back in on Tab and Shift+Tab.
  document.activeElement = body;
  const outsideTabPrevented = sendKey('Tab');
  const pulledToFirst = document.activeElement === closeButton;
  document.activeElement = body;
  const outsideShiftPrevented = sendKey('Tab', { shiftKey: true });
  const pulledToLast = document.activeElement === links[links.length - 1];

  console.log(JSON.stringify({
    closedTabPrevented,
    afterOpen,
    shiftWrapPrevented,
    afterShiftWrap,
    forwardWrapPrevented,
    afterForwardWrap,
    middleTabPrevented,
    middleShiftTabPrevented,
    ctrlTabPrevented,
    outsideTabPrevented,
    pulledToFirst,
    outsideShiftPrevented,
    pulledToLast,
  }));
} else if (mode === 'dismiss_paths') {
  const results = {};
  for (const [name, dismiss] of [
    ['escape', () => sendKey('Escape')],
    ['closeButton', () => closeButton.click()],
    ['backdrop', () => backdrop.click()],
  ]) {
    opener.click();
    dismiss();
    results[name] = {
      sheetHidden: sheet.hidden,
      backdropHidden: backdrop.hidden,
      ariaExpanded: opener.getAttribute('aria-expanded'),
      overflow: body.style.overflow,
      activeIsOpener: document.activeElement === opener,
      inert: inertState(),
    };
  }
  console.log(JSON.stringify(results));
}
"""


def _run_node(mode: str) -> dict:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed on PATH")
    run = subprocess.run(
        [node, "-e", NODE_HARNESS, str(LOOM_JS), mode],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if run.returncode != 0:
        raise AssertionError(f"node harness failed (exit {run.returncode}): {run.stderr}")
    return json.loads(run.stdout)


class MoreSheetFocusTrapTests(unittest.TestCase):
    """Verify #more-sheet traps Tab/Shift+Tab and toggles inert on background siblings."""

    def test_shell_renders_more_sheet_dialog_and_expected_view_links(self):
        html = page("Floor", "floor", "<p>Body</p>", status="OK")
        self.assertIn('id="more-sheet"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn('data-more-open', html)
        self.assertIn('data-more-close', html)
        expected_more_links = len(VIEWS) - len(MOBILE_TABS)
        self.assertEqual(expected_more_links, 18)

    def test_loom_js_contains_focus_trap_and_inert_helpers(self):
        script = LOOM_JS.read_text(encoding="utf-8")
        self.assertIn("child.inert = open", script)
        self.assertIn("event.key === 'Tab'", script)
        self.assertIn("event.shiftKey", script)
        self.assertIn("event.key === 'Escape'", script)
        self.assertIn("aria-expanded", script)

    def test_open_sets_inert_on_background_siblings_and_traps_tab_cycle(self):
        result = _run_node("open_and_trap")
        self.assertFalse(result["closedTabPrevented"])

        opened = result["afterOpen"]
        self.assertFalse(opened["sheetHidden"])
        self.assertFalse(opened["backdropHidden"])
        self.assertEqual(opened["ariaExpanded"], "true")
        self.assertEqual(opened["overflow"], "hidden")
        self.assertTrue(opened["activeIsClose"])
        self.assertEqual(
            opened["inert"],
            {
                "skipLink": True,
                "desktopNav": True,
                "mobileTopbar": True,
                "pageContent": True,
                "mobileTabs": True,
                "backdrop": False,
                "sheet": False,
            },
        )

        self.assertTrue(result["shiftWrapPrevented"])
        self.assertTrue(result["afterShiftWrap"]["activeIsLastLink"])
        self.assertFalse(result["afterShiftWrap"]["activeIsHidden"])
        self.assertFalse(result["afterShiftWrap"]["activeIsDisabled"])

        self.assertTrue(result["forwardWrapPrevented"])
        self.assertTrue(result["afterForwardWrap"]["activeIsClose"])

        self.assertFalse(result["middleTabPrevented"])
        self.assertFalse(result["middleShiftTabPrevented"])
        self.assertFalse(result["ctrlTabPrevented"])

        self.assertTrue(result["outsideTabPrevented"])
        self.assertTrue(result["pulledToFirst"])
        self.assertTrue(result["outsideShiftPrevented"])
        self.assertTrue(result["pulledToLast"])

    def test_escape_close_button_and_backdrop_clear_inert_and_restore_focus(self):
        results = _run_node("dismiss_paths")
        expected_inert = {
            "skipLink": False,
            "desktopNav": False,
            "mobileTopbar": False,
            "pageContent": False,
            "mobileTabs": False,
            "backdrop": False,
            "sheet": False,
        }
        for trigger in ("escape", "closeButton", "backdrop"):
            state = results[trigger]
            self.assertTrue(state["sheetHidden"], trigger)
            self.assertTrue(state["backdropHidden"], trigger)
            self.assertEqual(state["ariaExpanded"], "false", trigger)
            self.assertEqual(state["overflow"], "", trigger)
            self.assertTrue(state["activeIsOpener"], trigger)
            self.assertEqual(state["inert"], expected_inert, trigger)


if __name__ == "__main__":
    unittest.main()
