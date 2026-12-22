"""Complexity caps for functions flagged in review.

The review bot caps a function at cyclomatic complexity 15. Keep the
refactored functions under that cap so the warnings stay resolved.
"""
import ast
import functools
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CAP = 15
TARGETS = (
    ("bus/brain.py", "_ready_sensitive"),
    # PR 2399's review finding (loom#2393).
    ("bus/brain.py", "fleet_hold"),
    # PR 2433's review finding (loom#2415).
    ("bus/brain.py", "_status_pass"),
    ("bus/brain.py", "_split_packed_header_line"),
    ("bus/brain.py", "external_hold"),
    # AI-REVIEW 2026-11-25 [gpt-6-luna/subscription] 3f4c05d3 (PR #3574):
    # Keep evidence filtering out of the verify handoff loop.
    ("bus/brain.py", "_verify_resume_lines"),
    ("bus/brain.py", "_verify_resume_criterion"),
    ("bus/station.py", "Station._deliver_unlinked"),
    ("bus/station.py", "Station._claim"),
    # AI-REVIEW 2026-11-12 [gpt-6-luna/subscription] 3026-Elder-complexity (PR #3026):
    # Native Sol verification: separated status parsing must stay below the cap.
    ("bus/station.py", "Station._active_fix_overlap"),
    ("bus/station.py", "Station._fix_overlap_still_blocks"),
    ("bus/station.py", "Station._apply_adapter_verify"),
    # The held pull request wait withdrawal: the review bot measured the
    # first shape at 27 against this cap, so the decomposed functions stay
    # pinned.
    ("bus/station.py", "Station.withdraw_held_pr_waits"),
    ("bus/station.py", "Station._withdraw_held_pr_wait"),
    ("bus/station.py", "Station._apply_held_wait_withdrawal"),
    ("bus/station.py", "Station._held_wait_state"),
    ("bus/invariants.py", "_scheduled_failures"),
    ("bus/invariants.py", "read_scheduled_workflows"),
    # AI-REVIEW 2026-11-18 [gpt-6-luna/subscription] 1-5 (PR #3252):
    # Keep lane classification, wait tracking and rendering under the cap.
    ("bus/lane_state.py", "evaluate"),
    ("bus/station.py", "Station._record_waits"),
    ("dashboard/brain_view.py", "_render_lane_cards"),
    ("dashboard/usage.py", "build"),
    ("dashboard/views.py", "_lane_summary"),
    ("bus/log_capture.py", "update"),
    # AI-REVIEW 2026-11-18 [automated review summary] station complexity (PR #3237):
    # Keep environment parsing below the cap as new settings are added.
    ("bus/station.py", "Settings.from_env"),
    # PR #3523 complexity findings: 9128eb7b, 27729029, cb2b22bf.
    ("bus/invariants.py", "brain_failing"),
    ("bus/station.py", "Station._verify_pool"),
    ("bus/station.py", "Station._invariant_facts"),
    # AI-REVIEW 2026-12-01 [automated review] 4752637336 (PR #3812):
    # Keep the fix-round readiness checks within the complexity cap.
    ("bus/factory.py", "Factory._ready_fix_round"),
    ("bus/factory.py", "Factory._fix_round_head_ready"),
    # PR #3813's static-analyzer finding (loom#3812): the queued hold order.
    ("bus/factory.py", "Factory._queued_hold"),
)


def complexity(function: ast.AST) -> int:
    """McCabe complexity: one, plus one per branch, loop, handler,
    comprehension clause and extra boolean operand."""
    count = 1
    for node in ast.walk(function):
        if isinstance(node, (ast.If, ast.IfExp, ast.For, ast.AsyncFor,
                             ast.While, ast.ExceptHandler, ast.match_case)):
            count += 1
        elif isinstance(node, ast.comprehension):
            count += 1 + len(node.ifs)
        elif isinstance(node, ast.BoolOp):
            count += len(node.values) - 1
    return count


@functools.lru_cache(maxsize=None)
def qualified_names(path: str):
    """Return (qualified name, node) pairs for every function in the file."""
    tree = ast.parse((ROOT / path).read_text(), filename=path)
    found = []

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append(("%s%s" % (prefix, child.name), child))
                visit(child, "%s%s." % (prefix, child.name))
            elif isinstance(child, ast.ClassDef):
                visit(child, "%s%s." % (prefix, child.name))
            else:
                visit(child, prefix)

    visit(tree, "")
    return tuple(found)


class BrainStationComplexityTest(unittest.TestCase):
    def test_deferred_findings_are_under_the_cap(self):
        over = ["%s:%d %s (%d)" % (path, node.lineno, name, complexity(node))
                for path, want in TARGETS
                for name, node in qualified_names(path)
                if name == want and complexity(node) > CAP]
        self.assertEqual(over, [])

    def test_every_target_still_exists(self):
        names = {path: {name for name, _ in qualified_names(path)}
                 for path in {path for path, _ in TARGETS}}
        for path, want in TARGETS:
            self.assertIn(want, names[path], "%s no longer defines %s" % (path, want))


if __name__ == "__main__":
    unittest.main()
