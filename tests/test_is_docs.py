"""Direct tests for bus/change_class.is_docs."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bus import change_class  # noqa: E402


class IsDocsTest(unittest.TestCase):
    def test_a_license_file_is_docs_at_any_depth(self):
        self.assertTrue(change_class.is_docs("LICENSE"))
        self.assertTrue(change_class.is_docs("license"))
        self.assertTrue(change_class.is_docs("vendor/pkg/LICENSE"))

    def test_markdown_and_text_files_are_docs(self):
        self.assertTrue(change_class.is_docs("README.md"))
        self.assertTrue(change_class.is_docs("notes.TXT"))
        self.assertTrue(change_class.is_docs("bus/guide.md"))

    def test_the_docs_folder_is_docs(self):
        self.assertTrue(change_class.is_docs("docs"))
        self.assertTrue(change_class.is_docs("docs/runbook.py"))
        self.assertFalse(change_class.is_docs("docsite/index.py"))

    def test_code_and_empty_paths_are_not_docs(self):
        self.assertFalse(change_class.is_docs("bus/station.py"))
        self.assertFalse(change_class.is_docs("LICENSE.py"))
        self.assertFalse(change_class.is_docs(""))
        self.assertFalse(change_class.is_docs("   "))
        self.assertFalse(change_class.is_docs(None))


if __name__ == "__main__":
    unittest.main()
