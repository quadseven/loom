"""The human line beyond GitHub: hold permanent deletion through a CLI that a
Claude lane's agent runs (docs/HUMAN-LINE.md, loom#3849).

bus/shadow.py holds Loom's irreversible GitHub writes. This module holds the
first class outside GitHub, in the same shape: one choke point classifies the
call, a held call does not run, and it is recorded with its full parameters
for the operator to clear or deny.

The choke point is a Claude Code PreToolUse hook on the Bash tool.
lanes/agent_cli.sh passes it to every Claude lane run with --settings (built
by `settings` below), so every shell command the lane's agent sends is read
here before it runs. The held class is permanent deletion through a cloud,
cluster, registry or infrastructure CLI (PROGRAMS): a deletion verb in the
first positional arguments, or a deletion flag. A command behind a wrapper
(sudo, env, timeout, xargs, ...), a shell's -c string, eval, $(...) or
backticks is read through. A command that names the hold's own clear or deny,
or the ledger file, is held too.

The ledger is an append-only JSONL file: LOOM_HUMAN_LINE_LEDGER, else
$LOOM_HOME/state/human-line/ledger.jsonl. Each line is one event about one
call id (a hash of the working folder and the command): `held` (with the full
command, folder, source and class), `clear` or `deny` (the operator's answer),
or `used` (a cleared call ran, once). A cleared call runs the next time the
agent sends it, and is held again after that.

The hold fails closed, like the shadow gate: an unset ledger path, a ledger
that cannot be read or has a line that is not a JSON object, a ledger that
cannot be written (when a clearance is used), a hook input that is not the
JSON Claude Code sends, and any error in the hook all hold the call. A
command outside the class runs whatever the ledger's state.

    python3 -m bus.human_line list [--json] [--all]
    python3 -m bus.human_line clear ID
    python3 -m bus.human_line deny ID
    python3 -m bus.human_line hook [--source S] [--ledger PATH]   # exit 2: held
    python3 -m bus.human_line settings --root DIR [--source S] [--ledger PATH]
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shlex
import sys
import time
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

LEDGER = "LOOM_HUMAN_LINE_LEDGER"
HELD, CLEAR, DENY, USED = "held", "clear", "deny", "used"
DELETION, SELF_CLEAR, LEDGER_WRITE, UNREADABLE = (
    "permanent-deletion", "self-clear", "ledger-write", "unreadable-command")
# The hook's input is one JSON object; anything larger is not Claude Code's.
MAX_INPUT = 1 << 20
# The command kept in a held record. Claude Code's Bash commands are far
# shorter; the cap only keeps one line of the ledger readable.
MAX_COMMAND = 8000
_SOURCE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ID_RE = re.compile(r"^[0-9a-f]{12}$")

# The CLIs whose deletion verbs the first class holds: cloud, cluster,
# registry, object store and infrastructure-as-code tools.
PROGRAMS = frozenset((
    "aws", "kubectl", "oc", "helm", "gcloud", "gsutil", "az", "oci", "doctl",
    "terraform", "tofu", "pulumi", "crane", "skopeo", "regctl", "rclone", "mc"))
# A positional argument that deletes: `aws s3 rm`, `gcloud ... delete`,
# `helm uninstall`, `terraform destroy`, `aws ec2 terminate-instances`,
# `aws kms schedule-key-deletion`, `oci os object bulk-delete`.
_VERB = re.compile(
    r"^(?:delete|del|rm|rb|rmdir|rmdirs|purge|destroy|uninstall|un|deletefile|cleanup"
    r"|bulk-delete|delete-batch|delete-all)$"
    r"|^(?:delete|batch-delete|bulk-delete|terminate|deregister|purge|destroy)-"
    r"|^schedule-key-deletion$")
# A flag that deletes: `aws s3 sync --delete`, `kubectl apply --prune`,
# `terraform apply -destroy`, `mc mirror --remove`.
_FLAG = re.compile(r"^(?:--delete(?:-[a-z-]+)?|--prune|-{1,2}destroy|--remove)(?:=.*)?$")
# Verbs that delete only with a flag: kubectl replace --force deletes first;
# rclone sync deletes what the source lacks.
_VERB_WITH_FLAG = {("kubectl", "replace"): "--force", ("oc", "replace"): "--force"}
_ALWAYS = {("rclone", "sync"), ("rclone", "move")}
# How many positional arguments to read for the verb: deep enough for
# `gcloud beta compute instances delete` and `az network vnet subnet delete`.
POSITIONS = 5

_SHELLS = frozenset(("sh", "bash", "zsh", "dash", "ksh", "fish"))
_KEYWORDS = frozenset(("if", "then", "else", "elif", "do", "while", "until", "!", "{", "}",
                       "time", "fi", "done", "in", "case", "esac", "for", "select"))
# Wrappers that run the command after them, and their options that take a value.
_WRAPPERS: Dict[str, Tuple[str, ...]] = {
    "sudo": ("-u", "-g", "-p", "-C", "-D", "-h", "-U", "-r", "-t", "-T"),
    "doas": ("-u", "-C"), "env": ("-u", "-C", "-S", "--unset", "--chdir"),
    "timeout": ("-s", "-k", "--signal", "--kill-after"), "nice": ("-n", "--adjustment"),
    "nohup": (), "command": (), "exec": ("-a",), "stdbuf": ("-i", "-o", "-e"),
    "xargs": ("-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a"), "watch": ("-n", "-d"),
    "setsid": (), "ionice": ("-c", "-n", "-p"), "caffeinate": ("-t", "-w"),
    "chronic": (), "unbuffer": (), "builtin": (),
}
# A wrapper's own first positional argument, before the command.
_WRAPPER_ARG = frozenset(("timeout",))
_REDIRECTS = frozenset((">", ">>", "<", ">&", "&>", "<<", "<<<", ">|", "&>>", "<&"))
_PUNCT = ";&|()<>"
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SELF = re.compile(r"\bhuman_line\b[\s\S]*\b(?:clear|deny)\b")
_ANY_PROGRAM = re.compile(r"(?<![\w.-])(%s)(?![\w.-])" % "|".join(sorted(PROGRAMS)))
_ANY_VERB = re.compile(r"(?<![\w.-])(delete[\w-]*|rm|rb|purge|destroy|uninstall|terminate-[\w-]+)(?![\w.-])")


class Held(NamedTuple):
    """A command the hold covers: its class, the program and what deletes."""
    kind: str
    program: str
    verb: str


class StateError(Exception):
    """The ledger cannot be read: the hold treats every call in the class as held."""


def _tokens(command: str) -> List[str]:
    lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=_PUNCT)
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _segments(tokens: Sequence[str]) -> List[List[str]]:
    """The simple commands in a token list: split at control operators, with
    each redirection and its target dropped."""
    segments: List[List[str]] = [[]]
    skip = False
    for token in tokens:
        if skip:
            skip = False
        elif token in _REDIRECTS or (token.endswith(("<", ">")) and set(token) <= set(_PUNCT)):
            skip = True
        elif set(token) <= set(_PUNCT):
            segments.append([])
        else:
            segments[-1].append(token)
    return [s for s in segments if s]


def _word(token: str) -> str:
    """A command word as the shell would see it: no leading backtick, `$(` or
    `(`, no trailing backtick, and the program's own name without its folder."""
    word = token.lstrip("`$(").rstrip("`)")
    return word.rsplit("/", 1)[-1]


def _skip_wrapper(name: str, words: Sequence[str], at: int) -> int:
    """The index of the command a wrapper at words[at] runs."""
    takes_value = _WRAPPERS[name]
    at += 1
    while at < len(words):
        word = words[at]
        if word == "--":
            return at + 1
        if word in takes_value:
            at += 2
        elif word.startswith("-") or (name == "env" and _ASSIGN.match(word)):
            at += 1
        else:
            break
    if name in _WRAPPER_ARG:
        at += 1
    return at


def _command_at(words: Sequence[str]) -> int:
    """The index of the program a simple command runs, past assignments,
    shell keywords and wrappers; len(words) when there is none."""
    at = 0
    while at < len(words):
        word = words[at]
        name = _word(word)
        if _ASSIGN.match(word) or word in _KEYWORDS:
            at += 1
        elif name in _WRAPPERS:
            at = _skip_wrapper(name, words, at)
        else:
            return at
    return at


def _positional(args: Sequence[str]) -> List[str]:
    """The first POSITIONS arguments that are not flags and not a path, URL,
    key=value or dotted name (where a word like `delete-me` is data)."""
    found = []
    for arg in args:
        if arg.startswith("-") or any(c in arg for c in "/:=.@"):
            continue
        found.append(arg)
        if len(found) == POSITIONS:
            break
    return found


def _deletes(program: str, args: Sequence[str]) -> Optional[str]:
    """What deletes in a covered program's arguments, or None."""
    positional = _positional(args)
    for word in positional:
        if _VERB.match(word):
            return word
        if (program, word) in _ALWAYS:
            return word
        flag = _VERB_WITH_FLAG.get((program, word))
        if flag and any(a == flag or a.startswith(flag + "=") for a in args):
            return "%s %s" % (word, flag)
    for arg in args:
        if _FLAG.match(arg):
            return arg.split("=", 1)[0]
    return None


def _inner(words: Sequence[str]) -> List[str]:
    """The command strings inside $(...) and backticks in these words."""
    found = []
    for word in words:
        for match in re.finditer(r"\$\((.*)\)|`([^`]*)`", word, re.S):
            found.append(match.group(1) or match.group(2) or "")
    return found


def _shell_string(name: str, words: Sequence[str], at: int) -> Optional[str]:
    """The string a shell's -c or eval runs, or None."""
    if name == "eval":
        return " ".join(words[at + 1:])
    if name not in _SHELLS:
        return None
    for index in range(at + 1, len(words) - 1):
        word = words[index]
        if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            return words[index + 1]
    return None


def _classify_segment(words: Sequence[str], depth: int) -> Optional[Held]:
    at = _command_at(words)
    if at >= len(words):
        return None
    name = _word(words[at])
    if name in PROGRAMS:
        verb = _deletes(name, words[at + 1:])
        if verb:
            return Held(DELETION, name, verb)
    nested = _shell_string(name, words, at)
    if nested is not None:
        return classify(nested, depth + 1)
    return None


def classify(command: str, depth: int = 0) -> Optional[Held]:
    """The class a shell command falls in, or None when the hold lets it run.
    A command it cannot split into words is held when it names a covered
    program and a deletion word anywhere; otherwise it runs (the shell will
    refuse it too)."""
    if depth > 4:
        return Held(UNREADABLE, "", "nested too deep")
    if _SELF.search(command):
        return Held(SELF_CLEAR, "bus.human_line", "clear or deny")
    try:
        tokens = _tokens(command)
    except ValueError:
        program, verb = _ANY_PROGRAM.search(command), _ANY_VERB.search(command)
        if program and verb:
            return Held(UNREADABLE, program.group(1), verb.group(1))
        return None
    for words in _segments(tokens):
        found = _classify_segment(words, depth)
        for inner in _inner(words) if found is None else ():
            found = classify(inner, depth + 1)
            if found:
                break
        if found:
            return found
    return None


def ledger_path(env: Optional[Mapping[str, str]] = None, given: str = "") -> Optional[str]:
    """The ledger file, or None when nothing names one (the hold then holds
    every call in the class)."""
    values = os.environ if env is None else env
    if given:
        return given
    if values.get(LEDGER):
        return values[LEDGER]
    home = values.get("LOOM_HOME")
    if home:
        return os.path.join(home, "state", "human-line", "ledger.jsonl")
    return None


def call_id(command: str, cwd: str) -> str:
    """A call's id: the same command in the same folder is the same call."""
    return hashlib.sha256(("%s\0%s" % (cwd, command)).encode("utf-8", "replace")).hexdigest()[:12]


def read_events(path: str) -> List[Dict[str, Any]]:
    """Every event in the ledger, oldest first. A missing ledger is empty;
    one that cannot be read, or holds a line that is not a JSON object with
    an event and an id, raises StateError."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as err:
        raise StateError("the ledger cannot be read (%s)" % type(err).__name__) from err
    events = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as err:
            raise StateError("ledger line %d is not JSON" % number) from err
        if not isinstance(event, dict) or not isinstance(event.get("id"), str) \
                or event.get("event") not in (HELD, CLEAR, DENY, USED):
            raise StateError("ledger line %d is not a ledger event" % number)
        events.append(event)
    return events


def append_event(path: str, event: Mapping[str, Any]) -> None:
    """Add one event as one line, in one write. Raises OSError when it cannot."""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    line = (json.dumps(dict(event), sort_keys=True) + "\n").encode("utf-8")
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, line)
    finally:
        os.close(handle)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def last_event(events: Sequence[Mapping[str, Any]], ident: str) -> Optional[Mapping[str, Any]]:
    """The newest event about one call, or None."""
    for event in reversed(events):
        if event.get("id") == ident:
            return event
    return None


def _held_message(command: str, found: Held, ident: str, why: str) -> str:
    return ("human line: this command is held and did not run: %s (%s %s). %s "
            "Do not run it another way: report that it waits for a person "
            "(docs/HUMAN-LINE.md). Command: %s" % (
                found.kind, found.program, found.verb, why, command[:300]))


def decide(command: str, cwd: str, source: str, path: Optional[str]) -> Tuple[bool, str]:
    """(run it, the reason told to the agent when not). Writes a held record
    for a call in the class that is not cleared."""
    found = classify(command)
    if found is None and path and path in command:
        found = Held(LEDGER_WRITE, "", "names the ledger")
    if found is None:
        return True, ""
    if not path:
        return False, _held_message(command, found, "", "The hold's ledger is not set (LOOM_HOME), so nothing can clear it.")
    ident = call_id(command, cwd)
    try:
        last = last_event(read_events(path), ident)
    except StateError as err:
        return False, _held_message(command, found, ident, "The hold cannot read its state: %s." % err)
    verdict = (last or {}).get("event")
    if verdict == CLEAR:
        try:
            append_event(path, {"event": USED, "id": ident, "time": _now(), "source": source})
        except OSError as err:
            return False, _held_message(command, found, ident, "It was cleared, but its use cannot be recorded (%s)." % type(err).__name__)
        return True, ""
    if verdict == DENY:
        return False, _held_message(command, found, ident, "The operator denied it (call %s)." % ident)
    if verdict != HELD:
        record = {"event": HELD, "id": ident, "time": _now(), "class": found.kind,
                  "program": found.program, "verb": found.verb, "command": command[:MAX_COMMAND],
                  "cwd": cwd, "source": source}
        try:
            append_event(path, record)
        except OSError as err:
            return False, _held_message(command, found, ident, "Its record could not be written (%s)." % type(err).__name__)
    return False, _held_message(command, found, ident, "It waits for the operator as call %s." % ident)


def hook(stdin: str, source: str, path: Optional[str]) -> Tuple[int, str]:
    """A PreToolUse hook's answer: (0, "") lets the tool run, (2, reason)
    blocks it and tells the agent why. Input it cannot read is held."""
    try:
        data = json.loads(stdin)
    except ValueError:
        return 2, "human line: the hook input is not JSON, so the call is held."
    if not isinstance(data, dict):
        return 2, "human line: the hook input is not a JSON object, so the call is held."
    tool = data.get("tool_name")
    if isinstance(tool, str) and tool != "Bash":
        return 0, ""
    command = (data.get("tool_input") or {}).get("command") if isinstance(data.get("tool_input"), dict) else None
    if tool != "Bash" or not isinstance(command, str):
        return 2, "human line: the hook input names no Bash command, so the call is held."
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else ""
    allowed, reason = decide(command, cwd, source, path)
    return (0, "") if allowed else (2, reason)


def settings(root: str, source: str, ledger: str = "") -> str:
    """The --settings JSON that puts the hook in front of a Claude lane's Bash
    tool. A hook that fails in any way, or cannot start, exits 2: held."""
    if not os.path.isabs(root) or not os.path.isfile(os.path.join(root, "bus", "human_line.py")):
        raise ValueError("root is not a Loom checkout")
    if not _SOURCE_RE.match(source):
        raise ValueError("source must be a short slot name")
    command = "cd %s && python3 -EsB -m bus.human_line hook --source %s" % (
        shlex.quote(root), shlex.quote(source))
    if ledger:
        if not os.path.isabs(ledger) or "\n" in ledger:
            raise ValueError("ledger must be an absolute path")
        command += " --ledger %s" % shlex.quote(ledger)
    hook_entry = {"type": "command", "command": command + " || exit 2", "timeout": 30}
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook_entry]}]}})


def _pending(events: Sequence[Mapping[str, Any]], show_all: bool) -> List[Mapping[str, Any]]:
    """Each call's held record with its current state, newest last."""
    records: Dict[str, Dict[str, Any]] = {}
    for event in events:
        ident = event["id"]
        if event["event"] == HELD:
            records[ident] = dict(event, state=HELD)
        elif ident in records:
            records[ident]["state"] = event["event"]
    return [r for r in records.values() if show_all or r["state"] == HELD]


def answer(path: str, ident: str, verdict: str) -> str:
    """Record the operator's clear or deny for one held call; the message to
    print. Raises ValueError for an id with no held record."""
    if not _ID_RE.match(ident):
        raise ValueError("a call id is 12 hex characters (python3 -m bus.human_line list)")
    events = read_events(path)
    last = last_event(events, ident)
    allowed = (HELD, DENY) if verdict == CLEAR else (HELD, CLEAR)
    if last is None or last.get("event") not in allowed:
        raise ValueError("call %s is not waiting for a %s (state: %s)" % (
            ident, verdict, (last or {}).get("event", "unknown")))
    append_event(path, {"event": verdict, "id": ident, "time": _now(), "by": getpass.getuser()})
    return ("call %s cleared: it runs once, the next time the agent sends it" % ident
            if verdict == CLEAR else "call %s denied: it stays held" % ident)


def _print_list(path: str, args: argparse.Namespace) -> int:
    records = _pending(read_events(path), args.all)
    if args.json:
        print(json.dumps(records, indent=2, sort_keys=True))
        return 0
    if not records:
        print("no held calls")
    for record in records:
        print("%s  %s  %s  %s  %s\n    in %s\n    %s" % (
            record["id"], record.get("time", ""), record.get("state", ""), record.get("source", ""),
            record.get("class", ""), record.get("cwd", ""), record.get("command", "")))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m bus.human_line", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    listing = sub.add_parser("list", help="the held calls waiting for the operator")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--all", action="store_true", help="answered calls too")
    for verdict in (CLEAR, DENY):
        sub.add_parser(verdict, help="%s one held call" % verdict).add_argument("id")
    hooked = sub.add_parser("hook", help="the PreToolUse hook (stdin: Claude Code's JSON)")
    made = sub.add_parser("settings", help="print the --settings JSON for a Claude lane")
    made.add_argument("--root", required=True)
    for each in (hooked, made):
        each.add_argument("--source", default="claude")
        each.add_argument("--ledger", default="")
    for each in (listing,) + tuple(sub.choices[v] for v in (CLEAR, DENY)):
        each.add_argument("--ledger", default="")
    return parser


def _run_hook(args: argparse.Namespace) -> int:
    source = args.source if _SOURCE_RE.match(args.source) else "unknown"
    stdin = sys.stdin.read(MAX_INPUT + 1)
    if len(stdin) > MAX_INPUT:
        code, reason = 2, "human line: the hook input is too large, so the call is held."
    else:
        code, reason = hook(stdin, source, ledger_path(given=args.ledger))
    if reason:
        print(reason, file=sys.stderr)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "hook":
        return _run_hook(args)
    if args.cmd == "settings":
        print(settings(args.root, args.source, args.ledger))
        return 0
    path = ledger_path(given=args.ledger)
    if not path:
        print("no ledger: set LOOM_HOME or %s" % LEDGER, file=sys.stderr)
        return 1
    try:
        if args.cmd == "list":
            return _print_list(path, args)
        print(answer(path, args.id, args.cmd))
        return 0
    except (StateError, ValueError, OSError) as err:
        print("human line: %s" % err, file=sys.stderr)
        return 1


def _entry(argv: Optional[Sequence[str]] = None) -> int:
    """main(), except that a hook run which fails in any way holds the call."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] != ["hook"]:
        return main(argv)
    try:
        return main(argv)
    except BaseException as err:  # noqa: BLE001 - any failure in the hook holds the call
        print("human line: the hook failed (%s), so the call is held." % type(err).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(_entry())
