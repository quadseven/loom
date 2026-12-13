import fnmatch


def is_unsafe(path: str) -> bool:
    if not path:
        return True
    if path.startswith("/"):
        return True
    parts = path.split("/")
    if ".." in parts:
        return True
    return False


def disallowed(changed: list[str], allowed: list[str]) -> list[str]:
    if not allowed:
        return list(changed)
    result = []
    for path in changed:
        if is_unsafe(path):
            result.append(path)
            continue
        matched = False
        for pattern in allowed:
            if fnmatch.fnmatchcase(path, pattern):
                matched = True
                break
        if not matched:
            result.append(path)
    return result