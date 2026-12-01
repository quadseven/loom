#!/usr/bin/env python3
"""Refuse a write onto a pull request another agent has claimed.

Canonical copy: quadseven/claude-stuff scripts/claim-guard/claim_guard.py. The Rex
image (quadseven/infra production/docker/rex-server) and the Loom lanes
(quadseven/loom lanes/github-bin) carry byte-identical copies; change this one and
copy it there.

Every agent marks the pull request it works with its own `claim:<name>` label
(docs/agents/working-alongside-loom.md in quadseven/infra). The gh and git wrappers
each agent runs call this guard before a write. It refuses:

- a `git push` to a branch when an open pull request from that branch carries a
  claim that is not the caller's;
- `gh pr edit|merge|close|ready|update-branch` and `gh pr review` with a verdict
  (`--approve`, `--request-changes`) on such a pull request, and any of them whose
  selector resolves to no open pull request (a fork head `owner:branch` is looked up
  under its own owner);
- `gh issue edit|close|reopen` on a number that is such a pull request;
- a `gh api` write onto one: REST writes on `pulls/N` or `issues/N` (edit, merge,
  update-branch, reviews, reviewers, labels, assignees, lock), branch refs, `git/refs`,
  `merges` and `contents` on a branch, and GraphQL `createCommitOnBranch`. Any other
  GraphQL mutation outside a short list of comment and thread mutations, and any
  repository write the guard does not know, is refused. Flags are read as gh reads
  them (`-XPATCH`, `-fkey=v`), and a call with body fields and no method is a POST.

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
  claim_guard.py gh ARG...                 a gh command line (a `--input -` body refuses)
  claim_guard.py exec-gh REAL ARG...       check, then exec REAL gh; reads a `--input -` body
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


def pull_requests(repo: str, *, number=None, branch=None, head_owner=None, now=None) -> list:
    """Open pull requests for NUMBER, or from HEAD_OWNER:BRANCH into REPO: one read, cached.

    A number is read as an issue (`issues/N` carries a pull request's labels and
    activity too), so an issue that is not a pull request reads back as no pull
    request. HEAD_OWNER defaults to REPO's owner; a fork's branch names its own.
    """
    now = time.time() if now is None else now
    owner = (head_owner or repo.split("/")[0]).lower()
    key = "%s|%s|%s" % (repo.lower(), "pr" if number is not None else "branch",
                        number if number is not None else "%s:%s" % (owner, branch))
    hit = _cached(key, now)
    if hit is not None:
        return hit
    if number is not None:
        item = _gh_get("repos/%s/issues/%d" % (repo, int(number)))
        if not isinstance(item, dict) or "number" not in item:
            raise GuardError("%s#%s read back no issue or pull request" % (repo, number))
        prs = [_slim(item)] if "pull_request" in item and item.get("state") == "open" else []
    else:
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


def check(repo: str, identity: str, action: str, *, number=None, branch=None, head_owner=None,
          require_pr=False, now=None):
    """(admitted, message). REQUIRE_PR refuses when the branch has no open pull request:
    a gh pr write by branch acts on a pull request the guard must be able to see."""
    try:
        prs = pull_requests(repo, number=number, branch=branch, head_owner=head_owner, now=now)
    except GuardError as e:
        return False, ("claim guard: %s refused: the claims on %s could not be read (%s). "
                       "The guard fails closed; try again once GitHub answers." % (action, repo, e))
    if require_pr and branch is not None and not prs:
        return False, ("claim guard: %s refused: no open pull request from %s:%s into %s, so its "
                       "claim cannot be checked. Name the pull request by number." % (
                           action, head_owner or repo.split("/")[0], branch, repo))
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


PUSH_ALL = ("--all", "--branches", "--mirror")


def _split_git_globals(argv: list):
    """(global options, the rest) of a git command line."""
    globals_, i = [], 0
    while i < len(argv) and argv[i].startswith("-"):
        step = 2 if argv[i] in GIT_GLOBAL_VALUE else 1
        globals_ += argv[i:i + step]
        i += step
    return globals_, argv[i:]


def _is_delete(word: str) -> bool:
    if word in ("-d", "--delete"):
        return True
    return word.startswith("-") and not word.startswith("--") and "d" in word[1:]


def _parse_push(words: list) -> dict:
    """The remote, refspecs and flags of `git push WORDS`."""
    out = {"positional": [], "delete": False, "repo": None, "all": None}
    j = 0
    while j < len(words):
        w = words[j]
        if w == "--":
            out["positional"] += words[j + 1:]
            break
        if w in PUSH_VALUE:
            if w == "--repo" and j + 1 < len(words):
                out["repo"] = words[j + 1]
            j += 2
            continue
        if w.startswith("--repo="):
            out["repo"] = w.split("=", 1)[1]
        elif w in PUSH_ALL:
            out["all"] = w
        elif _is_delete(w):
            out["delete"] = True
        elif not w.startswith("-"):
            out["positional"].append(w)
        j += 1
    return out


def _refspec_branch(globals_: list, spec: str, delete: bool):
    """The branch one refspec writes or deletes, or None for a tag or other ref."""
    spec = spec.lstrip("+")
    if delete:
        dst = spec
    elif ":" in spec:
        dst = spec.split(":", 1)[1]
    elif spec.startswith("HEAD"):
        dst = _run_git(globals_, "branch", "--show-current") or ""
    else:
        dst = spec
    return branch_of_ref(dst)


def _default_push(globals_: list, remote):
    """(remote, [branch]) for a push that names no refspec: @{push}, else the current branch."""
    push = _run_git(globals_, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")
    if push and "/" in push:
        r, b = push.split("/", 1)
        return remote or r, [b]
    cur = _run_git(globals_, "branch", "--show-current")
    return remote, [cur] if cur else []


def run_git(argv: list, identity: str) -> int:
    globals_, rest = _split_git_globals(argv)
    if not rest or rest[0] != "push":
        return 0
    push = _parse_push(rest[1:])
    if push["all"]:
        print("claim guard: git push %s refused: name the branches to push, so each one's "
              "claim can be checked." % push["all"], file=sys.stderr)
        return 1
    remote, branches = _push_targets(globals_, push)
    url = remote if ("/" in remote or ":" in remote) else _run_git(globals_, "remote", "get-url", "--push", remote)
    repo = repo_of_url(url or "")
    if not repo:
        return 0
    return _verdict([check(repo, identity, "push to %s" % b, branch=b) for b in branches])


def _push_targets(globals_: list, push: dict):
    """(remote, [branch]) a parsed push writes to."""
    positional = push["positional"]
    remote = positional[0] if positional else push["repo"]
    refspecs = positional[1:]
    if refspecs:
        branches = [b for b in (_refspec_branch(globals_, s, push["delete"]) for s in refspecs) if b]
    else:
        remote, branches = _default_push(globals_, remote)
    return remote or "origin", branches


GH_VALUE = {"-R", "--repo", "-b", "--body", "-F", "--body-file", "-t", "--title", "-B", "--base",
            "--add-label", "--remove-label", "--add-reviewer", "--remove-reviewer",
            "--add-assignee", "--remove-assignee", "--add-project", "--remove-project",
            "-m", "--milestone", "--match-head-commit", "--subject", "-A", "--author-email",
            "-c", "--comment", "-q", "--jq", "-T", "--template", "-X", "--method", "-f",
            "--raw-field", "--field", "-H", "--header", "--input", "--hostname", "-p", "--preview",
            "--cache", "-a", "--assignee", "-l", "--label", "-r", "--reason", "--duplicate-of"}
PR_WRITES = {"edit", "merge", "close", "ready", "update-branch", "review"}
ISSUE_WRITES = {"edit", "close", "reopen"}
PULL_URL = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|issues)/(\d+)(?:[/?#].*)?")


# Flags that take no value in one subcommand though they take one elsewhere:
# `gh pr merge -m` is --merge, `gh pr review -c` is --comment, `-a`/`-r` are
# review verdicts, and `gh pr merge -r` is --rebase.
GH_BOOLEAN = {"merge": {"-m", "-r"}, "review": {"-c", "--comment", "-a", "-r"}}
BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")


def _gh_words(words: list, value_flags: set) -> list:
    """WORDS with attached short values split off, as pflag reads them: `-XPATCH` is
    `-X PATCH` and `-fkey=v` is `-f key=v`."""
    out = []
    for i, w in enumerate(words):
        if w == "--":
            return out + words[i:]
        if len(w) > 2 and w[0] == "-" and w[1] != "-" and w[:2] in value_flags:
            out += [w[:2], w[2:].lstrip("=")]
        else:
            out.append(w)
    return out


def _split_gh(words: list, sub: str = ""):
    """(positional words, {flag: [values]}) for a gh argument list."""
    value_flags = GH_VALUE - GH_BOOLEAN.get(sub, set())
    words = _gh_words(words, value_flags)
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
        return env.split("github.com/")[-1].strip("/")
    return repo_of_url(_run_git([], "remote", "get-url", "origin") or "")


def _flag_repo(flags: dict):
    repo = (flags.get("-R") or flags.get("--repo") or [None])[-1]
    return repo.split("github.com/")[-1].strip("/") if repo else None


def run_gh(argv: list, identity: str) -> int:
    if len(argv) >= 2 and argv[0] == "pr" and argv[1] in PR_WRITES:
        return _gh_pr(argv[1], argv[2:], identity)
    if len(argv) >= 2 and argv[0] == "issue" and argv[1] in ISSUE_WRITES:
        return _gh_issue(argv[1], argv[2:], identity)
    if argv and argv[0] == "api":
        return _gh_api(argv[1:], identity)
    return 0


def _gh_pr(sub: str, words: list, identity: str) -> int:
    positional, flags = _split_gh(words, sub)
    if sub == "review" and not any(f in flags for f in ("-a", "--approve", "-r", "--request-changes")):
        return 0  # a comment review takes no verdict and moves nothing
    action = "gh pr %s" % sub
    target = _pr_target(positional[0] if positional else None, _flag_repo(flags))
    if not target:
        print("claim guard: %s refused: no pull request could be resolved, so its claim cannot "
              "be checked. Name it by number or URL." % action, file=sys.stderr)
        return 1
    repo, where = target
    return _verdict([check(repo, identity, action, require_pr=True, **where)])


def _gh_issue(sub: str, words: list, identity: str) -> int:
    """gh issue edit|close|reopen on a number that is a pull request is a pull request write."""
    positional, flags = _split_gh(words, sub)
    sel = positional[0] if positional else ""
    m = PULL_URL.fullmatch(sel)
    if m:
        repo, number = m.group(1), int(m.group(2))
    elif re.fullmatch(r"#?\d+", sel):
        repo, number = _flag_repo(flags) or _default_repo(), int(sel.lstrip("#"))
    else:
        return 0  # gh refuses an issue command with no number
    if not repo:
        return 0
    return _verdict([check(repo, identity, "gh issue %s" % sub, number=number)])


def _pr_target(sel, repo):
    """(repo, where) for a gh pr selector: a number, a URL, a branch or [owner:]branch (a
    fork's head names its own owner), or the current branch; None when none resolves."""
    m = PULL_URL.fullmatch(sel or "")
    if m:
        return m.group(1), {"number": int(m.group(2))}
    repo = repo or _default_repo()
    if not repo:
        return None
    if not sel:
        cur = _run_git([], "branch", "--show-current")
        return (repo, {"branch": cur}) if cur else None
    if re.fullmatch(r"#?\d+", sel):
        return repo, {"number": int(sel.lstrip("#"))}
    owner, _, branch = sel.rpartition(":")
    return repo, {"branch": branch, "head_owner": owner or None}


# -- gh api --------------------------------------------------------------------

REPO_PATH = re.compile(r"repos/([^/]+/[^/]+)(?:/(.*))?")
# Writes inside a repository that touch no pull request or branch: comments and
# reactions, new issues and pull requests, repository labels, git objects (which
# move no ref), tags, releases, statuses, checks, Actions and dispatches.
SAFE_REPO_WRITES = [re.compile(p) for p in (
    r"issues", r"pulls", r"issues/\d+/comments", r"issues/comments/\d+(?:/reactions(?:/\d+)?)?",
    r"pulls/\d+/comments", r"pulls/\d+/comments/\d+/replies", r"pulls/comments/\d+(?:/reactions(?:/\d+)?)?",
    r"issues/\d+/reactions(?:/\d+)?", r"labels(?:/.+)?", r"git/(?:blobs|trees|commits|tags)",
    r"git/refs/tags/.+", r"releases(?:/.*)?", r"statuses/[0-9a-f]+", r"check-runs(?:/.*)?",
    r"check-suites(?:/.*)?", r"actions/.+", r"dispatches", r"deployments(?:/.*)?",
)]
# Writes on one pull request or issue by number (an issue that is no pull request
# reads back as none and is admitted).
NUMBERED_WRITES = re.compile(r"(?:pulls|issues)/(\d+)(?:/(?:merge|update-branch|reviews(?:/\d+(?:/events)?)?"
                             r"|requested_reviewers|labels(?:/.+)?|assignees|lock))?")
REF_WRITE = re.compile(r"git/refs/heads/(.+)")
# GraphQL mutations that move nothing a claim guards.
SAFE_MUTATIONS = {"addComment", "updateIssueComment", "deleteIssueComment", "addReaction",
                  "removeReaction", "addPullRequestReviewThreadReply", "resolveReviewThread",
                  "unresolveReviewThread", "minimizeComment", "unminimizeComment", "createIssue"}


class Unplaced(Exception):
    """A write the guard cannot place, which it refuses."""


def _api_method(flags: dict) -> str:
    method = ((flags.get("-X") or flags.get("--method") or [""])[-1]).upper()
    if method:
        return method
    return "POST" if any(f in flags for f in BODY_FLAGS) else "GET"


def _api_path(endpoint: str):
    """The endpoint as a bare path: no scheme, host, query or edge slashes, with
    {owner}/{repo} filled from the current repo."""
    path = re.sub(r"^[a-z]+://[^/]+", "", endpoint.strip()).split("?")[0].split("#")[0].strip("/")
    if "{owner}" in path or "{repo}" in path:
        repo = _default_repo()
        if not repo:
            raise Unplaced("%s names {owner}/{repo} outside a repository" % endpoint)
        owner, name = repo.split("/", 1)
        path = path.replace("{owner}", owner).replace("{repo}", name)
    return path


def _fields(flags: dict, stdin_body=None) -> dict:
    """The request body: -f/-F/--field/--raw-field key=value pairs, or --input JSON.
    `-F key=@file` reads the file. A body the guard cannot read raises Unplaced."""
    body = {}
    for flag in ("-f", "-F", "--field", "--raw-field"):
        for kv in flags.get(flag, []):
            k, _, v = kv.partition("=")
            if flag in ("-F", "--field") and v.startswith("@"):
                v = _read_input(v[1:], stdin_body)
            body[k] = v
    for src in flags.get("--input", []):
        text = _read_input(src, stdin_body)
        try:
            parsed = json.loads(text)
        except ValueError as e:
            raise Unplaced("the --input body is not JSON") from e
        if isinstance(parsed, dict):
            body.update(parsed)
    return body


def _read_input(src: str, stdin_body) -> str:
    if src == "-":
        if stdin_body is None:
            raise Unplaced("the body comes from stdin, which only exec-gh can read")
        return stdin_body
    try:
        with open(src, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise Unplaced("the body file %s cannot be read" % src) from e


def _repo_target(repo: str, rest: str, method: str, body: dict):
    """(repo, where) a repository write must be checked against, None for a safe one."""
    m = NUMBERED_WRITES.fullmatch(rest)
    if m:
        return repo, {"number": int(m.group(1))}
    m = REF_WRITE.fullmatch(rest)
    if m:
        return repo, {"branch": m.group(1)}
    if rest == "git/refs":
        ref = str(body.get("ref", ""))
        if ref.startswith("refs/tags/"):
            return None
        if not ref.startswith("refs/heads/"):
            raise Unplaced("git/refs %s names no branch" % method)
        return repo, {"branch": ref[len("refs/heads/"):]}
    if rest == "merges":
        if not body.get("base"):
            raise Unplaced("merges names no base branch")
        return repo, {"branch": str(body["base"])}
    if rest.startswith("contents/"):
        return (repo, {"branch": str(body["branch"])}) if body.get("branch") else None
    if any(p.fullmatch(rest) for p in SAFE_REPO_WRITES):
        return None
    raise Unplaced("%s repos/%s/%s is not a write the guard knows" % (method, repo, rest))


GRAPHQL_TOKENS = re.compile(r'"""(?:\\"""|(?!""").)*"""|"(?:\\.|[^"\\\n])*"|#[^\n\r]*', re.S)


def _graphql_code(query: str) -> str:
    """QUERY with comments dropped and every string emptied, so neither can hide or fake
    an operation: `# x` before `mutation`, or a `"#"` that would end a line early."""
    return GRAPHQL_TOKENS.sub(lambda m: "" if m.group(0).startswith("#") else '""', query)


def _graphql_targets(body: dict) -> list:
    """(repo, where) targets of a GraphQL request; [] for a document with no mutation or
    only safe ones. Any operation in the document counts, whatever operationName picks."""
    query = str(body.get("query", ""))
    code = _graphql_code(query)
    if not re.search(r"\bmutation\b", code):
        return []
    names = set(re.findall(r"\b([a-z][A-Za-z]+)\s*\(\s*input\s*:", code))
    if not names:
        raise Unplaced("a GraphQL mutation the guard cannot read")
    targets = []
    for name in sorted(names - SAFE_MUTATIONS):
        if name != "createCommitOnBranch":
            raise Unplaced("GraphQL mutation %s; use the gh or REST form, which the guard can check" % name)
        targets.append(_commit_on_branch(query, body.get("variables")))
    return targets


def _commit_on_branch(query: str, variables) -> tuple:
    text = json.dumps(variables) if variables is not None else ""
    repo = re.search(r'"?repositoryNameWithOwner"?\s*:\s*"([^"]+)"', text + query)
    branch = re.search(r'"?branchName"?\s*:\s*"([^"]+)"', text + query)
    if not repo or not branch:
        raise Unplaced("createCommitOnBranch names no repository and branch the guard can read")
    return repo.group(1), {"branch": branch.group(1)}


def api_targets(words: list, stdin_body=None):
    """(method, path, [(repo, where)]) for a gh api command line. A non-GET write, or any
    call with a body, that the guard cannot place raises Unplaced."""
    positional, flags = _split_gh(words)
    method = _api_method(flags)
    if not positional:
        return method, "", []  # gh refuses an api call with no endpoint
    path = _api_path(positional[0])
    if method == "GET" and path != "graphql":
        return method, path, []  # a read; any fields are its query string
    body = _fields(flags, stdin_body) if any(f in flags for f in BODY_FLAGS) else {}
    if path == "graphql":
        return method, path, _graphql_targets(body)
    m = REPO_PATH.fullmatch(path)
    if not m:
        return method, path, []  # outside any repository: users, orgs, gists, search, markdown
    target = _repo_target(m.group(1), m.group(2) or "", method, body)
    return method, path, [target] if target else []


def _gh_api(words: list, identity: str, stdin_body=None) -> int:
    try:
        method, path, targets = api_targets(words, stdin_body)
    except Unplaced as e:
        print("claim guard: gh api refused: %s. The guard refuses a write it cannot place." % e,
              file=sys.stderr)
        return 1
    action = "gh api %s %s" % (method, path)
    return _verdict([check(repo, identity, action, **where) for repo, where in targets])


def _body_file():
    """A private file for a stdin body gh reads after the exec; bodies over an hour old
    are swept first, since the exec leaves no step to remove this one."""
    d = os.path.join(_cache_dir(), "bodies")
    os.makedirs(d, mode=0o700, exist_ok=True)
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            if time.time() - os.path.getmtime(p) > 3600:
                os.remove(p)
        except OSError:
            pass
    return tempfile.mkstemp(dir=d)


def exec_gh(real: str, argv: list, identity: str) -> int:
    """Check a gh command line, then run REAL with it. A `--input -` body is read here,
    checked, and handed to gh as a file, since the check consumes stdin."""
    args, stdin_body = list(argv), None
    if args[:1] == ["api"] and "-" in args and "--input" in args:
        stdin_body = sys.stdin.read()
        fd, path = _body_file()
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(stdin_body)
        args = [path if (a == "-" and i and args[i - 1] == "--input") else a for i, a in enumerate(args)]
    rc = _gh_api(argv[1:], identity, stdin_body) if args[:1] == ["api"] else run_gh(argv, identity)
    if rc:
        return rc
    # The wrapper's own gh, by absolute path, with the caller's argv: exec, not a shell.
    os.execv(real, [real, *args])  # noqa: S606
    return 0  # not reached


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
    if cmd == "exec-gh" and rest:
        return exec_gh(rest[0], rest[1:], identity)
    if cmd == "check":
        p = argparse.ArgumentParser(prog="claim_guard.py check")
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
