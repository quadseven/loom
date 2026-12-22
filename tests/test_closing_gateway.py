"""Every close and reopen goes through bus/closing.py (loom#2444).

A state write outside it can close a thread with no reason, which is what
this module exists to fail on. It reads the code rather than running it, so a
new site fails here whether or not a test reaches it.
"""

import ast
import functools
import re
import unittest
from pathlib import Path
from unittest import mock

from bus import shadow

ROOT = Path(__file__).resolve().parent.parent
# Where a state write could live. tests/ is not a place Loom runs.
SCANNED = ("bus", "dashboard", "dispatch", "lanes")
GATEWAY = "bus/closing.py"
# Names the shadow classifier matches on; it sends nothing.
SHADOW = "bus/shadow.py"

# The callers trusted to have put the reason in the thread or Proof due, as
# {file: count of calls passing said=}. Each posts or edits a note just before.
SAID = {
    "bus/brain.py": 1,        # settle_source: its marked note
    "bus/close_audit.py": 1,  # the refusal, kept across a failed reopen
    "bus/factory.py": 1,      # the split note on the ticket
    "bus/invariants.py": 4,   # the notes edited in place, and an earlier fold or clear
    "bus/station.py": 3,      # claimed evidence comment, send-back report, claimed Proof due entry
}

_STATE_CALLS = ("close", "close_pull", "reopen")
_MUTATION = re.compile(r"\b(closeIssue|reopenIssue|closePullRequest|reopenPullRequest)\b")
# A shell close: gh issue/pr close or reopen, or a state field on a gh api or curl.
_GRAPHQL_STATE = re.compile(r"\bstate:\s*(CLOSED|OPEN)\b")
_SHELL_VERB = re.compile(r"\bgh\s+(?:issue|pr)\s+(?:close|reopen)\b")
_SHELL_FIELD = re.compile(r"""(?:\bstate=(?:closed|open)\b|["']?state["']?\s*:\s*["']?(?:closed|open)\b)""")


def _names_state(expr, assigned, seen=None):
    """Whether `expr`, following a name to what its scope assigned, builds a
    body that sets "state". Each name is followed once."""
    seen = set() if seen is None else seen
    for part in ast.walk(expr):
        if isinstance(part, ast.Dict) and any(
                isinstance(k, ast.Constant) and k.value == "state" for k in part.keys):
            return True
        if isinstance(part, ast.Call) and any(k.arg == "state" for k in part.keywords):
            return True
        if isinstance(part, ast.Name) and part.id not in seen:
            seen.add(part.id)
            if any(_names_state(value, assigned, seen) for value in assigned.get(part.id, ())):
                return True
    return False


def _targets(node):
    """The targets of a plain or annotated assignment with a value, else none."""
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target]
    return []


def _scope_assigned(scope):
    """Name bindings in `scope`, without descending into nested functions."""
    assigned = {}
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for target in _targets(node):
            if isinstance(target, ast.Name):
                assigned.setdefault(target.id, []).append(node.value)
        stack.extend(ast.iter_child_nodes(node))
    return assigned


def _writes_state_subscript(node):
    return any(isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
               and t.slice.value == "state" for t in _targets(node)) and _writes_body(node)


def _is_state_mutation(node):
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and "mutation" in node.value
            and bool(_MUTATION.search(node.value) or _GRAPHQL_STATE.search(node.value)))


def _check_node(node, assigned, found):
    if isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr != "guard")):
        if _sends_state(node, assigned):
            found.add(node.lineno)
    if _writes_state_subscript(node) or _is_state_mutation(node):
        found.add(node.lineno)


def _walk_scope(scope, assigned, found):
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _walk_scope(node, {**assigned, **_scope_assigned(node)}, found)
            continue
        _check_node(node, assigned, found)
        stack.extend(ast.iter_child_nodes(node))


def _direct_writes_tree(tree):
    found = set()
    _walk_scope(tree, _scope_assigned(tree), found)
    return sorted(found)


def direct_writes(source):
    """The lines of `source` that write a state with no bus/closing.py between."""
    return _direct_writes_tree(ast.parse(source))


def _sends_state(node, assigned):
    """A client call, or any call handed "PATCH", with a body that sets state."""
    named = isinstance(node.func, ast.Attribute) and node.func.attr in ("rest", "_rest")
    if not named and not any(isinstance(a, ast.Constant) and a.value == "PATCH"
                             for a in node.args):
        return False
    values = list(node.args[2:] if named else node.args) + [k.value for k in node.keywords]
    return any(_names_state(value, assigned) for value in values)


def _writes_body(node):
    return isinstance(node.value, ast.Constant) and node.value.value in ("closed", "open")


def shell_writes(text):
    """The lines of a shell file that close or reopen with no --comment, or
    set a state field directly. gh posts --comment first and stops when that
    post fails, the same order as bus/closing.py."""
    found = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        command = line
        at = index
        while command.rstrip().endswith("\\") and at + 1 < len(lines):
            at += 1
            command = command.rstrip()[:-1] + " " + lines[at]
        if _SHELL_FIELD.search(command) and re.search(r"\b(gh\s+api|curl)\b", command):
            found.append(index + 1)
        # A variable may be empty, so the reason is written out.
        if _SHELL_VERB.search(command) and not re.search(
                r"""--comment\s+["'][^"'$]""", command):
            found.append(index + 1)
    return found


def _said_calls_tree(tree):
    return sum(1 for node in ast.walk(tree)
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr in _STATE_CALLS
               and any(k.arg == "said" for k in node.keywords))


def said_calls(source):
    return _said_calls_tree(ast.parse(source))


def _files():
    for folder in SCANNED:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file():
                yield path, path.relative_to(ROOT).as_posix()


def _python():
    for path, name in _files():
        if path.suffix == ".py":
            yield name, path.read_text()


@functools.lru_cache(maxsize=None)
def _parsed_python():
    return tuple((name, ast.parse(text, filename=name)) for name, text in _python())


def _shell():
    for path, name in _files():
        if path.suffix == ".sh" or (not path.suffix and path.read_bytes()[:2] == b"#!"):
            yield name, path.read_text(errors="replace")


class TheCodeHasNoDirectStateWrite(unittest.TestCase):
    def test_python_writes_state_only_in_the_gateway(self):
        found = {name: lines for name, tree in _parsed_python()
                 if name not in (GATEWAY, SHADOW)
                 for lines in [_direct_writes_tree(tree)] if lines}
        self.assertEqual(found, {}, "close or reopen through bus/closing.py")

    def test_the_gateway_sends_one_state_change(self):
        text = (ROOT / GATEWAY).read_text()
        self.assertEqual(text.count('gh.rest("PATCH"'), 1)

    def test_shell_closes_say_why(self):
        found = {name: lines for name, text in _shell()
                 for lines in [shell_writes(text)] if lines}
        self.assertEqual(found, {}, "a shell close passes a --comment reason")

    def test_the_shell_scan_sees_the_one_shell_close(self):
        closes = [name for name, text in _shell() if _SHELL_VERB.search(text)]
        self.assertEqual(closes, ["lanes/run_lane.sh"])

    def test_only_the_listed_callers_pass_said(self):
        found = {name: count for name, tree in _parsed_python()
                 if name != GATEWAY
                 for count in [_said_calls_tree(tree)] if count}
        self.assertEqual(found, SAID)


class AnAgentsGhClose(unittest.TestCase):
    """The brain rung's model picks its own gh arguments, and bus.shadow
    gh-guard stands in front of its gh, with shadow on or off."""

    def guard(self, *argv):
        with mock.patch.object(shadow, "active", return_value=False), \
                mock.patch("sys.stderr"):
            return shadow.gh_guard(".", list(argv))

    def test_with_no_reason_is_refused(self):
        for argv in (("issue", "close", "5"), ("pr", "close", "5", "--repo", "o/r"),
                     ("issue", "reopen", "5"), ("pr", "reopen", "5"),
                     ("issue", "close", "5", "--comment", " "), ("pr", "close", "5", "-c"),
                     ("issue", "close", "5", "--comment", "<!-- a -->"),
                     ("api", "-X", "PATCH", "repos/o/r/issues/5", "-f", "state=closed")):
            self.assertEqual(self.guard(*argv), 1, argv)

    def test_with_a_reason_goes_on(self):
        for argv in (("issue", "close", "5", "--comment", "Done."),
                     ("pr", "close", "5", "-c", "Superseded."),
                     ("issue", "close", "5", "--comment=Done."),
                     ("issue", "list"), ("pr", "view", "5")):
            self.assertEqual(self.guard(*argv), 0, argv)


class TheScanCatches(unittest.TestCase):
    def test_a_direct_patch(self):
        for body in ('{"state": "closed"}', '{"state": "open"}', '{"state": want}',
                     'dict(state="closed")', '{"state": "closed", "body": text}'):
            source = 'def f(gh, want, text):\n    gh.rest("PATCH", "/x", %s)\n' % body
            self.assertEqual(direct_writes(source), [2], body)

    def test_a_body_by_keyword(self):
        self.assertEqual(direct_writes(
            'def f(gh):\n    gh.rest("PATCH", "/x", body={"state": "closed"})\n'), [2])

    def test_a_helper_handed_the_method(self):
        self.assertEqual(direct_writes(
            'def f(gh):\n    write(gh, 1, "PATCH", "/x", {"state": "closed"})\n'), [2])

    def test_a_graphql_state_update(self):
        source = 'Q = "mutation { updateIssue(input: {id: $i, state: CLOSED}) { x } }"\n'
        self.assertEqual(direct_writes(source), [1])

    def test_a_body_built_first(self):
        source = ('def f(gh):\n    body = {"title": "t"}\n    body["state"] = "closed"\n'
                  '    gh.rest("PATCH", "/x", body)\n')
        self.assertEqual(direct_writes(source), [3])

    def test_a_body_with_an_annotation(self):
        source = ('def f(gh):\n    body: dict = {"state": "closed"}\n'
                  '    gh.rest("PATCH", "/x", body)\n')
        self.assertEqual(direct_writes(source), [3])
        source = ('def f(gh):\n    body: dict = {}\n    body["state"]: str = "closed"\n'
                  '    gh.rest("PATCH", "/x", body)\n')
        self.assertEqual(direct_writes(source), [3])

    def test_a_body_from_module_level(self):
        source = 'CLOSE = {"state": "closed"}\ndef f(gh):\n    gh.rest("PATCH", "/x", CLOSE)\n'
        self.assertEqual(direct_writes(source), [3])

    def test_a_body_from_an_enclosing_function(self):
        source = ('def outer(gh):\n    body = {"state": "closed"}\n'
                  '    def inner():\n        gh.rest("PATCH", "/x", body)\n')
        self.assertEqual(direct_writes(source), [4])

    def test_a_graphql_mutation(self):
        source = 'Q = """mutation($id: ID!) { closeIssue(input: {issueId: $id}) { clientMutationId } }"""\n'
        self.assertEqual(direct_writes(source), [1])

    def test_a_shell_close_with_no_reason(self):
        self.assertEqual(shell_writes('gh issue close 1\n'), [1])
        self.assertEqual(shell_writes('gh pr reopen 1 --repo o/r\n'), [1])
        self.assertEqual(shell_writes('gh issue close 1 --comment ""\n'), [1])
        self.assertEqual(shell_writes('gh api -X PATCH repos/o/r/issues/1 -f state=closed\n'), [1])
        self.assertEqual(shell_writes('gh api -X PATCH repos/o/r/issues/1 \\\n  -f state=closed\n'), [1])
        self.assertEqual(shell_writes('gh issue close 1 --comment "$why"\n'), [1])

    def test_a_shell_close_with_a_reason(self):
        self.assertEqual(shell_writes('gh issue close 1 \\\n  --comment "Cleared." >>log\n'), [])

    def test_not_a_read_or_a_label(self):
        source = ('def f(gh, item):\n    gh.rest("PATCH", "/x", {"body": "state"})\n'
                  '    gh.rest("GET", "/x?state=closed")\n'
                  '    return item.get("state") == "closed"\n')
        self.assertEqual(direct_writes(source), [])


if __name__ == "__main__":
    unittest.main()
