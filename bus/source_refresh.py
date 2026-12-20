"""The weekly source refresh pass for business repos (docs/BUSINESS-MODE.md,
section 8).

Once a week the station re-reads every source a business repo's documents
cite, compares each page's sha256 with the hash the previous pass recorded,
and files what went stale: a source that no longer loads or whose page
changed, and a fact in facts.md past its expires date. At most three refresh
tickets open a week, under the repo's current epic; the weekly digest lists
the rest. A dead link or a changed page is a finding, never a base-check
failure: this pass opens tickets and digest lines and holds nothing.

The page reads go through the seam the lanes' fetch broker (#3065) will own;
until it lands the pass reads pages itself under the broker's limits: GET
only, https only, two megabytes at most, no redirects followed.

Everything here is pure logic over text and records; the GitHub reads and
writes live in bus/station.py.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
from collections import namedtuple
from datetime import date
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import naming

MAX_REFRESH_TICKETS = 3
PAGE_LIMIT = 2 * 1024 * 1024
SOURCE_TIMEOUT = 20
READER_USER_AGENT = "loom-station source-refresh"
# The folders a business repo keeps its documents in; the kit's layout.
DOCUMENT_FOLDERS = ("research/", "competitors/", "brand/", "memos/",
                    "plans/", "questions/")
FACTS_PATH = "facts.md"
SOURCE_LEAD = "Refresh a stale source"
FACT_LEAD = "Refresh an expired fact"
MARKER = "<!-- loom:source-refresh v1"

ReadResult = namedtuple("ReadResult", "url ok sha256")
Source = namedtuple("Source", "path source_id url")
Fact = namedtuple("Fact", "text source_id expires")


class Finding(namedtuple("Finding", "kind path source_id url old new expires text")):
    """One stale item: kind is dead, changed (a source) or expired (a fact).
    old and new carry the recorded and fresh page hashes for a change, and
    None otherwise; an expired fact carries its ISO expires date and its
    text. key is stable within a week, so the ledger and the open tickets
    name the same stale item the same way."""

    @property
    def key(self) -> str:
        return "%s|%s|%s" % (self.kind, self.path, self.source_id)

    def as_dict(self) -> Dict[str, Any]:
        return self._asdict()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Finding":
        return cls(**{field: data.get(field) for field in cls._fields})


class Survey(namedtuple("Survey", "findings recorded")):
    """What one weekly pass found, and the recorded hashes to keep: a page
    hash is stored only for a page that loaded, so a dead link keeps its
    last hash and tickets once per change, not once per pass."""


def document_paths(tree: List[Any]) -> List[Tuple[str, str]]:
    """The (path, blob sha) of the Markdown documents in a git tree listing
    that sit in the folders the kit keeps documents in, in path order."""
    found = []
    for entry in tree:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        if (path.endswith(".md") and path.startswith(DOCUMENT_FOLDERS)
                and not path.endswith("/.gitkeep")):
            found.append((path, str(entry.get("sha") or "")))
    return sorted(found)


def _table_columns(header: List[str], wanted: Tuple[str, ...]) -> Optional[Dict[str, int]]:
    """The column index of each wanted name in a table header row, matched
    without case; None when any name is missing."""
    lowered = [cell.strip().lower() for cell in header]
    columns: Dict[str, int] = {}
    for name in wanted:
        if name not in lowered:
            return None
        columns[name] = lowered.index(name)
    return columns


def _table_rows(lines: List[str]) -> List[List[str]]:
    """The table rows in a run of lines, as cell lists, header first; the
    header separator row is dropped."""
    rows: List[List[str]] = []
    for line in lines:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells if cell):
            continue  # the header separator row
        rows.append(cells)
    return rows


def _rows_below(text: str, heading: str) -> List[List[str]]:
    """The Markdown table rows below a `## <heading>` section heading; empty
    when the section holds no table."""
    wanted = heading.strip().lower()
    taken: List[str] = []
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            in_section = stripped.lower() == wanted
            taken = taken if in_section else []
            continue
        if in_section and stripped.startswith("|"):
            taken.append(line)
    return _table_rows(taken)


def _source_id(cell: str) -> str:
    """A source id as the row carries it, with the [S1] brackets off."""
    cell = cell.strip()
    if re.fullmatch(r"\[S[1-9][0-9]*\]", cell):
        return cell[1:-1]
    return cell


def parse_sources(text: str, path: str) -> List[Source]:
    """The sources a document's Sources table cites: (document path, source
    id, url), one per row carrying both an id and an http url."""
    found: List[Source] = []
    rows = _rows_below(text, "## Sources")
    if not rows:
        return found
    columns = _table_columns(rows[0], ("id", "url"))
    if columns is None:
        return found
    widest = max(columns.values())
    for cells in rows[1:]:
        if len(cells) <= widest:
            continue
        source_id = _source_id(cells[columns["id"]])
        url = cells[columns["url"]]
        if re.fullmatch(r"S[1-9][0-9]*", source_id) and url.startswith("http"):
            found.append(Source(path, source_id, url))
    return found


def parse_facts(text: str) -> List[Fact]:
    """The facts a facts.md table lists: (fact, source id, expires date).
    A row without an expires date carries no expiry and is never stale."""
    rows = _table_rows([line for line in text.splitlines()
                        if line.strip().startswith("|")])
    if not rows:
        return []
    columns = _table_columns(rows[0], ("fact", "source", "expires"))
    if columns is None:
        return []
    widest = max(columns.values())
    found: List[Fact] = []
    for cells in rows[1:]:
        if len(cells) <= widest:
            continue
        fact = cells[columns["fact"]].strip()
        source_id = _source_id(cells[columns["source"]])
        expires = cells[columns["expires"]].strip()
        if fact and expires:
            found.append(Fact(fact, source_id, expires))
    return found


def expired_facts(facts: List[Fact], today: date) -> List[Fact]:
    """The facts whose expires date is before today (UTC)."""
    stale: List[Fact] = []
    for fact in facts:
        try:
            expires = date.fromisoformat(fact.expires)
        except ValueError:
            continue
        if expires < today:
            stale.append(fact)
    return stale


def public_host(host: str, port: Optional[int]) -> bool:
    """True only when every address the host resolves to is a public one.
    A cited URL is text anyone with write access to a document chose, so a
    loopback, private, link-local or metadata address is refused before any
    request leaves the station, the way the fetch broker (#3065) will."""
    try:
        infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError, ValueError):
        return False
    addresses = {info[4][0] for info in infos}
    if not addresses:
        return False
    for address in addresses:
        try:
            ip = ipaddress.ip_address(str(address).split("%", 1)[0])
        except ValueError:
            return False
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if not ip.is_global:
            return False
    return True


def read(url: str, timeout: int = SOURCE_TIMEOUT) -> ReadResult:
    """A page's sha256 through a GET of an https URL on a public host, under
    the broker's limits: no redirects followed, and only the first two
    megabytes hashed. A page past the cap hashes the same while its first
    two megabytes stay the same, so it never re-tickets; a change past the
    cap goes unseen, the broker's limit by design. Any failure, a non-https
    URL or a non-public host included, reads as a dead link, never an
    exception."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return ReadResult(url, False, None)
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    import http.client  # here, not at the top: the station imports this module and fetches nothing
    try:
        if not public_host(parts.hostname, parts.port):
            return ReadResult(url, False, None)
        conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"User-Agent": READER_USER_AGENT})
            answer = conn.getresponse()
            body = answer.read(PAGE_LIMIT)
            status = answer.status
        finally:
            conn.close()
    except (OSError, ValueError):
        return ReadResult(url, False, None)
    if status // 100 != 2:
        return ReadResult(url, False, None)
    return ReadResult(url, True, hashlib.sha256(body).hexdigest())


def survey(sources: List[Source], recorded: Dict[str, Any],
           fetch: Callable[[str], ReadResult], facts_text: str, today: date,
           now: int) -> Survey:
    """One weekly pass over the repo's cited sources and its facts.md: the
    findings in ticket order (dead sources, changed sources, expired facts),
    and the recorded hashes to keep, each stamped with the read time."""
    findings: List[Finding] = []
    updates: Dict[str, Dict[str, Any]] = {}
    for source in sources:
        # A reader reports its own failures as a dead read; one that raises
        # is a fault the pass's caller sees, not a stale source.
        result = fetch(source.url)
        entry = recorded.get(source.url) if isinstance(recorded, dict) else None
        old = entry.get("sha256") if isinstance(entry, dict) else None
        if not result.ok:
            findings.append(Finding("dead", source.path, source.source_id,
                                    source.url, old, None, None, ""))
            updates[source.url] = {"sha256": old, "at": now, "state": "dead"}
        elif old is not None and old != result.sha256:
            findings.append(Finding("changed", source.path, source.source_id,
                                    source.url, old, result.sha256, None, ""))
            updates[source.url] = {"sha256": result.sha256, "at": now,
                                   "state": "changed"}
        else:
            updates[source.url] = {"sha256": result.sha256, "at": now,
                                   "state": "new" if old is None else "same"}
    for fact in expired_facts(parse_facts(facts_text), today):
        findings.append(Finding("expired", FACTS_PATH, fact.source_id, None,
                                None, None, fact.expires, fact.text))
    return Survey(findings, updates)


def ticket_title(finding: Finding) -> str:
    """The generated title: one fixed lead per finding kind, then the detail,
    clipped to the naming rules' 72 characters."""
    if finding.kind == "expired":
        return naming.generated(FACT_LEAD, finding.text)
    return naming.generated(SOURCE_LEAD, "%s %s" % (finding.path, finding.source_id))


def ticket_body(finding: Finding, epic: int) -> str:
    """The refresh ticket's body: Why, What, Acceptance criteria, Size, Out
    of scope, and the machine-readable marker the pass reads back so one
    stale item holds at most one open ticket. It names the document, the
    source id and the old and new page hashes. The fix is a superseding
    document, never an in-place rewrite."""
    if finding.kind == "expired":
        lines = [
            MARKER,
            "kind: expired",
            "document: " + FACTS_PATH,
            "source: " + (finding.source_id or "none"),
            "expires: " + (finding.expires or "none"),
            "text: " + (finding.text or ""),
            "-->",
            "",
            "Part of #%d" % epic,
            "",
            "## Why",
            "",
            "The weekly source pass found a fact in facts.md past its expires "
            "date (%s): \"%s\". Documents and outreach drafts may still rest on "
            "it." % (finding.expires or "an unknown date", finding.text),
            "",
            "## What",
            "",
            "- Re-read the fact's source%s and move the fact to a fresh dated "
            "line with a fresh expires date, or drop the line when the source "
            "no longer supports it." % (" " + finding.source_id
                                        if finding.source_id else ""),
            "",
            "## Acceptance criteria",
            "",
            "- [ ] facts.md carries the fact with a fresh read and expires "
            "date, or the expired line is gone.",
            "- [ ] The prose check passes on the repo.",
            "",
            "## Size", "", "S", "",
            "## Out of scope", "",
            "Facts that have not expired; sources behind a login.",
            ""]
        return "\n".join(lines)
    dead = finding.kind == "dead"
    change = "no longer loads" if dead else "changed since the pass last read it"
    lines = [
        MARKER,
        "kind: " + finding.kind,
        "document: " + finding.path,
        "source: " + finding.source_id,
        "url: " + (finding.url or "none"),
        "old: " + (finding.old or "none"),
        "new: " + (finding.new or "none"),
        "-->",
        "",
        "Part of #%d" % epic,
        "",
        "## Why",
        "",
        "The weekly source pass re-read source %s of %s and found the page %s. "
        "The document rests on it, so its claims need a fresh read." % (
            finding.source_id, finding.path, change),
        "",
        "Recorded page hash: %s. Page hash now: %s." % (
            finding.old or "none (the page did not load)",
            finding.new or "none (the page did not load)"),
        "",
        "## What",
        "",
        "- Re-read source %s (%s) through the fetch broker." % (
            finding.source_id, finding.url),
        "- Write a new dated document that supersedes %s with a fresh Sources "
        "row for %s; the kit's documents are append-only, so nothing is "
        "rewritten in place." % (finding.path, finding.source_id),
        "",
        "## Acceptance criteria",
        "",
        "- [ ] A new document supersedes %s and cites %s with a fresh accessed "
        "date." % (finding.path, finding.source_id),
        "- [ ] %s stays untouched on the default branch." % finding.path,
        "- [ ] The new document passes the prose check and the source check.",
        "",
        "## Size", "", "S", "",
        "## Out of scope", "",
        "Pages that need a login; changes to %s beyond the superseding "
        "document." % finding.path,
        ""]
    return "\n".join(lines)


def refresh_keys(body: str) -> List[str]:
    """The finding keys a ticket body's marker carries, so the pass opens no
    second ticket for a stale item one is already open for."""
    keys: List[str] = []
    for block in re.findall(re.escape(MARKER) + r"\n(.*?)-->", body, re.S):
        fields: Dict[str, str] = {}
        for line in block.splitlines():
            if ":" in line:
                name, value = line.split(":", 1)
                fields.setdefault(name.strip(), value.strip())
        kind = fields.get("kind") or ""
        document = fields.get("document") or ""
        source = fields.get("source") or ""
        if kind and document:
            keys.append("%s|%s|%s" % (kind, document, source))
    return keys


def remainder_lines(findings: List[Finding]) -> Tuple[List[str], List[str]]:
    """The digest lines for stale items no ticket was opened for: the source
    lines and the expired-fact lines. A line names the document, the source
    id and the kind, never a URL."""
    sources: List[str] = []
    facts: List[str] = []
    for finding in findings:
        if finding.kind == "expired":
            facts.append("- %s (%s) expired %s" % (
                finding.text or "a fact", finding.source_id or "no source",
                finding.expires or "an unknown date"))
        else:
            sources.append("- %s %s (%s)" % (finding.path, finding.source_id,
                                             finding.kind))
    return sources, facts
