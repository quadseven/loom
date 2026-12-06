"""The brain dashboard lists open factory incidents with ages and held counts.

The station's own view of a hold: an open `loom:factory` incident, and the
open `wait:incident` tickets whose newest status event names it (the same
HELD_FOR_RE the station's release path reads, bus/station.py). A ticket
whose newest event names a closed or absent incident counts for none of
them, and an unreadable source is shown as unavailable, never as zero.
"""
import unittest
from datetime import datetime, timezone

from dashboard import brain_view

FACTORY = "example-owner/factory"  # leak-guard-allow: fixture repo for the refs under test

NOW = datetime(2030, 1, 8, 12, 0, tzinfo=timezone.utc)


def incident(number, created="2030-01-05T12:00:00Z", closed=False, title="base check broken"):
    return {"repo": FACTORY, "number": number, "title": title,
            "labels": ["loom:factory"], "open": not closed,
            "created_at": created,
            "html_url": "https://github.com/example-owner/factory/issues/%d" % number,
            "body": ""}


def held(number, incident_ref, older_ref=None):
    # Status sections are newest first as written (bus/status.body_events).
    events = "- 2030-01-07T00:00:00Z held: factory incident %s; the agent did not run\n" % incident_ref
    if older_ref:
        events += "- 2030-01-06T00:00:00Z queued: factory incident %s; the agent did not run\n" % older_ref
    return {"repo": "example-owner/sample", "number": number, "title": "held work",
            "labels": ["wait:incident", "loom:queued"], "open": True,
            "created_at": "2030-01-06T00:00:00Z",
            "html_url": "https://github.com/example-owner/sample/issues/%d" % number,
            "body": ("work\n\n<!-- loom:status-body v1 begin -->\n---\n" + events +
                     "<!-- loom:status-body v1 end -->")}


class FactoryIncidentsTest(unittest.TestCase):
    def test_open_incidents_listed_with_age_and_closed_excluded(self):
        rows = [incident(99, created="2030-01-05T12:00:00Z"),
                incident(100, created="2030-01-08T09:00:00Z"),
                incident(101, closed=True)]
        got = brain_view.factory_incidents(rows, NOW)
        self.assertEqual([99, 100], [i["number"] for i in got["items"]])
        self.assertEqual("3 days ago", got["items"][0]["age"])
        self.assertEqual("3 hours ago", got["items"][1]["age"])
        self.assertEqual("%s#99" % FACTORY, got["items"][0]["ref"])

    def test_held_counts_follow_the_newest_status_event(self):
        rows = [incident(99), incident(100),
                held(1, "%s#99" % FACTORY),
                held(2, "%s#99" % FACTORY, older_ref="%s#100" % FACTORY),
                held(3, "%s#100" % FACTORY),
                held(4, "%s#555" % FACTORY),
                {"repo": "example-owner/sample", "number": 5, "title": "not held",
                 "labels": ["loom:queued"], "open": True, "created_at": "2030-01-06T00:00:00Z",
                 "html_url": "https://github.com/example-owner/sample/issues/5",
                 "body": "factory incident %s#99" % FACTORY}]
        got = {i["number"]: i["held"] for i in brain_view.factory_incidents(rows, NOW)["items"]}
        self.assertEqual({99: 2, 100: 1}, got)

    def test_the_last_status_section_is_the_authoritative_one(self):
        # bus/status.body_events reads the LAST status-body section when a
        # body carries several, and with_body_events appends the replacement
        # section at the end, so a re-held ticket's newest section names its
        # current incident. The older section naming #100 must not count.
        twice_held = {
            "repo": "example-owner/sample", "number": 9, "title": "re-held",
            "labels": ["wait:incident", "loom:queued"], "open": True,
            "created_at": "2030-01-06T00:00:00Z",
            "html_url": "https://github.com/example-owner/sample/issues/9",
            "body": ("work\n\n<!-- loom:status-body v1 begin -->\n---\n"
                     + ("- 2030-01-06T00:00:00Z held: factory incident "
                        "%s#100; the agent did not run\n" % FACTORY)
                     + "<!-- loom:status-body v1 end -->\n"
                     + "<!-- loom:status-body v1 begin -->\n---\n"
                     + ("- 2030-01-07T00:00:00Z held: factory incident "
                        "%s#99; the agent did not run\n" % FACTORY)
                     + "<!-- loom:status-body v1 end -->")}
        rows = [incident(99), incident(100), twice_held]
        got = {i["number"]: i["held"] for i in brain_view.factory_incidents(rows, NOW)["items"]}
        self.assertEqual({99: 1, 100: 0}, got)

    def test_unavailable_source_is_not_a_zero_count(self):
        got = brain_view.factory_incidents(None, NOW, error="ticket source unreadable")
        self.assertTrue(got["unavailable"])
        self.assertEqual([], got["items"])
        self.assertIn("ticket source unreadable", got["error"])
        html = brain_view.render_factory_incidents(got)
        self.assertIn("unavailable", html)
        self.assertNotIn("0 tickets held", html)

    def test_render_escapes_issue_text_and_links_incidents(self):
        rows = [incident(99, title="<script>alert(1)</script> base check")]
        html = brain_view.render_factory_incidents(brain_view.factory_incidents(rows, NOW))
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("%s#99" % FACTORY, html)
        self.assertIn("3 days ago", html)

    def test_no_open_incidents_says_so(self):
        html = brain_view.render_factory_incidents(brain_view.factory_incidents([], NOW))
        self.assertIn("No open factory incidents", html)

    def test_build_brain_carries_the_incident_section(self):
        rows = [incident(99), held(1, "%s#99" % FACTORY)]
        data = brain_view.build_brain({}, "", [], tickets=rows, now=NOW)
        html = brain_view.render_brain(data)
        self.assertIn("Factory incidents", html)
        self.assertIn("1 ticket held", html)


if __name__ == "__main__":
    unittest.main()
