"""File one investigation per repository for recurring base-check flakes."""
from datetime import datetime, timezone
import json
import re

from bus import base_flakes, closing, text, watch
from bus.github import GitHubError

TRACKER_TITLE = "Base check flaking on main"
TRACKER_MARKER = "<!-- loom:base-flakes v1 -->"
EVIDENCE_MARKER = "<!-- loom:base-flake-alert -->"
DAY = 86400
THRESHOLD = 3
_REF = re.compile(r"\b[A-Za-z0-9_.-]+#[0-9]+\b")
_CHECK_PATH = re.compile(r"(?<!\S)\.github/([A-Za-z0-9_.-]+)(?!\S)")
_WINDOWS_PATH = re.compile(r'(?i)(?:["\'](?:[a-z]:\\|\\\\)[^"\']+["\']|(?:[a-z]:\\|\\\\)\S+)')
_MAC = re.compile(r"(?i)\b[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}\b")
_SCAN_EXCEPTION = re.compile("leak-guard-" + "allow", re.IGNORECASE)


def _row(value, lane=None):
    """Validate the small metadata record independently of check output."""
    if not isinstance(value, dict):
        return None
    identity, at = value.get("id"), value.get("at")
    lane = lane if lane is not None else value.get("lane")
    if (not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity)
            or isinstance(at, bool) or not isinstance(at, (int, float))
            or not 0 < at < 253402300800
            or not isinstance(lane, str) or not re.fullmatch(r"[a-z0-9-]{1,48}", lane)):
        return None
    return {"id": identity, "at": at, "lane": lane}


def _rows(body):
    """Read only our tracker format; never overwrite an unrelated exact-title issue."""
    if not body.startswith(TRACKER_MARKER):
        raise GitHubError("base flake tracker has an unrecognized body; refusing to edit")
    rows = {}
    for raw in re.findall(r"<!-- loom:base-flake (.*?) -->", body):
        try:
            row = _row(json.loads(raw))
        except ValueError:
            row = None
        if row is None:
            raise GitHubError("base flake tracker has an invalid event")
        if row["id"] in rows and rows[row["id"]] != row:
            raise GitHubError("base flake tracker has conflicting event identities")
        rows[row["id"]] = row
    return rows


def _line(row):
    """A readable timestamp/lane line with an id for replay deduplication."""
    stamp = datetime.fromtimestamp(row["at"], timezone.utc).isoformat()
    return "\n- %s | lane: %s <!-- loom:base-flake %s -->" % (
        stamp, row["lane"], json.dumps(row, sort_keys=True))


def _combined(issues, incoming):
    """Union every tracker before any write, preserving original event identities."""
    rows = {}
    for source in [_rows(str(i.get("body") or "")) for i in issues] + [incoming]:
        for identity, row in source.items():
            if identity in rows and rows[identity] != row:
                raise GitHubError("base flake trackers disagree about an event")
            rows[identity] = row
    return rows


# AI-REVIEW 2026-11-18 [deepseek-v4.1-flash] 6965539373 (automated review, PR #3212):
# Validate incoming rows separately to keep publish below the complexity cap.
def _incoming_rows(repo, events, lane, now):
    incoming = {}
    for event in events:
        row = _row(event, lane)
        if (row and event.get("version") == 1 and event.get("repo") == repo
                and now - DAY <= row["at"] <= now):
            if row["id"] in incoming and incoming[row["id"]] != row:
                raise GitHubError("base flake sidecar repeats an id with different evidence")
            incoming[row["id"]] = row
    return incoming


def _safe_line(line, *, command=False):
    line = line.encode("ascii", "replace").decode("ascii")
    line = _WINDOWS_PATH.sub("<path>", line)
    line = _MAC.sub("<device>", line)
    line = _REF.sub("<issue>", line)
    # Keep the standard repository-relative check path in the command.
    parts = _CHECK_PATH.split(line) if command else [line]
    line = " ".join((".github/" if i % 2 else "") + watch.redact(part)
                    for i, part in enumerate(parts)).strip()
    line = _SCAN_EXCEPTION.sub("<redacted>", line.replace("<!--", ""))
    try:
        text.check(line)
    except ValueError:
        return "[line withheld]"
    return line


def _evidence(repo, events, incoming):
    latest = max(incoming.values(), key=lambda row: (row["at"], row["id"]))
    event = next(e for e in events if isinstance(e, dict) and e.get("id") == latest["id"]
                 and e.get("repo") == repo and e.get("at") == latest["at"] and e.get("version") == 1)
    command = _safe_line(str(event.get("command") or ""), command=True) or "[none recorded]"
    excerpt = "\n".join("    " + _safe_line(line) for line in
                        base_flakes.bounded_excerpt(str(event.get("excerpt") or "")).splitlines())
    return (EVIDENCE_MARKER + "\n## Latest flake\nRepository: %s\n\nCheck command\n\n    %s"
            "\n\nFirst-run excerpt\n\n%s" % (repo, command, excerpt or "[none recorded]"))


def _trackers(gh, path, query):
    return [i for i in gh.paginate(path + "?labels=loom:factory&" + query)
            if i.get("title") == TRACKER_TITLE and "pull_request" not in i]


def _last_closed(gh, path, now):
    since = datetime.fromtimestamp(now - DAY, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return max((datetime.fromisoformat(i["closed_at"].replace("Z", "+00:00")).timestamp()
                for i in _trackers(gh, path, "state=closed&since=" + since)
                if (i.get("closed_at") and EVIDENCE_MARKER in str(i.get("body") or ""))),
               default=0)


def publish(gh, repo, events, lane, now):
    """Count one station snapshot and retry from the same sidecars on write failure."""
    incoming = _incoming_rows(repo, events, lane, now)
    if len(incoming) < THRESHOLD:
        return
    path = "/repos/%s/issues" % repo
    issues = sorted(_trackers(gh, path, "state=open"), key=lambda i: int(i["number"]))
    if issues:
        _update_legacy_tracker(gh, repo, issues, events, incoming)
        return
    closed_at = _last_closed(gh, path, now)
    incoming = {key: row for key, row in incoming.items() if row["at"] > closed_at}
    if len(incoming) >= THRESHOLD:
        body = (TRACKER_MARKER + "\n## Why\nThe base check failed, then passed on retry "
                "at least three times in 24 hours.\n\n" + _evidence(repo, events, incoming))
        gh.rest("POST", path, {"title": TRACKER_TITLE, "body": body,
                               "labels": ["loom:factory", "ready-for-agent"]})


def _update_legacy_tracker(gh, repo, issues, events, incoming):
    """Add evidence to an existing tracker, preserving legacy rows and duplicates."""
    canonical = issues[0]
    original = str(canonical.get("body") or "")
    if EVIDENCE_MARKER in original and len(issues) == 1:
        _promote(gh, repo, canonical)
        return
    rows = _combined(issues, incoming)
    existing = _rows(original)
    body = original + "".join(_line(r) for key, r in sorted(rows.items(),
                            key=lambda item: (item[1]["at"], item[0])) if key not in existing)
    if EVIDENCE_MARKER not in original:
        body += "\n\n" + _evidence(repo, events, incoming)
    if len(body.encode("utf-8")) > 60000:
        raise GitHubError("base flake tracker is too large; refusing to truncate evidence")
    if body != original:
        gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, canonical["number"]), {"body": body})
    _promote(gh, repo, canonical)
    for duplicate in issues[1:]:
        note = "Duplicate consolidated into #%d. All event rows were retained there." % canonical["number"]
        closing.close(gh, repo, duplicate["number"], note, "not_planned")


def _promote(gh, repo, canonical):
    """Retry the label if writing it failed after updating a legacy body."""
    path = "/repos/%s/issues/%d" % (repo, canonical["number"])
    names = {x.get("name") if isinstance(x, dict) else x for x in canonical.get("labels", [])}
    if "ready-for-agent" not in names:
        gh.rest("POST", path + "/labels", {"labels": ["ready-for-agent"]})


def read_events(path):
    """Read a bounded sidecar; malformed or oversized evidence is never acknowledged."""
    if not path.exists():
        return []
    if path.is_symlink():
        raise GitHubError("refusing a symlinked base flake sidecar")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise GitHubError("base flake sidecar exceeds the read limit")
    try:
        return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    except ValueError as err:
        raise GitHubError("invalid base flake sidecar") from err
