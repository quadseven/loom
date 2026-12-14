"""Guard a lane's git remote against the two repositories it may push to.

`repo_of` extracts `owner/name` (lowercased) from a GitHub remote URL in one
of three forms, each with or without a trailing `.git` and trailing `/`:

    https://github.com/owner/name
    git@github.com:owner/name
    ssh://git@github.com/owner/name

Anything else returns None: another host, a host that only starts with
`github.com`, plain `http`, extra path segments, or an empty owner or name.

`allowed` is true only when `repo_of(url)` is not None and equals one of
`repos`, compared in lowercase.

Standard library only.
"""

from __future__ import annotations

import re

_REMOTE_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([^/\s]+)/([^/\s]+)/?\Z"
)


def repo_of(url: str) -> str | None:
    """Return `owner/name` lowercased for a GitHub remote, or None."""
    match = _REMOTE_RE.match(url)
    if match is None:
        return None
    owner, repo = match.group(1), match.group(2)
    repo = repo.removesuffix(".git")
    if not repo:
        return None
    return f"{owner}/{repo}".lower()


def allowed(url: str, repos: list[str]) -> bool:
    """True only when the URL's repo is one of the allowed repos (lowercased)."""
    found = repo_of(url)
    if found is None:
        return False
    return any(found == r.lower() for r in repos)
