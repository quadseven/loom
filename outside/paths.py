"""Check a commit's changed paths against a task kind's allowed patterns.

A path is allowed only when it is safe (relative, non-empty, no traversal)
and matches at least one of the glob patterns. Matching is case-sensitive
and ``*`` matches any characters, including path separators.
"""

import fnmatch


def _is_safe(path):
    if not path:
        return False
    if path.startswith("/"):
        return False
    if ".." in path.split("/"):
        return False
    return True


def disallowed(paths, patterns):
    """Return the paths that are not allowed by any pattern.

    Arguments:
        paths: iterable of changed paths to check.
        patterns: iterable of glob patterns that a path must match to be
            allowed. An empty pattern list disallows every safe path.

    Returns:
        A list, in input order, of the paths that are disallowed.
    """
    result = []
    for path in paths:
        if not _is_safe(path):
            result.append(path)
            continue
        if not any(fnmatch.fnmatchcase(path, pat) for pat in patterns):
            result.append(path)
    return result
