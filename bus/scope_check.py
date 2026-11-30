"""Find out-of-brief additions and scratch files in a lane agent's commits.

A lane run must not push files that have nothing to do with its ticket (a
hook config, a scratch file, a test script left in the workspace). A file
the diff adds is in scope when either holds:

- the brief names it, or names a directory above it (as ``dir/`` or as
  part of a longer path such as ``dir/file.py``), or
- its first path component is a directory the base revision already
  tracks, and that directory is not hidden (its name does not start
  with ``.``), or
- it sits in a subdirectory of a hidden top-level directory that the base
  revision already tracks (``.github/scripts/tests/``), outside
  RUNNABLE_DIRS. A pull request runs its own workflow files, so a new
  workflow or action must be named in the brief.

- it sits at the top level beside tracked top-level files of its
  extension (Python only), and a line the diff adds to a tracked file
  imports it: ``import <stem>`` or ``from <stem> import``. A repo
  that keeps its modules at the top level had every new module refused,
  since no brief can name a file the agent has not chosen yet (loom#1705).

Everything else is stray: a new file at the top level, under a new
top-level directory, or under a hidden one, that the brief never names.
Only added files count; an edit to a tracked file is never stray. A file
an extra revision already holds (the default branch a fix round merged in)
was not added by the agent and is never stray.

``stray_files(tree, base, head, brief_text, also)`` returns the stray
paths. As a script it prints one stray path per line, made printable::

    python3 -m bus.scope_check <tree> <base> <head> <brief> [<rev>...]

With ``--scratch``, it prints only stray files safe to drop: unreferenced
top-level test/debug files, object files and build output (BUILD_OUTPUT_DIRS),
top-level shell here-document temp files (``sh-thd-*``) and ``*.patch`` files,
and .loom metadata other than the validation contract. New .github files are
never dropped.

With ``--drop``, it prints every file the runner drops before a push in one
process (#3662): each sandbox probe (bus/probe_drop.py) as ``probe:<path>``,
then each ``--scratch`` file as ``scratch:<path>``. It then prints the commit
it read as ``head:<sha>`` and the plain check's answer for that commit, one
``stray:<path>`` line per stray file, so a runner that drops nothing reuses
it instead of starting the plain check::

    python3 -m bus.scope_check --drop <tree> <base> <head> <brief> [<rev>...]

It exits 2 on a usage error or when git cannot read a revision, so the
runner never mistakes a failed check for a clean one.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
from typing import List, Optional, Sequence, Set

from . import probe_drop

# Characters that may sit inside a path token in the brief's prose.
_PATH_CHAR = r"[\w./-]"


# Build and tool output an agent's own commands leave in the tree: a stray file
# under one of these is dropped, never refused (ten refusals on 2026-10-21/22
# were a Gradle daemon cache, a build/ output and the like). A folder the base
# tracks is in scope, so it is never stray and never dropped.
BUILD_OUTPUT_DIRS = ("build_test/", "build/", ".gradle/")

# Hidden directories whose new files GitHub runs: never in scope unnamed.
RUNNABLE_DIRS = (".github/workflows/", ".github/actions/")


class GitError(RuntimeError):
    """git could not answer, so the check has no result."""


def _git(tree: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", tree, "-c", "core.quotePath=false", *args],
                          capture_output=True, check=False)
    if proc.returncode != 0:
        raise GitError("git %s: %s" % (" ".join(args), proc.stderr.decode(errors="replace").strip()))
    return proc.stdout.decode(errors="surrogateescape")


def _names(out: str) -> List[str]:
    return [name for name in out.split("\0") if name]


def added_files(tree: str, base: str, head: str) -> List[str]:
    """Paths the diff adds between base and head; a rename counts as an add."""
    return _names(_git(tree, "diff", "-z", "--no-renames", "--diff-filter=A",
                       "--name-only", base, head))


def tracked_files(tree: str, rev: str) -> Set[str]:
    """Every file path rev tracks."""
    return set(_names(_git(tree, "ls-tree", "-r", "-z", "--name-only", rev)))


def top_dirs(tree: str, rev: str) -> Set[str]:
    """The top-level directories rev tracks."""
    return set(_names(_git(tree, "ls-tree", "-d", "-z", "--name-only", rev)))


def named(brief_text: str, path: str) -> bool:
    """True when the brief names the path or a directory above it."""
    exact = r"(?<!%s)%s(?![\w/-]|\.\w)" % (_PATH_CHAR, re.escape(path))
    if re.search(exact, brief_text):
        return True
    parts = path.split("/")[:-1]
    for depth in range(1, len(parts) + 1):
        prefix = "/".join(parts[:depth]) + "/"
        if re.search(r"(?<!%s)%s" % (_PATH_CHAR, re.escape(prefix)), brief_text):
            return True
    return False


def in_known_dir(path: str, dirs: Set[str]) -> bool:
    """True when the path sits under a tracked, non-hidden top-level directory."""
    if "/" not in path:
        return False
    first = path.split("/", 1)[0]
    return first in dirs and not first.startswith(".")


def in_known_hidden_subdir(path: str, tracked: Set[str]) -> bool:
    """True when the path's directory is a subdirectory of a hidden
    top-level directory that `tracked` already has files in, and is not
    one GitHub runs. A test beside a tracked .github script was refused
    (2026-10-19) while scratch files such as .loom/test.txt stay stray."""
    parent = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
    if not parent.startswith(".") or parent.count("/") < 2:
        return False
    if any(parent.startswith(d) for d in RUNNABLE_DIRS):
        return False
    return any(name.startswith(parent) for name in tracked)


def edited_files(tree: str, base: str, head: str) -> List[str]:
    """Tracked paths the diff edits between base and head."""
    return _names(_git(tree, "diff", "-z", "--no-renames", "--diff-filter=M",
                       "--name-only", base, head))


# Extensions a new top-level file may be wired in with. Python only: its
# import line is the proof, while other toolchains load files by naming
# convention alone (build.rs, *_test.go, *.config.js), so those files and all
# config or tool-entry files must be named in the brief.
WIRED_EXTENSIONS = frozenset(("py",))

# Source files that tools load or run on their own: never in scope unnamed.
AUTO_RUN_NAMES = frozenset(("conftest.py", "setup.py", "sitecustomize.py",
                            "usercustomize.py", "noxfile.py", "__init__.py",
                            "__main__.py", "tasks.py", "fabfile.py", "dodo.py",
                            "manage.py"))


def added_lines(tree: str, base: str, head: str, paths: Sequence[str]) -> List[str]:
    """The lines the diff adds to these paths."""
    # No external diff driver or textconv: the agent's tree must not choose
    # a program for this check to run or a filter that rewrites its lines.
    out = _git(tree, "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff",
               "--no-textconv", base, head, "--",
               *(":(literal)" + p for p in paths))
    return [line[1:] for line in out.splitlines()
            if line.startswith("+") and not line.startswith("+++")]


def wired_top_level(path: str, tracked: Set[str], lines: Sequence[str]) -> bool:
    """True when a new top-level Python file sits beside tracked top-level
    Python files and a line the diff adds to an edited tracked file
    imports it. Only those lines count, so two new files
    cannot vouch for each other and an old mention vouches for nothing;
    hidden, auto-run and standard-library names never qualify."""
    name, dot, suffix = path.rpartition(".")
    if ("/" in path or not dot or not name or path.startswith(".")
            or not path.isprintable() or suffix not in WIRED_EXTENSIONS
            or path.casefold() in AUTO_RUN_NAMES):
        return False
    if name.casefold() in getattr(sys, "stdlib_module_names", ()):
        return False
    if not any("/" not in t and t.endswith(dot + suffix) for t in tracked):
        return False
    if not name.isidentifier():
        return False
    imported = re.compile(r"^\s*(from|import)\s+%s(\s|\.|,|$)" % re.escape(name))
    return any(imported.match(line) for line in lines)


def stray_files(tree: str, base: str, head: str, brief_text: str,
                also: Sequence[str] = ()) -> List[str]:
    """Paths the agent's commits added that the brief does not allow."""
    dirs = top_dirs(tree, base)
    tracked = tracked_files(tree, base)
    elsewhere: Set[str] = set()
    for rev in also:
        dirs |= top_dirs(tree, rev)
        elsewhere |= tracked_files(tree, rev)
    stray = []
    lines: Optional[List[str]] = None
    for path in added_files(tree, base, head):
        if (path in elsewhere or named(brief_text, path) or in_known_dir(path, dirs)
                or in_known_hidden_subdir(path, tracked)):
            continue
        if "/" not in path:
            if lines is None:
                edited = edited_files(tree, base, head)
                lines = added_lines(tree, base, head, edited) if edited else []
            if wired_top_level(path, tracked, lines):
                continue
        stray.append(path)
    return stray


def referenced_by_tracked_file(tree: str, head: str, path: str) -> bool:
    """Whether a reference or ambiguous name prevents dropping this file."""
    if not path.isprintable():
        return True  # Control characters make pattern input and runner output ambiguous.
    name = path.rsplit("/", 1)[-1]
    patterns = os.fsencode(path) + b"\n" + os.fsencode(name) + b"\n"
    proc = subprocess.run(["git", "-C", tree, "grep", "-I", "-l", "-z", "-F",
                           "-f", "-", head, "--", "."],
                          input=patterns, capture_output=True, check=False)
    if proc.returncode not in (0, 1):
        raise GitError("git grep failed: %s" % proc.stderr.decode(errors="replace").strip())
    return any(found != (head + ":" + path).encode() for found in proc.stdout.split(b"\0") if found)


def scratch_files(tree: str, base: str, head: str, brief_text: str,
                  also: Sequence[str] = (),
                  stray: Optional[Sequence[str]] = None) -> List[str]:
    """New out-of-path agent files safe to remove before the scope check.
    stray, when given, is stray_files' answer for the same arguments."""
    scratch = []
    if stray is None:
        stray = stray_files(tree, base, head, brief_text, also)
    for path in stray:
        if path.startswith(".github/"):
            continue
        if path.startswith(".loom/") and path != ".loom/validation.conf":
            scratch.append(path)
        elif path.startswith(BUILD_OUTPUT_DIRS) or path.endswith(".o"):
            scratch.append(path)
        elif "/" not in path and (path.startswith("sh-thd-") or path.endswith(".patch")):
            scratch.append(path)
        elif "/" not in path and (fnmatch.fnmatchcase(path, "test_*") or
                                  fnmatch.fnmatchcase(path, "*_debug*") or
                                  fnmatch.fnmatchcase(path, "test.py") or
                                  fnmatch.fnmatchcase(path, "verify*.py") or
                                  fnmatch.fnmatchcase(path, "check_*.py") or
                                  fnmatch.fnmatchcase(path, "scratch*.py") or
                                  fnmatch.fnmatchcase(path, "tmp*.py") or
                                  fnmatch.fnmatchcase(path.lower(), "*summary*.md") or
                                  fnmatch.fnmatchcase(path.lower(), "*summary*.txt") or
                                  fnmatch.fnmatchcase(path.lower(), ".loom-summary*")):
            if not referenced_by_tracked_file(tree, head, path):
                scratch.append(path)
    return scratch


def printable(path: str) -> str:
    """The path with every character outside printable ASCII as '?'."""
    return "".join(c if " " <= c <= "~" else "?" for c in path)


def drop_lines(tree: str, base: str, head: str, brief_text: str,
               also: Sequence[str] = ()) -> List[str]:
    """The runner's drop list: ``probe:<path>`` for each sandbox probe, then
    ``scratch:<path>`` for each scratch file, so one Python start answers
    both questions (#3662). Probe paths stay as git names them, as
    bus.probe_drop prints them; scratch paths are made printable.

    Then ``head:<sha>``, the commit head named, and ``stray:<path>`` for
    each stray file, made printable as the plain check prints it: when the
    runner drops nothing, its scope check of that same commit reads these
    instead of starting another process."""
    sha = _git(tree, "rev-parse", "--verify", head + "^{commit}").strip()
    stray = stray_files(tree, base, sha, brief_text, also)
    probes = ["probe:" + path for path in probe_drop.find_probes(tree, base, sha)]
    scratch = ["scratch:" + printable(path)
               for path in scratch_files(tree, base, sha, brief_text, also, stray)]
    return probes + scratch + ["head:" + sha] + ["stray:" + printable(path) for path in stray]


def main(argv: List[str]) -> int:
    args = argv[1:]
    mode = args[0] if args and args[0] in ("--scratch", "--drop") else ""
    if mode:
        args = args[1:]
    if len(args) < 4:
        print("usage: python3 -m bus.scope_check [--scratch|--drop] <tree> <base> <head> <brief> [<rev>...]",
              file=sys.stderr)
        return 2
    tree, base, head, brief = args[:4]
    try:
        with open(brief, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        if mode == "--drop":
            lines = drop_lines(tree, base, head, text, args[4:])
        else:
            find = scratch_files if mode == "--scratch" else stray_files
            lines = [printable(path) for path in find(tree, base, head, text, args[4:])]
    except (OSError, GitError) as exc:
        print("scope_check: %s" % exc, file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
