from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "templates" / "business-repo" / "scripts" / "check_prose.py"
SECTIONS = {
    "research": ("Summary", "Question and scope", "Findings", "Estimates and assumptions",
                 "Confidence", "Not verified", "Sources", "Next questions"),
    "study": ("Summary", "Subject and why it matters", "Offer, positioning and pricing",
              "Channels and messaging", "Strengths and gaps against us", "Confidence",
              "Not verified", "Sources"),
    "memo": ("Decision needed", "Options", "Criteria", "Evidence per option", "Recommendation with confidence",
             "Risks", "Disagreements", "Not verified", "Sources", "Owner decision"),
    "outreach": ("Why this recipient", "Message", "What we ask for", "Facts used in the message",
                 "Notes for the sender", "Follow-up plan", "Not verified"),
    "plan": ("Goal and metric", "Audience", "Channels and tactics", "Budget", "Timeline", "Risks",
             "Assumptions to test", "What we will not do", "Sources", "Not verified"),
}
SOURCE_ROWS = (
    ("S1", "https://example.com/one", "Example Publisher One", "primary", "2026-11-30", "A short source quote."),
    ("S2", "https://example.com/two", "Example Publisher Two", "secondary", "2026-11-30", "A second short quote."),
    ("S3", "https://example.com/three", "Example Publisher Three", "tertiary", "2026-11-30", "A third short quote."),
)


def valid_document(kind: str) -> str:
    fields = [
        ("kind", kind),
        ("title", "A useful document"),
        ("question", "questions/001-example.md"),
        ("status", "proposed" if kind == "memo" else "draft"),
        ("supersedes", "none"),
        ("created", "2026-11-30"),
        ("author_lane", "example-lane"),
        ("confidence", "medium"),
        ("confidence_reason", "The available evidence supports this level."),
        ("regulatory", "false"),
        ("entities", "[]"),
    ]
    if kind == "outreach":
        fields.extend((
            ("recipient", "Example organization, procurement role"),
            ("contact_route", "Public contact page listed in the sources"),
            ("purpose", "Ask about published product information."),
            ("channel", "email"),
            ("approval", ""),
        ))
    front = "---\n" + "".join("%s: %s\n" % pair for pair in fields) + "---\n"
    sections = []
    for section in SECTIONS[kind]:
        if section == "Sources":
            rows = ["| id | url | publisher | kind | accessed date | verbatim quote |",
                    "| --- | --- | --- | --- | --- | --- |"]
            rows.extend("| %s | %s | %s | %s | %s | %s |" % row for row in SOURCE_ROWS)
            content = "\n".join(rows)
        elif section == "Findings" and kind == "research":
            content = "First finding [S1].\n\nSecond finding [S2].\n\nThird finding [S3]."
        elif section == "Summary" and kind == "study":
            content = "A concise summary uses [S1], [S2] and [S3]."
        elif section == "Not verified":
            content = "The next review date is not verified."
        elif section == "Owner decision":
            content = ""
        elif kind == "outreach":
            content = "This section records the relevant communication details."
        else:
            content = "This section records the relevant evidence [S1] [S2] [S3]."
        sections.append("## %s\n\n%s" % (section, content))
    return front + "\n".join(sections) + "\n"


class BusinessProseCheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_doc(self, kind: str, content: str, name: str = "document.md") -> Path:
        relative = {
            "research": "research/example",
            "study": "competitors/example",
            "memo": "memos/example",
            "outreach": "outbox/drafts/example",
            "plan": "plans/example",
        }[kind]
        path = self.root / relative / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_check(self, timeout=10):
        return subprocess.run(
            [sys.executable, "-B", str(CHECKER)],
            cwd=self.root, capture_output=True, text=True, timeout=timeout,
        )

    def assert_rule(self, kind: str, content: str, rule: str):
        path = self.write_doc(kind, content)
        result = self.run_check()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertRegex(output, r"%s:\d+: %s:" % (path.relative_to(self.root), rule))

    def test_one_passing_fixture_for_each_kind(self):
        for kind in SECTIONS:
            with self.subTest(kind=kind):
                self.write_doc(kind, valid_document(kind), kind + ".md")
                result = self.run_check()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for path in self.root.rglob("*.md"):
                    path.unlink()

    def test_front_matter_schema_rejects_missing_required_field(self):
        self.assert_rule("research", valid_document("research").replace("title: A useful document\n", ""),
                         "front-matter-schema")

    def test_front_matter_schema_rejects_unknown_field(self):
        self.assert_rule("research", valid_document("research").replace("kind: research\n", "kind: research\nextra: value\n"),
                         "front-matter-schema")

    def test_front_matter_kind_must_match_output_path(self):
        self.assert_rule("research", valid_document("research").replace("kind: research", "kind: study"),
                         "front-matter-kind")

    def test_missing_required_section_fails(self):
        text = valid_document("research").replace(
            "## Question and scope\n\nThis section records the relevant evidence [S1] [S2] [S3].", "")
        self.assert_rule("research", text, "required-section-missing")

    def test_required_sections_follow_template_order(self):
        text = valid_document("research")
        summary = text.index("## Summary")
        question = text.index("## Question and scope")
        findings = text.index("## Findings")
        text = text[:summary] + text[question:findings] + text[summary:question] + text[findings:]
        self.assert_rule("research", text, "required-section-order")

    def test_duplicate_required_section_fails(self):
        text = valid_document("research") + "\n## Summary\nA repeated summary.\n"
        self.assert_rule("research", text, "required-section-duplicate")

    def test_empty_required_section_fails(self):
        text = valid_document("research").replace("## Question and scope\n\nThis section records the relevant evidence [S1] [S2] [S3].", "## Question and scope\n\n")
        self.assert_rule("research", text, "required-section-empty")

    def test_section_word_bound_fails(self):
        text = valid_document("plan").replace("This section records the relevant evidence [S1] [S2] [S3].", "word " * 1001, 1)
        self.assert_rule("plan", text, "section-word-count")

    def test_summary_over_150_words_fails(self):
        text = valid_document("research").replace(
            "This section records the relevant evidence [S1] [S2] [S3].", "word " * 151, 1)
        self.assert_rule("research", text, "section-word-count")

    def test_confidence_enum_is_checked(self):
        self.assert_rule("research", valid_document("research").replace("confidence: medium", "confidence: maybe"),
                         "confidence-value")

    def test_confidence_reason_must_be_one_sentence(self):
        self.assert_rule("research", valid_document("research").replace(
            "The available evidence supports this level.", "The evidence is limited. More work is needed."),
            "confidence-reason")

    def test_not_verified_must_be_non_empty(self):
        text = valid_document("research").replace("The next review date is not verified.", "")
        self.assert_rule("research", text, "not-verified-empty")

    def test_placeholder_words_are_rejected(self):
        original = valid_document("research")
        for marker in ("TODO", "TBD", "lorem ipsum"):
            with self.subTest(marker=marker):
                self.assert_rule("research", original.replace("Next questions", "Next questions\n\n" + marker),
                                 "placeholder")

    def test_bracketed_insert_marker_is_rejected(self):
        self.assert_rule("research", valid_document("research").replace(
            "Next questions", "Next questions\n\n[INSERT organization name]"), "placeholder")

    def test_empty_table_cell_is_rejected(self):
        text = valid_document("memo").replace(
            "## Owner decision\n\n", "## Owner decision\n\n| Option | Evidence |\n| --- | --- |\n| A |  |\n\n")
        self.assert_rule("memo", text, "empty-table-cell")

    def test_empty_trailing_table_cell_without_outer_pipes_is_rejected(self):
        text = valid_document("memo").replace(
            "## Options\n\nThis section records the relevant evidence [S1] [S2] [S3].",
            "## Options\n\nOption | Evidence\n--- | ---\nOption A [S1] |")
        self.assert_rule("memo", text, "empty-table-cell")

    def test_literal_na_in_required_section_is_rejected(self):
        text = valid_document("research").replace(
            "The next review date is not verified.", "The next review date is N/A.")
        self.assert_rule("research", text, "placeholder")

    def test_findings_paragraph_requires_a_source_tag(self):
        text = valid_document("research").replace("First finding [S1].", "First finding has no source.")
        self.assert_rule("research", text, "finding-citation")

    def test_each_table_row_requires_a_source_tag(self):
        text = valid_document("memo").replace(
            "## Owner decision\n\n", "## Owner decision\n\n| Option | Evidence |\n| --- | --- |\n| A | Evidence without a tag |\n")
        self.assert_rule("memo", text, "table-row-citation")

    def test_table_rows_without_outer_pipes_require_a_source_tag(self):
        text = valid_document("memo").replace(
            "## Options\n\nThis section records the relevant evidence [S1] [S2] [S3].",
            "## Options\n\nOption | Evidence\n--- | ---\nA | Evidence without a tag")
        self.assert_rule("memo", text, "table-row-citation")

    def test_currency_percent_unit_and_year_numbers_need_a_same_sentence_tag(self):
        for claim in ("The price is $12.", "The rate is 12%.", "The load is 12 kg.", "The plan starts in 2026."):
            with self.subTest(claim=claim):
                text = valid_document("plan").replace(
                    "This section records the relevant evidence [S1] [S2] [S3].", claim, 1)
                self.assert_rule("plan", text, "number-citation")

    def test_number_with_same_sentence_tag_passes(self):
        text = valid_document("plan").replace(
            "This section records the relevant evidence [S1] [S2] [S3].", "The price is $12 (estimate).", 1)
        self.write_doc("plan", text)
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_sources_table_requires_all_columns(self):
        text = valid_document("research").replace("| id | url | publisher | kind | accessed date | verbatim quote |",
                                                  "| id | url | kind | accessed date | verbatim quote |")
        self.assert_rule("research", text, "sources-schema")

    def test_sources_table_without_outer_pipes_passes(self):
        text = valid_document("research")
        text = "\n".join(line.strip("| ") if line.lstrip().startswith("|") else line
                          for line in text.splitlines()) + "\n"
        self.write_doc("research", text)
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_source_kind_and_accessed_date_are_validated(self):
        for old, new in (("| primary | 2026-11-30 |", "| invalid | 2026-11-30 |"),
                         ("| primary | 2026-11-30 |", "| primary | 11/30/2026 |")):
            with self.subTest(replacement=new):
                text = valid_document("research").replace(old, new, 1)
                self.assert_rule("research", text, "source-field")

    def test_source_url_and_publisher_are_required(self):
        replacements = (("https://example.com/one", "not-a-url"),
                        ("Example Publisher One", ""))
        for old, new in replacements:
            with self.subTest(replacement=new):
                text = valid_document("research").replace(old, new, 1)
                self.assert_rule("research", text, "source-field")

    def test_research_sources_include_a_primary_source(self):
        text = valid_document("research").replace("| primary |", "| secondary |", 1)
        self.assert_rule("research", text, "sources-minimum")

    def test_source_quote_is_limited_to_25_words(self):
        too_long = " ".join("quote" for _ in range(26))
        text = valid_document("research").replace("A short source quote.", too_long)
        self.assert_rule("research", text, "source-quote-length")

    def test_cited_id_must_exist(self):
        text = valid_document("research").replace("First finding [S1].", "First finding [S9].")
        self.assert_rule("research", text, "source-id-unknown")

    def test_every_listed_source_must_be_cited(self):
        text = valid_document("research").replace("[S2]", "[S1]")
        self.assert_rule("research", text, "source-id-uncited")

    def test_kit_templates_are_ignored_when_no_documents_exist(self):
        template = self.root / ".loom" / "kinds" / "research.md"
        template.parent.mkdir(parents=True)
        template.write_text("---\nkind: research\ntitle: <one line>\n---\nTODO", encoding="utf-8")
        (self.root / "README.md").write_text("Business repo", encoding="utf-8")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_check_finishes_offline_on_200_documents_in_under_ten_seconds(self):
        for index in range(200):
            self.write_doc("research", valid_document("research"), "%03d.md" % index)
        started = time.monotonic()
        result = self.run_check(timeout=10)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(elapsed, 10)


if __name__ == "__main__":
    unittest.main()
