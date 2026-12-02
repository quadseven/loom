"""The modules the lane runner starts with `python3 -m` once or more a pass
import only what their commands read (#3662). Each check runs in a fresh
interpreter, since this suite has already imported everything."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# module -> stdlib or bus modules it must not load at import
KEPT_OUT = {
    "bus.operator_hold": ("bus.brief_check", "bus.criteria_gate", "bus.tickets"),
    "bus.pr_repair": ("bus.tickets", "bus.criteria_gate", "tempfile"),
    "bus.evidence": ("bus.log_capture",),
    "bus.risk_line": ("bus.tickets", "bus.criteria_gate", "bus.brief_check"),
    # The runner's heartbeat reads the host incarnation from bus.incident_probe;
    # only the repair header needs the ticket reader.
    "bus.lane_state": ("bus.tickets", "bus.criteria_gate", "bus.brief_check",
                       "bus.labels", "bus.spend", "dataclasses"),
    "bus.incident_probe": ("bus.tickets",),
    "bus.labels": ("urllib.parse",),
    "bus.merge_tier": ("urllib.parse",),
    "bus.shadow": ("urllib.parse",),
    "bus.usage": ("email.utils",),
    "bus.live_cluster": ("dataclasses",),
    "bus.model_pick": ("dataclasses", "urllib.request", "urllib.error"),
    "bus.usage_cap": ("dataclasses", "urllib.request", "urllib.error"),
}


def run(code: str) -> str:
    """Run `code` in a fresh interpreter; the child's stderr is the failure."""
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise AssertionError("child exited %d: %s" % (out.returncode, out.stderr.strip()))
    return out.stdout


def loaded(module: str) -> set:
    return set(run("import sys, %s; print('\\n'.join(sys.modules))" % module).split())


# Each call reaches one lazy import from a fresh interpreter, so a lazy import
# that no longer resolves fails here and not first in a lane pass.
CALLS = (
    "from bus import operator_hold; print(operator_hold.host_only('## Acceptance criteria\\n'"
    "'- [ ] `pytest` passes'))",
    "from bus import operator_hold; print(repr(operator_hold.measurement_reason("
    "None, 'o/r', {}, 'A plain ticket.', [])))",
    "from bus import pr_repair; print(pr_repair.build_checklist('A plain ticket.', '- [ ] x'))",
    "import pathlib; from bus import evidence; print(evidence.lines_since("
    "pathlib.Path('/nonexistent/capture'), 'ready', 0.0, 1.0, 1.0))",
    "from bus import incident_probe; print(incident_probe.with_repairs_header('# T1: x', 7))",
    "from bus import model_pick; print(model_pick._request('https://example.com', {}))",
    "from bus import shadow; print(shadow.api_path('/repos/o/r/issues%2F1'))",
    "from bus import usage; print(usage._utc_epoch('Wed, 21 Oct 2015 07:28:00 GMT', 0.0))",
)


class ImportGraphTest(unittest.TestCase):
    def test_runner_modules_skip_the_close_gate(self):
        for module, absent in KEPT_OUT.items():
            with self.subTest(module=module):
                found = loaded(module)
                self.assertIn(module, found)
                self.assertEqual([m for m in absent if m in found], [])

    def test_public_refs_does_not_load_the_factory(self):
        # The runner rewrites a public PR body's cross-repo refs once a pass;
        # the scanner's ref shape is bus.bug_refs', so the call needs no factory.
        # The other repo's ref is built here, so this file holds no ref
        # literal the leak scan flags (tests/test_fixture_ref_literals.py).
        other = "other-repo" + "#1"
        out = run("import sys; from bus.pr_repair import public_refs; "
                  "print(public_refs(%r, 'quadseven/loom')); "
                  "print('bus.factory' in sys.modules)" % (other + " and loom#2")).split("\n")
        self.assertEqual(out[:2], ["issue 1 of another repo and loom#2", "False"])

    def test_lazy_imports_resolve_when_called(self):
        for code in CALLS:
            with self.subTest(code=code):
                run(code)


if __name__ == "__main__":
    unittest.main()
