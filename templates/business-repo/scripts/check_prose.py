#!/usr/bin/env python3
"""Check business documents for required structure, placeholders and citations."""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


SECTIONS = {
    "research": ("Summary", "Question and scope", "Findings", "Estimates and assumptions",
                 "Confidence", "Not verified", "Sources", "Next questions"),
    "study": ("Summary", "Subject and why it matters", "Offer, positioning and pricing",
              "Channels and messaging", "Strengths and gaps against us", "Confidence",
              "Not verified", "Sources"),
    "memo": ("Decision needed", "Options", "Criteria", "Evidence per option",
             "Recommendation with confidence", "Risks", "Disagreements", "Not verified",
             "Sources", "Owner decision"),
    "outreach": ("Why this recipient", "Message", "What we ask for", "Facts used in the message",
                 "Notes for the sender", "Follow-up plan", "Not verified"),
    "plan": ("Goal and metric", "Audience", "Channels and tactics", "Budget", "Timeline", "Risks",
             "Assumptions to test", "What we will not do", "Sources", "Not verified"),
}
COMMON_FIELDS = ("kind", "title", "question", "status", "supersedes", "created", "author_lane",
                 "confidence", "confidence_reason", "regulatory", "entities")
KIND_FIELDS = {
    "research": COMMON_FIELDS,
    "study": COMMON_FIELDS,
    "memo": COMMON_FIELDS,
    "plan": COMMON_FIELDS,
    "outreach": COMMON_FIELDS + ("recipient", "contact_route", "purpose", "channel", "approval"),
}
SOURCE_COLUMNS = {"id", "url", "publisher", "kind", "accessed", "quote"}
SUMMARY_MAX_WORDS = 150
OTHER_SECTION_MAX_WORDS = 1000
# Required sections allow 1 to 1000 words; summaries have the narrower cap above.
SOURCE_TAG = re.compile(r"\[S\d+\]|\((?:estimate|assumption)\)")
CITATION = re.compile(r"\[S\d+\]")
PLACEHOLDER = re.compile(
    r"\b(?:TODO|TBD|lorem(?:\s+ipsum)?)\b|"
    r"\[(?!S\d+\])[^\]\n]*(?:insert|placeholder|your\s+\w+|name|company|organization|"
    r"recipient|contact|ISO\s+date|one\s+line|lane\s+name)[^\]\n]*\]|"
    r"<[^>\n]*(?:insert|your\s+\w+|ISO\s+date|one\s+line|lane\s+name)[^>\n]*>",
    re.IGNORECASE,
)
NA_MARKER = re.compile(r"(?<![\w])N/A(?![\w])", re.IGNORECASE)
WORD = re.compile(r"\b[\w]+(?:['-][\w]+)*\b")
NUMBER = re.compile(r"(?<![\w])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
SENTENCE_BOUNDARY = re.compile(r"[.!?][\"')\]]*\s+")
UNIT = re.compile(
    r"^(?:%|percent(?:age)?(?:\s+points?)?|kg|g|mg|lb|lbs|oz|ton|tons|t|"
    r"mm|cm|m|km|in|ft|mi|miles?|acres?|hectares?|ml|l|liters?|litres?|"
    r"kw|mw|kwh|mwh|gb|mb|tb|ghz|mhz|days?|weeks?|months?|years?|hours?|"
    r"minutes?|seconds?|units?|users?|employees?|customers?)\b",
    re.IGNORECASE,
)
CURRENCY_SUFFIX = re.compile(r"(?:[$\u20ac\u00a3\u00a5]|\b(?:USD|EUR|GBP|CAD|AUD|dollars?|euros?|pounds?)\b)\s*$",
                             re.IGNORECASE)
CURRENCY_PREFIX = re.compile(r"^\s*(?:[$\u20ac\u00a3\u00a5]|\b(?:USD|EUR|GBP|CAD|AUD|dollars?|euros?|pounds?)\b)",
                             re.IGNORECASE)
YEAR = re.compile(r"\d{4}")
FRONT_MATTER_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$")
SECTION_LINE = re.compile(r"^##\s+(.+?)\s*$")


def add_issue(issues, path, line, rule, message):
    issues.append((path, max(1, line), rule, message))


def parse_value(raw):
    value = raw.strip()
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        parts = [item.strip() for item in inner.split(",")]
        return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in "'\"" else part
                for part in parts]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_front_matter(lines, path, issues):
    if not lines or lines[0].strip() != "---":
        add_issue(issues, path, 1, "front-matter-schema", "front matter must begin with ---")
        return {}, {}, 0
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        add_issue(issues, path, 1, "front-matter-schema", "front matter has no closing ---")
        return {}, {}, len(lines)
    fields = {}
    field_lines = {}
    for index in range(1, end):
        text = lines[index].strip()
        if not text:
            continue
        match = FRONT_MATTER_LINE.match(text)
        if not match:
            add_issue(issues, path, index + 1, "front-matter-schema", "expected a key: value field")
            continue
        key, raw = match.groups()
        if key in fields:
            add_issue(issues, path, index + 1, "front-matter-schema", "duplicate field %s" % key)
            continue
        fields[key] = parse_value(raw or "")
        field_lines[key] = index + 1
    return fields, field_lines, end + 1


def expected_kind(relative_path):
    parts = relative_path.parts
    if parts and parts[0] == "research":
        return "research"
    if parts and parts[0] in ("brand", "competitors"):
        return "study"
    if parts and parts[0] == "memos":
        return "memo"
    if parts and parts[0] == "plans":
        return "plan"
    if len(parts) > 1 and parts[:2] == ("outbox", "drafts"):
        return "outreach"
    return None


def validate_front_matter(fields, field_lines, kind, path, issues):
    if kind is None:
        add_issue(issues, path, 1, "front-matter-kind", "document is outside a known output folder")
        return
    validate_field_names(fields, field_lines, kind, path, issues)
    if fields.get("kind") != kind:
        add_issue(issues, path, field_lines.get("kind", 1), "front-matter-kind",
                  "expected kind %s for this output folder" % kind)
    validate_confidence(fields, field_lines, path, issues)
    validate_common_values(fields, field_lines, kind, path, issues)
    validate_kind_values(fields, field_lines, kind, path, issues)


def validate_field_names(fields, field_lines, kind, path, issues):
    allowed = set(KIND_FIELDS[kind])
    required = set(KIND_FIELDS[kind])
    for key in sorted(set(fields) - allowed):
        add_issue(issues, path, field_lines[key], "front-matter-schema", "unknown field %s" % key)
    for key in sorted(required - set(fields)):
        add_issue(issues, path, 1, "front-matter-schema", "missing field %s" % key)
    for key in allowed & set(fields):
        value = fields[key]
        if key != "entities" and not isinstance(value, str):
            add_issue(issues, path, field_lines[key], "front-matter-schema", "%s must be a scalar" % key)
        elif key != "entities" and not value.strip() and not (kind == "outreach" and key == "approval"):
            add_issue(issues, path, field_lines[key], "front-matter-schema", "%s must not be empty" % key)


def validate_confidence(fields, field_lines, path, issues):
    if fields.get("confidence") not in ("low", "medium", "high"):
        add_issue(issues, path, field_lines.get("confidence", 1), "confidence-value",
                  "confidence must be low, medium or high")
    reason = fields.get("confidence_reason", "")
    if not isinstance(reason, str) or not one_sentence(reason):
        add_issue(issues, path, field_lines.get("confidence_reason", 1), "confidence-reason",
                  "confidence_reason must contain one complete sentence")


def validate_common_values(fields, field_lines, kind, path, issues):
    if fields.get("regulatory") not in ("true", "false"):
        add_issue(issues, path, field_lines.get("regulatory", 1), "front-matter-schema",
                  "regulatory must be true or false")
    if not isinstance(fields.get("entities", []), list):
        add_issue(issues, path, field_lines.get("entities", 1), "front-matter-schema",
                  "entities must be a list")
    created = fields.get("created", "")
    if not isinstance(created, str) or not is_iso_date(created):
        add_issue(issues, path, field_lines.get("created", 1), "front-matter-schema",
                  "created must be an ISO date")
    if fields.get("status") not in ("draft", "proposed", "accepted", "superseded"):
        add_issue(issues, path, field_lines.get("status", 1), "front-matter-schema",
                  "status must be draft, proposed, accepted or superseded")
    if kind == "memo" and fields.get("status") != "proposed":
        add_issue(issues, path, field_lines.get("status", 1), "front-matter-schema",
                  "memo status must be proposed")


def validate_kind_values(fields, field_lines, kind, path, issues):
    if kind == "outreach":
        if fields.get("channel") not in ("email", "web form", "message"):
            add_issue(issues, path, field_lines.get("channel", 1), "front-matter-schema",
                      "channel must be email, web form or message")
        if fields.get("approval", "") != "":
            add_issue(issues, path, field_lines.get("approval", 1), "outreach-approval",
                      "approval must be empty")


def one_sentence(text):
    stripped = text.strip()
    if not stripped or not re.search(r"[.!?][\"')\]]?$", stripped):
        return False
    return len(list(split_sentences(stripped))) == 1


def split_sentences(text):
    start = 0
    for match in SENTENCE_BOUNDARY.finditer(text):
        end = match.end()
        yield start, end, text[start:end]
        start = end
    if start < len(text):
        yield start, len(text), text[start:]


def is_iso_date(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def parse_sections(lines, body_start, kind, path, issues):
    found = {}
    order = []
    current = None
    for index in range(body_start, len(lines)):
        match = SECTION_LINE.match(lines[index])
        if match:
            name = match.group(1).strip()
            if name in found:
                add_issue(issues, path, index + 1, "required-section-duplicate", "duplicate section %s" % name)
            found[name] = {"line": index + 1, "lines": []}
            current = name
            order.append((name, index + 1))
        elif current is not None:
            found[current]["lines"].append((index + 1, lines[index]))
    required = SECTIONS[kind]
    missing = [name for name in required if name not in found]
    for name in missing:
        add_issue(issues, path, len(lines) or 1, "required-section-missing", "missing section %s" % name)
    positions = [required.index(name) for name, _ in order if name in required]
    if positions != sorted(positions):
        line = next(line for name, line in order if name in required)
        add_issue(issues, path, line, "required-section-order", "sections do not follow the kind template order")
    for name in required:
        if name not in found:
            continue
        text = "\n".join(value for _, value in found[name]["lines"])
        count = word_count(strip_comments(text))
        # The memo template reserves this section for the owner and requires it to stay blank.
        empty_allowed = kind == "memo" and name == "Owner decision"
        if not strip_comments(text).strip() and not empty_allowed:
            rule = "not-verified-empty" if name == "Not verified" else "required-section-empty"
            add_issue(issues, path, found[name]["line"], rule, "section %s must not be empty" % name)
        if empty_allowed and strip_comments(text).strip():
            add_issue(issues, path, found[name]["line"], "memo-owner-decision",
                      "Owner decision must remain empty for the owner")
        maximum = SUMMARY_MAX_WORDS if name == "Summary" else OTHER_SECTION_MAX_WORDS
        minimum = 0 if empty_allowed else 1
        if count < minimum or count > maximum:
            add_issue(issues, path, found[name]["line"], "section-word-count",
                      "%s has %d words; allowed range is %d to %d" % (name, count, minimum, maximum))
    return found


def word_count(text):
    return len(WORD.findall(text))


def strip_comments(text):
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def table_cells(line, expected_columns=None):
    text = line.strip()
    leading_border = text.startswith("|")
    trailing_border = text.endswith("|")
    cells = []
    current = []
    escaped = False
    for char in text:
        if char == "|" and not escaped:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        escaped = char == "\\" and not escaped
        if char != "\\":
            escaped = False
    cells.append("".join(current).strip())
    if leading_border and cells and not cells[0]:
        cells.pop(0)
    if trailing_border and cells and not cells[-1]:
        if expected_columns is None or len(cells) - 1 >= expected_columns:
            cells.pop()
    return cells


def is_table_line(line):
    if "|" not in line:
        return False
    return (line.lstrip().startswith("|") or line.rstrip().endswith("|")
            or len(table_cells(line)) > 1)


def is_separator_row(line):
    cells = table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def table_row_columns(lines):
    columns = {}
    index = 0
    while index + 1 < len(lines):
        if not is_table_line(lines[index]) or not is_separator_row(lines[index + 1]):
            index += 1
            continue
        column_count = len(table_cells(lines[index]))
        columns[index] = column_count
        columns[index + 1] = column_count
        index += 2
        while index < len(lines) and lines[index].strip() and is_table_line(lines[index]):
            columns[index] = column_count
            index += 1
    return columns


def check_placeholders(lines, sections, path, issues):
    table_rows = table_row_columns(lines)
    for index, line in enumerate(lines, start=1):
        if PLACEHOLDER.search(line):
            add_issue(issues, path, index, "placeholder", "placeholder text is not allowed")
        if index - 1 in table_rows and not is_separator_row(line):
            cells = table_cells(line, table_rows[index - 1])
            if any(not cell.strip() for cell in cells):
                add_issue(issues, path, index, "empty-table-cell", "table cells must not be empty")
    for section, data in sections.items():
        text = "\n".join(value for _, value in data["lines"])
        if NA_MARKER.search(text):
            match = NA_MARKER.search(text)
            line = data["line"] + text[:match.start()].count("\n")
            add_issue(issues, path, line, "placeholder", "N/A is not allowed in required section %s" % section)


def content_blocks(lines):
    table_rows = table_row_columns([line for _, line in lines])
    block = []
    for index, (line_no, line) in enumerate(lines):
        if not line.strip() or index in table_rows or line.lstrip().startswith("```"):
            if block:
                yield block
                block = []
            continue
        block.append((line_no, line))
    if block:
        yield block


def check_citation_tags(sections, path, issues):
    findings = sections.get("Findings")
    if findings:
        for block in content_blocks(findings["lines"]):
            text = " ".join(line for _, line in block)
            if not SOURCE_TAG.search(text):
                add_issue(issues, path, block[0][0], "finding-citation",
                          "each Findings paragraph needs a source, estimate or assumption tag")
    for name, data in sections.items():
        if name == "Sources":
            continue
        lines = data["lines"]
        table_rows = table_row_columns([line for _, line in lines])
        for index in sorted(table_rows):
            line_no, line = lines[index]
            if is_separator_row(line):
                continue
            if index + 1 < len(lines) and is_separator_row(lines[index + 1][1]):
                continue
            if not SOURCE_TAG.search(line):
                add_issue(issues, path, line_no, "table-row-citation",
                          "each table row needs a source, estimate or assumption tag")


def number_is_qualified(text, start, end, value):
    before = text[max(0, start - 24):start]
    after = text[end:end + 32]
    if CURRENCY_SUFFIX.search(before) or CURRENCY_PREFIX.match(after):
        return True
    if re.match(r"\s*(?:%|percent\b|percentage\b)", after, re.IGNORECASE):
        return True
    if UNIT.match(after.lstrip()) or re.match(r"per\s+(?:day|week|month|year|hour|minute|second)\b",
                                               after.lstrip(), re.IGNORECASE):
        return True
    return len(value.replace(",", "").split(".")[0]) == 4 and YEAR.fullmatch(value.replace(",", "")) is not None


def check_number_citations(sections, path, issues):
    for name, data in sections.items():
        if name == "Sources":
            continue
        lines = data["lines"]
        text = "\n".join(value for _, value in lines)
        base_line = lines[0][0] if lines else data["line"]
        for sent_start, _, sentence in split_sentences(text):
            if SOURCE_TAG.search(sentence):
                continue
            for number in NUMBER.finditer(sentence):
                if number_is_qualified(sentence, number.start(), number.end(), number.group()):
                    line = base_line + text[:sent_start + number.start()].count("\n")
                    add_issue(issues, path, line, "number-citation",
                              "numbers with a currency, percent, unit or year need a same-sentence tag")
                    break


def normalized_column(value):
    text = re.sub(r"[`*_]", "", value.strip().lower())
    text = re.sub(r"[_\s]+", " ", text)
    aliases = {"source id": "id", "accessed date": "accessed", "verbatim quote": "quote"}
    return aliases.get(text, text)


def valid_source_url(value):
    if any(character.isspace() for character in value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and parsed.hostname is not None
            and parsed.username is None and parsed.password is None
            and (port is None or 1 <= port <= 65535))


def parse_sources(sections, kind, path, issues):
    citations = citation_ids(sections)
    if "Sources" not in sections:
        for citation, line in citations.items():
            add_issue(issues, path, line, "source-id-unknown", "citation %s has no Sources table" % citation)
        return
    data = sections["Sources"]
    source_lines = data["lines"]
    table_rows = table_row_columns([line for _, line in source_lines])
    table = [source_lines[index] for index in sorted(table_rows)]
    if len(table) < 2 or not is_separator_row(table[1][1]):
        add_issue(issues, path, data["line"], "sources-schema", "Sources needs a headed Markdown table")
        return
    header_line, header = table[0]
    columns = [normalized_column(cell) for cell in table_cells(header)]
    if len(columns) != len(set(columns)):
        add_issue(issues, path, header_line, "sources-schema", "Sources table has duplicate columns")
        return
    missing = sorted(SOURCE_COLUMNS - set(columns))
    if missing:
        add_issue(issues, path, header_line, "sources-schema",
                  "Sources table is missing columns: %s" % ", ".join(missing))
        return
    positions = {name: columns.index(name) for name in SOURCE_COLUMNS}
    sources = {}
    urls = set()
    rows = 0
    primary_sources = 0
    for line_no, line in table[2:]:
        if is_separator_row(line):
            continue
        cells = table_cells(line, len(columns))
        rows += 1
        if len(cells) < len(columns):
            add_issue(issues, path, line_no, "sources-schema", "source row has fewer cells than the header")
            continue
        values = {key: cells[index].strip() for key, index in positions.items()}
        source_id, is_primary = validate_source_row(values, line_no, path, issues, sources)
        if source_id:
            sources[source_id] = line_no
        primary_sources += is_primary
        urls.add(values["url"])
    if kind in ("research", "study") and rows < 3:
        add_issue(issues, path, header_line, "sources-minimum", "%s documents need at least three sources" % kind)
    if kind == "research" and primary_sources < 1:
        add_issue(issues, path, header_line, "sources-minimum", "research documents need at least one primary source")
    if kind == "study" and len(urls) < 3:
        add_issue(issues, path, header_line, "sources-minimum", "studies need three distinct source URLs")
    for source_id, line in sources.items():
        if source_id not in citations:
            add_issue(issues, path, line, "source-id-uncited", "listed source %s is not cited" % source_id)
    for citation, line in citations.items():
        if citation not in sources:
            add_issue(issues, path, line, "source-id-unknown", "citation %s has no Sources row" % citation)


def validate_source_row(values, line, path, issues, known_sources):
    source_id = normalize_source_id(values["id"])
    if not source_id:
        add_issue(issues, path, line, "source-field", "source id must use S followed by digits")
        return None, False
    if source_id in known_sources:
        add_issue(issues, path, line, "source-field", "source id %s is duplicated" % source_id)
        return None, False
    if not valid_source_url(values["url"]):
        add_issue(issues, path, line, "source-field", "source URL must be an absolute http or https URL")
    if not values["publisher"].strip():
        add_issue(issues, path, line, "source-field", "source publisher is required")
    source_kind = values["kind"].lower()
    if source_kind not in ("primary", "secondary", "tertiary"):
        add_issue(issues, path, line, "source-field", "source kind must be primary, secondary or tertiary")
    if not is_iso_date(values["accessed"]):
        add_issue(issues, path, line, "source-field", "accessed date must use ISO YYYY-MM-DD form")
    quote = values["quote"].strip().strip('"')
    if not quote:
        add_issue(issues, path, line, "source-field", "a verbatim quote is required")
    if word_count(quote) > 25:
        add_issue(issues, path, line, "source-quote-length", "source quote exceeds 25 words")
    return source_id, source_kind == "primary"


def normalize_source_id(value):
    text = value.strip()
    match = re.fullmatch(r"\[(S\d+)\]|(S\d+)", text)
    return (match.group(1) or match.group(2)) if match else None


def citation_ids(sections):
    citations = {}
    for name, data in sections.items():
        if name == "Sources":
            continue
        for line_no, text in data["lines"]:
            for match in CITATION.finditer(text):
                citations.setdefault(match.group()[1:-1], line_no)
    return citations


def validate_document(path, root, expected):
    issues = []
    relative = path.relative_to(root)
    display = relative.as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        add_issue(issues, display, 1, "read", "could not read UTF-8 document")
        return issues
    lines = text.splitlines()
    fields, field_lines, body_start = parse_front_matter(lines, display, issues)
    validate_front_matter(fields, field_lines, expected, display, issues)
    if expected is None:
        return issues
    sections = parse_sections(lines, body_start, expected, display, issues)
    check_placeholders(lines, sections, display, issues)
    check_citation_tags(sections, display, issues)
    check_number_citations(sections, display, issues)
    parse_sources(sections, expected, display, issues)
    return issues


def document_paths(root):
    found = []
    folders = (("research", "research"), ("competitors", "study"), ("brand", "study"),
               ("memos", "memo"), ("plans", "plan"), ("outbox/drafts", "outreach"))
    for folder, kind in folders:
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            if kind == "memo" and path.name.endswith(".critique.md"):
                continue
            found.append((path, kind))
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(),
                        help="business repository root (defaults to the current directory)")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir():
        print("root:1: root: repository root is not a directory", file=sys.stderr)
        return 2
    issues = []
    paths = document_paths(root)
    for path, kind in paths:
        issues.extend(validate_document(path, root, kind))
    issues.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    for path, line, rule, message in issues:
        print("%s:%d: %s: %s" % (path, line, rule, message))
    if issues:
        return 1
    print("Prose check passed: %d document(s)" % len(paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
