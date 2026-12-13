import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bus import vacuous


class VacuousTests(unittest.TestCase):
    def test_the_same_fixture_finding_on_two_ladder_rungs_is_held(self):
        finding = "changes a fixture used by test test_expected"

        self.assertEqual(vacuous.repeated_fixture_findings(
            [finding], [(1, finding)], 2), [finding])

    def test_a_different_fixture_finding_on_the_next_rung_does_not_hold(self):
        earlier = [(1, "changes a fixture used by test test_previous")]
        current = ["changes a fixture used by test test_current"]

        # An empty hold result leaves the factory's normal climb path open.
        self.assertEqual(vacuous.repeated_fixture_findings(current, earlier, 2), [])

    def test_names_a_builtin_mapping_with_missing_key_overrides(self):
        source = "class _MonitorMap(dict):\n def __getitem__(self, key): return 1\n"
        self.assertEqual(vacuous.container_lookup_overrides(source), [
            "_MonitorMap.__getitem__"])

    def test_does_not_flag_a_lookup_that_delegates_to_the_builtin(self):
        source = "class LookupMap(dict):\n def __getitem__(self, key): return super().__getitem__(key)\n"
        self.assertEqual(vacuous.container_lookup_overrides(source), [])

    def test_ignores_an_existing_override_when_the_diff_changes_another_line(self):
        source = ("class LookupMap(dict):\n def __getitem__(self, key): return 1\n"
                  "\ndef unrelated():\n return 2\n")
        patch = "@@ -5 +5 @@\n- return 2\n+ return 3\n"
        self.assertEqual(vacuous.container_lookup_overrides(source, patch), [])

    def test_fixture_edit_flags_only_tests_that_reference_the_fixture(self):
        tests = "EXPECTED = {'x': 1}\ndef test_uses_expected():\n assert EXPECTED\ndef test_other():\n assert True\n"
        patch = "@@\n-EXPECTED = {'x': 0}\n+EXPECTED = {'x': 1}\n"
        self.assertEqual(vacuous.fixture_users(tests, patch), ["test_uses_expected"])

    def test_ticket_request_for_fixture_changes_exempts_fixture_finding(self):
        tests = "EXPECTED = {'x': 1}\ndef test_expected():\n assert EXPECTED\n"
        finding = vacuous.diff_findings(
            {"app.py": "VALUE = 1"}, {"tests/test_app.py": tests},
            {"tests/test_app.py": "-EXPECTED = 0\n+EXPECTED = 1"},
            "Please update expected values.")
        self.assertEqual(finding, [])

    def test_test_paths_reject_absolute_and_parent_components(self):
        for path in ("/outside/test_x.py", "tests/../outside.py"):
            with self.assertRaises(ValueError):
                vacuous.safe_test_path(path)

    def test_new_test_file_is_overlaid_and_tested_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "app.py"), "w") as stream:
                stream.write("VALUE = 1\n")
            source = "import app\nimport unittest\nclass TestThing(unittest.TestCase):\n def test_new(self): self.assertEqual(app.VALUE, 1)\n"
            result = vacuous.base_test_results(root, {"tests/test_new.py": source}, timeout=5)
            self.assertEqual(result.passed_on_base, ["tests.test_new.TestThing.test_new"])

    def test_one_failing_test_does_not_hide_a_different_passing_test(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "app.py"), "w") as stream:
                stream.write("VALUE = 1\n")
            source = ("import app, unittest\nclass TestThing(unittest.TestCase):\n"
                      " def test_fails(self): self.assertEqual(app.VALUE, 2)\n"
                      " def test_passes(self): self.assertEqual(app.VALUE, 1)\n")
            result = vacuous.base_test_results(root, {"tests/test_case.py": source}, timeout=5)
            self.assertEqual(result.passed_on_base, ["tests.test_case.TestThing.test_passes"])

    def test_a_module_level_test_function_that_passes_on_base_is_named(self):
        # Elder on PR 2362: a pytest-style top-level test was never run, so a
        # vacuous one left the lane READY.
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "app.py"), "w") as stream:
                stream.write("VALUE = 1\n")
            source = ("import app\n"
                      "def test_passes():\n assert app.VALUE == 1\n"
                      "def test_fails():\n assert app.VALUE == 2\n"
                      "async def test_async_passes():\n assert app.VALUE == 1\n")
            result = vacuous.base_test_results(root, {"tests/test_top.py": source}, timeout=20)
            self.assertEqual(result.passed_on_base, ["tests.test_top.test_async_passes",
                                                     "tests.test_top.test_passes"])
            self.assertEqual(result.failed_on_base, ["tests.test_top.test_fails"])

    def test_a_module_level_test_with_fixtures_is_never_a_silent_pass(self):
        with tempfile.TemporaryDirectory() as root:
            source = "def test_needs(no_such_fixture):\n assert True\n"
            result = vacuous.base_test_results(root, {"tests/test_fix.py": source}, timeout=20)
            self.assertEqual(result.passed_on_base, [])
            # Without pytest the gate cannot run it and fails closed; with
            # pytest the missing fixture is an error, which is not a pass.
            self.assertEqual(result.not_run + result.failed_on_base, ["tests.test_fix.test_needs"])

    def test_the_cli_fails_on_a_test_it_could_not_run(self):
        results = vacuous.BaseTestResults([], [], [], ["tests.test_fix.test_needs"])
        with mock.patch.object(vacuous, "git_base_test_results", return_value=results), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(vacuous.main(["tree", "base", "head"]), 1)
        self.assertIn("base-unrunnable: tests.test_fix.test_needs", out.getvalue())

    def test_git_base_check_copies_new_test_file_and_reports_each_test(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root)

            def git(*args):
                subprocess.run(["git", "-C", root, *args], check=True,
                               capture_output=True)

            git("init", "-q")
            (repo / "app.py").write_text("VALUE = 1\n")
            (repo / "tests").mkdir()
            (repo / "tests" / "__init__.py").write_text("")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
            base = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip()
            (repo / "app.py").write_text("VALUE = 2\n")
            source = ("import app, unittest\nclass TestNew(unittest.TestCase):\n"
                      " def test_fails_on_base(self): self.assertEqual(app.VALUE, 2)\n"
                      " def test_passes_on_base(self): self.assertEqual(app.VALUE, 1)\n")
            (repo / "tests" / "test_new.py").write_text(source)
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "head")
            head = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip()
            result = vacuous.git_base_test_results(root, base, head, timeout=5)
            self.assertEqual(result.passed_on_base, ["tests.test_new.TestNew.test_passes_on_base"])
            self.assertEqual(result.failed_on_base, ["tests.test_new.TestNew.test_fails_on_base"])


class ChangedIdentifiersTests(unittest.TestCase):
    def test_patch_only_fallback_when_changed_lines_empty_or_contains_zero(self):
        self.assertEqual(vacuous._changed_identifiers("KEEP = 1\n", ""), set())
        self.assertEqual(vacuous._changed_identifiers("KEEP = 1\n", "-OLD = 1\n"), {"OLD"})

        headerless_patch = (
            "--- a/tests/test_mod.py\n"
            "+++ b/tests/test_mod.py\n"
            "-OLD_VAL = 1\n"
            "+NEW_VAL: int = 2\n"
            "+def helper():\n"
            "+async def async_helper():\n"
            "+def test_ignored():\n"
            "+test_var = 3\n"
        )
        self.assertEqual(
            vacuous._changed_identifiers("", headerless_patch),
            {"OLD_VAL", "NEW_VAL", "helper", "async_helper"},
        )

    def test_module_level_defs_and_assignments(self):
        source = (
            "PLAIN = 1\n"
            "TYPED: int = 2\n"
            "COUNT = 0\n"
            "COUNT += 1\n"
            "def helper():\n"
            "    return 1\n"
            "async def async_helper():\n"
            "    return 2\n"
            "UNCHANGED = 9\n"
        )
        patch = (
            "@@ -1,8 +1,8 @@\n"
            "+PLAIN = 1\n"
            "+TYPED: int = 2\n"
            " COUNT = 0\n"
            "+COUNT += 1\n"
            " def helper():\n"
            "+    return 1\n"
            " async def async_helper():\n"
            "+    return 2\n"
        )
        self.assertEqual(
            vacuous._changed_identifiers(source, patch),
            {"PLAIN", "TYPED", "COUNT", "helper", "async_helper"},
        )

    def test_non_test_class_and_changed_members(self):
        source = (
            "class Fixtures:\n"
            "    SHARED = 1\n"
            "    UNCHANGED = 2\n"
            "    def build(self):\n"
            "        return self.SHARED\n"
        )
        patch = (
            "@@ -2,4 +2,4 @@\n"
            "+    SHARED = 1\n"
            "     UNCHANGED = 2\n"
            "     def build(self):\n"
            "+        return self.SHARED\n"
        )
        self.assertEqual(
            vacuous._changed_identifiers(source, patch),
            {"Fixtures", "SHARED", "build"},
        )

    def test_skips_test_classes_and_test_functions(self):
        source = (
            "def test_top():\n"
            "    return 1\n"
            "async def test_async_top():\n"
            "    return 2\n"
            "class TestSync:\n"
            "    DATA = 1\n"
            "    def helper(self):\n"
            "        return 1\n"
            "    def test_case(self):\n"
            "        return self.DATA\n"
            "class TestAsync:\n"
            "    DATA = 2\n"
            "    async def test_async_case(self):\n"
            "        return self.DATA\n"
        )
        patch = (
            "@@ -1,14 +1,14 @@\n"
            "+def test_top():\n"
            "     return 1\n"
            "+async def test_async_top():\n"
            "     return 2\n"
            " class TestSync:\n"
            "+    DATA = 1\n"
            "+    def helper(self):\n"
            "         return 1\n"
            "+    def test_case(self):\n"
            "         return self.DATA\n"
            " class TestAsync:\n"
            "+    DATA = 2\n"
            "+    async def test_async_case(self):\n"
            "         return self.DATA\n"
        )
        self.assertEqual(vacuous._changed_identifiers(source, patch), set())

    def test_tuple_and_list_unpacking_targets(self):
        source = (
            "A, (B, [C, D]) = 1, (2, [3, 4])\n"
            "[E, F] = [5, 6]\n"
            "G = H = 7\n"
            "obj.attr = 8\n"
        )
        patch = (
            "@@ -1,4 +1,4 @@\n"
            "+A, (B, [C, D]) = 1, (2, [3, 4])\n"
            "+[E, F] = [5, 6]\n"
            "+G = H = 7\n"
            "+obj.attr = 8\n"
        )
        self.assertEqual(
            vacuous._changed_identifiers(source, patch),
            {"A", "B", "C", "D", "E", "F", "G", "H"},
        )


