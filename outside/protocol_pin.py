"""Pin an outside project's protocol file to a SHA-256.

`check` tells a lane whether an outside project's protocol file is the
version it pinned. The sums file holds lines of
`<64 hex digits><separator><file name>`, the format `sha256sum` writes:
the separator is two spaces, or a space and `*` for binary mode, and the
`*` is not part of the name.

Returns one code, checked in this order:

- `sums-missing`: no line in `sums_text` names `name` exactly.
- `sums-mismatch`: the SHA-256 of `text` differs from that line's hash.
- `version-changed`: the hash matches the sums line but not `pinned_sha256`.
- `ok`: otherwise.

Hashes compare case-insensitively. Standard library only (`hashlib`); no
network and no file reads.
"""

import hashlib


def check(text, sums_text, pinned_sha256, name="protocol.txt"):
    actual = hashlib.sha256(text).hexdigest()
    line_hash = None
    for line in sums_text.splitlines():
        line = line.rstrip("\n")
        if len(line) < 66:
            continue
        h = line[:64]
        sep = line[64:66]
        if sep not in ("  ", " *"):
            continue
        line_name = line[66:]
        if line_name == name:
            line_hash = h
            break
    if line_hash is None:
        return "sums-missing"
    if line_hash.lower() != actual.lower():
        return "sums-mismatch"
    if line_hash.lower() != pinned_sha256.lower():
        return "version-changed"
    return "ok"
