"""Batched CLI for lane runner helper steps.

Reduces cold python3 spawns in lanes/run_lane.sh by grouping contiguous
bus.* helper operations into a single stdlib Python process:

- ``pre-run``: writes the lane heartbeat (bus.lane_state) and optionally
  records the lane meter (bus.meter) in one process.
- ``publish``: runs intent + risk classification (bus.change_class,
  bus.risk_line), PR body composition and plan repair (bus.pr_repair,
  bus.hunt_plan, bus.bug_refs), public ref rewriting, live acceptance
  proof unticking (bus.live_proof), local live-cluster manifest probing
  (bus.live_cluster), and body signing (bus.signature) in one process,
  writing shell-safe files into --out-dir.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from . import (
    bug_refs,
    change_class,
    hunt_plan,
    lane_state,
    live_cluster,
    live_proof,
    meter,
    pr_repair,
    risk_line,
    signature,
    state_store,
)

OPERATOR_SECTION = "Operator steps before merge"
BUGS_SECTION = "Bugs discovered"
SENSITIVE_FILE = ".loom/sensitive-paths"
ISSUE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#[0-9]+$")
MODEL_KEY_RE = re.compile(r"^[A-Za-z0-9._:][A-Za-z0-9._:/@-]*$")
VALID_CLASSES = frozenset(("sensitive", "logic", "tests", "docs"))

# Dedicated exit code when live acceptance criteria verification fails closed.
LIVE_PROOF_ERROR_EXIT = 11


def _read_text(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _write_text(directory: str, name: str, content: str) -> None:
    with open(os.path.join(directory, name), "w", encoding="utf-8") as fh:
        fh.write(content)


def _git(tree: str, *args: str) -> str:
    cmd = ["git", "-C", tree, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _field(name: str, text: str) -> str:
    prefix = name + ": "
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):]
    return ""


def _section(heading: str, text: str) -> str:
    target = "## " + heading
    lines: List[str] = []
    active = False
    for line in text.splitlines():
        if line == target:
            active = True
            continue
        if active and re.match(r"^##? ", line):
            active = False
        if active and line.strip():
            lines.append(line)
    return "\n".join(lines)


def _criteria_section(text: str) -> str:
    lines: List[str] = []
    active = False
    for line in text.splitlines():
        lowered = line.rstrip(" \t").lower()
        if lowered in ("## acceptance criteria", "## acceptance"):
            active = True
            continue
        if active and re.match(r"^#+ ", line):
            active = False
        if active and line.strip():
            lines.append(line)
    return "\n".join(lines)


def _summary_change_lines(summary_text: str) -> str:
    lines: List[str] = []
    for line in summary_text.splitlines():
        if re.match(r"^#+ ", line):
            break
        lines.append(line)
    return "\n".join(lines)


def _parse_limited_models(models: str) -> Dict[str, int]:
    """Parse and validate the limited-models JSON fragment from the runner."""
    if not models.strip():
        return {}
    parsed = json.loads("{" + models + "}")
    if not isinstance(parsed, dict):
        raise ValueError("limited_models must be a JSON object")
    validated: Dict[str, int] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not MODEL_KEY_RE.fullmatch(key):
            raise ValueError("invalid model key in limited_models")
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError("invalid retry epoch in limited_models")
        validated[key] = val
    return validated


def run_pre_run(slot: str, available: bool, reason: str, retry: str = "",
                models: str = "", from_limit_file: str = "",
                meter_mode: str = "skip", codex_sessions: str = "",
                meter_lane: str = "", meter_out: str = "", meter_url: str = "",
                refresh: bool = False, stdin: Optional[TextIO] = None,
                now: Optional[float] = None) -> int:
    """Write the lane heartbeat and optionally record the lane meter."""
    home = os.environ.get("LOOM_HOME", "")
    if not home:
        print("lane_ops pre-run: LOOM_HOME is not set", file=sys.stderr)
        return 2
    try:
        limited_models = _parse_limited_models(models)
    except (json.JSONDecodeError, ValueError) as exc:
        print("lane_ops pre-run: invalid --models (%s)" % type(exc).__name__, file=sys.stderr)
        return 2
    ts = time.time() if now is None else now
    beat: Dict[str, object] = {
        "lane": slot,
        "at": int(ts),
        "available": available,
        "reason": reason,
        "limited_models": limited_models,
    }
    if retry.isascii() and retry.isdigit():
        beat["retry_at"] = int(retry)
        if not available and from_limit_file == "1":
            beat["from_limit_file"] = True
    path = os.path.join(home, "state", "usage", slot + ".json")
    state_store.FileStore().write_json(path, lane_state.heartbeat_fields(slot, beat, home))
    _run_pre_run_meter(meter_mode, codex_sessions, meter_lane, meter_out,
                       meter_url, refresh, stdin, ts)
    return 0


def _run_pre_run_meter(mode: str, codex_sessions: str, meter_lane: str,
                       meter_out: str, meter_url: str, refresh: bool,
                       stdin: Optional[TextIO], now: float) -> None:
    if mode == "skip" or not meter_out:
        return
    try:
        if mode == "codex":
            if refresh or not meter.fresh(meter_out, now):
                meter.write(meter_out, meter.codex_record(codex_sessions, now))
            return
        if mode == "api":
            if not refresh and meter.fresh(meter_out, now):
                return
            lines = (stdin or sys.stdin).read().splitlines()
            key = lines[0].strip() if lines else ""
            account = lines[1].strip() if len(lines) > 1 else ""
            url = meter_url or None
            meter.write(meter_out, meter.read(meter_lane, key, account, now, dict(os.environ), url))
    except (meter.MeterError, OSError, ValueError) as exc:
        # Meter reads are best-effort and never block the lane pass; log only
        # the exception type so no provider text or credential can reach stderr.
        print("lane_ops pre-run: meter read failed (%s)" % type(exc).__name__,
              file=sys.stderr)


def _compute_intent(tree: str, base: str, repo: str, brief_text: str,
                    summary_text: str, dropped_files: str,
                    dropped_scratch: str, public: bool,
                    logs: List[str]) -> Tuple[str, str, str]:
    changed_files = [x.strip() for x in _git(tree, "diff", "--name-only", base, "HEAD").splitlines()
                     if x.strip()]
    sensitive_text = _git(tree, "cat-file", "blob", "%s:%s" % (base, SENSITIVE_FILE))
    patterns = change_class.parse_patterns(sensitive_text) if sensitive_text else []
    behaviors = change_class.behavior_lines(_summary_change_lines(summary_text),
                                            _section("What", brief_text))
    kind = change_class.classify(changed_files, patterns)
    intent = change_class.render_intent(kind, behaviors,
                                        change_class.count_by_class(changed_files, patterns))
    raw_diff = _git(tree, "-c", "core.quotePath=false", "diff", "--raw", "-M", base, "HEAD")
    tier = ""
    try:
        risk = risk_line.compute(repo, risk_line.entries(raw_diff), summary_text,
                                 brief_text, kind == "sensitive")
        tier = risk_line.label(risk)
        intent = risk_line.with_risk(intent, risk_line.line(risk))
    except Exception as exc:  # pull request still opens without a Risk line
        logs.append("risk_line: no Risk line: %s: %s" % (type(exc).__name__, exc))
    if kind not in VALID_CLASSES:
        kind = "logic"
    if not tier.startswith("tier:") or len(tier) <= len("tier:"):
        tier = ""
        logs.append("intent: no Risk line; the pull request opens without it")
    if public and dropped_files:
        intent += "\n- Dropped sandbox probe files: " + ", ".join(dropped_files.splitlines())
    if dropped_scratch:
        intent += "\n- Dropped scratch files: " + ", ".join(dropped_scratch.splitlines())
    return kind, tier, intent


def _verified_bugs_part(summary_text: str, repo: str, public: bool,
                        logs: List[str]) -> str:
    if not summary_text:
        return ""
    lines = bug_refs.section(summary_text)
    if not lines:
        return ""
    try:
        kept, rejected = bug_refs.check(lines, repo, bug_refs.gh_lookup)
    except Exception:
        logs.append("bugs section check failed; the section is left out")
        return ""
    for item in rejected:
        logs.append("%s line %d left out: %s" % (bug_refs.HEADING, item.position, item.why))
    rendered = bug_refs.render(kept, repo, public)
    if not rendered:
        return ""
    return "## %s\n%s\n\n" % (BUGS_SECTION, rendered)


def _compose_body(brief_text: str, summary_text: str, intent_text: str,
                  repo: str, lane: str, model: str, ticket: str,
                  validation_line: str, public: bool, logs: List[str]) -> str:
    issue = _field("Issue", brief_text)
    # A same-repo ticket is named in the bare form the review bot's blocking
    # epic check reads (loom#3848); another repo's stays spelled out.
    if ISSUE_REF_RE.fullmatch(issue):
        owner_repo, number = issue.rsplit("#", 1)
        refs = ("\nRefs #%s" % number) if owner_repo == repo else ("\nRefs " + issue)
    else:
        refs = ""
    criteria_src = _criteria_section(summary_text) or _criteria_section(brief_text)
    checklist = pr_repair.build_checklist(brief_text, criteria_src)
    size = hunt_plan.brief_size(brief_text)
    ops = _section(OPERATOR_SECTION, summary_text) or _section(OPERATOR_SECTION, brief_text) or "none stated"
    bugs = _verified_bugs_part(summary_text, repo, public, logs)
    why = _section("Why", brief_text)
    summary = _section("What", brief_text) or _section("Summary", brief_text)
    if not why:
        why = summary
    out_of_scope = _section("Out of scope", brief_text)
    return (
        "%s\n\n## Why\n%s\n\n## Summary\n%s\n\n## Acceptance criteria\n%s\n\n"
        "Size: %s\n\n## Out of scope\n%s\n\n## %s\n%s\n\n%s---\n"
        "Loom ticket %s, lane %s, model %s.%s%s"
        % (intent_text, why, summary, checklist, size, out_of_scope,
           OPERATOR_SECTION, ops, bugs, ticket, lane, model, validation_line, refs)
    )


def _repair_body_if_needed(brief_text: str, body: str, summary_path: str,
                           repo: str, lane: str, model: str, ticket: str,
                           public: bool, logs: List[str]) -> Tuple[str, str]:
    problems = hunt_plan.problems(body)
    if not problems:
        return body, ""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    logs.append("[%s] %s pull request body fails the plan checks: %s"
                % (stamp, ticket, ";".join(problems)))
    found = pr_repair.plan_repair(brief_text, "", body, lane, model, ticket,
                                  summary_path or None, repo, public)
    if found["changed"] or not found["before"]:
        logs.append("[%s] %s pull request body rebuilt from the brief; it passes the plan checks"
                    % (stamp, ticket))
        return str(found["body"]), ""
    if found["reason"]:
        logs.append("repair refused: %s" % found["reason"])
        logs.append("[%s] %s [factory] could not check the brief for plan gaps" % (stamp, ticket))
        return body, ""
    after = [str(item) for item in found["after"]] if isinstance(found["after"], list) else []
    gap_lines = pr_repair.ticket_gaps(after)
    gaps = "\n".join(gap_lines)
    if gaps:
        logs.append("[%s] %s the brief lacks for the plan checks: %s"
                    % (stamp, ticket, ";".join(gap_lines)))
    else:
        logs.append("[%s] %s [factory] could not check the brief for plan gaps" % (stamp, ticket))
    return body, gaps


def _probe_live_cluster(tree: str, scan_range: str, mode: str,
                        logs: List[str]) -> Tuple[str, str]:
    if mode == "skip":
        return "skipped", ""
    try:
        change = live_cluster.Change.from_git(tree, scan_range)
        named, touched = live_cluster.named_in(change, tree)
    except live_cluster.GitError as exc:
        logs.append(str(exc))
        return "pending", ""
    if not touched:
        return "clean", ""
    if mode == "probe":
        return "pending", ""
    code, lines = live_cluster.report(live_cluster.check(named))
    if code == 1:
        return "miss", "\n".join(lines)
    logs.extend(lines)
    notes = [line for line in lines if line.startswith("live-cluster check could not run: ")]
    return "clean", "\n".join(notes)


def run_publish(args: argparse.Namespace) -> int:
    """Run all post-agent PR publish steps in one process and write --out-dir."""
    logs: List[str] = []
    brief_text = _read_text(args.brief)
    summary_text = _read_text(args.summary) if args.summary else ""
    public = not args.private

    kind, tier, intent_text = _compute_intent(
        args.tree, args.base, args.repo, brief_text, summary_text,
        args.dropped_files, args.dropped_scratch_files, public, logs,
    )
    body = _compose_body(
        brief_text, summary_text, intent_text, args.repo, args.lane,
        args.model, args.ticket, args.validation_line, public, logs,
    )
    plan_gaps = ""
    if not args.no_plan_repair:
        body, plan_gaps = _repair_body_if_needed(
            brief_text, body, args.summary, args.repo, args.lane,
            args.model, args.ticket, public, logs,
        )
    if args.decision_audit:
        body = body + "\n\n## Lane decision\n\n" + args.decision_audit
    if public:
        body = "\n".join(pr_repair.public_refs(line, args.repo) for line in body.splitlines())

    if args.log:
        try:
            with open(args.log, encoding="utf-8", errors="replace") as log_fh:
                log_fh.seek(args.log_start)
                body = live_proof.untick_unproven_live(body.rstrip("\n"), log_fh)
        except Exception as exc:  # fail closed: park the run if live proof cannot be checked
            _write_text(args.out_dir, "log", "\n".join(logs + [str(exc)]) + "\n")
            return LIVE_PROOF_ERROR_EXIT

    lc_status, lc_detail = _probe_live_cluster(args.tree, args.scan_range,
                                               args.live_cluster_mode, logs)
    signed_body = signature.sign(body, args.slot, args.model)

    _write_text(args.out_dir, "intent_class", kind)
    _write_text(args.out_dir, "intent_tier", tier)
    _write_text(args.out_dir, "intent_text", intent_text)
    _write_text(args.out_dir, "pr_body", body)
    _write_text(args.out_dir, "pr_body_signed", signed_body)
    _write_text(args.out_dir, "plan_gaps", plan_gaps)
    _write_text(args.out_dir, "live_cluster_status", lc_status)
    _write_text(args.out_dir, "live_cluster_detail", lc_detail)
    _write_text(args.out_dir, "log", ("\n".join(logs) + "\n") if logs else "")
    return 0


GH_HTTP_404 = "HTTP 404"


def _gh_json(arguments: List[str]) -> Tuple[bool, str, str]:
    """One gh api read: (ok, stdout, stderr)."""
    proc = subprocess.run(["gh", *arguments], capture_output=True, text=True, check=False)
    return proc.returncode == 0, proc.stdout, proc.stderr


def _ticket_facts(repo: str, number: int) -> Optional[hunt_plan.EpicFacts]:
    """One ticket's epic facts, or None when a read leaves them unknown: the
    review bot's own fetches fail open on a ticket it cannot read, and so
    does this gate (loom#3848). A 404 parent names no epic; that is an
    answer, not a failed read."""
    ok, issue_text, _ = _gh_json(["api", "repos/%s/issues/%d" % (repo, number)])
    if not ok:
        return None
    try:
        issue = json.loads(issue_text)
    except ValueError:
        return None
    ok, parent_text, err = _gh_json(["api", "repos/%s/issues/%d/parent" % (repo, number)])
    parent = None
    if ok:
        try:
            read = json.loads(parent_text)
        except ValueError:
            return None
        if isinstance(read, dict) and read.get("number"):
            parent = int(read["number"])
    elif GH_HTTP_404 not in err:
        return None
    try:
        return hunt_plan.EpicFacts.from_issue(issue, parent_number=parent)
    except (TypeError, ValueError):
        return None


def run_epic_check(args: argparse.Namespace) -> int:
    """Ask only the review bot's blocking epic question (loom#3848) about a
    composed body, so a lane never opens a pull request the check will
    fail: exit 1 with the orphan lines on stdout names the remedy to park
    with. Tickets whose facts cannot be read are skipped, which keeps the
    gate fail-open like the bot's own fetches."""
    body = _read_text(args.body)
    known: Dict[int, hunt_plan.EpicFacts] = {}
    for number in hunt_plan.named_tickets(body, repo=args.repo):
        made = _ticket_facts(args.repo, number)
        if made is not None:
            known[made.number] = made
    found = hunt_plan.epic_problems(body, known, repo=args.repo)
    for line in found:
        print(line)
    return 1 if found else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m bus.lane_ops")
    sub = parser.add_subparsers(dest="command", required=True)

    epic = sub.add_parser(
        "epic-check",
        help="Ask only the review bot's blocking epic question about a body.")
    epic.add_argument("body")
    epic.add_argument("--repo", required=True)

    pre = sub.add_parser("pre-run", help="Write heartbeat and optionally record lane meter.")
    pre.add_argument("--slot", required=True)
    pre.add_argument("--available", required=True, choices=("true", "false"))
    pre.add_argument("--reason", default="")
    pre.add_argument("--retry", default="")
    pre.add_argument("--models", default="")
    pre.add_argument("--from-limit-file", default="")
    pre.add_argument("--meter-mode", default="skip", choices=("skip", "codex", "api"))
    pre.add_argument("--codex-sessions", default="")
    pre.add_argument("--meter-lane", default="")
    pre.add_argument("--meter-out", default="")
    pre.add_argument("--meter-url", default="")
    pre.add_argument("--refresh", action="store_true")

    pub = sub.add_parser("publish", help="Prepare intent, PR body, live checks, and signature.")
    pub.add_argument("--tree", required=True)
    pub.add_argument("--base", required=True)
    pub.add_argument("--scan-range", required=True)
    pub.add_argument("--repo", required=True)
    pub.add_argument("--brief", required=True)
    pub.add_argument("--summary", default="")
    pub.add_argument("--slot", required=True)
    pub.add_argument("--lane", required=True)
    pub.add_argument("--model", required=True)
    pub.add_argument("--ticket", required=True)
    pub.add_argument("--out-dir", required=True)
    pub.add_argument("--private", action="store_true")
    pub.add_argument("--validation-line", default="")
    pub.add_argument("--decision-audit", default="")
    pub.add_argument("--dropped-files", default="")
    pub.add_argument("--dropped-scratch-files", default="")
    pub.add_argument("--log", default="")
    pub.add_argument("--log-start", type=int, default=0)
    pub.add_argument("--no-plan-repair", action="store_true")
    pub.add_argument("--live-cluster-mode", default="probe", choices=("probe", "full", "skip"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "epic-check":
        return run_epic_check(args)
    if args.command == "pre-run":
        return run_pre_run(
            slot=args.slot,
            available=args.available == "true",
            reason=args.reason,
            retry=args.retry,
            models=args.models,
            from_limit_file=args.from_limit_file,
            meter_mode=args.meter_mode,
            codex_sessions=args.codex_sessions,
            meter_lane=args.meter_lane,
            meter_out=args.meter_out,
            meter_url=args.meter_url,
            refresh=args.refresh,
        )
    return run_publish(args)


if __name__ == "__main__":
    sys.exit(main())
