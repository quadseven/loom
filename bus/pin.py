"""Keep configured deployment pins in reviewable pull requests."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from typing import Callable
from urllib.parse import quote, urlsplit

from .github import GitHub, GitHubError, auth_from_env, token_from_env
from .home_repo import home_repo
from .hunt_plan import problems

SHA = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# The part of Loom a pin target deploys: a merge that changes nothing under
# it opens no pin pull request. A target may name its own with "watch".
DEFAULT_WATCH = "dashboard/"
# GitHub's compare lists at most this many files; a full list may hide more.
COMPARE_FILES_MAX = 300
PIN_LABEL = "pin-bump"
# This module opens and updates pin PRs; a reviewer or normal target-repo
# review automation merges them. The station observes that merge in ship_pins.


def targets(value: str) -> list[dict[str, str]]:
    """Read the private JSON array installed in the station plist."""
    data = json.loads(value)
    if not isinstance(data, list):
        raise ValueError("LOOM_PIN_TARGETS must be a JSON array")
    for item in data:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str)
                for key in ("repo", "path", "revision_var", "sha256_var")):
            raise ValueError("each pin target needs repo, path, revision_var and sha256_var")
        if not REPO.fullmatch(item["repo"]) or not item["path"] or item["path"].startswith("/") \
                or ".." in item["path"].split("/") or not VAR.fullmatch(item["revision_var"]) \
                or not VAR.fullmatch(item["sha256_var"]):
            raise ValueError("invalid pin target")
        watch = item.get("watch", DEFAULT_WATCH)
        watches = [watch] if isinstance(watch, str) else watch
        if not isinstance(watches, list) or not watches \
                or not all(isinstance(one, str) and one and not one.startswith("/")
                           and ".." not in one.split("/") for one in watches):
            raise ValueError("a pin target's watch must be a relative path prefix")
    return data


def download(url: str) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "codeload.github.com":
        raise ValueError("tarball URL must use GitHub codeload over HTTPS")
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
        return response.read()


def archive_hash(source: str, revision: str, fetch: Callable[[str], bytes]) -> str:
    url = "https://codeload.github.com/%s/tar.gz/%s" % (source, revision)
    first = hashlib.sha256(fetch(url)).hexdigest()
    second = hashlib.sha256(fetch(url)).hexdigest()
    if first != second:
        raise ValueError("tarball downloads differ for %s" % revision[:12])
    return first


def content(gh: GitHub, repo: str, path: str, ref: str = "") -> tuple[str, str]:
    endpoint = "/repos/%s/contents/%s" % (repo, quote(path, safe="/"))
    if ref:
        endpoint += "?ref=" + quote(ref, safe="")
    data = gh.rest("GET", endpoint).data
    if not isinstance(data, dict) or not isinstance(data.get("content"), str):
        raise ValueError("pin target is not a regular file: %s" % path)
    return base64.b64decode(data["content"]).decode("utf-8"), str(data["sha"])


def value(text: str, name: str) -> str:
    matches = re.findall(r"^" + re.escape(name) + r"=['\"]?([^'\"\s]+)['\"]?\s*$", text, re.M)
    if len(matches) != 1:
        raise ValueError("pin variable %s must appear exactly once" % name)
    return matches[0]


def replace(text: str, name: str, new: str) -> str:
    value(text, name)
    return re.sub(r"^(" + re.escape(name) + r"=).*?$", lambda m: m[1] + '"' + new + '"',
                  text, count=1, flags=re.M)


def compare(gh: GitHub, source: str, old: str, revision: str) -> dict:
    """GitHub's comparison of the pinned revision with the new one; empty
    when the pin names no commit to compare with."""
    if not SHA.fullmatch(old):
        return {}
    data = gh.rest("GET", "/repos/%s/compare/%s...%s" % (source, old, revision)).data
    return data if isinstance(data, dict) else {}


def touches(compared: dict, watch: str | list[str]) -> bool:
    """Whether the comparison changes a file under a watched prefix. The
    watch is one relative path prefix or a list of them, and any listed
    prefix matching counts. A comparison that cannot say (no file list, or
    GitHub's full list of COMPARE_FILES_MAX that may hide more) counts as a
    change."""
    watches = [watch] if isinstance(watch, str) else list(watch)
    files = compared.get("files")
    if not isinstance(files, list) or len(files) >= COMPARE_FILES_MAX:
        return True
    for watch_one in watches:
        prefix = watch_one if watch_one.endswith("/") else watch_one + "/"
        for item in files:
            if not isinstance(item, dict):
                continue
            for name in (item.get("filename"), item.get("previous_filename")):
                if isinstance(name, str) and (name.startswith(prefix)
                                              or name == watch_one.rstrip("/")):
                    return True
    return False


def merged_titles(gh: GitHub, source: str, old: str, revision: str,
                  compared: dict | None = None) -> list[str]:
    if not SHA.fullmatch(old):
        return []
    if compared is None:
        compared = compare(gh, source, old, revision)
    titles = []
    for commit in compared.get("commits", []):
        sha = commit["sha"]
        pulls = gh.rest("GET", "/repos/%s/commits/%s/pulls" % (source, sha)).data or []
        titles.extend(pr["title"] for pr in pulls if pr.get("merged_at") and pr["title"] not in titles)
    return titles


def body(source: str, revision: str, titles: list[str], digest: str = "",
         watched: str = "dashboard/") -> str:
    lines = "\n".join("- %s" % title for title in titles) or "- No merged pull request title was returned."
    checksum = (" (sha256 `%s`, the same from two downloads)" % digest) if digest else ""
    result = ("## Why\nThe pin's deployment needs a reviewed pin for the latest "
              "green Loom revision that changes a watched path (%s).\n\n## Summary\nUpdate the "
              "Loom revision to `%s` and its verified tarball checksum%s.\n\n"
              "## Merged Loom pull requests\n%s\n\n"
              "## Acceptance criteria\n- [ ] The pin names revision `%s`.\n"
              "- [ ] The tarball checksum matches two independent downloads.\n"
              "- [ ] The pin's deployment is reviewed before merge.\n\n"
              "Size: S\n\n## Out of scope\n- Merging or deploying this pull request.\n"
              % (watched, revision, checksum, lines, revision))
    if problems(result):
        raise ValueError("generated pin pull request body fails the Hunt Plan")
    return result


READY_CONCLUSIONS = ("success", "neutral", "skipped")
ELDER_CHECK = "Grug - Elder"


def _checks_running(gh: GitHub, repo: str, active: dict | None) -> bool:
    head = active.get("head", {}) if active else {}
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return False
    data = gh.rest("GET", "/repos/%s/commits/%s/check-runs" % (repo, sha)).data
    runs = data.get("check_runs", []) if isinstance(data, dict) else []
    return any(run.get("status") != "completed" for run in runs if isinstance(run, dict))


def _ready_pull(gh: GitHub, repo: str, active: dict | None) -> bool:
    """An open pin pull request that can merge as it is: clean, with check runs
    that all finished well and a passing Elder review. Rebuilding it for a
    newer revision would restart its checks and its review."""
    if not active or active.get("mergeable_state") != "clean":
        return False
    head = active.get("head", {})
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return False
    data = gh.rest("GET", "/repos/%s/commits/%s/check-runs" % (repo, sha)).data
    runs = [run for run in (data.get("check_runs", []) if isinstance(data, dict) else [])
            if isinstance(run, dict)]
    if not runs or any(run.get("status") != "completed"
                       or run.get("conclusion") not in READY_CONCLUSIONS for run in runs):
        return False
    return any(run.get("name") == ELDER_CHECK and run.get("conclusion") == "success"
               for run in runs)


def _pin_commit(gh: GitHub, repo: str, base_sha: str, path: str, text: str,
                message: str) -> str:
    base_commit = gh.rest("GET", "/repos/%s/git/commits/%s" % (repo, base_sha)).data
    blob = gh.rest("POST", "/repos/%s/git/blobs" % repo,
                   {"content": text, "encoding": "utf-8"}).data
    tree = gh.rest("POST", "/repos/%s/git/trees" % repo,
                   {"base_tree": base_commit["tree"]["sha"],
                    "tree": [{"path": path, "mode": "100644", "type": "blob",
                              "sha": blob["sha"]}]}).data
    commit = gh.rest("POST", "/repos/%s/git/commits" % repo,
                     {"message": message, "tree": tree["sha"],
                      "parents": [base_sha]}).data
    return commit["sha"]


def pin_one(gh: GitHub, source: str, revision: str, spec: dict[str, str],
            get_digest: Callable[[], str], log: Callable[[str], None]) -> None:
    repo, path = spec["repo"], spec["path"]
    branch = "loom/pin-" + hashlib.sha256(path.encode()).hexdigest()[:12]
    base = gh.rest("GET", "/repos/%s" % repo).data["default_branch"]
    old_text, _ = content(gh, repo, path)
    old = value(old_text, spec["revision_var"])
    pulls = gh.paginate("/repos/%s/pulls?state=open&per_page=100" % repo)
    active = next((pr for pr in pulls if pr.get("head", {}).get("ref") == branch), None)
    ref = gh.rest("GET", "/repos/%s/git/ref/heads/%s" % (repo, quote(branch, safe="")),
                  ok=(404,))
    exists = ref.status != 404
    current_text, file_sha = content(gh, repo, path, branch) if exists else (old_text, "")
    current = value(current_text, spec["revision_var"])
    mergeable_state = active.get("mergeable_state") if active else None
    if current == revision and mergeable_state in (None, "clean"):
        return
    if _checks_running(gh, repo, active):
        log("pin: waiting for checks on %s" % repo)
        return
    if _ready_pull(gh, repo, active):
        log("pin: %s: pull request #%s is ready at %s; newer revision %s waits for the "
            "next pin" % (repo, active["number"], current[:12], revision[:12]))
        return
    watch = spec.get("watch", DEFAULT_WATCH)
    watched = watch if isinstance(watch, str) else ", ".join(watch)
    compared = compare(gh, source, old, revision)
    if compared and not touches(compared, watch):
        log("pin: %s: nothing under %s changed since %s; no pin pull request"
            % (repo, watched, old[:12]))
        return
    digest = get_digest()
    # Rebuild the pin branch from the default branch's head on every update so
    # its pull request never goes dirty when the default branch moves. The pin
    # file is computed from the default branch's text, not the branch's.
    head = gh.rest("GET", "/repos/%s/git/ref/heads/%s" % (repo, quote(base, safe=""))).data
    updated = replace(replace(old_text, spec["revision_var"], revision),
                      spec["sha256_var"], digest)
    title = "Pin Loom to %s" % revision[:12]
    plan = body(source, revision, merged_titles(gh, source, old, revision, compared), digest,
                watched)
    commit_sha = _pin_commit(gh, repo, head["object"]["sha"], path, updated, title)
    if exists:
        # Build the complete commit before moving the ref, so the branch never
        # briefly equals its base and GitHub cannot close the pull request.
        gh.rest("PATCH", "/repos/%s/git/refs/heads/%s" % (repo, quote(branch, safe="")),
                {"sha": commit_sha, "force": True})
    else:
        gh.rest("POST", "/repos/%s/git/refs" % repo,
                {"ref": "refs/heads/" + branch, "sha": commit_sha})
    if active:
        gh.rest("PATCH", "/repos/%s/pulls/%s" % (repo, active["number"]),
                {"title": title, "body": plan})
        log("pin: updated pull request for %s" % repo)
    else:
        made = gh.rest("POST", "/repos/%s/pulls" % repo,
                       {"title": title, "head": branch, "base": base, "body": plan}).data or {}
        log("pin: opened pull request for %s" % repo)
        if made.get("number"):
            try:
                gh.rest("POST", "/repos/%s/issues/%s/labels" % (repo, made["number"]),
                        {"labels": [PIN_LABEL]})
            except GitHubError as exc:
                log("pin: could not label the pull request for %s: %s" % (repo, exc))


def run(gh: GitHub, source: str, revision: str, check: str,
        specs: list[dict[str, str]], fetch: Callable[[str], bytes] = download,
        log: Callable[[str], None] = print) -> None:
    if not REPO.fullmatch(source) or not SHA.fullmatch(revision):
        raise ValueError("source and revision must name a GitHub repo and commit")
    verdict = gh.rest("GET", "/repos/%s/commits/%s/check-runs?check_name=%s" %
                      (source, revision, quote(check, safe=""))).data or {}
    runs = verdict.get("check_runs") or []
    if not runs or any(item.get("conclusion") != "success" for item in runs):
        log("pin: CI has not passed for %s" % revision[:12])
        return
    digest = None

    def verified_digest() -> str:
        nonlocal digest
        if digest is None:
            digest = archive_hash(source, revision, fetch)
        return digest

    for spec in specs:
        try:
            pin_one(gh, source, revision, spec, verified_digest, log)
        except ValueError as exc:
            log("pin: %s: %s" % (spec["repo"], exc))


def _pin_client() -> GitHub:
    """The GitHub client the pin pass uses.

    A personal token (LOOM_GITHUB_TOKEN or GITHUB_TOKEN) wins when one is set:
    the Mac station opens the pin pull request with it. The cluster station
    holds no personal token, so it opens the pin pull request as its own
    GitHub App: the deployment repo's trust gate admits that App for a pull
    request that changes only the pin file (loom#3864). With neither, the
    `gh` login is the last resort, as in token_from_env.
    """
    for name in ("LOOM_GITHUB_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(name, "").strip():
            return GitHub(token_from_env())
    return GitHub(auth_from_env())


def default_head(gh: GitHub, source: str) -> str:
    """The commit at the head of the source repo's default branch, read from
    the API. The pinned cluster pod has no .git to ask locally (loom#3864)."""
    repo_data = gh.rest("GET", "/repos/%s" % source).data
    default_branch = repo_data.get("default_branch") if isinstance(repo_data, dict) else None
    if not isinstance(default_branch, str) or not default_branch:
        raise ValueError("could not read default branch for %s" % source)
    ref = gh.rest("GET", "/repos/%s/git/ref/heads/%s"
                  % (source, quote(default_branch, safe=""))).data
    revision = ref.get("object", {}).get("sha") if isinstance(ref, dict) else None
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise ValueError("could not read default branch head for %s" % source)
    return revision


def main(gh: GitHub | None = None,
         fetch: Callable[[str], bytes] = download) -> int:
    try:
        specs = targets(os.environ["LOOM_PIN_TARGETS"])
        # The pinned pod sets LOOM_STATUS_REPO, not LOOM_SELF_REPO.
        source = home_repo()
        if not source:
            raise ValueError("no source repo: set LOOM_SELF_REPO or LOOM_STATUS_REPO")
        gh = gh or _pin_client()
        if os.environ.get("LOOM_DEPLOY", "1") == "0":
            revision = default_head(gh, source)
        else:
            revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
            state = os.path.join(os.environ.get("LOOM_HOME", os.path.expanduser("~/loom")),
                                  "state", "station", "deployed.json")
            with open(state, encoding="utf-8") as stream:
                if json.load(stream).get("revision") != revision:
                    raise ValueError("checkout is not the recorded deployment")
        run(gh, source, revision,
            os.environ.get("LOOM_DEPLOY_CHECK", "unittest"), specs, fetch)
    except (GitHubError, KeyError, OSError, ValueError) as exc:
        print("pin: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
