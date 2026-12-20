"""The business repo prose check rejects structural and citation defects."""

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "templates" / "business-repo" / "scripts" / "check_prose.py"
DOC_PATHS = {
    "research": "research/example.md",
    "study": "competitors/example.md",
    "memo": "memos/example.md",
    "outreach": "outbox/drafts/example.md",
    "plan": "plans/example.md",
}
SECTIONS = {
    "research": ["Summary", "Question and scope", "Findings",
                 "Estimates and assumptions", "Confidence", "Not verified",
                 "Sources", "Next questions"],
    "study": ["Summary", "Subject and why it matters",
              "Offer, positioning and pricing", "Channels and messaging",
              "Strengths and gaps against us", "Confidence", "Not verified",
              "Sources"],
    "memo": ["Decision needed", "Options", "Criteria", "Evidence per option",
             "Recommendation with confidence", "Risks", "Disagreements",
             "Not verified", "Sources", "Owner decision"],
    "outreach": ["Why this recipient", "Message", "What we ask for",
                 "Facts used in the message", "Notes for the sender",
                 "Follow-up plan", "Sources", "Not verified"],
    "plan": ["Goal and metric", "Audience", "Channels and tactics", "Budget",
             "Timeline", "Risks", "Assumptions to test", "What we will not do",
             "Sources", "Not verified"],
}
COMMON_FRONT = """kind: {kind}
title: A sample business document
question: questions/example.md
status: {status}
supersedes: none
created: 2026-12-03
author_lane: sample-lane
confidence: medium
confidence_reason: Evidence remains limited to reviewed records.
regulatory: false
entities: []"""


SOURCES_TABLE = ("| id | url | publisher | kind | accessed date | quote |\n"
                 "|---|---|---|---|---|---|\n"
                 "| [S1] | https://example.com/report | Example publisher | "
                 "primary | 2026-12-03 | A short source quote. |")
CITED_SECTIONS = ("Offer, positioning and pricing", "Channels and messaging",
                  "Strengths and gaps against us", "Evidence per option",
                  "Recommendation with confidence", "Why this recipient",
                  "Facts used in the message", "Assumptions to test")
SECTION_CONTENT = {
    "Sources": SOURCES_TABLE,
    # The owner fills this section in after review; the brain files it blank.
    "Owner decision": "",
    "Summary": "A concise summary describes the available evidence.",
    "Findings": "The available market evidence changed in 2025 [S1].",
    "Budget": "The initial budget is $500 (estimate).",
    "Not verified": "Provider terms were not independently reviewed.",
}
CITED_CONTENT = "The reviewed evidence supports this observation [S1]."
DEFAULT_CONTENT = "The reviewed information supports this section."


def section_content(section):
    if section in SECTION_CONTENT:
        return SECTION_CONTENT[section]
    return CITED_CONTENT if section in CITED_SECTIONS else DEFAULT_CONTENT


def fixture_front_matter(kind):
    status = "proposed" if kind == "memo" else "draft"
    front = COMMON_FRONT.format(kind=kind, status=status)
    if kind == "outreach":
        front += "\nrecipient: Example organization, research role\n"
        front += "contact_route: [S1]\npurpose: Request public information.\n"
        front += "channel: email\napproval:\n"
    return front


def fixture_document(kind="research"):
    """Return one complete, small document for a kind."""
    blocks = ["## " + section + "\n\n" + section_content(section)
              for section in SECTIONS[kind]]
    return "---\n" + fixture_front_matter(kind) + "\n---\n\n" + "\n\n".join(blocks) + "\n"


class BusinessRepoProseCheck(unittest.TestCase):
    def write_doc(self, root, kind, text):
        path = root / DOC_PATHS[kind]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_check(self, root):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--all"], cwd=root, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )

    def assert_passes(self, text, kind="research"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_doc(root, kind, text)
            result = self.run_check(root)
            self.assertEqual(result.returncode, 0, result.stderr)

    def assert_rule(self, text, rule, kind="research"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = self.write_doc(root, kind, text)
            result = self.run_check(root)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            relative = path.relative_to(root).as_posix()
            self.assertRegex(result.stderr, rf"{relative}:\d+: {rule}:")

    def test_one_passing_fixture_per_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for kind in SECTIONS:
                self.write_doc(root, kind, fixture_document(kind))
            result = self.run_check(root)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_memo_owner_decision_may_be_blank(self):
        text = fixture_document("memo")
        self.assertIn("## Owner decision\n\n", text)
        self.assert_passes(text, "memo")

    def test_memo_owner_decision_may_be_filled_by_owner(self):
        text = fixture_document("memo").replace(
            "## Owner decision\n\n", "## Owner decision\n\nThe owner chose option A.\n")
        self.assert_passes(text, "memo")

    def test_memo_without_owner_decision_section_is_rejected(self):
        text = fixture_document("memo").replace("## Owner decision\n\n", "")
        self.assert_rule(text, "section_missing", kind="memo")

    def test_front_matter_schema_rejects_missing_field(self):
        text = fixture_document().replace("title: A sample business document\n", "")
        self.assert_rule(text, "front_matter_schema")

    def test_front_matter_schema_rejects_unknown_field(self):
        text = fixture_document().replace("kind: research\n", "kind: research\nextra: value\n")
        self.assert_rule(text, "front_matter_schema")

    def test_required_section_must_be_present(self):
        text = fixture_document().replace("## Findings\n\nThe available market evidence changed in 2025 [S1].\n\n", "")
        self.assert_rule(text, "section_missing")

    def test_required_section_must_not_be_empty(self):
        text = fixture_document().replace("## Findings\n\nThe available market evidence changed in 2025 [S1].", "## Findings\n\n")
        self.assert_rule(text, "section_empty")

    def test_section_word_count_has_bounds(self):
        words = " ".join("word" for _ in range(1001))
        text = fixture_document().replace("## Findings\n\nThe available market evidence changed in 2025 [S1].",
                                          "## Findings\n\n" + words + " [S1]")
        self.assert_rule(text, "section_word_count")

    def test_section_word_count_rejects_too_little_content(self):
        text = fixture_document().replace(
            "## Question and scope\n\nThe reviewed information supports this section.",
            "## Question and scope\n\nScope.")
        self.assert_rule(text, "section_word_count")

    def test_summary_limit_is_150_words(self):
        words = " ".join("word" for _ in range(151))
        text = fixture_document().replace("## Summary\n\nA concise summary describes the available evidence.",
                                          "## Summary\n\n" + words)
        self.assert_rule(text, "section_word_count")

    def test_confidence_value_is_limited_to_low_medium_high(self):
        text = fixture_document().replace("confidence: medium", "confidence: certain")
        self.assert_rule(text, "confidence")

    def test_confidence_reason_must_be_one_sentence(self):
        text = fixture_document().replace(
            "confidence_reason: Evidence remains limited to reviewed records.",
            "confidence_reason: Evidence remains limited. More review is needed.")
        self.assert_rule(text, "confidence")

    def test_not_verified_must_have_content(self):
        text = fixture_document().replace(
            "## Not verified\n\nProvider terms were not independently reviewed.",
            "## Not verified\n\n")
        self.assert_rule(text, "section_empty")

    def test_placeholder_terms_are_rejected(self):
        for marker in ("TODO", "TBD", "lorem ipsum"):
            with self.subTest(marker=marker):
                text = fixture_document().replace(
                    "The reviewed information supports this section.",
                    marker + ": finish this section.")
                self.assert_rule(text, "placeholder")

    def test_bracketed_insert_marker_is_rejected(self):
        text = fixture_document().replace("The reviewed information supports this section.",
                                          "Contact [INSERT COMPANY NAME] for details.")
        self.assert_rule(text, "placeholder")

    def test_na_in_required_section_is_rejected(self):
        text = fixture_document().replace("The reviewed information supports this section.", "N/A")
        self.assert_rule(text, "placeholder")

    def test_empty_table_cell_is_rejected(self):
        text = fixture_document().replace("| Example publisher |", "|  |")
        self.assert_rule(text, "table_empty_cell")

    def test_findings_paragraph_needs_source_tag(self):
        text = fixture_document().replace(
            "The available market evidence changed in 2025 [S1].",
            "The available market evidence changed in 2025.")
        self.assert_rule(text, "citation_required")

    def test_each_number_category_needs_same_sentence_tag(self):
        for number in ("$500", "12%", "4 months", "2024"):
            with self.subTest(number=number):
                text = fixture_document().replace(
                    "The available market evidence changed in 2025 [S1].",
                    "The available market evidence includes " + number + ".")
                self.assert_rule(text, "number_citation")

    def test_a_tag_in_the_next_sentence_does_not_cover_a_number(self):
        text = fixture_document().replace(
            "The available market evidence changed in 2025 [S1].",
            "Revenue reached $500. The summary follows [S1].")
        self.assert_rule(text, "number_citation")

    def test_table_row_needs_source_tag(self):
        text = fixture_document().replace(
            "| [S1] | https://example.com/report | Example publisher | primary |",
            "| Source one | https://example.com/report | Example publisher | primary |")
        self.assert_rule(text, "citation_required")

    def test_sources_table_requires_schema(self):
        text = fixture_document().replace(
            "| id | url | publisher | kind | accessed date | quote |",
            "| name | link | publisher | kind | date | quote |")
        self.assert_rule(text, "source_table_schema")

    def test_source_kind_must_be_valid(self):
        text = fixture_document().replace("| primary | 2026-12-03 |", "| blog | 2026-12-03 |")
        self.assert_rule(text, "source_table_schema")

    def test_source_id_must_be_valid(self):
        text = fixture_document().replace("| [S1] | https://example.com/report |",
                                          "| [S0] | https://example.com/report |")
        self.assert_rule(text, "source_table_schema")

    def test_source_url_must_be_absolute_http(self):
        text = fixture_document().replace("https://example.com/report", "not a URL")
        self.assert_rule(text, "source_table_schema")

    def test_source_accessed_date_must_be_iso(self):
        text = fixture_document().replace("primary | 2026-12-03 |", "primary | yesterday |")
        self.assert_rule(text, "source_table_schema")

    def test_source_quote_is_limited_to_25_words(self):
        quote = " ".join("word" for _ in range(26))
        text = fixture_document().replace("A short source quote.", quote)
        self.assert_rule(text, "source_quote_length")

    def test_unknown_citation_id_is_rejected(self):
        text = fixture_document().replace("changed in 2025 [S1]", "changed in 2025 [S2]")
        self.assert_rule(text, "citation_unknown")

    def test_every_listed_source_must_be_cited(self):
        text = fixture_document().replace(
            "| [S1] | https://example.com/report | Example publisher | primary | 2026-12-03 | A short source quote. |",
            "| [S2] | https://example.com/report | Example publisher | primary | 2026-12-03 | A short source quote. |")
        self.assert_rule(text, "source_uncited")

    def test_url_outside_sources_is_rejected(self):
        text = fixture_document().replace("The reviewed information supports this section.",
                                          "See https://example.com/elsewhere for details.")
        self.assert_rule(text, "url_outside_sources")

    def test_a_stale_source_is_a_warning_never_a_failure(self):
        """A source accessed more than a year ago must not fail the base
        check: freshness rules are warnings only, so time cannot turn a
        green base red (docs/BUSINESS-MODE.md, section 8, 'Time and the base
        check')."""
        text = fixture_document().replace("| 2026-12-03 |", "| 2025-05-06 |")
        self.assert_passes(text)

    def test_two_hundred_documents_finish_within_ten_seconds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for number in range(200):
                path = root / "research" / ("document-" + str(number) + ".md")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(fixture_document())
            start = time.monotonic()
            result = self.run_check(root)
            elapsed = time.monotonic() - start
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(elapsed, 10.0)


if __name__ == "__main__":
    unittest.main()
