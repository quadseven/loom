#!/usr/bin/env python3
"""Check business documents for the kit's structural prose contract."""

import argparse
import csv
from dataclasses import dataclass
from datetime import date
import io
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


COMMON_FIELDS = (
    "kind", "title", "question", "status", "supersedes", "created",
    "author_lane", "confidence", "confidence_reason", "regulatory", "entities",
)
OUTREACH_FIELDS = COMMON_FIELDS + (
    "recipient", "contact_route", "purpose", "channel", "approval",
)
KIND_FIELDS = {
    "research": COMMON_FIELDS,
    "study": COMMON_FIELDS,
    "memo": COMMON_FIELDS,
    "outreach": OUTREACH_FIELDS,
    "plan": COMMON_FIELDS,
}
SECTIONS = {
    "research": (
        "Summary", "Question and scope", "Findings", "Estimates and assumptions",
        "Confidence", "Not verified", "Sources", "Next questions",
    ),
    "study": (
        "Summary", "Subject and why it matters", "Offer, positioning and pricing",
        "Channels and messaging", "Strengths and gaps against us", "Confidence",
        "Not verified", "Sources",
    ),
    "memo": (
        "Decision needed", "Options", "Criteria", "Evidence per option",
        "Recommendation with confidence", "Risks", "Disagreements", "Not verified",
        "Sources", "Owner decision",
    ),
    "outreach": (
        "Why this recipient", "Message", "What we ask for", "Facts used in the message",
        "Notes for the sender", "Follow-up plan", "Sources", "Not verified",
    ),
    # A critique beside a memo (not a document kind of its own).
    "critique": ("Objections", "Sources"),
    "plan": (
        "Goal and metric", "Audience", "Channels and tactics", "Budget", "Timeline",
        "Risks", "Assumptions to test", "What we will not do", "Sources", "Not verified",
    ),
}
FINDINGS_SECTIONS = {
    "research": ("Findings",),
    "study": ("Offer, positioning and pricing", "Channels and messaging",
              "Strengths and gaps against us"),
    "memo": ("Evidence per option",),
    "outreach": ("Why this recipient", "Facts used in the message"),
    "plan": ("Assumptions to test",),
}
DOCUMENT_DIRS = (
    "research", "competitors", "brand", "memos", "outbox/drafts", "plans",
)
SOURCE_KINDS = frozenset(("primary", "secondary", "tertiary"))
SOURCE_TAG = re.compile(r"\[S([0-9]+)\]")
EVIDENCE_TAG = re.compile(r"(?:\[S[0-9]+\]|\((?:estimate|assumption)\))", re.I)
PLACEHOLDER_WORD = re.compile(r"\b(?:TODO|TBD|lorem)\b", re.I)
BRACKET_MARKER = re.compile(
    r"\[(?:\s*(?:insert|placeholder|your|company(?:\s+name)?|organization|"
    r"recipient|date|name|value|text|field)\b[^\]]*)\]",
    re.I,
)
ANGLE_MARKER = re.compile(r"<(?![^<>]*=)(?:insert\b|placeholder\b|your\b|[A-Za-z][^<>]*\s[^<>]*)>", re.I)
URL_PATTERN = re.compile(r"(?:https?://|www\.)\S+", re.I)
WORD_PATTERN = re.compile(r"\b[\w]+(?:['\u2019\-][\w]+)*\b", re.UNICODE)
NUMBER_PATTERN = re.compile(
    r"(?:[$\u20ac\u00a3\u00a5\u20b9]\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:thousand|million|billion))?"
    r"|\b(?:USD|EUR|GBP|CAD|AUD|JPY|INR)\s*\d[\d,]*(?:\.\d+)?"
    r"|\b\d[\d,]*(?:\.\d+)?\s*(?:USD|EUR|GBP|CAD|AUD|JPY|INR|dollars?|euros?|pounds?)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:%|percent\b)"
    r"|\b(?:19|20|21)\d{2}\b"
    r"|\b\d+(?:\.\d+)?\s*(?:kg|g|mg|lbs?|oz|tons?|tonnes?|km|miles?|"
    r"meters?|metres?|cm|mm|feet|ft|inches?|liters?|litres?|gallons?|"
    r"hours?|hrs?|minutes?|mins?|days?|weeks?|months?|years?|units?|users?|"
    r"customers?|employees?|people|items?|products?|orders?|visits?|views?|"
    r"seats?|locations?|sites?|pages?|mb|gb|tb|kwh|kw|watts?|mph|acres?|"
    r"hectares?|degrees?\s*(?:c|f)|\u00b0[cf])\b)",
    re.I,
)
# The memo discussion (docs/BUSINESS-MODE.md section 10): a critique file
# beside its memo, and the line a memo carries when rows stay open after the
# last round. bus/memo_chain.py in the Loom repo holds the same words.
CRITIQUE_SUFFIX = ".critique.md"
CRITIQUE_FIELDS = ("kind", "memo", "critic_lane", "round", "status")
CRITIQUE_COLUMNS = ("id", "round", "severity", "objection", "source")
SEVERITIES = ("blocking", "important", "minor")
MAX_ROUNDS = 2
STOP_LINE = "Discussion stopped after two rounds"
DISAGREEMENT_COLUMNS = ("id", "author position", "critic position", "evidence", "status")
OBJECTION_ID = re.compile(r"C[1-9][0-9]*\Z")
ANSWER = re.compile(r"(?:accepted|rejected)\b\s*:?\s*\S", re.I)
EVIDENCE_AT_START = re.compile(r"(?:\[S[0-9]+\]|\((?:estimate|assumption)\))", re.I)
TABLE_SEPARATOR = re.compile(r":?-{3,}:?\Z")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str


@dataclass(frozen=True)
class Section:
    title: str
    line: int
    lines: tuple


def _finding(path, line, rule, message):
    return Finding(path, max(1, line), rule, message)


def _parse_front_matter(path, text):
    lines = text.splitlines()
    findings = []
    if not lines or lines[0].strip() != "---":
        return {}, {}, "", 1, [
            _finding(path, 1, "front_matter_schema", "front matter must start with ---")
        ]
    closing = next((index for index in range(1, len(lines))
                    if lines[index].strip() == "---"), None)
    if closing is None:
        return {}, {}, "", 1, [
            _finding(path, 1, "front_matter_schema", "front matter has no closing ---")
        ]
    values = {}
    key_lines = {}
    for index, line in enumerate(lines[1:closing], 2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^([a-z][a-z0-9_]*):(?:\s*(.*))?$", line)
        if not match:
            findings.append(_finding(path, index, "front_matter_schema",
                                     "front matter entries must be simple key-value fields"))
            continue
        key, value = match.group(1), _scalar_value((match.group(2) or "").strip())
        if key in values:
            findings.append(_finding(path, index, "front_matter_schema",
                                     "front matter field is repeated: " + key))
            continue
        values[key] = value
        key_lines[key] = index
    body = "\n".join(lines[closing + 1:])
    body_start = closing + 2
    return values, key_lines, body, body_start, findings


def _scalar_value(value):
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_list(value):
    if not (value.startswith("[") and value.endswith("]")):
        return None
    inner = value[1:-1].strip()
    if not inner:
        return []
    try:
        row = next(csv.reader(io.StringIO(inner), skipinitialspace=True))
    except (csv.Error, StopIteration):
        return None
    return [item.strip().strip("\"'") for item in row]


def _validate_front_matter(path, values, key_lines, findings, critique_open=False):
    kind = values.get("kind", "")
    if kind not in KIND_FIELDS:
        findings.append(_finding(path, key_lines.get("kind", 1), "front_matter_schema",
                                 "kind must be one of research, study, memo, outreach, plan"))
        return ""
    _validate_schema_fields(path, kind, values, key_lines, findings)
    _validate_field_values(path, kind, values, key_lines, findings, critique_open)
    return kind


def _validate_schema_fields(path, kind, values, key_lines, findings):
    expected = set(KIND_FIELDS[kind])
    actual = set(values)
    for key in sorted(expected - actual):
        findings.append(_finding(path, 1, "front_matter_schema",
                                 "required front matter field is missing: " + key))
    for key in sorted(actual - expected):
        findings.append(_finding(path, key_lines.get(key, 1), "front_matter_schema",
                                 "field is not in the " + kind + " schema: " + key))
    optional_empty = {"entities"}
    if kind == "outreach":
        optional_empty.add("approval")
    for key in expected & actual:
        value = values[key]
        if key not in optional_empty and not value:
            findings.append(_finding(path, key_lines[key], "front_matter_schema",
                                     "front matter field must not be empty: " + key))


def _validate_field_values(path, kind, values, key_lines, findings, critique_open=False):
    _validate_status(path, kind, values, key_lines, findings, critique_open)
    _validate_entities(path, values, key_lines, findings)
    _validate_created_date(path, values, key_lines, findings)
    _validate_confidence(path, values, key_lines, findings)
    if values.get("regulatory") not in ("true", "false"):
        findings.append(_finding(path, key_lines.get("regulatory", 1), "front_matter_schema",
                                 "regulatory must be true or false"))
    if kind == "outreach":
        _validate_outreach_fields(path, values, key_lines, findings)


def _validate_status(path, kind, values, key_lines, findings, critique_open=False):
    if values.get("status") not in ("draft", "proposed", "accepted", "superseded"):
        findings.append(_finding(path, key_lines.get("status", 1), "front_matter_schema",
                                 "status must be draft, proposed, accepted, or superseded"))
    if kind != "memo":
        return
    if critique_open and values.get("status") != "draft":
        findings.append(_finding(path, key_lines.get("status", 1), "critique_open",
                                 "memo status must be draft while its critique awaits the response"))
    elif not critique_open and values.get("status") != "proposed":
        findings.append(_finding(path, key_lines.get("status", 1), "front_matter_schema",
                                 "memo status must be proposed"))


def _validate_entities(path, values, key_lines, findings):
    entities = _parse_list(values.get("entities", ""))
    if entities is None or any(not entity for entity in entities):
        findings.append(_finding(path, key_lines.get("entities", 1), "front_matter_schema",
                                 "entities must be an inline list"))


def _validate_created_date(path, values, key_lines, findings):
    try:
        created = date.fromisoformat(values.get("created", ""))
    except ValueError:
        created = None
    if created is None or created.isoformat() != values.get("created"):
        findings.append(_finding(path, key_lines.get("created", 1), "front_matter_schema",
                                 "created must be an ISO date"))


def _validate_confidence(path, values, key_lines, findings):
    confidence = values.get("confidence", "")
    reason = values.get("confidence_reason", "")
    reason_sentences = re.findall(r"[.!?](?:[\"')\]]?)?(?=\s|$)", reason)
    if confidence not in ("low", "medium", "high") or not reason.strip() or len(reason_sentences) != 1:
        findings.append(_finding(path, key_lines.get("confidence", 1), "confidence",
                                 "confidence must be low, medium, or high with a one-sentence reason"))


def _validate_outreach_fields(path, values, key_lines, findings):
    if values.get("approval", ""):
        findings.append(_finding(path, key_lines.get("approval", 1),
                                 "front_matter_schema", "approval must be empty"))
    if values.get("channel") not in ("email", "web form", "message"):
        findings.append(_finding(path, key_lines.get("channel", 1),
                                 "front_matter_schema", "channel is not supported"))


def _section_list(path, body, body_start, kind, findings):
    lines = body.splitlines()
    headings = []
    for offset, line in enumerate(lines):
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            headings.append((match.group(1), offset, body_start + offset))
    expected = SECTIONS[kind]
    positions = {}
    for title in expected:
        found = [(offset, line) for heading, offset, line in headings if heading == title]
        if not found:
            findings.append(_finding(path, body_start + len(lines), "section_missing",
                                     "required section is missing: " + title))
            continue
        positions[title] = found[0][0]
        if len(found) > 1:
            findings.append(_finding(path, found[1][1], "section_duplicate",
                                     "section appears more than once: " + title))
    unexpected = [(title, line) for title, _, line in headings if title not in expected]
    for title, line in unexpected:
        findings.append(_finding(path, line, "section_schema",
                                 "section is not defined for " + kind + ": " + title))
    ordered = [positions[title] for title in expected if title in positions]
    if ordered != sorted(ordered):
        findings.append(_finding(path, body_start + ordered[0], "section_order",
                                 "required sections must follow the kind template order"))
    sections = []
    for index, (title, offset, line) in enumerate(headings):
        end = headings[index + 1][1] if index + 1 < len(headings) else len(lines)
        sections.append(Section(title, line, tuple(
            (body_start + row, lines[row]) for row in range(offset + 1, end)
        )))
    return sections


def _word_count(text):
    clean = SOURCE_TAG.sub("", text)
    clean = re.sub(r"\((?:estimate|assumption)\)", "", clean, flags=re.I)
    return len(WORD_PATTERN.findall(clean))


def _table_line(line):
    stripped = line.strip()
    return "|" in stripped and (stripped.startswith("|") or stripped.endswith("|")
                                or stripped.count("|") >= 2)


def _table_groups(section):
    groups = []
    current = []
    for line_no, line in section.lines:
        if _table_line(line):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            current.append((line_no, cells, all(TABLE_SEPARATOR.fullmatch(cell) for cell in cells)))
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _validate_sections(path, kind, sections, findings):
    by_title = {section.title: section for section in sections}
    for title in SECTIONS[kind]:
        section = by_title.get(title)
        if section is None:
            continue
        content = "\n".join(text for _, text in section.lines).strip()
        # The memo template deliberately leaves this owner-only field blank.
        if not content and not (kind == "memo" and title == "Owner decision"):
            findings.append(_finding(path, section.line + 1, "section_empty",
                                     "required section is empty: " + title))
            continue
        if content:
            words = _word_count(content)
            maximum = 150 if title == "Summary" else (2000 if title == "Sources" else 1000)
            if words < 3 or words > maximum:
                findings.append(_finding(path, section.line + 1, "section_word_count",
                                         title + " must contain 3 to " + str(maximum) + " words"))
        for line_no, line in section.lines:
            if re.search(r"\bN/A\b", line, re.I):
                findings.append(_finding(path, line_no, "placeholder",
                                         "N/A is not valid in a required section"))
        _validate_table_rows(path, section, findings)
def _validate_table_rows(path, section, findings):
    for group in _table_groups(section):
        has_header = len(group) > 1 and group[1][2]
        for index, (line_no, cells, is_separator) in enumerate(group):
            if is_separator:
                continue
            if any(not cell for cell in cells):
                findings.append(_finding(path, line_no, "table_empty_cell",
                                         "table cells must not be empty"))
            if has_header and index == 0:
                continue
            text = " | ".join(cells)
            if not EVIDENCE_TAG.search(text):
                findings.append(_finding(path, line_no, "citation_required",
                                         "table row needs a source, estimate, or assumption tag"))


def _header_key(value):
    value = value.strip().lower().replace("`", "")
    return re.sub(r"\s+", " ", value)


def _source_table(path, section, findings):
    groups = _table_groups(section)
    if not groups:
        findings.append(_finding(path, section.line + 1, "source_table_schema",
                                 "Sources must contain a table"))
        return {}
    group = groups[0]
    if len(group) < 2 or not group[1][2]:
        findings.append(_finding(path, group[0][0], "source_table_schema",
                                 "Sources table needs a header and separator row"))
        return {}
    if len(groups) > 1:
        findings.append(_finding(path, groups[1][0][0], "source_table_schema",
                                 "Sources must contain one table"))
    header = [_header_key(value) for value in group[0][1]]
    aliases = {
        "id": ("id",),
        "url": ("url",),
        "publisher": ("publisher",),
        "kind": ("kind",),
        "accessed date": ("accessed", "accessed date", "date accessed"),
        "quote": ("quote", "verbatim quote", "verbatim"),
    }
    columns = {}
    for field, choices in aliases.items():
        index = next((header.index(choice) for choice in choices if choice in header), None)
        if index is None:
            findings.append(_finding(path, group[0][0], "source_table_schema",
                                     "Sources table is missing column: " + field))
        else:
            columns[field] = index
    rows = [row for row in group[2:] if not row[2]]
    if not rows:
        findings.append(_finding(path, group[0][0], "source_table_schema",
                                 "Sources table must list at least one source"))
    source_ids = {}
    for line_no, cells, _ in rows:
        if len(cells) != len(header):
            findings.append(_finding(path, line_no, "source_table_schema",
                                     "source row has the wrong number of columns"))
            continue
        row = {field: cells[index] for field, index in columns.items()}
        source_id = row.get("id", "").strip()
        source_id = source_id[1:-1] if re.fullmatch(r"\[S[1-9][0-9]*\]", source_id) else source_id
        if not re.fullmatch(r"S[1-9][0-9]*", source_id):
            findings.append(_finding(path, line_no, "source_table_schema",
                                     "source id must look like S followed by a positive number"))
        elif source_id in source_ids:
            findings.append(_finding(path, line_no, "source_table_schema",
                                     "source id is repeated: " + source_id))
        else:
            source_ids[source_id] = line_no
        _validate_source_row(path, line_no, row, findings)
    return source_ids


def _validate_source_row(path, line_no, row, findings):
    url = row.get("url", "")
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        parsed_url = None
    if (parsed_url is None or parsed_url.scheme not in ("http", "https")
            or not parsed_url.netloc or any(char.isspace() for char in url)):
        findings.append(_finding(path, line_no, "source_table_schema",
                                 "source URL must be an absolute HTTP or HTTPS URL"))
    if row.get("kind", "") not in SOURCE_KINDS:
        findings.append(_finding(path, line_no, "source_table_schema",
                                 "source kind must be primary, secondary, or tertiary"))
    accessed = row.get("accessed date", "")
    try:
        parsed_date = date.fromisoformat(accessed)
    except ValueError:
        parsed_date = None
    if parsed_date is None or parsed_date.isoformat() != accessed:
        findings.append(_finding(path, line_no, "source_table_schema",
                                 "accessed date must be in ISO form YYYY-MM-DD"))
    quote = row.get("quote", "")
    if not quote:
        findings.append(_finding(path, line_no, "source_table_schema",
                                 "source quote must not be empty"))
    elif _word_count(quote) > 25:
        findings.append(_finding(path, line_no, "source_quote_length",
                                 "source quote must contain at most 25 words"))


def _section_paragraphs(section):
    paragraphs = []
    current = []
    for line_no, line in section.lines:
        if not line.strip() or _table_line(line):
            if current:
                paragraphs.append((current[0][0], " ".join(value for _, value in current)))
                current = []
            continue
        current.append((line_no, line.strip()))
    if current:
        paragraphs.append((current[0][0], " ".join(value for _, value in current)))
    return paragraphs


def _is_decimal_point(text, index):
    return (text[index] == "." and index > 0 and index + 1 < len(text)
            and text[index - 1].isdigit() and text[index + 1].isdigit())


def _skip_spaces(text, end):
    while end < len(text) and text[end].isspace():
        end += 1
    return end


def _sentence_end(text, index):
    """Return the offset just past the terminator at `index`, its closers, spaces and tags."""
    end = index + 1
    while end < len(text) and text[end] in "\"')]}":
        end += 1
    end = _skip_spaces(text, end)
    while end < len(text):
        match = EVIDENCE_AT_START.match(text, end)
        if not match:
            break
        end = _skip_spaces(text, match.end())
    return end


def _sentences(text):
    sentences = []
    start = 0
    index = 0
    while index < len(text):
        if text[index] not in ".!?" or _is_decimal_point(text, index):
            index += 1
            continue
        end = _sentence_end(text, index)
        if end == len(text) or end > index + 1:
            sentence = text[start:end].strip()
            if sentence:
                sentences.append(sentence)
            start = end
        index = max(end, index + 1)
    remainder = text[start:].strip()
    if remainder:
        sentences.append(remainder)
    return sentences


def _validate_citations(path, kind, sections, source_ids, front_matter, key_lines, findings):
    cited = {}
    for key, value in front_matter.items():
        for match in SOURCE_TAG.finditer(value):
            cited.setdefault("S" + match.group(1), key_lines.get(key, 1))
    for section in sections:
        if section.title == "Sources":
            continue
        for line_no, line in section.lines:
            for match in SOURCE_TAG.finditer(line):
                cited.setdefault("S" + match.group(1), line_no)
        if section.title in FINDINGS_SECTIONS[kind]:
            for line_no, paragraph in _section_paragraphs(section):
                if not EVIDENCE_TAG.search(paragraph):
                    findings.append(_finding(path, line_no, "citation_required",
                                             "findings paragraph needs a source, estimate, or assumption tag"))
    for source_id, line_no in cited.items():
        if source_id not in source_ids:
            findings.append(_finding(path, line_no, "citation_unknown",
                                     "citation has no matching Sources row: " + source_id))
    for source_id, line_no in source_ids.items():
        if source_id not in cited:
            findings.append(_finding(path, line_no, "source_uncited",
                                     "listed source is not cited: " + source_id))


_NUMBER_MESSAGE = "number with a currency, percent, unit, or year needs a tag in its sentence"


def _source_table_lines(sections):
    lines = set()
    for section in sections:
        if section.title == "Sources":
            for group in _table_groups(section):
                lines.update(line_no for line_no, _, _ in group)
    return lines


def _validate_urls(path, text, sections, findings):
    source_lines = _source_table_lines(sections)
    for offset, line in enumerate(text.splitlines(), 1):
        if offset not in source_lines and URL_PATTERN.search(line):
            findings.append(_finding(path, offset, "url_outside_sources",
                                     "URLs may appear only in the Sources table"))


def _untagged_numbers(text):
    return sum(1 for sentence in _sentences(text)
               if NUMBER_PATTERN.search(sentence) and not EVIDENCE_TAG.search(sentence))


def _table_body_rows(group):
    has_header = len(group) > 1 and group[1][2]
    for index, (line_no, cells, is_separator) in enumerate(group):
        if not is_separator and not (has_header and index == 0):
            yield line_no, " | ".join(cells)


def _number_rows(section):
    """Yield (line, text) for each paragraph and table body row of a section."""
    yield from _section_paragraphs(section)
    for group in _table_groups(section):
        yield from _table_body_rows(group)


def _validate_numbers(path, sections, findings):
    for section in sections:
        if section.title == "Sources":
            continue
        for line_no, row in _number_rows(section):
            for _ in range(_untagged_numbers(row)):
                findings.append(_finding(path, line_no, "number_citation", _NUMBER_MESSAGE))


def _validate_numbers_and_urls(path, text, sections, findings):
    _validate_urls(path, text, sections, findings)
    _validate_numbers(path, sections, findings)


def _validate_placeholders(path, text, findings):
    for line_no, line in enumerate(text.splitlines(), 1):
        if PLACEHOLDER_WORD.search(line) or BRACKET_MARKER.search(line) or ANGLE_MARKER.search(line):
            findings.append(_finding(path, line_no, "placeholder",
                                     "placeholder text must be replaced"))


def _critique_values(text):
    """The critique's front matter values, or {} when it has none."""
    values = _parse_front_matter("", text or "")[0]
    return values if values.get("kind") == "critique" else {}


def validate_document(path, text, critique=None):
    """Return all findings for one Markdown document. `critique` is the text
    of the critique file beside a memo, when one exists."""
    findings = []
    values, key_lines, body, body_start, parse_findings = _parse_front_matter(path, text)
    findings.extend(parse_findings)
    if not values:
        return findings
    critique_values = _critique_values(critique) if critique is not None else {}
    kind = _validate_front_matter(path, values, key_lines, findings,
                                  critique_values.get("status") == "open")
    if not kind:
        return findings
    sections = _section_list(path, body, body_start, kind, findings)
    _validate_sections(path, kind, sections, findings)
    if kind == "memo":
        _validate_disagreements(path, sections, critique, findings)
    source_ids = {}
    source_section = next((section for section in sections if section.title == "Sources"), None)
    if source_section is not None:
        source_ids = _source_table(path, source_section, findings)
    else:
        findings.append(_finding(path, body_start, "source_table_schema",
                                 "kind requires a Sources table"))
    _validate_citations(path, kind, sections, source_ids, values, key_lines, findings)
    _validate_numbers_and_urls(path, text, sections, findings)
    _validate_placeholders(path, text, findings)
    return findings


def _header_index(header, names):
    keys = [_header_key(value) for value in header]
    return {name: keys.index(name) for name in names if name in keys}


def _table_rows(section, names):
    """The body rows of a section's first table as dicts of the named
    columns, with their line numbers, or None when it has no such table."""
    groups = _table_groups(section) if section is not None else []
    if not groups or len(groups[0]) < 2 or not groups[0][1][2]:
        return None
    columns = _header_index(groups[0][0][1], names)
    if len(columns) != len(names):
        return None
    rows = []
    for line_no, cells, is_separator in groups[0][2:]:
        if not is_separator:
            rows.append((line_no, {name: (cells[index] if index < len(cells) else "")
                                   for name, index in columns.items()}))
    return rows


def _objection_ids(critique):
    """The objection ids of a critique text, in order."""
    values, _, body, body_start, _ = _parse_front_matter("", critique or "")
    sections = _section_list("", body, body_start, "critique", []) if values else []
    section = next((item for item in sections if item.title == "Objections"), None)
    rows = _table_rows(section, CRITIQUE_COLUMNS) or []
    return [row["id"] for _, row in rows if OBJECTION_ID.match(row["id"])]


def _validate_disagreements(path, sections, critique, findings):
    """Every critique id has an answered Disagreements row; open rows after
    the last round carry the stop line."""
    section = next((item for item in sections if item.title == "Disagreements"), None)
    if section is None:
        return
    rows = _table_rows(section, DISAGREEMENT_COLUMNS)
    values = _critique_values(critique) if critique is not None else {}
    ids = _objection_ids(critique) if values else []
    if rows is None:
        if ids and values.get("status") != "open":
            findings.append(_finding(path, section.line, "critique_unanswered",
                                     "Disagreements needs a table (Id, Author position, Critic "
                                     "position, Evidence, Status) answering " + ", ".join(ids)))
        return
    answered = set()
    for line_no, row in rows:
        if row["id"] not in ids:
            findings.append(_finding(path, line_no, "disagreement_unknown",
                                     "Disagreements row names no critique id: " + row["id"]))
        if row["status"].lower() not in ("open", "resolved"):
            findings.append(_finding(path, line_no, "disagreement_status",
                                     "Disagreements status must be open or resolved"))
        if ANSWER.match(row["author position"]):
            answered.add(row["id"])
    missing = [ident for ident in ids if ident not in answered]
    if missing and values.get("status") != "open":
        findings.append(_finding(path, section.line, "critique_unanswered",
                                 "critique ids have no accepted or rejected answer: "
                                 + ", ".join(missing)))
    still_open = any(row["status"].lower() == "open" for _, row in rows)
    content = "\n".join(text for _, text in section.lines)
    if (values.get("round") == str(MAX_ROUNDS) and values.get("status") == "answered"
            and still_open and STOP_LINE.lower() not in content.lower()):
        findings.append(_finding(path, section.line, "discussion_stop_unstated",
                                 "rows stay open after the last round: Disagreements must say "
                                 "\"" + STOP_LINE + ".\""))


def validate_critique(path, text, memo_exists):
    """Return all findings for one critique file beside a memo."""
    findings = []
    values, key_lines, body, body_start, parse_findings = _parse_front_matter(path, text)
    findings.extend(parse_findings)
    if not values:
        return findings
    for key in CRITIQUE_FIELDS:
        if not values.get(key):
            findings.append(_finding(path, 1, "front_matter_schema",
                                     "required critique field is missing: " + key))
    if values.get("kind") != "critique":
        findings.append(_finding(path, key_lines.get("kind", 1), "front_matter_schema",
                                 "a critique file must say kind: critique"))
    if not memo_exists:
        findings.append(_finding(path, key_lines.get("memo", 1), "critique_orphan",
                                 "a critique needs its memo beside it"))
    if values.get("status") not in ("open", "answered"):
        findings.append(_finding(path, key_lines.get("status", 1), "front_matter_schema",
                                 "critique status must be open or answered"))
    if values.get("round") not in [str(n) for n in range(1, MAX_ROUNDS + 1)]:
        findings.append(_finding(path, key_lines.get("round", 1), "critique_rounds",
                                 "the discussion stops after two rounds: round must be 1 or 2"))
    sections = _section_list(path, body, body_start, "critique", findings)
    _validate_objections(path, sections, values, findings)
    _validate_placeholders(path, text, findings)
    return findings


def _validate_objections(path, sections, values, findings):
    section = next((item for item in sections if item.title == "Objections"), None)
    rows = _table_rows(section, CRITIQUE_COLUMNS)
    if not rows:
        findings.append(_finding(path, section.line if section else 1, "critique_schema",
                                 "Objections needs a table: Id, Round, Severity, Objection, Source"))
        return
    seen = set()
    source = next((item for item in sections if item.title == "Sources"), None)
    source_ids = _source_table(path, source, findings) if source is not None else {}
    for line_no, row in rows:
        if not OBJECTION_ID.match(row["id"]) or row["id"] in seen:
            findings.append(_finding(path, line_no, "critique_schema",
                                     "objection ids are C1, C2, ... each once"))
        seen.add(row["id"])
        if row["severity"].lower() not in SEVERITIES:
            findings.append(_finding(path, line_no, "critique_schema",
                                     "severity must be blocking, important, or minor"))
        if not row["round"].isdigit() or not 1 <= int(row["round"]) <= MAX_ROUNDS:
            findings.append(_finding(path, line_no, "critique_rounds",
                                     "the discussion stops after two rounds: round must be 1 or 2"))
        cited = ["S" + match.group(1) for match in SOURCE_TAG.finditer(row["source"])]
        if not cited and not row["source"].lower().startswith("gap:"):
            findings.append(_finding(path, line_no, "critique_schema",
                                     "each objection cites a source [S<n>] or names a gap: gap: ..."))
        for source_id in cited:
            if source_id not in source_ids:
                findings.append(_finding(path, line_no, "citation_unknown",
                                         "citation has no matching Sources row: " + source_id))


def _document_paths(root, scope):
    if scope:
        paths = []
        for raw in sys.stdin.read().splitlines():
            value = raw.strip()
            if not value:
                continue
            candidate = Path(value)
            paths.append(candidate if candidate.is_absolute() else root / candidate)
    else:
        paths = []
        for name in DOCUMENT_DIRS:
            directory = root / name
            if directory.is_dir():
                paths.extend(directory.rglob("*.md"))
    selected = []
    allowed = [root / name for name in DOCUMENT_DIRS]
    seen = set()
    for path in paths:
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if not any(_is_relative_to(resolved, directory.resolve()) for directory in allowed):
            continue
        if resolved.suffix.lower() != ".md" or resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        selected.append(resolved)
    return sorted(selected)


def _is_relative_to(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _display_path(path, root):
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _memo_of(path):
    """The memo a critique file sits beside."""
    return path.with_name(path.name[:-len(CRITIQUE_SUFFIX)] + ".md")


def _with_memos(paths):
    """The paths plus the memo beside each critique, so a changed critique
    rechecks its memo's answers."""
    found = list(paths)
    for path in paths:
        if path.name.endswith(CRITIQUE_SUFFIX):
            memo = _memo_of(path)
            if memo.is_file() and memo not in found:
                found.append(memo)
    return sorted(found)


def _check_path(path, root):
    display = _display_path(path, root)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        return [_finding(display, 1, "file_read", str(error))]
    if path.name.endswith(CRITIQUE_SUFFIX):
        return validate_critique(display, text, _memo_of(path).is_file())
    critique_path = path.with_name(path.stem + CRITIQUE_SUFFIX)
    critique = None
    if critique_path.is_file():
        try:
            critique = critique_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            return [_finding(_display_path(critique_path, root), 1, "file_read", str(error))]
    return validate_document(display, text, critique)


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="check all business documents (default)")
    group.add_argument("--scope", action="store_true", help="check Markdown paths read from stdin")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    findings = []
    paths = _with_memos(_document_paths(root, args.scope))
    for path in paths:
        findings.extend(_check_path(path, root))
    if findings:
        for finding in sorted(findings, key=lambda item: (item.path, item.line, item.rule)):
            print(f"{finding.path}:{finding.line}: {finding.rule}: {finding.message}", file=sys.stderr)
        return 1
    print("Prose check passed: " + str(len(paths)) + " document(s) checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
