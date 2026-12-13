"""Guard for the git remote a lane may push to."""

from __future__ import annotations

import re

_REPO_RE = re.compile(
    r"^(?:"
    r"https://github\.com/"
    r"|git@github\.com:"
    r"|ssh://git@github\.com/"
    r")"
    r"([^/]+)/([^/]+?)(?:\.git)?/?$"
)


def repo_of(url: str) -> str | None:
    match = _REPO_RE.fullmatch((url or "").strip())
    if not match:
        return None
    owner, name = match.group(1), match.group(2)
    if not owner or not name:
        return None
    return "%s/%s" % (owner.lower(), name.lower())


def allowed(url: str, repos: list[str]) -> bool:
    found = repo_of(url)
    if found is None:
        return False
    targets = {str(repo).lower() for repo in (repos or [])}
    return found in targets
