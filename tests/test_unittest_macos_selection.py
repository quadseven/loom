"""The macOS job runs only the tests marked sandbox_caps.macos_only.

A skip gate on a macOS-only capability (sandbox-exec, codesign, the keychain)
must carry the marker, or the macOS job never runs that test and the Linux job
skips it: a silent drop. The guard reads the decorators of every test module.
Body-level skips are not scanned; mark those by hand.
"""

import ast
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
RUNNER = TESTS.parent / ".github" / "unittest_parallel.py"
SPEC = importlib.util.spec_from_file_location("unittest_parallel", RUNNER)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)

GATE_NAMES = {"NESTED_SANDBOX", "SEATBELT", "NO_NESTED_SANDBOX", "NO_SEATBELT"}
GATE_STRINGS = ("macOS", "sandbox-exec", "codesign", "keychain")
SKIPS = {"skip", "skipIf", "skipUnless"}


def _name(node):
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _is_macos_gate(decorator):
    if not isinstance(decorator, ast.Call) or _name(decorator.func) not in SKIPS:
        return False
    for node in ast.walk(decorator):
        if isinstance(node, (ast.Attribute, ast.Name)) and (
                getattr(node, "attr", None) in GATE_NAMES or getattr(node, "id", None) in GATE_NAMES):
            return True
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and any(text in node.value for text in GATE_STRINGS)):
            return True
    return False


def _is_marked(decorator_list):
    return any(_name(d) == "macos_only" for d in decorator_list)


class MacosGateGuard(unittest.TestCase):
    def test_every_macos_gate_carries_the_marker(self):
        missing = []
        for path in sorted(TESTS.glob("test*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                gates = [d for d in node.decorator_list if _is_macos_gate(d)]
                if gates and not _is_marked(node.decorator_list):
                    missing.append("%s:%d %s" % (path.name, node.lineno, node.name))
        self.assertEqual(missing, [], "macOS-only skip gates without @sandbox_caps.macos_only")


class MacosSelection(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tests = Path(self._temp.name, "tests")
        self.tests.mkdir()
        Path(self.tests, "test_plain.py").write_text(
            "import unittest\nclass Plain(unittest.TestCase):\n"
            " def test_linux(self): pass\n def test_also_linux(self): pass\n")
        Path(self.tests, "test_mixed.py").write_text(
            "import unittest\n"
            "def macos_only(test):\n test.loom_macos_only = True\n return test\n"
            "class Mixed(unittest.TestCase):\n"
            " def test_linux(self): pass\n"
            " @macos_only\n def test_mac(self): pass\n"
            "@macos_only\nclass Needs(unittest.TestCase):\n def test_mac_class(self): pass\n")

    def tearDown(self):
        self._temp.cleanup()

    def items(self, macos):
        modules = runner.discovered_modules(self.tests)
        return runner.work_items(modules, self.tests, 60, macos=macos)

    def test_macos_runs_only_the_marked_tests_by_id(self):
        ids = sorted(arg for _, args in self.items(macos=True) for arg in args)
        self.assertEqual(ids, ["test_mixed.Mixed.test_mac", "test_mixed.Needs.test_mac_class"])

    def test_macos_leaves_out_a_module_with_no_marked_test(self):
        headers = [header for header, _ in self.items(macos=True)]
        self.assertFalse(any(header.startswith("test_plain") for header in headers))

    def test_linux_runs_every_module_whole(self):
        items = self.items(macos=False)
        self.assertEqual(sorted(items), [("test_mixed", ["test_mixed"]), ("test_plain", ["test_plain"])])


if __name__ == "__main__":
    sys.exit(unittest.main())
