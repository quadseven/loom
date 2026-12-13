"""Data builders and HTML fragments for the improving and lane views."""
from __future__ import annotations

import html
import re
import os
from bisect import bisect_left
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import quote

from bus import factory, lane_state as lane_states
from bus.friction import clean_text as _clean_text, friction_lines

METRICS_MARKER = "<!-- loom:metrics v1 -->"
JOURNAL_MARKER = "<!-- loom:journal v1 -->"
LANES_MARKER = "<!-- loom:lanes v1 -->"
REMOTE_HEARTBEAT_MARKER = "<!-- loom:remote-heartbeat v1"
REMOTE_HEARTBEAT_RE = re.compile(r"<!-- loom:remote-heartbeat v1\s+([A-Za-z0-9_.-]+)(?:\s+([0-9.]+))?\s*-->")


def parse_remote_heartbeats(comments):
    beats = {}
    for comment in comments or []:
        body = str(comment.get("body") or "") if isinstance(comment, dict) else str(comment or "")
        match = REMOTE_HEARTBEAT_RE.search(body)
        if match:
            lane = match.group(1).strip()
            ts = match.group(2) if match.group(2) else ""
            beats[lane] = {
                "lane": lane,
                "available": True,
                "heartbeat": ts or "heartbeat available",
            }
    return beats
# A lane pull request's footer names its ticket in the runner's form,
# owner.name-N or owner.name-N-rK (bus/tickets.ticket_name), or as
# owner/name#N, at the start of a line. An owner never has a dot, so the
# first dot splits it; a model id is one token.
FOOTER = re.compile(r"^Loom ticket ([A-Za-z0-9-]+)[./]([A-Za-z0-9_.-]+?)(?:#|-)(\d+)(?:-r\d+)?, "
                    r"lane ([A-Za-z0-9_.-]+), model (\S+?)\.(?:\s|$)", re.M)


def footer(text):
    """(repo, number, lane, model) from a lane pull request footer, or None."""
    if not text:
        return None
    raw = text if isinstance(text, str) else str(text)
    if "Loom ticket " not in raw:
        return None
    match = FOOTER.search(raw)
    if not match:
        return None
    owner, name, number, lane, model = match.groups()
    return "%s/%s" % (owner, name), number, lane, model.strip()
NUMBER = re.compile(r"^\d+\. (PASS|FAIL) (.+?): (.*?)(?: \(target (.*?)\))?$", re.M)
REF = re.compile(r"(?:https?://[A-Za-z0-9_.-]+/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")


def _ticket_href(repo: str, number: int) -> str:
    return "/t/%s/%d" % (quote(repo, safe="/"), int(number))


def parse_metrics(comments):
    found = []
    for comment in comments:
        body = str(comment.get("body") or "")
        if body.startswith(METRICS_MARKER):
            date = re.search(r"\n(\d{4}-\d\d-\d\d):", body)
            nums = {name: {"value": value, "passed": passed == "PASS"}
                    for passed, name, value, _ in NUMBER.findall(body)}
            found.append((date.group(1) if date else "", nums))
    return sorted(found, key=lambda row: row[0], reverse=True)


def build_improvements(journals, tickets, metrics_comments):
    """Join journal friction lines to referenced tickets and metric movement."""
    metrics = parse_metrics(metrics_comments)
    latest = metrics[0][1] if metrics else {}
    previous = metrics[1][1] if len(metrics) > 1 else {}
    index = _TicketIndex(tickets)
    newest_first = sorted(journals, key=lambda row: str(row.get("created_at") or ""), reverse=True)
    records, seen = [], {}
    for journal in newest_first:
        for key, record in _journal_records(journal, index, latest, previous):
            # The same friction is often carried from tick to tick: one card
            # per friction, from the newest journal that names it. A ticket
            # briefed from an older journal links that one, so the card
            # keeps the furthest stage any of its journals reached.
            kept = seen.get(key)
            if kept is None:
                seen[key] = record
                records.append(record)
            elif record["stage"] > kept["stage"]:
                kept.update({name: record[name] for name in ("ticket", "state", "moved", "stage")})
    return {"records": records, "latest": latest, "previous": previous,
            "metrics_available": bool(metrics)}


# The journal friction parser (friction_lines) lives in bus/friction.py,
# where the station's friction intake reads it too (loom#792).


def _journal_records(journal, index, latest, previous):
    records = []
    body = str(journal.get("body") or "")
    if not body.startswith(JOURNAL_MARKER):
        return records
    frictions = friction_lines(body)
    if not frictions:
        return records
    body_cache = {}
    for friction in frictions:
        friction_clean = _clean_text(friction)
        ticket = _ticket_for_friction_indexed(journal, friction, friction_clean, body, index, body_cache)
        state = (ticket or {}).get("state") or "not ticketed"
        moved = _moved_metric(ticket, state, latest, previous)
        stage = _improvement_stage(ticket, state, moved)
        records.append((friction_clean, {"friction": friction, "journal": journal, "ticket": ticket,
                                         "state": state, "moved": moved, "stage": stage}))
    return records


def _find_ticket(tickets, refs):
    for repo, number in refs:
        ticket = next((row for row in tickets if row.get("repo") == repo
                       and str(row.get("number")) == number), None)
        if ticket:
            return ticket
    return None


# A ticket names the journal it was noticed in (docs/BRAIN.md, Ticket
# issues): "Noticed in <journal comment link>: "<the Friction line>"".
_NOTICED = re.compile(r"^[ \t>*-]*Noticed in\b[ \t]*:?(.*)$", re.I | re.M)
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)|<?(https?://[^\s>)]+)>?|(\S*issuecomment-\d+)")
_WHY_SECTION = re.compile(r"##\s*Why\s*\n(.*?)(?=\n##|\Z)", re.S | re.I)
_ISSUECOMMENT_ID = re.compile(r"issuecomment-(\w+)")
_REFS_LINE = re.compile(r"Refs\b([^\n]*)")
_URL_SCHEME = re.compile(r"https?://")
_URL_TOKEN = re.compile(_URL_SCHEME.pattern + r"(\S*)")
_WORD_TOKEN = re.compile(r"\w+")


class _TicketIndex:
    """Pre-indexed view of tickets for one build_improvements pass."""

    def __init__(self, tickets):
        self.tickets = list(tickets)
        self.by_ref = {}
        self.by_body_ref = {}
        self.by_comment_id = {}
        self.by_refs_token = {}
        self.by_url = {}
        self.embedded_url_indices = set()
        self.noticed_by_idx = {}
        self.why_entries = []
        self._quote_cache = {}
        for idx, row in enumerate(self.tickets):
            self._index_ticket(idx, row)
        self.sorted_urls = sorted(self.by_url)

    def _index_ticket(self, idx, row):
        self.by_ref.setdefault((row.get("repo"), str(row.get("number"))), row)
        for ref in row.get("refs") or ():
            ref_key = tuple(ref) if isinstance(ref, (list, tuple)) else ref
            self.by_body_ref.setdefault(ref_key, row)
        ticket_body = str(row.get("body") or "")
        self._index_body_links(idx, ticket_body)
        why_match = _WHY_SECTION.search(ticket_body)
        why_clean = _clean_text(why_match.group(1) if why_match else ticket_body)
        if why_clean:
            self.why_entries.append((row, why_clean))

    def _index_body_links(self, idx, ticket_body):
        noticed = _NOTICED.findall(ticket_body)
        if noticed:
            self.noticed_by_idx[idx] = [
                (line, quote_clean, len(quote_clean.split()) < 3)
                for line in noticed
                for quote_clean in (_clean_text(_LINK.sub(" ", line)),)
            ]
        for cid in set(_ISSUECOMMENT_ID.findall(ticket_body)):
            self.by_comment_id.setdefault(cid, []).append(idx)
        for tok in {tok for tail in _REFS_LINE.findall(ticket_body) for tok in _WORD_TOKEN.findall(tail)}:
            self.by_refs_token.setdefault(tok, []).append(idx)
        for match in _URL_TOKEN.finditer(ticket_body):
            self.by_url.setdefault(match[0], set()).add(idx)
            if _URL_SCHEME.search(ticket_body, match.start(1), match.end()):
                # Recheck these tickets for URLs embedded inside a token.
                self.embedded_url_indices.add(idx)

    def find_ticket(self, refs):
        for ref in refs:
            ticket = self.by_ref.get(ref)
            if ticket is not None:
                return ticket
        return None

    def _candidate_indices(self, journal_url, journal_id):
        if journal_url and not _URL_TOKEN.fullmatch(journal_url):
            return range(len(self.tickets))
        if journal_id and not _WORD_TOKEN.fullmatch(journal_id):
            return range(len(self.tickets))
        found = set()
        if journal_url:
            found.update(self.embedded_url_indices)
            # The legacy URL check accepts any suffix that starts with a nondigit.
            end = len(journal_url)
            for pos in range(bisect_left(self.sorted_urls, journal_url), len(self.sorted_urls)):
                token = self.sorted_urls[pos]
                if not token.startswith(journal_url):
                    break
                if len(token) == end or not token[end].isdecimal():
                    found.update(self.by_url[token])
        if journal_id:
            found.update(self.by_comment_id.get(journal_id, ()))
            found.update(self.by_refs_token.get(journal_id, ()))
        return sorted(found)

    def _ticket_matches_journal(self, idx, journal_url, journal_id, friction_clean):
        noticed = [(quote_clean, is_short)
                   for line, quote_clean, is_short in self.noticed_by_idx.get(idx, ())
                   if _names_journal(line, journal_url, journal_id)]
        if noticed:
            return any(is_short or _why_quotes_friction(quote_clean, friction_clean)
                       for quote_clean, is_short in noticed)
        ticket_body = str(self.tickets[idx].get("body") or "")
        if _names_journal(ticket_body, journal_url, journal_id):
            return True
        return bool(journal_id and re.search(r"Refs\b[^\n]*\b" + re.escape(journal_id) + r"\b", ticket_body))

    def ticket_refs_journal(self, journal, friction_clean):
        journal_url = journal.get("html_url") or ""
        journal_id = str(journal.get("id") or "")
        if not journal_url and not journal_id:
            return None
        for idx in self._candidate_indices(journal_url, journal_id):
            if self._ticket_matches_journal(idx, journal_url, journal_id, friction_clean):
                return self.tickets[idx]
        return None

    def ticket_quoting_friction(self, friction_clean):
        if not friction_clean or len(friction_clean) <= 8:
            return None
        if friction_clean in self._quote_cache:
            return self._quote_cache[friction_clean]
        words = [w for w in friction_clean.split() if len(w) > 3]
        has_words = len(words) >= 4
        threshold = len(words) * 0.75
        found = None
        for row, why_clean in self.why_entries:
            if (friction_clean in why_clean or why_clean in friction_clean
                    or (has_words and sum(1 for w in words if w in why_clean) >= threshold)):
                found = row
                break
        self._quote_cache[friction_clean] = found
        return found

    def ticket_for_journal_ids(self, journal):
        if journal.get("repo") and journal.get("issue_number"):
            return self.by_body_ref.get((journal["repo"], str(journal["issue_number"])))
        return None


def _ticket_for_friction_indexed(journal, friction, friction_clean, body, index, body_cache):
    ticket = (index.find_ticket(REF.findall(friction))
              or index.ticket_refs_journal(journal, friction_clean)
              or index.ticket_quoting_friction(friction_clean))
    if ticket is not None:
        return ticket
    if "body_ticket" not in body_cache:
        body_cache["body_ticket"] = (index.find_ticket(REF.findall(body))
                                     or index.ticket_for_journal_ids(journal))
    return body_cache["body_ticket"]


def _names_journal(text, journal_url, journal_id):
    """True when text links the journal: its URL, or its comment id as
    issuecomment-ID, never a longer id that starts with it."""
    return bool((journal_url and re.search(re.escape(journal_url) + r"(?!\d)", text))
                or (journal_id and re.search(r"issuecomment-" + re.escape(journal_id) + r"\b", text)))


def _ticket_refs_journal(tickets, journal, friction=""):
    """The ticket noticed in this journal. A "Noticed in" line naming the
    journal that quotes a friction matches only that friction; one that
    quotes nothing, or a bare link or Refs line, matches the journal."""
    journal_url = journal.get("html_url") or ""
    journal_id = str(journal.get("id") or "")
    friction_clean = _clean_text(friction)
    for row in tickets:
        ticket_body = str(row.get("body") or "")
        noticed = [line for line in _NOTICED.findall(ticket_body)
                   if _names_journal(line, journal_url, journal_id)]
        if noticed:
            quotes = [_clean_text(_LINK.sub(" ", line)) for line in noticed]
            if any(len(quote.split()) < 3 or _why_quotes_friction(quote, friction_clean)
                   for quote in quotes):
                return row
            continue
        if _names_journal(ticket_body, journal_url, journal_id):
            return row
        if journal_id and re.search(r"Refs\b[^\n]*\b" + re.escape(journal_id) + r"\b", ticket_body):
            return row
    return None


def _why_quotes_friction(why_clean, friction_clean):
    if not why_clean:
        return False  # an empty Why is in every string, so it quotes nothing
    if friction_clean in why_clean or why_clean in friction_clean:
        return True
    words = [w for w in friction_clean.split() if len(w) > 3]
    return len(words) >= 4 and sum(1 for w in words if w in why_clean) >= len(words) * 0.75


def _ticket_quoting_friction(tickets, friction):
    friction_clean = _clean_text(friction)
    if not friction_clean or len(friction_clean) <= 8:
        return None
    for row in tickets:
        ticket_body = str(row.get("body") or "")
        why_match = re.search(r"##\s*Why\s*\n(.*?)(?=\n##|\Z)", ticket_body, re.S | re.I)
        why_clean = _clean_text(why_match.group(1) if why_match else ticket_body)
        if _why_quotes_friction(why_clean, friction_clean):
            return row
    return None


def _ticket_for_journal_ids(tickets, journal):
    if journal.get("repo") and journal.get("issue_number"):
        return next((row for row in tickets
                     if (journal["repo"], str(journal["issue_number"])) in row.get("refs", [])), None)
    return None


def _ticket_for_friction(journal, friction, body, tickets):
    return (_find_ticket(tickets, REF.findall(friction))
            or _ticket_refs_journal(tickets, journal, friction)
            or _ticket_quoting_friction(tickets, friction)
            or _find_ticket(tickets, REF.findall(body))
            or _ticket_for_journal_ids(tickets, journal))


def _moved_metric(ticket, state, latest, previous):
    if not ticket or state not in ("shipped", "merged", "verified"):
        return None
    return next((name for name, value in latest.items()
                 if name in previous and value["value"] != previous[name]["value"]), None)


# The loop's four stages, by index: noticed in a journal, ticketed, shipped,
# and moved a factory number.
LOOP_STAGES = (("noticed", "in a tick journal"), ("ticketed", "on loom#30 or grug#1143"),
               ("shipped", "live on the factory"), ("moved", "a factory number changed"))


def _improvement_stage(ticket, state, moved):
    if moved:
        return 3
    if ticket and state in ("shipped", "merged", "verified"):
        return 2
    return 1 if ticket else 0


def _record_pr_footer(pr, parsed, by_ticket_model, by_ticket_run, by_lane):
    key = "%s#%s" % (parsed[0], parsed[1])
    updated = str(pr.get("updated_at") or "")
    if key not in by_ticket_model or updated >= by_ticket_model[key][0]:
        by_ticket_model[key] = (updated, parsed[3])
    opened = str(pr.get("created_at") or updated)
    if key not in by_ticket_run or opened >= by_ticket_run[key][0]:
        by_ticket_run[key] = (opened, parsed[3], pr.get("number"), pr.get("html_url"))
    lane = parsed[2]
    if lane not in by_lane or opened >= by_lane[lane]["time"]:
        by_lane[lane] = {"model": parsed[3], "time": opened}


def _add_scoreboard_pr(tiers, pr, parsed, tickets_by_ref):
    _, _, lane, model = parsed
    ticket = tickets_by_ref.get(parsed[:2])
    raw_tier = (ticket.get("difficulty") if ticket else None) or pr.get("tier") or pr.get("difficulty") or "unknown"
    tier = str(raw_tier).lower()
    if tier not in ("easy", "medium", "hard", "frontier"):
        tier = "unknown"
    counts = tiers.setdefault(tier, {}).setdefault(
        model.strip(), {"merged": 0, "open": 0, "closed": 0, "lane": lane.strip()})
    state = str(pr.get("state") or "open").lower()
    key = "merged" if state == "closed" and pr.get("merged_at") else state
    if key in ("merged", "open", "closed"):
        counts[key] += 1


def summarize_prs(prs, tickets=()):
    """Single-pass extraction of footer_models, footer_runs, newest_lane_models,
    and scoreboard from pull requests and tickets."""
    tickets_by_ref = {(row.get("repo"), str(row.get("number"))): row for row in tickets or ()}
    by_ticket_model = {}
    by_ticket_run = {}
    by_lane = {}
    tiers = {}
    for pr in prs:
        parsed = footer(pr.get("body"))
        if not parsed:
            continue
        _record_pr_footer(pr, parsed, by_ticket_model, by_ticket_run, by_lane)
        _add_scoreboard_pr(tiers, pr, parsed, tickets_by_ref)
    return {key: model for key, (_, model) in by_ticket_model.items()}, by_ticket_run, by_lane, tiers


def parse_pr_footers(prs):
    """Single-pass extraction of footer_models, footer_runs, and newest_lane_models
    from a list of pull requests."""
    models, runs, by_lane, _ = summarize_prs(prs)
    return models, runs, by_lane


def footer_models(prs):
    """Each ticket's model from its newest lane pull request footer, as
    {"owner/name#N": model}: one pass over the pull requests. Matching every
    ticket against every pull request cost 618,472 regex searches, about 5 s
    of CPU, on each page after each refresh (2026-10-15)."""
    return parse_pr_footers(prs)[0]


def footer_runs(prs):
    """Each ticket's newest lane pull request footer as {"owner/name#N":
    (opened_at, model, pull request number, pull request URL)}. The runner
    writes the footer when it opens the pull request and never rewrites it
    on a fix push, so the opening time dates the run that model made."""
    return parse_pr_footers(prs)[1]


def build_scoreboard(pull_requests):
    """Count lane PRs by footer model and difficulty tier."""
    tiers = {}
    for pr in pull_requests:
        parsed = pr.get("_parsed_footer") or footer(pr.get("body"))
        if not parsed:
            continue
        repo, number, lane, model = parsed
        tier = str(pr.get("tier") or pr.get("difficulty") or "unknown").lower()
        if tier not in ("easy", "medium", "hard", "frontier"):
            tier = "unknown"
        counts = tiers.setdefault(tier, {}).setdefault(model.strip(),
            {"merged": 0, "open": 0, "closed": 0, "lane": lane.strip()})
        state = str(pr.get("state") or "open").lower()
        key = "merged" if state == "closed" and pr.get("merged_at") else state
        if key in ("merged", "open", "closed"):
            counts[key] += 1
    return tiers


def _short_ref(repo, number):
    return "%s#%s" % (str(repo).split("/")[-1], number)


def _improvement_card(row):
    esc = html.escape
    ticket = row["ticket"]
    ref = row["journal"].get("html_url") or ""
    journal = '<a href="%s">journal</a>' % esc(ref, True) if ref else "journal"
    ticket_html = ('<a href="%s">%s %s</a>' % (_ticket_href(ticket["repo"], ticket["number"]),
                   esc(_short_ref(ticket["repo"], ticket["number"])), esc(str(ticket.get("title") or "ticket")))
                   if ticket else "not ticketed yet")
    moved = ('<p class="moved good">moved: %s</p>' % esc(row["moved"])) if row["moved"] else ""
    segments = "".join('<span class="%s"></span>' % (
        ("moved" if index == 3 else "done") if index <= row["stage"] else "")
        for index in range(4))
    state = str(row["state"])
    return ('<article class="improvement"><div class="loop-steps">%s</div>'
            '<p class="friction">"%s"</p>'
            '<div class="improvement-meta"><span>%s -&gt; %s</span><span class="state-%s">%s</span></div>%s</article>') % (
        segments, esc(row["friction"]), journal, ticket_html,
        esc(state.replace(" ", "-")), esc(state), moved)


# Each daily number reduced to the value a person reads first, and what it
# counts. The metrics comment line carries every detail; a card shows one.
def _first(pattern, value):
    found = re.search(pattern, value)
    return found.group(1) if found else None


def _flow(value):
    median, over = _first(r"median ([\d.]+h)", value), _first(r"(\d+) PRs? >6h", value)
    return median and (median, "%s PR over 6h" % over if over else "median briefed to merged")


def _spread(value):
    ratio, idle = _first(r"Anthropic (\d+/\d+)", value), _first(r"idle (\d+/\d+)", value)
    if not ratio:
        return None
    used, total = (int(x) for x in ratio.split("/"))
    share = "%d%%" % round(100 * used / total) if total else ratio
    return share, "Anthropic share; idle %s passes" % idle if idle else "Anthropic share"


def _quality(value):
    parts = [p.strip() for p in value.split(";") if p.strip()]
    worst = next((p for p in parts if not p.startswith("0 ")), parts[0] if parts else "")
    number = re.match(r"(\d+)\s+(.*)", worst)
    return (number.group(1), number.group(2)) if number else None


def _visibility(value):
    ages = [float(age) for age in re.findall(r"(-?[\d.]+)h", value)]
    return ("%.1fh" % max(ages), "oldest goal report") if ages else ("missing", "no goal report")


def _counted(pattern, label):
    return lambda value: (lambda n: n and (n, label))(_first(pattern, value))


_SUMMARIES = {
    "Flow": _flow,
    "Throughput": _counted(r"verified (\d+/\d+)", "tickets verified"),
    "Spread": _spread,
    "Escalation": _counted(r"(\d+) tickets? failed twice", "failed twice on one model"),
    "Quality": _quality,
    "Autonomy": _counted(r"(\d+) asks? opened", "asks opened"),
    "Visibility": _visibility,
    "Self-repair": _counted(r"(\d+) un-ticketed", "un-ticketed factory faults"),
    "Generic": _counted(r"(\d+) files?", "files naming one product"),
}


def metric_summary(name, value):
    """(value, what it counts) for one daily number, never the raw line."""
    value = str(value or "")
    summary = _SUMMARIES.get(name)
    found = summary(value) if summary else None
    if found:
        return found
    first = re.match(r"\s*(\S+)", value)
    return (first.group(1)[:24] if first else "missing"), ""


def _factory_card(name, current, old):
    esc = html.escape
    value, counts = metric_summary(name, current["value"])
    if old is None:
        was, direction = "previous value missing", "no earlier day"
    else:
        was = "was %s" % metric_summary(name, old["value"])[0]
        # Better or worse only when the target flips; a number that held its
        # side of the target says so, never "better".
        direction = ("better" if current["passed"] and not old["passed"] else
                     "worse" if old["passed"] and not current["passed"] else
                     "still passing" if current["passed"] else "still failing")
    tone = "good" if current["passed"] else "bad"
    return ('<article class="card factory-card"><span class="metric-val">%s</span>'
            '<strong class="metric-name">%s</strong><span class="metric-counts">%s</span>'
            '<span class="metric-prev %s">%s / %s</span></article>') % (
        esc(value), esc(name), esc(counts), tone, esc(was), esc(direction))


def render_improving(data):
    records = data["records"]
    parts = ['<p class="page-lede">Loom is a goal too (loom#30). Each tick\'s journal notes what slowed '
             'the factory down; the biggest becomes a ticket, and it counts only when a factory number moves.</p>',
             '<div class="loop-stages">']
    for index, (name, sub) in enumerate(LOOP_STAGES):
        count = sum(1 for row in records if row["stage"] >= index)
        parts.append('<div class="loop-stage%s"><span class="loop-count">%d</span><span class="loop-name">%s</span>'
                     '<small>%s</small></div>' % (" moved" if index == 3 else "", count, name, sub))
    parts.append('</div><section><h2 class="label">Noticed to moved</h2><div class="improvement-list">')
    if not records:
        parts.append('<p class="empty-state">No friction lines in the journals yet.</p>')
    parts.extend(_improvement_card(row) for row in records)
    parts.append('</div></section><section><h2 class="label">The nine factory numbers, vs the day before</h2>')
    if not data["metrics_available"]:
        parts.append('<p class="empty-state">Daily metrics are missing: no metrics comment was found.</p>')
    else:
        parts.append('<div class="factory-grid">')
        parts.extend(_factory_card(name, current, data["previous"].get(name))
                     for name, current in data["latest"].items())
        parts.append('</div>')
    parts.append("</section>")
    return "".join(parts)


def format_heartbeat(raw):
    raw = str(raw or "").strip()
    if not raw or raw == "-":
        return "heartbeat missing"
    match = re.search(r"(\d{1,2}:\d{2})(?::\d{2})?Z?", raw)
    if match:
        return "heartbeat %sZ" % match.group(1)
    if raw.startswith("heartbeat "):
        return raw
    return "heartbeat " + raw


def lane_heartbeat(lane):
    at = lane.get("heartbeat")
    return "heartbeat " + at if "state" in lane and at and at != "-" else format_heartbeat(at)


def format_age(dt, now=None):
    if not dt:
        return None
    now = now or datetime.now(timezone.utc)
    if isinstance(dt, (int, float)) and not isinstance(dt, bool):
        dt = datetime.fromtimestamp(dt, timezone.utc)
    elif isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    seconds = max(0, int((now - dt).total_seconds()))
    if seconds < 60:
        return "less than a minute ago"
    minutes = seconds // 60
    if minutes < 60:
        return "%d minute%s ago" % (minutes, "" if minutes == 1 else "s")
    hours = minutes // 60
    if hours < 24:
        return "%d hour%s ago" % (hours, "" if hours == 1 else "s")
    days = hours // 24
    return "%d day%s ago" % (days, "" if days == 1 else "s")


def parse_lane_rows(body):
    return lane_states.published_rows(str(body or ""))


def merge_lane_rows(comments):
    """Lane rows from the newest status comment, plus remote heartbeat lanes."""
    comments = comments or []
    status_comments = [c for c in comments if isinstance(c, dict)
                       and str(c.get("body") or "").startswith(LANES_MARKER)]
    latest = max(status_comments, key=lambda c: str(c.get("created_at") or ""), default=None)
    lane_rows = parse_lane_rows(latest.get("body") if latest else "")
    by_lane = {row["lane"]: row for row in lane_rows}
    for lane_name, remote in parse_remote_heartbeats(comments).items():
        if lane_name not in by_lane:
            lane_rows.append(remote)
            by_lane[lane_name] = remote
        elif "state" not in by_lane[lane_name] and remote.get("available"):
            by_lane[lane_name]["available"] = True
    return lane_rows


# Status words a reader sees, by the card's state class. The classes stay
# busy/free/held (loom.css colors them); the words say what each means.
LANE_STATES = (("held", "Held", "not taking work"),
               ("off", "Off", "not taking work"),
               ("parked", "Parked", "not taking work"),
               ("limited", "Limited", "not taking work"),
               ("busy", "Working", "on a ticket now"),
               ("free", "Ready", "waiting for work"),
               ("serving", "Serving", "accepting work"))
LANE_STATE_WORD = {key: word.lower() for key, word, _ in LANE_STATES}
LANE_STATE_STYLE = {"off": "held", "parked": "held", "limited": "held", "serving": "free"}
LANE_HELD = ("held", "off", "parked", "limited")
TIER_ORDER = ("easy", "medium", "hard", "frontier", "unknown")


def lane_state(lane):
    """The published state, or the display state of an older status row."""
    if "state" in lane:
        return lane["state"]
    if lane.get("ticket"):
        return "busy"
    return "free" if lane.get("available") else "held"


def _lane_order(name):
    """anthropic before anthropic-2 before anthropic-10: by family, then slot."""
    match = re.fullmatch(r"(.*?)-(\d+)", str(name))
    return (match.group(1), int(match.group(2))) if match else (str(name), 1)


def _hold_text(lane):
    reason = str(lane.get("reason") or "").strip()
    return "held with no reason sent" if reason in ("", "no reason", "available") else reason


def _plural(count, word):
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def _lane_card(lane):
    esc = html.escape
    ticket = lane.get("ticket")
    state = lane_state(lane)
    if ticket:
        doing = '<a href="%s">%s %s</a>' % (
            _ticket_href(ticket["repo"], ticket["number"]), esc(_short_ref(ticket["repo"], ticket["number"])),
            esc(str(ticket.get("title") or "ticket")))
        if state in LANE_HELD:
            doing += " / " + esc(_hold_text(lane))
    elif state in LANE_HELD:
        doing = esc(_hold_text(lane))
    elif state == "serving":
        doing = esc(lane["reason"])
    else:
        doing = "waiting for work"
    quota = lane.get("quota")
    if quota is None:
        quota_html = '<span class="quota-label">quota not reported</span>'
    else:
        pct = max(0, min(100, int(quota)))
        quota_html = ('<span class="quota-label">quota %d%% used</span>'
                      '<span class="quota%s" aria-hidden="true"><span style="width:%d%%"></span></span>'
                      ) % (pct, " low" if pct >= 75 else "", pct)
    return ('<article class="card lane-card lane-%s"><div class="lane-head"><i class="lane-dot"></i>'
            '<strong>%s</strong><span class="lane-state">%s</span></div>'
            '<p class="lane-doing">%s</p>'
            '<div class="lane-facts"><span class="lane-model">%s</span>'
            '<span class="lane-beat">%s</span><span class="lane-quota">%s</span></div></article>') % (
        LANE_STATE_STYLE.get(state, state), esc(lane["lane"]), LANE_STATE_WORD[state], doing,
        esc(lane.get("model") or "model not reported"), esc(lane_heartbeat(lane)), quota_html)


def _model_counts(counts):
    return counts["merged"] + counts["open"] + counts["closed"]


def _tier_card(tier, models):
    esc = html.escape
    most = max((_model_counts(c) for c in models.values()), default=0) or 1
    rows = []
    for model, counts in sorted(models.items(), key=lambda item: (-_model_counts(item[1]), item[0])):
        total = _model_counts(counts)
        bars = "".join('<span class="bar-%s" style="width:%.1f%%"></span>' % (key, 100.0 * counts[key] / most)
                       for key in ("merged", "open", "closed"))
        rows.append('<li class="model-row"><div class="model-line"><span class="model-name">%s</span>'
                    '<span class="model-total">%s</span></div>'
                    '<div class="model-line"><span class="lane-model">lane %s</span>'
                    '<span class="model-label">%d merged / %d open / %d closed</span></div>'
                    '<div class="stack" aria-hidden="true">%s</div></li>' % (
                        esc(model), _plural(total, "PR"), esc(counts["lane"]),
                        counts["merged"], counts["open"], counts["closed"], bars))
    total = sum(_model_counts(c) for c in models.values())
    return ('<section class="card tier-card"><div class="tier-head"><h3>%s</h3><span class="machine-fact">%s</span></div>'
            '<ul class="model-list">%s</ul></section>') % (esc(tier.title()), _plural(total, "PR"), "".join(rows))


def _dashboard_zone():
    name = os.environ.get("LOOM_DASHBOARD_TZ", "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def _local_time(stamp):
    moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("timezone required")
    local = moment.astimezone(_dashboard_zone())
    return local.strftime("%Y-%m-%d %H:%M ") + (local.tzname() or "UTC")


def _lane_chip(name, states):
    state = states.get(name)
    word = LANE_STATE_WORD.get(state, "no status")
    return '<li class="lane-chip lane-%s" title="%s"><i class="lane-dot"></i>%s<span class="visually-hidden"> (%s)</span></li>' % (
        LANE_STATE_STYLE.get(state, state or "unknown"), word, html.escape(name), word)


def _factory_tables(states=None):
    """The routing tables from bus.factory, each lane marked with its state now."""
    states = states or {}
    chips = lambda lanes: '<ul class="lane-chips">%s</ul>' % "".join(_lane_chip(name, states) for name in lanes)
    tiers = ['<table class="factory-tiers"><thead><tr><th>Tickets</th><th>Lanes, cheapest first</th></tr></thead><tbody>',
             '<tr class="factory-tier"><th>Every ticket</th><td>%s</td></tr>' % chips(factory.LANE_ORDER),
             "</tbody></table>"]
    ladder = ['<table class="model-ladder"><thead><tr><th>Rung</th><th>Model</th><th>Lanes</th></tr></thead><tbody>']
    for rung, (lanes, model) in enumerate(factory.LADDER, 1):
        ladder.append("<tr><th>%d</th><td>%s</td><td>%s</td></tr>" % (rung, html.escape(model), chips(lanes)))
    ladder.append("</tbody></table>")
    return "".join(tiers + ladder)


def _section(key, title, note, body, fact=""):
    return ('<section class="section lanes-%s" aria-labelledby="lanes-%s-h"><div class="section-head">'
            '<h2 class="label" id="lanes-%s-h">%s</h2>%s</div><p class="section-note">%s</p>%s</section>') % (
        key, key, key, title, '<span class="machine-fact">%s</span>' % fact if fact else "", note, body)


def _lane_summary_tiles(lanes):
    counts = {key: sum(1 for lane in lanes if lane_state(lane) == key) for key, _, _ in LANE_STATES}
    legacy = not any(counts[state] for state in lane_states.STATES)
    return ['<li class="summary-tile lane-%s"><span class="summary-num">%d</span>'
             '<span class="summary-word"><i class="lane-dot"></i>%s</span><small>%s</small></li>' % (
                 LANE_STATE_STYLE.get(key, key), counts[key], word, sub)
             for key, word, sub in LANE_STATES if counts[key] or (legacy and key not in lane_states.STATES)]


def _lane_summary(lanes, share):
    """The top strip: how many lanes are held, working and ready, the
    Anthropic share against its cap, and the held lanes grouped by reason."""
    esc = html.escape
    tiles = _lane_summary_tiles(lanes)
    if share is None:
        share_html = '<small>missing: no lane run totals were available</small>'
        number = "-"
    else:
        number = "%d%%" % share
        share_html = ('<div class="share-track" aria-hidden="true">'
                      '<span style="width:%d%%"></span><i></i></div><small>of lane runs; cap 50%%</small>') % min(100, share)
    tiles.append('<li class="summary-tile summary-share%s"><span class="summary-num">%s</span>'
                 '<span class="summary-word">Anthropic share</span>%s</li>' % (
                     " over" if share is not None and share > 50 else "", number, share_html))
    held = {}
    for lane in sorted((l for l in lanes if lane_state(l) in LANE_HELD),
                       key=lambda l: _lane_order(l["lane"])):
        held.setdefault(_hold_text(lane), []).append(lane["lane"])
    if not lanes:
        attention = ""  # Lanes now says the status comment is missing.
    elif not held:
        attention = '<p class="all-clear">No lane is held: every lane is working or ready for work.</p>'
    else:
        items = "".join('<li><span class="attention-reason">%s</span><span class="attention-lanes">%s: %s</span></li>' % (
            esc(reason), _plural(len(names), "lane"), esc(", ".join(names)))
            for reason, names in sorted(held.items(), key=lambda item: (-len(item[1]), item[0])))
        attention = ('<div class="attention"><h3>Needs attention: %s held</h3><ul class="attention-list">%s</ul></div>'
                     % (_plural(sum(len(v) for v in held.values()), "lane"), items))
    return ('<section class="section lanes-summary" aria-label="Lane summary"><ul class="summary-strip">%s</ul>%s</section>'
            % ("".join(tiles), attention))


# The scorecard columns shown, by the station's column name (bus/scorecard.py).
SCORECARD_SHOWN = (("prs", "PRs"), ("clean", "clean"), ("findings", "findings"),
                   ("bad-work", "bad work"), ("sent back", "sent back"), ("merged", "merged"),
                   ("reverted", "reverted"), ("deploy failed", "deploy failed"),
                   ("audit failed", "proof audit failed"), ("audit damaging", "audit damaging"))


def _scorecard_section(rows):
    """Per lane and model: review outcomes, send-backs, reverts, failed
    deploys and audit verdicts, with the demoted lanes first."""
    esc = html.escape
    if not rows:
        return _section("scorecard", "Scorecard",
                        "Each lane and model's review outcomes, send-backs, reverts, failed "
                        "deploys and audit verdicts.",
                        '<p class="empty-state">Scorecard is missing: the lane status comment '
                        'holds no scorecard table.</p>')
    order = sorted(rows, key=lambda r: (not r["demoted"], r["lane"], r["model"]))
    head = "".join("<th>%s</th>" % esc(word) for _, word in SCORECARD_SHOWN)
    body = "".join(
        '<tr class="%s"><th scope="row">%s%s</th><td>%s</td>%s</tr>' % (
            "scorecard-demoted" if r["demoted"] else "", esc(r["lane"]),
            ' <span class="machine-fact">demoted</span>' if r["demoted"] else "",
            esc(r["model"] if r["model"] != "-" else "any"),
            "".join("<td>%d</td>" % int(r["counts"].get(key, 0)) for key, _ in SCORECARD_SHOWN))
        for r in order)
    demoted = sorted({r["lane"] for r in rows if r["demoted"]})
    table = ('<div class="scorecard-scroll"><table class="results-table scorecard"><thead><tr><th>lane</th>'
             '<th>model</th>%s</tr></thead><tbody>%s</tbody></table></div>' % (head, body))
    return _section("scorecard", "Scorecard",
                    "Each lane and model's lane pull requests over the station's window: review "
                    "outcome, send-backs, merges, reverts and failed deploys, failed proof audits, "
                    "and the 2026-10-22 audit's verdicts. A demoted lane takes no build ticket "
                    "until the operator clears it.",
                    table, "%d demoted" % len(demoted) if demoted else "none demoted")


def _lane_table_section(rows):
    """Per lane: active, limited until, benched, environment broken, and the
    last 24 hours of finished briefs. Shown only when the status comment
    carries the table; an older comment renders as before."""
    if not rows:
        return ""
    esc = html.escape
    yes = lambda value: "yes" if value else "no"
    body = "".join(
        '<tr class="%s"><th scope="row">%s</th><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
        '<td>%d</td><td>%d</td><td>%d</td></tr>' % (
            "lane-table-broken" if r["env_broken"] else "", esc(r["lane"]), yes(r["active"]),
            esc(r["limited_until"] or "-"), yes(r["benched"]), yes(r["env_broken"]),
            int(r["done"]), int(r["failed"]), int(r["env_failed"]))
        for r in rows)
    table = ('<div class="scorecard-scroll"><table class="results-table lane-table"><thead><tr>'
             '<th>lane</th><th>active</th><th>limited until (UTC)</th><th>benched</th>'
             '<th>env broken</th><th>done 24h</th><th>failed 24h</th><th>env failed 24h</th>'
             '</tr></thead><tbody>%s</tbody></table></div>' % body)
    broken = sum(1 for r in rows if r["env_broken"])
    return _section("table", "Lane table",
                    "Each lane's state now and its finished briefs over the last 24 hours. A "
                    "failure of the lane's environment (setup, base check, sandbox, network) is "
                    "counted as env failed and is never counted as a failed brief or against a model.",
                    table, "%d env broken" % broken if broken else "none env broken")


def render_lanes(data):
    lanes = list(data.get("lanes") or [])
    states = {lane["lane"]: lane_state(lane) for lane in lanes}
    parts = ['<p class="page-lede">Every lane the factory runs tickets on: what each is doing now, '
             'which lanes take which tickets, and which models opened their pull requests.</p>',
             _lane_summary(lanes, data.get("anthropic_share"))]

    groups = []
    for key, word, sub in LANE_STATES:
        members = sorted((lane for lane in lanes if states[lane["lane"]] == key), key=lambda l: _lane_order(l["lane"]))
        if members:
            style = LANE_STATE_STYLE.get(key, key)
            groups.append('<div class="lane-group lane-group-%s"><h3><i class="lane-dot lane-%s"></i>%s '
                          '<span class="machine-fact">%d, %s</span></h3><div class="lane-grid">%s</div></div>' % (
                              style, style, word, len(members), sub, "".join(_lane_card(lane) for lane in members)))
    if not lanes:
        groups.append('<p class="empty-state">Lane status is missing: no loom:lanes comment was found.</p>')
    parts.append(_section("now", "Lanes now",
                          "Each lane's ticket or hold reason, its model (with its newest pull request), "
                          "last heartbeat (UTC) and quota. Held lanes come first.",
                          "".join(groups), _plural(len(lanes), "lane")))

    parts.append(_lane_table_section(data.get("lane_table") or []))

    parts.append(_section("routing", "How tickets are routed",
                          "Which lanes may take a ticket of each difficulty, best first, and the model ladder "
                          "a stuck ticket climbs. The dot is each lane's state now. At most half of runs go to Anthropic.",
                          '<div class="routing-tables">%s</div>' % _factory_tables(states)))

    board = data.get("scoreboard") or {}
    order = sorted(board, key=lambda tier: (TIER_ORDER.index(tier) if tier in TIER_ORDER else len(TIER_ORDER), tier))
    total = sum(_model_counts(c) for models in board.values() for c in models.values())
    if board:
        body = ('<p class="legend"><span class="bar-merged"></span> merged <span class="bar-open"></span> open '
                '<span class="bar-closed"></span> closed</p><div class="tier-grid">%s</div>'
                % "".join(_tier_card(tier, board[tier]) for tier in order))
    else:
        body = '<p class="empty-state">Scoreboard is missing: no lane pull requests matched the runner footer.</p>'
    parts.append(_scorecard_section(data.get("scorecard") or []))
    parts.append(_section("models", "Pull requests by model",
                          "Lane pull requests counted by the model their footer names, by ticket difficulty, "
                          "most first. Bars share one scale within a difficulty.",
                          body, _plural(total, "PR") if board else ""))
    return "".join(parts)
