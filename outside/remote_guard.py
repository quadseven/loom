import re


def repo_of(url: str) -> str | None:
    if not url:
        return None

    patterns = [
        r'^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$',
        r'^git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$',
        r'^ssh://git@github\.com/([^/]+)/([^/]+?)(?:\.git)?$',
    ]

    for pattern in patterns:
        match = re.match(pattern, url)
        if match:
            owner, name = match.groups()
            if owner and name:
                return f"{owner.lower()}/{name.lower()}"
    return None


def allowed(url: str, repos: list[str]) -> bool:
    repo = repo_of(url)
    if repo is None:
        return False
    allowed_repos = [r.lower() for r in repos]
    return repo in allowed_repos