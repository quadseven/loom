#!/usr/bin/env python3
"""Refuse a write onto a pull request another agent has claimed.

Canonical copy: quadseven/claude-stuff scripts/claim-guard/claim_guard.py.
This Loom copy keeps local parser refactors. Preserve them when syncing.

Every agent marks the pull request it works with its own `claim:<name>` label
(docs/agents/working-alongside-loom.md in quadseven/infra). The gh and git wrappers
each agent runs call this guard before a write. It refuses:

- a `git push` to a branch, or a branch ref update or delete through `gh api`, when
  an open pull request from that branch carries a claim that is not the caller's;
- `gh pr edit|merge|close|ready|update-branch`, `gh pr review` with a verdict
  (`--approve`, `--request-changes`), and the REST forms of merge, update-branch,
  edit and review through `gh api`, on such a pull request.

A claim is the caller's when it matches one of the labels IDENTITIES gives the
caller's identity (FLEET_CLAIM_IDENTITY, set by each wrapper). A claim on a pull
request with no activity (its `updated_at`) for STALE_SECONDS is stale, and the
takeover rules let anyone take it over: the guard admits the write and says so.
No pull request, no claim, or only the caller's own claim admits.

One GitHub read per check (`gh api`, so each wrapper's own token answers), cached
for CACHE_SECONDS. A read that fails refuses (fail closed): a write onto a claimed
branch costs another agent its work and can fail a trust gate, while a refused
write is retried at the next cycle, and a GitHub that cannot answer a read would
most likely refuse the write too.

Usage (exit 0 admits, 1 refuses, 2 usage):
  claim_guard.py pre-push REMOTE URL       refs on stdin, as git gives a pre-push hook
  claim_guard.py git ARG...                a git command line (global options, then push)
  claim_guard.py gh ARG...                 a gh command line
  claim_guard.py check --repo O/R (--pr N | --branch B) [--action TEXT]
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import quote

STALE_SECONDS = 24 * 3600
CACHE_SECONDS = 60
RULES = "the takeover rules in quadseven/infra docs/agents/working-alongside-loom.md"

# The one map from an agent identity to the claim labels that are its own. The first
# label is the one the identity puts on the work it claims. Patterns use fnmatch.
IDENTITIES = {
    # Claude Code sessions on the Mac, as agent-anthropic-claude-code[bot].
    "claude": ("claim:claude",),
    # Codex sessions on the Mac, as agent-openai-codex-luna[bot].
    "codex": ("claim:codex",),
    # Claude Code and Codex agents in Rex. A backlog crusher that exports its own
    # identity (crush-<name>) owns only its claim; until each does, Rex owns the
    # crushers' claims as a family.
    "rex": ("claim:rex", "claim:crush-*"),
    # The fleet-pacer PR shepherd (claude-stuff scripts/fleet-pacer). It shares the
    # Claude Code App with every Claude session, so it has a claim of its own.
    "shepherd": ("claim:shepherd",),
    "muse": ("claim:muse",),
    "dot": ("claim:dot",),
    "agy": ("claim:agy",),
}
# crush-<name>: one Rex backlog crusher, claim:crush-<name>.
CRUSHER = re.compile(r"crush-[a-z0-9][a-z0-9-]*")
# loom:<login>: a Loom station's lanes, which claim as claim:<operator login>.
LOOM = re.compile(r"loom:([a-z0-9][a-z0-9-]*)")


class GuardError(Exception):
    """GitHub could not be read, or the command could not be placed."""


def owned_labels(identity: str) -> tuple:
    """The claim labels (patterns) that belong to IDENTITY; () for an unknown one."""
    identity = (identity or "").strip().lower()
    if identity in IDENTITIES:
        return IDENTITIES[identity]
    if CRUSHER.fullmatch(identity):
        return ("claim:" + identity,)
    m = LOOM.fullmatch(identity)
    if m:
        return ("claim:" + m.group(1),)
    return ()


def identity_from_env() -> str:
    return os.environ.get("FLEET_CLAIM_IDENTITY", "").strip().lower()


# -- GitHub ------------------------------------------------------------------

def _cache_dir() -> str:
    d = os.environ.get("CLAIM_GUARD_CACHE") or os.path.join(
        tempfile.gettempdir(), "claim-guard-%d" % os.getuid())
    return d


def _cached(key: str, now: float):
    path = os.path.join(_cache_dir(), hashlib.sha256(key.encode()).hexdigest() + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            entry = json.load(f)
        if entry.get("key") == key and 0 <= now - float(entry["at"]) < CACHE_SECONDS:
            return entry["prs"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _store(key: str, now: float, prs: list) -> None:
    d = _cache_dir()
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"key": key, "at": now, "prs": prs}, f)
        os.replace(tmp, os.path.join(d, hashlib.sha256(key.encode()).hexdigest() + ".json"))
    except OSError:
        pass  # a cache that cannot be written only costs another read


def _gh_get(path: str):
    gh = os.environ.get("CLAIM_GUARD_GH") or "gh"
    try:
        r = subprocess.run([gh, "api", path], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GuardError("gh api %s did not run: %s" % (path, e)) from e
    if r.returncode != 0:
        raise GuardError("gh api %s failed: %s" % (path, (r.stderr or r.stdout).strip()[:300]))
    try:
        return json.loads(r.stdout)
    except ValueError as e:
        raise GuardError("gh api %s returned no JSON" % path) from e


def _slim(pr: dict) -> dict:
    return {
        "number": pr.get("number"),
        "state": pr.get("state"),
        "updated_at": pr.get("updated_at"),
        "labels": [str((label or {}).get("name") or "") for label in pr.get("labels") or []],
    }


def pull_requests(repo: str, *, number=None, branch=None, now=None) -> list:
    """Open pull requests for NUMBER, or from BRANCH of REPO: one read, cached."""
    now = time.time() if now is None else now
    key = "%s|%s|%s" % (repo.lower(), "pr" if number is not None else "branch",
                        number if number is not None else branch)
    hit = _cached(key, now)
    if hit is not None:
        return hit
    if number is not None:
        pr = _gh_get("repos/%s/pulls/%d" % (repo, int(number)))
        if not isinstance(pr, dict) or "number" not in pr:
            raise GuardError("pull request %s#%s read back no pull request" % (repo, number))
        prs = [_slim(pr)] if pr.get("state") == "open" else []
    else:
        owner = repo.split("/")[0]
        got = _gh_get("repos/%s/pulls?state=open&per_page=10&head=%s" % (
            repo, quote("%s:%s" % (owner, branch), safe="")))
        if not isinstance(got, list):
            raise GuardError("the pull requests from %s in %s did not read back as a list" % (branch, repo))
        prs = [_slim(p) for p in got]
    _store(key, now, prs)
    return prs


# -- the rule ----------------------------------------------------------------

def _age(updated_at: str, now: float):
    try:
        then = datetime.strptime(updated_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return now - then.timestamp()


def _span(seconds) -> str:
    if seconds is None:
        return "an unknown time"
    seconds = max(0, seconds)
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    return "%.1fh" % (seconds / 3600)


def decide(repo: str, prs: list, identity: str, action: str, now=None):
    """(admitted, message) for ACTION by IDENTITY on PRS of REPO."""
    now = time.time() if now is None else now
    owned = owned_labels(identity)
    notes = []
    for pr in prs:
        claims = sorted({label for label in pr.get("labels", []) if label.lower().startswith("claim:")})
        foreign = [c for c in claims if not any(fnmatch.fnmatchcase(c.lower(), p) for p in owned)]
        if not foreign:
            continue
        age = _age(pr.get("updated_at"), now)
        where = "%s#%s" % (repo, pr.get("number"))
        if age is not None and age >= STALE_SECONDS:
            notes.append("claim guard: %s carries %s, idle %s, which is stale; taking it over. "
                         "Add %s and read the labels back, per %s." % (
                             where, ", ".join(foreign), _span(age), owned[0] if owned else "your claim:<name>", RULES))
            continue
        mine = ("you are %r, whose claim is %s" % (identity, owned[0])) if owned else (
            "you have no claim identity (FLEET_CLAIM_IDENTITY %r)" % identity)
        return False, ("claim guard: %s refused: %s is claimed by %s (last activity %s ago), and %s. "
                       "Leave it to the holder, ask them to release it, or take it over once it has been "
                       "idle 24h, per %s." % (action, where, ", ".join(foreign), _span(age), mine, RULES))
    return True, "\n".join(notes)


def check(repo: str, identity: str, action: str, *, number=None, branch=None, now=None):
    try:
        prs = pull_requests(repo, number=number, branch=branch, now=now)
    except GuardError as e:
        return False, ("claim guard: %s refused: the claims on %s could not be read (%s). "
                       "The guard fails closed; try again once GitHub answers." % (action, repo, e))
    return decide(repo, prs, identity, action, now=now)


# -- command lines -----------------------------------------------------------

GITHUB_URL = re.compile(
    r"(?:https?://(?:[^@/]+@)?github\.com/|(?:ssh://)?git@github\.com[:/])"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


def repo_of_url(url: str):
    m = GITHUB_URL.fullmatch((url or "").strip())
    return "%s/%s" % (m.group(1), m.group(2)) if m else None


def branch_of_ref(ref: str):
    """The branch a pushed destination ref names, or None for a tag or other ref."""
    ref = (ref or "").strip()
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    if ref.startswith("refs/") or not ref:
        return None
    return ref


def _run_git(globals_: list, *args):
    git = os.environ.get("CLAIM_GUARD_GIT") or "git"
    try:
        r = subprocess.run([git, *globals_, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _verdict(results) -> int:
    for ok, msg in results:
        if msg:
            print(msg, file=sys.stderr)
        if not ok:
            return 1
    return 0


def run_pre_push(remote: str, url: str, lines, identity: str) -> int:
    repo = repo_of_url(url) or repo_of_url(remote)
    if not repo:
        return 0
    results = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        branch = branch_of_ref(parts[2])
        if branch:
            results.append(check(repo, identity, "push to %s" % branch, branch=branch))
    return _verdict(results)


GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                    "--super-prefix", "--attr-source"}
PUSH_VALUE = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}


def _split_git_command(argv: list):
    globals_, i = [], 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in GIT_GLOBAL_VALUE:
            globals_ += argv[i:i + 2]
            i += 2
        else:
            globals_.append(argv[i])
            i += 1
    return globals_, argv[i:]


def _parse_push_options(args: list):
    positional, delete = [], False
    repo_opt = None
    words = iter(args)
    for word in words:
        if word == "--":
            positional.extend(words)
            break
        if word in PUSH_VALUE:
            value = next(words, None)
            if word == "--repo" and value is not None:
                repo_opt = value
            continue
        if word.startswith("--repo="):
            repo_opt = word.split("=", 1)[1]
        elif word in ("--all", "--branches", "--mirror"):
            print("claim guard: git push %s refused: name the branches to push, so each one's "
                  "claim can be checked." % word, file=sys.stderr)
            return None
        elif word == "--delete" or (word.startswith("-") and not word.startswith("--") and "d" in word[1:]):
            delete = True
        elif not word.startswith("-"):
            positional.append(word)
    remote = positional[0] if positional else repo_opt
    return remote, positional[1:], delete


def _push_destination(globals_: list, spec: str, delete: bool) -> str:
    spec = spec.lstrip("+")
    if delete:
        return spec
    if ":" in spec:
        return spec.split(":", 1)[1]
    if spec.startswith("HEAD"):
        return _run_git(globals_, "branch", "--show-current") or ""
    return spec


def _push_targets(globals_: list, remote, refspecs: list, delete: bool):
    if not refspecs:
        push = _run_git(globals_, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")
        if push and "/" in push:
            push_remote, branch = push.split("/", 1)
            return remote or push_remote, [branch]
        current = _run_git(globals_, "branch", "--show-current")
        return remote, [current] if current else []

    branches = []
    for spec in refspecs:
        branch = branch_of_ref(_push_destination(globals_, spec, delete))
        if branch:
            branches.append(branch)
    return remote, branches


def run_git(argv: list, identity: str) -> int:
    globals_, command = _split_git_command(argv)
    if not command or command[0] != "push":
        return 0
    options = _parse_push_options(command[1:])
    if options is None:
        return 1
    remote, branches = _push_targets(globals_, *options)
    remote = remote or "origin"
    url = remote if ("/" in remote or ":" in remote) else _run_git(globals_, "remote", "get-url", "--push", remote)
    repo = repo_of_url(url or "")
    if not repo:
        return 0
    return _verdict([check(repo, identity, "push to %s" % b, branch=b) for b in branches])


GH_VALUE = {"-R", "--repo", "-b", "--body", "-F", "--body-file", "-t", "--title", "-B", "--base",
            "--add-label", "--remove-label", "--add-reviewer", "--remove-reviewer",
            "--add-assignee", "--remove-assignee", "--add-project", "--remove-project",
            "-m", "--milestone", "--match-head-commit", "--subject", "-A", "--author-email",
            "-c", "--comment", "-q", "--jq", "-T", "--template", "-X", "--method", "-f",
            "--raw-field", "--field", "-H", "--header", "--input", "--hostname", "-p", "--preview",
            "--cache"}
PR_WRITES = {"edit", "merge", "close", "ready", "update-branch", "review"}
PULL_URL = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#].*)?")


# Flags that take no value in one subcommand though they take one elsewhere:
# `gh pr merge -m` is --merge, `gh pr review -c` is --comment.
GH_BOOLEAN = {"merge": {"-m"}, "review": {"-c", "--comment"}}


def _split_gh(words: list, sub: str = ""):
    """(positional words, {flag: [values]}) for a gh argument list."""
    value_flags = GH_VALUE - GH_BOOLEAN.get(sub, set())
    positional, flags, j = [], {}, 0
    while j < len(words):
        w = words[j]
        if w == "--":
            positional += words[j + 1:]
            break
        if w.startswith("--") and "=" in w:
            k, v = w.split("=", 1)
            flags.setdefault(k, []).append(v)
        elif w in value_flags:
            flags.setdefault(w, []).append(words[j + 1] if j + 1 < len(words) else "")
            j += 1
        elif w.startswith("-"):
            flags.setdefault(w, []).append("")
        else:
            positional.append(w)
        j += 1
    return positional, flags


def _default_repo():
    env = os.environ.get("GH_REPO", "").strip()
    if env:
        return env.split("github.com/")[-1]
    return repo_of_url(_run_git([], "remote", "get-url", "origin") or "")


def run_gh(argv: list, identity: str) -> int:
    if len(argv) >= 2 and argv[0] == "pr" and argv[1] in PR_WRITES:
        return _gh_pr(argv[1], argv[2:], identity)
    if argv and argv[0] == "api":
        return _gh_api(argv[1:], identity)
    return 0


def _gh_pr(sub: str, words: list, identity: str) -> int:
    positional, flags = _split_gh(words, sub)
    if sub == "review" and not any(f in flags for f in ("-a", "--approve", "-r", "--request-changes")):
        return 0  # a comment review takes no verdict and moves nothing
    repo = (flags.get("-R") or flags.get("--repo") or [None])[-1]
    repo = repo.split("github.com/")[-1].strip("/") if repo else None
    sel = positional[0] if positional else None
    action = "gh pr %s" % sub
    if sel:
        m = PULL_URL.fullmatch(sel)
        if m:
            return _verdict([check(m.group(1), identity, action, number=int(m.group(2)))])
        repo = repo or _default_repo()
        if not repo:
            return 0
        if re.fullmatch(r"#?\d+", sel):
            return _verdict([check(repo, identity, action, number=int(sel.lstrip("#")))])
        return _verdict([check(repo, identity, action, branch=sel.split(":")[-1])])
    repo = repo or _default_repo()
    cur = _run_git([], "branch", "--show-current")
    if not repo or not cur:
        return 0  # gh itself cannot tell which pull request is meant
    return _verdict([check(repo, identity, action, branch=cur)])


API_PULL = re.compile(r"repos/([^/]+/[^/]+)/pulls/(\d+)(/merge|/update-branch|/reviews)?")
API_PULL_METHODS = {None: "PATCH", "/merge": "PUT", "/update-branch": "PUT", "/reviews": "POST"}
API_REF = re.compile(r"repos/([^/]+/[^/]+)/git/refs/heads/(.+)")


def _api_method(flags: dict) -> str:
    method = ((flags.get("-X") or flags.get("--method") or [""])[-1]).upper()
    if method:
        return method
    has_body = any(f in flags for f in ("-f", "-F", "--field", "--raw-field", "--input"))
    return "POST" if has_body else "GET"


def _gh_api(words: list, identity: str) -> int:
    positional, flags = _split_gh(words)
    if not positional:
        return 0
    method = _api_method(flags)
    if method == "GET":
        return 0
    path = positional[0].lstrip("/").split("?")[0]
    if "{owner}" in path or "{repo}" in path:
        repo = _default_repo()
        if not repo:
            return 0
        owner, name = repo.split("/", 1)
        path = path.replace("{owner}", owner).replace("{repo}", name)
    m = API_PULL.fullmatch(path)
    if m:
        if method == API_PULL_METHODS[m.group(3)]:
            return _verdict([check(m.group(1), identity, "gh api %s %s" % (method, path),
                                   number=int(m.group(2)))])
        return 0
    m = API_REF.fullmatch(path)
    if m and method in ("PATCH", "DELETE"):
        return _verdict([check(m.group(1), identity, "gh api %s %s" % (method, path), branch=m.group(2))])
    return 0


def main(argv: list) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    identity = identity_from_env()
    cmd, rest = argv[0], argv[1:]
    if cmd == "pre-push" and len(rest) >= 2:
        return run_pre_push(rest[0], rest[1], sys.stdin.read().splitlines(), identity)
    if cmd == "git":
        return run_git(rest, identity)
    if cmd == "gh":
        return run_gh(rest, identity)
    if cmd == "check":
        p =argparse.ArgumentParser(prog="claim_guard.py check")
        p.add_argument("--repo", required=True)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--pr", type=int)
        g.add_argument("--branch")
        p.add_argument("--action", default="write")
        a = p.parse_args(rest)
        return _verdict([check(a.repo, identity, a.action, number=a.pr, branch=a.branch)])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
