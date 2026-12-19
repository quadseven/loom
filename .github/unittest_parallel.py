#!/usr/bin/env python3
"""Run discovered unittest modules concurrently and combine their output."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def discovered_modules(test_dir: Path) -> list[str]:
    names = set()
    for path in test_dir.rglob("test*.py"):
        relative = path.relative_to(test_dir)
        parents = relative.parents[:-1]
        if any(not (test_dir / parent / "__init__.py").is_file() for parent in parents):
            continue
        module_parts = relative.with_suffix("").parts
        names.add(".".join(module_parts))
    return sorted(names)


# Imports every module once in a child process and prints its test ids, so a
# module's import-time side effects never touch the runner. A module whose ids
# cannot be listed maps to None and runs whole, so its import error still fails
# the step as that module's own failure.
LIST_IDS = """
import json, sys, unittest
def ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from ids(test)
        else:
            # A test or its class marked sandbox_caps.macos_only (loom_macos_only).
            method = getattr(test, test._testMethodName, None)
            marked = any(getattr(obj, "loom_macos_only", False) for obj in (type(test), method))
            yield test.id(), marked
found = {}
for module in sys.argv[1:]:
    try:
        names = list(ids(unittest.defaultTestLoader.loadTestsFromName(module)))
    except Exception:
        names = None
    if names is not None and any(name.startswith("unittest.") for name, _ in names):
        names = None
    found[module] = names
print(json.dumps(found))
"""


MAX_WORKERS = 4


def worker_count(item_count: int, cpu_count: int | None,
                 worker_cap: int | None = None) -> int:
    """Bound concurrent test processes to keep validation resource use steady."""
    workers = min(item_count, cpu_count or 1, MAX_WORKERS)
    return min(workers, worker_cap) if worker_cap is not None else workers


def is_git_shim(path: Path) -> bool:
    """Whether a git executable is a wrapper script, by its header text.

    The fleet session shim says so in its header. Any other git whose file
    starts with a shebang is a script too, and a real git is a compiled
    binary: an agent harness can put a scripted git wrapper early on PATH,
    and a test child that resolves it has every commit rewritten (identity
    trailers) and some subcommands reshaped. Wrappers leave the child PATH
    whenever a compiled git remains."""
    try:
        with path.open("r", errors="replace") as handle:
            head = "".join(handle.readline() for _ in range(5))
    except OSError:
        return False
    return "git shim" in head or head.startswith("#!")


def child_env(test_dir: Path) -> dict[str, str]:
    """Environment for test children: isolated Git config, no git wrapper.

    Every test child runs Git only against throwaway repositories, so the
    session shim's pre-push privacy scan guards nothing there and only fails
    in a sandbox that cannot reach its deny list, and a scripted wrapper
    would rewrite the commits they assert on. Directories whose git is a
    wrapper leave PATH and FLEET_* variables are dropped. With no other git
    on PATH, PATH stays as it was."""
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith("FLEET_"):
            env.pop(key)
    entries = env.get("PATH", "").split(os.pathsep)
    kept = [entry for entry in entries
            if not (entry and is_git_shim(Path(entry) / "git"))]
    has_real_git = any(entry and (Path(entry) / "git").is_file()
                       and os.access(Path(entry) / "git", os.X_OK) for entry in kept)
    if kept != entries and has_real_git:
        env["PATH"] = os.pathsep.join(kept)
    python_path = str(test_dir)
    if env.get("PYTHONPATH"):
        python_path += os.pathsep + env["PYTHONPATH"]
    env["PYTHONPATH"] = python_path
    for key in tuple(env):
        if key.startswith("GIT_CONFIG_"):
            env.pop(key)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
    return env


def real_git(env: dict[str, str]) -> str | None:
    """The first non-shim git executable on the child PATH, or None."""
    for entry in env.get("PATH", "").split(os.pathsep):
        candidate = Path(entry) / "git" if entry else None
        if (candidate and candidate.is_file() and os.access(candidate, os.X_OK)
                and not is_git_shim(candidate)):
            return str(candidate)
    return None


def select_modules(modules: list[str], selectors: list[str],
                   test_dir: Path) -> tuple[list[str], list[str]] | str:
    """Resolve --only selectors to (whole modules, single test ids), or an error.

    A selector is a module name (test_x or tests.test_x), a path to a test
    file, or a dotted test id inside a module (test_x.Class.test_name)."""
    whole: list[str] = []
    ids: list[str] = []
    for selector in selectors:
        text = selector
        path = Path(selector)
        if text.endswith(".py"):
            try:
                path = (path if path.is_absolute() else Path.cwd() / path).resolve()
                text = ".".join(path.relative_to(test_dir).with_suffix("").parts)
            except ValueError:
                return "--only %s is not a file under %s" % (selector, test_dir)
        elif text.startswith(test_dir.name + "."):
            text = text[len(test_dir.name) + 1:]
        owner = next((m for m in sorted(modules, key=len, reverse=True)
                      if text == m or text.startswith(m + ".")), None)
        if owner is None:
            return "--only %s matches no test module under %s" % (selector, test_dir)
        if text == owner:
            if owner not in whole:
                whole.append(owner)
        else:
            ids.append(text)
    return whole, ids


def local_push_check(test_dir: Path) -> str | None:
    """Check that the test environment can push to a local bare repository."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="loom-local-push-") as directory:
        root = Path(directory)
        remote = root / "remote.git"
        work = root / "work"
        env = child_env(test_dir)
        init = subprocess.run(["git", "init", "--bare", "-q", str(remote)],
                              cwd=root, env=env, capture_output=True, text=True)
        if init.returncode:
            return "local Git push preflight could not initialize its bare origin: " + init.stderr.strip()
        clone = subprocess.run(["git", "clone", "-q", str(remote), str(work)],
                               cwd=root, env=env, capture_output=True, text=True)
        if clone.returncode:
            return "local Git push preflight could not clone its bare origin: " + clone.stderr.strip()
        (work / "probe").write_text("probe\n")
        commands = (["git", "-c", "user.name=loom", "-c", "user.email=loom@example.invalid",
                     "add", "probe"],
                    ["git", "-c", "user.name=loom", "-c", "user.email=loom@example.invalid",
                     "commit", "-qm", "probe"],
                    ["git", "push", "-q", "origin", "HEAD:refs/heads/main"])
        for command in commands:
            result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True)
            if result.returncode:
                return "local Git push preflight failed: " + (result.stderr.strip() or result.stdout.strip())
    return None


def work_items(modules: list[str], test_dir: Path, shard_size: int,
               macos: bool = False) -> list[tuple[str, list[str]]]:
    """Split each module with more than shard_size tests into round-robin shards.

    One module bounded the step's wall time: test_run_lane holds over 200
    tests, each building its own temporary repo in setUp, so its tests can run
    in separate processes. Every other module runs whole by name, as before.
    With macos, only the tests marked sandbox_caps.macos_only are selected, by
    id, and a module with none is left out. Each item is (header, unittest arguments)."""
    listed = subprocess.run([sys.executable, "-B", "-c", LIST_IDS, *modules],
                            cwd=test_dir.parent, env=child_env(test_dir),
                            text=True, capture_output=True)
    try:
        found = json.loads(listed.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        found = {}
    items = []
    for module in modules:
        listed = found.get(module)
        if not listed:
            items.append((module, [module]))
            continue
        if macos:
            ids = [name for name, marked in listed if marked]
            if not ids:
                continue
            if len(ids) <= shard_size:
                items.append((module, ids))
                continue
        else:
            ids = [name for name, _ in listed]
            if len(ids) <= shard_size:
                items.append((module, [module]))
                continue
        count = math.ceil(len(ids) / shard_size)
        for index in range(count):
            items.append(("%s [%d/%d]" % (module, index + 1, count), ids[index::count]))
    return items


def run_module(args: list[str], test_dir: Path) -> subprocess.CompletedProcess[str]:
    # --durations prints each module's slowest tests, so a stall like the
    # reverse-DNS lookup in issue 1188 shows up by name in the CI log.
    return subprocess.run([sys.executable, "-B", "-m", "unittest", *args, "-v", "--durations", "5"],
                          cwd=test_dir.parent, env=child_env(test_dir),
                          text=True, capture_output=True)


def timed_run_module(args: list[str], test_dir: Path) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run one item and return its result with its wall-clock seconds."""
    started = time.monotonic()
    result = run_module(args, test_dir)
    return result, time.monotonic() - started


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tests-dir", type=Path, default=Path("tests"))
    parser.add_argument("--shard-size", type=int, default=60)
    # The lane check (.loom/validation.conf) runs inside a sandbox where the
    # tests needing sandbox-exec, ps or a localhost port skip by design; CI
    # leaves this off and refuses every skip.
    parser.add_argument("--allow-skips", action="store_true")
    # One module, file or test id (repeatable), run through the same isolated
    # environment as the full suite.
    parser.add_argument("--only", action="append", default=[], metavar="MODULE_OR_TEST")
    # On macOS the runner runs only the tests marked sandbox_caps.macos_only, since the
    # Linux job runs the rest (skips allowed there). This flag runs every test on macOS.
    parser.add_argument("--all-modules", action="store_true")
    args = parser.parse_args()
    test_dir = args.tests_dir.resolve()
    # Fail closed before any discovery or fixture: tests build real repositories
    # and must never meet the fleet git shim, whose pre-push scan reaches the
    # publication deny list and AWS.
    if real_git(child_env(test_dir)) is None:
        print("no real git on PATH (only scripted git wrappers, or none); "
              "install a compiled git or add its directory to PATH before running tests",
              file=sys.stderr)
        return 2
    push_error = local_push_check(test_dir)
    if push_error:
        print(push_error, file=sys.stderr)
        return 1
    modules = discovered_modules(test_dir)
    if not modules:
        print("Ran 0 tests")
        return 0

    extra_items: list[tuple[str, list[str]]] = []
    if args.only:
        selected = select_modules(modules, args.only, test_dir)
        if isinstance(selected, str):
            print(selected, file=sys.stderr)
            return 2
        modules, test_ids = selected
        extra_items = [(test_id, [test_id]) for test_id in test_ids]
    macos = sys.platform == "darwin" and not args.all_modules and not args.only
    items = (work_items(modules, test_dir, max(1, args.shard_size), macos=macos)
             if modules else []) + extra_items
    if macos:
        print("macOS selection: %d items run the tests marked sandbox_caps.macos_only; "
              "the rest run on Linux (--all-modules runs every test here)" % len(items))
    failed = False
    total = 0
    worker_cap = os.environ.get("LOOM_CHECK_WORKERS")
    if worker_cap is not None:
        try:
            worker_cap = int(worker_cap)
        except ValueError:
            print("LOOM_CHECK_WORKERS must be a positive integer", file=sys.stderr)
            return 2
        if worker_cap < 1:
            print("LOOM_CHECK_WORKERS must be a positive integer", file=sys.stderr)
            return 2
    max_workers = worker_count(len(items), os.cpu_count(), worker_cap)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        # Discovery order, not most-tests first: test count does not predict
        # time. Most-tests first queued test_dashboard (43 tests, 610s on the
        # macOS runner) behind the 53-test shards and made the step 140s
        # slower (run 39471928241).
        results = list(pool.map(lambda item: (item[0], timed_run_module(item[1], test_dir)), items))

    walls: list[tuple[float, str]] = []
    for header, (result, seconds) in results:
        walls.append((seconds, header))
        output = result.stdout + result.stderr
        print("===== %s =====" % header)
        print(output, end="" if output.endswith("\n") else "\n")
        summaries = re.findall(r"^Ran (\d+) tests? in ", output, re.MULTILINE)
        if summaries:
            total += int(summaries[-1])
        if result.returncode:
            failed = True
        for line in output.splitlines():
            if ("... skipped " in line and "LOOM_TEST_OPENCODE2" not in line
                    and not args.allow_skips):
                print("::error::a test skipped; the sandbox tests must run in CI")
                failed = True
    # Wall-clock per item, slowest first, so a CI log names the modules that set the step's time.
    print("Per-module wall time, slowest first:")
    for seconds, header in sorted(walls, reverse=True):
        print("  %8.1fs  %s" % (seconds, header))
    print("Parallel unittest total: Ran %d tests across %d modules in %d processes"
          % (total, len(modules) + len(extra_items), len(items)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
