import hashlib


def check(text: bytes, sums_text: str, pinned_sha256: str, name: str = "protocol.txt") -> str:
    text_hash = hashlib.sha256(text).hexdigest().lower()
    pinned_hash = pinned_sha256.lower()

    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        line_hash = parts[0].lower()
        line_name = " ".join(parts[1:])
        if line_name.startswith("*"):
            line_name = line_name[1:]
        if line_name == name:
            if text_hash != line_hash:
                return "sums-mismatch"
            if text_hash != pinned_hash:
                return "version-changed"
            return "ok"

    return "sums-missing"