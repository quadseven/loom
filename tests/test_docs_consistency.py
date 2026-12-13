"""Documentation consistency checks for README.md, GLOSSARY.md, and docs/OVERVIEW.md.

Keeps top-level documentation aligned with AGENTS.md's required README sections,
the top-level docs/*.md directory, and the canonical loom:* labels in bus/labels.py.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Collection

from bus.labels import LABELS

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS_DIR = ROOT / "docs"
LABEL_DOCS = (
    ROOT / "README.md",
    ROOT / "GLOSSARY.md",
    ROOT / "docs" / "OVERVIEW.md",
)

REQUIRED_README_SECTIONS = (
    "Status",
    "Quick start",
    "How to test",
    "How it deploys",
    "Layout",
    "Docs",
)

H2_HEADING = re.compile(r"^## +(.*\S)\s*$", re.MULTILINE)
LAST_CHECKED = re.compile(r"^Last checked against the code:\s*\d{4}-\d{2}-\d{2}\.?\s*$", re.MULTILINE)
TOP_LEVEL_DOC_REF = re.compile(r"(?<![A-Za-z0-9_./-])(docs/[A-Za-z0-9_.-]+\.md)(?![A-Za-z0-9_./-])")
BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")


def missing_readme_sections(text: str) -> list[str]:
    """Return required AGENTS.md level-2 headings absent from README text."""
    present = set(H2_HEADING.findall(text))
    return [name for name in REQUIRED_README_SECTIONS if name not in present]


def has_last_checked_line(text: str) -> bool:
    """Return True when README text includes a dated 'Last checked against the code:' line."""
    return bool(LAST_CHECKED.search(text))


def readme_doc_refs(text: str) -> set[str]:
    """Return unique top-level docs/*.md paths referenced in text."""
    return set(TOP_LEVEL_DOC_REF.findall(text))


def unknown_loom_labels(text: str, known_labels: Collection[str]) -> list[str]:
    """Return sorted backticked loom:* tokens in text that are not in known_labels."""
    known = set(known_labels)
    unknown = {span for span in BACKTICK_SPAN.findall(text) if span.startswith("loom:") and span not in known}
    return sorted(unknown)


class DocsConsistency(unittest.TestCase):
    """Verify README.md, GLOSSARY.md, and docs/OVERVIEW.md against the repository."""

    def setUp(self):
        self.readme_text = README.read_text(encoding="utf-8")

    def test_readme_has_required_sections_and_last_checked_date(self):
        self.assertEqual(
            missing_readme_sections(self.readme_text),
            [],
            "README.md is missing required AGENTS.md sections",
        )
        self.assertTrue(
            has_last_checked_line(self.readme_text),
            "README.md must include a 'Last checked against the code: YYYY-MM-DD' line",
        )

    def test_readme_lists_every_top_level_doc_and_all_refs_exist(self):
        top_level_docs = {f"docs/{path.name}" for path in DOCS_DIR.glob("*.md")}
        referenced = readme_doc_refs(self.readme_text)
        missing = sorted(top_level_docs - referenced)
        stale = sorted(ref for ref in referenced if not (ROOT / ref).is_file())
        self.assertEqual(missing, [], "top-level docs/*.md files missing from README.md")
        self.assertEqual(stale, [], "docs/*.md paths referenced in README.md that do not exist")

    def test_backticked_loom_labels_exist_in_bus_labels(self):
        for doc_path in LABEL_DOCS:
            text = doc_path.read_text(encoding="utf-8")
            unknown = unknown_loom_labels(text, LABELS)
            self.assertEqual(
                unknown,
                [],
                f"{doc_path.relative_to(ROOT)} references unknown loom:* labels",
            )


class DocsConsistencyHelpers(unittest.TestCase):
    """Verify helper checks catch missing sections, stale refs, and unknown labels."""

    def test_missing_readme_sections_reports_absent_headings(self):
        sample = "## Status\n\n## Quick start\n"
        self.assertEqual(
            missing_readme_sections(sample),
            ["How to test", "How it deploys", "Layout", "Docs"],
        )

    def test_has_last_checked_line_checks_dated_marker(self):
        self.assertTrue(has_last_checked_line("Last checked against the code: 2026-12-13.\n"))
        self.assertFalse(has_last_checked_line("Last checked against the code: soon.\n"))
        self.assertFalse(has_last_checked_line("# Loom\n"))

    def test_readme_doc_refs_extracts_top_level_docs_only(self):
        sample = "See `docs/OVERVIEW.md`, docs/LANES.md, and docs/design/plan.md."
        self.assertEqual(readme_doc_refs(sample), {"docs/OVERVIEW.md", "docs/LANES.md"})

    def test_unknown_loom_labels_flags_unknown_and_ignores_markers(self):
        sample = "Use `loom:queued`, `loom:not-real`, and `<!-- loom:ask v1 -->`."
        self.assertEqual(unknown_loom_labels(sample, {"loom:queued"}), ["loom:not-real"])


if __name__ == "__main__":
    unittest.main()
