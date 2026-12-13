"""The review bot lints every pull request with ruff (S, B, ASYNC) and reports
a finding on any line the PR adds. Loom has no lint job, so this test runs the
same selection over every tracked Python file inside the `unittest` step CI
already runs, and fails here before the bot does.

Files that already had findings when this test landed are listed in
`tests/review_lint_baseline.txt`. A finding in any other file fails the test,
and so does a baseline entry whose file is now clean, so the list only shrinks.
Rules and ruff range come from the bot's lint.py in quadseven/grug.

Ruff is taken from PATH when it is in range, else `uvx`, else pip-installed
into a temp directory. No ruff at all is a failure, never a skip."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "review_lint_baseline.txt"
RUFF_SPEC = "ruff>=0.16,<0.17"
SELECT = "S,B,ASYNC"
IGNORE = "S101,B008,S603,S607"
TEST_IGNORE = frozenset({"S101", "S102", "S105", "S106", "S107", "S311"})
TEST_DIRS = frozenset({"tests", "test", "testing"})


def is_test_file(path: str) -> bool:
    parts = path.split("/")
    if any(p in TEST_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py")


def in_range(version_text: str) -> bool:
    m = re.search(r"(\d+)\.(\d+)\.", version_text)
    return bool(m) and (int(m.group(1)), int(m.group(2))) == (0, 16)


def tracked_python() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "*.py"], cwd=REPO, check=True,
                         capture_output=True, text=True).stdout
    return sorted(p for p in out.split("\0") if p and (REPO / p).is_file())


def ruff_command(scratch: Path) -> list[str]:
    exe = shutil.which("ruff")
    if exe and in_range(subprocess.run([exe, "--version"], capture_output=True, text=True).stdout):
        return [exe]
    if shutil.which("uvx"):
        return ["uvx", "--from", RUFF_SPEC, "ruff"]
    target = scratch / "site"
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", str(target), RUFF_SPEC],
                   check=True)
    return [str(next((target / "bin").glob("ruff")))]


def files_with_findings(files: list[str]) -> dict[str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ruff_command(Path(tmp)) + [
            "check", "--isolated", "--no-cache", "--output-format", "json",
            "--select", SELECT, "--ignore", IGNORE, *files,
        ]
        run = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True)
    if run.returncode not in (0, 1):
        raise AssertionError(f"ruff failed to run (exit {run.returncode}): {run.stderr[-800:]}")
    found: dict[str, list[str]] = {}
    for r in json.loads(run.stdout or "[]"):
        path = Path(r["filename"]).resolve().relative_to(REPO.resolve()).as_posix()
        if r["code"] in TEST_IGNORE and is_test_file(path):
            continue
        found.setdefault(path, []).append(f"{r['location']['row']}: {r['code']} {r['message']}")
    return found


def read_baseline() -> set[str]:
    return {ln.strip() for ln in BASELINE.read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")}


class ReviewLint(unittest.TestCase):
    def test_no_finding_outside_the_baseline_and_no_stale_baseline_entry(self):
        found = files_with_findings(tracked_python())
        baseline = read_baseline()
        new = {p: f for p, f in found.items() if p not in baseline}
        self.assertFalse(new, "review-bot lint findings (fix them; the baseline only shrinks):\n"
                         + "\n".join(f"{p}:{x}" for p, fs in sorted(new.items()) for x in fs[:5]))
        stale = sorted(baseline - set(found))
        self.assertFalse(stale, "baseline files now clean, delete them from "
                         "tests/review_lint_baseline.txt:\n" + "\n".join(stale))

    def test_test_file_rule(self):
        self.assertTrue(is_test_file("tests/helper.py"))
        self.assertTrue(is_test_file("lanes/test_x.py"))
        self.assertFalse(is_test_file("bus/brain.py"))


if __name__ == "__main__":
    unittest.main()
