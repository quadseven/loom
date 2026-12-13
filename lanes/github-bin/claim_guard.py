#!/usr/bin/env python3
"""Refuse a write onto a pull request another agent has claimed.

Canonical copy: scripts/claim-guard/claim_guard.py in the fleet tooling repository.
The Rex server image and the Loom lanes (lanes/github-bin) carry byte-identical
copies; change the canonical one and copy it there. This text names no private
repository, since one copy is public.

Every agent marks the pull request it works with its own `claim:<name>` label, per
the fleet's claim and takeover rules. The gh and git wrappers each agent runs call
this guard before a write. It refuses a `git push` to a branch when an open pull
request from that branch carries a claim that is not the caller's.

For gh it does not emulate gh's parser, which three security reviews showed it
could not match. It admits an explicit list of command shapes, read exactly, and
refuses everything else with a message naming them (see "gh: the command shapes"):

- the first word is a built-in gh command, never an alias or an extension, and for
  pr, issue, label, repo, alias and extension the second word is a known subcommand;
- a group or subcommand that writes no pull request, issue or branch passes whole;
- `gh pr merge|edit|close|reopen|ready|review|update-branch` and
  `gh issue edit|close|reopen` name one number with -R/--repo, or one URL, and only
  the flags their tables list, each once in either spelling, as separate words: no
  bundles, no `--flag=value`, no `--`. The pull request's claim is checked;
- `gh api` takes the flags API_FLAGS lists and one endpoint. A call is a read only
  as a GET with no --input, only plain headers, and an endpoint that is not GraphQL;
  every other call is a write. A write's endpoint is a
  literal path (no {placeholder}, query, percent-encoding or dot segment) on a route
  the guard knows: writes on `pulls/N` or `issues/N`, branch refs, `git/refs`,
  `merges`, `contents` and `stacks` are checked; comment, release and similar routes
  and a new label (POST `labels`) pass; renaming or deleting a repository label
  refuses, since it drops every claim the label marks; anything else, and any write
  outside a repository but a short
  allowlist, refuses. A -F value gh would fill ({owner}, {repo}, {branch}) refuses;
- GraphQL documents are parsed: every mutation, by its real name through aliases and
  fragments. createCommitOnBranch is checked against its own `input` argument (never
  a branch id); other mutations outside a short comment and thread list refuse;
- a body the guard reads for a target (an `--input` file or stdin) is read once, and
  exec-gh pipes those bytes to gh as `--input -`; a -F @file field on such a route
  refuses. A cache directory another user could write is not used.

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
  claim_guard.py exec-gh REAL ARG...       check, then exec REAL gh with the checked body

It runs on Python 3.9 and later (macOS /usr/bin/python3 is 3.9).
  claim_guard.py check --repo O/R (--pr N | --branch B) [--action TEXT]
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import quote

STALE_SECONDS = 24 * 3600
CACHE_SECONDS = 60
RULES = "the fleet's claim takeover rules"

# The one map from an agent identity to the claim labels that are its own. The first
# label is the one the identity puts on the work it claims. Patterns use fnmatch.
IDENTITIES = {
    # Claude Code sessions on the Mac, as agent-anthropic-claude-code[bot].
    "claude": ("claim:claude",),
    # Codex sessions on the Mac, as agent-openai-codex[bot].
    "codex": ("claim:codex",),
    # Claude Code and Codex agents in Rex. A backlog crusher that exports its own
    # identity (crush-<name>) owns only its claim; until each does, Rex owns the
    # crushers' claims as a family.
    "rex": ("claim:rex", "claim:crush-*"),
    # The fleet-pacer PR shepherd (scripts/fleet-pacer). It shares the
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


def _private_dir(path: str):
    """PATH, made if missing, when it is a real directory owned by this uid that no
    group or other user can reach; None otherwise. A cache another user could write
    could plant an admission, so such a cache is not used."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return None
    return path


def _cached(key: str, now: float):
    d = _private_dir(_cache_dir())
    if d is None:
        return None
    path = os.path.join(d, hashlib.sha256(key.encode()).hexdigest() + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            entry = json.load(f)
        if entry.get("key") == key and 0 <= now - float(entry["at"]) < CACHE_SECONDS:
            return entry["prs"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _store(key: str, now: float, prs: list) -> None:
    d = _private_dir(_cache_dir())
    if d is None:
        return  # no private cache: every check reads GitHub
    try:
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


URL_REWRITE_KEY = re.compile(r"^url\.(.+)\.(push)?insteadof$", re.IGNORECASE)


def _run_git_proc(globals_: list, *args):
    git = os.environ.get("CLAIM_GUARD_GIT") or "git"
    try:
        return subprocess.run([git, *globals_, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GuardError("git %s did not run: %s" % (" ".join(args[:2]), e)) from e


def _run_git(globals_: list, *args):
    r = _run_git_proc(globals_, *args)
    return r.stdout.strip() if r.returncode == 0 else None


def _url_rewrite_rules(globals_: list):
    """(push_instead_of, instead_of) as lists of (base, prefix) from effective git config."""
    r = _run_git_proc(globals_, "config", "--get-regexp", "-z", r"^url\..*\.(push)?insteadOf$")
    if r.returncode == 1 and not r.stderr.strip():
        return [], []
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()[:300] or ("exit %d" % r.returncode)
        raise GuardError("git config url rewrites failed: %s" % detail)
    push_rules, instead_rules = [], []
    for entry in r.stdout.split("\0"):
        if not entry:
            continue
        key, sep, prefix = entry.partition("\n")
        m = URL_REWRITE_KEY.fullmatch(key) if sep else None
        if not m:
            raise GuardError("could not parse git url rewrite %r" % key)
        (push_rules if m.group(2) else instead_rules).append((m.group(1), prefix))
    return push_rules, instead_rules


def _apply_rewrite(url: str, rules: list):
    """Rewrite URL with the longest matching prefix in RULES, or None if none match."""
    best = None
    best_len = -1
    for base, prefix in rules:
        if url.startswith(prefix) and len(prefix) > best_len:
            best = base + url[len(prefix):]
            best_len = len(prefix)
    return best


def _resolve_push_urls(globals_: list, remote: str) -> list:
    """Effective push URL(s) for REMOTE, applying url.<base>.pushInsteadOf / insteadOf."""
    if "/" in remote or ":" in remote:
        push_rules, instead_rules = _url_rewrite_rules(globals_)
        rewritten = _apply_rewrite(remote, push_rules)
        if rewritten is None:
            rewritten = _apply_rewrite(remote, instead_rules)
        return [rewritten if rewritten is not None else remote]
    r = _run_git_proc(globals_, "remote", "get-url", "--push", "--all", remote)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()[:300] or ("exit %d" % r.returncode)
        raise GuardError("git remote get-url --push %s failed: %s" % (remote, detail))
    urls = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not urls:
        raise GuardError("git remote get-url --push %s returned no URL" % remote)
    return urls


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
    remote = None
    try:
        remote, branches = _push_targets(globals_, push)
        urls = _resolve_push_urls(globals_, remote)
    except GuardError as e:
        what = ("the push URL for %r" % remote) if remote is not None else "the push target"
        print("claim guard: git push refused: %s could not be resolved (%s). "
              "The guard fails closed." % (what, e), file=sys.stderr)
        return 1
    repos = []
    for url in urls:
        repo = repo_of_url(url)
        if repo and repo not in repos:
            repos.append(repo)
    if not repos:
        return 0
    return _verdict([check(repo, identity, "push to %s" % b, branch=b)
                     for repo in repos for b in branches])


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


class Unplaced(Exception):
    """A command the guard does not fully understand, which it refuses."""


# -- gh: the command shapes the guard admits ----------------------------------
#
# The guard does not emulate gh's parser. It admits an explicit list of command
# shapes, each read exactly, and refuses everything else:
#
# - the first word is a built-in gh command (no alias or extension) and, for pr,
#   issue, label, repo, alias and extension, the second word is a known subcommand;
# - a command group that cannot write a pull request or a branch passes whole;
# - a pull request or issue write names one number or URL, its repository by
#   -R/--repo or the URL, and only the flags its table lists, each once (in either
#   spelling), as separate words: no bundles, no `--flag=value`, no `--`;
# - gh api takes the flags API_FLAGS lists, one literal endpoint (no {placeholder},
#   dot segment or percent-encoding on a write), and a body the guard reads once
#   and hands to gh itself.

ALLOWED_SHAPES = (
    "gh pr merge|edit|close|reopen|ready|review|update-branch N -R owner/repo [listed flags]; "
    "gh issue edit|close|reopen N -R owner/repo [listed flags]; "
    "gh pr|issue view|list|create|comment ...; "
    "gh api [-X METHOD] repos/owner/repo/... [-f k=v] [-F k=v] [--input FILE|-]; "
    "gh api graphql with a query, or the createCommitOnBranch --input body; "
    "gh auth|run|workflow|release|search|... (groups that write no pull request)")

BUILTIN = {"alias", "api", "attestation", "auth", "browse", "cache", "codespace", "completion",
           "config", "extension", "gist", "gpg-key", "help", "issue", "label", "org", "pr",
           "project", "release", "repo", "ruleset", "run", "search", "secret", "ssh-key", "status",
           "variable", "workflow", "version"}
# Groups none of whose subcommands writes a pull request, an issue or a branch.
PASS_GROUPS = {"attestation", "auth", "browse", "cache", "codespace", "completion", "config", "gist",
               "gpg-key", "help", "org", "project", "release", "ruleset", "run", "search", "secret",
               "ssh-key", "status", "variable", "workflow", "version"}
# For the other groups: the subcommands that pass, and those the guard checks.
PASS_SUBCOMMANDS = {
    "pr": {"view", "list", "diff", "checks", "status", "checkout", "create", "comment"},
    "issue": {"view", "list", "status", "create", "comment"},
    "label": {"list", "create", "clone"},
    "repo": {"view", "list", "clone", "create", "fork", "set-default", "gitignore", "license"},
    "alias": {"list"},
    "extension": {"list"},
}
HELP = {"--help", "-h"}


def _flags(*entries) -> dict:
    """{spelling: (name, kind)} for (name, spellings, kind) entries; kind is "bool",
    "value" (given at most once) or "multi" (repeatable)."""
    table = {}
    for name, spellings, kind in entries:
        for spelling in spellings:
            table[spelling] = (name, kind)
    return table


REPO_FLAG = ("repo", ("-R", "--repo"), "value")
BODY_FLAGS = (("body", ("--body",), "value"), ("body-file", ("--body-file",), "value"))
EDIT_FLAGS = BODY_FLAGS + (
    ("title", ("--title",), "value"), ("add-label", ("--add-label",), "multi"),
    ("remove-label", ("--remove-label",), "multi"), ("add-assignee", ("--add-assignee",), "multi"),
    ("remove-assignee", ("--remove-assignee",), "multi"), ("add-project", ("--add-project",), "multi"),
    ("remove-project", ("--remove-project",), "multi"), ("milestone", ("--milestone",), "value"),
    ("remove-milestone", ("--remove-milestone",), "bool"))
PR_FLAGS = {
    "merge": _flags(REPO_FLAG, *BODY_FLAGS, ("squash", ("--squash",), "bool"),
                    ("merge", ("--merge",), "bool"), ("rebase", ("--rebase",), "bool"),
                    ("delete-branch", ("--delete-branch",), "bool"), ("admin", ("--admin",), "bool"),
                    ("auto", ("--auto",), "bool"), ("disable-auto", ("--disable-auto",), "bool"),
                    ("match-head-commit", ("--match-head-commit",), "value"),
                    ("subject", ("--subject",), "value"), ("author-email", ("--author-email",), "value")),
    "edit": _flags(REPO_FLAG, *EDIT_FLAGS, ("base", ("--base",), "value"),
                   ("add-reviewer", ("--add-reviewer",), "multi"),
                   ("remove-reviewer", ("--remove-reviewer",), "multi")),
    "close": _flags(REPO_FLAG, ("comment", ("--comment",), "value"),
                    ("delete-branch", ("--delete-branch",), "bool")),
    "reopen": _flags(REPO_FLAG, ("comment", ("--comment",), "value")),
    "ready": _flags(REPO_FLAG, ("undo", ("--undo",), "bool")),
    "review": _flags(REPO_FLAG, *BODY_FLAGS, ("approve", ("--approve",), "bool"),
                     ("request-changes", ("--request-changes",), "bool"), ("comment", ("--comment",), "bool")),
    "update-branch": _flags(REPO_FLAG, ("rebase", ("--rebase",), "bool")),
}
ISSUE_FLAGS = {
    "edit": _flags(REPO_FLAG, *EDIT_FLAGS),
    "close": _flags(REPO_FLAG, ("comment", ("--comment",), "value"), ("reason", ("--reason",), "value"),
                    ("duplicate-of", ("--duplicate-of",), "value")),
    "reopen": _flags(REPO_FLAG, ("comment", ("--comment",), "value")),
}
API_FLAGS = _flags(
    ("method", ("-X", "--method"), "value"), ("raw-field", ("-f", "--raw-field"), "multi"),
    ("field", ("-F", "--field"), "multi"), ("header", ("-H", "--header"), "multi"),
    ("input", ("--input",), "value"), ("jq", ("-q", "--jq"), "value"),
    ("template", ("-t", "--template"), "value"), ("paginate", ("--paginate",), "bool"),
    ("slurp", ("--slurp",), "bool"), ("include", ("-i", "--include"), "bool"),
    ("silent", ("--silent",), "bool"), ("verbose", ("--verbose",), "bool"), ("cache", ("--cache",), "value"))

REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PULL_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/([1-9][0-9]*)")


def _parse(words: list, table: dict):
    """(positional words, {flag name: [values]}) for WORDS read against TABLE. A word
    that starts with `-` must be a spelling TABLE lists; a value flag takes the next
    word whatever it is, as pflag does. A non-multi flag given twice, in either
    spelling, refuses."""
    positional, flags, j = [], {}, 0
    while j < len(words):
        w = words[j]
        j += 1
        if not w.startswith("-") or w == "-":
            positional.append(w)
            continue
        if w not in table:
            raise Unplaced("the flag %r is not one the guard accepts in this command" % w)
        name, kind = table[w]
        if name in flags and kind != "multi":
            raise Unplaced("the flag %s is given twice" % w)
        if kind == "bool":
            flags.setdefault(name, []).append("")
            continue
        if j >= len(words):
            raise Unplaced("the flag %s has no value" % w)
        flags.setdefault(name, []).append(words[j])
        j += 1
    return positional, flags


def _value_index(words: list, table: dict, name: str) -> int:
    """The index in WORDS of flag NAME's value, read as _parse reads WORDS."""
    j = 0
    while j < len(words):
        w = words[j]
        j += 1
        if w.startswith("-") and w != "-" and table[w][1] != "bool":
            if table[w][0] == name:
                return j
            j += 1
    raise Unplaced("no %s value" % name)


def _target(kind: str, positional: list, flags: dict):
    """(repo, number) for a pr or issue write: one number with -R/--repo, or one URL
    (with a -R that agrees, if given)."""
    if len(positional) != 1:
        raise Unplaced("a %s write names exactly one number or URL" % kind)
    sel = positional[0]
    repo = (flags.get("repo") or [None])[0]
    if repo is not None and not REPO_NAME.fullmatch(repo):
        raise Unplaced("-R %r is not owner/repo" % repo)
    m = (PULL_URL if kind == "pr" else ISSUE_URL).fullmatch(sel)
    if m:
        if repo is not None and repo.lower() != m.group(1).lower():
            raise Unplaced("-R %s and %s name different repositories" % (repo, sel))
        return m.group(1), int(m.group(2))
    if not re.fullmatch(r"[1-9][0-9]*", sel):
        raise Unplaced("%r is not a number or a %s URL" % (sel, "pull request" if kind == "pr" else "issue"))
    if repo is None:
        raise Unplaced("name the repository with -R owner/repo")
    return repo, int(sel)


def _only_help(argv: list, words: int) -> bool:
    """Whether ARGV is command words followed only by --help/-h, which prints help."""
    return len(argv) > words and all(w in HELP for w in argv[words:])


def classify(argv: list):
    """("pass",) | ("pr"|"issue", subcommand, positional, flags) | ("api", positional, flags).
    Raises Unplaced for any command line outside the admitted shapes. Reads nothing."""
    if not argv or (len(argv) == 1 and argv[0] in HELP | {"--version"}):
        return ("pass",)
    group = argv[0]
    if group not in BUILTIN:
        raise Unplaced("%r is not a built-in gh command (aliases and extensions are not checked)" % group)
    if group in PASS_GROUPS:
        return ("pass",)
    if group == "api":
        return ("api",) + _parse(argv[1:], API_FLAGS)
    if _only_help(argv, 1):
        return ("pass",)
    sub = argv[1] if len(argv) > 1 else ""
    if sub in PASS_SUBCOMMANDS[group]:
        return ("pass",)
    writes = PR_FLAGS if group == "pr" else ISSUE_FLAGS if group == "issue" else {}
    if sub not in writes:
        raise Unplaced("gh %s %s is not a command the guard admits" % (group, sub or "with no subcommand"))
    if _only_help(argv, 2):
        return ("pass",)
    return (group, sub) + _parse(argv[2:], writes[sub])


# -- gh api --------------------------------------------------------------------

REPO_PATH = re.compile(r"repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/(.*))?")
SEGMENT = re.compile(r"[A-Za-z0-9_.@:+=,~-]+")
# Writes inside a repository that touch no pull request or branch: comments and
# reactions, new issues and pull requests, git objects (which
# move no ref), tags, releases, statuses, checks, Actions and dispatches.
SAFE_REPO_WRITES = [re.compile(p) for p in (
    r"issues", r"pulls", r"issues/\d+/comments", r"issues/comments/\d+(?:/reactions(?:/\d+)?)?",
    r"pulls/\d+/comments", r"pulls/\d+/comments/\d+/replies", r"pulls/comments/\d+(?:/reactions(?:/\d+)?)?",
    r"issues/\d+/reactions(?:/\d+)?", r"git/(?:blobs|trees|commits|tags)",
    r"git/refs/tags/.+", r"releases(?:/.*)?", r"statuses/[0-9a-f]+", r"check-runs(?:/.*)?",
    r"check-suites(?:/.*)?", r"actions/.+", r"dispatches", r"deployments(?:/.*)?",
)]
# Writes outside any repository the guard admits; every other one refuses, including
# `repositories/<id>/...`, which names a repository by number.
SAFE_OTHER_WRITES = [re.compile(p) for p in (
    r"markdown(?:/raw)?", r"notifications", r"notifications/threads/\d+(?:/subscription)?",
    r"gists(?:/.*)?", r"user/repos", r"orgs/[^/]+/repos", r"app/installations/\d+/access_tokens",
)]
# Writes on one pull request or issue by number (an issue that is no pull request
# reads back as none and is admitted).
NUMBERED_WRITES = re.compile(r"(?:pulls|issues)/(\d+)(?:/(?:merge|update-branch|reviews(?:/\d+(?:/events)?)?"
                             r"|requested_reviewers|labels(?:/.+)?|assignees|lock))?")
REF_WRITE = re.compile(r"git/refs/heads/(.+)")
# Routes whose target the guard reads from the body, so the body must be one it
# holds: fields given inline, or an --input it read and hands to gh itself.
BODY_ROUTES = {"git/refs", "merges", "stacks"}
# GraphQL mutations that move nothing a claim guards.
SAFE_MUTATIONS = {"addComment", "updateIssueComment", "deleteIssueComment", "addReaction",
                  "removeReaction", "addPullRequestReviewThreadReply", "resolveReviewThread",
                  "unresolveReviewThread", "minimizeComment", "unminimizeComment", "createIssue"}
HEADER = re.compile(r"(?i)\s*(accept|x-github-api-version)\s*:.*")
PLACEHOLDER = re.compile(r"\{(owner|repo|branch)\}")


def _api_method(flags: dict) -> str:
    if "method" in flags:
        method = flags["method"][0].upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise Unplaced("-X %s is not an HTTP method the guard knows" % flags["method"][0])
        return method
    return "POST" if any(k in flags for k in ("raw-field", "field", "input")) else "GET"


def _write_path(endpoint: str) -> str:
    """A write's endpoint as a literal path: an optional leading slash, then segments
    with no placeholder, percent-encoding, query, empty or dot segment."""
    path = endpoint[1:] if endpoint.startswith("/") else endpoint
    segments = path.split("/")
    if not path or any(s in (".", "..") or not SEGMENT.fullmatch(s) for s in segments):
        raise Unplaced("the endpoint %r is not a literal path" % endpoint)
    return path


def _field_pairs(flags: dict) -> list:
    """[(flag, key, value)] for -f and -F; a key given twice refuses, and so does a -F
    value gh would expand ({owner}, {repo}, {branch})."""
    pairs, seen = [], set()
    for flag in ("raw-field", "field"):
        for kv in flags.get(flag, []):
            key, eq, value = kv.partition("=")
            if not eq or not key:
                raise Unplaced("the field %r is not key=value" % kv)
            if key in seen:
                raise Unplaced("the field %s is given twice" % key)
            if flag == "field" and PLACEHOLDER.search(value):
                raise Unplaced("the field %s holds a {placeholder} gh would fill" % key)
            seen.add(key)
            pairs.append((flag, key, value))
    return pairs


def _held_body(flags: dict, input_bytes):
    """The body a body-dependent write sends, as the guard holds it: the --input bytes
    it read (parsed JSON), or the inline fields. A -F @file field, or --input beside
    fields, refuses: gh would read the file again, or send the fields elsewhere."""
    pairs = _field_pairs(flags)
    if "input" in flags:
        if pairs:
            raise Unplaced("gh api with --input and fields; send one body")
        try:
            return json.loads(input_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise Unplaced("the --input body is not JSON") from e
    if any(flag == "field" and value.startswith("@") for flag, _, value in pairs):
        raise Unplaced("a -F key=@file field on a write whose target is in its body; use --input")
    return {key: value for _, key, value in pairs}


def _repo_target(repo: str, rest: str, method: str, body):
    """(repo, where) a repository write must be checked against, None for a safe one.
    BODY is a callable that returns the held body; only body routes call it."""
    m = NUMBERED_WRITES.fullmatch(rest)
    if m:
        return [(repo, {"number": int(m.group(1))})]
    m = REF_WRITE.fullmatch(rest)
    if m:
        return [(repo, {"branch": m.group(1)})]
    if rest in BODY_ROUTES:
        return _body_route(repo, rest, method, body())
    if rest.startswith("contents/"):
        data = body()
        branch = data.get("branch") if isinstance(data, dict) else None
        return [(repo, {"branch": str(branch)})] if branch else []
    if rest == "labels" and method == "POST":
        return []  # a new label; renaming or deleting one (labels/NAME) would drop every claim it marks
    if any(p.fullmatch(rest) for p in SAFE_REPO_WRITES):
        return []
    raise Unplaced("%s repos/%s/%s is not a write the guard knows" % (method, repo, rest))


def _body_route(repo: str, rest: str, method: str, data) -> list:
    if not isinstance(data, dict):
        raise Unplaced("%s %s sends no JSON object the guard can read" % (method, rest))
    if rest == "git/refs":
        ref = str(data.get("ref", ""))
        if ref.startswith("refs/tags/"):
            return []
        if not ref.startswith("refs/heads/") or len(ref) == len("refs/heads/"):
            raise Unplaced("git/refs %s names no branch" % method)
        return [(repo, {"branch": ref[len("refs/heads/"):]})]
    if rest == "merges":
        if not isinstance(data.get("base"), str) or not data["base"]:
            raise Unplaced("merges names no base branch")
        return [(repo, {"branch": data["base"]})]
    numbers = data.get("pull_requests")  # stacks: every pull request it links
    if not isinstance(numbers, list) or not all(isinstance(n, int) and n > 0 for n in numbers):
        raise Unplaced("stacks names no pull request numbers")
    return [(repo, {"number": n}) for n in numbers]


# -- GraphQL -------------------------------------------------------------------
# A small parser for executable GraphQL documents (the October 2021 spec's lexical
# and executable grammar). The guard runs under `python3 -I` in images that carry no
# GraphQL library, so it reads the document itself: every mutation operation, each
# top-level field by its real name (an alias is dropped), fragments resolved, and
# createCommitOnBranch's target from its own `input` argument. Anything it cannot
# read refuses.

GQL_TOKEN = re.compile(r'''
    (?P<skip>[\ufeff\s,]+|\#[^\n\r]*)
  | (?P<block>"""(?:\\"""|[^"]|"(?!""))*""")
  | (?P<string>"(?:\\(?:["\\/bfnrt]|u[0-9A-Fa-f]{4})|[^"\\\n\r])*")
  | (?P<spread>\.\.\.)
  | (?P<punct>[!$&():=@\[\]{|}])
  | (?P<number>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
''', re.X | re.S)


class _Var:
    """A $variable reference inside a GraphQL value."""

    def __init__(self, name: str):
        self.name = name


def _gql_tokens(src: str) -> list:
    tokens, pos = [], 0
    while pos < len(src):
        m = GQL_TOKEN.match(src, pos)
        if not m:
            raise Unplaced("a GraphQL document the guard cannot read (at offset %d)" % pos)
        pos = m.end()
        kind = m.lastgroup
        if kind == "skip":
            continue
        text = m.group(0)
        if kind == "block":
            tokens.append(("string", text[3:-3].replace('\\"""', '"""')))
        elif kind == "string":
            tokens.append(("string", json.loads(text)))
        elif kind in ("spread", "punct"):
            tokens.append(("punct", text))
        else:
            tokens.append((kind, text))
    return tokens


class _GqlParser:
    def __init__(self, src: str):
        self.tokens = _gql_tokens(src)
        self.i = 0

    def peek(self, offset=0):
        j = self.i + offset
        return self.tokens[j] if j < len(self.tokens) else ("end", "")

    def take(self, kind=None, value=None):
        tok = self.peek()
        if tok[0] == "end":  # every loop takes a token, so none runs past the end
            raise Unplaced("a GraphQL document the guard cannot read (it ends early)")
        if (kind and tok[0] != kind) or (value is not None and tok[1] != value):
            raise Unplaced("a GraphQL document the guard cannot read (expected %s, got %r)" % (
                value or kind, tok[1]))
        self.i += 1
        return tok[1]

    def at(self, value) -> bool:
        return self.peek() == ("punct", value)

    def document(self):
        """([(operation type, selections)], {fragment name: selections})."""
        ops, fragments = [], {}
        while self.peek()[0] != "end":
            if self.at("{"):
                ops.append(("query", self.selections()))
                continue
            word = self.take("name")
            if word == "fragment":
                name = self.take("name")
                self.take("name", "on")
                self.take("name")
                self.directives()
                fragments[name] = self.selections()
            elif word in ("query", "mutation", "subscription"):
                if self.peek()[0] == "name":
                    self.take("name")
                if self.at("("):
                    self.skip_group("(", ")")
                self.directives()
                ops.append((word, self.selections()))
            else:
                raise Unplaced("a GraphQL definition the guard cannot read (%r)" % word)
        return ops, fragments

    def skip_group(self, open_, close):
        depth = 0
        while True:
            tok = self.take()
            if tok == open_ and self.tokens[self.i - 1][0] == "punct":
                depth += 1
            elif tok == close and self.tokens[self.i - 1][0] == "punct":
                depth -= 1
                if depth == 0:
                    return

    def directives(self):
        while self.at("@"):
            self.take("punct", "@")
            self.take("name")
            if self.at("("):
                self.arguments()

    def selections(self) -> list:
        """[("field", name, args) | ("spread", name) | ("inline", selections)]."""
        self.take("punct", "{")
        out = []
        while not self.at("}"):
            out.append(self.selection())
        self.take("punct", "}")
        return out

    def selection(self):
        if self.at("..."):
            self.take("punct", "...")
            if self.peek()[0] == "name" and self.peek()[1] != "on":
                name = self.take("name")
                self.directives()
                return ("spread", name)
            if self.peek() == ("name", "on"):
                self.take("name", "on")
                self.take("name")
            self.directives()
            return ("inline", self.selections())
        name = self.take("name")
        if self.at(":"):
            self.take("punct", ":")
            name = self.take("name")  # the field itself, not its alias
        args = self.arguments() if self.at("(") else {}
        self.directives()
        if self.at("{"):
            self.selections()
        return ("field", name, args)

    def arguments(self) -> dict:
        self.take("punct", "(")
        args = {}
        while not self.at(")"):
            key = self.take("name")
            self.take("punct", ":")
            if key in args:
                raise Unplaced("a GraphQL argument given twice (%s)" % key)
            args[key] = self.value()
        self.take("punct", ")")
        return args

    def value(self):
        kind, text = self.peek()
        if kind == "punct" and text == "$":
            self.take()
            return _Var(self.take("name"))
        if kind == "punct" and text == "[":
            self.take()
            items = []
            while not self.at("]"):
                items.append(self.value())
            self.take("punct", "]")
            return items
        if kind == "punct" and text == "{":
            return self.object_value()
        if kind in ("string", "number"):
            return self.take()
        if kind == "name":
            self.take()
            return {"true": True, "false": False, "null": None}.get(text, ("enum", text))
        raise Unplaced("a GraphQL value the guard cannot read (%r)" % text)

    def object_value(self) -> dict:
        self.take("punct", "{")
        obj = {}
        while not self.at("}"):
            key = self.take("name")
            self.take("punct", ":")
            if key in obj:
                raise Unplaced("a GraphQL input field given twice (%s)" % key)
            obj[key] = self.value()
        self.take("punct", "}")
        return obj


def _top_fields(selections: list, fragments: dict, seen=()) -> list:
    """The top-level fields of an operation, through inline fragments and spreads."""
    fields = []
    for sel in selections:
        if sel[0] == "field":
            fields.append(sel)
        elif sel[0] == "inline":
            fields += _top_fields(sel[1], fragments, seen)
        elif sel[1] in seen or sel[1] not in fragments:
            raise Unplaced("a GraphQL fragment the guard cannot resolve (%s)" % sel[1])
        else:
            fields += _top_fields(fragments[sel[1]], fragments, seen + (sel[1],))
    return fields


def _resolve(value, variables: dict):
    if isinstance(value, _Var):
        if value.name not in variables:
            raise Unplaced("GraphQL variable $%s has no value the guard can read" % value.name)
        return variables[value.name]
    if isinstance(value, dict):
        return {k: _resolve(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, variables) for v in value]
    return value


def _commit_on_branch(args: dict, variables: dict) -> tuple:
    """(repo, {"branch": B}) from createCommitOnBranch's own input argument."""
    if set(args) != {"input"}:
        raise Unplaced("createCommitOnBranch without a single input argument")
    data = _resolve(args["input"], variables)
    branch = data.get("branch") if isinstance(data, dict) else None
    if not isinstance(branch, dict):
        raise Unplaced("createCommitOnBranch names no branch the guard can read")
    if branch.get("id") is not None:
        raise Unplaced("createCommitOnBranch addresses its branch by id; name it by "
                       "repositoryNameWithOwner and branchName")
    repo, name = branch.get("repositoryNameWithOwner"), branch.get("branchName")
    if not (isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            and isinstance(name, str) and name):
        raise Unplaced("createCommitOnBranch names no repository and branch the guard can read")
    return repo, {"branch": name[len("refs/heads/"):] if name.startswith("refs/heads/") else name}


def _graphql_targets(query: str, variables: dict) -> list:
    """(repo, where) targets of a GraphQL request; [] for a document whose mutations
    are all safe. Every operation in the document counts, whatever operationName picks."""
    ops, fragments = _GqlParser(query).document()
    targets = []
    for kind, selections in ops:
        if kind != "mutation":
            continue
        for _, name, args in _top_fields(selections, fragments):
            if name in SAFE_MUTATIONS or name == "__typename":
                continue
            if name != "createCommitOnBranch":
                raise Unplaced("GraphQL mutation %s; use the gh or REST form, which the guard can check" % name)
            targets.append(_commit_on_branch(args, variables))
    return targets


def _graphql_request(flags: dict, input_bytes):
    """(query, variables) as gh sends them, in its two shapes. With --input, the body
    is the bytes the guard read: variables come only from its `variables`, and any
    other key refuses. Without, `query` and `operationName` are fields and every
    other field is a flat variable (a nested key[...] refuses). A -F @file refuses."""
    data = _held_body(flags, input_bytes)
    if "input" not in flags:
        variables = {}
        for key, value in data.items():
            if "[" in key:
                raise Unplaced("the GraphQL variable %s is nested; use --input" % key)
            if key not in ("query", "operationName"):
                variables[key] = value
        return str(data.get("query", "")), variables
    if not isinstance(data, dict) or set(data) - GRAPHQL_BODY_KEYS:
        raise Unplaced("a GraphQL --input body with keys beyond query, variables and operationName")
    variables = data.get("variables")
    if variables is None:
        variables = {}
    if not isinstance(variables, dict):
        raise Unplaced("a GraphQL --input body whose variables are not an object")
    return str(data.get("query", "")), variables


GRAPHQL_BODY_KEYS = {"query", "variables", "operationName"}


def _is_read(method: str, endpoint: str, flags: dict) -> bool:
    """A GET is a read only with no body, only plain headers, and an endpoint that is
    not GraphQL (a mutation runs over any method). Any other call takes the write path."""
    return (method == "GET" and "input" not in flags
            and "graphql" not in endpoint.lower()
            and all(HEADER.fullmatch(h) for h in flags.get("header", [])))


def api_targets(positional: list, flags: dict, input_bytes=None):
    """(method, path, [(repo, where)]) for a parsed gh api call. A write the guard
    cannot place raises Unplaced."""
    if len(positional) != 1:
        raise Unplaced("gh api takes exactly one endpoint")
    method = _api_method(flags)
    if _is_read(method, positional[0], flags):
        return method, positional[0], []  # any fields are its query string
    for header in flags.get("header", []):
        if not HEADER.fullmatch(header):
            raise Unplaced("the header %r is not one the guard admits on a write" % header)
    path = _write_path(positional[0])
    if path == "graphql":
        return method, path, _graphql_targets(*_graphql_request(flags, input_bytes))
    m = REPO_PATH.fullmatch(path)
    if not m:
        if any(p.fullmatch(path) for p in SAFE_OTHER_WRITES):
            return method, path, []
        raise Unplaced("%s %s is not a write the guard knows" % (method, path))
    _field_pairs(flags)  # placeholder and duplicate checks on every write
    return method, path, _repo_target(m.group(1), m.group(2) or "", method,
                                      lambda: _held_body(flags, input_bytes))


# -- running a gh command line ---------------------------------------------------

def _input_bytes(flags: dict, stdin_bytes):
    """The --input body, read once: stdin as given to the guard, or the file."""
    if "input" not in flags:
        return None
    src = flags["input"][0]
    if src == "-":
        if stdin_bytes is None:
            raise Unplaced("the body comes from stdin, which only exec-gh reads")
        return stdin_bytes
    try:
        with open(src, "rb") as f:
            return f.read()
    except OSError as e:
        raise Unplaced("the --input file %s cannot be read" % src) from e


def plan(argv: list, identity: str, stdin_bytes=None):
    """(results, body): the claim checks a gh command line needs, and the --input body
    the guard read (None without one), which exec-gh hands to gh itself."""
    shape = classify(argv)
    if shape[0] == "pass":
        return [], None
    if shape[0] == "api":
        positional, flags = shape[1], shape[2]
        body = _input_bytes(flags, stdin_bytes)
        method, path, targets = api_targets(positional, flags, body)
        action = "gh api %s %s" % (method, path)
        return [check(repo, identity, action, **where) for repo, where in targets], body
    kind, sub, positional, flags = shape
    repo, number = _target(kind, positional, flags)
    if kind == "pr" and sub == "review" and not ({"approve", "request-changes"} & set(flags)):
        return [], None  # a comment review takes no verdict and moves nothing
    return [check(repo, identity, "gh %s %s" % (kind, sub), number=number)], None


def run_gh(argv: list, identity: str, stdin_bytes=None) -> int:
    try:
        results, _ = plan(argv, identity, stdin_bytes)
    except Unplaced as e:
        return _refuse(argv, e)
    return _verdict(results)


def _refuse(argv: list, why) -> int:
    print("claim guard: gh %s refused: %s. The guard admits only these shapes: %s." % (
        " ".join(argv[:2]), why, ALLOWED_SHAPES), file=sys.stderr)
    return 1


def _wants_stdin(argv: list) -> bool:
    try:
        shape = classify(argv)
    except Unplaced:
        return False
    return shape[0] == "api" and shape[2].get("input") == ["-"]


def _exec_with_stdin(real: str, argv: list, body: bytes) -> None:
    """Exec REAL with BODY on its stdin through a pipe: a forked writer feeds the pipe,
    so a body of any size reaches gh and no file holds it."""
    r, w = os.pipe()
    if os.fork() == 0:
        os.close(r)
        data = body
        try:
            while data:
                data = data[os.write(w, data):]
        except OSError:
            # Only gh closing its end fails a write; it then sees a short body and
            # fails itself, since nothing it reads past this point is JSON it can send.
            os._exit(1)
        os._exit(0)
    os.close(w)
    os.dup2(r, 0)
    os.close(r)
    os.execv(real, [real, *argv])  # noqa: S606 -- see exec_gh


def exec_gh(real: str, argv: list, identity: str) -> int:
    """Check a gh command line, then run REAL with it. An --input body (stdin or a
    file) is read once, checked, and piped to gh as `--input -` from those bytes."""
    stdin_bytes = sys.stdin.buffer.read() if _wants_stdin(argv) else None
    try:
        results, body = plan(argv, identity, stdin_bytes)
    except Unplaced as e:
        return _refuse(argv, e)
    rc = _verdict(results)
    if rc:
        return rc
    if not os.access(real, os.X_OK):
        print("claim guard: the real gh %s is missing or not executable; gh %s not run" % (
            real, " ".join(argv[:2])), file=sys.stderr)
        return 1
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        if body is not None:
            i = 1 + _value_index(argv[1:], API_FLAGS, "input")  # the --input value, as parsed
            _exec_with_stdin(real, argv[:i] + ["-"] + argv[i + 1:], body)
        # The wrapper's own gh, by absolute path, with the caller's argv: exec, not a shell.
        os.execv(real, [real, *argv])  # noqa: S606
    except OSError as e:
        print("claim guard: gh %s could not run: %s" % (" ".join(argv[:2]), e), file=sys.stderr)
        return 1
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
