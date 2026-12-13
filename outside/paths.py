import fnmatch
import os

def is_unsafe(path: str) -> bool:
    if not path:
        return True
    if path.startswith("/"):
        return True
    if ".." in path.split("/"):
        return True
    return False

def disallowed(changed: list[str], allowed: list[str]) -> list[str]:
    res = []
    for path in changed:
        if is_unsafe(path):
            res.append(path)
            continue
        
        match_found = False
        for pattern in allowed:
            if fnmatch.fnmatchcase(path, pattern):
                match_found = True
                break
        
        if not match_found:
            res.append(path)
            
    return res
