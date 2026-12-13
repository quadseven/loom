"""A ticket ships closed only when every acceptance criterion has evidence.

An audit of 2026-10-22 found at least 12 tickets in the private deployment
repo, and many more in other repos, closed as completed with live criteria
never checked: a release roller "enabled" while it stayed paused, a cost
run-rate "recorded" by a runbook that says the run never happened, a model
verdict produced by a simulated run, an RBAC check against a service account
that does not exist. Two paths closed them: the station's done close (a
shipped ticket whose Live line names no log string) and a verify lane's proof
(verify lanes run with no network, so their evidence for a live criterion is
prose). Lanes also ticked live boxes in their pull request bodies with
nothing running.

Each acceptance criterion is one of three kinds (`kind`):

- code: met by the merged change itself (a test, a file, a behavior in the
  code). Its evidence is the merge the station shipped.
- live: met only on a running system: a `Live:` line, a check on a host or
  network (bus/operator_hold.py), a box that names live, deployed or
  production behavior, a time window or an observed event (bus/claimed.py),
  or a criterion that names a line or cast in a named log, a value that
  changes over time, or a row that moves off a number. Its evidence is a
  passing station live check (`run`), and nothing else: a tick in the ticket
  or pull request body, or a lane's prose, is not.
- operator: an action only a person takes: the operator signs off, approves
  or does a step by hand, or a check on a handset. It never closes on its
  own: the ticket goes to the operator. A decision box (`decision`) is one:
  its text starts with "Operator decides" or "Decision:", or carries
  DECISION_MARKER. Only an operator ticks it; a lane's tick is reverted
  (`decision_ticks`, `untick`). On 2026-10-21 a lane's no-change report
  ticked one with no operator having decided anything, and every later step
  read the tick as a settled decision.

A live criterion that names a check Loom can run (`check_of`) gets one: an
`https://` URL fetched with GET, a `gh api <path>` read through the station's
GitHub client, or a read-only `kubectl get ...` / `kubectl rollout status ...`
(never a secret, never another cluster's credentials). The criterion's other
backticked or double-quoted strings must appear in the answer. The result is
kept in the station's state and written to the ticket's status. A live
criterion with no runnable check or a failed check stays in the verify
queue with its missing evidence or finding recorded. The brain reads the
available logs, running system, or code and records what it finds.

Only unticked operator criteria raise an ask. An ask is made once per set
of criteria (`criteria_key`).
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import urllib.parse
from typing import Any, Callable, List, NamedTuple, Optional, Sequence, Tuple

from . import claimed, operator_hold, proof, tickets
from .github_lite import GitHubError

CODE = "code"
LIVE = "live"
OPERATOR = "operator"
KINDS = (CODE, LIVE, OPERATOR)

# An action only a person takes. A criterion that names a test is code even
# when it mentions the operator ("the test shows the operator's ask").
OPERATOR_RE = re.compile(
    r"\b(?:the|an) operator\b(?! ask)|\ba person\b|\bby hand\b|\bmanually\b"
    r"|\bsigns? off\b|\bsign-?off\b|\bapprov(?:es|ed|al)\b|\bhandsets?\b"
    r"|\bon (?:a|the) (?:phone|tablet)\b|\baccepts? the\b[^.\n]{0,40}\bdialog\b", re.I)
# A box that asks the operator for a decision (loom#2029).
DECISION_RE = re.compile(r"^\W*(?:(?:the|an) )?operators? decides?\b|^\W*decision\s*:", re.I)
DECISION_MARKER = "<!-- loom:decision -->"
TEST_RE = re.compile(r"\btests?\b|\btest_\w+|\bfails? on main\b", re.I)
# Words that ask for something done or seen on a running system, beyond the
# wide live-box words bus/claimed.py reads: an imperative verify, a result
# recorded on the ticket, a measurement, a round trip, a reboot, a refusal
# seen, a pod's behavior, a line or cast in a named log, a value that rises
# over time, a row that moves off a number. Each one closed a ticket wrongly
# in the audit.
LIVE_WORDS_RE = re.compile(
    r"^\W*(?:verify|confirm|observe|measure|retrieve|prove|demonstrate)\b"
    r"|\b(?:recorded|record|documented|posted)\b[^.\n]{0,80}\b(?:in|on) the (?:issue|ticket)\b"
    r"|\bmeasur(?:e|ed|es|ing|ement)\b|\brun-?rate\b|\bround[- ]trip\b"
    r"|\bacross (?:a )?reboots?\b|\b(?:is|are) (?:denied|rejected|refused)\b"
    r"|\bverified\b|\bverification\b|\bscored on\b|\bfirst automatic\b"
    r"|\brolls? (?:within|automatically)\b|\bend[- ]to[- ]end\b"
    r"|\bcompletes\b[^.\n]{0,60}\b(?:thread|request|run|job)\b"
    r"|\b(?:the|a|its) pods?\b[^.\n]{0,40}\b(?:obtains?|sends?|serves?|becomes? ready|runs? on)\b"
    r"|\bcanar(?:y|ies)\b[^.\n]{0,40}\bpass(?:es)?\b"
    r"|\b(?:seen|appears?|preceded by|shows?|observed)\b[^.\n]{0,80}\bin (?:the|a) (?:[\w.-]+ )?logs?\b"
    r"|\bday[- ]over[- ]day\b"
    r"|\b(?:rises?|grows?)\b[^.\n]{0,80}\b(?:over time|each day|per day|daily)\b"
    r"|\bmov(?:e|es|ed|ing) off \d+\b",
    re.I)

_TICKED_RE = re.compile(r"^\s*[-*] \[([xX])\]\s+(.*?)\s*$")
URL_RE = re.compile(r"\bhttps://[^\s`\"'<>)]+")
_SPAN_RE = re.compile(r"`([^`\n]+)`|\"([^\"\n]+)\"")
_GH_WRITE = re.compile(r"(?:^|\s)(?:-X|--method|-f|-F|--field|--raw-field|--input|-H|--header)\b")
_KUBECTL_RESOURCES = frozenset((
    "pod", "pods", "po",
    "deployment", "deployments", "deploy",
    "cronjob", "cronjobs", "cj",
    "job", "jobs",
    "service", "services", "svc",
    "statefulset", "statefulsets", "sts",
    "daemonset", "daemonsets", "ds",
    "ingress", "ingresses", "ing",
    "configmap", "configmaps", "cm",
    "node", "nodes", "no",
    "namespace", "namespaces", "ns",
    "replicaset", "replicasets", "rs",
    "hpa", "horizontalpodautoscaler", "horizontalpodautoscalers",
))
_KUBECTL_LONG_FLAGS = frozenset((
    "--namespace", "--selector", "--field-selector", "--timeout", "--output",
))
_KUBECTL_SHORT_FLAGS = frozenset(("-n", "-l", "-o"))
_KUBECTL_OUTPUT_FORMATS = frozenset(("json", "yaml", "name", "wide"))
_KUBECTL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
CHECK_TIMEOUT = 30
BODY_LIMIT = 1 << 20
ASK_SHOWN = 4
ASK_WIDTH = 160


class Check(NamedTuple):
    """One runnable check: kind (url, gh or kubectl), the target (a URL, an
    API path or an argv string) and the strings the answer must contain."""
    kind: str
    target: str
    expects: Tuple[str, ...]


def kind(text: str) -> str:
    """The kind of one acceptance criterion: code, live or operator."""
    clean = " ".join((text or "").split())
    if decision(clean):
        return OPERATOR
    if tickets.LIVE_CRITERION_RE.match(clean):
        return LIVE
    if TEST_RE.search(clean):
        return CODE
    if OPERATOR_RE.search(clean):
        return OPERATOR
    if (LIVE_WORDS_RE.search(clean) or operator_hold.network_check(clean)
            or claimed.live_box(clean)):
        return LIVE
    return CODE


def decision(text: str) -> bool:
    """Whether one acceptance criterion asks the operator for a decision:
    its text starts with "Operator decides" or "Decision:", or it carries
    DECISION_MARKER. Only an operator ticks one."""
    clean = " ".join((text or "").split())
    return bool(DECISION_RE.match(clean)) or DECISION_MARKER in (text or "")


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def open_decisions(body: str) -> List[str]:
    """The texts of the body's unticked decision boxes."""
    return [text for checked, text in proof.criteria(body or "")
            if not checked and decision(text)]


def decision_ticks(before: str, after: str) -> List[str]:
    """The decision boxes ticked in `after` that `before` (the ticket body a
    lane was briefed with) had unticked: ticked while the lane ran."""
    was_open = {_norm(t) for t in open_decisions(before)}
    return [text for checked, text in proof.criteria(after or "")
            if checked and decision(text) and _norm(text) in was_open]


def untick(body: str, texts: Sequence[str]) -> str:
    """The body with each acceptance criterion named in `texts` unticked;
    every other line, and the body's line endings, stay as they were."""
    wanted = {_norm(t) for t in texts}
    out: List[str] = []
    inside = False
    for line in (body or "").split("\n"):
        if line.startswith("## "):
            inside = line.strip() == "## Acceptance criteria"
        match = _TICKED_RE.match(line.rstrip("\r")) if inside else None
        if match and _norm(match.group(2)) in wanted:
            line = line[:match.start(1)] + " " + line[match.end(1):]
        out.append(line)
    return "\n".join(out)


def key(text: str) -> str:
    """A short stable key for one criterion's text."""
    return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()[:16]


def live_criteria(body: str) -> List[str]:
    """The ticket's live criteria, read as the brief reads them: the texts its
    Proof checks section marks as proved by the verify run after the change
    ships (tickets.proof_checks), which a lane never ticks."""
    return [text for text in tickets._criteria_texts(body or "") if kind(text) == LIVE]


def needing_evidence(body: str) -> List[Tuple[str, str]]:
    """(kind, text) for each live or operator criterion of the ticket, ticked
    or not: a tick is nobody's evidence."""
    out = []
    for _, text in proof.criteria(body or ""):
        found = kind(text)
        if found != CODE:
            out.append((found, text))
    return out


def open_operator_criteria(body: str) -> List[str]:
    """Operator criteria that still need someone to act."""
    return [text for checked, text in proof.criteria(body)
            if not checked and kind(text) == OPERATOR]


def unverified(body: str, passed: Sequence[str]) -> List[Tuple[str, str]]:
    """The live and operator criteria with no station evidence; `passed`
    holds the keys of criteria the station checked itself: a passing live
    check, or the ticket's Live line when the station's own log command found
    its strings (the station hands a ticket to a verify run only then). An
    operator criterion is never verified by Loom."""
    done = set(passed)
    return [(k, t) for k, t in needing_evidence(body) if k == OPERATOR or key(t) not in done]


def criteria_key(body: str) -> str:
    """A short stable key for the ticket's acceptance criteria, ticks
    included: it changes when a criterion is added, removed, reworded or
    ticked, and not when another part of the body (a status line) does."""
    lines = ["%s %s" % ("x" if checked else " ", " ".join(text.split()))
             for checked, text in proof.criteria(body or "")]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]


def _spans(text: str) -> List[str]:
    return [a or b for a, b in _SPAN_RE.findall(text or "")]


def check_of(text: str) -> Optional[Check]:
    """The runnable check a live criterion names, or None."""
    spans = _spans(text)
    for span in spans:
        found = _command(span.strip())
        if found is not None:
            rest = tuple(s for s in spans if s != span)
            return found._replace(expects=rest)
    url = URL_RE.search(_SPAN_RE.sub(" ", text or ""))
    if url:
        target = url.group(0).rstrip(".,;:")
        return Check("url", target, tuple(s for s in spans if target not in s))
    return None


def _valid_kubectl_output(value: str) -> bool:
    """Whether a `-o`/`--output` value is a safe read-only format."""
    if value in _KUBECTL_OUTPUT_FORMATS:
        return True
    return value.startswith("jsonpath=") and len(value) > len("jsonpath=")


def _consume_kubectl_long_flag(argv: Sequence[str], index: int) -> Optional[int]:
    token = argv[index]
    if "=" in token:
        flag, value = token.split("=", 1)
        next_index = index + 1
    else:
        flag = token
        if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
            return None
        value = argv[index + 1]
        next_index = index + 2
    if flag not in _KUBECTL_LONG_FLAGS or not value:
        return None
    if flag == "--output" and not _valid_kubectl_output(value):
        return None
    return next_index


def _consume_kubectl_short_flag(argv: Sequence[str], index: int) -> Optional[int]:
    token = argv[index]
    if len(token) < 2 or token[:2] not in _KUBECTL_SHORT_FLAGS:
        return None
    flag = token[:2]
    if len(token) > 2:
        value = token[3:] if token[2] == "=" else token[2:]
        next_index = index + 1
    else:
        if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
            return None
        value = argv[index + 1]
        next_index = index + 2
    if not value:
        return None
    if flag == "-o" and not _valid_kubectl_output(value):
        return None
    return next_index


def _valid_kubectl_resource_part(part: str) -> Optional[bool]:
    """Validate one comma-separated resource token; return True if it carries `/name`,
    False if it is a bare resource type, or None if disallowed."""
    if not part:
        return None
    if "/" in part:
        resource, _, name = part.partition("/")
        if resource.lower() not in _KUBECTL_RESOURCES or not _KUBECTL_NAME_RE.fullmatch(name):
            return None
        return True
    return False if part.lower() in _KUBECTL_RESOURCES else None


def _valid_kubectl_positionals(positionals: Sequence[str], rollout: bool) -> bool:
    if not positionals or len(positionals) > 2:
        return False
    parts = positionals[0].split(",")
    if rollout and len(parts) != 1:
        return False
    has_slash = False
    for part in parts:
        slashed = _valid_kubectl_resource_part(part)
        if slashed is None:
            return False
        has_slash = has_slash or slashed
    if len(positionals) == 2:
        return (not has_slash and len(parts) == 1
                and bool(_KUBECTL_NAME_RE.fullmatch(positionals[1])))
    return not rollout or has_slash


def _validate_kubectl_argv(argv: Sequence[str]) -> Optional[List[str]]:
    """Return a validated read-only `kubectl` argv list, or None if disallowed."""
    if len(argv) < 3 or argv[0] != "kubectl":
        return None
    if argv[1] == "get":
        index, rollout = 2, False
    elif argv[1:3] == ["rollout", "status"]:
        index, rollout = 3, True
    else:
        return None
    positionals: List[str] = []
    while index < len(argv):
        token = argv[index]
        if token.startswith("--"):
            next_index = _consume_kubectl_long_flag(argv, index)
        elif token.startswith("-"):
            next_index = _consume_kubectl_short_flag(argv, index)
        else:
            positionals.append(token)
            next_index = index + 1
        if next_index is None:
            return None
        index = next_index
    if not _valid_kubectl_positionals(positionals, rollout):
        return None
    return list(argv)


def _kubectl_argv(span: str) -> Optional[List[str]]:
    try:
        argv = shlex.split(span)
    except ValueError:
        return None
    return _validate_kubectl_argv(argv)


def _command(span: str) -> Optional[Check]:
    if URL_RE.fullmatch(span):
        return Check("url", span.rstrip(".,;:"), ())
    try:
        argv = shlex.split(span)
    except ValueError:
        return None
    if len(argv) >= 3 and argv[:2] == ["gh", "api"] and argv[2].startswith(("/", "repos/")) \
            and not _GH_WRITE.search(span) and len(argv) == 3:
        return Check("gh", "/" + argv[2].lstrip("/"), ())
    if _validate_kubectl_argv(argv) is not None:
        return Check("kubectl", span, ())
    return None


def _fetch(url: str, timeout: int) -> Tuple[int, str, str]:
    """(status, body, Location header) of a GET of an https URL over an
    HTTPS connection; any other scheme (file:, http:, a custom one) is
    refused, and redirects are not followed."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("a live check fetches https URLs only")
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    import http.client  # here, not at the top: a lane imports this module and fetches nothing
    conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": "loom-live-check"})
        answer = conn.getresponse()
        return (int(answer.status), answer.read(BODY_LIMIT).decode("utf-8", "replace"),
                str(answer.getheader("Location") or ""))
    finally:
        conn.close()


def _status_named(expect: str, status: int, location: str) -> bool:
    """Whether an expected string names this exact status or Location."""
    return expect in (str(status), "HTTP %d" % status) or bool(location and expect == location)


def _url_result(check: Check, status: int, text: str, location: str) -> Tuple[bool, str]:
    """(passed, seen) for a fetched URL. Only a 2xx passes: a redirect is not
    followed, so a 3xx (a login or error page behind it) fails, unless every
    expected string names that exact status or Location."""
    seen = "HTTP %d" % status
    if 300 <= status < 400:
        if check.expects and all(_status_named(e, status, location) for e in check.expects):
            return True, seen + ", found %s" % ", ".join("`%s`" % e for e in check.expects)
        return False, seen + " (redirect not followed)"
    missing = [e for e in check.expects if e not in text and not _status_named(e, status, "")]
    if missing:
        return False, "%s, missing %s" % (seen, ", ".join("`%s`" % m for m in missing))
    found = ", found %s" % ", ".join("`%s`" % e for e in check.expects) if check.expects else ""
    return 200 <= status < 300, seen + found


def run(check: Check, gh: Any,
        fetch: Optional[Callable[[str, int], Tuple[int, str, str]]] = None,
        runner: Optional[Callable[..., Any]] = None) -> Tuple[bool, str]:
    """(passed, what was seen) for one check. What was seen names the status
    or exit code and the strings found or missing, never the answer itself:
    it is written to the ticket."""
    import http.client
    fetch = fetch or _fetch
    runner = runner or subprocess.run
    try:
        if check.kind == "url":
            return _url_result(check, *fetch(check.target, CHECK_TIMEOUT))
        if check.kind == "gh":
            text = json.dumps(gh.rest("GET", check.target).data)
            seen, ok = "GitHub answered", True
        elif check.kind == "kubectl":
            argv = _kubectl_argv(check.target)
            if argv is None:
                raise ValueError("kubectl command is not allowed")
            done = runner(argv, capture_output=True, text=True,
                          timeout=CHECK_TIMEOUT, check=False)
            text, ok = str(done.stdout or ""), done.returncode == 0
            seen = "exit %d" % done.returncode
        else:
            raise ValueError("unknown check kind")
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError,
            GitHubError) as err:
        # A check that cannot run is a failed check, said on the ticket by
        # its kind only: the message may hold a private address.
        return False, "the check could not run (%s)" % type(err).__name__
    missing = [e for e in check.expects if e not in text]
    if missing:
        return False, "%s, missing %s" % (seen, ", ".join("`%s`" % m for m in missing))
    found = ", found %s" % ", ".join("`%s`" % e for e in check.expects) if check.expects else ""
    return ok, seen + found


# The old verification openings remain readable on existing tickets.
ASK_OPENING = ("This ticket shipped, but Loom closes a ticket only when every "
               "acceptance criterion has evidence")
OPERATOR_ASK_OPENING = "This shipped ticket needs an operator action"


def is_verification_ask(text: Any) -> bool:
    """`text` is a legacy station verification tag."""
    body = " ".join(str(text or "").split())
    return (ASK_OPENING in body
            or "The station could not verify the prose Live criterion." in body)


def ask(criteria: Sequence[str]) -> str:
    """The one ask for the shipped ticket's unticked operator criteria."""
    lines = [" ".join(text.split())[:ASK_WIDTH] for text in criteria[:ASK_SHOWN]]
    more = " and %d more" % (len(criteria) - ASK_SHOWN) if len(criteria) > ASK_SHOWN else ""
    return ("Kind: decision\n%s: %s%s. Complete each action and tick its criterion "
            "once it holds." % (OPERATOR_ASK_OPENING, "; ".join(lines), more))


def lane_ticks(ticket_body: str, pull_body: str) -> List[str]:
    """The ticket's live and operator criteria a lane ticked in its pull
    request body: only the verifier ticks those."""
    wanted = {" ".join(t.split()).casefold() for _, t in needing_evidence(ticket_body)}
    return [text for checked, text in proof.criteria(pull_body or "")
            if checked and " ".join(text.split()).casefold() in wanted]
