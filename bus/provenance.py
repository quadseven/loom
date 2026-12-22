"""The provenance block every post the bus makes carries.

Every lane, the brain and the station write to GitHub as one App, so a post
does not say which engine or model produced it. This module builds one block
for the end of a post: a visible line, `Posted by: <identity>, engine <e>,
model <m>, lane <l>, run <r>`, and a machine-readable
`<!-- loom:provenance {...} -->` comment with the same five fields.

The block goes on in one place, GitHub.rest (bus/github.py), so a post path
cannot forget it. A field nobody knows is written as `unknown` in the
comment, never guessed, and is left out of the visible line (loom#3988). A
value is one short token of letters, digits and `._:@[]+-`; any other value
(a path, a URL, a host, a sentence, a secret that wandered in) is treated
as unknown, because loom posts into public repos.

A post no model produced says so, set by the caller that knows, not guessed
here: engine `deterministic` (the station) reads `deterministic` in the
visible line, engine `none` reads `no engine`, and model `none` reads
`no model`. The station's posts read
`Posted by: <app>, deterministic, no model, lane station, run pass-<UTC>`.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Mapping, Optional

UNKNOWN = "unknown"
NONE = "none"
DETERMINISTIC = "deterministic"
FIELDS = ("identity", "engine", "model", "lane", "run")
# What the environment supplies when the client was not told.
ENV = {"engine": "LOOM_ENGINE", "model": "LOOM_MODEL", "lane": "LOOM_LANE",
       "run": "LOOM_RUN_ID", "identity": "LOOM_APP_SLUG"}
MARKER = "loom:provenance"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@\[\]+-]{0,79}")
_LINE = r"Posted by: [^\n]*\n<!-- loom:provenance \{[^\n]*\} -->"
# The block as stamp() leaves it: before the trailing marker lines when there
# are some (readers look for their markers last), else at the very end.
_BEFORE_MARKERS = re.compile(r"%s\n(?=(?:[ \t]*\n)*[ \t]*<!--)" % _LINE)
_AT_END = re.compile(r"(?:\n\n|\A)%s(\n?)\Z" % _LINE)
_MARKER_LINE = re.compile(r"^\s*<!--.*-->\s*$")
_COMMENT = re.compile(r"<!-- loom:provenance (\{[^\n]*\}) -->")


_HOSTLIKE = re.compile(r"(?i)(?:\.[a-z0-9-]+){2,}$|\.(?:com|net|org|io|dev|lol|local|lan|internal|example|home|cluster|svc)$")


def clean(value: Any) -> str:
    """One safe token, else `unknown`."""
    text = str(value if value is not None else "").strip()
    if _TOKEN.fullmatch(text) and not _looks_secret(text) and not _HOSTLIKE.search(text):
        return text
    return UNKNOWN


def _looks_secret(text: str) -> bool:
    return bool(re.match(r"(?i)(gh[pousr]_|github_pat_|sk-|xox[a-z]-|eyJ)", text))


def fields(known: Optional[Mapping[str, Any]] = None,
           env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The five fields: what the caller knows, else the environment, else
    `unknown`."""
    env = os.environ if env is None else env
    known = known or {}
    out = {}
    for name in FIELDS:
        value = known.get(name) or env.get(ENV[name]) or ""
        out[name] = clean(value) if str(value).strip() else UNKNOWN
    return out


def block(known: Optional[Mapping[str, Any]] = None,
          env: Optional[Mapping[str, str]] = None) -> str:
    """The block text: the visible line, then the machine-readable comment."""
    f = fields(known, env)
    return "%s\n<!-- %s %s -->" % (_visible(f), MARKER, json.dumps(f, separators=(",", ":"), sort_keys=True))


def _visible(f: Mapping[str, str]) -> str:
    """`Posted by: <identity>, engine <e>, model <m>, lane <l>, run <r>`, with
    each unknown field left out and a post no model produced said in words."""
    parts = []
    if f["identity"] != UNKNOWN:
        parts.append(f["identity"])
    engine, model = f["engine"], f["model"]
    if engine == DETERMINISTIC:
        parts.append(DETERMINISTIC)
    elif engine == NONE:
        parts.append("no engine")
    elif engine != UNKNOWN:
        parts.append("engine " + engine)
    if model == NONE:
        parts.append("no model")
    elif model != UNKNOWN:
        parts.append("model " + model)
    for name in ("lane", "run"):
        if f[name] != UNKNOWN:
            parts.append("%s %s" % (name, f[name]))
    # Only loom stamps this line: with nothing known it still names its writer.
    return "Posted by: " + (", ".join(parts) or "loom")


def parse(text: str) -> Optional[Dict[str, str]]:
    """The fields of the last provenance comment in `text`, else None."""
    found = _COMMENT.findall(str(text or ""))
    if not found:
        return None
    try:
        data = json.loads(found[-1])
    except ValueError:
        return None
    return {n: clean(data.get(n)) for n in FIELDS} if isinstance(data, dict) else None


def has(text: Any) -> bool:
    return bool(_COMMENT.search(str(text or "")))


def strip(text: Any) -> str:
    """The text without its provenance block, for a check that asks whether a
    post already says something: the block differs by run, the words do not.
    Exactly undoes stamp(); text with no block is returned as it came."""
    out = str(text or "").replace("\r\n", "\n")
    while True:
        cut = _AT_END.search(out)
        if cut:
            out = out[:cut.start()] + cut.group(1)
            continue
        cut = _BEFORE_MARKERS.search(out)
        if not cut:
            return out
        out = out[:cut.start()] + out[cut.end():]


def stamp(body: str, known: Optional[Mapping[str, Any]] = None,
          env: Optional[Mapping[str, str]] = None) -> str:
    """`body` with exactly one provenance block: after the text and before
    any marker lines the body ends with, so a reader that looks for its marker
    on the last lines still finds it. A block already there (an edited or
    re-sent body) is replaced, so the newest fields win."""
    whole = strip(body)
    newline = "\n" if whole.endswith("\n") else ""
    lines = whole.rstrip().split("\n") if whole.strip() else []
    cut = len(lines)
    while cut > 0 and _MARKER_LINE.match(lines[cut - 1]):
        cut -= 1
    if cut == len(lines):
        head = "\n".join(lines)
        return (head + "\n\n" if head else "") + block(known, env) + newline
    # Markers follow: keep the blank lines the caller put between text and markers.
    i = cut - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    gap = "\n" * (cut - 1 - i)
    head = "\n".join(lines[:i + 1])
    return (head + "\n" if head else "") + gap + block(known, env) + "\n" + "\n".join(lines[cut:]) + newline


def line(known: Optional[Mapping[str, Any]] = None,
         env: Optional[Mapping[str, str]] = None) -> str:
    """The visible line alone, for a channel with no HTML comments (Discord)."""
    return _visible(fields(known, env))


def chat(content: str, known: Optional[Mapping[str, Any]] = None,
         env: Optional[Mapping[str, str]] = None, limit: int = 2000) -> str:
    """A chat message with the visible line last, the message cut to leave it
    room. A trailing `Posted by:` line the text brings is removed first, so
    the line that ends the message is always the real one, never a forged one."""
    tail = "\n" + line(known, env)
    text = str(content or "")
    while True:
        cut = re.search(r"\n?Posted by: [^\n]*\Z", text)
        if not cut:
            break
        text = text[:cut.start()]
    return text[:max(0, limit - len(tail))].rstrip() + tail


def unstamped(data: Any) -> Any:
    """`data`, a parsed GitHub answer, with the provenance block taken off
    every "body" text and the parsed fields kept beside it as "provenance".
    Every reader compares posted text with text it is about to post (is this
    note already there, did the journal change); the block differs by run, so
    readers see the words as they always did. Nothing is copied unless a body
    holds a block, and the caller's data is never changed."""
    if isinstance(data, list):
        changed = [unstamped(item) for item in data]
        return changed if any(a is not b for a, b in zip(changed, data, strict=True)) else data
    if not isinstance(data, dict):
        return data
    out = data
    for key, value in data.items():
        if key == "body" and isinstance(value, str) and MARKER in value and has(value):
            fields_ = parse(value)
            if out is data:
                out = dict(data)
            out[key] = strip(value)
            if fields_ is not None:
                out["provenance"] = fields_
        elif isinstance(value, (dict, list)):
            inner = unstamped(value)
            if inner is not value:
                if out is data:
                    out = dict(data)
                out[key] = inner
    return out
