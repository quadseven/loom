"""Change classes (bus/change_class.py) and the Intent section."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bus import change_class  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SECURITY_CRITICAL_PATHS = (
    "bus/merge_tier.py",
    "bus/change_class.py",
    "bus/operator_hold.py",
    "bus/shadow.py",
    "bus/criteria_gate.py",
    "bus/live_adapter.py",
    "bus/station.py",
    "bus/github.py",
    "bus/runners.py",
    "lanes/run_lane.sh",
    "lanes/mac/station.sh",
    "lanes/mac/brain.sh",
    "lanes/github-bin/gh",
    "lanes/github-bin/claim_guard.py",
    "lanes/evidence/serve.py",
    "outside/remote_guard.py",
)


class ChangeClassTest(unittest.TestCase):
    def test_docs_only(self):
        files = ["README.md", "docs/guide.md", "LICENSE", "notes.txt"]
        self.assertEqual(change_class.classify(files, []), "docs")

    def test_tests_only(self):
        files = ["tests/test_a.py", "src/x_test.go"]
        self.assertEqual(change_class.classify(files, []), "tests")

    def test_mixed_logic(self):
        files = ["README.md", "tests/test_a.py", "src/a.py"]
        self.assertEqual(change_class.classify(files, []), "logic")

    def test_one_sensitive_path_wins_over_everything(self):
        patterns = ["bus/brain.py", ".github/"]
        files = ["README.md", "tests/test_a.py", "src/a.py",
                 ".github/workflows/ci.yml"]
        self.assertEqual(change_class.classify(files, patterns), "sensitive")
        self.assertEqual(change_class.classify(["bus/brain.py"], patterns),
                         "sensitive")

    def test_globs_read_with_comments_ignored(self):
        text = "# a comment\n\nbus/brain.py\n  # indented comment\n.github/\n"
        self.assertEqual(change_class.parse_patterns(text),
                         ["bus/brain.py", ".github/"])

    def test_intent_section_rendered_at_top_of_body(self):
        counts = {"sensitive": 0, "logic": 1, "tests": 1, "docs": 0}
        intent = change_class.render_intent(
            "logic", ["Fix the thing"], counts)
        body = change_class.with_intent("## Why\nx\n", intent)
        self.assertTrue(body.startswith("## Intent\n"))
        self.assertIn("Class: logic", body)
        self.assertIn("- Fix the thing", body)
        self.assertIn("Files:", body)
        self.assertIn("## Why\nx", body)

    def test_degenerate_dot_slash_path_never_sensitive(self):
        self.assertFalse(change_class.is_sensitive("./", ["/"]))
        self.assertFalse(change_class.is_sensitive("./", [".github/"]))
        self.assertFalse(change_class.is_sensitive("a/b.py", ["/"]))
        self.assertTrue(change_class.is_sensitive(
            ".github/workflows/ci.yml", [".github/"]))

    def test_behavior_lines_fall_back_to_what(self):
        self.assertEqual(change_class.behavior_lines("", "Make it work.\n\nAgain."),
                         ["Make it work.", "Again."])
        self.assertEqual(change_class.behavior_lines("Did one.\nDid two.", "Other"),
                         ["Did one.", "Did two."])

    def test_repo_sensitive_paths_cover_all_security_critical_loom_files(self):
        sensitive_file = REPO_ROOT / change_class.SENSITIVE_FILE
        patterns = change_class.parse_patterns(sensitive_file.read_text(encoding="utf-8"))
        for rel_path in SECURITY_CRITICAL_PATHS + ("lanes/mac/install.sh", "bus/brain.py",
                                                   "bus/factory.py", "bus/proof.py"):
            with self.subTest(path=rel_path):
                self.assertEqual(change_class.classify([rel_path], patterns), "sensitive")
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            what_file = Path(tmp) / "what.md"
            summary_file.write_text("Harden enforcement paths\n", encoding="utf-8")
            what_file.write_text("", encoding="utf-8")
            for rel_path in SECURITY_CRITICAL_PATHS:
                files_list = Path(tmp) / "files.txt"
                files_list.write_text(rel_path + "\n", encoding="utf-8")
                cls, _ = change_class.intent_from_files(
                    str(files_list), str(sensitive_file), str(summary_file), str(what_file))
                self.assertEqual(cls, "sensitive", rel_path)
        # Routine non-sensitive paths keep their normal classes.
        self.assertEqual(change_class.classify(["bus/authors.py"], patterns), "logic")
        self.assertEqual(change_class.classify(["tests/test_bus_text.py"], patterns), "tests")
        self.assertEqual(change_class.classify(["README.md", "docs/LANES.md"], patterns), "docs")


if __name__ == "__main__":
    unittest.main()
