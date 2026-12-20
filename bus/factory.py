"""The factory pass: lane pull requests and stuck tickets move on their own.

The brain reads diffs, plans, briefs and verifies. It must not be the only
thing that moves finished work: on 2026-10-13 it left 29 lane pull requests
unmerged for 4 to 12 hours, because its tick budget ran out before it reached
their review threads, and their tickets filled every goal's cap. The factory
runs from the station at most every FACTORY_CHECK seconds for pull requests
and stuck tickets. Queue assignment runs on every station pass after claims.
Neither needs a model:

- A lane pull request whose checks have all finished, whose review check
  (the repo's LOOM_REVIEW_CHECKS entry, else LOOM_REVIEW_CHECK) has run on
  its head commit, and that is mergeable, green and free of unresolved
  threads is merged with bus.brain.merge (all
  of that function's own checks apply), and its ticket moves to loom:merged.
  Without the review check on its head commit it is never merged: every
  change is reviewed (the operator's rule), so it waits for the brain.
- One with a failing check, an unresolved thread or a conflict goes back to
  a lane as a fix brief (bus.brain.fix). It stays on the ticket's lane while
  the rounds make progress. It climbs the model ladder (docs/MUSE.md) only
  when it is stuck: a review thread survived a fix round (the same thread, or
  the same finding posted again: bus/converge.py compares path, a nearby
  line and the rule, never ids alone), checks still fail after a round that
  was asked to fix them, or the pull request is older than STUCK_AGE. A
  review that finds new things is progress, and a conflict is mechanical
  (the fix brief's runner merges the base), so neither climbs; a conflict
  alone is sent back however old the pull request is (loom#1963). The station's
  hand-back (bus/station.py _post_fix_or_escalate), which usually sends a
  round before this pass sees the pull request, applies the same test.
- A stale, unclaimed fix-round ticket whose current pull request is ready
  returns to loom:pr instead of being sent to another lane.
- Landing keeps the default branch green and nothing stale. A ready pull
  request behind its base lands as it stands when GitHub reports it
  mergeable, no rule on the base requires up-to-date branches (loom#2482,
  the fleet merge gate's rule), and none of the base changes it lacks
  overlap its own hunks (loom#2622). Any other, or one GitHub refuses as behind,
  is brought up to date first (GitHub's update-branch), and lands only once
  its checks and review pass again on the new head. No update runs while a
  fleet hold stands: its commit would be newer than the hold and lift it.
  Each repo lands at most one pull request a pass, so the
  next one is checked against the base that includes it. The one brought up
  to date holds the repo's landing lock (bus/landing.py, loom:landing) for
  up to 40 minutes, and no other pull request there is updated or landed
  meanwhile, so main does not move under it (loom#2066). A ready pull
  request held for the operator is brought up to date the same way while it
  waits, so it does not drift into a conflict; it still never lands here. Pull requests of
  loom:urgent and loom:regression tickets land first, then by priority,
  then the oldest.
- A pull request that changes a code file and no test file goes back to its
  lane asking for a test that fails without the change, instead of landing
  (north star 5: on 2026-10-13, 6 of 45 merged lane pull requests changed no
  test, and two of them shipped behavior). Doc and config changes need none;
  a repo in LOOM_NO_TEST_REPOS (one with no test harness) and a ticket whose
  body says "Tests: none needed (<reason>)" skip the check. The send-back is
  a finding round: it climbs only when the next round still adds no test.
- A pull request whose only failing check is the review check, failed on a
  note asking for the change to be split (bus/split.py), is not sent back: the
  parts are filed as tickets and the pull request is closed with a pointer
  (loom#1218). A blocking finding or another failing check goes back as usual.
- A pull request on a public repo is checked against its ticket before it
  lands (bus/scope_fit.py, LOOM_SCOPE_CHECK_URL): a cheap model is asked
  whether the changed files fit the ticket's What section and the repos and
  resources it names. A NO with a reason holds the pull request (needs-brain,
  a comment with the reason, once per head commit); a YES, no route, a limit
  or a reply it cannot read lands it as before, so a dead route never blocks
  a merge. A private repo is never asked.
- A reviewed, green pull request whose only open threads are the review
  bot's medium or low findings files them in one loom:triage follow-up
  issue, answers and resolves each thread, and lands, with no fix round
  (2026-10-14: 64% of 361 fix rounds were review threads, most of them
  medium). High and critical findings, and threads a person opened, still
  go back to the lane.
- A merged pull request the review bot's Sentinel marked with an
  abandoned-review notice (high or critical findings from an earlier
  review never got a reply) is settled once its ticket reads merged,
  shipped or verified (loom#1933): one loom:triage follow-up names the
  findings, each lint finding is re-checked with its ruff rule on the
  merged branch, and the notice is answered only when every re-check
  passes. A finding that still hits leaves the notice unanswered and
  the follow-up standing.
- The merge rule follows the pull request's class:<name> label
  (bus/change_class.py; docs/MUSE.md, Merge by change class). docs and tests
  defer a minor finding at once; logic is the rule above; a sensitive change
  is never merged here: it is marked needs-brain for the brain's merge, and
  its conflicts, failing checks and high findings go back to its lane. A
  clean one approved on its head for 2 hours puts its ticket to needs:human
  with one ask a head to merge it by hand (_ask_sensitive, loom#3534).
- A pull request whose only fault is a failed Actions job gets that job run
  once more before it is sent back, since one flaky run should not cost a
  lane round.
- A pull request whose only failing checks are leak scans that failed in
  their "title and body" section, with a clean diff section, is fixed in its
  text: no lane can fix text the runner re-renders from the ticket each
  round (a ticket spent 14 rounds on one example reference on 2026-10-13).
  Each flagged body line is rewritten, a cross-repo issue reference as
  "issue N of another repo" in words, or dropped when it cannot be; editing
  the body reruns the scan. Once per head commit, with a comment on the
  ticket saying which lines changed; if the scan still finds text, the ticket
  gets one needs-brain note naming its location.
- A pull request whose only failing check is the plan check, failing on its
  body (bus/hunt_plan.py), has the failing parts rebuilt from its ticket
  (bus/pr_repair.py plan_repair) instead of a lane round whose agent edits
  code (loom#1837): the body edit makes the review bot read it again. Once
  per head commit, on the ticket's status comment. A ticket that lacks the
  parts is held for the brain with one note naming them, edited in place;
  the hold lifts when the ticket gains them.
- The review bot replies "Fixed in <sha>" on a thread whose flagged code
  changed (or edits its root comment to start with "Fixed in <sha>" when it
  collapses it), but GitHub does not let its app resolve threads, so the
  thread stays open. Such a thread, with nobody writing after the bot, is
  resolved here before the pull request is judged; otherwise it would count
  as a finding that survived the round (77 of 218 open threads on
  2026-10-13 were the bot's own "Fixed in" threads).
- A round where the lane made no change and explained why waits for the
  review it asked for, up to REVIEW_GRACE, before the round is judged.
- A pull request whose open thread carries a lane's answer to a finding, and
  whose ticket has no lane up for its next rung, does not wait with nothing
  to move it: the review bot is asked to judge the answer (`/grug improve`,
  once per head commit), so it re-reviews the head with the reply in view. It
  clears the head if the answer holds, and keeps the finding if it does not
  (2026-10-19: grug#1189 waited from 18:25Z on an answered thread nothing
  judged).
- A failed ticket climbs the ladder, but only once for a run that committed
  nothing and wrote no reason (lanes/run_lane.sh NO_REASON): at the second
  such failure it is left failed with needs-brain for the brain, since a
  stronger model made no commit either for five tickets on 2026-10-13.
  A ticket left briefed for BRIEFED_STALL
  with no lane claiming it does not: it never ran, so it moves to the
  least-loaded other lane (a ladder ticket, of its rung), writing
  no rung marker.
- Every lane may try every ticket (loom#3550): one list, LANE_ORDER, cheapest
  first (own hardware, free, subscription, never-paid), whatever the
  ticket's Difficulty: line says or whether it has one. A private repo's
  ticket never takes a public-only lane (lanes_for).
- Each pass gives queued tickets (FIRST labels, then priority, then the
  oldest) the first free lanes of that list, leaving held tickets queued.
- A ticket briefed on a lane at a limit (its heartbeat says "limit:", as the
  spark lane's does while its box is hot) moves at once to the first free
  other lane, or a ladder ticket to a free lane of its own rung.
  A limit is not a failure, so it never climbs; with no free lane the ticket
  waits where it is for its lane to come back. A lane whose heartbeat names
  the ticket's Model: among its limited_models (a model ladder lane, up for
  its other models) counts as at a limit for that ticket, and the ladder
  never climbs to a rung whose model is limited on every lane of it.
- A running ticket on a local lane with no live heartbeat for SILENT_MAX
  moves like a limit move: to the first free other lane (of its Model: for a
  pinned ticket), else back to queued. It is no failure and no retry.
- Past the last rung the ticket is left failed for the brain, with a note.
- A queued ticket pinned to a model no free lane takes, waiting for it
  past LOOM_PIN_FALLBACK_MINUTES (default 30), takes the first free lane
  with that lane's own model and loses its Model: line (_pin_fallback,
  loom#3151), unless the pin is hard (hard_pin: it carries class:sensitive
  or tier:security) or a ladder marker says its model is the ladder's rung
  (loom#3191). Who opened the ticket does not matter (loom#3592). The wait
  is the station's no_lane_since, kept in ticket-waits.json through the
  state store, so a station restart does not reset it. It never takes a
  lane it ran on, and falls back at most PIN_FALLBACK_MAX times.
- A ticket waiting with no lane that takes it (NO_LANE_RE) for
  LOOM_NO_LANE_REROUTE hours (default 6) is rerouted to the first rung the
  climb rules allow with a free lane its repo may run on; with none, by
  NO_LANE_HANDOFF it goes to the hand-off pool (HANDOFF_LABEL), out of its
  goal's in-flight count, with one note (loom#1831, docs/BRAIN.md). An
  unclaimed queued pool ticket takes a lane left free after the rest of the
  queue, and leaves the pool (_return_hand_offs).
- A needs-brain hold older than a day that Loom set (bus/brain_hold.py,
  brain_holds; the station runs it at most every half hour, 5 a run) is
  resolved: a loom:pr ticket whose pull request fails only the plan check on
  its body has the body rebuilt and the hold lifted; any other ticket goes to
  the hand-off pool with one note (loom#1872). A triage issue's hold is
  lifted once for one more rewrite attempt, its refusal reason quoted, and
  goes to the hand-off pool when the hold returns after that attempt
  (loom#1884). A person's hold is never lifted.
- A ticket with an open lane pull request that has carried needs-brain for
  brain_hold.STALL_AGE (4 hours, under the 6-hour lane-pr-stalled limit) goes
  to loom:human with one comment naming the pull request, the merge command
  and the fix command (_escalate_brain_stall, loom#1250). The comment ends
  with the head commit; later passes on that head post nothing more.
- A revert ticket (bus/revert.py, REVERT_LABEL) lands first when its own
  pull request is green, even while the default branch is red. Its medium
  and low findings are deferred at once instead of after a fix round, and
  it needs no test of its own (the failing check it fixes is its test).
- A lane pull request whose ticket has a newer open lane pull request, or whose
  ticket is at merged, shipped or verified through a different pull request, is
  closed with a comment naming the pull request that superseded it. A pull
  request a person opened, or one not on a loom/ branch, is never closed this
  way.
- A lane pull request whose open ticket was rewritten as a newer ticket, or is
  loom:failed past the last rung of the model ladder (hand-off pool or not),
  is closed with one comment naming the ticket and where the work went
  (loom#2027). A ticket in a fix round, or failed with a rung left, keeps it.
  A past-ladder pull request approved on its head, whose checks pass or still
  run, or whose head moved in the last PAST_LADDER_PROGRESS_WINDOW is not
  closed: it is handed off with its ticket, with one note saying why
  (loom#3778).

Each climb is recorded on the ticket as a RUNG_MARKER comment, so the ladder
survives restarts and any brain can read where a ticket stands.

Trust: the factory acts only on tickets and pull requests opened by a
LOOM_BRIEF_AUTHORS login, and reads rung, fix and claim comments only from
those logins. On a public repo anyone can comment; a stranger's comment must
not move a ticket up or down the ladder, and a stranger's issue must not be
turned into a trusted brief by the factory editing it.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote

from . import bug_refs, human_claims, memo_chain, no_change
from . import already_done, answer, bench, brain, brain_hold, brief_check, change_class, claimed, closing, comment_findings, converge, criteria_gate, fixrounds, flake, history, hold_boxes, hunk_overlap, hunt_plan, labels, landing, merge_tier, merge_verdict, naming, notify, operator_hold, pr_repair, scope_fit, split, stale_claims, status, tickets, vacuous
from .github import GitHub, GitHubError, RateLimited, ShadowHeld, rest_login
from .labels import HUMAN_LABELS, NEEDS_HUMAN, REMOTE_LANES, needs_human
from . import ready_wait, runners
from .tickets import FIX_MARKER, PRIORITIES, priority_of

FACTORY_CHECK = 300
STUCK_AGE = 6 * 3600
BRIEFED_STALL = 2 * 3600
PARKED_FIX_WAIT = "parked fix round on lane "
# Why a queued ticket of a repo at its open pull request cap gets no lane. One
# fixed text, so its wait keeps its start while the count moves (loom#3158).
CAP_WAIT = "its repo is at its open pull request cap"
# A ticket the factory leaves waiting with no lane that takes it (NO_LANE_RE)
# this long is rerouted to another rung of the model ladder with a free lane
# its repo may run on; LOOM_NO_LANE_REROUTE sets the hours (no_lane_reroute). On
# 2026-10-25, 89 tickets waited so, some since 10-23, and held their goals'
# in-flight caps the whole time (loom#1831).
NO_LANE_REROUTE = 6 * 3600
# By this long with no reroute allowed, the ticket leaves the queue and its
# goal's in-flight count for the hand-off pool (HANDOFF_LABEL).
NO_LANE_HANDOFF = 24 * 3600
# The wait reasons (Factory.waits) that mean no lane takes the ticket: a
# queued ticket no free lane takes (NO_FREE_LANE, or MODEL_WAIT for a pinned
# one), a briefed one stalled with no other lane of its rung, or one on a lane
# at a limit or down with no other free lane (of its rung, for a ladder
# ticket). No reason names a difficulty tier: there are none (loom#3550).
MODEL_WAIT = "no free lane takes model "
NO_FREE_LANE = "no free lane"
# How a queued ticket got its lane, in its note and the station log.
BY_COST = "first free lane by cost"
NO_LANE_RE = re.compile(r"(" + MODEL_WAIT + "|" + NO_FREE_LANE + r"$"
                        r"|stalled on lane \S+: no other lane of its "
                        r"|on lane \S+, .*: no (?:other )?free lane|remote lane \S+ has not pulled it)")
# The hand-off pool the second operator's session works (docs/BRAIN.md).
HANDOFF_LABEL = labels.HANDOFF
WAIT_SUPERSEDED = "wait:superseded"
WAIT_BLOCKED = "wait:blocked"
# The states in which a lane has taken the ticket: its no-lane wait is over.
LANED_STATES = ("running", "pr", "answered", "merged", "shipped", "verified")


def no_lane_reroute(env: Optional[Dict[str, str]] = None) -> float:
    """Seconds a ticket waits with no lane before a reroute: the hours in
    LOOM_NO_LANE_REROUTE (a positive number, at most NO_LANE_HANDOFF's),
    else NO_LANE_REROUTE."""
    raw = str((os.environ if env is None else env).get("LOOM_NO_LANE_REROUTE", "")).strip()
    try:
        hours = float(raw)
    except ValueError:
        return float(NO_LANE_REROUTE)
    if not 0 < hours < float("inf"):
        return float(NO_LANE_REROUTE)
    return min(hours * 3600, float(NO_LANE_HANDOFF))


# A queued ticket pinned to a model with no free lane takes the first free lane
# by cost, with that lane's own model, after this long (loom#3151). On 2026-11-17
# one pass assigned 0 of 86 queued tickets, every one pinned to a codex or
# anthropic model with no lane up (codex demoted, anthropic out of credit),
# while about 30 lanes of their tiers sat idle. LOOM_PIN_FALLBACK_MINUTES sets
# the minutes (pin_fallback_after); 0 turns the fallback off.
PIN_FALLBACK_WAIT = 30 * 60
# A ticket falls back at most this many times: a fallback run that fails
# climbs the ladder and pins the ticket again, and without a bound it would
# cycle across every free lane.
PIN_FALLBACK_MAX = 2
PIN_FALLBACK_MARKER = "<!-- loom:pin-fallback %s -->"
# A ticket the model ladder escalated carries one of these, in a comment or in
# its status body: its model is the ladder's rung, not a default (loom#3191).
LADDER_RE = re.compile(r"<!-- loom:(?:rung \d+|escalate v1) -->")
PIN_FALLBACK_RE = re.compile(r"<!-- loom:pin-fallback \S+ -->")
# Labels whose ticket keeps its Model: line however long it waits: its change
# needs the reviewer-grade model it was pinned to (bus/merge_tier.py).
HARD_PIN_LABELS = ("class:sensitive", "tier:security")


def pin_fallback_after(env: Optional[Dict[str, str]] = None) -> Optional[float]:
    """Seconds a queued pinned ticket waits for its model before it takes a
    free lane by cost: the minutes in LOOM_PIN_FALLBACK_MINUTES, None
    when that is 0 (off), else PIN_FALLBACK_WAIT."""
    raw = str((os.environ if env is None else env).get("LOOM_PIN_FALLBACK_MINUTES", "")).strip()
    try:
        minutes = float(raw)
    except ValueError:
        return float(PIN_FALLBACK_WAIT)
    if minutes == 0:
        return None
    if not 0 < minutes < float("inf"):
        return float(PIN_FALLBACK_WAIT)
    return minutes * 60


def hard_pin(issue: Dict[str, Any]) -> str:
    """Why a ticket's Model: line binds however long it waits, or "": it
    carries a HARD_PIN_LABELS label. Any other pin is a default the factory
    may route around, whoever opened the ticket: agent sessions post as the
    person account, so its authorship says nothing about who chose the model,
    and every lane may try every ticket (loom#3550, loom#3592)."""
    found = [x for x in HARD_PIN_LABELS if x in _labels(issue)]
    return "it carries %s" % found[0] if found else ""


def no_lane(reason: str) -> bool:
    """Whether a wait reason (Factory.waits) says no lane takes the ticket."""
    return bool(NO_LANE_RE.match(str(reason or "")))


def model_wait_reason(model: str) -> str:
    return MODEL_WAIT + (model if len(model) <= 64 and tickets.MODEL_RE.fullmatch(model)
                         else "(its Model: line names no model id)")
# A ticket held by its After: line this long, with none of the tickets it
# waits for merged, is reported to the brain once like a stuck ticket.
HOLD_STUCK = 48 * 3600
# A head commit with no review check this long after its push is logged once
# per pass as waiting on a review that may never come; it is never merged.
REVIEW_GRACE = 1800
# At most this many merges, send-backs and climbs per pass.
MAX_ACTIONS = 12
# At most this many dashboard answers (loom:answer-pending issues) are read in
# one repo a pass; the rest wait for the next.
ANSWERS_PER_PASS = 10
DEFAULT_REVIEW_CHECK = "Grug - Elder"
# The review bot's plan check (same default as bus/invariants.py).
DEFAULT_PLAN_CHECK = "Grug - Chief"
# The review bot's login as GraphQL reports it (an app, without "[bot]").
DEFAULT_REVIEW_BOT = "grug-tribe"
BOT_FIXED_PREFIX = "Fixed in "
# Asks the review bot to review a pull request's head again; it resolves the
# threads it no longer raises. LOOM_REVIEW_AGAIN overrides it.
REVIEW_AGAIN = "/grug improve"
# The reply a lane posts on a review thread when it answered the finding
# instead of changing the code (bus/station.py writes it). The factory reads
# the same words to know a thread was answered and not settled.
ANSWER_REPLY = "answered this finding instead of changing the code:"
ANSWER_RE = re.compile(r"^Lane [A-Za-z0-9_.-]+ %s" % re.escape(ANSWER_REPLY))
# The marker on the comment that asks the review bot to judge an answer: it
# carries the head commit, so the ask happens once per head.
IMPROVE_MARKER = "<!-- loom:improve-head %s -->"
# The review bot's check output title that means it did not finish every part
# of the diff, or did not trust its own result ("WARN Elder review coverage
# partial", "WARN Grug eyes clouded", "WARN Elder review low confidence").
# A lane cannot finish someone else's review by editing code, so the factory
# asks the bot to look at the head again instead of sending the pull request
# back for a fix round it cannot close.
PARTIAL_REVIEW_TITLES = ("WARN Elder review coverage partial",
                         "WARN Grug eyes clouded",
                         "WARN Elder review low confidence")
# The review bot's own words for a result that is not a verdict ("Degraded
# review (low_confidence_review): not a verdict. Comment /grug improve to
# re-run once the backend recovers.").
DEGRADED_REVIEW_MARK = "Degraded review ("


def degraded_review(title: str, summary: str) -> bool:
    """True when a review check's output is a partial or degraded result, not
    a verdict: a summary line opens with the review bot's degraded marker (a
    finding that quotes those words sits inside its own line and is a
    verdict), or the title names a partial-review form anywhere (a hunt title
    puts a commit range before it, "Living Hunt a..b - WARN ...")."""
    return (any(line.startswith(DEGRADED_REVIEW_MARK)
                for line in str(summary or "").splitlines())
            or any(mark in str(title or "") for mark in PARTIAL_REVIEW_TITLES))


# Posted once per head commit on a pull request whose only failing check is a
# partial review, so a second partial result on the same head goes back.
REVIEW_AGAIN_MARKER = "<!-- loom:review-again v1 sha=%s -->"

# The model the codex lanes run (bus/tickets.py pins it in a review brief;
# the review sweep, bus/review_sweep.py, checks a codex review run used it).
LUNA_MODEL = "gpt-6-luna"
_REVIEW_MARKINGS_RE = re.compile(r"Elder markings - (\d+) blocking, (\d+) total")

ANTHROPIC = ("anthropic",) + tuple("anthropic-%d" % n for n in range(2, 9))
# The codex lane and its fifteen slots, all on gpt-6-luna (labels.SLOTS). Every
# list and rung that names codex names them all: codex-3 to codex-8 were once
# lanes only, beat available and sat idle while medium and hard tickets
# waited "no free lane in tier" (tests/test_bus_codex_slots.py).
CODEX = ("codex",) + tuple("codex-%d" % n for n in range(2, 17))
# The claude lane, claude-2 (a second subscription on its own sign-in) and
# claude-3 and claude-4 (more parallel runs on that second account,
# labels.SLOTS). LANE_ORDER names them all, so a queued ticket reaches any; the
# LADDER rungs still name claude alone, so a climbing ticket keeps the rung
# rules the factory tests pin (tests/test_bus_claude_slots.py).
CLAUDE = ("claude", "claude-2", "claude-3", "claude-4")
# The slots that draw on one API credit: an empty credit holds all of them.
# run_lane.sh reads this set (`python3 -m bus.factory credit-slots`).
SHARED_CREDIT = ANTHROPIC
# The operator's ladder, 2026-10-12: "sonnet 5.5, or codex sol or opus 5.5
# worst case"; since 2026-10-21 codex runs gpt-6-luna only (gpt-6-sol pins
# spent the weekly codex limit in a day), so the codex rung is luna. Each
# rung lists the lanes that serve it, best first. No rung, hard-tier pin or
# equivalent may name a tickets.FORBIDDEN_MODELS model.
# October 2026 price changes (recorded 2026-10-28): the first rung stays
# claude-sonnet-5-5. On 2026-10-07 the vendor halved Sonnet 5.5's cache-read
# price ($0.20 to $0.10 per million tokens, cache writes unchanged), and a
# stuck ticket's climb is cache-heavy work: every rung re-reads the same
# brief, diff and review threads. The same day's cheaper small model
# (Haiku 5.5) is the pin for high-volume subtasks on priced routes instead
# (docs/USAGE_ROUTING.md, "October 2026 price changes"); it is not a rung,
# because a climb is the work that most needs the strong model.
LADDER: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("claude",), "claude-sonnet-5-5"),
    (CODEX, "gpt-6-luna"),
    (("claude",) + ANTHROPIC, "claude-opus-5-5"),
)
# Every lane may try every ticket (operator, 2026-11-24, loom#3550): one list
# for all work, cheapest first (docs/MUSE.md, Lane choice; the doc test reads
# this list). Difficulty: no longer routes. Review on the head, CI, live
# verification, the merge gate and the model ladder judge the work; on
# 2026-11-24 the old per-difficulty lists assigned 0 of 176 queued.
# The Sparks first (operator 2026-10-17: "I wanna use my sparks"): eight slots
# on the operator's own hardware (spark to spark-8, loom#3605), open to private
# repos. A ticket a lane fails still climbs the model ladder, so nothing waits
# on a cheap lane.
SPARKS = ("spark",) + tuple("spark-%d" % n for n in range(2, 9))
# One slot per free provider in the spark-gateway's pool (infra#5617): spark-
# type slots whose endpoint is the gateway's route pinned to that provider,
# never a Spark. Operator 2026-10-19: make every free provider a lane, spend
# its allowance and wait out each reset. free-ollama Ollama Cloud and free-gemma
# Gemma may take private repos; free-nvidia NVIDIA NIM, free-kilo Kilo and free-groq
# Groq may train on prompts, so they are public only (PUBLIC_ONLY), as does
# free-openrouter, OpenRouter's free models on a cluster runner.
FREE_POOL = ("free-ollama", "free-gemma", "free-nvidia", "free-kilo", "free-groq",
             "free-openrouter")
OPENCODE_GO = ("opencode-go", "opencode-go-1", "opencode-go-2", "opencode-go-3", "opencode-go-4")
# By cost kind (KINDS): own hardware, then free (operator 2026-10-19: "I
# always want my free tier used up"), then subscription, then the never-paid
# anthropic credit last.
LANE_ORDER: Tuple[str, ...] = (
    SPARKS
    + FREE_POOL + ("openrouter", "tinker", "workersai", "zen", "zai", "copilot")
    + OPENCODE_GO + CODEX + CLAUDE + ("agy", "muse")
    + ANTHROPIC)
# What a lane costs, for the dashboard's Tiers and allowances page (loom#968):
# own-hardware (the Sparks), free (a free provider's allowance), subscription
# (a plan with a usage window: claude, codex, opencode-go, agy on the
# operator's Google plan, muse) or never-paid (a prepaid API credit the
# operator does not top up, LOOM_NO_TOPUP: the anthropic slots). Every lane
# LANE_ORDER and LADDER name has one (tests/test_bus_factory.py LaneKinds). Base
# lanes only: a numbered slot takes its lane's kind (lane_kind).
KINDS = ("own-hardware", "free", "subscription", "never-paid")
LANE_KINDS: Dict[str, str] = {
    "spark": "own-hardware",
    **{lane: "free" for lane in FREE_POOL + ("openrouter", "tinker", "workersai", "zen", "zai", "copilot")},
    **{lane: "subscription" for lane in ("claude", "codex", "opencode-go", "agy", "muse")},
    "anthropic": "never-paid",
}


def wait_summary(waits: Sequence[str]) -> str:
    """" (by reason: 3 x its repo is at its open pull request cap, ...)" for a
    pass that gave every queued ticket no lane, or "" for one ticket: the line
    names only the first wait, so a reader took it for what stopped the whole
    pass when each ticket is judged on its own. A reason is the wait with its
    leading ticket reference and, for After: waits, the blocker removed."""
    if len(waits) < 2:
        return ""
    counts: Dict[str, int] = {}
    for wait in waits:
        reason = re.sub(r"^\S+#\d+ (?:waits: |waits )?", "", wait)
        reason = re.sub(r"^for \S+ to merge", "for another ticket to merge", reason)
        reason = re.sub(r"#\d+", "#N", reason)
        counts[reason] = counts.get(reason, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return " (by reason: %s)" % "; ".join("%d x %s" % (n, r) for r, n in ranked[:6])


def lane_kind(lane: str) -> Optional[str]:
    """LANE_KINDS for a lane or a numbered slot of one (anthropic-9 is an
    anthropic slot, labels.base_lane); None for a lane it does not know."""
    return LANE_KINDS.get(labels.base_lane(lane))
# The strongest model each lane has, for a hard ticket with no Model: line
# (bus/tickets.py render_brief writes it into the brief, so run_lane.sh runs
# it instead of the lane default). Empty since 2026-10-21: the codex and agy
# pins were gpt-6-sol and gemini-4-argon-high, both tickets.FORBIDDEN_MODELS, so a
# hard ticket runs each lane's default model.
HARD_MODELS: Dict[str, str] = {}
# A model pin another lane may serve with an equivalent model while every
# lane of the pin is at a limit or down (not merely busy): the lanes, the
# model they run, and why it is equivalent. Empty since 2026-10-21: the one
# entry moved claude-opus-5-5 work to agy on gemini-4-argon-high, a
# tickets.FORBIDDEN_MODELS model, and gemini-3.8-flash is no Opus equivalent.
EQUIVALENTS: Dict[str, Tuple[Tuple[str, ...], str, str]] = {}


def _climb_rungs() -> Tuple[Tuple[Tuple[str, ...], str], ...]:
    """LADDER, then one rung for each EQUIVALENTS or HARD_MODELS model the
    ladder lacks, with the lanes that run it. The rungs a stuck ticket climbs
    (Factory._climb, bus/brain.py escalate)."""
    have = {model for _, model in LADDER}
    extra: Dict[str, List[str]] = {}
    for lanes, model, _ in EQUIVALENTS.values():
        if model not in have:
            extra.setdefault(model, []).extend(lanes)
    for lane, model in HARD_MODELS.items():
        if model not in have:
            extra.setdefault(model, []).append(lane)
    return LADDER + tuple((tuple(dict.fromkeys(lanes)), model) for model, lanes in extra.items())


# The ladder's rungs, then a rung for each EQUIVALENTS or HARD_MODELS model
# the ladder lacks (none since 2026-10-21).
CLIMB = _climb_rungs()
# The strong models: the ladder's last rung, each lane's hard-tier model and
# each equivalent. A ticket that ran on the last rung or past it climbs only
# to another of these, never back down to a weaker model (climb_rungs).
STRONG = frozenset({LADDER[-1][1]} | set(HARD_MODELS.values())
                   | {model for _, model, _ in EQUIVALENTS.values()})
# The equivalent-move marker format is owned by bus/history.py (loom#2457).
EQUIVALENT_MARKER = history.EQUIVALENT_MARKER
EQUIVALENT_RE = history.EQUIVALENT_RE
# Lanes whose provider may train on prompts: public repos only.
# opencode-go-4 runs Muse Spark Contributor, which trains on prompts.
# free-nvidia, free-kilo and free-groq are free providers that may train on prompts.
PUBLIC_ONLY = ("zen", "zai", "agy", "copilot", "opencode-go-4", "muse", "free-nvidia", "free-kilo", "free-groq",
               "free-openrouter")
# A rung whose least-loaded lane already holds this many briefed or running
# tickets is passed over for the next one (docs/MUSE.md: "a higher rung rather
# than a wait behind a busy lane that is up"). Only lanes that are up and serve
# the rung's model count: an idle lane at a limit made rung 3 look free while
# its only up lane was the busy claude lane (2026-10-19). The last rung takes
# the work regardless.
RUNG_BUSY = 2
# A rung with one lane up holds at most this many waiting tickets while another
# untried rung has a shorter wait: past it, a waiting ticket climbs to an
# untried rung whose least-loaded lane holds at least three fewer, though that
# lane is no longer free (RUNG_BUSY). Left to wait for the
# one lane, 13 tickets stalled on the claude lane while the anthropic lanes
# were out of credit, two of them 10 hours (loom#1280, 2026-10-21).
ONE_LANE_MAX = 4
# A ladder ticket whose rung has no lane serving its model for longer than
# this (each lane down, or its model limited past it) climbs to the next
# untried rung instead of waiting, as no failure. An account quota held a
# rung's one lane for a day while two fix rounds and their open pull requests
# waited on it (2026-10-19).
RUNG_LIMIT_WAIT = 2 * 3600
# A ticket briefed to a lane that is down, or at a limit lifting further
# off than this, goes back to the queue when no other lane is free.
LIMIT_REQUEUE = 2 * 3600
# A running ticket on a lane with no live heartbeat for this long moves off it.
SILENT_MAX = 30 * 60
# The rung marker format is owned by bus/history.py (loom#2457).
RUNG_MARKER = history.RUNG_MARKER
RUNG_RE = history.RUNG_RE
# The thread heading bus.brain.fix writes into a loom:fix comment.
FIX_THREAD_RE = re.compile(r"^### Thread (\S+) ", re.M)
CLAIM_RE = history.CLAIM_RE
# The factory's own note when it moves a stalled ticket to another lane.
STALL_MOVE_RE = re.compile(r"^Not a failure \(briefed \d+ hours on lane ")
# bus/station.py's note when a fix round ended without a commit.
NO_CHANGE_RE = history.NO_CHANGE_RE
# Fix rounds in a row that end with no commit on one failing check before the
# ticket goes to a person.
NO_CHANGE_LIMIT = 2
# bus/station.py's note on a failed run, and the runner's reason when a run
# committed nothing and its agent wrote no reason why (lanes/run_lane.sh).
# The claim-ending patterns are owned by bus/history.py (loom#2457): since
# status events (loom#866) these lines do not all start "Lane X failed:".
FAILED_RE = history.FAILED_RE
RETRY_ENDED_RE = history.RETRY_ENDED_RE
HELD_RE = history.HELD_RE
STOPPED_RE = history.STOPPED_RE
CLAIMED_RE = history.CLAIMED_RE
# The runner's footer on a lane pull request (lanes/run_lane.sh pr_body,
# rewritten by bus/pr_repair.py on each fix round): the lane and the model the
# newest run used.
RUN_FOOTER_RE = re.compile(r"^Loom ticket \S+, lane ([A-Za-z0-9_.-]+), model (\S+?)\.(?:\s|$)", re.M)
# The brief patterns are owned by bus/history.py (loom#2457).
BRIEF_RES = history.BRIEF_RES
RUNAWAY = "loom:runaway"


def person_claim(issue: Dict[str, Any]) -> Optional[str]:
    """The login a ticket's first claim:<login> label names, else None. A
    claimed ticket is that person's work: the ladder never moves it and the
    move cap never holds it as a runaway (loom#2003)."""
    found = tickets.claimed_by(issue)
    return found[0] if found else None


# A ticket no lane takes stops moving after this many moves (loom#2333): one
# went between two rungs 13 times in a week with no run. LOOM_UNCLAIMED_MOVE_CAP
# sets it; 0 turns the cap off.
UNCLAIMED_MOVE_CAP = 6
MOVE_CAP_MARKER = "<!-- loom:move-cap v1 -->"
NO_REASON = history.NO_REASON
THREADS_QUERY = ('query($owner:String!,$name:String!,$number:Int!) { repository(owner:$owner,name:$name) {'
                 ' pullRequest(number:$number) { reviewThreads(first:100) { totalCount nodes { id isResolved isOutdated path line originalLine'
                 ' root: comments(first:1) { nodes { author { __typename login } body url } }'
                 ' comments(last:20) { nodes { author { __typename login } body } } } } } } }')
RESOLVE_MUTATION = ('mutation($id:ID!) { resolveReviewThread(input:{threadId:$id})'
                    ' { thread { isResolved } } }')
REPLY_MUTATION = ('mutation($id:ID!,$body:String!) { addPullRequestReviewThreadReply('
                  'input:{pullRequestReviewThreadId:$id,body:$body}) { comment { id } } }')
# A medium or low finding the review bot opened, on a pull request whose
# review check passed on its head, is deferred to a follow-up issue instead of
# holding the merge, once a fix round asked for it or the pull request has had
# DEFER_AFTER fix rounds. On 2026-10-13, 24 of 32 blocked lane pull requests
# held only such findings, most past round 8: each round's review found new
# ones, so requiring every thread resolved never converged. High and critical
# findings, and every thread a person opened, still hold the merge.
# The bot opens each finding with its severity line, "<symbol> medium | ...".
MINOR_RE = re.compile(r"^\W*(medium|low) \|")
DEFER_AFTER = 2
# The change class a lane pull request carries (bus/change_class.py): the
# merge rule follows it (docs/MUSE.md, Merge by change class). Highest wins,
# so sensitive is checked first; a pull request with no class keeps today's
# rule.
CLASSES = change_class.CLASSES
# A fix round can add a file of a higher class than the one the lane opened
# the pull request with (2026-10-27: one opened as docs gained a gateway code
# change, which skipped the test rule). The factory reclassifies each new head
# from its files and only ever raises the label: a missing sensitive-paths read
# must never lower a sensitive pull request. Keyed by head commit, so one
# station process reads the files once per commit.
CLASS_RANK = {name: rank for rank, name in enumerate(reversed(CLASSES))}
_CLASSED: Dict[Tuple[str, int, str], str] = {}
_OVERLAP_MEMO: Dict[Tuple[Any, ...], Optional[int]] = {}
# When the keep-current step last brought each held pull request up to date
# (2026-10-27: the first behind pull request in landing order took the repo's
# one slot every pass and the rest fell up to 71 commits behind).
KEEP_CURRENT_COOLDOWN = 30 * 60
_KEPT_AT: Dict[Tuple[str, int], float] = {}
# How many pull requests the branch-hygiene pass (loom#2135) may bring up to
# date in one repo a pass. Each update restarts the pull request's checks
# and review, so the bound keeps hygiene from starving the landing lock's
# one landing a pass while a rotten backlog catches up in small steps.
HYGIENE_UPDATES_PER_REPO = 2
# The fix note branch hygiene sends a conflicting pull request back with.
# It names only the conflict: the pull request's merge still waits for its
# usual gates, and resolving a conflict is the lane's work, never a merge.
HYGIENE_CONFLICT_NOTES = """Branch hygiene: this pull request conflicts with the default \
branch, and no fix round for the conflict is open.

- Merge the default branch into this branch and resolve each conflict, \
keeping the change its ticket asks for.
- Keep the whole suite green, and change nothing the ticket does not ask for."""
DEFER_LABEL = "loom:triage"
DEFER_TITLE = "Settle the review findings left from PR #%d"
# The title before the naming standard (docs/NAMING.md): an open follow-up
# filed under it still counts, so a pull request never gets two.
DEFER_TITLE_LEGACY = "Deferred review findings from %s#%d"
# The follow-up issue is filed only after its pull request merges. Deferring
# resolves the threads and leaves this record on the ticket; the pass that
# finds the pull request merged files the issue (settle_deferred) and leaves
# the filed record. A pull request that closes unmerged files nothing.
DEFERRED_MARKER = "<!-- loom:deferred pr=%d sha=%s rounds=%d ids=%s -->"
DEFERRED_RE = re.compile(r"<!-- loom:deferred pr=(\d+) sha=(\w*) rounds=(\d+) ids=([^ ]*) -->")
DEFERRED_FILED_MARKER = "<!-- loom:deferred-filed pr=%d -->"
DEFER_TITLE_RE = re.compile(r"^Settle the review findings left from PR #(\d+)$")
# The review bot's Sentinel marks a review it calls abandoned with this
# comment marker (loom#1933): the pull request merged while high or
# critical findings from an earlier review had never got a reply. The pass
# that finds the ticket merged settles the notice (settle_abandoned): one
# follow-up issue, and an answer on the pull request once the findings
# re-check clean on the merged branch.
ABANDONED_MARKER = "<!-- grug-sentinel:abandoned-review -->"
ABANDONED_TITLE = "Settle the abandoned-review findings left from PR #%d"
ABANDONED_ANSWER_MARKER = "<!-- loom:abandoned-answer v1 -->"
# A file a pull request changes is code by its extension, and a test by a
# test or tests folder in its path or by its name.
CODE_EXTS = (".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".cpp", ".h", ".hpp",
             ".go", ".rs", ".sh", ".lua", ".sql")
TEST_NAME_RE = re.compile(r"^test_|_test\.|\.test\.|\.spec\.")
TESTS_NONE_RE = re.compile(r"^Tests: none needed \(\S[^)\n]*\)", re.M)
# The heading the no-test send-back writes into its loom:fix comment, so the
# next round can tell the finding survived.
NO_TEST_HEADING = "### Test: the change has no test"
ACTIONS_RUN_RE = re.compile(r"/actions/runs/(\d+)(?:/|$)")
# The leak scan (infra-public's _reusable.leak-scan.yml) logs its diff and its
# title-and-body text as two sections; each hit is "  <file>:<line>  [<rule>] ...".
LEAK_CHECK_RE = re.compile(r"leak|private identifiers", re.I)
LEAK_DIFF_MARK = "--- PR diff ---"
LEAK_TEXT_MARK = "--- title and body ---"
LEAK_HIT_RE = re.compile(r"^\s*\S+:(\d+)\s+\[([\w-]+)\]\s")
LEAK_REF_RULE = "private-issue-ref"
CRITERION_RE = re.compile(r"^-\s+\[([ xX])\]\s+(.+?)\s*$")
NOT_BUILT_RE = re.compile(r"\s*;\s*not built:\s*\S.+$", re.I)
# The scanner's cross-repo reference shape (bus/bug_refs.py).
SCAN_REF_RE = bug_refs.SCAN_REF_RE
BODY_LEAK_MARKER = "<!-- loom:body-leak-repaired %s -->"
BODY_LEAK_HOLD_MARKER = "<!-- loom:body-leak-hold %s -->"
# On the ticket: the station put it under an epic for this head commit.
EPIC_REPAIR_MARKER = "<!-- loom:epic-repaired %s -->"
# On the ticket's status comment: the factory rebuilt the pull request body
# from the ticket for this head commit after a body-only plan check failure.
PLAN_REPAIR_MARKER = "<!-- loom:plan-repaired %s -->"
# On the ticket's status comment: a person was asked to merge this sensitive
# pull request on this head (Factory._ask_sensitive, loom#3534).
SENSITIVE_ASK_MARKER = "<!-- loom:sensitive-ask #%d %s -->"
# One person ask for a failed ticket's approved pull request that the landing
# step would never merge on its own (_reclaim_approved), per head commit.
RECLAIM_HELD_MARKER = "<!-- loom:reclaim-held #%d %s -->"
# The reason that ask gives (operator_hold.ask quotes it).
SENSITIVE_WHY = ("it is a sensitive change (class:sensitive), which only a person merges, and "
                 "it has been approved and green on its head for over 2 hours")
# The plan check's summary table names this row for a ticket under no epic.
EPIC_ROW = "which epic"
_ORPHAN_NUMBER_RE = re.compile(r"#(\d+)")
# On the pull request: the scope check held this head commit (bus/scope_fit.py).
SCOPE_HOLD_MARKER = "<!-- loom:scope-hold %s -->"
MODEL_LINE = re.compile(r"^Model:[^\n]*\n?", re.M)
GREEN = ("success", "neutral", "skipped")
# bus/revert.py's revert tickets, landed first and on green.
REVERT_LABEL = "loom:revert"
FIRST = tickets.FIRST_LABELS

FIX_NOTES = """The factory sent this pull request back: it has failing checks, open \
review threads or a conflict with the default branch, listed below.

- Bring the branch up to date with the default branch first if it conflicts.
- Fix each finding that is valid against the current code, with a test that \
fails without the fix where the finding is about behavior.
- Where a finding is not valid, change the code or a comment so the reason is \
plain to the next reader, and say why in the commit message.
- Keep the whole suite green, and change nothing the threads and checks do not \
ask for."""

# A ticket with either label is never sent back: a person or the brain has it.
SEND_BACK_HOLDS = frozenset(HUMAN_LABELS + ("needs-brain",))
# The one note on a queued ticket the factory holds for want of acceptance
# criteria (Factory._no_criteria, loom#2249).
NO_CRITERIA_NOTE = (
    "Held for the brain (needs-brain): this ticket has no acceptance criteria a lane "
    "can prove. Add an `## Acceptance criteria` section with at least one `- [ ]` "
    "checkbox; no lane takes it until then.")

# The one note on a queued ticket filed by hand that names no test
# (Factory._no_test, brief_check.hand_filed_verdict).
NO_TEST_NOTE = (
    "Held for the brain (needs-brain): none of this ticket's acceptance boxes names the "
    "test that proves it. Add one `- [ ] ` box that names a test file path, a command "
    "that runs tests in CI or a throwaway environment, or a test that fails without the "
    "change and passes with it; no lane takes it until then.")

NO_AREA_NOTE = (
    "Held for the brain (needs-brain): this repo files every ticket under an area of "
    "play, and this ticket carries no `area:` label. Add the one `area:` label that "
    "names its area; no lane takes it until then.")

# The note on a ticket of a kind whose brief lacks that kind's required sections
# (Factory._no_kind_sections, brief_check.kind_required_sections).
NO_KIND_NOTE = (
    "Held for the brain (needs-brain): this ticket is of a kind (research, study, memo, "
    "outreach or plan) and its brief lacks that kind's required sections. Add the missing "
    "sections (docs/BUSINESS-MODE.md's Ticket kinds table); no lane takes it until then. "
    "A memo's Owner decision section must be present and empty - the owner fills it in "
    "after review.")

REVIEW_FAILED_RUNG = "<!-- loom:review-failed-rung %d -->"
REVIEW_FAILED_RUNG_RE = re.compile(r"<!-- loom:review-failed-rung (\d+) -->")
REVIEW_SPLIT_NOTE = (
    "Held for the brain: review findings survived fix rounds on two model rungs. "
    "Split this ticket into smaller tickets with After: lines between dependent slices "
    "before sending work to a lane.")

# The note for a ticket whose lane run failed with its pull request open: the
# failed run is the finding, so it is not the stock FIX_NOTES that brain.fix
# refuses to send alone.
FAILED_RUN_NOTES = """The lane's last run on this ticket failed before it finished. The \
open pull request holds the work so far.

- Read the pull request's branch and finish the ticket on it.
- Keep the whole suite green, and change nothing the ticket does not ask for."""

# A green pull request that leaves ticket criteria unticked goes back with
# each one named under this heading (2026-10-20: the generic note listed no
# finding, so lanes had nothing to act on and one pull request came back six
# times). stuck() climbs a ticket whose last round left a named one unticked.
UNTICKED_HEADING = "### Acceptance criteria not ticked"


def unticked_notes(missing: Sequence[str]) -> str:
    """The fix note for criteria a lane pull request leaves unticked."""
    return "\n".join([UNTICKED_HEADING, ""] + ["- " + c for c in missing] + [
        "", "The factory sent this pull request back: its checks and review pass, "
        "but the ticket criteria above are not ticked in its body.", "",
        "- Build each criterion the change does not cover yet, with a test that fails "
        "without it.",
        "- Then tick each built criterion in the pull request body's ## Acceptance "
        "criteria, or leave it unticked and end its line with \"; not built: <reason>\".",
        "- Change nothing else."])


UNPROVEN_HEADING = "### Criteria said to be already done, with no code cited"


def unproven_notes(boxes: Sequence[str]) -> str:
    """The fix note for boxes that say the work exists and cite no code on
    the base (bus/already_done.py)."""
    return "\n".join([UNPROVEN_HEADING, ""] + ["- " + c for c in boxes] + [
        "", "The factory sent this pull request back: a box that says its work is already "
        "there must name the code on the base branch that does it.", "",
        "- Read the base branch. If the work is not there, build it, with a test that fails "
        "without it, and tick the box.",
        "- If it is there, end the box \"; not built: already in tree at <path>:<line>\" or "
        "\"<path>::<symbol>\", with a path and a line or symbol that exist on the base.",
        "- Change nothing else."])


TICKED_HEADING = "### Live or operator criteria ticked by the lane"


def _last_ask(comments: Sequence[Dict[str, Any]]) -> str:
    """The newest needs:human ask among the comments, or ""."""
    asks = [str(c.get("body") or "") for c in comments
            if str(c.get("body") or "").startswith(answer.HUMAN_MARKER)]
    return asks[-1] if asks else ""


def ticked_notes(ticked: Sequence[str]) -> str:
    """The fix note for live or operator criteria a lane ticked in its pull
    request body (bus/criteria_gate.py): only the verifier ticks those."""
    return "\n".join([TICKED_HEADING, ""] + ["- " + c for c in ticked] + [
        "", "The factory sent this pull request back: these criteria are met only on a "
        "running system or by a person, and the body ticks them.", "",
        "- Untick each one in the pull request body's ## Acceptance criteria. The "
        "station's verifier ticks a live criterion once its own check passes, and the "
        "operator ticks an operator one.",
        "- Change nothing else."])


TEST_NOTES = NO_TEST_HEADING + """

The factory sent this pull request back: it changes code and no test file.

- Add a test that fails without the change and passes with it, next to the \
repo's other tests.
- Change nothing else.
- Where the change truly needs no test (no behavior changed, or the repo has \
no test harness), the brain adds "Tests: none needed (<reason>)" to the \
ticket body; the lane does not."""


def _say(message: str) -> None:
    print("factory: %s" % message, flush=True)


def _default_close(gh: GitHub, repo: str, number: int, comment: str) -> None:
    """Close a pull request with its reason in a comment, first: a reason in
    the body left the close unexplained in the thread (loom#2444)."""
    brain._check_written_text(comment)
    closing.close_pull(gh, repo, number, comment)


def _ts(value: Any) -> float:
    return history.ts_of(value)


ts_of = _ts


def _labels(issue: Dict[str, Any]) -> List[str]:
    return [str(x.get("name") if isinstance(x, dict) else x)
            for x in issue.get("labels") or []]


def _state(issue: Dict[str, Any]) -> str:
    states = ["loom:" + s for s in brain.STATES]
    return next((x[5:] for x in _labels(issue) if x in states), "")


def class_of(item: Dict[str, Any]) -> str:
    """The change class a lane pull request carries, or empty when absent."""
    return change_class.class_of(item)


def _lane(issue: Dict[str, Any]) -> str:
    return next((x[5:] for x in _labels(issue) if x.startswith("lane:")), "")


def move_cap() -> int:
    """LOOM_UNCLAIMED_MOVE_CAP as a whole number, else the default."""
    raw = os.environ.get("LOOM_UNCLAIMED_MOVE_CAP", "").strip()
    return int(raw) if raw.isdigit() else UNCLAIMED_MOVE_CAP


def unclaimed_moves(comments: Sequence[Dict[str, Any]], authors: Sequence[str]) -> int:
    """The moves between lanes or rungs since a lane last claimed the ticket
    or the cap last held it: status events and escalations written by
    `authors`. Repeated escalation to the same known model and lane is
    one move. These repos take comments from strangers, whose text could
    otherwise hold a ticket or keep one moving."""
    count = 0
    destination = None
    for comment in sorted(brain.trusted_comments(comments, authors), key=lambda c: str(c.get("created_at") or "")):
        body = str(comment.get("body") or "")
        if CLAIM_RE.match(body) or body.startswith(MOVE_CAP_MARKER):
            count = 0
            destination = None
        elif body.startswith(brain.ESCALATE_MARKER):
            rung = brain._RUNG_LINE.search(body)
            target = (rung.group(2), rung.group(3)) if rung else None
            if target is None or target != destination:
                count += 1
            destination = target
        elif any(rx.search(body) for rx in BRIEF_RES[1:]):
            count += 1
            destination = None
        elif BRIEF_RES[0].search(body) or body.startswith(FIX_MARKER):
            destination = None
    return count


def rung_of(comments: Sequence[Dict[str, Any]]) -> int:
    """The rung of the ticket's latest rung marker, 0 when none
    (bus/history.py, loom#2457)."""
    return history.rung_of(comments)


def last_climb(comments: Sequence[Dict[str, Any]]) -> float:
    """When the ticket last moved on the ladder (bus/history.py)."""
    return history.last_climb(comments)


def stuck(comments: Sequence[Dict[str, Any]], open_threads: Sequence[str],
          checks_failing: bool, age: float, now: float = 0.0,
          no_test: bool = False, unticked: Sequence[str] = (),
          threads: Sequence[Dict[str, Any]] = (), review_check: str = DEFAULT_REVIEW_CHECK,
          failing_names: Sequence[str] = ()) -> bool:
    """Did the last fix round fail to move this pull request? True when a
    thread it was asked to fix is still open, or an open one in `threads`
    holds the same finding (bus/converge.py: same path, a nearby line, the
    same rule; the review bot may post it again as a new thread), when
    ordinary checks it was asked to fix still fail, when it was asked for a test and
    still has none, or when the
    pull request is older than STUCK_AGE and has not moved on the ladder for
    STUCK_AGE (age alone climbs once per window, not on every round)."""
    if age > STUCK_AGE and now - last_climb(comments) > STUCK_AGE:
        return True
    last = _last_fix(comments)
    if not last:
        return False
    if _finding_survived(last, open_threads, threads):
        return True
    if no_test and NO_TEST_HEADING in last:
        return True
    if _unticked_left(last, unticked):
        return True
    asked = converge.asked_checks(last) - {" ".join(review_check.split())}
    current = {" ".join(name.split()) for name in failing_names} if failing_names else asked
    return checks_failing and bool(asked & current)


def _last_fix(comments: Sequence[Dict[str, Any]]) -> str:
    return next((str(c["body"]) for c in reversed(comments)
                 if str(c.get("body") or "").startswith(FIX_MARKER)), "")


def _unticked_left(last: str, unticked: Sequence[str]) -> bool:
    """The last fix round named a criterion that is still unticked."""
    return bool(unticked) and UNTICKED_HEADING in last and any("- " + c in last for c in unticked)


def _finding_survived(last: str, open_threads: Sequence[str],
                      threads: Sequence[Dict[str, Any]]) -> bool:
    """A thread the last fix round asked about is still open, by its id or,
    posted again, by its finding's signature (bus/converge.py)."""
    return (bool(set(FIX_THREAD_RE.findall(last)) & set(open_threads))
            or bool(converge.persistent(last, (), threads)))


def review_findings_remain(last: str, threads: Sequence[Dict[str, Any]],
                           check: str, output: str) -> bool:
    """Whether a trusted thread or a blocking review marking survived a fix round."""
    if _finding_survived(last, [str(t.get("id")) for t in threads], threads):
        return True
    title, _, summary = output.partition("\n")
    match = _REVIEW_MARKINGS_RE.search(title)
    return bool(match and int(match[1]) > 0 and not degraded_review(title, summary)
                and converge.repeated_review_marking(last, check, summary))


def _end(thread: Dict[str, Any], field: str, index: int) -> Dict[str, Any]:
    nodes = (thread.get(field) or {}).get("nodes") or [{}]
    return nodes[index] or {}


def bot_marked_fixed(thread: Dict[str, Any], bot: str) -> bool:
    """An open thread the review bot opened whose newest comment is its own
    "Fixed in" reply, or whose root comment starts with "Fixed in <sha>"
    when no one wrote after it. A thread a person opened, or any reply
    after the bot's, stays open for a person or the brain."""
    if thread.get("isResolved"):
        return False
    comments = (thread.get("comments") or {}).get("nodes") or []
    root = _end(thread, "root", 0)
    if not root and comments:
        root = comments[0] or {}
    if not brain.by_bot(root, bot):
        return False
    if len(comments) <= 1:
        return str(root.get("body") or "").startswith(BOT_FIXED_PREFIX)
    last = comments[-1] or {}
    return brain.by_bot(last, bot) and str(last.get("body") or "").startswith(BOT_FIXED_PREFIX)


def trusted_threads(threads: Sequence[Dict[str, Any]], bot: str,
                    trusted: set) -> List[Dict[str, Any]]:
    """The open threads whose root comment the review bot or a trusted login
    wrote: the only ones that may count toward stuck(). On a public repo
    anyone can open a thread, and a stranger's thread at a finding's path and
    line must not climb the ticket's ladder or stop its rounds."""
    def ours(t: Dict[str, Any]) -> bool:
        root = _end(t, "root", 0) or _end(t, "comments", 0)
        return (brain.by_bot(root, bot)
                or rest_login(root.get("author")).lower() in trusted)
    return [t for t in threads if not t.get("isResolved") and ours(t)]


def bot_fixed(threads: Sequence[Dict[str, Any]], bot: str) -> List[str]:
    return [str(t.get("id")) for t in threads if bot_marked_fixed(t, bot)]


def _bot_minor(comment: Dict[str, Any], bot: str) -> bool:
    """The review bot's own finding (its app, not a person with its login)
    whose severity, the first field of its first line, is medium or low: the
    only findings the station may settle on a lane's answer (loom#2519)."""
    author = comment.get("author") or {}
    if author.get("__typename") != "Bot" or str(author.get("login") or "").lower() != bot.lower():
        return False
    severity = str(comment.get("body") or "").split("\n", 1)[0].split("|", 1)[0].lower()
    return bool(re.search(r"\b(medium|low)\b", severity)) and not re.search(
        r"\b(critical|high)\b", severity)


def lane_answered(comment: Dict[str, Any], trusted: set) -> bool:
    """A lane's answer to a finding, posted as the reply on its thread by a
    trusted login (bus/station.py writes it as the App)."""
    return (rest_login(comment.get("author")).lower() in trusted
            and bool(ANSWER_RE.match(str(comment.get("body") or ""))))


def answered_threads(threads: Sequence[Dict[str, Any]], trusted: set) -> List[str]:
    """The open threads a lane answered instead of changing the code: the
    thread carries the answer as one of its replies."""
    out = []
    for t in threads:
        if t.get("isResolved"):
            continue
        nodes = (t.get("comments") or {}).get("nodes") or []
        if any(lane_answered(c, trusted) for c in nodes):
            out.append(str(t.get("id")))
    return out


def review_again() -> str:
    """The comment that asks the review bot to review a pull request's head
    again (LOOM_REVIEW_AGAIN overrides the default)."""
    return os.environ.get("LOOM_REVIEW_AGAIN", "").strip() or REVIEW_AGAIN


def asked_threads(comments: Sequence[Dict[str, Any]]) -> set:
    """Every thread id a loom:fix comment on the ticket asked a lane to fix."""
    return {t for c in comments if str(c.get("body") or "").startswith(FIX_MARKER)
            for t in FIX_THREAD_RE.findall(str(c.get("body") or ""))}


def deferrable(threads: Sequence[Dict[str, Any]], bot: str, asked: set,
               rounds: int, immediate: bool = False) -> List[Dict[str, Any]]:
    """The open threads to defer to a follow-up issue, or [] unless every open
    thread is a medium or low finding the review bot opened that a fix round
    asked for, or the pull request has had DEFER_AFTER fix rounds. With
    `immediate` (a docs or tests change) any such finding defers at once,
    with no fix round. A bad-work finding never defers."""
    still = [t for t in threads if not t.get("isResolved")]

    def minor(t: Dict[str, Any]) -> bool:
        root = _end(t, "root", 0)
        body = str(root.get("body") or "")
        # A bad-work finding (bus/merge_tier.py) says the change does not do
        # what it claims: it goes back to the lane at any severity.
        return (brain.by_bot(root, bot) and bool(MINOR_RE.match(body))
                and not merge_tier.bad_work(body)
                and (immediate or str(t.get("id")) in asked or rounds >= DEFER_AFTER))
    return still if still and all(minor(t) for t in still) else []


def _finding_rule(thread: Dict[str, Any]) -> str:
    """The review bot's rule named on a deferred finding's first line, or
    "" when it is not a parseable finding."""
    root = _end(thread, "root", 0)
    lines = str(root.get("body") or "").strip().splitlines()
    first = lines[0] if lines else ""
    hit = merge_tier.finding(first)
    return str(hit[2]) if hit else ""


def finding_line(thread: Dict[str, Any]) -> str:
    """One ASCII line for a deferred finding: its severity line without the
    bot's symbols, its file, and a link to the thread."""
    root = _end(thread, "root", 0)
    lines = str(root.get("body") or "").strip().splitlines()
    first = lines[0] if lines else ""
    words = " ".join(first.encode("ascii", "ignore").decode().split())
    return "- %s in `%s`: %s" % (words or "finding", thread.get("path") or "?",
                                 root.get("url") or thread.get("id"))


def abandoned_notice(comment: Dict[str, Any], bot: str) -> bool:
    """Whether a pull-request comment is the review bot's Sentinel
    abandoned-review notice: its marker, from the bot's own login. The
    notice is the bot's record that a merged pull request left high or
    critical findings from an earlier review unanswered (loom#1933)."""
    user = comment.get("user") or {}
    login = str(user.get("login") or "").lower()
    return (user.get("type") == "Bot" and login == bot.lower() + "[bot]"
            and ABANDONED_MARKER in str(comment.get("body") or ""))


def abandoned_answered(comments: Sequence[Dict[str, Any]],
                       notice: Dict[str, Any],
                       authors: Optional[Sequence[str]] = None) -> bool:
    """Whether a comment after the notice answers it: it carries the
    factory's answer marker, or it links the notice (its #issuecomment
    anchor or its URL), and a trusted login wrote it (LOOM_BRIEF_AUTHORS,
    or `authors`): a stranger's comment on a public repo answers nothing."""
    trusted = {id(c) for c in history.trusted_comments(comments, authors)}
    marks = [ABANDONED_ANSWER_MARKER]
    if notice.get("id"):
        marks.append("#issuecomment-%s" % notice["id"])
    if notice.get("html_url"):
        marks.append(str(notice["html_url"]))
    after = False
    for comment in comments:
        if comment is notice:
            after = True
            continue
        if (after and id(comment) in trusted
                and any(m in str(comment.get("body") or "") for m in marks)):
            return True
    return False


def abandoned_answer(notice: Dict[str, Any],
                     findings: Sequence[Tuple[str, str, str]],
                     follow: Optional[int]) -> str:
    """The factory's answer to an abandoned-review notice, posted once
    every finding it names re-checks clean on the merged branch: it links
    the notice, names each finding and its re-check, and points at the
    follow-up issue that carries the settle."""
    lines = [ABANDONED_ANSWER_MARKER,
             "Answering the abandoned-review notice above (%s): the findings it "
             "names were re-checked on the merged branch, and each one passes "
             "now, so they read fixed rather than only addressed."
             % (notice.get("html_url") or "#issuecomment-%s" % notice.get("id"))]
    for severity, rule, path in findings:
        lines.append("- %s `%s` on `%s`: `ruff check --select %s` passes on the "
                     "merged branch" % (severity, rule.upper(), path, rule.upper()))
    if follow:
        lines.append("Follow-up: #%d carries the settle." % follow)
    return "\n".join(lines) + "\n"


def no_change_at(comments: Sequence[Dict[str, Any]]) -> float:
    return history.no_change_at(comments)


def no_change_rounds(comments: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    return history.no_change_rounds(comments)


def fixes_of(comments: Sequence[Dict[str, Any]]) -> int:
    return history.fixes_of(comments)


def pick_lane(lanes: Sequence[str], load: Dict[str, int]) -> str:
    """The least-loaded lane of a rung, the first listed on a tie."""
    return min(lanes, key=lambda lane: (load.get(lane, 0), lanes.index(lane)))


def tried_rungs(comments: Sequence[Dict[str, Any]]) -> set:
    """The rungs the ticket has run on since its ladder last started
    (bus/history.py, loom#2457)."""
    return history.tried_rungs(comments)


def _mark_model(body: str) -> Tuple[bool, Optional[str]]:
    """Whether a comment sets the ticket's model, and the model it sets: a
    factory rung marker gives its rung's model (rung 0 restarts the ladder
    and sets none), an equivalent move its equivalent model, a brain
    escalation its `Rung:` line's model."""
    found = [int(m.group(1)) for m in RUNG_RE.finditer(body)]
    if found:
        rung = found[-1]
        return True, CLIMB[rung - 1][1] if 1 <= rung <= len(CLIMB) else None
    equivalent = EQUIVALENT_RE.search(body)
    if equivalent:
        return True, equivalent.group(1)
    line = brain._RUNG_LINE.search(body) if body.startswith(brain.ESCALATE_MARKER) else None
    return (True, line.group(2)) if line else (False, None)


def known_models(env: Optional[Dict[str, str]] = None) -> set:
    """The model names Loom configures: every CLIMB, HARD_MODELS and
    EQUIVALENTS model, and each lane's LOOM_<LANE>_MODEL or LOOM_<LANE>_MODELS
    setting (an agy setting also with its effort suffix, as run_lane.sh adds
    it)."""
    env = os.environ if env is None else env
    found = {model for _, model in CLIMB} | set(HARD_MODELS.values())
    found |= {model for _, model, _ in EQUIVALENTS.values()}
    settings = {**{k: v for s in runners.TRACKED_SLOTS.values() for k, v in s.items()}, **env}
    for key, value in settings.items():
        if re.fullmatch(r"LOOM_[A-Z0-9_]+_MODELS?", key) and key != "LOOM_BRAIN_MODEL":
            for model in str(value).split():
                found |= {model} | {"%s-%s" % (model, e) for e in ("low", "medium", "high")}
    return found


def footer_run(body: Any, env: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, str]]:
    """(lane, model) from the runner's footer on a lane pull request body,
    the newest run on it, or None when the body has no footer or names a
    model Loom does not configure (known_models): a footer is text in a pull
    request body, so an unknown name never steers the ladder. Callers read it
    only from a trusted author's pull request in the ticket's own repo."""
    found = RUN_FOOTER_RE.findall(str(body or ""))
    if not found or found[-1][1] not in known_models(env):
        return None
    return found[-1][0], found[-1][1]


def ran_models(issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
               footer: Optional[Tuple[str, str]] = None) -> set:
    """The models the ticket was claimed on since its ladder last started
    (the newest rung 0 marker), each read from what ran (claim_models). On
    2026-10-16 a ticket's three attempts on gpt-6-sol carried no rung marker,
    and the factory moved it back to gpt-6-sol for a fourth."""
    ran: set = set()
    for comment, model in claim_models(issue, comments, footer):
        if comment is None:
            ran = set()  # a rung 0 marker starts the ladder again
        else:
            ran |= {model} - {None}
    return ran


def claim_models(issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
                 footer: Optional[Tuple[str, str]] = None) -> List[Tuple[Optional[Dict[str, Any]], Optional[str]]]:
    """Each claim comment, oldest first, as (comment, the model it ran on or
    None when nothing names one); a rung 0 marker appears as (None, None),
    where the ladder starts again. A claim ran on the Model: line in force:
    a rung marker, an equivalent move or a brain escalation sets it for the
    claims after it, and the body's line holds before the first of those
    when none rewrote it since (lanes/run_lane.sh runs a brief's Model: line
    as it is). A claim with no Model: line in force ran on the model the
    runner footer of its lane's pull request names (`footer`, (lane, model)),
    else on its lane's configured model setting (bus/brain.py lane_model),
    else on a model nothing names. Never a fixed lane-to-model map: on
    2026-10-17 five runs on lane claude used claude-opus-5-5 while the ladder
    recorded claude-sonnet-5-5 and gave up with two strong models untried.
    The dashboard reads the newest claim's model as the model the ticket's
    last run used."""
    match = re.search(r"^Model:[ \t]*(\S+)", str(issue.get("body") or ""), re.M)
    body_model = match.group(1) if match else None
    bodies = [str(c.get("body") or "") for c in comments]
    marks = [i for i, body in enumerate(bodies) if _mark_model(body)[0]]
    current = body_model if not marks else None
    out: List[Tuple[Optional[Dict[str, Any]], Optional[str]]] = []
    for i, body in enumerate(bodies):
        sets, model = _mark_model(body)
        if sets:
            if [m.group(1) for m in RUNG_RE.finditer(body)][-1:] == ["0"]:
                out.append((None, None))
            current = (body_model or model) if i == marks[-1] else model
            continue
        claim = CLAIMED_RE.fullmatch(body.strip())
        if claim:
            lane = claim.group(1)
            ran = footer[1] if footer and footer[0] == lane else brain.lane_model(lane)
            out.append((comments[i], current or ran))
    return out


def ran_rungs(issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
              footer: Optional[Tuple[str, str]] = None) -> set:
    """The rungs whose model the ticket already ran on (ran_models), with or
    without a rung marker: the ladder never gives a ticket a model that
    already failed it (docs/MUSE.md, Repeatedly stuck work)."""
    models = ran_models(issue, comments, footer)
    return {n for n, (_, model) in enumerate(CLIMB, 1) if model in models}


def issue_model(issue: Dict[str, Any]) -> str:
    match = re.search(r"^Model:[ \t]*(\S+)", str(issue.get("body") or ""), re.M)
    return match.group(1) if match else "unspecified"


def _ending(body: str) -> Optional[str]:
    """The classed reason a comment ends the attempt before it with
    (bus/history.py)."""
    return history._ending(body)


def _attempt_rows(comments: Sequence[Any], reset_at: Any = None) -> List[List[Any]]:
    """Each claim as [epoch, time, lane, reason it failed] (bus/history.py)."""
    return history._attempt_rows(comments, reset_at)


def attempts(comments: Sequence[Any], current: str = "") -> List[Tuple[int, str, str, str]]:
    """Each claim as (epoch, time, lane, reason it failed), oldest first
    (bus/history.py, loom#2457)."""
    return history.attempts(comments, current)


def _is_brief(body: str) -> bool:
    """Whether the comment assigns the ticket to a lane (bus/history.py)."""
    return history._is_brief(body)


# The head of the note _give_up leaves when a ticket is past the last rung.
GAVE_UP = "The factory tried every rung of the model ladder"
# A lane pull request past the model ladder stays open while its head moved
# this recently: a commit, or a review by the review bot or a trusted login
# (loom#3778). The station closed six finished pull requests, each approved
# by the review bot on its head minutes earlier, because a check had not run
# yet; six hours covers a slow check run and a hand-off session picking it up.
PAST_LADDER_PROGRESS_WINDOW = 6 * 3600
# The head of the one note on a past-ladder pull request the station keeps
# open and hands off with its ticket instead of closing it (loom#3778).
KEPT_PAST_LADDER = "Kept open by the station past the model ladder:"
# Why it stays open, the end of that note's first sentence.
KEPT_APPROVED = "the review bot or a trusted reviewer approved its head commit"
KEPT_CHECKS = "its checks pass or are still running, with none failed"
KEPT_PROGRESS = "its head moved in the last %d hours" % (PAST_LADDER_PROGRESS_WINDOW // 3600)
# The class bus/station.py's CLASS_RE reads off a reported reason.
ENDING_CLASS_RE = re.compile(r"^\[(size|limit|transient|work|factory|auth)\] ")


# A run cut off at a timeout: the agent's (lanes/agent_cli.sh classes exit 124
# [transient]) or the validation check's after the agent (lanes/run_lane.sh,
# the final or affected check exiting 124 parks [transient]), or a check that
# reports only TimeoutExpired errors in unchanged tests. The class may be
# missing (an older reason) or [work] (the station's own reclassing of a
# repeated timeout, below, or a check timeout parked before loom#2799), never
# [limit].
TIMEOUT_RE = re.compile(r"^(?:\[(?:transient|work)\] )?(?:agent exited 124(?!\d)"
                        r"|validation failed: the (?:affected )?check timed out after "
                        r"|validation failed: only unchanged test files reported TimeoutExpired errors)")
# AI-REVIEW 2026-11-11 [gpt-6.1-sol] R1 (PR #3019): inner test timeouts
# retain the same bounded escalation as agent and validation-check timeouts.
# Two runs in a row cut off on one ticket are the ticket's doing, not a lane's.
TIMEOUT_STRIKES = 2


def is_timeout(reason: str) -> bool:
    """Whether a classed timeout counts toward the ticket's strike limit."""
    return bool(TIMEOUT_RE.match(reason))


def timeouts_in_a_row(rows: Sequence[Tuple[int, str, str, str]]) -> int:
    """How many of the newest `rows` (attempts, oldest first) ended at an
    agent timeout, counting back until one ended any other way."""
    count = 0
    for row in reversed(rows):
        if not is_timeout(row[3]):
            break
        count += 1
    return count


def newest_ending_class(comments: Sequence[Any]) -> str:
    """The class of the ending that closed the ticket's newest claim: limit,
    transient, factory, auth or work. A reason with no class, and a newest
    claim with no recorded ending, are work (the cautious reading: only an
    ending that says the lane did no work may keep a ticket from climbing)."""
    rows = attempts(comments)
    match = ENDING_CLASS_RE.match(rows[-1][3]) if rows else None
    return match.group(1) if match else "work"


def attempts_since_brief(comments: Sequence[Any]) -> List[Tuple[int, str, str, str]]:
    """The attempts after the ticket's last brief (bus/history.py)."""
    return history.attempts_since_brief(comments)


def dead_lane(comments: Sequence[Any]) -> Optional[str]:
    """The one lane every attempt since the ticket's last brief ran on, or
    None (bus/history.py, loom#2457)."""
    return history.dead_lane(comments)


def _cell(text: str) -> str:
    """A reason as one table cell: its first line, with pipes escaped."""
    first = text.strip().splitlines()[0] if text.strip() else ""
    return first.replace("|", "\\|") or "-"


def attempt_models(issue: Dict[str, Any], comments: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """{a claim's created_at: the model it ran (claim_models)} for each claim
    whose model something names."""
    return {str(c.get("created_at")): model for c, model in claim_models(issue, comments)
            if c is not None and model}


def runaway_comment(trigger: str, rows: Sequence[Tuple[int, str, str, str]], model: str,
                    ran: Optional[Dict[str, str]] = None,
                    counted: Optional[Callable[[str], bool]] = None) -> str:
    """The comment a flagged ticket carries: why, and its attempt table, each
    attempt with the model it ran (`ran`, from attempt_models), else `model`.
    With `counted` (reason -> counts as a work attempt), each row says so: a
    brain read a limit row in the table as a counted attempt and filed a
    factory ticket against a detector that was right (2026-10-21)."""
    ran = ran or {}
    if counted is None:
        lines = ["Runaway: %s." % trigger, "| Time | Lane | Model | Reason |", "|---|---|---|---|"]
        lines += ["| %s | %s | %s | %s |" % (stamp, lane, ran.get(stamp) or model, _cell(reason))
                  for _, stamp, lane, reason in rows]
        return "\n".join(lines)
    lines = ["Runaway: %s." % trigger, "| Time | Lane | Model | Reason | Counted |",
             "|---|---|---|---|---|"]
    lines += ["| %s | %s | %s | %s | %s |" % (stamp, lane, ran.get(stamp) or model, _cell(reason),
                                              "yes" if counted(reason) else "no")
              for _, stamp, lane, reason in rows]
    return "\n".join(lines)


def repeated_no_reason(comments: Sequence[Dict[str, Any]]) -> bool:
    return history.repeated_no_reason(comments)


SUBMODULE_EDIT_RE = history.SUBMODULE_EDIT_RE


def needs_other_repo(comments: Sequence[Dict[str, Any]]) -> Optional[str]:
    return history.needs_other_repo(comments)


def base_pass_tests(comments: Sequence[Dict[str, Any]]) -> Optional[str]:
    return history.base_pass_tests(comments)


def current_rung(issue: Dict[str, Any]) -> int:
    """The rung whose model and lane the ticket runs on now, 0 when none: a
    brief can start on a ladder model, and failing there tries that rung."""
    m = re.search(r"^Model:\s*(\S+)", str(issue.get("body") or ""), re.M)
    model = m.group(1) if m else ""
    return next((n for n, (lanes, rung_model) in enumerate(CLIMB, 1)
                 if rung_model == model and _lane(issue) in lanes), 0)


def climb_rungs(tried: set, reached: int = 0) -> List[int]:
    """The rungs of CLIMB a ticket may still climb to, in order: each one not
    in `tried` above `reached`, the highest rung the ladder itself moved it
    to. Once it ran on the ladder's last rung or past it, every untried
    STRONG one instead, never back to a weaker model: with Opus the only
    strong model since 2026-10-21, a ticket Opus failed has none left."""
    if any(n >= len(LADDER) for n in tried | {reached}):
        return [n for n in range(1, len(CLIMB) + 1)
                if n not in tried and CLIMB[n - 1][1] in STRONG]
    return [n for n in range(reached + 1, len(CLIMB) + 1) if n not in tried]


def next_rung(tried: set, load: Dict[str, int], eligible: Optional[set] = None,
              reached: int = 0,
              lanes: Optional[Dict[int, Tuple[str, ...]]] = None) -> int:
    """The lowest rung of climb_rungs with a lane under RUNG_BUSY
    (docs/MUSE.md: a higher rung rather than a wait behind a busy lane that
    is up), else the one whose least-loaded lane holds the least, to wait
    there. 0 when none is left. Waiting on the lowest rung instead queued 33
    tickets on the one claude lane on 2026-10-13 while six other ladder slots
    sat idle. `lanes`, when given, maps each rung to the lanes that may serve
    it now (Factory._up_lanes): only those count toward its load, and a rung
    with none is passed over. Counting every CLIMB lane made rung 3 look free
    through the idle anthropic slots while they were out of credit."""
    untried = [n for n in climb_rungs(tried, reached)
               if (eligible is None or n in eligible) and (lanes is None or lanes.get(n))]
    if not untried:
        return 0
    least = {n: min(load.get(lane, 0)
                    for lane in (CLIMB[n - 1][0] if lanes is None else lanes[n]))
             for n in untried}
    free = [n for n in untried if least[n] < RUNG_BUSY]
    return free[0] if free else min(untried, key=lambda n: (least[n], n))


def pr_faults(details: Dict[str, Any], full: Dict[str, Any],
              runs: Sequence[Dict[str, Any]] = ()) -> List[str]:
    """What keeps a pull request from landing, in words for its ticket. A
    failing check is a red rollup or a failed run among `runs`, the newest
    run of each check (brain.newest_check_runs), which is what the fix brief
    quotes, so the factory and the brief name the same failures."""
    failed = any(r.get("conclusion") in brain.FAILED_CONCLUSIONS for r in runs)
    return [w for bad, w in ((failed or not brain._checks_green(details), "failing checks"),
                             (not brain._threads_resolved(details), "open review threads"),
                             (full.get("mergeable") is False, "a conflict")) if bad]


def chief_orphans(summary: str) -> Optional[List[int]]:
    """The tickets the plan check's `which epic` row says belong to no epic,
    when that row is the only one failing in its summary table; else None.
    A table row reads `| which epic | fail | #5, #9 belong to no epic - ... |`
    (services/_shared/personas/tpm/persona.py in the review bot's repo)."""
    failing = []
    for line in str(summary or "").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[1].lower() == "fail":
            failing.append((cells[0].lower(), "|".join(cells[2:])))
    if len(failing) != 1 or failing[0][0] != EPIC_ROW:
        return None
    named = failing[0][1].partition(" belong to no epic")[0]
    return [int(n) for n in _ORPHAN_NUMBER_RE.findall(named)] or None


def acceptance_criteria(body: str) -> List[str]:
    """Ticket checkboxes in the Acceptance criteria section, excluding plan filler."""
    found = []
    active = False
    for line in (body or "").splitlines():
        if line.strip() == "## Acceptance criteria":
            active = True
            continue
        if active and line.startswith("## "):
            break
        match = CRITERION_RE.match(line)
        if active and match:
            text = match.group(2).strip()
            if criterion_key(text) in _FILLER_CRITERION_KEYS:
                continue
            found.append(("x" if match.group(1).lower() == "x" else "") + " " + text)
    return found


_MD_LINK_RE = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")
_MD_MARK_RE = re.compile(r"[`*_~]")


def criterion_key(text: str) -> str:
    """A box's text for matching a pull request box to a ticket box: without
    a "not built: <reason>" suffix, markdown links, emphasis and code marks,
    runs of whitespace or trailing punctuation, and case (loom#2026)."""
    text = _MD_MARK_RE.sub("", _MD_LINK_RE.sub(r"\1", NOT_BUILT_RE.sub("", text)))
    return " ".join(text.split()).rstrip(".;:,").strip().casefold()


_FILLER_CRITERION_KEYS = frozenset(
    criterion_key(bullet.removeprefix("- [x] ")) for bullet in hunt_plan.FILLER_BULLETS
)


def unticked_criteria(ticket_body: str, pull_bodies: Sequence[str]) -> List[str]:
    """Every ticket box of any kind that a merge left open: neither ticked on
    the ticket nor ticked (without "not built") in any of these merged pull
    request bodies. This is what the ticket's requeue note names (loom#2333)."""
    built = set()
    for criterion in [c for body in pull_bodies for c in acceptance_criteria(body)]:
        checked, _, text = criterion.partition(" ")
        if checked == "x" and not NOT_BUILT_RE.search(text):
            built.add(criterion_key(text))
    left = []
    for criterion in acceptance_criteria(ticket_body):
        checked, _, text = criterion.partition(" ")
        if checked != "x" and criterion_key(text) not in built:
            left.append(text)
    return left


def unbuilt_criteria(ticket_body: str, pull_bodies: Sequence[str], *,
                     allow_unreported: bool = False) -> List[str]:
    """The unticked boxes that send a ticket back for more work: its code
    boxes. A box marked "not built: <reason>" answers a lane's gate but is
    still unbuilt, so a partial merge sends its ticket back (loom#2026). Live
    and operator boxes are the verify path's, so alone they send nothing back.
    A pre-claim check can let verification judge a merge with no report."""
    if allow_unreported and not any(acceptance_criteria(body) for body in pull_bodies):
        return []
    return [text for text in unticked_criteria(ticket_body, pull_bodies)
            if criteria_gate.kind(NOT_BUILT_RE.sub("", text)) == criteria_gate.CODE]


def missing_criteria(ticket_body: str, pull_body: str) -> List[str]:
    """Ticket criteria that a lane PR leaves unticked, excluding live checks
    and operator actions (bus/criteria_gate.py): only the station's verifier
    or the operator can meet those, so a lane is never asked to tick them."""
    ticket = acceptance_criteria(ticket_body)
    pull = acceptance_criteria(pull_body)
    states = {}
    for criterion in pull:
        checked, _, text = criterion.partition(" ")
        states[criterion_key(text)] = (checked == "x", bool(NOT_BUILT_RE.search(text)))
    missing = []
    for criterion in ticket:
        _, _, text = criterion.partition(" ")
        if (text.startswith(hold_boxes.EXTERNAL_HOLD_PREFIX)
                or criteria_gate.kind(NOT_BUILT_RE.sub("", text)) != criteria_gate.CODE):
            continue
        checked, not_built = states.get(criterion_key(text), (False, False))
        if not checked and not not_built:
            missing.append(text)
    return missing


def unproven_criteria(ticket_body: str, answer: str) -> List[str]:
    """Ticket code criteria a lane's no-change answer leaves unproven: not
    ticked on the ticket and not ticked in the answer's own Acceptance
    criteria checklist (the answer quotes the lane's summary, so its lines
    start with "> "). A "not built: <reason>" mark proves nothing here: the
    answer says the work is already done. Live and operator criteria are left
    to the verifier and the operator, as for a pull request (loom#2032)."""
    unquoted = "\n".join(re.sub(r"^>[ \t]?", "", line) for line in (answer or "").splitlines())
    ticked = set()
    for criterion in acceptance_criteria(unquoted):
        checked, _, text = criterion.partition(" ")
        if checked == "x" and not NOT_BUILT_RE.search(text):
            ticked.add(text.strip().casefold())
    missing = []
    for criterion in acceptance_criteria(ticket_body):
        checked, _, text = criterion.partition(" ")
        if checked == "x" or criteria_gate.kind(text) != criteria_gate.CODE:
            continue
        if text.strip().casefold() not in ticked:
            missing.append(text)
    return missing


def not_built_criteria(ticket_body: str, pull_body: str) -> List[str]:
    """Ticket criteria explicitly marked not built with a reason in a PR."""
    ticket = [item.partition(" ")[2] for item in acceptance_criteria(ticket_body)]
    marked = {NOT_BUILT_RE.sub("", item.partition(" ")[2]).strip().casefold()
              for item in acceptance_criteria(pull_body)
              if NOT_BUILT_RE.search(item.partition(" ")[2])}
    return [item for item in ticket
            if not item.strip().casefold().startswith("live:")
            and item.strip().casefold() in marked]


def is_code(path: str) -> bool:
    return path.lower().endswith(CODE_EXTS)


def is_test(path: str) -> bool:
    folders, _, name = path.lower().rpartition("/")
    return (bool({"test", "tests", "t", "spec", "__tests__"} & set(folders.split("/")))
            or name.startswith("test")
            or bool(TEST_NAME_RE.search(name)))


def lacks_test(paths: Sequence[str]) -> bool:
    """Does a change to these files change code and no test?"""
    return any(is_code(p) for p in paths) and not any(is_test(p) for p in paths)


def open_thread_ids(details: Dict[str, Any]) -> List[str]:
    threads = (details.get("reviewThreads") or {}).get("nodes") or []
    return [str(t.get("id")) for t in threads if not t.get("isResolved")]


def body_leak_hits(log: Sequence[str]) -> Optional[Dict[int, str]]:
    """{line of the scanned text: rule} when a leak-scan job log failed in its
    title-and-body section with a clean diff section; else None. The scanned
    text is the title on line 1 and the body from line 2."""
    marks = [l.strip() for l in log]
    if LEAK_TEXT_MARK not in marks or LEAK_DIFF_MARK not in marks:
        return None
    cut = len(marks) - 1 - marks[::-1].index(LEAK_TEXT_MARK)
    start = max((i for i in range(cut) if marks[i] == LEAK_DIFF_MARK), default=-1)
    diff, text = marks[start + 1:cut], log[cut + 1:]
    if (start < 0 or not any(l.startswith("leak guard: clean") for l in diff)
            or any(l.startswith(("BLOCKED", "FATAL")) for l in diff)):
        return None
    if not any(l.strip().startswith("BLOCKED") for l in text):
        return None
    hits = {int(m.group(1)): m.group(2) for m in map(LEAK_HIT_RE.match, text) if m}
    return hits or None


def refs_in_words(line: str, repo: str) -> str:
    """The line with each [owner/]name#N in words: "issue N of this repo" for
    the repo's own, "issue N of another repo" for any other."""
    owner, name = repo.lower().split("/", 1)

    def words(m: "re.Match[str]") -> str:
        own = m.group(2).lower() == name and (m.group(1) or owner).lower() == owner
        return "issue %s of %s" % (m.group(3), "this repo" if own else "another repo")
    return SCAN_REF_RE.sub(words, line)


def repair_leak_text(title: str, body: str, hits: Dict[int, str],
                     repo: str) -> Optional[Tuple[str, str, List[str]]]:
    """(title, body, what changed) with each flagged line rewritten in words,
    or dropped when it cannot be; None when a flag does not fit the text (a
    title that is not a reference, a line that is not there)."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if len(title.splitlines()) != 1:
        return None
    changed: List[str] = []
    dropped = set()
    for at, rule in sorted(hits.items()):
        refs = rule == LEAK_REF_RULE
        if at == 1:
            if not refs or not SCAN_REF_RE.search(title):
                return None
            title = refs_in_words(title, repo)
            changed.append("title: put a cross-repo issue reference in words")
        elif not 2 <= at <= len(lines) + 1:
            return None
        elif refs and SCAN_REF_RE.search(lines[at - 2]):
            lines[at - 2] = refs_in_words(lines[at - 2], repo)
            changed.append("body line %d: put a cross-repo issue reference in words" % (at - 1))
        else:
            dropped.add(at - 2)
            changed.append("body line %d: dropped (flagged as %s)" % (at - 1, rule))
    kept = [l for i, l in enumerate(lines) if i not in dropped]
    return title, "\n".join(kept), changed


def held_until(issue: Dict[str, Any]) -> float:
    """The ticket's Not before: time, 0 when it has none or it is unreadable."""
    try:
        return tickets.not_before(tickets.parse(issue.get("body"))[0]) or 0.0
    except ValueError:
        return 0.0


def landing_order(prs: List[Dict[str, Any]], tickets: Dict[int, Dict[str, Any]],
                  linked: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Land stack bases first, then priority and age among available pulls."""
    urgent = {n for n, issue in tickets.items() if set(FIRST) & set(_labels(issue))}
    ticket_of = {int(pr["number"]): n for n, pr in linked.items()}

    def rank(pr: Dict[str, Any]) -> int:
        issue = tickets.get(ticket_of.get(int(pr["number"])) or 0)
        return PRIORITIES.index(priority_of(issue or {}))
    ranked = sorted(prs, key=lambda p: (ticket_of.get(int(p["number"])) not in urgent,
                                        rank(p), str(p.get("created_at") or "")))
    by_head = {str((pr.get("head") or {}).get("ref") or ""): int(pr["number"])
               for pr in prs}
    remaining = list(ranked)
    ordered: List[Dict[str, Any]] = []
    while remaining:
        ready = next((pr for pr in remaining
                      if not _stack_parent(pr, by_head, {int(x["number"]) for x in remaining})), None)
        if ready is None:
            ordered.extend(remaining)
            break
        ordered.append(ready)
        remaining.remove(ready)
    return ordered


def _stack_parent(pr: Dict[str, Any], by_head: Dict[str, int],
                  remaining: set) -> Optional[int]:
    """The still-open pull request this pull is based on, if present."""
    # AI-REVIEW 2026-11-11 [claude-code/in-process/review] 2956-C5:
    # Incidental prose must not reorder a stack.
    declared = brain.BUILDS_ON_RE.search(str(pr.get("body") or ""))
    base_ref = str((pr.get("base") or {}).get("ref") or "")
    parent = int(declared.group(1)) if declared else (by_head.get(base_ref) if base_ref else None)
    return parent if parent in remaining and parent != int(pr["number"]) else None


def link_stack(gh: Any, repo: str, bottom: int, upper: int) -> None:
    """Link an upper pull request to its bottom through the stacks API."""
    # AI-REVIEW 2026-11-11 [codex/in-process/review] 2956-R1 (PR #2956):
    # A third member extends the existing stack instead of creating a second pair.
    if bottom == upper:
        return
    path = "/repos/%s/stacks" % repo
    data = gh.rest("GET", path).data
    for stack in data if isinstance(data, list) else []:
        numbers = [int(item.get("number") if isinstance(item, dict) else item)
                   for item in stack.get("pull_requests", [])]
        if bottom in numbers:
            if upper not in numbers:
                gh.rest("POST", "%s/%d/add" % (path, int(stack["number"])),
                        {"pull_requests": [upper]})
            return
    gh.rest("POST", path, {"pull_requests": [bottom, upper]})


def _older_overlap_candidates(pr: Dict[str, Any],
                              candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return older candidates on this pull request's base, oldest first."""
    number = int(pr.get("number") or 0)
    base = str((pr.get("base") or {}).get("ref") or "")
    older = [other for other in candidates
             if int(other.get("number") or 0) and int(other["number"]) < number
             and str((other.get("base") or {}).get("ref") or "") == base]
    older.sort(key=lambda item: int(item["number"]))
    return older


def _overlap_cache_key(repo: str, pr: Dict[str, Any],
                       older: List[Dict[str, Any]]) -> Tuple[Tuple[Any, ...], bool]:
    """Build the overlap cache key and whether all of its refs are stable."""
    number = int(pr.get("number") or 0)
    base = str((pr.get("base") or {}).get("ref") or "")
    own_sha = str((pr.get("head") or {}).get("sha") or "")
    peer_shas = tuple((int(other["number"]),
                       str((other.get("head") or {}).get("sha") or "")) for other in older)
    key = (repo, number, own_sha, base, peer_shas)
    return key, bool(own_sha) and all(sha for _, sha in peer_shas)


def _scan_overlapping_peer(gh: Any, repo: str, number: int,
                           older: List[Dict[str, Any]]) -> Optional[int]:
    """Return the first older pull request whose changed hunks overlap."""
    own_files: Optional[List[Dict[str, Any]]] = None
    for other in older:
        other_number = int(other.get("number") or 0)
        if own_files is None:
            own_files = hunk_overlap.pull_files(gh, repo, number)
        right = hunk_overlap.pull_files(gh, repo, other_number)
        if hunk_overlap.files_overlap(own_files, right):
            return other_number
    return None


def _remember_overlap(key: Tuple[Any, ...], overlap: Optional[int]) -> None:
    """Cache a stable overlap result, evicting the oldest entry at capacity."""
    _OVERLAP_MEMO[key] = overlap
    if len(_OVERLAP_MEMO) > 5000:
        _OVERLAP_MEMO.pop(next(iter(_OVERLAP_MEMO)))


def overlapping_peer(gh: Any, repo: str, pr: Dict[str, Any],
                     candidates: List[Dict[str, Any]]) -> Optional[int]:
    """Find the oldest open pull request on the same base with overlapping hunks."""
    older = _older_overlap_candidates(pr, candidates)
    key, cacheable = _overlap_cache_key(repo, pr, older)
    if cacheable and key in _OVERLAP_MEMO:
        return _OVERLAP_MEMO[key]
    overlap = _scan_overlapping_peer(gh, repo, int(pr.get("number") or 0), older)
    if cacheable:
        _remember_overlap(key, overlap)
    return overlap


def with_model(body: str, model: str) -> str:
    """The ticket body with its Model: header line set to `model`, or to its
    stand-in when it is forbidden (tickets.allowed_model)."""
    model = tickets.allowed_model(model)
    head, sep, rest = body.partition("\n\n")
    if MODEL_LINE.search(head + "\n"):
        return MODEL_LINE.sub("Model: %s\n" % model, head + "\n", count=1).rstrip("\n") + sep + rest
    return "Model: %s\n%s" % (model, body)


def without_model(body: str) -> str:
    """The ticket body without its Model: header line, so the lane's own
    default model runs it."""
    head, sep, rest = body.partition("\n\n")
    return MODEL_LINE.sub("", head + "\n", count=1).rstrip("\n") + sep + rest


# What difficulty_of reads for a ticket whose Difficulty line is missing or
# names none. Difficulty routes nothing (loom#3550): a remote lane's claim
# brief and the dashboard still show it.
DEFAULT_DIFFICULTY = "medium"


def has_difficulty(issue: Dict[str, Any]) -> bool:
    """Whether the ticket's own Difficulty: line names one of
    tickets.DIFFICULTIES (difficulty_of gives DEFAULT_DIFFICULTY in place of
    one that does not)."""
    try:
        found = str(tickets.parse(issue.get("body"))[0].get("Difficulty", "")).strip().lower()
    except ValueError:
        return False
    return found in tickets.DIFFICULTIES


def difficulty_of(issue: Dict[str, Any]) -> str:
    """The ticket's Difficulty: line, DEFAULT_DIFFICULTY when it has none
    readable or it names none. Shown, never routed on."""
    if not has_difficulty(issue):
        return DEFAULT_DIFFICULTY
    return str(tickets.parse(issue.get("body"))[0]["Difficulty"]).strip().lower()


def base_of(issue: Dict[str, Any]) -> str:
    """The ticket's Base: line, "" (the default branch) when it has none
    readable: the base a runner brief for the ticket names, as the
    dispatch stop reads it (bus/runners.py _base_red)."""
    try:
        return str(tickets.parse(issue.get("body"))[0].get("Base") or "")
    except ValueError:
        return ""


def public_only(lane: str) -> bool:
    """Whether the lane takes public repos only, by the station's claim rule
    (station.needs_public_repo): PUBLIC_ONLY, a slot sent to cluster runners
    (LOOM_RUNNER_SLOTS), or a free, remote or agy lane. One rule for both: the
    factory once offered openrouter and workersai to private repos, the claim
    refused each, and those tickets cycled every pass (loom#2358)."""
    from .station import needs_public_repo
    return needs_public_repo(lane, "")


def lanes_for(private: bool) -> Tuple[str, ...]:
    """The lanes of LANE_ORDER a repo may run on, cheapest first: a private
    repo's skip the public-only ones."""
    return tuple(x for x in LANE_ORDER if not (private and public_only(x)))


def agy_takes_header(issue: Dict[str, Any], rung_only: bool = False) -> bool:
    """Whether agy can take the ticket's Model: header when it is kept."""
    match = re.search(r"^Model:\s*(\S+)", str(issue.get("body") or ""), re.M)
    if not match:
        return True
    model = match.group(1)
    if rung_only and model not in (rung_model for _, rung_model in LADDER):
        return True
    from .station import lane_takes_model
    return lane_takes_model("agy", model)


def _placements(found: Dict[str, Dict[int, Dict[str, Any]]]) -> Dict[str, Tuple[str, str]]:
    """"OWNER/NAME#N" -> (state, lane) for each ticket, before a pass moves any."""
    return {"%s#%s" % (repo, number): (_state(issue), _lane(issue))
            for repo, issues in found.items() for number, issue in issues.items()}


# What a merge attempt came to (Factory._merge).
MERGE_DONE = "done"
MERGE_BEHIND = "behind"
MERGE_REFUSED = "refused"
_BEHIND_REFUSAL = re.compile(r"behind|out[ -]of[ -]date|not[ -]up[ -]to[ -]date", re.I)


def _refused_as_behind(err: Exception) -> bool:
    """Whether the merge call itself was refused for being behind its base:
    a 405 saying so. A gate's ValueError, a shadow hold and a rate limit never
    are, whatever their text says."""
    return (isinstance(err, GitHubError) and not isinstance(err, (ShadowHeld, RateLimited))
            and err.status == 405 and bool(_BEHIND_REFUSAL.search("%s %s" % (err, err.body))))


def _author(full: Dict[str, Any]) -> str:
    return str((full.get("user") or {}).get("login") or "")



def open_blockers(gh: Any, repo: str, issue: Dict[str, Any],
                  dependency: Callable[[str, int], Optional[Dict[str, Any]]]) -> List[str]:
    """The issues still open that hold the ticket: those its brief's Blocked
    on section names (bus/brief_check.py blocked_on), read through
    `dependency`, which answers None for an issue it cannot read (that holds),
    then those GitHub's own "blocked by" relationship names (native_blockers).
    Each is #N (this repo) or owner/name#N. A ticket with neither costs no
    request. The factory's queued hold and the station's claim both ask this,
    so the two cannot disagree on what blocks a ticket (loom#3129)."""
    number = int(issue["number"])
    still = ["#%d" % n for n in brief_check.blocked_on(issue.get("body")) if n != number
             and (dependency(repo, n) or {}).get("state") != "closed"]
    return still + [ref for ref in native_blockers(gh, repo, issue) if ref not in still]


def native_blockers(gh: Any, repo: str, issue: Dict[str, Any]) -> List[str]:
    """The open issues GitHub's own "blocked by" relationship names for
    the ticket, as #N (this repo) or owner/name#N. Read only when the
    issue's dependency summary counts an open blocker, so a ticket with
    none costs no request. A read that fails holds the ticket, naming the
    summary's count: a lane must not take work whose blocker is unknown."""
    summary = issue.get("issue_dependencies_summary") or {}
    if not isinstance(summary, dict) or not summary.get("blocked_by"):
        return []
    number = int(issue["number"])
    try:
        found = list(gh.paginate("/repos/%s/issues/%d/dependencies/blocked_by" % (repo, number)))
    except RateLimited:
        raise
    except GitHubError:
        return ["%d open issue(s) GitHub lists as blocking it" % int(summary["blocked_by"])]
    refs = []
    for blocker in found if isinstance(found, list) else []:
        if not isinstance(blocker, dict) or blocker.get("state") == "closed":
            continue
        where = str(blocker.get("repository_url") or "").rsplit("/repos/", 1)[-1]
        refs.append(("#%d" if where in ("", repo) else where + "#%d") % int(blocker["number"]))
    return refs


def lane_state(lane: str) -> str:
    """The state a ticket takes on `lane`: remote pull lanes claim queued."""
    return "queued" if lane in REMOTE_LANES else "briefed"


class Factory:
    # How the base run of a remote-lane pull request gets a tree; None clones.
    base_clone: Optional[Callable[[str, str], str]] = None

    def __init__(self, gh: GitHub, repos: Sequence[str], now: float,
                 trusted: Sequence[str] = (),
                 briefers: Sequence[str] = (),
                 review_check: str = DEFAULT_REVIEW_CHECK,
                 review_bot: str = DEFAULT_REVIEW_BOT,
                 review_checks: Optional[Dict[str, str]] = None,
                 merge: Callable[..., Any] = brain.merge,
                 fix: Callable[..., Any] = brain.fix,
                 move: Callable[..., Any] = brain.move,
                 limited: Sequence[str] = (),
                 no_test_repos: Sequence[str] = (),
                 available: Optional[Sequence[str]] = None,
                 close: Optional[Callable[..., Any]] = None,
                 held: Sequence[str] = (),
                 capped: Sequence[str] = (),
                 model_limits: Optional[Dict[str, Dict[str, float]]] = None,
                 silent: Optional[Dict[str, float]] = None,
                 down: Sequence[str] = (),
                 limit_until: Optional[Dict[str, float]] = None,
                 benched: Sequence[Tuple[str, str]] = (),
                 known_waits: Optional[Dict[str, str]] = None,
                 human: Callable[..., Any] = brain.human,
                 place: Callable[..., Any] = brain.place_under_epic,
                 plan_check: str = DEFAULT_PLAN_CHECK,
                 scope: Optional[scope_fit.Ask] = None,
                 demoted: Optional[Dict[str, str]] = None,
                 operators: Optional[Sequence[str]] = None,
                 no_lane_since: Optional[Dict[str, float]] = None,
                 reroute_after: Optional[float] = None,
                 lint_run: Callable[..., Optional[bool]] = merge_tier.run_ruff,
                 runner_stops: Optional[Callable[[str, str, str], bool]] = None) -> None:
        self.gh = gh
        self.repos = list(repos)
        self.now = now
        self.trusted = {t.lower() for t in trusted}
        # LOOM_TRUSTED_BRIEFERS: their loom:ticket briefs are tickets here;
        # their comments and pull requests are not trusted.
        self.briefers = {b.lower() for b in briefers}
        self.review_check = review_check
        # LOOM_REVIEW_CHECKS (brain.review_checks): a repo's own review check,
        # keyed by the lower-cased repo; a repo not in it reads review_check.
        self.review_checks = {k.lower(): v for k, v in (review_checks or {}).items()}
        self.review_bot = review_bot
        # The lint re-check for settled findings (merge_tier.run_ruff).
        self.lint_run = lint_run
        self.merge, self.fix, self.move = merge, fix, move
        self.human = human
        # Puts a ticket that sits under no epic under one (brain.place_under_epic).
        self.place = place
        self.plan_check = plan_check
        self.close = close if close is not None else _default_close
        self.limited = set(limited)
        # Lanes whose fresh heartbeat says unavailable for another reason (an
        # expired key, a lane stopped on purpose): their briefed tickets step
        # aside as from a limit. Left to the BRIEFED_STALL move, three tickets
        # waited two hours on lanes whose key had expired (2026-10-19).
        self.down = set(down)
        # Lane slots demoted for bad work (bus/scorecard.py), and why: down
        # for build tickets until the operator clears them.
        self.demoted = dict(demoted or {})
        self.down |= set(self.demoted)
        # Lane -> epoch its limit lifts, from its heartbeat (retry_at).
        self.limit_until = dict(limit_until or {})
        # Lane -> {model: epoch its limit lifts}: a lane with a model ladder
        # is up while one model is limited, but not for that model.
        self.model_limits = dict(model_limits or {})
        # (provider, model) pairs benched for everyone after repeated failure
        # (bus/bench.py, loom#969): a lane of the provider does not run that
        # model, whatever the ticket pins, until the bench list lets it back.
        self.benched = [(str(p), str(m)) for p, m in benched]
        # Lanes whose heartbeat says available; None trusts every lane not
        # at a limit.
        self.available = None if available is None else set(available)
        self.preferred_lanes: Set[str] = set()
        # The tickets the station holds, "owner/repo#n": held for a factory
        # incident (they keep their running label and lane, but no lane is
        # working them) or refused this pass by the unproven-work gate.
        self.held = set(held)
        # The repos at their open pull request cap by the station's count this
        # pass: it claims none of their build tickets, so a queued one is not
        # briefed (loom#3158). Their briefed build tickets come in `held`.
        self.capped = set(capped)
        # The briefed build tickets of those repos, "owner/repo#n" (a fix
        # round is claimed over the cap, so it is not here): their brief
        # cannot be written, so they go back to the queue with no lane.
        self.cap_held: Set[str] = set()
        # "owner/repo#n" of each brief in a lane inbox: the station wrote it
        # and the run is starting, so the ticket is not stalled.
        self.in_inbox: Set[str] = set()
        self.pending_fix_at: Optional[Callable[[str, List[Any]], Optional[float]]] = None
        # Lane -> seconds since its last heartbeat, for each local lane
        # without a live one; silent_running is the lanes found holding a
        # running ticket past SILENT_MAX, with those tickets.
        self.silent = dict(silent or {})
        self.silent_running: Dict[str, List[Tuple[str, int]]] = {}
        # "OWNER/NAME#N" -> why this pass left that ticket where it is, for
        # the station to time (invariants.ticket_waiting). A ticket held by
        # its own Not before: line is waiting on purpose and is not here.
        self.waits: Dict[str, str] = {}
        # The same map as the last pass left it (the station's saved waits): a
        # ticket whose reason is unchanged is not announced again.
        self.known_waits = dict(known_waits or {})
        # "OWNER/NAME#N" -> when the ticket first waited with no lane that
        # takes it (the station's ticket-waits.json, no_lane_since): past
        # reroute_after it is rerouted, past NO_LANE_HANDOFF handed off.
        self.no_lane_since = dict(no_lane_since or {})
        self.reroute_after = no_lane_reroute() if reroute_after is None else reroute_after
        # How long a queued pinned ticket waits for its model before a free
        # lane by cost takes it (pin_fallback_after); None never.
        self.pin_fallback = pin_fallback_after()
        # The tickets whose no-lane wait ended this pass: a lane took them,
        # they were rerouted, or they went to the hand-off pool. The station
        # clears their no_lane_since.
        self.settled: set = set()
        # The operators whose answers on the dashboard (bus/answer.py) count:
        # LOOM_OPERATORS, else the person logins among the trusted ones.
        self.operators = [o.lower() for o in (operators if operators is not None
                                              else answer.operators(trusted=trusted))]
        self._private: Dict[str, bool] = {}
        self.no_test_repos = {r.lower() for r in no_test_repos}
        # Sends the scope check's prompt to a cheap model (bus/scope_fit.py);
        # None skips the check.
        self.scope = scope
        self.actions = 0
        self.load: Dict[str, int] = {}
        self.landed: set = set()
        self.updated: set = set()
        # Repo -> the pull request holding its landing lock, or None; read
        # once a pass (bus/landing.py).
        self.locks: Dict[str, Optional[int]] = {}
        # Repos where a held pull request was brought up to date this pass
        # (_keep_current), apart from `updated` so it never delays a landing.
        self.kept_current: set = set()
        # (repo, pull request) sent back for a fix round this pass, by the
        # judge or by branch hygiene: hygiene leaves those to the round
        # already opened.
        self.sent_back: set = set()
        # Repo -> how many pull requests branch hygiene brought up to date
        # this pass (HYGIENE_UPDATES_PER_REPO bounds it), and the (repo,
        # reason) skips it has already logged this pass, so a locked or
        # spent repo is named once, not once per waiting pull request.
        self.hygiene_updates: Dict[str, int] = {}
        self._hygiene_noted: set = set()
        self._runs: Dict[str, List[Dict[str, Any]]] = {}
        # Re-review requests posted this pass (claimed.REREVIEW_PER_RUN bounds it).
        self._review_asks = 0
        # The tickets named by After: lines, and closed tickets whose lane
        # pull requests are still open, read once a pass.
        self._depends: Dict[str, Optional[Dict[str, Any]]] = {}
        self._merged_prs: Dict[str, Dict[int, int]] = {}
        # Each repo's open pull requests, read once a pass by _open_lane_pull.
        self._open_pulls: Dict[str, List[Dict[str, Any]]] = {}
        self._closed_pulls: Dict[str, List[Dict[str, Any]]] = {}
        self._stack_checked: set = set()
        self._overlap_unknown: set = set()
        self._overlap_health: Dict[Tuple[str, int, str], bool] = {}
        # Each repo's `area:` labels, read once a pass by _repo_areas.
        self._areas: Dict[str, Optional[List[str]]] = {}
        # Whether a runner slot's live base-red record stops a repo on a
        # base (bus/runners.py Runners.stops, the dispatch read), or None
        # when no reader was wired (a factory built away from the station):
        # a lane pick skips a stopped slot (loom#3211). Read once per
        # (lane, repo, base) a pass.
        self.runner_stops = runner_stops
        self._stops_cache: Dict[Tuple[str, str, str], bool] = {}

    # -- reads -----------------------------------------------------------
    def _trusted(self, item: Dict[str, Any]) -> bool:
        """Opened by a trusted login, and not assigned to another operator
        (docs/LANES.md, Two Looms on shared repos): that operator's Loom
        moves it, not this one. The station logs each such skip once."""
        login = str((item.get("user") or {}).get("login") or "").lower()
        return (bool(login) and login in self.trusted
                and tickets.owned_elsewhere(item, self.trusted) is None)

    def _trusted_ticket(self, item: Dict[str, Any]) -> bool:
        """A ticket a briefing login filed (tickets.brief_author_trusted),
        not assigned to another operator; a trusted briefer's own loom:ticket
        is a hand-off, whoever it is assigned to among them."""
        return (tickets.brief_author_trusted(item, self.trusted, self.briefers)
                and tickets.owned_elsewhere(item, self.trusted, self.briefers) is None)

    def _dependency(self, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """The ticket an After: line names, read once a pass; None when it
        cannot be read, which keeps the hold."""
        key = "%s#%d" % (repo, number)
        if key not in self._depends:
            try:
                data = self.gh.rest("GET", "/repos/%s/issues/%d" % (repo, number)).data
                self._depends[key] = data if isinstance(data, dict) else None
            except RateLimited:
                raise
            except GitHubError as err:
                _say("could not read %s: %s" % (key, err))
                self._depends[key] = None
        return self._depends[key]

    def _ticket(self, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """A trusted ticket issue, read once a pass; None when it cannot be
        read or a stranger opened it."""
        data = self._dependency(repo, number)
        return data if data is not None and self._trusted_ticket(data) else None

    def _tickets(self, repo: str) -> Dict[int, Dict[str, Any]]:
        data = self.gh.paginate("/repos/%s/issues?labels=loom:ticket&state=open" % repo)
        return {int(i["number"]): i for i in data
                if isinstance(i, dict) and "pull_request" not in i and "number" in i
                and self._trusted_ticket(i)}

    def _status_note(self, repo: str, number: int, text: str) -> None:
        """A routine event on the ticket's one status comment, edited in place
        (bus/status.py): a new comment would email the operator (loom#866)."""
        status.add(self.gh, repo, number, text, self.now, self.trusted)

    def _comments(self, repo: str, number: int) -> List[Dict[str, Any]]:
        """An issue's comments (a ticket's or a pull request's) from trusted
        logins only."""
        data = self.gh.paginate("/repos/%s/issues/%d/comments" % (repo, number))
        return [c for c in data if isinstance(c, dict) and self._trusted(c)]

    def _human_holder(self, repo: str, issue: Dict[str, Any]) -> Optional[str]:
        """The login of a person's session that claims the issue by
        assignment or by its claim comment (bus/human_claims.py), else None.
        Asked only of a ticket about to get a lane; its comments are read
        once a pass, and only when it has any."""
        reader = getattr(self, "_human_reader", None)
        if reader is None:
            reader = self._human_reader = human_claims.Reader(
                lambda r, n: self.gh.paginate("/repos/%s/issues/%d/comments" % (r, n)))
        return reader.holder(repo, issue)

    def _trusted_comments(self, repo: str, number: int) -> List[Dict[str, Any]]:
        """A pull request's comments by trusted logins, in order: anyone can
        comment on a public repo, so a marker counts only from these. By
        author alone (brain.trusted_comments), unlike _comments: a marker is
        read the same whoever the pull request is assigned to."""
        return brain.trusted_comments(self.gh.paginate(
            "/repos/%s/issues/%d/comments" % (repo, number)), sorted(self.trusted))

    def _is_private(self, repo: str) -> bool:
        """Whether the repo is private; unreadable counts as private."""
        if repo not in self._private:
            data = self.gh.rest("GET", "/repos/%s" % repo).data
            self._private[repo] = not isinstance(data, dict) or data.get("private") is not False
        return self._private[repo]

    def _takes_work(self, lane: str) -> bool:
        """Whether the lane may be given a ticket now: not at a limit, its
        heartbeat says available, and not down (self.down, which holds the
        demoted lanes too). Every lane choice reads this one test: a queued
        ticket's lane, a lane move, a stall move, a rung or model lane. It
        once left out self.down, so a demoted lane with a fresh heartbeat was
        given queued tickets and the same pass's step-aside moved each
        straight off again (loom#2430)."""
        return (lane not in self.limited and lane not in self.down
                and (self.available is None or lane in self.available))

    def _serves(self, lane: str, model: str) -> bool:
        """Whether the lane can run this model now: no limit on it there and
        not benched for failing."""
        return (model not in self.model_limits.get(lane, {})
                and not bench.is_benched(self.benched, lane, model))

    def _free(self, lane: str) -> bool:
        """A lane that takes work (_takes_work) and holds no briefed or
        running ticket."""
        return self._takes_work(lane) and self.load.get(lane, 0) == 0

    def _preferred_first(self, lanes: Iterable[str]) -> List[str]:
        return sorted(lanes, key=lambda lane: lane not in self.preferred_lanes)

    def _runner_stops(self, lane: str, repo: str, base: str) -> bool:
        """Whether the runner ledger stops `repo` on `lane`'s slot for
        `base`, through the station's runner_stops (bus/runners.py
        Runners.stops, the read dispatch itself makes): a slot it stops is
        skipped like a busy one, a normal skip with no note or park, so the
        next lane by cost takes the ticket (loom#3211). No reader wired
        stops nothing."""
        if self.runner_stops is None:
            return False
        key = (lane, repo, base)
        if key not in self._stops_cache:
            self._stops_cache[key] = bool(self.runner_stops(lane, repo, base))
        return self._stops_cache[key]

    def _lane_move(self, repo: str, issue: Dict[str, Any],
                   old: str = "", allow_remote: bool = True) -> Optional[str]:
        """The first free lane of lanes_for the repo, cheapest first, other
        than `old`, whatever the ticket's Difficulty: line (loom#3550); None
        when it should wait."""
        base = base_of(issue)
        agy_ok = agy_takes_header(issue, rung_only=True)
        body = str(issue.get("body") or "")
        return next((x for x in self._preferred_first(lanes_for(self._is_private(repo)))
                     if x != old and (allow_remote or x not in REMOTE_LANES)
                     and (x != "agy" or agy_ok) and not self._runner_stops(x, repo, base)
                     and memo_chain.lane_refused(x, body) is None
                     and self._free(x)), None)

    def _check_runs(self, repo: str, sha: str) -> List[Dict[str, Any]]:
        """The newest run of each check on the commit, all pages."""
        runs: List[Dict[str, Any]] = []
        for page in range(1, 11):
            data = self.gh.rest("GET", "/repos/%s/commits/%s/check-runs?filter=all&per_page=100&page=%d"
                                % (repo, sha, page)).data or {}
            batch = [r for r in data.get("check_runs") or [] if isinstance(r, dict)]
            runs += batch
            if len(batch) < 100:
                break
        return brain.newest_check_runs(runs)

    def _files(self, repo: str, number: int) -> List[str]:
        """Every file path the pull request changes, all pages (GitHub lists
        at most 3000)."""
        paths: List[str] = []
        for page in range(1, 31):
            data = self.gh.rest("GET", "/repos/%s/pulls/%d/files?per_page=100&page=%d"
                                % (repo, number, page)).data or []
            batch = [str(f.get("filename") or "") for f in data if isinstance(f, dict)]
            paths += batch
            if len(batch) < 100:
                break
        return paths

    def _vacuous_findings(self, repo: str, number: int,
                          full: Dict[str, Any], issue: Dict[str, Any]) -> List[str]:
        """Check changed Python sources for vacuous lookup and fixture edits."""
        sha = str((full.get("head") or {}).get("sha") or "")
        found = vacuous.pull_findings(self.gh, repo, number, sha,
                                      str(issue.get("body") or ""))
        if _lane(issue) not in REMOTE_LANES:
            # A local lane's run already reported its own base pass.
            return found
        base = str((full.get("base") or {}).get("sha") or "")
        if not base:
            return found
        modules = vacuous.added_test_modules(self.gh, repo, number)
        return found + vacuous.base_run_findings(repo, base, sha, modules,
                                                 self.base_clone)

    def _prior_vacuous_fixture_findings(
            self, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]]) -> List[Tuple[int, str]]:
        """Fixture findings from fix comments, attributed to the run's model rung."""
        claim_models_by_comment = {id(comment): model for comment, model in
                                   claim_models(issue, comments) if comment is not None}
        prior: List[Tuple[int, str]] = []
        current_model = None
        for comment in comments:
            body = str(comment.get("body") or "")
            if any(int(match.group(1)) == 0 for match in RUNG_RE.finditer(body)):
                prior.clear()
                current_model = None
            if id(comment) in claim_models_by_comment:
                current_model = claim_models_by_comment[id(comment)]
            if not body.startswith(FIX_MARKER) or not current_model:
                continue
            rung = next((rung_number for rung_number, (_, model) in enumerate(CLIMB, 1)
                         if model == current_model), 0)
            if not rung:
                continue
            for match in re.finditer(r"^Factory finding: (.+)$", body, re.M):
                prior.extend((rung, item.strip()) for item in match.group(1).split("; ")
                             if item.strip().startswith(vacuous.FIXTURE_FINDING_PREFIX))
        return prior

    def _repeated_vacuous_findings(
            self, repo: str, full: Dict[str, Any], issue: Dict[str, Any],
            comments: Sequence[Dict[str, Any]], findings: Sequence[str]) -> List[str]:
        """Fixture findings repeated on a previous, lower ladder rung."""
        footer = self._footer(repo, full)
        model = footer[1] if footer else issue_model(issue)
        rung = next((rung_number for rung_number, (_, name) in enumerate(CLIMB, 1)
                     if name == model), 0)
        return vacuous.repeated_fixture_findings(
            findings, self._prior_vacuous_fixture_findings(issue, comments), rung)

    def _hold_repeated_vacuous_findings(self, repo: str, issue: Dict[str, Any],
                                        findings: Sequence[str]) -> None:
        """Hold a repeated fixture gate finding for the brain, without a rung."""
        names = _labels(issue)
        if "needs-brain" in names:
            return
        finding = "; ".join(findings)
        self._status_note(repo, int(issue["number"]),
                          "Not climbing the model ladder: the vacuous-test gate found the same "
                          "fixture finding on two rungs. The repeated finding is quoted here: "
                          '"%s". The brain decides whether the ticket needs a fixture exemption.'
                          % finding)
        labels = names + ["needs-brain"]
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, int(issue["number"])),
                     {"labels": labels})
        issue["labels"] = [{"name": label} for label in labels]
        self.actions += 1

    def _needs_test(self, repo: str, number: int, issue: Dict[str, Any]) -> bool:
        """Does this pull request change code and no test, in a repo and on a
        ticket that ask for tests?"""
        if repo.lower() in self.no_test_repos or REVERT_LABEL in _labels(issue):
            return False
        if TESTS_NONE_RE.search(str(issue.get("body") or "")):
            return False
        return lacks_test(self._files(repo, number))

    def _review_state(self, repo: str, number: int, sha: str, pushed_at: float) -> str:
        """"wait" while any check runs; "reviewed" once the review check has
        run on this commit; else "unreviewed", which never merges."""
        runs = self._runs[sha] = self._check_runs(repo, sha)
        if any(r.get("status") != "completed" for r in runs):
            return "wait"
        if any(r.get("name") == self.check_for(repo) for r in runs):
            return "reviewed"
        if self.now - pushed_at <= REVIEW_GRACE:
            # A fresh push: its checks and review may not have started yet,
            # and the open threads still belong to the last head.
            return "wait"
        _say("%s#%d has no %s on its head commit; it waits for the brain"
             % (repo, number, self.check_for(repo)))
        return "unreviewed"

    def _reviewed_since(self, repo: str, sha: str, since: float) -> bool:
        """Has the review check finished on this commit at or after `since`?"""
        check = self.check_for(repo)
        return any(r.get("name") == check and _ts(r.get("completed_at")) >= since
                   for r in self._runs.get(sha, []))

    def check_for(self, repo: str) -> str:
        """The review check `repo` is held for: its own from review_checks,
        else the global review_check."""
        return self.review_checks.get(repo.lower()) or self.review_check

    # -- writes ----------------------------------------------------------
    def _threads(self, repo: str, number: int) -> List[Dict[str, Any]]:
        """The pull request's review threads, with their replies."""
        owner, name = repo.split("/", 1)
        data = self.gh.graphql(THREADS_QUERY, {"owner": owner, "name": name,
                                               "number": number}) or {}
        review_threads = ((((data.get("repository") or {}).get("pullRequest") or {})
                           .get("reviewThreads") or {}))
        threads = review_threads.get("nodes") or []
        total_count = review_threads.get("totalCount")
        if type(total_count) is not int or total_count != len(threads):
            raise ValueError("pull request review threads were not fully read")
        return threads

    def _resolve_bot_fixed(self, repo: str, number: int) -> None:
        picked = bot_fixed(self._threads(repo, number), self.review_bot)
        for thread_id in picked:
            self.gh.graphql(RESOLVE_MUTATION, {"id": thread_id})
        if picked:
            _say("resolved %d thread(s) on %s#%d that the review bot marked fixed"
                 % (len(picked), repo, number))

    def _reclass(self, repo: str, number: int, sha: str, full: Dict[str, Any]) -> None:
        """Raise the pull request's class label to what its head's files say,
        never lower it. A pull request with no class label is left as it is."""
        have = class_of(full)
        if not have or (repo, number, sha) in _CLASSED:
            return
        base = str((full.get("base") or {}).get("ref") or "main")
        found = self.gh.rest("GET", "/repos/%s/contents/%s?ref=%s"
                             % (repo, quote(change_class.SENSITIVE_FILE, safe="/"), quote(base)),
                             ok=(404,)).data
        patterns: List[str] = []
        if isinstance(found, dict) and found.get("content"):
            import base64
            patterns = change_class.parse_patterns(
                base64.b64decode(found["content"]).decode("utf-8", "replace"))
        kind = change_class.classify(self._files(repo, number), patterns)
        _CLASSED[(repo, number, sha)] = kind
        if CLASS_RANK[kind] <= CLASS_RANK[have]:
            return
        self.gh.rest("DELETE", "/repos/%s/issues/%d/labels/%s"
                     % (repo, number, quote("class:" + have, safe="")), ok=(404,))
        self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": ["class:" + kind]})
        full["labels"] = [x for x in full.get("labels") or []
                          if (x.get("name") if isinstance(x, dict) else x)
                          not in ("class:" + have, "class:" + kind)] + [{"name": "class:" + kind}]
        self.actions += 1
        _say("%s#%d changes %s files on its head %s; its class:%s label is now class:%s"
             % (repo, number, kind, sha[:12], have, kind))

    def _mark_sensitive(self, repo: str, number: int, full: Dict[str, Any]) -> None:
        """A sensitive-class pull request is never merged by the factory: mark
        it needs-brain so the brain reviews and merges it (docs/MUSE.md,
        Merge by change class). The mark is added once."""
        if "needs-brain" in _labels(full):
            return
        self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": ["needs-brain"]})
        self.actions += 1
        _say("%s#%d is a sensitive change; marked needs-brain for the brain" % (repo, number))

    def _follow_up(self, repo: str, number: int, ticket: int, sha: str,
                   picked: Sequence[Dict[str, Any]], rounds: int) -> int:
        """The open follow-up issue for this pull request's deferred findings,
        filed now unless an earlier pass already filed it."""
        title = DEFER_TITLE % number
        known = (title, DEFER_TITLE_LEGACY % (repo, number))
        for found in self.gh.paginate("/repos/%s/issues?labels=%s&state=open" % (repo, DEFER_LABEL)):
            if isinstance(found, dict) and found.get("title") in known and self._trusted(found):
                return int(found["number"])
        if picked and all(_finding_rule(t) == "missing-test-coverage" for t in picked):
            _say("skipped follow-up for %s#%d: %d coverage-only "
                 "(missing-test-coverage) finding(s)" % (repo, number, len(picked)))
            return 0
        body = ("Review findings deferred from #%d (ticket #%d) when it landed: the "
                "review check passed on %s after %d fix round(s), and these medium or "
                "low findings were still open. The brain rewrites this into a ticket "
                "or closes it.\n\n%s\n" % (number, ticket, sha[:12], rounds,
                                             "\n".join(finding_line(t) for t in picked)))
        brain._check_written_text(title + "\n" + body)
        made = self.gh.rest("POST", "/repos/%s/issues" % repo,
                            {"title": title, "body": body, "labels": [DEFER_LABEL]}).data or {}
        return int(made.get("number") or 0)

    def _defer_minor(self, repo: str, number: int, ticket: int, sha: str,
                     comments: Sequence[Dict[str, Any]], immediate: bool = False) -> bool:
        """Defer the open medium and low findings of a reviewed, green pull
        request, then resolve them. True when it did. With `immediate` (docs,
        tests, or a revert) they defer at once. The follow-up issue is not
        filed here: the pull request has not merged, and may never
        (settle_deferred files it once it does)."""
        threads = self._threads(repo, number)
        rounds = fixes_of(comments)
        picked = deferrable(threads, self.review_bot, asked_threads(comments), rounds, immediate)
        if not picked:
            return False
        ids = ",".join(str(t.get("id")) for t in picked)
        notify.post(self.gh, repo, ticket, DEFERRED_MARKER % (number, sha[:12], rounds, ids)
                    + "\nMedium or low review findings on #%d are deferred; the follow-up "
                    "issue is filed once it merges." % number, notify.RECORD)
        reply = ("Deferred: a medium or low finding still open after %d fix round(s), "
                 "with the review check passed on %s. A follow-up issue is filed once "
                 "this pull request merges." % (rounds, sha[:12]))
        for t in picked:
            self.gh.graphql(REPLY_MUTATION, {"id": str(t.get("id")), "body": reply})
            self.gh.graphql(RESOLVE_MUTATION, {"id": str(t.get("id"))})
        self.actions += 1
        _say("deferred %d finding(s) on %s#%d until it merges" % (len(picked), repo, number))
        return True

    def settle_deferred(self, repo: str, issue: Dict[str, Any]) -> None:
        """File the follow-up issue for findings deferred on a ticket's pull
        request, once that pull request has merged and only for the findings
        still standing on the merged head (a thread the later commits made
        outdated is gone). Once per pull request."""
        number = int(issue["number"])
        comments = self._comments(repo, number)
        text = "\n".join(str(c.get("body") or "") for c in comments)
        for pr, sha, rounds, ids in DEFERRED_RE.findall(text):
            pr_number = int(pr)
            if DEFERRED_FILED_MARKER % pr_number in text:
                continue
            data = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, pr_number)).data or {}
            if not data.get("merged_at") and not data.get("merged"):
                continue
            wanted = set(ids.split(","))
            standing = [t for t in self._threads(repo, pr_number)
                        if str(t.get("id")) in wanted and not t.get("isOutdated")]
            if standing:
                self._follow_up(repo, pr_number, number, sha, standing, int(rounds))
            notify.post(self.gh, repo, number, DEFERRED_FILED_MARKER % pr_number
                        + "\nDeferred findings of #%d: %d still standing on the merged head."
                        % (pr_number, len(standing)), notify.RECORD)
            self.actions += 1
            _say("settled the deferred findings of %s#%d (%d standing)"
                 % (repo, pr_number, len(standing)))

    def settle_merged(self, repo: str, issue: Dict[str, Any]) -> None:
        """The settles of a merged, shipped or verified ticket: the
        deferred findings' follow-up (settle_deferred) and any
        abandoned-review notice on its merged pull request
        (settle_abandoned)."""
        self.settle_deferred(repo, issue)
        self.settle_abandoned(repo, issue)

    def settle_abandoned(self, repo: str, issue: Dict[str, Any]) -> None:
        """Settle a Sentinel abandoned-review notice on a ticket's merged
        pull request (loom#1933): file one loom:triage follow-up naming
        the findings, re-check each high or critical lint finding on the
        merged branch with its own ruff rule, and answer the notice once
        every re-check passes. A finding that still hits, or that cannot
        be re-checked, leaves the notice unanswered and the follow-up
        standing for a lane or the operator. Once per notice."""
        number = int(issue["number"])
        pr_number = self._merged_pull(repo, number)
        if pr_number is None:
            return
        comments = self.gh.paginate("/repos/%s/issues/%d/comments" % (repo, pr_number))
        notices = [c for c in comments if isinstance(c, dict)
                   and abandoned_notice(c, self.review_bot)]
        for notice in notices:
            if abandoned_answered(comments, notice, sorted(self.trusted)):
                continue
            findings = self._abandoned_findings(repo, pr_number)
            follow = self._abandoned_follow_up(repo, pr_number, notice, findings)
            if not findings or self.actions >= MAX_ACTIONS:
                continue
            verdicts = [self._recheck_on_main(repo, pr_number, rule, path)
                        for _, rule, path in findings]
            if any(v is not False for v in verdicts):
                continue
            body = abandoned_answer(notice, findings, follow)
            brain._check_written_text(body)
            notify.post(self.gh, repo, pr_number, body, notify.RECORD)
            self.actions += 1
            _say("answered the abandoned-review notice on %s#%d" % (repo, pr_number))

    def _abandoned_follow_up(self, repo: str, pr_number: int,
                             notice: Dict[str, Any],
                             findings: Sequence[Tuple[str, str, str]]) -> Optional[int]:
        """The open follow-up issue for a merged pull request's
        abandoned-review notice, filed now unless an earlier pass already
        filed it (the title search mirrors _follow_up)."""
        title = ABANDONED_TITLE % pr_number
        for found in self.gh.paginate("/repos/%s/issues?labels=%s&state=open" % (repo, DEFER_LABEL)):
            if isinstance(found, dict) and found.get("title") == title and self._trusted(found):
                return int(found["number"])
        if self.actions >= MAX_ACTIONS:
            return None
        named = ("\n".join("- %s `%s` on `%s`" % (severity, rule.upper(), path)
                           for severity, rule, path in findings)
                 or "- the findings could not be read from the review threads this pass")
        quoted = "\n".join("> " + line for line in str(notice.get("body") or "").splitlines())
        body = ("The review bot's Sentinel left an abandoned-review notice on #%d "
                "(%s): the pull request merged while high or critical findings from "
                "an earlier review had never got a reply. Settle it by re-checking "
                "each finding on the merged branch; the factory answers the notice "
                "itself once every re-check passes.\n\n%s\n"
                % (pr_number, notice.get("html_url") or "no link read", named))
        if quoted:
            body += "\n%s\n" % quoted
        brain._check_written_text(title + "\n" + body)
        made = self.gh.rest("POST", "/repos/%s/issues" % repo,
                            {"title": title, "body": body, "labels": [DEFER_LABEL]}).data or {}
        self.actions += 1
        return int(made.get("number") or 0) or None

    def _abandoned_findings(self, repo: str,
                            pr_number: int) -> List[Tuple[str, str, str]]:
        """(severity, rule, path) for the review bot's high or critical
        lint findings on the pull request, read from its review threads:
        the findings a re-check can settle. A thread list that cannot be
        read settles nothing."""
        try:
            threads = self._threads(repo, pr_number)
        except RateLimited:
            raise
        except (GitHubError, ValueError):
            return []
        found: Dict[Tuple[str, str], str] = {}
        for thread in threads:
            root = _end(thread, "root", 0)
            author = root.get("author") or {}
            if (author.get("__typename") != "Bot"
                    or str(author.get("login") or "").lower() != self.review_bot.lower()):
                continue
            hit = merge_tier.finding(str(root.get("body") or ""))
            if not hit or hit[0] not in merge_tier.HIGH_SEVERITIES:
                continue
            if not merge_tier.lint_rule(hit[2]):
                continue
            path = str(thread.get("path") or "")
            if path:
                found[(hit[2], path)] = hit[0]
        return sorted((severity, rule, path)
                      for (rule, path), severity in found.items())

    def _recheck_on_main(self, repo: str, pr_number: int, rule: str,
                         path: str) -> Optional[bool]:
        """One abandoned finding re-checked on the merged branch (the
        pull request's base, as it now stands), with merge_tier.run_ruff's
        answer: True still hits, False passes, None could not be read or
        run."""
        import base64
        try:
            pr = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, pr_number)).data or {}
            branch = str((pr.get("base") or {}).get("ref") or "")
            data = self.gh.rest("GET", "/repos/%s/contents/%s?ref=%s"
                                % (repo, quote(path, safe="/"), quote(branch, safe=""))).data
            if not branch or not isinstance(data, dict) or not data.get("content"):
                return None
            text = base64.b64decode(str(data["content"])).decode("utf-8", "replace")
        except RateLimited:
            raise
        except (GitHubError, ValueError, TypeError, KeyError, AttributeError):
            return None
        return self.lint_run(rule, path, text)

    def _close_unmerged_follow_ups(self, repo: str) -> None:
        """Close, as not planned, each open follow-up issue of a pull request
        that closed unmerged: its findings never landed."""
        for found in self.gh.paginate("/repos/%s/issues?labels=%s&state=open" % (repo, DEFER_LABEL)):
            if not isinstance(found, dict) or not self._trusted(found):
                continue
            title = str(found.get("title") or "")
            match = DEFER_TITLE_RE.match(title)
            if not match:
                continue
            pr = self.gh.rest("GET", "/repos/%s/pulls/%s" % (repo, match.group(1))).data or {}
            if pr.get("state") != "closed" or pr.get("merged_at") or pr.get("merged"):
                continue
            if self.actions >= MAX_ACTIONS:
                return
            closing.close(self.gh, repo, int(found["number"]),
                          "Pull request #%s closed without merging, so these findings "
                          "never landed." % match.group(1), "not_planned")
            self.actions += 1
            _say("closed %s#%s: pull request #%s closed unmerged"
                 % (repo, found["number"], match.group(1)))

    def _tried(self, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
               failed_here: bool = True, footer: Optional[Tuple[str, str]] = None) -> Tuple[set, int]:
        """(the rungs the ticket has tried, the highest rung the ladder itself
        reached). Tried: those the ladder moved it to and it was claimed on,
        the one it failed on (`failed_here`), and every rung whose model one
        of its claims ran (ran_rungs). Only the ladder's own climbs make a
        lower rung a move down (climb_rungs)."""
        climbed = tried_rungs(comments)
        if failed_here:
            climbed |= {current_rung(issue)} - {0}
        return climbed | ran_rungs(issue, comments, footer), max(climbed, default=0)

    def _rung_lanes(self, repo: str, rung: int) -> Tuple[str, ...]:
        """The lanes of a CLIMB rung that may take this repo's work: a lane
        that takes public repos only never takes a private repo's."""
        lanes = CLIMB[rung - 1][0]
        if self._is_private(repo):
            lanes = tuple(lane for lane in lanes if not public_only(lane))
        return lanes

    def _up_lanes(self, repo: str) -> Dict[int, Tuple[str, ...]]:
        """Each CLIMB rung's lanes that may serve it now for this repo: they
        take work (_takes_work) and hold no limit on the rung's model there."""
        return {n: tuple(lane for lane in self._rung_lanes(repo, n)
                         if self._takes_work(lane) and self._serves(lane, CLIMB[n - 1][1]))
                for n in range(1, len(CLIMB) + 1)}

    def _move_capped(self, repo: str, issue: Dict[str, Any],
                     comments: Sequence[Dict[str, Any]]) -> bool:
        """Hold a ticket moved move_cap() times with no claim for the brain.
        A ticket a person claimed (claim:<login>) is never held (loom#2003)."""
        if person_claim(issue):
            return False
        moves = unclaimed_moves(comments, sorted(self.trusted))
        if not brain.past_move_cap(moves):
            return False
        names = brain.hold_unclaimed(self.gh, repo, int(issue["number"]), _labels(issue), moves)
        issue["labels"] = [{"name": x} for x in names]
        self.actions += 1
        return True

    def _rungs_left(self, repo: str, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
                    footer: Optional[Tuple[str, str]] = None) -> List[int]:
        """The rungs the ticket may still climb to that have a lane for its
        repo, free or not; [] once every such rung was tried."""
        return [n for n in climb_rungs(*self._tried(issue, comments, footer=footer))
                if self._rung_lanes(repo, n)]

    def _climb(self, repo: str, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
               why: str, head: str = "Repeatedly stuck", failed_here: bool = True,
               skip: int = 0, footer: Optional[Tuple[str, str]] = None,
               before_apply: Optional[Callable[[str, str], bool]] = None,
               only_free_rung: int = 0) -> Optional[str]:
        """Put the ticket on its next rung (climb_rungs): its Model: line and
        lane label, and a rung marker. The rung it ran on counts as tried when
        it failed there. only_free_rung confines the climb to a specific rung
        with an idle lane. Returns the lane, or None when no rung it may climb
        to has a lane up: every such rung was tried (_rungs_left says which),
        or each is down or at a limit and the ticket waits."""
        number = int(issue["number"])
        if RUNAWAY in _labels(issue):
            return None  # held until a brain clears the label
        if person_claim(issue):
            return None  # a person's claimed work never climbs (loom#2003)
        if self._move_capped(repo, issue, comments):
            return None
        tried, reached = self._tried(issue, comments, failed_here, footer)
        body = str(issue.get("body") or "")
        # A memo critic never climbs onto its author's provider (bus/memo_chain.py).
        up = {n: tuple(x for x in lanes if memo_chain.lane_refused(x, body) is None)
              for n, lanes in self._up_lanes(repo).items()}
        if only_free_rung:
            up = {only_free_rung: tuple(x for x in up.get(only_free_rung, ()) if self._free(x))}
        rung = next_rung(tried | ({skip} - {0}), self.load, {n for n in up if up[n]}, reached,
                         lanes=up)
        if not rung:
            return None
        lanes, model = up[rung], CLIMB[rung - 1][1]
        lane = pick_lane(lanes, self.load)
        if rung == len(LADDER):
            _say("%s#%d is on the last rung of the model ladder (%s on %s): one more "
                 "failure leaves it past the ladder and its lane pull request stalls"
                 % (repo, number, model, lane))
        moved_before_climb = before_apply is not None
        if before_apply is not None and not before_apply(lane, model):
            return None
        if not moved_before_climb:
            body = with_model(str(issue.get("body") or ""), model)
            self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
            kept = [x for x in _labels(issue) if not x.startswith("lane:")] + ["lane:" + lane]
            self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": kept})
            issue["body"] = body
            issue["labels"] = [{"name": x} for x in kept]
        self._status_note(repo, number, "%s\n%s (%s): the factory moved this ticket up the "
                          "model ladder to rung %d, %s on lane %s." % (
                              history.rung_marker(rung), head, why, rung, model, lane))
        self.load[lane] = self.load.get(lane, 0) + 1
        return lane

    def _give_up(self, repo: str, issue: Dict[str, Any], why: str,
                 ran: Sequence[str] = ()) -> None:
        """Leave the ticket failed for the brain, naming the ladder models it
        ran on (`ran`). Only once _rungs_left is empty: every rung with a lane
        for its repo was tried, or is weaker than a strong model that was."""
        number = int(issue["number"])
        if RUNAWAY in _labels(issue):
            return
        if _state(issue) != "failed":
            self.move(self.gh, repo, number, "failed",
                      note=GAVE_UP + " (%s; ran on %s). "
                           "The brain rewrites this brief smaller, or asks the "
                           "operator one exact question." % (why, ", ".join(ran) or "none"))
            _say("%s#%d is past the last rung; left failed for the brain" % (repo, number))

    def _trusted_open(self, repo: str, pr: Dict[str, Any],
                      open_threads: Sequence[str]) -> List[Dict[str, Any]]:
        """The pull request's open threads that may count toward stuck
        (trusted_threads); read only when it has open threads at all."""
        if not open_threads:
            return []
        return trusted_threads(self._threads(repo, int(pr["number"])), self.review_bot,
                               self.trusted)

    def _hand_off_failed(self, repo: str, issue: Dict[str, Any]) -> None:
        """Put a ticket whose fix rounds stopped past the ladder in the
        hand-off pool (HANDOFF_LABEL), left loom:failed; _hand_off is the
        no-lane route, which leaves it queued."""
        names = _labels(issue)
        if HANDOFF_LABEL in names:
            return
        kept = names + [HANDOFF_LABEL]
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, int(issue["number"])),
                     {"labels": kept})
        issue["labels"] = [{"name": x} for x in kept]

    def _past_ladder_keep(self, repo: str, pr: Dict[str, Any]) -> str:
        """Why a lane pull request past the model ladder stays open, or "" when
        it closes (loom#3778): the review bot or a trusted login approved its
        head commit (KEPT_APPROVED); its checks pass, or still run with no
        failed run, and it has no conflict (KEPT_CHECKS); or its head moved in
        the last PAST_LADDER_PROGRESS_WINDOW (KEPT_PROGRESS). A check still
        running never counts against it. One GraphQL read, plus the head's
        check runs when no approval decides and the rollup passes or runs."""
        number = int(pr["number"])
        details = brain._pr_graphql(self.gh, repo, number)
        sha = str(details.get("headRefOid") or (pr.get("head") or {}).get("sha") or "")
        if not sha:
            return ""
        reviews = [r for r in (details.get("reviews") or {}).get("nodes") or []
                   if isinstance(r, dict) and self._trusted_reviewer(r)
                   and str((r.get("commit") or {}).get("oid") or "") == sha]
        if self._approved(reviews):
            return KEPT_APPROVED
        if self._checks_pass_or_run(repo, pr, details, sha):
            return KEPT_CHECKS
        since = self.now - PAST_LADDER_PROGRESS_WINDOW
        if (_ts(merge_verdict.head_commit(details).get("committedDate")) >= since
                or any(_ts(r.get("submittedAt")) >= since for r in reviews)):
            return KEPT_PROGRESS
        return ""

    def _trusted_reviewer(self, review: Dict[str, Any]) -> bool:
        """A review by the review bot's app, or by a trusted login (an App in
        the trusted list by its login with or without "[bot]")."""
        if merge_verdict.by_bot(review, self.review_bot):
            return True
        author = review.get("author") or {}
        login = str(author.get("login") or "").lower()
        names = {login, login + "[bot]"} if author.get("__typename") == "Bot" else {login}
        return bool(login) and bool(names & self.trusted)

    @staticmethod
    def _approved(reviews: Sequence[Dict[str, Any]]) -> bool:
        """Some reviewer's newest verdict on the head is an approval, and no
        reviewer's is a change request."""
        newest: Dict[str, Dict[str, Any]] = {}
        for r in reviews:
            if r.get("state") not in brain.REVIEW_DECIDES:
                continue
            login = str((r.get("author") or {}).get("login") or "").lower()
            if str(r.get("submittedAt") or "") >= str((newest.get(login) or {}).get("submittedAt") or ""):
                newest[login] = r
        states = {str(r.get("state")) for r in newest.values()}
        return "APPROVED" in states and "CHANGES_REQUESTED" not in states

    def _checks_pass_or_run(self, repo: str, pr: Dict[str, Any],
                            details: Dict[str, Any], sha: str) -> bool:
        """The head's rollup is SUCCESS, PENDING or EXPECTED, no check run on
        it failed, and it has no conflict."""
        if pr.get("mergeable") is False or details.get("mergeable") == "CONFLICTING":
            return False
        if brain._rollup_state(details) not in ("SUCCESS", "PENDING", "EXPECTED"):
            return False
        runs = self._runs.get(sha)
        if runs is None:
            runs = self._runs[sha] = self._check_runs(repo, sha)
        return not any(r.get("conclusion") in brain.FAILED_CONCLUSIONS for r in (runs or ()))

    def _past_ladder_pr_reopened(self, repo: str, number: int) -> bool:
        """A different actor reversing the station's close takes over the pull request."""
        notes = (str(c.get("body") or "") for c in self._comments(repo, number))
        if not any(note.startswith("Closed by the station: its ticket ")
                   and "past the last rung of the model ladder" in note for note in notes):
            return False
        events = self.gh.paginate("/repos/%s/issues/%d/events" % (repo, number))
        lifecycle = sorted(
            (e for e in events if isinstance(e, dict)
             and e.get("event") in ("closed", "reopened")),
            key=lambda e: (_ts(e.get("created_at")), str(e.get("id") or "").zfill(20)),
        )
        if len(lifecycle) < 2:
            return False
        closed, reopened = lifecycle[-2:]
        if (closed["event"], reopened["event"]) != ("closed", "reopened"):
            return False
        closer, opener = (
            rest_login(actor).lower() if isinstance(actor, dict) else ""
            for actor in (closed.get("actor"), reopened.get("actor"))
        )
        if not closer or not opener or closer == opener:
            return False
        station = brain.writer_login(self.gh).lower()
        return not station or closer == station

    def _close_past_ladder_pr(self, repo: str, pr: Dict[str, Any],
                              comment: str = "") -> bool:
        """Close an open lane pull request whose ticket is past the last rung of
        the model ladder, naming why, so the lane does not stall on it
        indefinitely. Leaves it open, handed off with its ticket, when
        _past_ladder_keep gives a reason (loom#3778), or when a different
        actor reopened it. Never deletes its branch. Return whether it closed."""
        number = int(pr["number"])
        kept = self._past_ladder_keep(repo, pr)
        if kept:
            self._note_kept_past_ladder(repo, number, kept)
            _say("%s#%d kept open past the model ladder: %s" % (repo, number, kept))
            return False
        if self._past_ladder_pr_reopened(repo, number):
            _say("%s#%d kept open past the model ladder: another actor reopened it" % (repo, number))
            return False
        comment = comment or ("Closed by the station: its ticket is past the last rung of the "
                   "model ladder and is left loom:failed for the brain, which re-briefs "
                   "the work as a new loom:ticket.")
        self.close(self.gh, repo, number, comment)
        self.actions += 1
        _say("closed %s#%d: its ticket is past the model ladder" % (repo, number))
        return True

    def _note_kept_past_ladder(self, repo: str, number: int, why: str) -> None:
        """Say once on a past-ladder pull request the station keeps open why
        it stays open and who takes it from here (loom#3778)."""
        if any(str(c.get("body") or "").startswith(KEPT_PAST_LADDER)
               for c in self._comments(repo, number)):
            return
        notify.post(self.gh, repo, number, (
            "%s %s. Its ticket is past the last rung of the model ladder and stays "
            "loom:failed, and this pull request is handed off with it instead of closed, "
            "so the hand-off session or the brain can finish and merge it. The station "
            "closes it only once none of that holds: no approval on its head, no checks "
            "passing or running, and no new commit or review for %d hours." % (
                KEPT_PAST_LADDER, why, PAST_LADDER_PROGRESS_WINDOW // 3600)),
            notify.HELD)
        self.actions += 1

    def _send_back(self, repo: str, pr: Dict[str, Any], issue: Dict[str, Any],
                   comments: List[Dict[str, Any]], why: str,
                   open_threads: Sequence[str] = (), checks_failing: bool = False,
                   no_test: bool = False, unticked: Sequence[str] = (),
                   ticked: Sequence[str] = (), conflict_only: bool = False,
                   unproven: Sequence[str] = (), finding: str = "") -> None:
        number = int(issue["number"])
        held = SEND_BACK_HOLDS & set(_labels(issue))
        if held:
            # A person has it (no more rounds, no more comments), or the round
            # cap, a hold or a past-the-ladder give-up put it with the brain:
            # another round is a comment nobody asked for.
            _say("%s#%d is held (%s); not sent back for %s"
                 % (repo, number, ", ".join(sorted(held)), why))
            return
        box_budget = no_change.active(comments) and bool(unproven_criteria(str(issue.get("body") or ""), ""))
        threads = self._trusted_open(repo, pr, open_threads)
        review_stuck = (not conflict_only and not box_budget
                        and self._review_stuck(repo, pr, _last_fix(comments), threads))
        if review_stuck and self.hold_review_split(repo, issue, comments):
            return
        if checks_failing and not box_budget and self._past_no_change(repo, issue, comments):
            return
        age = self.now - _ts(pr.get("created_at"))
        sha = str((pr.get("head") or {}).get("sha") or "")
        failing_names = [str(r.get("name") or "") for r in self._runs.get(sha, [])
                         if r.get("conclusion") in brain.FAILED_CONCLUSIONS]
        # A conflict alone is mechanical (the fix brief's runner merges the
        # base), so it never climbs, waits for a rung or closes the pull
        # request past the ladder, however old the pull request is
        # (loom#1963): a ready pull request that hand merges left
        # conflicting got no brief at all once its age read as stuck.
        if (not conflict_only and not box_budget
                and (review_stuck or stuck(comments, open_threads, checks_failing, age, self.now,
                                           no_test, tuple(unticked) + tuple(unproven), threads,
                                           self.check_for(repo), failing_names))
                and not self._climb_or_stop(repo, pr, issue, comments, why)):
            return
        notes = TEST_NOTES if no_test else FIX_NOTES
        if finding:
            notes += "\n\nFactory finding: " + finding
        if unticked:
            try:
                # Criteria are ticket text: one the written-text check refuses
                # (a closing keyword, a path) must not stop the send-back.
                brain._check_written_text(unticked_notes(unticked))
                notes = unticked_notes(unticked)
            except ValueError as err:
                _say("%s#%d: unticked criteria not quoted in the fix note (%s)"
                     % (repo, number, err))
        if ticked:
            try:
                brain._check_written_text(ticked_notes(ticked))
                notes = ticked_notes(ticked)
            except ValueError as err:
                _say("%s#%d: ticked criteria not quoted in the fix note (%s)"
                     % (repo, number, err))
        if unproven:
            try:
                brain._check_written_text(unproven_notes(unproven))
                notes = unproven_notes(unproven)
            except ValueError as err:
                _say("%s#%d: unproven criteria not quoted in the fix note (%s)"
                     % (repo, number, err))
        sent = self._open_round(repo, int(pr["number"]), issue, notes)
        if sent is False:
            # brain.fix found nothing new to say and wrote nothing.
            _say("%s#%d not sent back for #%d (%s): the brief would add nothing"
                 % (repo, pr["number"], number, why))
            return
        self.actions += 1
        self.sent_back.add((repo, int(pr["number"])))
        _say("sent %s#%d back for #%d (%s)" % (repo, pr["number"], number, why))

    def _open_round(self, repo: str, pr_number: int, issue: Dict[str, Any],
                    notes: str) -> Any:
        """Open a fix round on a pull request's ticket, with the lane the
        send-back picks: a ticket with no lane label (a silent-lane requeue
        drops it, and the run's pull request opens after; loom#1095,
        2026-10-21) failed every fix brief on "exactly one lane label", so
        it moves like a remote-lane ticket and takes the first free lane; any other
        keeps its own lane. Returns what brain.fix returns: False when the
        brief would add nothing and nothing was written."""
        lane = None
        if not _lane(issue) or _lane(issue) in REMOTE_LANES:
            lane = self._lane_move(repo, issue, allow_remote=False)
            if lane is None:
                lane = LADDER[0][0][0]
        if lane is not None:
            return self.fix(self.gh, repo, pr_number, (repo, int(issue["number"])),
                            notes, lane=lane, authors=sorted(self.trusted))
        return self.fix(self.gh, repo, pr_number, (repo, int(issue["number"])),
                        notes, authors=sorted(self.trusted))

    def _climb_or_stop(self, repo: str, pr: Dict[str, Any], issue: Dict[str, Any],
                       comments: List[Dict[str, Any]], why: str) -> bool:
        """Climb a stuck pull request's ticket one rung. True when it climbed,
        so the send-back goes on to the new lane; False when it waits for a
        lane of its next rung, is a runaway, or is past the ladder (its pull
        request closed and the ticket given up), so nothing is sent."""
        number = int(issue["number"])
        claimed = person_claim(issue)
        if claimed:
            _say("%s#%d is claimed by %s; not climbed for %s" % (repo, number, claimed, why))
            return False
        footer = self._footer(repo, pr)
        if self._climb(repo, issue, comments, why, footer=footer) is not None:
            return True
        if RUNAWAY in _labels(issue):
            return False
        if self._rungs_left(repo, issue, comments, footer):
            # Not past the ladder: no lane of an untried rung is up.
            # It waits, with no comment, and climbs on a later pass.
            # An answered thread is judged by the review bot instead:
            # it re-reviews the head with the reply in view.
            asked = self._ask_reviewer(repo, pr)
            note = ("; the review bot was asked to judge the answer on #%d"
                    % int(pr["number"])) if asked else ""
            self._waiting(repo, number, "no lane is up for its next rung")
            _say("%s#%d waits: no lane is up for its next rung%s"
                 % (repo, number, note))
            return False
        tried, _ = self._tried(issue, comments, footer=footer)
        self._close_past_ladder_pr(repo, pr)
        self._give_up(repo, issue, why, [CLIMB[n - 1][1] for n in sorted(tried)
                                         if 1 <= n <= len(CLIMB)])
        self._hand_off_failed(repo, issue)
        return False

    def _review_stuck(self, repo: str, pr: Dict[str, Any], last: str,
                      threads: Sequence[Dict[str, Any]]) -> bool:
        sha = str((pr.get("head") or {}).get("sha") or "")
        check = self.check_for(repo)
        output = next((r.get("output") or {} for r in self._runs.get(sha, [])
                       if r.get("name") == check and r.get("conclusion") == "failure"), {})
        return review_findings_remain(last, threads, check, "\n".join(
            str(output.get(field) or "") for field in ("title", "summary", "text")))

    def hold_review_split(self, repo: str, issue: Dict[str, Any],
                          comments: Sequence[Dict[str, Any]]) -> bool:
        """Record distinct rungs that left findings open since the last restart."""
        if (person_claim(issue) or RUNAWAY in _labels(issue)
                or not attempts_since_brief(comments) or newest_ending_class(comments) != "work"):
            return False
        rung = current_rung(issue) or rung_of(comments)
        previous = set()
        for comment in reversed(comments):
            body = str(comment.get("body") or "")
            if history.rung_marker(0) in body.splitlines():
                break
            match = REVIEW_FAILED_RUNG_RE.fullmatch(body.partition("\n")[0])
            if match:
                previous.add(int(match[1]))
        number = int(issue["number"])
        if previous - {rung}:
            if not any(c.get("body") == REVIEW_SPLIT_NOTE for c in comments):
                notify.post(self.gh, repo, number, REVIEW_SPLIT_NOTE, notify.HELD)
            names = _labels(issue) + ["needs-brain"]
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = [{"name": label} for label in names]
            self.actions += 1
            return True
        if rung not in previous:
            self._status_note(repo, number, "%s\nReview findings survived a fix round on rung %d."
                              % (REVIEW_FAILED_RUNG % rung, rung))
        return False

    def _past_no_change(self, repo: str, issue: Dict[str, Any],
                        comments: Sequence[Dict[str, Any]]) -> bool:
        """After NO_CHANGE_LIMIT fix rounds in a row that ended with no commit
        on one failing check, hand the ticket to a person with one comment
        naming the check (2026-10-19: 19 rounds, 19 emails, no fix). The
        needs:human label stops every later round and comment."""
        stalled = sorted(n for n, k in no_change_rounds(comments).items()
                         if k >= NO_CHANGE_LIMIT)
        if not stalled:
            return False
        number = int(issue["number"])
        names = ", ".join("`%s`" % n for n in stalled)
        posted = self.human(self.gh, repo, number,
                            "Kind: decision\n%d fix rounds in a row made no change for the failing %s "
                            "%s, so another round would do the same. Decide whether the check is stale "
                            "or what the lane should change." % (NO_CHANGE_LIMIT, "check" if len(stalled) == 1
                                                                  else "checks", names))
        if posted is False:
            return True
        self.actions += 1
        _say("%s#%d has gone to a person: no change for %s" % (repo, number, names))
        return True

    def _ask_reviewer(self, repo: str, pr: Dict[str, Any]) -> bool:
        """Ask the review bot to judge a lane's answer on a pull request whose
        ticket has no lane up for its next rung. It re-reviews the head with
        the reply in view: it clears the head if the answer holds, and keeps
        the finding if it does not. The ask happens once per head commit, so
        a ticket that waits does not ask again and again. True when it asked.
        """
        number = int(pr["number"])
        sha = str((pr.get("head") or {}).get("sha") or "")
        if not sha:
            return False
        marker = IMPROVE_MARKER % sha
        if any(marker in str(c.get("body") or "") for c in self._comments(repo, number)):
            return False  # this head was asked already
        if not answered_threads(self._threads(repo, number), self.trusted):
            return False  # nothing was answered: the finding stands on its own
        notify.post(self.gh, repo, number, "%s\n\n%s" % (review_again(), marker),
                    notify.REVIEW_REQUEST)
        self.actions += 1
        return True

    # -- the three kinds of stuck ----------------------------------------
    def _footer(self, repo: str, pr: Optional[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
        """The runner footer's (lane, model) of a trusted author's pull request
        whose head is in `repo`, else None: anyone can open a pull request
        that names a ticket, and its footer must never steer the ladder."""
        if (pr is None or not self._trusted(pr)
                or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo):
            return None
        return footer_run(pr.get("body"))

    def _is_lane_pr(self, pr: Dict[str, Any]) -> bool:
        """A trusted, non-draft pull request on a loom/ branch."""
        if pr.get("draft") or not self._trusted(pr):
            return False
        return str((pr.get("head") or {}).get("ref") or "").startswith("loom/")

    def _merged_pull(self, repo: str, ticket_number: int) -> Optional[int]:
        """The newest pull request number that merged this ticket, or None."""
        if repo not in self._merged_prs:
            merged: Dict[int, int] = {}
            for pr in self.gh.paginate("/repos/%s/pulls?state=closed" % repo):
                if not isinstance(pr, dict):
                    continue
                if pr.get("merged_at") is None and not pr.get("merged"):
                    continue
                # This historical lookup needs merged PRs; the normal
                # association path skips them without logging conflicts.
                try:
                    assoc = brain._ticket_association(repo, pr)
                except ValueError:
                    continue
                if assoc and assoc[0] == repo:
                    t_num = assoc[1]
                    if t_num not in merged or int(pr["number"]) > merged[t_num]:
                        merged[t_num] = int(pr["number"])
            self._merged_prs[repo] = merged
        return self._merged_prs[repo].get(ticket_number)

    def _close_pr(self, repo: str, pr: Dict[str, Any], superseded_by: int) -> None:
        """Close an open lane pull request and comment with the PR that superseded it."""
        number = int(pr["number"])
        comment = "Superseded by #%d." % superseded_by
        self.close(self.gh, repo, number, comment)
        self.actions += 1
        _say("closed %s#%d (superseded by #%d)" % (repo, number, superseded_by))

    def _close_all_but(self, repo: str, prs: Sequence[Dict[str, Any]], keep: int,
                       closed: set) -> None:
        """Close every pull request in prs except keep, naming keep in the comment."""
        for pr in prs:
            num = int(pr["number"])
            if num == keep:
                continue
            if self.actions >= MAX_ACTIONS:
                return
            self._close_pr(repo, pr, keep)
            closed.add(num)

    def _close_ticket_group(self, repo: str, item: Dict[str, Any],
                            ticket_map: Dict[int, Dict[str, Any]],
                            prs: Sequence[Dict[str, Any]], closed: set) -> None:
        """Close the superseded lane pull requests of one ticket (item names it)."""
        ticket_number = int(item["number"])
        # Another operator's claim can exclude the ticket from the trusted map.
        observed = ticket_map.get(ticket_number) or self._dependency(repo, ticket_number)
        if observed and observed.get("state") == "open" and person_claim(observed):
            return
        ticket = observed if observed and self._trusted_ticket(observed) else None
        if ticket and _state(ticket) in ("merged", "shipped", "verified"):
            merged = self._merged_pull(repo, ticket_number)
            if merged is not None:
                if "loom:regression" in _labels(ticket):
                    old = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, merged)).data
                    if not isinstance(old, dict) or not old.get("merged_at"):
                        return
                    events = self.gh.paginate("/repos/%s/issues/%d/events"
                                              % (repo, ticket_number))
                    if tickets.merged_before_regression_requeue(
                            ticket, old.get("merged_at"), events):
                        return
                self._close_all_but(repo, prs, merged, closed)
                return
            if ticket.get("state") == "open":
                return
        ended = self._ended_note(repo, ticket, ticket_map) if ticket else None
        if ended is not None:
            for pr in prs:
                if self.actions >= MAX_ACTIONS:
                    return
                if "past the last rung of the model ladder" in ended:
                    if not self._close_past_ladder_pr(repo, pr, ended):
                        continue
                else:
                    self._close_ended_pr(repo, pr, ended)
                closed.add(int(pr["number"]))
        elif len(prs) > 1:
            newest = max(prs, key=lambda p: (_ts(p.get("created_at")), int(p["number"])))
            self._close_all_but(repo, prs, int(newest["number"]), closed)

    def _superseding_ticket(self, ticket: Dict[str, Any],
                            ticket_map: Dict[int, Dict[str, Any]],
                            comments: Callable[[], List[Dict[str, Any]]]) -> Optional[int]:
        """The newest open ticket that supersedes this one, or None: an open
        loom:ticket whose body says "Rewritten from issue N." (what
        bus.brain brief --refs writes), or, for a ticket labelled
        loom:rewritten, the ticket a trusted "Rewritten as ticket #M," comment
        names. `comments` reads the ticket's trusted comments, called only
        for such a label."""
        number = int(ticket["number"])
        found = [n for n, t in ticket_map.items()
                 if n != number and tickets.rewritten_source(t.get("body")) == number]
        if "loom:rewritten" in _labels(ticket):
            found += [int(m.group(1)) for c in comments()
                      for m in brain.REWRITTEN_AS_RE.finditer(str(c.get("body") or ""))
                      if int(m.group(1)) != number]
        return max(found) if found else None

    def _ended_note(self, repo: str, ticket: Dict[str, Any],
                    ticket_map: Dict[int, Dict[str, Any]]) -> Optional[str]:
        """Why nothing will ever build a ticket's lane pull request, as the
        close comment, or None while something may (loom#2027): the ticket
        was closed for any reason (loom#1923), it was rewritten as a newer
        ticket, or it is loom:failed past the last rung of the model ladder.
        A ticket in a fix round, or failed with a rung left to climb, keeps
        its pull request."""
        number = int(ticket["number"])
        if ticket.get("state") != "open":
            return ("Closed by the station as superseded: its ticket #%d was closed (%s), "
                    "so no lane builds this pull request."
                    % (number, ticket.get("state_reason") or "closed"))
        read: List[List[Dict[str, Any]]] = []

        def comments() -> List[Dict[str, Any]]:
            # One read a ticket, shared by both checks below.
            if not read:
                read.append(self._comments(repo, number))
            return read[0]

        newer = self._superseding_ticket(ticket, ticket_map, comments)
        if newer is not None:
            return ("Closed by the station as superseded: its ticket #%d was rewritten as "
                    "ticket #%d, which a lane builds on its own branch." % (number, newer))
        if _state(ticket) != "failed" or not self._gave_up_since_claim(comments()):
            return None
        where = ("in the hand-off pool (%s), where the second operator's session takes it"
                 % HANDOFF_LABEL) if HANDOFF_LABEL in _labels(ticket) else "for the brain"
        return ("Closed by the station: its ticket #%d is past the last rung of the model "
                "ladder and is left loom:failed %s; the work is re-briefed as a new "
                "loom:ticket." % (number, where))

    def _close_ended_pr(self, repo: str, pr: Dict[str, Any], comment: str) -> None:
        """Close an open lane pull request whose ticket ended, with the one
        comment _ended_note wrote."""
        number = int(pr["number"])
        self.close(self.gh, repo, number, comment)
        self.actions += 1
        _say("closed %s#%d: %s" % (repo, number, comment))

    def _close_superseded_prs(self, repo: str, open_prs: Sequence[Dict[str, Any]],
                              tickets: Dict[int, Dict[str, Any]]) -> set:
        """Close lane pull requests superseded by a newer one or a ticket merge."""
        lane_prs: Dict[int, List[Dict[str, Any]]] = {}
        for pr in open_prs:
            if not self._is_lane_pr(pr):
                continue
            assoc = self._association(repo, pr)
            if assoc and assoc[0] == repo:
                lane_prs.setdefault(assoc[1], []).append(pr)
        closed: set = set()
        for ticket_number, prs in lane_prs.items():
            if self.actions >= MAX_ACTIONS:
                break
            self._guarded(self._close_ticket_group, repo, {"number": ticket_number},
                          tickets, prs, closed)
        return closed

    def _lane_pr_ticket(self, repo: str, pr: Dict[str, Any],
                        tickets: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The loom:pr ticket of a trusted, non-draft lane pull request."""
        if not self._is_lane_pr(pr):
            return None
        association = self._association(repo, pr)
        issue = tickets.get(association[1]) if association else None
        return issue if issue is not None and _state(issue) == "pr" else None

    def _association(self, repo: str, pr: Dict[str, Any]) -> Optional[Tuple[str, int]]:
        if pr.get("merged_at") is not None or pr.get("merged"):
            return None
        try:
            return brain._ticket_association(repo, pr)
        except brain.OtherRepoTicket:
            # By design, not a refusal: an infra image-pin pull request ships
            # another repo's ticket. It has no ticket here; a line for it
            # every pass would bury the real refusals.
            return None
        except ValueError as err:
            _say("no ticket for %s#%s: %s" % (repo, pr.get("number"), err))
            return None

    def pull_request(self, repo: str, pr: Dict[str, Any],
                     tickets: Dict[int, Dict[str, Any]]) -> None:
        issue = self._lane_pr_ticket(repo, pr, tickets) or self._reclaim_approved(repo, pr, tickets)
        if issue is None:
            return
        number = int(pr["number"])
        if self._ticket_hold_stands(repo, number, issue):
            return
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        # AI-REVIEW 2026-11-11 [gpt-6-luna/subscription] 2956-Q-pull:
        # Separate advisory linking and reversible waits from review judgment.
        self._link_stack_advisory(repo, number, full, issue)
        if self._wait_for_overlap(repo, number, full, issue, tickets):
            return
        sha = str((full.get("head") or {}).get("sha") or "")
        if not sha or full.get("mergeable") is None:
            return
        self._reclass(repo, number, sha, full)
        sensitive = class_of(full) == "sensitive"
        if sensitive:
            # A change to the code that merges, closes or deploys never lands
            # on the factory's say-so alone: it is marked for the brain, and
            # only its merge waits. A conflict, a failing check or a high
            # finding still goes back to its lane like any pull request
            # (2026-10-14: sensitive conflicts waited on hand-sent fix briefs).
            self._mark_sensitive(repo, number, full)
        review = self._review_state(repo, number, sha, _ts(full.get("updated_at")))
        if review == "wait":
            return
        comments = self._comments(repo, int(issue["number"]))
        ended = no_change_at(comments)
        if (ended and not self._reviewed_since(repo, sha, ended)
                and self.now - ended <= REVIEW_GRACE):
            return  # the review the lane asked for has not answered yet
        self._judge(repo, number, full, issue, comments, review, sensitive)

    def _reclaim_approved(self, repo: str, pr: Dict[str, Any],
                          tickets: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Take back a loom:failed ticket whose lane pull request is now
        approved on its head with nothing left to fix, and return it at
        loom:pr so the judge lands it through every merge rule (loom#3534).
        The station keeps such a pull request open past the model ladder for
        the hand-off (_past_ladder_keep) and keeps it current, but the judge
        reads only loom:pr tickets: on 2026-12-01 one sat approved, green and
        resolved for days, its base merged in hourly, until a person merged
        it. Only when the review check concluded success on the head with no
        partial result and every other check run is green
        (ready_wait.approved_at), it has no conflict, failing check or open
        thread (pr_faults), and no claim, brain hold or person's session
        holds the ticket (as _hygiene_conflict); else None."""
        if not self._is_lane_pr(pr):
            return None
        association = self._association(repo, pr)
        issue = tickets.get(association[1]) if association else None
        if (issue is None or _state(issue) != "failed"
                or self._conflict_hygiene_held(_labels(issue)) or self._human_holder(repo, issue)):
            return None
        number = int(pr["number"])
        sha = str((pr.get("head") or {}).get("sha") or "")
        if not sha or not self._approved_clean(repo, number, sha):
            return None
        comments = self._trusted_comments(repo, int(issue["number"]))
        if self._taken_back_at(comments, number, sha):
            # Taken back for this head before, and the judge left it failed
            # again: another take-back only repeats the round (2026-12-01).
            return None
        held = self._landing_hold(repo, number, pr, issue, comments)
        if held:
            self._ask_failed_held(repo, number, sha, issue, comments, held)
            return None
        labels = [x for x in brain._moved_labels(_labels(issue), "pr", None)
                  if x != HANDOFF_LABEL]
        self._relabel(repo, issue, labels)
        self._status_note(repo, int(issue["number"]),
                          "Back from loom:failed: pull request #%d is approved on its head %s "
                          "with every check green and nothing left to fix, so the factory "
                          "lands it through the merge rules." % (number, sha[:12]))
        self.actions += 1
        _say("took back failed %s#%s: pull request #%d is approved and green on its head"
             % (repo, issue["number"], number))
        return issue

    @staticmethod
    def _taken_back_at(comments: Sequence[Dict[str, Any]], number: int, sha: str) -> bool:
        """The station already took this ticket back for head `sha` of pull
        request `number` (the status note _reclaim_approved writes)."""
        note = "Back from loom:failed: pull request #%d is approved on its head %s" % (
            number, sha[:12])
        return any(note in str(c.get("body") or "") for c in comments)

    def _landing_hold(self, repo: str, number: int, pr: Dict[str, Any],
                      issue: Dict[str, Any], comments: Sequence[Dict[str, Any]]) -> List[str]:
        """Why the landing step would not merge this pull request on its own,
        as the ask's reasons: a sensitive change, a risk tier outside
        LOOM_AUTO_MERGE_TIERS (deploy-config, security, cross-repo by
        default), or operator steps before merge (_land_or_ask_test's
        holds). [] when it would land, or when the operator answered Merge. A
        file list that cannot be read counts as a hold: nothing is taken back
        on a guess."""
        try:
            entries = operator_hold.pull_files(self.gh, repo, number)
        except RateLimited:
            raise
        except GitHubError as err:
            _say("%s#%d is approved but its files could not be read for the landing check (%s)"
                 % (repo, number, err))
            return ["its changed files could not be read"]
        sensitive = class_of(pr) == "sensitive"
        why = list(operator_hold.reasons(self.gh, repo, pr, str(issue.get("body") or ""), entries))
        if sensitive:
            why.append(SENSITIVE_WHY)
        revert = (merge_tier.is_revert_ticket(pr, issue)
                  and not merge_tier.revert_refusal(self.gh, repo, pr, issue, entries))
        if not revert:
            tier, tier_why = merge_tier.classify(repo, entries, str(issue.get("body") or ""),
                                                 sensitive)
            if tier not in merge_tier.auto_tiers():
                why.append(merge_tier.operator_why(tier, tier_why))
        if why and self._operator_verdict(repo, number, pr, issue, comments) is False:
            return []
        return why

    def _ask_failed_held(self, repo: str, number: int, sha: str, issue: Dict[str, Any],
                         comments: Sequence[Dict[str, Any]], why: Sequence[str]) -> None:
        """Ask a person, once per head commit, about an approved pull request
        whose ticket is left failed and that the landing step never merges on
        its own. Only asks: the ticket stays loom:failed in the hand-off pool,
        so no fix round or take-back repeats."""
        marker = RECLAIM_HELD_MARKER % (number, sha)
        if any(marker in str(c.get("body") or "") for c in comments):
            return
        ticket = int(issue["number"])
        outcome = operator_hold.hold(self.gh, repo, ticket, number, list(why), self.human)
        if outcome not in ("asked", "already"):
            _say("%s#%d is approved and held, but the ask failed: %s" % (repo, number, outcome))
            return
        self._status_note(repo, ticket, "%s\nPull request #%d is approved on its head %s and "
                          "its ticket is left loom:failed; the factory does not merge it "
                          "(%s), so it was not taken back." % (marker, number, sha[:12],
                                                               "; ".join(why)))
        self.actions += 1
        _say("held failed %s#%s for a person: pull request #%d is approved but %s"
             % (repo, ticket, number, "; ".join(why)))

    def _approved_clean(self, repo: str, number: int, sha: str) -> bool:
        """Head `sha` of pull request `number` is approved and green
        (ready_wait.approved_at), still its head, mergeable, and pr_faults
        finds nothing on it."""
        runs = self._runs.get(sha)
        if runs is None:
            runs = self._runs[sha] = self._check_runs(repo, sha)
        if not ready_wait.approved_at(runs, self.review_check):
            return False
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        return (str((full.get("head") or {}).get("sha") or "") == sha
                and full.get("mergeable") is True
                and not pr_faults(brain._pr_graphql(self.gh, repo, number), full, runs))

    def _ticket_hold_stands(self, repo: str, number: int, issue: Dict[str, Any]) -> bool:
        """Leave a pull request's branch alone while its ticket has a merge hold."""
        if not hold_boxes.hold_box_reason(str(issue.get("body") or "")):
            return False
        if self._lock(repo) == number:
            self._unlock(repo, number)
        return True

    def _link_stack_advisory(self, repo: str, number: int, full: Dict[str, Any],
                             issue: Dict[str, Any]) -> None:
        """Link if possible; optional API and reporting failures do not gate review."""
        # AI-REVIEW 2026-11-11 [claude-code/in-process/review] 2956-C4:
        # Advisory linking failure cannot stop independent PR judgment.
        try:
            self._link_stack_for(repo, full)
        except RateLimited:
            raise
        except GitHubError as err:
            self._note_stack_failure(repo, number, issue, err)

    def _note_stack_failure(self, repo: str, number: int, issue: Dict[str, Any],
                            err: GitHubError) -> None:
        """Record one advisory stack failure, falling back to the local log."""
        note = "Could not link stack for pull request #%d; judgment continues" % number
        # AI-REVIEW 2026-11-11 [codex/in-process/review] 2956-C4-report:
        # Optional reporting must not turn an advisory error into a gate.
        try:
            if not any(note in str(c.get("body") or "")
                       for c in self._comments(repo, int(issue["number"]))):
                self._status_note(repo, int(issue["number"]), note)
                _say("%s: %s" % (note, err))
        except RateLimited:
            raise
        except GitHubError as report_error:
            _say("%s; stack error: %s; status unavailable: %s" % (note, err, report_error))

    def _wait_for_overlap(self, repo: str, number: int, full: Dict[str, Any],
                          issue: Dict[str, Any], tickets: Dict[int, Dict[str, Any]]) -> bool:
        """Start or release the overlap wait before ordinary PR judgment."""
        overlap = None
        if not brain.BUILDS_ON_RE.search(str(full.get("body") or "")):
            overlap = overlapping_peer(self.gh, repo, full,
                                       self._overlap_candidates(repo, full, tickets))
        if overlap is not None:
            self._hold_overlap(repo, number, issue, overlap)
            return True
        self._release_overlap(repo, issue)
        return False

    def _hold_overlap(self, repo: str, number: int, issue: Dict[str, Any], overlap: int) -> None:
        """Name an older eligible peer once and retain the overlap gate."""
        reason = "overlaps pull request #%d" % overlap
        if (repo, overlap) in self._overlap_unknown:
            reason += " (health clock unavailable; no expiry inferred)"
        key = "%s#%d" % (repo, int(issue["number"]))
        if self.known_waits.get(key) != reason:
            self._status_note(repo, int(issue["number"]), "wait:gate: " + reason)
        labels = [label for label in _labels(issue) if not label.startswith("wait:")]
        if "wait:gate" not in _labels(issue):
            self._relabel(repo, issue, labels + ["wait:gate"])
        self._wait_said(repo, issue["number"], reason,
                        "held %s#%d: overlaps pull request #%d"
                        % (repo, number, overlap))

    def _release_overlap(self, repo: str, issue: Dict[str, Any]) -> None:
        """Remove only an overlap gate after its peer stops blocking."""
        key = "%s#%d" % (repo, int(issue["number"]))
        if ("wait:gate" in _labels(issue)
                and self.known_waits.get(key, "").startswith("overlaps pull request #")):
            self._relabel(repo, issue, [label for label in _labels(issue) if label != "wait:gate"])
            self._status_note(repo, int(issue["number"]), "overlap hold released: its older peer no longer blocks")

    def _overlap_candidates(self, repo: str, pr: Dict[str, Any],
                            tickets: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Only trusted local pipeline peers may delay a newer lane pull."""
        # AI-REVIEW 2026-11-11 [claude-code/in-process/review] 2956-C1:
        # Stranger or abandoned builds cannot indefinitely hold lane work.
        candidates = [peer for peer in self._open_pull_requests(repo)
                      if self._lane_pr_ticket(repo, peer, tickets) is not None
                      and ((peer.get("head") or {}).get("repo") or {}).get("full_name") == repo]
        return [peer for peer in _older_overlap_candidates(pr, candidates)
                if not self._overlap_expired(repo, peer)]

    def _overlap_expired(self, repo: str, peer: Dict[str, Any]) -> bool:
        """Unhealthy peers stop blocking after the existing stuck-work window."""
        key = (repo, int(peer["number"]), str((peer.get("head") or {}).get("sha") or ""))
        if key not in self._overlap_health:
            self._overlap_health[key] = self._read_overlap_expired(repo, peer)
        return self._overlap_health[key]

    def _read_overlap_expired(self, repo: str, peer: Dict[str, Any]) -> bool:
        """Read the current head's health once in this factory pass."""
        number = int(peer["number"])
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        sha = str((full.get("head") or {}).get("sha") or "")
        runs = self._check_runs(repo, sha) if sha else []
        failed = [run for run in runs if run.get("conclusion") in brain.FAILED_CONCLUSIONS]
        if not failed and full.get("mergeable") is not False:
            return False
        # AI-REVIEW 2026-11-11 [gpt-6-luna/subscription] 2956-Q-clocks:
        # Keep health classification separate from clock fallback and validation.
        clocks = self._overlap_clocks(repo, number, sha, failed, full.get("mergeable") is False)
        return bool(clocks) and self.now - min(clocks) >= STUCK_AGE

    def _overlap_clocks(self, repo: str, number: int, sha: str,
                        failed: List[Dict[str, Any]], conflict: bool) -> Optional[List[float]]:
        """Read valid health clocks, preserving an explicit unknown-clock hold."""
        clocks = [_ts(run.get("completed_at")) for run in failed]
        valid = [clock for clock in clocks if 0 < clock <= self.now]
        if conflict or len(valid) != len(failed):
            commit = self.gh.rest("GET", "/repos/%s/commits/%s" % (repo, sha)).data or {}
            clock = _ts(((commit.get("commit") or {}).get("committer") or {}).get("date"))
            if 0 < clock <= self.now:
                valid.append(clock)
            else:
                self._overlap_unknown.add((repo, number))
                return None
        return valid

    def _link_stack_for(self, repo: str, pr: Dict[str, Any]) -> None:
        """Link a newly opened pull request to the pull request it builds on."""
        upper = int(pr.get("number") or 0)
        # AI-REVIEW 2026-11-11 [codex/in-process/review] 2956-R2 (PR #2956):
        # Pull request numbers are local to a repository.
        key = (repo, upper)
        if key in self._stack_checked:
            return
        body_match = brain.BUILDS_ON_RE.search(str(pr.get("body") or ""))
        declared = int(body_match.group(1)) if body_match else None
        ref = str((pr.get("base") or {}).get("ref") or "")
        # AI-REVIEW 2026-11-11 [claude-code/in-process/review] 2956-C2:
        # A fork's trunk-named head is not a local stack base.
        # AI-REVIEW 2026-11-11 [gpt-6-luna/subscription] 2956-Q-link:
        # Name the trusted-parent predicate instead of nesting it in the scan.
        base = next((int(item["number"]) for item in self._open_pull_requests(repo)
                     if self._stack_base_matches(repo, item, upper, declared, ref)), None)
        if base is None:
            self._stack_checked.add(key)
            return
        link_stack(self.gh, repo, base, upper)
        self._stack_checked.add(key)

    def _stack_base_matches(self, repo: str, item: Dict[str, Any], upper: int,
                            declared: Optional[int], ref: str) -> bool:
        """Require a distinct trusted local parent matching the declaration or base."""
        return (self._is_lane_pr(item)
                and ((item.get("head") or {}).get("repo") or {}).get("full_name") == repo
                and int(item.get("number") or 0) != upper
                and (int(item["number"]) == declared if declared is not None
                     else str((item.get("head") or {}).get("ref") or "") == ref))

    def _judge(self, repo: str, number: int, full: Dict[str, Any], issue: Dict[str, Any],
               comments: List[Dict[str, Any]], review: str, sensitive: bool = False) -> None:
        """Land, defer minor findings and land, rerun a flaky job, or send back.
        A sensitive pull request is judged the same way but never landed."""
        sha = str((full.get("head") or {}).get("sha") or "")
        self._resolve_bot_fixed(repo, number)
        details = brain._pr_graphql(self.gh, repo, number)
        runs = self._runs.get(sha, [])
        faults = pr_faults(details, full, runs)
        vacuity = self._vacuous_findings(repo, number, full, issue)
        if vacuity:
            repeated = self._repeated_vacuous_findings(
                repo, full, issue, comments, vacuity)
            if repeated:
                self._hold_repeated_vacuous_findings(repo, issue, repeated)
                return
            finding = "; ".join(vacuity)
            self._send_back(repo, full, issue, comments,
                            "vacuous-test gate: " + finding, finding=finding)
            return
        # Medium and low findings never send a pull request back on their own
        # (2026-10-14: 64% of 361 fix rounds were review threads, most of them
        # medium; "high-complexity" alone was 220 of ~1000 findings). They go
        # to the follow-up issue at once, for every class; high and critical
        # findings and failing checks still send it back.
        if (faults == ["open review threads"] and review == "reviewed"
                and self._defer_minor(repo, number, int(issue["number"]), sha, comments,
                                      True)):
            details = brain._pr_graphql(self.gh, repo, number)
            faults = pr_faults(details, full, runs)
        # An infra timeout is re-run whatever else fails on the head: the
        # review check failing beside it kept _run_again from ever re-running
        # it, and the fix round then read it as a stuck failure (loom#1962).
        if "failing checks" in faults and self._rerun_infra_flakes(repo, number, sha):
            return
        if faults == ["failing checks"] and (
                self._split_pr(repo, number, full, issue, comments, sha)
                or self._repair_body_leak(repo, number, full, issue, comments, sha)
                or self._repair_ticket_epic(repo, number, issue, comments, sha)
                or self._repair_plan_body(repo, number, full, issue, comments, sha)
                or self._update_base_fixed(repo, number, full, sha)
                or self._run_again(repo, number, sha)
                or self._review_again(repo, number, full, sha)
                or self._hold_degraded(repo, number, sha)):
            return
        if faults:
            self._send_back(repo, full, issue, comments,
                            ", ".join(faults), open_thread_ids(details), "failing checks" in faults,
                            conflict_only=faults == ["a conflict"])
        elif review == "reviewed":
            self._land_or_ask_test(repo, number, full, issue, comments, sensitive)

    def _split_summary(self, repo: str, issue: Dict[str, Any], sha: str) -> Optional[str]:
        """The review check's summary when it is the only failing check and
        failed on a note asking for a split (bus/split.py), else None."""
        if needs_human(_labels(issue)):
            return None
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if len(failed) != 1 or failed[0].get("name") != self.check_for(repo):
            return None
        output = failed[0].get("output") or {}
        title, summary = str(output.get("title") or ""), str(output.get("summary") or "")
        return summary if split.asks_split(title, summary) else None

    def _file_parts(self, repo: str, number: int, issue: Dict[str, Any],
                    summary: str) -> Optional[List[int]]:
        """File the parts of a split as queued tickets and return their
        numbers, or None, with nothing filed, when the note leaves nothing to
        split on or the text of a part is refused by the written-text check."""
        ticket = int(issue["number"])
        body = str(issue.get("body") or "")
        criteria = acceptance_criteria(body)
        parts = split.plan(summary, criteria)
        if parts is None:
            _say("%s#%d: the review asks for a split but names nothing to split on"
                 % (repo, number))
            return None
        headers = split.header_lines(body)
        named = split.epic_of(body, ticket)
        placed = self._epic_with_room(repo, named, len(parts))
        epic = placed or named
        drafts = []
        for index, part in enumerate(parts, start=1):
            name = "%s (part %d of %d)" % (str(issue.get("title") or "").strip(),
                                           index, len(parts))
            drafts.append((name[:100], split.ticket_body(
                ticket, number, headers, part, index, len(parts), epic, criteria)))
        try:
            for name, text in drafts:
                brain._check_written_text(name + "\n" + text)
        except ValueError as err:
            # Ticket text the written-text check refuses must not stop the pass,
            # nor leave half the parts filed; the usual fix round handles it.
            _say("%s#%d: split ticket text refused (%s)" % (repo, number, err))
            return None
        numbers = []
        for name, text in drafts:
            made = self.gh.rest("POST", "/repos/%s/issues" % repo, {
                "title": name, "body": text, "labels": ["loom:ticket", "loom:queued"]}).data or {}
            if placed:
                self._link_filed(repo, placed, made, text)
            numbers.append(int(made["number"]))
        return numbers

    def _epic_with_room(self, repo: str, named: int, room: int) -> Optional[int]:
        """The epic a ticket filed beside issue `named` belongs under: that
        epic while it is open with room for `room` more tickets, else the
        goal's next epic (loom#951, loom#1294). None when no goal can be
        found: the filing still goes ahead, under the issue it names."""
        try:
            return brain.placement_epic(self.gh, repo, named, room)
        except RateLimited:
            raise
        except (GitHubError, ValueError) as err:
            _say("%s: no epic with room beside #%d, filing under it: %s" % (repo, named, err))
            return None

    def _link_filed(self, repo: str, epic: int, made: Dict[str, Any], text: str) -> None:
        """Link a ticket the factory just filed as the epic's sub-issue, best
        effort: its Part of line already names the epic."""
        try:
            brain.file_under_epic(self.gh, repo, epic, dict(made, body=text))
        except RateLimited:
            raise
        except GitHubError as err:
            _say("%s#%s: not linked to epic #%d: %s" % (repo, made.get("number"), epic, err))

    def _split_pr(self, repo: str, number: int, full: Dict[str, Any],
                  issue: Dict[str, Any], comments: List[Dict[str, Any]], sha: str) -> bool:
        """When the review check is the only failing check and failed on a note
        asking for the pull request to be split, file the parts as tickets and
        close the pull request with a pointer, instead of another fix round
        that cannot split it (loom#1218). Any other failing check or finding
        goes back as before. False leaves the pull request to the usual
        paths, as does a note that leaves nothing to split on."""
        summary = self._split_summary(repo, issue, sha)
        if summary is None:
            return False
        ticket = int(issue["number"])
        marker = split.SPLIT_MARKER % number
        done = next((str(c.get("body") or "") for c in comments
                     if marker in str(c.get("body") or "")), None)
        if done is None:
            filed = self._file_parts(repo, number, issue, summary)
            if filed is None:
                return False
            done = ("%s\nPull request #%d failed the review check only on a note asking for it "
                    "to be split, and no fix round can split it, so it is closed and this "
                    "ticket is split into %s." % (
                        marker, number, ", ".join("#%d" % n for n in filed)))
            notify.post(self.gh, repo, ticket, done, notify.NOTE)
        names = ", ".join(re.findall(r"#\d+", done.partition("split into")[2])) or "new tickets"
        self.close(self.gh, repo, number,
                   "Closed by the station: the review asked for this change to be split and "
                   "no fix round can do it. The work continues as %s." % names)
        self._relabel(repo, issue, brain._moved_labels(_labels(issue), "closed-unmerged", None))
        closing.close(self.gh, repo, ticket, done, "not_planned", said=True)
        self.actions += 1
        _say("split %s#%d into %s and closed it" % (repo, number, names))
        return True

    def _repair_body_leak(self, repo: str, number: int, full: Dict[str, Any],
                          issue: Dict[str, Any], comments: List[Dict[str, Any]],
                          sha: str) -> bool:
        """Rewrite the flagged lines of the pull request's text when every
        failing check is a leak scan that failed on that text alone; once per
        head commit. A repeat failure is held for the brain, not sent to a lane."""
        marker = BODY_LEAK_MARKER % sha
        if any(marker in str(c.get("body") or "") for c in comments):
            return self._hold_repeated_body_leak(repo, number, issue, comments, sha)
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if not failed or not all(LEAK_CHECK_RE.search(str(r.get("name") or ""))
                                 and (r.get("app") or {}).get("slug") == "github-actions"
                                 for r in failed):
            return False
        hits: Dict[int, str] = {}
        for run in failed:
            try:
                log = brain._job_log(self.gh, repo, int(run["id"]))
            except RateLimited:
                raise
            except (GitHubError, KeyError, TypeError, ValueError):
                return False
            found = body_leak_hits(log or [])
            if found is None:
                return False
            hits.update(found)
        fixed = repair_leak_text(str(full.get("title") or ""), str(full.get("body") or ""),
                                 hits, repo)
        if fixed is None:
            return False
        title, body, changed = fixed
        self.gh.rest("PATCH", "/repos/%s/pulls/%d" % (repo, number),
                     {"title": title, "body": body})
        notify.post(self.gh, repo, int(issue["number"]),
                    "%s\nThe leak scan on #%d failed on its title and body only, "
                    "which the runner writes from this ticket, so the factory "
                    "edited the text instead of sending it back:\n%s"
                    % (marker, number, "\n".join("- " + c for c in changed)),
                    notify.REPAIR)
        self.actions += 1
        _say("rewrote %d flagged line(s) of %s#%d's text after the leak scan failed on its text"
             % (len(changed), repo, number))
        return True

    def _hold_repeated_body_leak(self, repo: str, number: int,
                                 issue: Dict[str, Any],
                                 comments: List[Dict[str, Any]], sha: str) -> bool:
        """Hold a text repair that still fails, once, with its scan location."""
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if not failed or not all(LEAK_CHECK_RE.search(str(r.get("name") or ""))
                                 and (r.get("app") or {}).get("slug") == "github-actions"
                                 for r in failed):
            return False
        locations: List[str] = []
        for run in failed:
            try:
                log = brain._job_log(self.gh, repo, int(run["id"]))
            except RateLimited:
                raise
            except (GitHubError, KeyError, TypeError, ValueError):
                return False
            hits = body_leak_hits(log or [])
            if hits is None:
                return False
            locations.extend("line %d (%s)" % (line, rule)
                             for line, rule in sorted(hits.items()))
        hold_marker = BODY_LEAK_HOLD_MARKER % sha
        if any(hold_marker in str(c.get("body") or "") for c in comments):
            return True
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, int(issue["number"])),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
        notify.post(self.gh, repo, int(issue["number"]),
                    "%s\nThe leak scan still failed on the rebuilt pull request text at %s. "
                    "The ticket needs a brain review; no fix round was sent."
                    % (hold_marker, ", ".join(locations)), notify.HELD)
        self.actions += 1
        _say("held %s#%d for the brain: the leak scan still failed on its text at %s"
             % (repo, number, ", ".join(locations)))
        return True

    def _repair_ticket_epic(self, repo: str, number: int, issue: Dict[str, Any],
                            comments: List[Dict[str, Any]], sha: str) -> bool:
        """Put the ticket under an epic when the plan check fails only on its
        `which epic` row for this pull request's own ticket. The missing epic
        is on the ticket, which a lane cannot edit, so a fix round would loop
        with nothing to change. Once per head commit; after that the pull
        request waits for the plan check to read the ticket again, still with
        no lane round. True whenever the failure is that row alone, so the
        usual paths never see it."""
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if len(failed) != 1 or failed[0].get("name") != self.plan_check:
            return False
        ticket = int(issue["number"])
        if chief_orphans(str((failed[0].get("output") or {}).get("summary") or "")) != [ticket]:
            return False
        marker = EPIC_REPAIR_MARKER % sha
        if any(marker in str(c.get("body") or "") for c in comments):
            _say("%s#%d waits: its ticket #%d was put under an epic and %s has not read it again"
                 % (repo, number, ticket, self.plan_check))
            return True
        try:
            epic = int(self.place(self.gh, repo, issue))
        except RateLimited:
            raise
        except (GitHubError, ValueError) as err:
            _say("%s#%d: ticket #%d could not be put under an epic (%s); held, no lane round"
                 % (repo, number, ticket, err))
            return True
        # A routine successful repair, like the plan-body repair below: an
        # event on the ticket's status, not a fresh comment (loom#3855).
        # The marker stays readable there, so the once-per-head guard holds.
        self._status_note(repo, ticket,
                          "%s\n%s failed on pull request #%d only because this ticket belonged to no "
                          "epic, which a lane cannot fix, so the factory put it under epic #%d instead "
                          "of sending the pull request back." % (marker, self.plan_check, number, epic))
        self.actions += 1
        _say("put %s#%d under epic #%d after %s held #%d" % (repo, ticket, epic, self.plan_check, number))
        return True

    def _repair_plan_body(self, repo: str, number: int, full: Dict[str, Any],
                          issue: Dict[str, Any], comments: List[Dict[str, Any]],
                          sha: str) -> bool:
        """When the plan check is the only failing check and the body fails
        it (bus/hunt_plan.problems), rebuild the failing parts from the
        ticket with bus/pr_repair.py and edit the body, which makes the review
        bot read it again, instead of a fix round that runs an agent on code
        that cannot change the body (loom#1837). Once per head commit, kept
        on the ticket's status comment, which sends no email. When the ticket
        itself lacks the parts, the ticket is held for the brain with one
        note, edited in place, naming them; no lane round is sent. False
        leaves the pull request to the usual paths: another failing check, a
        body that passes (the check failed on something else), a body with no
        runner footer to rebuild from, or a repair the text checks refuse."""
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if len(failed) != 1 or failed[0].get("name") != self.plan_check:
            return False
        ticket = int(issue["number"])
        marker = PLAN_REPAIR_MARKER % sha
        repaired_at = max((_ts(c.get("created_at")) for c in comments
                           if marker in str(c.get("body") or "")), default=0.0)
        if repaired_at:
            if (_ts(failed[0].get("completed_at")) < repaired_at
                    and self.now - repaired_at <= REVIEW_GRACE):
                _say("%s#%d waits: its body was rebuilt from ticket #%d and %s has not read "
                     "it again" % (repo, number, ticket, self.plan_check))
                return True
            return False  # read again and still failing: the usual paths
        found = self._plan_found(repo, number, full, issue)
        if found is None:
            return False
        if found["changed"]:
            self._apply_plan_body(repo, number, issue, found, marker)
            self._lift_plan_hold(repo, number, issue, comments)
            self.actions += 1
            _say("rebuilt %s#%d's body from ticket #%d after a body-only %s failure"
                 % (repo, number, ticket, self.plan_check))
            return True
        self._hold_plan(repo, number, issue, comments,
                        pr_repair.ticket_gaps(list(found["after"])))  # type: ignore[arg-type]
        return True

    def _plan_found(self, repo: str, number: int, full: Dict[str, Any],
                    issue: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """bus/pr_repair.plan_repair's answer for a pull request body that
        fails the plan check and carries the runner's footer; None when the
        body passes, has no footer, or the text checks refuse the repair."""
        body = str(full.get("body") or "")
        if not hunt_plan.problems(body):
            return None
        fields = pr_repair.footer_fields(body)
        if fields is None:
            return None
        name, lane, model = fields
        found = pr_repair.plan_repair(tickets.render_brief(repo, issue, lane),
                                      str(full.get("title") or ""), body, lane, model, name,
                                      repo=repo, public=not self._is_private(repo))
        if found["reason"]:
            _say("%s#%d: plan body repair refused (%s)" % (repo, number, found["reason"]))
            return None
        return found

    def _apply_plan_body(self, repo: str, number: int, issue: Dict[str, Any],
                         found: Dict[str, Any], marker: str, also: str = "") -> None:
        """Edit the rebuilt body onto the pull request, and say so (with
        `also`, a further line) in one event on the ticket's status comment."""
        self.gh.rest("PATCH", "/repos/%s/pulls/%d" % (repo, number), {"body": found["body"]})
        self._status_note(repo, int(issue["number"]), "%s\n%s failed on pull request #%d only "
                          "on its body (%s), which the runner writes from this ticket, so the "
                          "factory rebuilt it from the ticket instead of sending a lane "
                          "round.%s" % (marker, self.plan_check, number,
                                        "; ".join(found["before"]),
                                        "\n" + also if also else ""))

    @staticmethod
    def _plan_note(comments: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The ticket's plan-hold note (bus/pr_repair.PLAN_NOTE_MARKER), a
        real comment the runner or the factory wrote, or None."""
        return next((c for c in comments if c.get("id") and not c.get(status.EXPANDED)
                     and str(c.get("body") or "").startswith(pr_repair.PLAN_NOTE_MARKER)), None)

    def _hold_plan(self, repo: str, number: int, issue: Dict[str, Any],
                   comments: Sequence[Dict[str, Any]], gaps: List[str]) -> None:
        """Hold the ticket for the brain: needs-brain, and the one note naming
        what the ticket lacks, posted once and edited only when it changes.
        The note records whether this hold added needs-brain, so lifting it
        never takes off a label set for another reason."""
        ticket = int(issue["number"])
        note = self._plan_note(comments)
        set_label = bool(note is not None and pr_repair.hold_set_label(str(note.get("body") or "")))
        wrote = False
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, ticket),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            set_label = wrote = True
        text = pr_repair.hold_note(number, self.plan_check, gaps, set_label)
        if note is None:
            notify.post(self.gh, repo, ticket, text, notify.HELD)
            wrote = True
        elif str(note.get("body") or "").strip() != text.strip():
            self.gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, int(note["id"])),
                         {"body": text})
            wrote = True
        if wrote:
            self.actions += 1
            _say("held %s#%d for the brain: its body fails %s and ticket #%d lacks %s"
                 % (repo, number, self.plan_check, ticket, "; ".join(gaps)))

    def _lift_plan_hold(self, repo: str, number: int, issue: Dict[str, Any],
                        comments: Sequence[Dict[str, Any]]) -> None:
        """After a repair: say in the plan-hold note that the hold is lifted,
        and take needs-brain off only when that note records the hold added
        it (pr_repair.PLAN_SET_LABEL); a label set for another reason stays."""
        note = self._plan_note(comments)
        if note is None or str(note.get("body") or "").strip() == pr_repair.lifted_note(number):
            return
        if (pr_repair.hold_set_label(str(note.get("body") or ""))
                and "needs-brain" in _labels(issue)):
            self.gh.rest("DELETE", "/repos/%s/issues/%d/labels/needs-brain" % (repo, int(issue["number"])),
                         ok=(404,))
            issue["labels"] = [x for x in issue.get("labels") or []
                               if (x.get("name") if isinstance(x, dict) else x) != "needs-brain"]
        self.gh.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, int(note["id"])),
                     {"body": pr_repair.lifted_note(number)})

    def _land_or_ask_test(self, repo: str, number: int, full: Dict[str, Any],
                          issue: Dict[str, Any], comments: List[Dict[str, Any]],
                          sensitive: bool = False) -> None:
        """Land a clean, reviewed pull request, or send it back when it
        changes code without a test. A clean sensitive one waits for the
        brain, kept current with its base."""
        missing = missing_criteria(str(issue.get("body") or ""), str(full.get("body") or ""))
        ticked = criteria_gate.lane_ticks(str(issue.get("body") or ""), str(full.get("body") or ""))
        unproven = already_done.unproven(str(full.get("body") or ""),
                                         already_done.base_reader(self.gh, repo, full))
        if ticked:
            # Only the station's verifier or the operator ticks a live or
            # operator criterion (bus/criteria_gate.py): a lane's tick on one
            # read as evidence it had been checked (2026-10-22 audit).
            self._send_back(repo, full, issue, comments,
                            "a live or operator criterion is ticked; only the verifier "
                            "ticks it: " + "; ".join(ticked), ticked=ticked)
        elif missing:
            self._send_back(repo, full, issue, comments,
                            "unticked acceptance criteria; build these or mark each "
                            "not built with a reason: " + "; ".join(missing),
                            unticked=missing)
        elif unproven:
            self._send_back(repo, full, issue, comments,
                            "a box says its work is already done and cites no code on the "
                            "base: " + "; ".join(unproven), unproven=unproven)
        elif self._needs_test(repo, number, issue):
            self._send_back(repo, full, issue, comments,
                            "code changed without a test", no_test=True)
        elif sensitive:
            # The brain merges it, and a strict base refuses a pull request
            # behind it, so keep it current while it waits (2026-10-27: green
            # sensitive pull requests sat 4 to 66 commits behind).
            self._keep_current(repo, number, full)
            self._ask_sensitive(repo, number, full, issue, comments)
        elif (self._operator_holds(repo, number, full, issue, comments)
              or self._risk_holds(repo, number, full, issue, comments)):
            self._keep_current(repo, number, full)
        else:
            self._file_criterion_follow_up(repo, number, issue, full)
            self._land(repo, number, full, issue, comments)

    def _ask_sensitive(self, repo: str, number: int, full: Dict[str, Any],
                       issue: Dict[str, Any], comments: Sequence[Dict[str, Any]]) -> None:
        """Ask a person, once per head commit, to merge a clean sensitive pull
        request approved on its head for ready_wait.WAIT_AGE (loom#3534). The
        factory never merges one (docs/MUSE.md, Merge by change class), and
        its needs-brain mark sits on the pull request, not the ticket, so
        _escalate_brain_stall never asked anyone: on 2026-11-28 one sat
        approved and current for three hours until a session happened to run
        the merge gate. The ask is the operator hold's (operator_hold.hold:
        needs:human on the ticket, merge it yourself or close it). It only
        asks: no answer to it makes this factory merge the pull request."""
        sha = str((full.get("head") or {}).get("sha") or "")
        if not sha:
            return
        runs = self._runs.get(sha)
        if runs is None:
            runs = self._runs[sha] = self._check_runs(repo, sha)
        since = ready_wait.approved_at(runs, self.review_check)
        if not since or self.now - since < ready_wait.WAIT_AGE:
            return
        ticket = int(issue["number"])
        marker = SENSITIVE_ASK_MARKER % (number, sha)
        if any(marker in str(c.get("body") or "") for c in comments):
            return
        outcome = operator_hold.hold(self.gh, repo, ticket, number, [SENSITIVE_WHY], self.human)
        if outcome not in ("asked", "already"):
            _say("%s#%d is sensitive and approved, but the ask failed: %s" % (repo, number, outcome))
            return
        self._status_note(repo, ticket, "%s\nPull request #%d is a sensitive change approved on "
                          "its head %s for %.0f hours; a person was asked to merge it."
                          % (marker, number, sha[:12], (self.now - since) / 3600))
        self.actions += 1
        _say("asked a person to merge sensitive %s#%d, approved %.0f hours ago"
             % (repo, number, (self.now - since) / 3600))

    def _keep_current(self, repo: str, number: int, full: Dict[str, Any]) -> None:
        """Bring a ready pull request held for the operator or the brain up
        to date with its base when it is behind, so it does not drift into a conflict
        while it waits (loom#1963). The same update-branch call as _land,
        pinned to the head it judged, at most one a repo a pass; it never
        merges. A refused update (422) is left for the next pass: a held
        pull request is not sent back to a lane."""
        if repo in self.kept_current:
            return
        # Each held pull request waits KEEP_CURRENT_COOLDOWN after its update
        # (its checks rerun meanwhile) and lets the next one in landing order
        # have the slot, so one that keeps falling behind cannot starve the rest.
        if self.now - _KEPT_AT.get((repo, number), float("-inf")) < KEEP_CURRENT_COOLDOWN:
            return
        if not self._behind(repo, full):
            return
        sha = str((full.get("head") or {}).get("sha") or "")
        if self._hold_stands(repo, number, sha, _author(full)):
            return
        done = self.gh.rest("PUT", "/repos/%s/pulls/%d/update-branch" % (repo, number),
                            {"expected_head_sha": sha}, ok=(422,))
        self.kept_current.add(repo)
        _KEPT_AT[(repo, number)] = self.now
        if done.status == 422:
            _say("%s#%d is held and could not be brought up to date with its base"
                 % (repo, number))
            return
        self.actions += 1
        _say("brought held %s#%d up to date with its base; it still waits for the operator"
             % (repo, number))

    # -- branch hygiene (loom#2135) ---------------------------------------
    def _hygiene(self, repo: str, prs: List[Dict[str, Any]],
                 tickets: Dict[int, Dict[str, Any]]) -> None:
        """Branch hygiene: every open lane pull request in the repo, oldest
        first. The judge above reaches only a pull request whose ticket sits
        at loom:pr with its review settled, and its keep-current step leaves
        a refused update where it lies, so a pull request outside that path
        (one waiting on its checks, one held for the operator) drifted
        behind or into a conflict nobody was assigned (loom#2135: an
        operator-held pull request was found 37 behind and conflicting only
        when the operator came to merge it). This pass keeps each one
        current, or hands its conflict to its lane, over its whole life.
        It never merges anything, and a class:sensitive pull request is
        maintained exactly like a lane one up to that step."""
        for pr in sorted(prs, key=lambda p: _ts(p.get("created_at"))):
            if self.actions >= MAX_ACTIONS:
                return
            self._guarded(self._hygiene_one, repo, pr, tickets)

    def _hygiene_one(self, repo: str, pr: Dict[str, Any],
                     tickets: Dict[int, Dict[str, Any]]) -> None:
        if not self._is_lane_pr(pr):
            return
        number = int(pr["number"])
        if (repo, number) in self.sent_back:
            return  # the judge sent it back this pass; that round is open
        association = self._association(repo, pr)
        if association is None:
            return  # no ticket in this repo: not a lane pull request to maintain
        issue = self._hygiene_issue(repo, association, tickets)
        if issue is None or self._ticket_hold_stands(repo, number, issue):
            return
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        sha = str((full.get("head") or {}).get("sha") or "")
        if not sha or full.get("state") != "open" or full.get("mergeable") is None:
            return  # GitHub has not judged this head yet; a later pass reads it
        if full.get("mergeable") is False:
            self._hygiene_conflict(repo, number, issue, sha)
        elif self._behind(repo, full):
            self._hygiene_update(repo, number, issue, full)

    def _hygiene_issue(self, repo: str, association: Tuple[str, int],
                       tickets: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The open loom ticket a lane pull request belongs to, from this
        pass's tickets when it is among them and fetched when it is not;
        None when there is nothing to maintain (no such ticket, a closed
        one, or not a loom ticket at all)."""
        issue = tickets.get(association[1]) or self._ticket(repo, association[1])
        if (issue is None or issue.get("state") != "open"
                or "loom:ticket" not in _labels(issue)):
            return None
        return issue

    def _hygiene_conflict(self, repo: str, number: int, issue: Dict[str, Any],
                          sha: str) -> None:
        """Recover unclaimed hand-offs after six hours and retry a stalled
        conflict round once per head after 24 hours. Explicit claims,
        brain holds and running tickets always keep their work."""
        labels = _labels(issue)
        if self._conflict_hygiene_held(labels) or self._human_holder(repo, issue):
            return
        handoff = HANDOFF_LABEL in labels
        if handoff and not self._handoff_is_aged(repo, issue):
            return
        comments = self._comments(repo, int(issue["number"]))
        retry_marker, retried, has_round, stale = self._conflict_round_state(
            comments, repo, number, sha)
        if retried:
            self._conflict_incident(repo, number, issue, sha)
            return
        if (has_round and not stale
                or not handoff and not stale and _state(issue) != "pr"):
            return
        self._dispatch_conflict_recovery(repo, number, issue, labels, handoff,
                                         stale, retry_marker)

    @staticmethod
    def _conflict_hygiene_held(labels: Sequence[str]) -> bool:
        """Whether a claim, brain hold or live lane owns this ticket."""
        return (any(label.startswith("claim:") for label in labels)
                or "needs-brain" in labels or "loom:running" in labels)

    def _handoff_is_aged(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Only recover a hand-off whose trusted label age exceeds six hours."""
        events = self.gh.paginate("/repos/%s/issues/%d/events" % (repo, issue["number"]))
        added = max((_ts(event.get("created_at")) for event in events
                     if isinstance(event, dict) and event.get("event") == "labeled"
                     and (event.get("label") or {}).get("name") == HANDOFF_LABEL), default=0)
        return bool(added) and self.now - added > 6 * 3600

    def _conflict_round_state(self, comments: Sequence[Dict[str, Any]], repo: str,
                              number: int, sha: str) -> Tuple[str, bool, bool, bool]:
        """Return retry marker, already-retried, open-round, and stale state."""
        marker = "<!-- loom:conflict-retry pr=%d sha=%s -->" % (number, sha)
        retried = any(marker in str(comment.get("body") or "") for comment in comments)
        rounds = [comment for comment in comments
                  if self._conflict_round_open([comment], repo, number, sha)]
        stale = bool(rounds) and all(_ts(comment.get("created_at")) > 0
                                     and self.now - _ts(comment.get("created_at")) > 24 * 3600
                                     for comment in rounds)
        return marker, retried, bool(rounds), stale

    def _dispatch_conflict_recovery(self, repo: str, number: int, issue: Dict[str, Any],
                                    labels: Sequence[str], handoff: bool, stale: bool,
                                    retry_marker: str) -> None:
        """Stage the ticket, dispatch one fix round, and restore refused moves."""
        original_body = self._prepare_conflict_ticket(repo, issue, labels, handoff, stale)
        if original_body is None:
            return
        notes = HYGIENE_CONFLICT_NOTES
        if stale:
            notes += "\n\n" + retry_marker + "\nRetry the unchanged conflict once on a free lane."
        try:
            sent = self._open_round(repo, number, issue, notes)
        except Exception:
            self._restore_conflict_ticket(repo, issue, labels, original_body,
                                          handoff or stale)
            raise
        if sent is False:
            self._restore_conflict_ticket(repo, issue, labels, original_body,
                                          handoff or stale)
            return
        self._record_conflict_recovery(repo, number, issue, handoff, stale, retry_marker)

    def _prepare_conflict_ticket(self, repo: str, issue: Dict[str, Any],
                                 current_labels: Sequence[str], handoff: bool,
                                 stale: bool) -> Optional[str]:
        """Move an aged ticket to a free lane and clear its prior model pin."""
        if labels.BUILD_WAIT_LABELS.intersection(current_labels):
            return None
        original_body = str(issue.get("body") or "")
        if not handoff and not stale:
            return original_body
        lane = self._lane_move(repo, issue, old=_lane(issue) if stale else "",
                               allow_remote=False)
        if lane is None:
            return None
        kept = [label for label in current_labels
                if label != HANDOFF_LABEL and not label.startswith("lane:")
                and label not in ("loom:queued", "loom:briefed", "loom:failed", "loom:pr")]
        body = without_model(original_body)
        if body != original_body:
            self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, issue["number"]),
                         {"body": body})
            issue["body"] = body
        self._relabel(repo, issue, kept + ["loom:pr", "lane:" + lane])
        return original_body

    def _restore_conflict_ticket(self, repo: str, issue: Dict[str, Any],
                                 labels: Sequence[str], original_body: str,
                                 moved: bool) -> None:
        """Undo a staged lane move if the fix brief refuses or raises."""
        if not moved:
            return
        if str(issue.get("body") or "") != original_body:
            self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, issue["number"]),
                         {"body": original_body})
            issue["body"] = original_body
        self._relabel(repo, issue, labels)

    def _record_conflict_recovery(self, repo: str, number: int,
                                  issue: Dict[str, Any], handoff: bool, stale: bool,
                                  retry_marker: str) -> None:
        """Record the successful retry or hand-off recovery once."""
        if stale:
            self._status_note(repo, int(issue["number"]),
                              retry_marker + " Conflict round exceeded 24 hours without a new head; re-sent once.")
        if handoff:
            self._status_note(repo, int(issue["number"]),
                              "Conflict recovery: hand-off exceeded 6 hours; returning the branch to a lane.")
        self.actions += 1
        self.sent_back.add((repo, number))
        _say("hygiene: opened a conflict fix round for %s#%d (ticket #%d)"
             % (repo, number, int(issue["number"])))

    def _conflict_incident(self, repo: str, number: int, issue: Dict[str, Any], sha: str) -> None:
        """One incident per unchanged PR head after its single retry."""
        marker = "<!-- loom:conflict-incident pr=%d sha=%s -->" % (number, sha)
        if any(marker in str(comment.get("body") or "")
               for comment in self._comments(repo, int(issue["number"]))):
            return
        existing = self.gh.paginate("/repos/%s/issues?labels=loom:factory&state=open" % repo)
        if any(marker in str(found.get("body") or "") for found in existing):
            return
        body = (marker + "\n\n## Why\nThe conflict round and its one retry left pull request #%d "
                "at the same head.\n\n## Acceptance criteria\n"
                "- [ ] Diagnose why the conflict retry produced no new head and restore progress.\n"
                "\nPart of #%d\n" % (number, split.epic_of(str(issue.get("body") or ""),
                                                       int(issue["number"]))))
        self.gh.rest("POST", "/repos/%s/issues" % repo,
                     {"title": "Conflict recovery stalled for PR #%d" % number,
                      "body": body, "labels": ["loom:factory", "loom:triage"]})
        self._status_note(repo, int(issue["number"]), marker + " Filed a conflict recovery incident.")
        self.actions += 1

    def _conflict_round_open(self, comments: Sequence[Dict[str, Any]], repo: str,
                             number: int, sha: str) -> bool:
        """Whether a trusted loom:fix comment on the ticket already sends
        this pull request back for its conflict on its current head: the
        header names the pull request, the body carries the conflict line,
        and the comment's loom:fix-key holds the head it was opened for, so
        the round reads as open until the lane pushes a new head or the
        conflict clears. A comment with no key (written before heads were
        keyed) counts as open for any head."""
        header = "Pull request: %s#%d" % (repo, number)
        for comment in comments:
            body = str(comment.get("body") or "")
            if not body.startswith(FIX_MARKER) or header not in body:
                continue
            if "- The branch conflicts with the default branch" not in body:
                continue
            found = brain.FIX_KEY_RE.search(body)
            if found is None or found.group(1).split(":", 1)[0] == sha.lower():
                return True
        return False

    def _hygiene_update(self, repo: str, number: int, issue: Dict[str, Any],
                        full: Dict[str, Any]) -> None:
        """Bring a behind, conflict-free pull request up to date with its
        base, early and in small steps, with the same update-branch call
        the landing path uses, pinned to the head read this pass. Never
        while another pull request in the repo holds the landing lock (its
        checks are the ones that must finish) or in a pass where the repo
        already landed one, never on a ticket a lane or the ladder is
        actively working, never on a head with a failed check (the judge's
        re-runs and fix rounds are the cheaper answer there, and an update
        would discard them), and at most HYGIENE_UPDATES_PER_REPO a repo a
        pass. The keep-current cooldown is shared, so a pull request the
        held path just brought up to date is not updated again here. Nor is
        one an update would not unblock (_update_unneeded): its head still
        waits for its review, the review bot approved it, or it may land
        behind."""
        if _state(issue) not in ("pr", "answered", "briefed", "failed"):
            return
        sha = str((full.get("head") or {}).get("sha") or "")
        held = self._lock(repo)
        if held == number:
            return  # the landing path is landing this one; it keeps it current
        if held is not None:
            self._hygiene_skip(repo, "lock",
                                "hygiene: %s pull requests wait: #%d holds the "
                                "landing lock" % (repo, held))
            return
        if repo in self.landed:
            self._hygiene_skip(repo, "landed",
                                "hygiene: %s landed a pull request this pass; "
                                "its updates wait for the next one" % repo)
            return
        runs = self._runs.get(sha)
        if runs is None:
            runs = self._runs[sha] = self._check_runs(repo, sha)
        if any(r.get("conclusion") in brain.FAILED_CONCLUSIONS for r in runs):
            return  # a red head is the judge's work: a re-run or a fix round
        if self.hygiene_updates.get(repo, 0) >= HYGIENE_UPDATES_PER_REPO:
            self._hygiene_skip(repo, "bound",
                                "hygiene: %s already had its %d hygiene updates "
                                "this pass; the rest wait"
                                % (repo, HYGIENE_UPDATES_PER_REPO))
            return
        if self.now - _KEPT_AT.get((repo, number), float("-inf")) < KEEP_CURRENT_COOLDOWN:
            return  # brought up to date less than the cooldown ago
        unneeded = self._update_unneeded(repo, number, full, sha, runs)
        if unneeded:
            _say("hygiene: %s#%d is behind and not updated: %s" % (repo, number, unneeded))
            return
        if self._hold_stands(repo, number, sha, _author(full)):
            return
        done = self.gh.rest("PUT", "/repos/%s/pulls/%d/update-branch" % (repo, number),
                            {"expected_head_sha": sha}, ok=(422,))
        if done.status == 422:
            _say("hygiene: %s#%d could not be brought up to date with its base; "
                 "it reads as a conflict on a later pass" % (repo, number))
            return
        _KEPT_AT[(repo, number)] = self.now
        self.hygiene_updates[repo] = self.hygiene_updates.get(repo, 0) + 1
        self.actions += 1
        _say("hygiene: brought %s#%d up to date with its base" % (repo, number))

    def _update_unneeded(self, repo: str, number: int, full: Dict[str, Any], sha: str,
                         runs: Sequence[Dict[str, Any]]) -> str:
        """Why a behind, conflict-free pull request is better left behind,
        or "" when an update unblocks it. An update is a new head: the
        review bot's approval of the old one is dismissed and its review
        runs again, so a busy base that moves every half hour kept one
        pull request chasing it for a day and never let it land with an
        approved head. Hygiene leaves it when its head still waits for its
        review (the last update's review has not finished), when the review
        bot approved this head (the landing path brings it up to date only
        if it must, under the landing lock), and when it may land as it
        stands (_may_land_behind: no rule requires up-to-date branches and
        the base changes it lacks do not touch its lines)."""
        check = self.check_for(repo)
        if not any(r.get("name") == check and r.get("status") == "completed" for r in runs):
            return "its head still waits for %s" % check
        if self._bot_approved(repo, number, sha):
            return "the review bot approved its head"
        if self._may_land_behind(repo, full, number):
            return "it may land as it stands"
        return ""

    def _bot_approved(self, repo: str, number: int, sha: str) -> bool:
        """Whether the review bot's newest verdict on head commit `sha` is an
        approval."""
        bot = {self.review_bot.lower(), self.review_bot.lower() + "[bot]"}
        verdicts = [r for r in self.gh.paginate("/repos/%s/pulls/%d/reviews" % (repo, number))
                    if str(r.get("commit_id") or "") == sha
                    and (r.get("user") or {}).get("type") == "Bot"
                    and str((r.get("user") or {}).get("login") or "").lower() in bot
                    and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")]
        if not verdicts:
            return False
        newest = max(verdicts, key=lambda r: _ts(r.get("submitted_at")))
        return newest.get("state") == "APPROVED"

    def _hygiene_skip(self, repo: str, reason: str, line: str) -> None:
        """Say a hygiene skip once a repo a pass, however many pull
        requests it covers."""
        if (repo, reason) in self._hygiene_noted:
            return
        self._hygiene_noted.add((repo, reason))
        _say(line)

    def _operator_holds(self, repo: str, number: int, full: Dict[str, Any],
                        issue: Dict[str, Any], comments: Sequence[Dict[str, Any]] = ()) -> bool:
        """Whether the pull request waits for the operator instead of landing
        (bus/operator_hold.py): it or its ticket declares operator steps
        before merge, it changes placement, or it deletes or mostly replaces
        a doc its ticket does not name. The ticket goes
        to needs:human with one exact ask, once; the pull request never lands
        on the factory's say-so, whatever later passes find. The operator's
        own answer to that ask (bus/answer.py) decides instead: Merge lifts
        this hold only, so every other gate still runs; Hold keeps it held
        and asks nothing more."""
        why = operator_hold.reasons(self.gh, repo, full, str(issue.get("body") or ""),
                                    operator_hold.pull_files(self.gh, repo, number))
        if not why:
            return False
        settled = self._operator_verdict(repo, number, full, issue, comments)
        if settled is not None:
            return settled
        outcome = operator_hold.hold(self.gh, repo, int(issue["number"]), number, why,
                                     self.human)
        if outcome == "asked":
            self.actions += 1
            _say("held %s#%d for the operator: %s" % (repo, number, "; ".join(why)))
        elif outcome != "already":
            _say("held %s#%d for the operator, but %s" % (repo, number, outcome))
        return True

    def _risk_holds(self, repo: str, number: int, full: Dict[str, Any],
                    issue: Dict[str, Any], comments: Sequence[Dict[str, Any]] = ()) -> bool:
        """Whether the pull request's risk tier (bus/merge_tier.py) is one
        Loom may not merge on its own: its ticket goes to needs:human with one
        ask, once, and the operator merges it. A revert ticket's own pull
        request never waits here when merge_tier.revert_refusal proves it. bus.brain merge refuses the same tiers, and
        adds the review and hourly-cap rules for the tiers it may merge."""
        try:
            entries = operator_hold.pull_files(self.gh, repo, number)
        except RateLimited:
            raise
        except GitHubError as err:
            # No file list, no tier: it waits for the next pass, unmerged.
            _say("%s#%d waits: its changed files could not be read for the risk tier (%s)"
                 % (repo, number, err))
            return True
        if merge_tier.is_revert_ticket(full, issue):
            refused = merge_tier.revert_refusal(self.gh, repo, full, issue, entries)
            if not refused:
                return False
            _say("%s#%d is not exempt as a revert: %s" % (repo, number, refused))
        tier, why = merge_tier.classify(repo, entries, str(issue.get("body") or ""),
                                        change_class.class_of(full) == "sensitive")
        if tier in merge_tier.auto_tiers():
            return False
        settled = self._operator_verdict(repo, number, full, issue, comments)
        if settled is not None:
            return settled
        reason = merge_tier.operator_why(tier, why)
        outcome = operator_hold.hold(self.gh, repo, int(issue["number"]), number, [reason],
                                     self.human)
        if outcome == "asked":
            self.actions += 1
            _say("held %s#%d for the operator: %s" % (repo, number, reason))
        elif outcome != "already":
            _say("held %s#%d for the operator, but %s" % (repo, number, outcome))
        return True

    def _operator_verdict(self, repo: str, number: int, full: Dict[str, Any],
                          issue: Dict[str, Any],
                          comments: Sequence[Dict[str, Any]]) -> Optional[bool]:
        """The operator's answer to the hold ask on this pull request
        (answer.pr_verdict), as the hold's outcome: False (Merge: the hold is
        lifted and the other gates decide), True (Hold: held, no new ask), or
        None (no answer: the hold asks as before). Each verdict is written to
        the shadow ledger as the operator's."""
        verdict = answer.pr_verdict(list(comments), number, self.trusted, self.operators,
                                    head=str((full.get("head") or {}).get("sha") or ""))
        if verdict is None:
            return None
        sha = str((full.get("head") or {}).get("sha") or "")
        answer.record_verdict(repo, number, verdict, sha, (repo, int(issue["number"])),
                              source="bus.factory")
        if answer.is_merge(verdict):
            _say("%s#%d: the operator %s answered merge; its operator hold is lifted and its "
                 "other gates decide" % (repo, number, verdict.login))
            return False
        _say("%s#%d stays held: the operator %s answered %s" %
             (repo, number, verdict.login, verdict.choice.lower()))
        return True

    def _settle_answers(self, repo: str) -> None:
        """Read each answer the dashboard posted (an open issue labelled
        loom:answer-pending, bus/answer.py) and take the label off: the
        answer is now the operator's newest comment, which the brief, the
        stale-brief check and the merge gates read. A Hold on a lane pull
        request held for the operator puts needs:human back, so it keeps
        waiting on a person. An issue whose label no operator answer backs
        loses the label too."""
        items = self.gh.paginate("/repos/%s/issues?labels=%s&state=open&per_page=100"
                                 % (repo, quote(answer.ANSWERED_LABEL, safe="")))
        for issue in [i for i in items if isinstance(i, dict)][:ANSWERS_PER_PASS]:
            if self.actions >= MAX_ACTIONS:
                return
            number = int(issue.get("number") or 0)
            comments = self._comments(repo, number)
            found = answer.newest(comments, self.trusted, self.operators)
            defaults = answer.default_notes(comments, self.trusted, self.operators)
            if found is None and defaults:
                _say("%s#%d: read an automated reversible default; no operator approval" % (repo, number))
            elif found is None:
                _say("%s#%d is labelled %s, but no operator answer backs it; label removed"
                     % (repo, number, answer.ANSWERED_LABEL))
            elif found.choice.lower() == answer.SEND_BACK.lower():
                try:
                    self._operator_send_back(repo, issue, comments)
                except RateLimited:
                    raise
                except ValueError as err:
                    # A refusal is not transient: retried every pass it would
                    # wait forever with only a log line, so it is rejected
                    # on the ticket once and the answer settles.
                    self._reject_operator_review(repo, issue, comments,
                                                 "the fix round was refused (%s)" % err)
                except (GitHubError, OSError) as err:
                    _say("%s#%d: send back could not be applied; answer remains pending (%s)" %
                         (repo, number, type(err).__name__))
                    continue
            elif answer.is_hold(found) and answer.held_pr(_last_ask(comments)) is not None:
                if not needs_human(_labels(issue)) and not self._person_hold_settled(repo, issue):
                    self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                                 {"labels": [NEEDS_HUMAN]})
                _say("%s#%d: the operator %s answered hold; it keeps waiting on a person"
                     % (repo, number, found.login))
            else:
                _say("%s#%d: read the operator %s's answer (%s)"
                     % (repo, number, found.login, found.choice))
            self.gh.rest("DELETE", "/repos/%s/issues/%d/labels/%s"
                         % (repo, number, quote(answer.ANSWERED_LABEL, safe="")), ok=(404,))
            self.actions += 1

    def _operator_send_back(self, repo: str, issue: Dict[str, Any],
                            comments: List[Dict[str, Any]]) -> None:
        """An explicit operator decision opens the existing fix-round path."""
        number = answer.newest_held_pr(comments, self.trusted)
        if number is None:
            return self._reject_operator_review(repo, issue, comments, "the held ask changed")
        verdict = answer.pr_verdict(comments, number, self.trusted, self.operators)
        if verdict is None or verdict.choice.lower() != answer.SEND_BACK.lower():
            return self._reject_operator_review(repo, issue, comments, "the operator decision is no longer current")
        pr = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        if pr.get("state") != "open" or pr.get("merged_at"):
            return self._reject_operator_review(repo, issue, comments, "the pull request is no longer open")
        target = answer.review_target(verdict)
        if target is None or target != (number, str((pr.get("head") or {}).get("sha") or "")):
            return self._reject_operator_review(repo, issue, comments, "the reviewed head changed or was not recorded")
        notes = "Operator requested another fix round."
        if verdict.note:
            notes += "\n\n" + verdict.note
        opened = self._open_round(repo, number, issue, notes)
        if opened is not False:
            self.sent_back.add((repo, number))
        else:
            _say("%s#%d: operator fix round already exists; pending answer settled" % (repo, number))

    def _reject_operator_review(self, repo: str, issue: Dict[str, Any],
                                comments: List[Dict[str, Any]], reason: str) -> None:
        """Keep the decision's evidence and one visible rejection, without poisoning the batch."""
        given = answer.newest(comments, self.trusted, self.operators)
        marker = "<!-- loom:review-rejected answer=%d -->" % (given.id if given else 0)
        if not any(str(c.get("body") or "").startswith(marker) for c in comments):
            notify.post(self.gh, repo, int(issue['number']), marker + "\nSend back was not applied: " +
                        reason + ". Review the current pull request and answer again.", notify.RECORD)
        if not needs_human(_labels(issue)) and not self._person_hold_settled(repo, issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, int(issue['number'])),
                         {"labels": [NEEDS_HUMAN]})

    def _person_hold_settled(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Keep an unreadable settlement from aborting a factory pass."""
        try:
            return brief_check.person_hold_settled(self.gh, repo, issue, sorted(self.trusted))
        except RateLimited:
            # A rate limit is not "unsettled": stop the pass and retry next beat
            # instead of labelling a hold that may already be settled.
            raise
        except (GitHubError, OSError):
            _say("could not read the settled person hold for %s#%s; treating it as unsettled"
                 % (repo, issue.get("number", "?")))
            return False

    def _file_criterion_follow_up(self, repo: str, number: int,
                                  issue: Dict[str, Any], full: Dict[str, Any]) -> None:
        """File a ticket for criteria explicitly marked not built in a lane PR."""
        criteria = not_built_criteria(str(issue.get("body") or ""),
                                      str(full.get("body") or ""))
        if not criteria:
            return
        title = "Complete criteria left from PR #%d" % number
        if any(isinstance(found, dict) and found.get("title") == title
               for found in self.gh.paginate("/repos/%s/issues?labels=loom:ticket" % repo)):
            return
        number = int(issue["number"])
        named = split.epic_of(str(issue.get("body") or ""), number)
        placed = self._epic_with_room(repo, named, 1)
        epic = placed or named
        body = ("Difficulty: medium\n\n## Why\nThe lane pull request marked these ticket criteria as not built.\n\n"
                "## What\nComplete the remaining acceptance criteria.\n\n## Acceptance criteria\n" +
                "\n".join("- [ ] " + item for item in criteria) +
                # The marker: the factory wrote this ticket from one a lane
                # already built, no person by hand, so the claim-time test
                # hold passes it over (brief_check.hand_filed_verdict).
                "\n\n## Size\nS\n\n## Out of scope\n- None\n\n%s\n\nPart of #%d\n"
                % (brief_check.TEST_MARKER, epic))
        made = self.gh.rest("POST", "/repos/%s/issues" % repo, {
            "title": title, "body": body, "labels": ["loom:ticket", "loom:queued"]}).data or {}
        if placed:
            self._link_filed(repo, placed, made, body)

    def _update_base_fixed(self, repo: str, number: int, full: Dict[str, Any],
                           sha: str) -> bool:
        """Bring a pull request up to date with its base, pinned to its head,
        when it is behind and every check it fails passed on the base's
        current head: the failure came from the old base and is already fixed
        there. A re-run reuses the old merge commit and a fix round waits for
        a lane, so neither clears it (loom#1961: four pull requests in one repo
        briefed for a test main had fixed). False when a review check failed,
        when a failed check did not pass on the base head, when the pull
        request is not behind, or when GitHub refuses the update; the usual
        re-run and fix round follow. The update moves the head, so every
        check and the review run again before it can land."""
        failed = [r for r in self._runs.get(sha, []) if r.get("conclusion") not in GREEN]
        if not failed or any(r.get("name") == self.check_for(repo) for r in failed):
            return False
        if not self._behind(repo, full) or not self._green_on_base(repo, full, failed):
            return False
        if self._hold_stands(repo, number, sha, _author(full)):
            return False
        done = self.gh.rest("PUT", "/repos/%s/pulls/%d/update-branch" % (repo, number),
                            {"expected_head_sha": sha}, ok=(422,))
        if done.status == 422:
            return False
        _KEPT_AT[(repo, number)] = self.now
        self.actions += 1
        _say("brought %s#%d up to date with its base: %s passed on the base head, so "
             "no fix round" % (repo, number, ", ".join(sorted(str(r.get("name")) for r in failed))))
        return True

    def _green_on_base(self, repo: str, full: Dict[str, Any],
                       failed: Sequence[Dict[str, Any]]) -> bool:
        """Did every one of these checks pass on the base branch's current
        head? False when the base head cannot be read, or when a check is
        missing there, still running, or not a success."""
        base = str((full.get("base") or {}).get("ref") or "")
        if not base:
            return False
        base_sha = str((self.gh.rest("GET", "/repos/%s/commits/%s"
                                     % (repo, quote(base, safe=""))).data or {}).get("sha") or "")
        if not base_sha:
            return False
        on_base = {str(r.get("name") or ""): r for r in self._check_runs(repo, base_sha)}
        found = [on_base.get(str(r.get("name") or "")) or {} for r in failed]
        return all(f.get("status") == "completed" and f.get("conclusion") == "success"
                   for f in found)

    def _run_again(self, repo: str, number: int, sha: str) -> bool:
        """Re-run the failed Actions jobs on this commit once. False when a
        review check failed (its findings are real), when a failed check is
        not an Actions job, or when the jobs already had their second run."""
        failed = [r for r in self._runs.get(sha, [])
                  if r.get("conclusion") in ("failure", "timed_out", "cancelled")]
        if not failed or any(r.get("name") == self.check_for(repo) for r in failed):
            return False
        ids = set()
        for run in failed:
            m = ACTIONS_RUN_RE.search(str(run.get("details_url") or ""))
            if not m:
                return False
            ids.add(m.group(1))
        fresh = [i for i in sorted(ids) if int((self.gh.rest(
            "GET", "/repos/%s/actions/runs/%s" % (repo, i)).data or {}).get("run_attempt") or 1) < 2]
        if len(fresh) != len(ids):
            return False
        for run_id in fresh:
            self.gh.rest("POST", "/repos/%s/actions/runs/%s/rerun-failed-jobs" % (repo, run_id))
        self.actions += 1
        _say("re-ran failed jobs on %s#%d once before sending it back" % (repo, number))
        return True

    def _rerun_infra_flakes(self, repo: str, number: int, sha: str) -> bool:
        """Re-run, once, the failed Actions jobs on this head that failed on
        the infrastructure (bus/flake.py), even when the review check failed
        too: its findings still go back to the lane on a later pass, with the
        flake gone. False when no such job is on its first attempt, or when
        GitHub refused a read or the re-run: the pull request then goes the
        usual paths, as it did before this re-run existed."""
        runs = self._runs.get(sha, [])
        try:
            names = flake.flaky_names(self.gh, repo, runs, (self.check_for(repo), self.plan_check))
            if not names or not flake.rerun_once(self.gh, repo, runs, names):
                return False
        except RateLimited:
            raise
        except GitHubError as err:
            _say("could not re-run infra-failed jobs on %s#%d (%s); judged as usual"
                 % (repo, number, err))
            return False
        self.actions += 1
        _say("re-ran %s on %s#%d once: an infra failure, not the change"
             % (", ".join(sorted(names)), repo, number))
        return True

    def _review_again(self, repo: str, number: int, full: Dict[str, Any],
                      sha: str) -> bool:
        """Ask the review bot to look at this head again, once per head
        commit, when the only failing check is a partial review a lane cannot
        fix by editing code. False when a marker for this head is already on
        the pull request (a second partial result goes to the usual paths)."""
        failed = [r for r in self._runs.get(sha, [])
                  if r.get("conclusion") not in GREEN]
        review = [r for r in failed if r.get("name") == self.check_for(repo)]
        if len(review) != 1 or len(failed) != 1:
            return False
        output = review[0].get("output") or {}
        if not degraded_review(str(output.get("title") or ""),
                               str(output.get("summary") or "")):
            return False
        return self._ask_review_again(repo, number, sha)

    def _ask_review_again(self, repo: str, number: int, sha: str) -> bool:
        """Post this head's one re-review request, or wait for the next pass
        once claimed.REREVIEW_PER_RUN went out on this one. False when a
        marker for this head is already on the pull request."""
        marker = REVIEW_AGAIN_MARKER % sha
        # A trusted marker only: a stranger's copy must not stop the ask.
        for comment in self._trusted_comments(repo, number):
            if marker in str(comment.get("body") or ""):
                return False
        if self._review_asks >= claimed.REREVIEW_PER_RUN:
            _say("%s#%d waits for the next pass: %d re-review requests is the bound for one"
                 % (repo, number, claimed.REREVIEW_PER_RUN))
            return True
        notify.post(self.gh, repo, number, "%s\n%s" % (marker, REVIEW_AGAIN),
                    notify.REVIEW_REQUEST)
        self._review_asks += 1
        self.actions += 1
        _say("asked the review bot to review %s#%d again after a partial review "
             "(%d of %d this pass)" % (repo, number, self._review_asks,
                                       claimed.REREVIEW_PER_RUN))
        return True

    def _rereview_degraded(self, repo: str) -> None:
        """The one re-review request of every open lane head whose newest
        review check failed degraded. _judge reaches only a loom:pr ticket's
        head with nothing else wrong, so a head on a ticket at loom:failed or
        loom:briefed sat with a red check nothing could clear (loom#2286).
        This runs after the repo pass: _judge asks first, and a head it asked
        for carries the marker this reads."""
        for pr in self.gh.paginate("/repos/%s/pulls?state=open" % repo):
            if not isinstance(pr, dict) or not self._is_lane_pr(pr):
                continue
            sha = str((pr.get("head") or {}).get("sha") or "")
            if not sha or not self._head_degraded(repo, sha):
                continue
            capped = self._review_asks >= claimed.REREVIEW_PER_RUN
            if self._ask_review_again(repo, int(pr["number"]), sha) and capped:
                return

    def _head_degraded(self, repo: str, sha: str) -> bool:
        """True when this head's newest review check concluded failure with a
        degraded output, whatever else fails on it."""
        runs = self._runs.get(sha)
        if runs is None:
            runs = self._runs[sha] = self._check_runs(repo, sha)
        return any(r.get("name") == self.check_for(repo) and r.get("conclusion") == "failure"
                   and degraded_review(str((r.get("output") or {}).get("title") or ""),
                                       str((r.get("output") or {}).get("summary") or ""))
                   for r in runs)

    def _review_degraded(self, repo: str, sha: str) -> bool:
        """True when the only non-green run on this head is the review check
        and its output is a degraded review, not a verdict."""
        failed = [r for r in self._runs.get(sha, [])
                  if r.get("conclusion") not in GREEN]
        if len(failed) != 1 or failed[0].get("name") != self.check_for(repo):
            return False
        output = failed[0].get("output") or {}
        return degraded_review(str(output.get("title") or ""),
                               str(output.get("summary") or ""))

    def _hold_degraded(self, repo: str, number: int, sha: str) -> bool:
        """Hold a pull request whose only failing check is a degraded review
        after the review bot was already asked again for this head
        (_review_again). A degraded review is not a verdict and no lane can
        fix it by editing code, and review is the review bot's alone
        (2026-11-16): nothing stands in for the check, so the pull request
        waits for the check to rerun instead of going back to a fix round.
        True when it holds."""
        if not self._review_degraded(repo, sha):
            return False
        _say("%s#%d waits for the review check to rerun on head %s: its review "
             "was degraded and it was already asked again" % (repo, number, sha[:12]))
        return True

    def _finding_blocker(self, repo: str, number: int) -> Optional[str]:
        """The refusal an unanswered blocking comment on pull request `number`
        puts on its merge, naming each finding's link, else None (loom#2988).
        Read from the pull request's own comments, never its ticket's; comments
        that cannot be read refuse, since a finding cannot be ruled out, as do
        commits that cannot be read when an answer names its fix. With
        no trusted login nothing is a finding, so nothing is read, as in
        brain._finding_blocker."""
        if not self.trusted:
            return None
        try:
            comments = self.gh.paginate("/repos/%s/issues/%d/comments" % (repo, number))
        except RateLimited:
            raise
        except (GitHubError, OSError) as err:
            return ("pull request comments unreadable, so a blocking comment cannot be "
                    "ruled out (%s)" % err)
        try:
            found = comment_findings.open_findings(
                [c for c in comments if isinstance(c, dict)], sorted(self.trusted),
                brain.pr_commit_reader(self.gh, repo, number))
        except RateLimited:
            raise
        except (GitHubError, OSError) as err:
            return brain.COMMITS_UNREADABLE % err
        return comment_findings.blocker(found) if found else None

    def _behind(self, repo: str, full: Dict[str, Any]) -> int:
        base = str((full.get("base") or {}).get("ref") or "")
        head = str((full.get("head") or {}).get("sha") or "")
        data = self.gh.rest("GET", "/repos/%s/compare/%s...%s"
                            % (repo, quote(base, safe=""), head)).data or {}
        return int(data.get("behind_by") or 0)

    def _land(self, repo: str, number: int, full: Dict[str, Any],
              issue: Dict[str, Any], comments: List[Dict[str, Any]]) -> None:
        """Merge a ready pull request, one a repo a pass. One behind its base
        merges as it stands when _may_land_behind says so; any other behind
        one, or one GitHub refuses as behind, is brought up to date instead.
        A pull request that cannot be brought up to date cleanly goes back for a fix round, as a conflict
        does. The one brought up to date takes the repo's landing lock; while
        another holds it, this does neither."""
        blockers = []
        if repo in self.landed:
            blockers.append("repository already landed this pass")
        held = self._lock(repo)
        if held is not None and held != number:
            blockers.append("another pull request holds the landing lock")
        finding = self._finding_blocker(repo, number)
        if finding:
            _say("%s#%d waits: %s" % (repo, number, finding))
            blockers.append(finding)
        decision = merge_verdict.decide(full, issue, blockers,
                                        ("factory",) if blockers else ())
        if not decision.ready:
            return
        behind = bool(self._behind(repo, full))
        needs_update = behind and not self._may_land_behind(repo, full, number)
        if needs_update:
            blockers.append("pull request must be brought up to date")
            decision = merge_verdict.decide(full, issue, blockers, ("factory",))
            if not decision.ready and repo not in self.updated:
                self._update_to_land(repo, number, full, issue, comments, held)
            return
        if self._scope_holds(repo, number, full, issue):
            blockers.append("scope check holds for the brain")
        decision = merge_verdict.decide(full, issue, blockers,
                                        ("factory",) if blockers else ())
        if not decision.ready:
            return
        merged = self._merge(repo, number, issue, str((full.get("head") or {}).get("sha") or ""))
        if merged == MERGE_DONE:
            self.landed.add(repo)
            if held == number:
                self._unlock(repo, number)
        elif merged == MERGE_BEHIND and behind and repo not in self.updated:
            # GitHub enforces a rule the reads did not show; update as for a strict base.
            self._update_to_land(repo, number, full, issue, comments, held)

    def _may_land_behind(self, repo: str, full: Dict[str, Any],
                         number: Optional[int] = None) -> bool:
        """The fleet merge gate's rule for a behind pull request (loom#2482):
        it merges when GitHub says it merges cleanly, nothing on the base
        requires up-to-date branches, and none of the base changes it lacks
        overlap its own hunks (loom#2622, bus/hunk_overlap.py). A pull
        request the overlap read cannot judge is updated first, as a strict
        base is, and so is one read with no number or head to compare by."""
        if full.get("mergeable") is not True:
            return False
        base = str((full.get("base") or {}).get("ref") or "")
        if self._base_is_strict(repo, base):
            return False
        if number is None:
            number = full.get("number")
        head = str((full.get("head") or {}).get("sha") or "")
        if not isinstance(number, int) or not head or not base:
            return False
        try:
            overlap = hunk_overlap.pr_overlaps_base(self.gh, repo, number, base, head)
        except RateLimited:
            raise
        except GitHubError as err:
            _say("could not read the hunk overlap of %s#%d, so it is updated "
                 "first: %s" % (repo, number, err))
            return False
        if overlap:
            _say("%s#%d overlaps its base; it is brought up to date before "
                 "it lands" % (repo, number))
            return False
        return True

    def _base_is_strict(self, repo: str, base: str) -> bool:
        """Whether a ruleset or classic protection on the base requires
        up-to-date branches. A check rule that does not state its policy, or
        either answer that cannot be read or is not the shape GitHub
        documents, counts as requiring it."""
        branch = quote(base, safe="")
        try:
            return (self._rules_are_strict(repo, branch)
                    or self._classic_is_strict(repo, branch))
        except RateLimited:
            raise
        except GitHubError as err:
            _say("could not read the protection on %s %s, so it counts as strict: %s"
                 % (repo, base, err))
            return True

    def _rules_are_strict(self, repo: str, branch: str) -> bool:
        rules = self.gh.rest("GET", "/repos/%s/rules/branches/%s?per_page=100"
                             % (repo, branch)).data
        # A full page may hide a strict rule on the next one.
        if not isinstance(rules, list) or len(rules) >= 100:
            return True
        return any(
            not isinstance(rule, dict)
            or (rule.get("type") == "required_status_checks"
                and (rule.get("parameters") or {}).get("strict_required_status_checks_policy")
                is not False)
            for rule in rules)

    def _classic_is_strict(self, repo: str, branch: str) -> bool:
        """Classic protection is off the rules endpoint. Its detail needs
        administration read, which an App may lack, so the branch's summary,
        readable with metadata alone, says first whether there is any."""
        summary = self.gh.rest("GET", "/repos/%s/branches/%s" % (repo, branch)).data
        if not isinstance(summary, dict) or not isinstance(summary.get("protection"), dict):
            return True
        if summary["protection"].get("enabled") is False:
            return False
        found = self.gh.rest("GET", "/repos/%s/branches/%s/protection" % (repo, branch),
                             ok=(404,))
        if found.status == 404:
            return False
        if not isinstance(found.data, dict):
            return True
        checks = found.data.get("required_status_checks")
        return checks is not None and (not isinstance(checks, dict)
                                       or checks.get("strict") is not False)

    def _hold_stands(self, repo: str, number: int, sha: str, author: str) -> bool:
        """Whether a fleet hold stands on this head, asked before every
        update-branch call: the commit an update makes is newer than the hold,
        and a newer head lifts a hold (brain.fleet_hold), so the factory's own
        update would lift it. Anything unreadable counts as a hold."""
        logins = brain.hold_logins()
        if not [login for login in logins if login]:
            return False
        try:
            commit = self.gh.rest("GET", "/repos/%s/commits/%s" % (repo, sha)).data or {}
        except RateLimited:
            raise
        except GitHubError as err:
            _say("%s#%d is not updated: its head cannot be read to rule out a hold: %s"
                 % (repo, number, err))
            return True
        date = ((commit.get("commit") or {}).get("committer") or {}).get("date")
        blocker = brain._hold_blocker(self.gh, repo, number, {"committedDate": date}, sha,
                                      author, logins)
        if blocker:
            _say("%s#%d is not updated: %s" % (repo, number, blocker))
        return bool(blocker)

    def _update_to_land(self, repo: str, number: int, full: Dict[str, Any],
                        issue: Dict[str, Any], comments: List[Dict[str, Any]],
                        held: Optional[int]) -> None:
        """_land's update: bring the pull request up to date and take the
        repo's landing lock, or send it back when GitHub refuses. A fleet hold
        stops it, and gives up a lock this one holds."""
        if self._hold_stands(repo, number, str((full.get("head") or {}).get("sha") or ""),
                             _author(full)):
            if held == number:
                self._unlock(repo, number)
            return
        self.updated.add(repo)
        sha = str((full.get("head") or {}).get("sha") or "")
        done = self.gh.rest("PUT", "/repos/%s/pulls/%d/update-branch" % (repo, number),
                            {"expected_head_sha": sha}, ok=(422,))
        if done.status == 422:
            self._send_back(repo, full, issue, comments,
                            "could not be brought up to date with its base")
            if held == number:
                self._unlock(repo, number)
            # keep repo in updated to retry on next pass
            return
        # reset updated for future merges
        self.updated.remove(repo)
        if held is None:
            landing.mark(self.gh, repo, number)
            self.locks[repo] = number
        self.actions += 1
        _say("brought %s#%d up to date with its base; it lands once its checks "
             "and review pass on the new head" % (repo, number))

    def _lock(self, repo: str, pulls: Optional[List[Dict[str, Any]]] = None) -> Optional[int]:
        """The pull request holding the repo's landing lock, read once a pass
        (bus/landing.py releases an expired one as it reads)."""
        if repo not in self.locks:
            self.locks[repo] = landing.holder(self.gh, repo, self.now, pulls)
        return self.locks[repo]

    def _unlock(self, repo: str, number: int) -> None:
        landing.release(self.gh, repo, number)
        self.locks[repo] = None

    def _scope_holds(self, repo: str, number: int, full: Dict[str, Any],
                     issue: Dict[str, Any]) -> bool:
        """Whether a cheap model says the pull request's files do not fit its
        ticket, so it is held for the brain instead of landing. Advisory: no
        route, no answer or an unreadable one lets it land. Asked only of a
        public repo (a private repo's text stays off a free route), once per
        head commit: a hold leaves a marker comment that later passes read
        instead of asking again."""
        if self.scope is None or self._is_private(repo):
            return False
        sha = str((full.get("head") or {}).get("sha") or "")
        marker = SCOPE_HOLD_MARKER % sha
        if any(marker in str(c.get("body") or "") for c in self._comments(repo, number)):
            return True
        verdict = scope_fit.judge(self.scope, str(issue.get("body") or ""),
                                  self._files(repo, number))
        if verdict.kind == scope_fit.UNKNOWN:
            _say("scope check of %s#%d gave no answer (%s); it lands as before"
                 % (repo, number, verdict.reason))
            return False
        if verdict.kind == scope_fit.FITS:
            return False
        notify.post(self.gh, repo, number, (
            "%s\nHeld for the brain: a scope check asked whether this pull request's "
            "changed files fit the ticket's What section and the repos and resources "
            "it names, and the answer was no: %s\nThe check is advisory. The brain or "
            "a person reads the diff against the ticket and merges it, or sends it "
            "back." % (marker, verdict.reason)), notify.HELD)
        if "needs-brain" not in _labels(full):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
        self._status_note(repo, int(issue["number"]), (
            "Pull request #%d is held for the brain: its changed files may not fit this "
            "ticket (%s)." % (number, verdict.reason)))
        self.actions += 1
        _say("held %s#%d for the brain: its files may not fit the ticket (%s)"
             % (repo, number, verdict.reason))
        return True

    def _merge(self, repo: str, number: int, issue: Dict[str, Any], sha: str = "") -> str:
        """Try the merge; MERGE_DONE, MERGE_BEHIND or MERGE_REFUSED. An error
        while settling a completed merge is MERGE_DONE, logged: the pull
        request is merged whatever the settling did."""
        ticket = (repo, int(issue["number"]))
        try:
            try:
                self.merge(self.gh, repo, number, ticket)
            except RateLimited:
                raise
            except GitHubError as err:
                if (brain.merge_completed(err) or err.status != 405
                        or not self._dismiss_bot_change_requests(repo, number, sha)):
                    raise
                self.merge(self.gh, repo, number, ticket)
        except RateLimited:
            raise
        except (ValueError, GitHubError) as err:
            if brain.merge_completed(err):
                self.actions += 1
                _say("merged %s#%d for #%d; settling it failed: %s"
                     % (repo, number, issue["number"], err))
                return MERGE_DONE
            _say("did not merge %s#%d: %s" % (repo, number, err))
            return MERGE_BEHIND if _refused_as_behind(err) else MERGE_REFUSED
        self.actions += 1
        _say("merged %s#%d for #%d" % (repo, number, issue["number"]))
        return MERGE_DONE

    def _dismiss_bot_change_requests(self, repo: str, number: int, sha: str) -> bool:
        """Dismiss the review bot's change requests that its own review check
        superseded, and say whether any was: each one submitted before that
        check last passed on the head commit `sha` (only a ready pull request
        reaches _merge). The review bot leaves the change request of a failing
        review in place after its own later review of the same head passes,
        and the merge was refused every pass (2026-10-21). A person's change
        request, another bot's, and one newer than the passing check stay."""
        passed = [_ts(r.get("completed_at")) for r in self._runs.get(sha, [])
                  if r.get("name") == self.check_for(repo) and r.get("conclusion") in GREEN]
        if not sha or not passed:
            return False
        cleared = max(passed)
        bot = {self.review_bot.lower(), self.review_bot.lower() + "[bot]"}
        dismissed = 0
        for review in self.gh.paginate("/repos/%s/pulls/%d/reviews" % (repo, number)):
            user = review.get("user") or {}
            if (review.get("state") != "CHANGES_REQUESTED" or user.get("type") != "Bot"
                    or str(user.get("login") or "").lower() not in bot
                    or _ts(review.get("submitted_at")) >= cleared):
                continue
            self.gh.rest("PUT", "/repos/%s/pulls/%d/reviews/%d/dismissals"
                         % (repo, number, int(review["id"])),
                         {"event": "DISMISS", "message":
                          "Superseded: %s passed on this head commit after this review. "
                          "The factory dismisses the review bot's change request that "
                          "its own later review cleared." % self.check_for(repo)})
            dismissed += 1
        if dismissed:
            self.actions += 1
            _say("dismissed %d superseded review-bot change request(s) on %s#%d"
                 % (dismissed, repo, number))
        return bool(dismissed)

    def failed(self, repo: str, issue: Dict[str, Any],
               prs: Dict[int, Dict[str, Any]]) -> None:
        number = int(issue["number"])
        comments = self._comments(repo, number)
        if repeated_no_reason(comments):
            self._hold_no_reason(repo, issue)
            return
        other = needs_other_repo(comments)
        if other:
            self._hold_other_repo(repo, issue, other)
            return
        passing = base_pass_tests(comments)
        if passing is not None:
            self._hold_done_check(repo, issue, passing)
            return
        pr = prs.get(number)
        if self._not_work(repo, issue, comments, pr):
            return
        footer = self._footer(repo, pr)
        fix_attempted = False
        fix_accepted = False

        def accept_fix(lane: str, model: str) -> bool:
            nonlocal fix_attempted, fix_accepted
            fix_attempted = True
            fix_accepted = bool(self.fix(
                self.gh, repo, int(pr["number"]), (repo, number), FAILED_RUN_NOTES,
                lane=lane, model=model, authors=sorted(self.trusted)))
            return fix_accepted

        lane = self._climb(repo, issue, comments, "it failed on lane %s" % _lane(issue),
                           footer=footer, before_apply=accept_fix if pr is not None else None)
        if fix_attempted and not fix_accepted:
            return
        if lane is None:
            if self._rungs_left(repo, issue, comments, footer):
                return  # waits: no lane of an untried rung is up yet
            # Past the last rung of the model ladder: leave the ticket failed
            # for the brain, and close its open lane pull request so the lane
            # does not stall on it indefinitely. The brain re-briefs the work
            # as a new loom:ticket.
            if pr is not None:
                self._close_past_ladder_pr(repo, pr)
            self._give_up(repo, issue, "it failed on lane %s" % _lane(issue))
            return
        if pr is None:
            self.brief_on(repo, number, lane)
        self.actions += 1
        _say("re-briefed failed %s#%d on %s" % (repo, number, lane))

    @staticmethod
    def _gave_up_since_claim(comments: Sequence[Dict[str, Any]]) -> bool:
        """Whether _give_up's note came after the ticket's newest claim."""
        gave_up = False
        for c in comments:
            body = str(c.get("body") or "")
            if CLAIMED_RE.fullmatch(body.strip()):
                gave_up = False
            elif GAVE_UP in body:
                gave_up = True
        return gave_up

    def _not_work(self, repo: str, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
                  pr: Optional[Dict[str, Any]]) -> bool:
        """A failed ticket whose newest claim ended [transient], [limit],
        [factory] or [auth] did no work for a stronger model to redo: it
        climbs nothing, and goes back where it was on its current rung and
        model, to loom:pr when it has a pull request, else to the queue.
        Of 227 climbs since 2026-10-14, 43 followed such an ending
        (loom#1395). True when it moved the ticket. A runaway or
        needs-brain ticket stays held for the brain."""
        klass = newest_ending_class(comments)
        names = _labels(issue)
        if klass == "work" or RUNAWAY in names or "needs-brain" in names:
            return False
        if self._gave_up_since_claim(comments):
            # _give_up left it failed past the ladder: moving it back would
            # only have the next pass fail it again.
            return False
        number = int(issue["number"])
        if pr is not None:
            kept = [x for x in names if x != "loom:failed"] + ["loom:pr"]
            where = "back to loom:pr; its pull request is unchanged"
        else:
            kept = [x for x in brain._moved_labels(names, "queued", None)
                    if not x.startswith("lane:")]
            where = "back in the queue"
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number), {"labels": kept})
        issue["labels"] = [{"name": x} for x in kept]
        self._status_note(repo, number,
                          "Not a failure (the newest run ended [%s]): the lane did no work on "
                          "this ticket, so the factory did not climb the model ladder. The "
                          "ticket is %s, on its current rung." % (klass, where))
        self.actions += 1
        _say("%s#%d failed with a [%s] ending; %s, no rung spent" % (repo, number, klass, where))
        return True

    def _hold_no_reason(self, repo: str, issue: Dict[str, Any]) -> None:
        """Leave a ticket failed for the brain instead of climbing a second
        time for a run that committed nothing and said nothing, once
        (needs-brain says it was reported)."""
        names = _labels(issue)
        if "needs-brain" in names:
            return
        number = int(issue["number"])
        notify.post(self.gh, repo, number,
                    "Lane %s made no commit and wrote no reason, as a run on this ticket did "
                    "before. The factory climbed the model ladder once for that and does not "
                    "climb a second time for the same reason: the brain reads the run logs and "
                    "rewrites the brief, closes the ticket, or escalates it once more with its "
                    "reason." % _lane(issue), notify.HELD)
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": names + ["needs-brain"]})
        self.actions += 1
        _say("%s#%d failed again with no commit and no reason; left for the brain"
             % (repo, number))

    def _hold_done_check(self, repo: str, issue: Dict[str, Any], tests: str) -> None:
        """Leave a ticket failed for the brain to done-check, once (needs-brain
        says it was asked), when every test its run changed already passes on
        the default branch: no rung is spent, as a stronger model cannot make
        a test fail on code that already works (loom#3005)."""
        names = _labels(issue)
        if "needs-brain" in names:
            return
        number = int(issue["number"])
        notify.post(self.gh, repo, number,
                    "Not climbing the model ladder: every test lane %s changed already passes "
                    "on the default branch%s, so the behaviour may already hold and a stronger "
                    "model cannot make those tests fail. The brain checks whether the ticket "
                    "is done, then closes it or rewrites the brief around what is missing."
                    % (_lane(issue), " (" + tests + ")" if tests else ""), notify.HELD)
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": names + ["needs-brain"]})
        self.actions += 1
        _say("%s#%d failed with every changed test passing on base; left for a done-check"
             % (repo, number))

    def _hold_other_repo(self, repo: str, issue: Dict[str, Any], submodule: str) -> None:
        """Leave a ticket failed for the brain to split, once (needs-brain says
        it was reported), when its change needed files inside a submodule."""
        names = _labels(issue)
        if "needs-brain" in names:
            return
        number = int(issue["number"])
        self._status_note(repo, number, (
            "Not climbing the model ladder: lane %s's change needed files inside "
            "submodule %s, which a push of this repo cannot carry, and a stronger model "
            "cannot change that. The brain splits the ticket: the %s part as a ticket "
            "in that repo, and an After: line here naming it." % (_lane(issue), submodule, submodule)))
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": names + ["needs-brain"]})
        self.actions += 1
        _say("%s#%d needs a change in submodule %s; left for the brain to split"
             % (repo, number, submodule))

    def briefed(self, repo: str, issue: Dict[str, Any]) -> None:
        if self.now < held_until(issue):
            return  # held by its Not before: line; nobody is late yet
        key = "%s#%s" % (repo, issue["number"])
        if key in self.held:
            # The station holds it (a factory incident, the unproven-work
            # gate this pass, or its repo's open pull request cap): no lane is
            # late, so it is neither spread nor moved as stalled. Moving it
            # rotated loom#633 through every rung with a comment each time
            # while the gate held it (2026-10-18).
            return
        if key in self.cap_held:
            self._requeue(repo, issue, "its brief cannot be written while %s is at its open "
                          "pull request cap" % repo, counted=False)
            return
        if self._off_lane(repo, issue):
            return
        waiting = self.held_by(repo, issue)
        if waiting:
            # Waiting for another ticket is not this one's fault: it is not
            # stalled, so it climbs nothing, and only a long hold is reported.
            self._tell_held(repo, issue, waiting)
            return
        parked = self._parked_fix(repo, issue)
        if self.known_waits.get(key, "").startswith(PARKED_FIX_WAIT) and key not in self.waits:
            self.settled.add(key)
        if parked:
            return
        if (_lane(issue) in self.limited or _lane(issue) in self.down
                or not self._serves(_lane(issue), issue_model(issue))):
            self._step_aside(repo, issue)
            return
        if not self._spread(repo, issue):
            self._unclaimed(repo, issue)

    def _off_lane(self, repo: str, issue: Dict[str, Any]) -> bool:
        """True for a briefed ticket no lane may run (labels.NO_LANE_RUNS: a
        runaway, or held for the brain): it is placed on no lane and moved to
        none, so no slot idles holding it. One on a lane goes back to the queue
        with no lane, once, and stays there until the hold is lifted; the
        queued hold (_queued_hold) keeps assign_queued from placing it. One
        whose brief is in a lane inbox or whose fix round is pending is left
        for that run or round to end."""
        held = labels.no_lane_runs(_labels(issue))
        if not held:
            return False
        number = int(issue["number"])
        if not _lane(issue) or "%s#%d" % (repo, number) in self.in_inbox:
            return True
        if self.pending_fix_at is not None \
                and self.pending_fix_at(repo, self._comments(repo, number)) is not None:
            return True
        self._requeue(repo, issue, "it is held (%s), and no lane runs a held ticket; it "
                      "stays off every lane until the hold is lifted" % held, counted=False)
        return True

    def running(self, repo: str, issue: Dict[str, Any]) -> None:
        """A running ticket whose lane has sent no heartbeat for SILENT_MAX
        moves like a transient failure but is no failure: the first free
        other lane (of its model, for a Model: ticket), else back to the queue. It
        takes no rung marker and none of its automatic retries. A remote lane
        is left to the remote heartbeat rules, a held ticket to the station."""
        old = _lane(issue)
        number = int(issue["number"])
        silent = self.silent.get(old, 0)
        if (old in REMOTE_LANES or silent < SILENT_MAX
                or "%s#%d" % (repo, number) in self.held):
            return
        self.silent_running.setdefault(old, []).append((repo, number))
        model = issue_model(issue)
        lane = (self._queued_model_lane(repo, model) if model != "unspecified"
                else self._lane_move(repo, issue, old, allow_remote=False))
        said = ("Not a failure (lane %s has sent no heartbeat for %d minutes): "
                % (old, silent // 60))
        if lane is None:
            self._status_note(repo, number,
                              said + "no other lane is free, so the ticket goes back to the queue.")
            kept = stale_claims.without_own_claim(
                [x for x in _labels(issue) if x != "loom:running" and not x.startswith("lane:")],
                brain.trusted_authors())
            self._relabel(repo, issue, kept + ["loom:queued"])
            _say("queued %s#%d: lane %s sent no heartbeat for %d minutes"
                 % (repo, number, old, silent // 60))
        else:
            self._status_note(repo, number, said + "the factory moved this ticket to lane "
                              "%s, %s." % (lane, "the first free lane by cost"
                                           if model == "unspecified" else "which takes its model"))
            kept = brain._moved_labels(_labels(issue), lane_state(lane), lane)
            self._relabel(repo, issue, kept)
            self.load[lane] = self.load.get(lane, 0) + 1
            _say("moved running %s#%d off silent lane %s to %s" % (repo, number, old, lane))
        self.load[old] = self.load.get(old, 0) - 1
        self.actions += 1

    def _waiting(self, repo: str, number: Any, reason: str) -> None:
        """Record why this pass leaves the ticket where it is (self.waits)."""
        self.waits["%s#%s" % (repo, number)] = reason

    def _wait_said(self, repo: str, number: Any, reason: str, message: str) -> None:
        """Record the wait and say `message` only when the ticket starts waiting
        for this reason, not on each pass it repeats it: 716 identical stall
        lines in two days hid the ones that mattered (loom#1280)."""
        key = "%s#%s" % (repo, number)
        if self.waits.get(key, self.known_waits.get(key)) != reason:
            _say(message)
        self._waiting(repo, number, reason)

    def _relabel(self, repo: str, issue: Dict[str, Any], labels: List[str]) -> None:
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, issue["number"]),
                     {"labels": labels})
        issue["labels"] = [{"name": x} for x in labels]

    def held_by(self, repo: str, issue: Dict[str, Any]) -> List[tickets.After]:
        """The After: tickets of this one that are not merged yet."""
        try:
            headers, _ = tickets.parse(issue.get("body"))
        except ValueError:
            return []  # an unusable brief is the station's to refuse
        return tickets.after_holds(repo, headers, self._dependency)[0]

    def _tell_held(self, repo: str, issue: Dict[str, Any],
                   waiting: Sequence[tickets.After]) -> None:
        """Report a ticket held by After: for more than HOLD_STUCK to the
        brain, once (needs-brain says it was reported)."""
        names = _labels(issue)
        if "needs-brain" in names:
            return
        number = int(issue["number"])
        since = self._briefed_since(repo, issue, self._comments(repo, number))
        if not since or self.now - since < HOLD_STUCK:
            return
        waiting_for = ", ".join(a.short for a in waiting)
        notify.post(self.gh, repo, number,
                    "Held %.0f hours by After: waiting for %s. The station never claims a "
                    "ticket whose After: tickets are not merged, so this one is not late and "
                    "not stuck: the brain checks that %s is still coming, re-briefs this "
                    "ticket without it, or closes it." % (
                        (self.now - since) / 3600, waiting_for,
                        waiting_for if len(waiting) == 1 else "they are"), notify.HELD)
        self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                     {"labels": ["needs-brain"]})
        self.actions += 1
        _say("%s#%d has waited %.0f hours for %s; reported to the brain"
             % (repo, number, (self.now - since) / 3600, waiting_for))

    def _briefed_since(self, repo: str, issue: Dict[str, Any],
                       comments: List[Dict[str, Any]]) -> float:
        """When the ticket's wait on its lane began: the newest of its last
        loom:briefed label, any lane: label, and the factory's own stall-move
        note, or its hold's end if later; 0 when it never was briefed. A
        moved ticket thus waits a full BRIEFED_STALL on its new lane."""
        events = self.gh.paginate("/repos/%s/issues/%d/events" % (repo, int(issue["number"])))
        named = [e for e in events if isinstance(e, dict) and e.get("event") == "labeled"]
        since = max((_ts(e.get("created_at")) for e in named
                     if (e.get("label") or {}).get("name") == "loom:briefed"), default=0.0)
        if not since:
            return since
        moved = [_ts(e.get("created_at")) for e in named
                 if str((e.get("label") or {}).get("name") or "").startswith("lane:")]
        moved += [_ts(c.get("created_at")) for c in comments
                  if STALL_MOVE_RE.match(str(c.get("body") or ""))]
        return max([since, held_until(issue)] + moved)

    def _stall_lanes(self, repo: str, issue: Dict[str, Any], rung: int) -> List[str]:
        """The other available lanes a stalled ticket may move to: those of
        its rung, or any lane its repo may run on. Never up the ladder."""
        old = _lane(issue)
        pool = self._rung_lanes(repo, rung) if rung else lanes_for(self._is_private(repo))
        return [x for x in pool if x != old and self._takes_work(x)
                and (not rung or self._serves(x, CLIMB[rung - 1][1]))
                and (x != "agy" or agy_takes_header(issue))]

    def _parked_fix(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Handle a pending fix on a demoted or full lane before ordinary stalls."""
        number, old = int(issue["number"]), _lane(issue)
        # The briefed round itself already contributes one ticket to load.
        if self.pending_fix_at is None or (old not in self.demoted and self.load.get(old, 0) <= 1):
            return False
        comments = self._comments(repo, number)
        posted = self.pending_fix_at(repo, comments)
        if posted is None:
            return False
        key = "%s#%d" % (repo, number)
        if key in self.in_inbox or {RUNAWAY, "needs-brain", "wait:gate"} & set(_labels(issue)):
            return True
        since = max(posted, self._briefed_since(repo, issue, comments))
        if since and self.now - since >= BRIEFED_STALL:
            self._move_parked_fix(repo, issue, comments, (self.now - since) / 3600)
        return True

    def _move_parked_fix(self, repo: str, issue: Dict[str, Any],
                         comments: List[Dict[str, Any]], hours: float) -> None:
        number, old = int(issue["number"]), _lane(issue)
        rung = current_rung(issue)
        if not rung and issue_model(issue) == "unspecified":
            model = brain.lane_model(old)
            rungs = [n for n, (lanes, pin) in enumerate(CLIMB, 1)
                     if old in lanes and (model is None or pin == model)]
            rung = rungs[0] if len(rungs) == 1 else 0
        if rung:
            model = CLIMB[rung - 1][1]
            lane = next((x for x in self._stall_lanes(repo, issue, rung) if self._free(x)), None)
            if lane is not None:
                if self._move_capped(repo, issue, comments):
                    return
                if issue_model(issue) == "unspecified":
                    body = with_model(str(issue.get("body") or ""), model)
                    self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
                    issue["body"] = body
                self._move_stalled(repo, issue, lane, hours, rung)
                return
        lane = self._climb(repo, issue, comments, "briefed %.0f hours on lane %s" % (hours, old),
                           head="Not a failure", failed_here=False, only_free_rung=rung + 1)
        if lane is not None:
            self.load[old] = self.load.get(old, 0) - 1
            self.actions += 1
            return
        if "needs-brain" in _labels(issue):
            return  # the move cap held the ticket
        why = "no free lane on its rung or the next"
        reason = PARKED_FIX_WAIT + old + ": " + why
        if self.known_waits.get("%s#%d" % (repo, number)) != reason:
            message = "Fix round parked for %.0f hours on lane %s: %s." % (hours, old, why)
            self._status_note(repo, number, message)
            _say("%s#%d: %s" % (repo, number, message))
        self._waiting(repo, number, reason)

    def _unclaimed(self, repo: str, issue: Dict[str, Any]) -> None:
        """A ticket briefed BRIEFED_STALL with no lane claiming it moves to the
        least-loaded other lane (of its rung, for a ladder ticket), with no rung
        marker: it never ran, so it has not failed on any model. With no such
        lane it stays briefed, and the stall is said once, when it starts."""
        number = int(issue["number"])
        comments = self._comments(repo, number)
        since = self._briefed_since(repo, issue, comments)
        if not since or self.now - since < BRIEFED_STALL:
            return
        if any(CLAIM_RE.match(str(c.get("body") or "")) and _ts(c.get("created_at")) >= since
               for c in comments):
            return
        if "%s#%d" % (repo, number) in self.in_inbox:
            return  # its brief is written and the run is starting
        if self._ready_fix_round(repo, issue, comments):
            old = _lane(issue)
            self.move(self.gh, repo, number, "pr")
            issue["labels"] = [{"name": label} for label in brain._moved_labels(
                _labels(issue), "pr", None)]
            self.load[old] = self.load.get(old, 0) - 1
            self.actions += 1
            _say("returned ready fix round %s#%d to loom:pr" % (repo, number))
            return
        if self._move_capped(repo, issue, comments):
            return
        old = _lane(issue)
        rung = current_rung(issue)
        lanes = self._stall_lanes(repo, issue, rung)
        hours = (self.now - since) / 3600
        if not lanes:
            # Left briefed, it held its lane as load for days while 33 lanes
            # idled with 79 tickets queued (2026-11-17, loom#3158): it waits
            # in the queue instead, where any free lane can take it.
            self._requeue(repo, issue, "briefed %.0f hours on lane %s with no claim, and no "
                          "other lane%s is available" % (hours, old, " of its rung" if rung else ""))
            return
        lane = pick_lane(lanes, self.load)
        waiting, there = self.load.get(old, 0), self.load.get(lane, 0)
        if self._takes_work(old) and there and there >= waiting - 1:
            # A move to a lane with as long a wait only restarts the stall
            # clock: three tickets bounced codex-2 -> codex -> codex-2 for six
            # hours unclaimed (2026-10-21). It goes back to the queue.
            self._requeue(repo, issue, "briefed %.0f hours on lane %s with no claim, and lane "
                          "%s waits as long" % (hours, old, lane))
            return
        self._move_stalled(repo, issue, lane, hours, rung)

    def _ready_fix_round(self, repo: str, issue: Dict[str, Any],
                         comments: Sequence[Dict[str, Any]]) -> bool:
        """Whether this unclaimed fix round's linked pull request is ready."""
        fix = next((comment for comment in reversed(comments)
                    if brain._is_brain_fix(comment, self.trusted)), {})
        reference = fixrounds.pull_of(str(fix.get("body") or ""))
        if reference is None or reference[0].lower() != repo.lower():
            return False
        number, ticket = reference[1], int(issue["number"])
        pr = next((item for item in self._open_pull_requests(repo)
                   if int(item.get("number") or 0) == number), None)
        if (pr is None or not self._is_lane_pr(pr)
                or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo
                or self._association(repo, pr) != (repo, ticket)):
            return False
        return self._fix_round_head_ready(repo, number)

    def _fix_round_head_ready(self, repo: str, number: int) -> bool:
        """Check readiness after confirming both APIs report the same open head."""
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        sha = str((full.get("head") or {}).get("sha") or "")
        if (full.get("state") != "open" or full.get("merged_at")
                or full.get("mergeable") is not True or not sha):
            return False
        details = brain._pr_graphql(self.gh, repo, number)
        if str(details.get("headRefOid") or "") != sha:
            return False
        return merge_verdict.ready_verdict(details, self.review_bot).ready

    def _requeue(self, repo: str, issue: Dict[str, Any], why: str, counted: bool = True) -> None:
        """Return a briefed ticket no lane will run to loom:queued with no lane
        label, so it stops counting as its lane's load; assign_queued gives it
        a free lane later. Not a failure: no rung marker. `counted` says the
        ticket was counted as load this pass."""
        number, old = int(issue["number"]), _lane(issue)
        kept = stale_claims.without_own_claim(
            [x for x in _labels(issue) if x != "loom:briefed" and not x.startswith("lane:")],
            brain.trusted_authors())
        self._relabel(repo, issue, kept + ["loom:queued"])
        self._status_note(repo, number, "Not a failure (%s): the factory put this ticket "
                                        "back to the queue, with no lane." % why)
        if counted:
            self.load[old] = self.load.get(old, 0) - 1
        self.actions += 1
        _say("requeued briefed %s#%d off lane %s: %s" % (repo, number, old, why))

    def _move_stalled(self, repo: str, issue: Dict[str, Any], lane: str,
                      hours: float, rung: int) -> None:
        """Relabel a stalled ticket onto `lane` and say why; no rung marker."""
        number, old = int(issue["number"]), _lane(issue)
        kept = [x for x in _labels(issue) if not x.startswith("lane:")] + ["lane:" + lane]
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number), {"labels": kept})
        issue["labels"] = [{"name": x} for x in kept]
        self._status_note(repo, number,
                          "Not a failure (briefed %.0f hours on lane %s with no claim): the "
                          "factory moved this ticket to lane %s, %s." % (
                              hours, old, lane,
                              "on the same rung" if rung else "the least-loaded other lane"))
        self.load[old] = self.load.get(old, 0) - 1
        self.load[lane] = self.load.get(lane, 0) + 1
        self.actions += 1
        _say("moved stalled %s#%d to %s" % (repo, number, lane))

    def _spread(self, repo: str, issue: Dict[str, Any]) -> bool:
        """A ladder ticket waiting behind more than RUNG_BUSY others on its
        lane moves to an untried rung with a free lane that is up. Not a
        failure; the rung it leaves stays on its record. True when it moved.
        A lane down or at a limit holds no tickets, so counting it made a rung
        look free whose only up lane was busy: one ticket flipped between
        rung 2 on codex-2 and rung 3 on claude 8 times in 90 minutes and was
        never claimed (2026-10-20). The target's least-loaded up lane must be
        another lane holding fewer than this lane less one, so a move always
        shortens the wait and the next pass cannot move it back. A rung with one
        lane up and more than ONE_LANE_MAX waiting also moves its overflow to a
        rung that is busy but holds three or more fewer (loom#1280)."""
        here = current_rung(issue)
        old = _lane(issue)
        waiting = self.load.get(old, 0)
        if not here or waiting <= RUNG_BUSY:
            return False
        comments = self._comments(repo, int(issue["number"]))
        tried, reached = self._tried(issue, comments, failed_here=False)
        up = self._up_lanes(repo)
        # A rung with one lane up sends its overflow to a rung with fewer
        # waiting even when that one is busy too, so it holds a bounded few.
        overflow = len(up[here]) <= 1 and waiting > ONE_LANE_MAX

        def shorter(lanes: Tuple[str, ...]) -> bool:
            lane = pick_lane(lanes, self.load)
            load = self.load.get(lane, 0)
            if lane == old or load >= waiting - 1:
                return False
            # Overflow moves only to a rung with three or more fewer waiting,
            # so two busy rungs never trade a ticket back and forth.
            return load < RUNG_BUSY or (overflow and load + 2 < waiting)

        if not any(shorter(up[n]) for n in climb_rungs(tried | {here}, reached) if up[n]):
            return False
        lane = self._climb(repo, issue, comments, "%d tickets wait on lane %s"
                           % (self.load.get(old, 0), old), head="Not a failure",
                           failed_here=False, skip=here)
        if lane is None:
            return False
        self.load[old] = self.load.get(old, 0) - 1
        self.actions += 1
        _say("moved %s#%d off busy lane %s to %s" % (repo, issue["number"], old, lane))
        return True

    def _out_long(self, lane: str) -> bool:
        """Whether the lane will take no work for over LIMIT_REQUEUE: down, or
        at a limit whose heartbeat says it lifts past that."""
        if lane in self.down and lane not in self.limited:
            return True
        return self.limit_until.get(lane, 0) > self.now + LIMIT_REQUEUE

    def _rung_waits_long(self, repo: str, rung: int) -> bool:
        """Whether no lane of the rung serves its model within RUNG_LIMIT_WAIT:
        each is down, at a limit lifting past it, or holds the model limited
        past it. A lane at a limit with no known end is not counted as a long
        wait. A whole-lane limit (out of credit: no limited_models) once never
        counted, and nine tickets waited a day on codex and codex-2 while other
        lanes had room (2026-10-21)."""
        model = CLIMB[rung - 1][1]
        lanes = self._rung_lanes(repo, rung)
        later = self.now + RUNG_LIMIT_WAIT
        return bool(lanes) and all(
            lane in self.down
            or (lane in self.limited and self.limit_until.get(lane, 0) > later)
            or self.model_limits.get(lane, {}).get(model, 0) > later
            for lane in lanes)

    def _aside_why(self, lane: str) -> str:
        """Why a ticket steps off the lane: demoted (bus/scorecard.py), down,
        or at a limit."""
        if lane in self.demoted:
            return "demoted (%s; the operator clears it)" % self.demoted[lane]
        return "down" if lane in self.down and lane not in self.limited else "at a limit"

    def _step_aside(self, repo: str, issue: Dict[str, Any]) -> None:
        """Move a ticket off a lane at a limit (or down) to the first free lane
        its repo may run on (_lane_move), or a ladder ticket to a free lane of
        its rung, with no rung marker.
        A ladder ticket whose rung serves no lane within RUNG_LIMIT_WAIT
        climbs to its next untried rung instead. With none free it stays where
        it is, for the lane to take once it is back."""
        number = int(issue["number"])
        if RUNAWAY in _labels(issue) or "needs-brain" in _labels(issue):
            return  # held for the brain: it moves nothing (loom#1224)
        old = _lane(issue)
        why = self._aside_why(old)
        rung = current_rung(issue)
        if rung:
            lane = next((x for x in self._rung_lanes(repo, rung) if x != old and self._free(x)
                         and self._serves(x, CLIMB[rung - 1][1])), None)
        else:
            lane = self._lane_move(repo, issue, old, allow_remote=False)
        if lane is None and rung and self._rung_waits_long(repo, rung):
            comments = self._comments(repo, number)
            tried_lanes = {match.group(1) for comment in comments
                           for match in [CLAIMED_RE.match(str(comment.get("body") or ""))]
                           if match}
            free_lane = next((candidate for candidate in lanes_for(self._is_private(repo))
                if lane_kind(candidate) == "free" and candidate not in tried_lanes
                and self._free(candidate)), None)
            if free_lane is not None:
                body = without_model(str(issue.get("body") or ""))
                self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
                kept = [x for x in _labels(issue) if not x.startswith("lane:")] \
                    + ["lane:" + free_lane]
                self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                             {"labels": kept})
                issue["body"] = body
                issue["labels"] = [{"name": x} for x in kept]
                self._status_note(repo, number,
                                  "Not a failure (lane %s is %s for over %d hours): the factory "
                                  "moved this ticket to free lane %s; its paid rung remains "
                                  "untried." % (old, why, RUNG_LIMIT_WAIT // 3600, free_lane))
                self.load[old] = self.load.get(old, 0) - 1
                self.load[free_lane] = self.load.get(free_lane, 0) + 1
                self.actions += 1
                _say("moved %s#%d off lane %s to free lane %s" % (
                    repo, number, old, free_lane))
                return
            climbed = self._climb(repo, issue, comments,
                                  "lane %s is %s for over %d hours" % (
                                      old, why, RUNG_LIMIT_WAIT // 3600),
                                  head="Not a failure", failed_here=False, skip=rung)
            if climbed is not None:
                self.load[old] = self.load.get(old, 0) - 1
                self.actions += 1
                _say("climbed %s#%d off lane %s, %s, to %s" % (repo, number, old, why, climbed))
                return
        if lane is None and not rung and self._out_long(old):
            # Briefed to a lane that will not take it for hours, it is in no
            # queue: the queue took each other lane as it freed, and two
            # tickets sat 18 hours on lanes at a monthly limit (loom#1224).
            until = self.limit_until.get(old)
            self._status_note(repo, number, "Not a failure (lane %s is %s): no other lane "
                              "is free, so the ticket goes back to the queue and takes "
                              "the next one in its turn." % (
                                  old, "at a limit until %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
                                  if until else why))
            kept = [x for x in brain._moved_labels(_labels(issue), "queued", None)
                    if not x.startswith("lane:")]
            self._relabel(repo, issue, kept)
            self.load[old] = self.load.get(old, 0) - 1
            self.actions += 1
            _say("queued %s#%d off lane %s, %s" % (repo, number, old, why))
            return
        if lane is None:
            wait = "on lane %s, %s: %s" % (old, why, "no free lane in its rung" if rung
                                           else "no other free lane")
            self._waiting(repo, number, wait)
            _say("%s#%d waits %s" % (repo, number, wait))
            return
        body = str(issue.get("body") or "")
        if not rung:
            body = without_model(body)
            self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
            issue["body"] = body
        kept = [x for x in _labels(issue) if not x.startswith("lane:")] + ["lane:" + lane]
        self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number), {"labels": kept})
        issue["labels"] = [{"name": x} for x in kept]
        if why == "at a limit" and self.limit_until.get(old):
            why += " until " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.limit_until[old]))
        self._status_note(repo, number,
                          "Not a failure (lane %s is %s): the factory moved this "
                          "ticket to lane %s, %s." % (
                              old, why, lane, "on the same rung" if rung else
                              "the first free lane by cost"))
        self.load[old] = self.load.get(old, 0) - 1
        self.load[lane] = self.load.get(lane, 0) + 1
        self.actions += 1
        _say("moved %s#%d off lane %s, %s, to %s" % (repo, number, old, why, lane))

    # -- lane load -------------------------------------------------------
    def count_load(self, tickets: Optional[Dict[str, Dict[int, Dict[str, Any]]]] = None) -> None:
        """Count the briefed and running tickets on each lane, reading every
        repo's tickets unless they are given. A ticket the station holds is
        not load: one held for a factory incident kept its idle lane from
        every queued ticket until the incident closed (2026-10-18). The
        station holds each briefed build ticket of a repo at its open pull
        request cap (Station._load_factory): known only as far as the claim
        pass got, 68 such tickets kept nine medium lanes idle on 2026-11-17
        (loom#3158)."""
        if tickets is None:
            tickets = {repo: self._tickets(repo) for repo in self.repos}
        for repo, issue in ((r, i) for r, found in tickets.items() for i in found.values()):
            key = "%s#%s" % (repo, issue["number"])
            if key in self.held or key in self.cap_held:
                continue
            names = _labels(issue)
            if labels.no_lane_runs(names):
                continue  # no lane may run it, so its slot is free
            if _state(issue) != "running" and labels.BUILD_WAIT_LABELS.intersection(names):
                continue
            if (_state(issue) in ("briefed", "running")
                    or (_state(issue) == "queued" and _lane(issue) in REMOTE_LANES
                        and self._takes_work(_lane(issue)))):
                self.load[_lane(issue)] = self.load.get(_lane(issue), 0) + 1

    def _queued_model_lane(self, repo: str, model: str, busy_ok: bool = False) -> Optional[str]:
        """The first lane that takes `model` and is free; with `busy_ok`, the
        first that is merely up and not limited for the model, busy or not."""
        from .station import model_lanes, needs_public_repo
        return next((candidate for candidate in self._preferred_first(model_lanes(model))
                     if ((self._takes_work(candidate) and self._serves(candidate, model))
                         if busy_ok else (self._free(candidate) and self._serves(candidate, model)))
                     and (not needs_public_repo(candidate, model)
                          or not self._is_private(repo))), None)

    def _equivalent_lane(self, repo: str, model: str) -> Optional[Tuple[str, str, str]]:
        """(lane, model, why) from the model's EQUIVALENTS row for a public
        repo when every other lane that takes the model is at a limit or down
        and a lane of the row is free; None otherwise, so a merely busy lane
        is waited for."""
        if model not in EQUIVALENTS or self._is_private(repo):
            return None
        from .station import model_lanes
        lanes, equivalent, why = EQUIVALENTS[model]
        if any(self._takes_work(x) for x in model_lanes(model) if x not in lanes):
            return None
        lane = next((x for x in lanes if self._free(x)), None)
        return (lane, equivalent, why) if lane is not None else None

    def assign_queued(self) -> None:
        """Give queued tickets the first free lanes by cost (_lane_move)
        across repos in tickets.work_order: FIRST labels,
        then priority, then the oldest. A pass that gives none a lane can
        summarize the first wait. Pinned model waits log their transitions."""
        found_by_repo = {repo: self._tickets(repo) for repo in self.repos}
        self.count_load(found_by_repo)
        before = _placements(found_by_repo)
        # A ticket in the hand-off pool is the second operator's session's.
        queued = [(repo, issue) for repo, found in found_by_repo.items() for issue in found.values()
                  if _state(issue) == "queued" and HANDOFF_LABEL not in _labels(issue)]
        waits = [self._assign_queued_ticket(repo, issue)
                 for repo, issue in sorted(queued, key=lambda item: tickets.work_order(*item))]
        if waits and all(waits) and MODEL_WAIT not in waits[0]:
            _say("assigned 0 of %d queued: %s%s" % (len(waits), waits[0], wait_summary(waits)))
        self._return_hand_offs(found_by_repo)
        self._no_lane_moves(found_by_repo, before)
        self.settled.update(ref for ref, reason in self.known_waits.items()
                            if reason.startswith(MODEL_WAIT) and ref not in self.waits
                            and ref.rpartition("#")[0] in found_by_repo)

    def _return_hand_offs(self, found_by_repo: Dict[str, Dict[int, Dict[str, Any]]]) -> None:
        """Give a lane left free after every other queued ticket had its turn
        to an unclaimed queued ticket in the hand-off pool, in work order, and
        take HANDOFF_LABEL off it: the pool is for work no lane takes, and on
        2026-11-06 120 unclaimed pool tickets waited while lanes of their tiers
        sat idle, with no way back but a person taking the label off. A ticket
        with no free lane is left as it is, with no wait recorded or note."""
        pool = [(repo, issue) for repo, found in found_by_repo.items() for issue in found.values()
                if _state(issue) == "queued" and HANDOFF_LABEL in _labels(issue)
                and not any(x.startswith("claim:") for x in _labels(issue))]
        for repo, issue in sorted(pool, key=lambda item: tickets.work_order(*item)):
            if self.actions >= MAX_ACTIONS:
                return
            if self._free_lane_for(repo, issue) is None or self._assign_queued_ticket(repo, issue):
                continue
            self._relabel(repo, issue, [x for x in _labels(issue) if x != HANDOFF_LABEL])
            self._status_note(repo, int(issue["number"]),
                              "Back from the hand-off pool (%s): lane %s was free after every "
                              "other queued ticket had its turn." % (HANDOFF_LABEL, _lane(issue)))
            self.actions += 1
            _say("returned %s#%s from the hand-off pool to lane %s"
                 % (repo, issue["number"], _lane(issue)))

    def _free_lane_for(self, repo: str, issue: Dict[str, Any]) -> Optional[str]:
        """A free lane a queued ticket could take this pass, by its Model:
        line or the lane order; reads nothing and records nothing."""
        match = re.search(r"^Model:\s*(\S+)", str(issue.get("body") or ""), re.M)
        if match:
            return self._queued_model_lane(repo, match.group(1))
        return self._lane_move(repo, issue)

    def _assign_queued_ticket(self, repo: str, issue: Dict[str, Any]) -> str:
        """Give one queued ticket a lane: "" when it got one, else why it waits."""
        ref = "%s#%s" % (repo, issue["number"])
        if (labels.RUN_OUTCOME_HOLDS | labels.BUILD_WAIT_LABELS).intersection(_labels(issue)):
            return "%s is held" % ref
        if brain.has_open_rewrite(self.gh, repo, issue, sorted(self.trusted)):
            return "%s has an open rewrite ticket" % ref
        person = self._human_holder(repo, issue)
        if person:
            return "%s is claimed by %s" % (ref, person)
        label_claim = person_claim(issue)
        if label_claim:
            return "%s is claimed by the claim:%s label" % (ref, label_claim)
        if self._move_queued_refs_pr(repo, issue):
            return "%s has an open trusted pull request" % ref
        if self._move_queued_merged_pr(repo, issue):
            return "%s has a merged trusted pull request" % ref
        briefer_pr = self._briefer_refs_pr(repo, issue)
        if briefer_pr:
            reason = "an open pull request #%s names it" % briefer_pr
            self._waiting(repo, issue["number"], reason)
            return "%s waits: %s" % (ref, reason)
        held = self._queued_hold(repo, issue)
        if held:
            return "%s %s" % (ref, held)
        model_match = re.search(r"^Model:\s*(\S+)", str(issue.get("body") or ""), re.M)
        if model_match:
            return self._assign_queued_model(repo, issue, model_match.group(1))
        assigned = _lane(issue)
        if assigned in REMOTE_LANES and not self._is_private(repo):
            if not self._guarded(self._ensure_lane_headers, repo, issue):
                self._waiting(repo, issue["number"], "brief headers could not be completed")
                return "%s waits: brief headers could not be completed" % ref
            return self._assign_remote_queued(repo, issue, assigned, ref)
        lane = self._lane_move(repo, issue, old=assigned if assigned in REMOTE_LANES else "")
        if lane is None:
            if assigned in REMOTE_LANES and self._is_private(repo):
                try:
                    headers, _ = tickets.parse(issue.get("body"))
                except ValueError:
                    headers = None
                # A remote lane renders its claim brief from the Difficulty:
                # and Base: headers (see _ensure_lane_headers); without either,
                # as with no headers at all or an unreadable brief, no lane
                # can claim the ticket, so it must not stay queued for one.
                if headers is None or "Difficulty" not in headers or "Base" not in headers:
                    self._relabel(repo, issue, [name for name in _labels(issue)
                                                if not name.startswith("lane:")])
            self._waiting(repo, issue["number"], NO_FREE_LANE)
            return "%s waits: %s" % (ref, NO_FREE_LANE)
        if not self._guarded(self._assign_queued_one, repo, issue, lane, BY_COST):
            self._waiting(repo, issue["number"], "giving it a lane failed")
            return "%s: giving it lane %s failed" % (ref, lane)
        return ""

    def _assign_remote_queued(self, repo: str, issue: Dict[str, Any], assigned: str,
                              ref: str) -> str:
        """Keep a public ticket queued for a live remote lane, or reassign it
        to a local lane after the remote lane stayed unavailable or did not
        pull it within reroute_after."""
        wait_key = "%s#%s" % (repo, issue["number"])
        reason = "remote lane %s has not pulled it" % assigned
        remote_age = self.now - self.no_lane_since.get(wait_key, self.now)
        remote_up = self._takes_work(assigned)
        if remote_up and remote_age < self.reroute_after:
            self._waiting(repo, issue["number"], reason)
            _say("%s waits: %s (remote lane up, %.1f h of %.1f h before reassignment)" % (
                ref, reason, remote_age / 3600, self.reroute_after / 3600))
            return "%s waits for remote lane %s to pull it" % (ref, assigned)
        if remote_up:
            _say("%s: remote lane %s did not pull it within %.1f h; reassigning to a local lane"
                 % (ref, assigned, self.reroute_after / 3600))
        else:
            _say("%s: remote lane %s is unavailable; reassigning to a local lane" % (ref, assigned))
        lane = self._lane_move(repo, issue, old=assigned, allow_remote=False)
        if lane is None:
            self._waiting(repo, issue["number"], reason)
            _say("%s: remote lane %s not pulled and no local lane is free" % (ref, assigned))
            return "%s waits: %s and no local lane is free" % (ref, reason)
        if not self._guarded(self._assign_queued_one, repo, issue, lane, BY_COST):
            self._waiting(repo, issue["number"], "giving it a lane failed")
            _say("%s: remote reassignment to lane %s failed" % (ref, lane))
            return "%s: giving it lane %s failed" % (ref, lane)
        self._status_note(repo, int(issue["number"]),
                          "The factory reassigned this ticket from remote lane %s to local lane %s "
                          "after the remote lane did not take it." % (assigned, lane))
        return ""

    def _move_queued_refs_pr(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Move a queued ticket to loom:pr when a trusted same-repo PR names it."""
        number = int(issue["number"])
        ref = "%s#%d" % (repo, number)
        for pr in self._open_pull_requests(repo):
            if (pr.get("state", "open") != "open" or not self._trusted(pr)
                    or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo
                    or not self._refs_ticket(str(pr.get("body") or ""), number)):
                continue
            labels = brain._moved_labels(_labels(issue), "pr", None)
            self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": labels})
            issue["labels"] = [{"name": name} for name in labels]
            _say("%s: linked pull request #%s is open" % (ref, pr.get("number", "?")))
            return True
        return False

    def _move_queued_merged_pr(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Move a queued ticket to loom:merged when a merged same-repo PR from
        a trusted author or briefer names it with a bare Refs line, so its work
        is not given a lane again."""
        number = int(issue["number"])
        ref = "%s#%d" % (repo, number)
        authors = self.trusted | self.briefers
        for pr in self._closed_pull_requests(repo):
            login = str((pr.get("user") or {}).get("login") or "").lower()
            if (not pr.get("merged_at") or login not in authors
                    or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo
                    or not self._refs_ticket(str(pr.get("body") or ""), number)):
                continue
            labels = brain._moved_labels(_labels(issue), "merged", "")
            self.gh.rest("PUT", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": labels})
            issue["labels"] = [{"name": name} for name in labels]
            _say("%s: linked pull request #%s is merged" % (ref, pr.get("number", "?")))
            return True
        return False

    def _closed_pull_requests(self, repo: str) -> List[Dict[str, Any]]:
        """The repo's most recently updated closed pull requests (first page
        only), read once a pass for queued ticket checks."""
        if repo not in self._closed_pulls:
            rows = self.gh.rest("GET", "/repos/%s/pulls?state=closed&sort=updated"
                                "&direction=desc&per_page=100" % repo).data
            self._closed_pulls[repo] = [pr for pr in rows if isinstance(pr, dict)] \
                if isinstance(rows, list) else []
        return self._closed_pulls[repo]

    def _briefer_refs_pr(self, repo: str, issue: Dict[str, Any]) -> Any:
        """The number of an open same-repo pull request, opened by a
        LOOM_TRUSTED_BRIEFERS login, that names this ticket with a bare Refs
        line, else 0. The ticket stays queued under it: a lane would rebuild
        work that is done. Only a briefer that is not a brief author counts
        here; a brief author's pull request moves the ticket to loom:pr."""
        number = int(issue["number"])
        for pr in self._open_pull_requests(repo):
            login = str((pr.get("user") or {}).get("login") or "").lower()
            if (pr.get("state", "open") == "open" and login in self.briefers
                    and login not in self.trusted
                    and ((pr.get("head") or {}).get("repo") or {}).get("full_name") == repo
                    and self._refs_ticket(str(pr.get("body") or ""), number)):
                return pr.get("number", "?")
        return 0

    def _open_pull_requests(self, repo: str) -> List[Dict[str, Any]]:
        """The repo's open pull requests, read once for queued ticket checks."""
        if repo not in self._open_pulls:
            self._open_pulls[repo] = [pr for pr in self.gh.paginate(
                "/repos/%s/pulls?state=open" % repo) if isinstance(pr, dict)]
        return self._open_pulls[repo]

    @staticmethod
    def _refs_ticket(body: str, number: int) -> bool:
        """Whether a bare same-repo Refs line names this ticket."""
        return bool(re.search(r"^Refs #%d\b" % number, body, re.M))

    def _queued_hold(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued ticket gets no lane this pass, or ""."""
        if self.now < held_until(issue) or self._host_only(repo, issue):
            return "is held"
        if repo in self.capped and priority_of(issue) != "P0":
            # Briefed, the station would hold it at the cap and its lane would
            # take nothing else (loom#3158). Reads nothing. A P0 ticket is
            # claimed over the cap, so it is not held here.
            self._waiting(repo, issue["number"], CAP_WAIT)
            return "waits: " + CAP_WAIT
        # AI-REVIEW 2026-12-01 [static analyzer] 0322d894 (PR #3813):
        # Keep the hold order without adding a branch for each new rule.
        for check in (self._brief_wait, self._no_criteria, self._no_kind_sections,
                      self._live_only_wait, self._no_test, self._no_split,
                      self._no_area, self._superseded_or_blocked):
            held = check(repo, issue)
            if held:
                return "waits: " + held
        barred = labels.no_lane_runs(_labels(issue))
        if barred:
            # Placed on a lane it would hold that slot busy for hours: the
            # station never claims it (labels.NO_LANE_RUNS).
            reason = "waits for the brain (%s)" % barred
            self._waiting(repo, issue["number"], reason)
            return "waits: " + reason
        # A ticket held by After: is never briefed: the station refuses the
        # claim each pass, and the lane it was given counts it as load and
        # sits idle until the other ticket merges (2026-10-22).
        waiting = self.held_by(repo, issue) if re.search(
            r"^After:", str(issue.get("body") or ""), re.M) else []
        if waiting:
            reason = "waits for %s to merge (After:)" % ", ".join(a.short for a in waiting)
            self._waiting(repo, issue["number"], reason)
            return reason
        return ""

    def _brief_wait(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued ticket gets no lane, or "": a stale ticket waits for
        the operator's answer (needs:human), and a health ticket for its cause
        (bus/brief_check.py). Reads nothing."""
        if needs_human(_labels(issue)):
            reason = "waits for a person (needs:human)"
        elif brief_check.health_hold(issue):
            reason = "health ticket names no cause"
        else:
            return ""
        self._waiting(repo, issue["number"], reason)
        return reason

    def _no_criteria(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued build ticket with no acceptance checkbox gets no lane,
        or "" (brief_check.criteria_verdict, the station's claim refusal).
        It gains needs-brain and one note naming the missing section, once:
        a ticket already carrying needs-brain gets no second note. Given a
        lane, such a ticket was refused at the claim or parked unrun by the
        runner, and moved across lanes all night (loom#2249)."""
        if brief_check.criteria_verdict(str(issue.get("body") or "")) is None:
            return ""
        number = int(issue["number"])
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            notify.post(self.gh, repo, number, NO_CRITERIA_NOTE, notify.HELD)
            self.actions += 1
            _say("held queued %s#%d for the brain: no acceptance criteria" % (repo, number))
        reason = "has no acceptance criteria"
        self._waiting(repo, number, reason)
        return reason

    def _no_test(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued ticket filed by hand whose boxes name no test gets no
        lane, or "" (brief_check.hand_filed_verdict, the reading the station's
        claim and the lane's own check share). Like _no_criteria it gains
        needs-brain and one note naming the missing box, once. A ticket the
        brief command or the rewrite filed, and one created before the rule,
        are never held here."""
        if brief_check.hand_filed_verdict(issue) is None:
            return ""
        number = int(issue["number"])
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            notify.post(self.gh, repo, number, NO_TEST_NOTE, notify.HELD)
            self.actions += 1
            _say("held queued %s#%d for the brain: no acceptance box names a test" % (repo, number))
        reason = "names no test in an acceptance box"
        self._waiting(repo, number, reason)
        return reason

    def _no_kind_sections(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued kind ticket whose brief lacks required sections gets no lane,
        or "" (brief_check.kind_required_sections, the station's claim refusal).
        Like _no_criteria it gains needs-brain and one note naming the missing
        sections, once."""
        verdict = brief_check.kind_required_sections(str(issue.get("body") or ""))
        if verdict is None:
            return ""
        number = int(issue["number"])
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            notify.post(self.gh, repo, number, NO_KIND_NOTE, notify.HELD)
            self.actions += 1
            _say("held queued %s#%d for the brain: %s" % (repo, number, verdict.reason))
        self._waiting(repo, number, verdict.reason)
        return verdict.reason

    def _live_only_wait(self, repo: str, issue: Dict[str, Any]) -> str:
        """Keep a live-only brief in the queue and record its hold once."""
        reason = brief_check.live_only_hold(str(issue.get("body") or ""))
        if not reason:
            return ""
        number = int(issue["number"])
        self._waiting(repo, number, reason)
        note = ("Held in the queue: %s. A lane can take it when the brief "
                "names a buildable deliverable." % reason)
        try:
            if _lane(issue):
                self._relabel(repo, issue, [name for name in _labels(issue)
                                            if not name.startswith("lane:")])
            allowed = status.logins(self.gh, self.trusted)
            comments = status.expand(
                self.gh.paginate("/repos/%s/issues/%d/comments" % (repo, number)), allowed)
            if not any(isinstance(c, dict) and c.get(status.EXPANDED) and c.get("body") == note
                       and tickets._login(c.get("user")) in allowed for c in comments):
                self._status_note(repo, number, note)
        except (RateLimited, ShadowHeld):
            raise
        except GitHubError as err:
            _say("could not record the live-only hold on %s#%d: %s" % (repo, number, err))
        return reason

    def _no_split(self, repo: str, issue: Dict[str, Any]) -> str:
        """Hold an oversized or multi-platform brief with one split request."""
        split = brief_check.split_verdict(str(issue.get("body") or ""))
        if split is None:
            return ""
        number = int(issue["number"])
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            notify.post(self.gh, repo, number, "Held for the brain: this brief %s." % split.reason,
                        notify.HELD)
            self.actions += 1
            _say("held queued %s#%d for the brain: %s" % (repo, number, split.reason))
        self._waiting(repo, number, split.reason)
        return split.reason

    def _repo_areas(self, repo: str) -> Optional[List[str]]:
        """The repo's `area:` labels, read once a pass, or None when the read
        failed (a rate limit or shadow hold still stops the pass)."""
        if repo not in self._areas:
            try:
                self._areas[repo] = brief_check.area_labels(self.gh, repo)
            except (ShadowHeld, RateLimited):
                raise
            except GitHubError:
                self._areas[repo] = None
        return self._areas[repo]

    def _no_area(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued ticket with no `area:` label, in a repo that files
        its tickets by area of play, gets no lane, or "" (brief_check.
        area_verdict, the station's claim refusal). Like _no_criteria it
        gains needs-brain and one note, once, so the ticket does not move
        across lanes the station keeps refusing. A regression or revert
        ticket is exempt, as at the station. A failed label read holds the
        ticket for the next pass."""
        if set(_labels(issue)) & {"loom:regression", REVERT_LABEL}:
            return ""
        number = int(issue["number"])
        areas = self._repo_areas(repo)
        if areas is None:
            reason = "its repo's area labels could not be read"
            self._waiting(repo, number, reason)
            return reason
        if brief_check.area_verdict(issue, areas) is None:
            return ""
        if len(areas) == 1:
            area = areas[0]
            if area not in _labels(issue):
                self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                             {"labels": [area]})
                issue["labels"] = list(issue.get("labels") or []) + [{"name": area}]
                self.actions += 1
                _say("added %s to queued %s#%d" % (area, repo, number))
            return ""
        if "needs-brain" not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["needs-brain"]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": "needs-brain"}]
            notify.post(self.gh, repo, number, NO_AREA_NOTE, notify.HELD)
            self.actions += 1
            _say("held queued %s#%d for the brain: no area label" % (repo, number))
        reason = "carries no area: label"
        self._waiting(repo, number, reason)
        return reason

    def _superseded_or_blocked(self, repo: str, issue: Dict[str, Any]) -> str:
        """Why a queued ticket whose brief says another issue supersedes it,
        or whose Blocked on section names an issue still open, gets no lane,
        or "" (bus/brief_check.py superseded_by, blocked_on). It is labelled
        wait:superseded or wait:blocked, once; a claim clears the label. An
        issue that cannot be read keeps the hold. 2026-10-25: a rewrite whose
        own brief said it was superseded by a blocked issue was queued and
        laned twice (loom#2033)."""
        body = issue.get("body")
        newer = brief_check.superseded_by(body)
        if newer is not None:
            reason, label = "superseded by #%d" % newer, WAIT_SUPERSEDED
        else:
            still = open_blockers(self.gh, repo, issue, self._dependency)
            if not still:
                return ""
            reason = "blocked on %s" % ", ".join(still)
            label = WAIT_BLOCKED
        if label not in _labels(issue):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, int(issue["number"])),
                         {"labels": [label]})
            issue["labels"] = list(issue.get("labels") or []) + [{"name": label}]
            self.actions += 1
            _say("held queued %s#%s: its brief says %s" % (repo, issue["number"], reason))
        self._waiting(repo, issue["number"], reason)
        return reason

    def _host_only(self, repo: str, issue: Dict[str, Any]) -> bool:
        """Whether every acceptance criterion of the queued ticket is a check
        on a live host or network (operator_hold.host_only): it gets no lane
        and goes to needs:human with one ask, once. 2026-10-22: such a ticket
        was laned, the lane replaced a README to have a diff, and it merged."""
        criteria = operator_hold.host_only(str(issue.get("body") or ""))
        if not criteria:
            return False
        if needs_human(_labels(issue)):
            return True
        try:
            if self.human(self.gh, repo, int(issue["number"]), operator_hold.host_only_ask(criteria)) is False:
                return True
        except ValueError as err:
            # The ask was refused (its quoted criteria, say); the ticket still
            # gets no lane, and the log says why it waits with no ask.
            _say("held queued %s#%s for a person, but the ask was refused: %s"
                 % (repo, issue["number"], err))
            return True
        issue["labels"] = list(issue.get("labels") or []) + [{"name": NEEDS_HUMAN}]
        self.actions += 1
        _say("held queued %s#%s for a person: every criterion is a host check"
             % (repo, issue["number"]))
        return True

    def _assign_queued_model(self, repo: str, issue: Dict[str, Any], model: str) -> str:
        """Give a queued ticket pinned to `model` a lane that takes it, or an
        equivalent's: "" when it got one, else why it waits."""
        ref = "%s#%s" % (repo, issue["number"])
        equivalent = self._equivalent_lane(repo, model)
        if equivalent is not None:
            if not self._guarded(self._assign_equivalent, repo, issue, model, *equivalent):
                return "%s: giving it lane %s failed" % (ref, equivalent[0])
            return ""
        lane = self._queued_model_lane(repo, model)
        if lane is None and set(FIRST) & set(_labels(issue)):
            # A lane that always has another fix round waiting is never free,
            # so a pinned regression ticket sat queued for days (loom#1300,
            # 2026-10-21). Brief it on an up lane; the station claims FIRST
            # tickets before the lane's other work.
            lane = self._queued_model_lane(repo, model, busy_ok=True)
        if lane is None:
            fell = self._pin_fallback(repo, issue, model)
            if fell is not None:
                return fell
            reason = model_wait_reason(model)
            why = "%s waits: %s" % (ref, reason)
            self._wait_said(repo, issue["number"], reason, why)
            return why
        if not self._guarded(self._assign_queued_one, repo, issue, lane, "model %s" % model):
            _say("%s: assignment to lane %s failed for model %s" % (ref, lane, model))
            return "%s: giving it lane %s failed" % (ref, lane)
        return ""

    def _fallback_lane(self, repo: str, issue: Dict[str, Any],
                       skip: Sequence[str] = ()) -> Optional[str]:
        """The lane for a pin fallback: the first free local lane by cost its
        repo may run on, not in `skip`."""
        base = base_of(issue)
        return next((x for x in self._preferred_first(lanes_for(self._is_private(repo)))
                     if x not in REMOTE_LANES and x not in skip and self._free(x)
                     and not self._runner_stops(x, repo, base)), None)

    def _pin_fallback(self, repo: str, issue: Dict[str, Any], model: str) -> Optional[str]:
        """Brief a queued ticket whose pinned `model` has had no free lane for
        pin_fallback seconds (the station's no_lane_since clock) on a free
        lane by cost, with that lane's own model: its Model: line is
        removed, so the runner's footer names the model that ran. None when
        it keeps waiting for its model: inside the wait, a hard pin
        (hard_pin), a ladder marker (the rung's model is not a default),
        PIN_FALLBACK_MAX fallbacks already, or no free lane it has not run
        on. Else "" when it got the lane, or why giving it failed."""
        key = "%s#%s" % (repo, issue["number"])
        waited = self.now - self.no_lane_since.get(key, self.now)
        if self.pin_fallback is None or waited < self.pin_fallback or hard_pin(issue):
            return None
        if LADDER_RE.search(str(issue.get("body") or "")):
            return None
        if self._fallback_lane(repo, issue) is None:
            return None  # nothing to move to: no comment read, every pass
        number = int(issue["number"])
        comments = self._comments(repo, number)
        if any(LADDER_RE.search(str(c.get("body") or "")) for c in comments):
            return None
        if sum(bool(PIN_FALLBACK_RE.search(str(c.get("body") or "")))
               for c in comments) >= PIN_FALLBACK_MAX:
            return None
        ran = {m.group(1) for c in comments for m in [CLAIMED_RE.match(str(c.get("body") or ""))] if m}
        lane = self._fallback_lane(repo, issue, sorted(ran))
        if lane is None:
            return None
        minutes = waited / 60
        how = "%s, pin fallback from model %s after %.0f minutes" % (BY_COST, model, minutes)
        body = without_model(str(issue.get("body") or ""))
        self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
        issue["body"] = body
        if not self._guarded(self._assign_queued_one, repo, issue, lane, how):
            return "%s: giving it lane %s failed" % (key, lane)
        self._status_note(repo, number,
                          "%s\nNot a failure (no free lane took model %s for %.0f minutes): the "
                          "factory gave this ticket lane %s with that lane's own model, and took "
                          "its Model: line off, so the pull request footer names the model that "
                          "ran." % (PIN_FALLBACK_MARKER % model, model, minutes, lane))
        return ""

    def brief_on(self, repo: str, number: int, lane: str, **kw: Any) -> None:
        """Move a ticket onto `lane`: briefed for a local lane, queued for a
        remote pull lane, which claims only queued tickets (as brain.move)."""
        if lane in REMOTE_LANES:
            self.move(self.gh, repo, number, "queued", lane=lane)
        else:
            self.move(self.gh, repo, number, "briefed", lane=lane, **kw)

    def _assign_equivalent(self, repo: str, issue: Dict[str, Any], pinned: str,
                           lane: str, model: str, why: str) -> None:
        """Brief a queued ticket on `lane` with the equivalent `model` written
        to its Model: line, so its claim records the model that ran. The note
        carries EQUIVALENT_MARKER, which leaves the pinned rung untried."""
        number = int(issue["number"])
        self.brief_on(repo, number, lane, model=model)
        self._status_note(repo, number,
                          "%s\nThe station gave this queued ticket lane %s with model %s in "
                          "place of %s (equivalent: %s)." % (
                              history.equivalent_marker(model), lane, model, pinned, why))
        issue["labels"] = [{"name": x} for x in brain._moved_labels(
            _labels(issue), "briefed", lane)]
        issue["body"] = with_model(str(issue.get("body") or ""), model)
        self.load[lane] = self.load.get(lane, 0) + 1
        _say("gave queued %s#%d lane %s with %s in place of %s"
             % (repo, number, lane, model, pinned))

    def _assign_queued_one(self, repo: str, issue: Dict[str, Any], lane: str,
                           how: str) -> None:
        """Brief (or, for a remote lane, reserve) a queued ticket on `lane`,
        saying `how` it got the lane."""
        number = int(issue["number"])
        if lane in REMOTE_LANES:
            self._ensure_lane_headers(repo, issue)
            self.move(self.gh, repo, number, "queued", lane=lane)
            self._status_note(repo, number,
                              "The station reserved this queued ticket for remote lane %s (%s)."
                              % (lane, how))
            issue["labels"] = [{"name": x} for x in brain._moved_labels(
                _labels(issue), "queued", lane)]
            self.load[lane] = self.load.get(lane, 0) + 1
            _say("reserved queued %s#%d for remote lane %s (%s)"
                 % (repo, number, lane, how))
            return
        self.move(self.gh, repo, number, "briefed", lane=lane)
        self._status_note(repo, number,
                          "The station gave this queued ticket lane %s (%s)." % (lane, how))
        issue["labels"] = [{"name": x} for x in brain._moved_labels(
            _labels(issue), "briefed", lane)]
        self.load[lane] = self.load.get(lane, 0) + 1
        _say("gave queued %s#%d lane %s (%s)" % (repo, number, lane, how))

    def _ensure_lane_headers(self, repo: str, issue: Dict[str, Any]) -> None:
        """Write the full claim header block before reserving a remote lane.

        A headerless ticket defaults to medium in the factory, but remote
        lanes reject it because they cannot render a claim brief, and a
        ticket with only one of the two headers is stranded the same way
        once another path has labelled it for a lane (loom#2717).
        Materialize both headers before adding a lane label: the effective
        difficulty, and the repository's default branch as Base:, the same
        fallback the lane claim itself uses when it reads the repo.
        """
        body = str(issue.get("body") or "")
        try:
            headers, _ = tickets.parse(body)
        except ValueError as err:
            raise ValueError("cannot assign a lane to an unreadable brief: %s" % err) from err

        updated = body
        if "Difficulty" not in headers:
            updated = tickets.with_header(updated, "Difficulty", difficulty_of(issue))
        if "Base" not in headers:
            info = self.gh.rest("GET", "/repos/%s" % repo).data
            base = str((info.get("default_branch")
                        if isinstance(info, dict) else "") or "main")
            updated = tickets.with_header(updated, "Base", base)
        if updated == body:
            return
        tickets.parse(updated)
        self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, int(issue["number"])),
                     {"body": updated})
        issue["body"] = updated

    # -- tickets no lane takes (loom#1831) --------------------------------
    def _no_lane_moves(self, found: Dict[str, Dict[int, Dict[str, Any]]],
                       before: Dict[str, Tuple[str, str]]) -> None:
        """End the no-lane waits this pass can end. A ticket a lane took
        (LANED_STATES, or a new lane while briefed) is settled. One that has
        waited with no lane (no_lane) for reroute_after is rerouted to another
        ladder rung with a free lane (_reroute); with none, by
        NO_LANE_HANDOFF it goes to the hand-off pool (_hand_off)."""
        for repo, issues in found.items():
            for number, issue in issues.items():
                key = "%s#%s" % (repo, number)
                placed = (_state(issue), _lane(issue))
                if (placed[0] in LANED_STATES or HANDOFF_LABEL in _labels(issue)
                        or (placed[0] == "briefed" and placed != before.get(key))):
                    self.settled.add(key)
        for key, reason in sorted(self.waits.items()):
            age = self.now - self.no_lane_since.get(key, self.now)
            if not no_lane(reason) or age < self.reroute_after:
                continue
            repo, _, number = key.rpartition("#")
            issue = found.get(repo, {}).get(int(number)) if number.isdigit() else None
            if issue is None or {RUNAWAY, "needs-brain", HANDOFF_LABEL} & set(_labels(issue)):
                continue  # held for the brain, or already handed off
            if self.actions >= MAX_ACTIONS:
                return
            moved: List[bool] = []
            if not self._guarded(self._reroute_into, repo, issue, reason, age, moved):
                continue
            if not (moved and moved[0]):
                if age < NO_LANE_HANDOFF or not self._guarded(
                        self._hand_off, repo, issue, reason, age):
                    continue
            self.waits.pop(key, None)
            self.settled.add(key)

    def _reroute_into(self, repo: str, issue: Dict[str, Any], reason: str, age: float,
                      moved: List[bool]) -> None:
        """_reroute for _guarded, which keeps no return value: appends it."""
        moved.append(self._reroute(repo, issue, reason, age))

    def _reroute(self, repo: str, issue: Dict[str, Any], reason: str, age: float) -> bool:
        """Move a queued or briefed ticket pinned to a model no lane takes to
        the first rung climb_rungs allows (never down from a strong model)
        that has a free lane its repo may run on
        (PUBLIC_ONLY) and up for the rung's model (_up_lanes: not at a limit,
        not benched, not out of credit). The note carries the rung marker, as
        a "Not a failure" climb does. True when it moved."""
        number, state, old = int(issue["number"]), _state(issue), _lane(issue)
        match = re.search(r"^Model:\s*(\S+)", str(issue.get("body") or ""), re.M)
        if state not in ("queued", "briefed") or not match:
            return False  # an unpinned ticket's lane moves are the queue's own
        here = next((n for n, (_, model) in enumerate(CLIMB, 1) if model == match.group(1)), 0)
        allowed = set(lanes_for(self._is_private(repo)))
        up = self._up_lanes(repo)
        free = {rung: [x for x in lanes if x in allowed and x != old and self._free(x)]
                for rung, lanes in up.items() if rung != here}
        if not any(free.values()):
            return False  # nothing to move to: no comment read, every pass
        tried, reached = self._tried(issue, self._comments(repo, number), failed_here=False)
        found = next(((rung, free[rung][0]) for rung in climb_rungs(tried | ({here} - {0}), reached)
                      if free.get(rung)), None)
        if found is None:
            return False
        rung, lane = found
        model = CLIMB[rung - 1][1]
        body = with_model(str(issue.get("body") or ""), model)
        self.gh.rest("PATCH", "/repos/%s/issues/%d" % (repo, number), {"body": body})
        issue["body"] = body
        self._status_note(repo, number, "%s\nNot a failure (no lane took it for %.0f hours: %s): "
                          "the factory rerouted this ticket to rung %d, %s on lane %s." % (
                              history.rung_marker(rung), age / 3600, reason, rung, model, lane))
        if state == "queued":
            self._assign_queued_one(repo, issue, lane, "rerouted to model %s" % model)
        else:
            self._relabel(repo, issue, [x for x in _labels(issue) if not x.startswith("lane:")]
                          + ["lane:" + lane])
            self.load[old] = self.load.get(old, 0) - 1
            self.load[lane] = self.load.get(lane, 0) + 1
        self.actions += 1
        _say("rerouted %s#%d after %.0f hours with no lane (%s): %s on lane %s"
             % (repo, number, age / 3600, reason, model, lane))
        return True

    def _hand_off(self, repo: str, issue: Dict[str, Any], reason: str, age: float) -> None:
        """Put a ticket no lane took for NO_LANE_HANDOFF, with no reroute
        allowed, in the hand-off pool: queued with no lane and HANDOFF_LABEL,
        so it leaves its goal's in-flight count (brain._in_flight) and the
        factory moves it no more until a lane is free for it after the rest
        of the queue (_return_hand_offs). One note on its status comment,
        edited in place; a ticket in the pool is never handed off again."""
        number, old = int(issue["number"]), _lane(issue)
        if _state(issue) not in ("queued", "briefed"):
            return
        kept = [x for x in brain._moved_labels(_labels(issue), "queued", None)
                if not x.startswith("lane:")] + [HANDOFF_LABEL]
        self._relabel(repo, issue, kept)
        if old:
            self.load[old] = self.load.get(old, 0) - 1
        self._status_note(repo, number, (
            "No lane of this Loom took this ticket in %.0f hours (%s), and no other lane or "
            "model rung its repo allows is free. It leaves the goal's in-flight count for the "
            "hand-off pool (%s): the second operator's session may claim it. Taking the label "
            "off returns it to this Loom's queue.") % (age / 3600, reason, HANDOFF_LABEL))
        self.actions += 1
        _say("handed off %s#%d after %.0f hours with no lane (%s)"
             % (repo, number, age / 3600, reason))

    # -- needs-brain holds nothing resolves (loom#1872) ------------------
    def brain_holds(self, limit: int = brain_hold.LIFT_PER_RUN,
                    write: bool = True) -> Dict[str, Dict[str, int]]:
        """Resolve up to `limit` needs-brain holds older than
        brain_hold.HOLD_AGE that Loom set (brain_hold.setter), oldest first
        (_lift_hold; _lift_triage_hold for a triage issue, loom#1884). A hold
        a person set, or one whose setter is unknown, is left and counted.
        Each repo's counts (brain_hold.counts) come back;
        with write False nothing is written and the LOOM count says how many
        holds a run could resolve. A hold that errors still uses its turn,
        so a run never writes more than `limit` times however it ends."""
        report: Dict[str, Dict[str, int]] = {}
        loom = brain_hold.loom_logins(self.trusted)
        due: List[Tuple[float, str, Dict[str, Any], brain_hold.Setter, bool]] = []
        for repo in self.repos:
            counts = report[repo] = brain_hold.counts()
            try:
                by_number = {int(i["number"]): i for i in self._tickets(repo).values()}
            except RateLimited:
                raise
            except GitHubError as err:
                _say("could not read the held tickets of %s: %s" % (repo, err))
                continue
            try:
                for issue in brain_hold.triaged(self.gh, repo):
                    by_number.setdefault(int(issue["number"]), issue)
            except RateLimited:
                raise
            except GitHubError as err:
                _say("could not read the triage issues of %s: %s" % (repo, err))
            held = [i for i in by_number.values() if brain_hold.LABEL in _labels(i)]
            for issue in held:
                number = int(issue["number"])
                try:
                    found = brain_hold.setter(self.gh.paginate(
                        "/repos/%s/issues/%d/events" % (repo, number)), loom)
                except RateLimited:
                    raise
                except GitHubError as err:
                    _say("could not read who held %s#%d: %s" % (repo, number, err))
                    found = brain_hold.Setter(brain_hold.UNKNOWN, "", 0.0)
                age = brain_hold.age(found, issue, self.now)
                if age < brain_hold.HOLD_AGE:
                    continue
                counts["old"] += 1
                counts[found.kind] += 1
                names = _labels(issue)
                triage = labels.in_triage(names)
                if labels.BUILD_WAIT_LABELS.intersection(names):
                    continue
                if triage and labels.waiting_on_person(names):
                    continue
                if found.kind == brain_hold.LOOM:
                    due.append((age, repo, issue, found, triage))
            self._guarded(self._ready_waits, repo, by_number, counts)
        for age, repo, issue, found, triage in sorted(due, key=lambda d: -d[0]):
            if not write or limit <= 0:
                break
            done: List[bool] = []
            lift = self._lift_triage_hold if triage else self._lift_hold
            ok = self._guarded(lift, repo, issue, found, age, done)
            if done and done[0]:
                report[repo]["lifted"] += 1
            if not ok or done[:1] == [True]:
                limit -= 1
        return report

    def _ready_waits(self, repo: str, tickets: Dict[int, Dict[str, Any]],
                     counts: Dict[str, int]) -> None:
        """Count the repo's open lane pull requests approved on their head
        for ready_wait.WAIT_AGE or longer into `counts`: the ones the factory
        should have landed (brain_hold.READY_LAND, the dashboard's fault count,
        which should stay 0) and the ones held for a person or the brain
        (brain_hold.READY_PERSON); bus/ready_wait.py, loom#3534. It reads
        only and merges nothing: a held one waits for its person by design,
        and _escalate_brain_stall asks that person once per head."""
        items = []
        for pr in self._open_pull_requests(repo):
            if not self._is_lane_pr(pr):
                continue
            association = self._association(repo, pr)
            sha = str((pr.get("head") or {}).get("sha") or "")
            if association is None or not sha:
                continue
            items.append((pr, tickets.get(association[1]), self._check_runs(repo, sha)))
        found = ready_wait.tally(items, self.review_check, self.now)
        counts[brain_hold.READY_LAND] = found[ready_wait.LAND]
        counts[brain_hold.READY_PERSON] = found[ready_wait.PERSON]

    def _lift_triage_hold(self, repo: str, issue: Dict[str, Any], found: brain_hold.Setter,
                          _age: float, done: List[bool]) -> None:
        """Send a day-old triage hold to a person, with one ask."""
        number = int(issue["number"])
        issue = self.gh.rest("GET", "/repos/%s/issues/%d" % (repo, number)).data or {}
        names = _labels(issue)
        required = {brain_hold.TRIAGE_LABEL, brain_hold.LABEL}
        if (issue.get("state") != "open" or not required.issubset(names)
                or "loom:ticket" in names or labels.waiting_on_person(names)
                or any(name.startswith("blocked:") for name in names)):
            return
        if self._person_hold_settled(repo, issue):
            return
        comments = brain.trusted_comments(self.gh.paginate("/repos/%s/issues/%d/comments" % (repo, number)),
                                           sorted(status.logins(self.gh, self.trusted)))
        prior = next((c for c in comments if brain_hold.TRIAGE_ASK_MARKER
                      in str(c.get("body") or "").splitlines()), None)
        # If the label write failed, finish the same move. A later hold on
        # an issue someone returned to triage does not repeat the handoff.
        if prior is not None and _ts(prior.get("created_at")) < found.at:
            return
        if prior is None:
            ask = brain_hold.triage_ask(comments, found.at)
            brain._check_written_text(ask)
            notify.post(self.gh, repo, number, ask, notify.ASK)
        self._relabel(repo, issue, [name for name in names if name not in required] + [NEEDS_HUMAN])
        done.append(True)

    def _lift_hold(self, repo: str, issue: Dict[str, Any], found: brain_hold.Setter,
                   age: float, done: List[bool]) -> None:
        """Resolve one hold Loom set: a loom:pr ticket whose pull request
        fails only the plan check on its body has the body rebuilt
        (_hold_repair) and the hold lifted; any other ticket goes to the
        hand-off pool (_hold_hand_off). One event on the ticket's status
        comment either way, naming why it was held. Appends True when it
        resolved the hold, False when it waits (checks still running, or a
        rebuilt body the plan check has not read yet)."""
        comments = self._comments(repo, int(issue["number"]))
        why = brain_hold.reason(comments, found.at, _state(issue))
        hours = age / 3600
        if _state(issue) == "pr":
            repaired = self._hold_repair(repo, issue, comments,
                                         brain_hold.repair_note(found, hours, why))
            if repaired is None:
                done.append(False)
                return
            if repaired:
                self.gh.rest("DELETE", "/repos/%s/issues/%d/labels/%s"
                             % (repo, int(issue["number"]), brain_hold.LABEL), ok=(404,))
                issue["labels"] = [{"name": x} for x in _labels(issue) if x != brain_hold.LABEL]
                _say("lifted %s#%d's needs-brain hold: its body was rebuilt for %s"
                     % (repo, int(issue["number"]), self.plan_check))
                done.append(True)
                return
        self._hold_hand_off(repo, issue, brain_hold.handoff_note(found, hours, why, HANDOFF_LABEL))
        done.append(True)

    def _open_lane_pull(self, repo: str, ticket: int) -> Optional[Dict[str, Any]]:
        """The ticket's open trusted lane pull request, from one read of the
        repo's open pull requests a pass; None when it has none."""
        for pr in self._open_pull_requests(repo):
            if self._trusted(pr) and self._is_lane_pr(pr):
                association = self._association(repo, pr)
                if association and association[1] == ticket:
                    return pr
        return None

    def _escalate_brain_stall(self, repo: str, issue: Dict[str, Any]) -> None:
        """Send a ticket with an open lane pull request that has carried
        needs-brain for brain_hold.STALL_AGE to a person (loom#1250): loom:human
        and one comment naming the pull request and the ask. The comment ends
        with the head commit it was posted for, so later passes post nothing
        more for that head and a new head may ask once more."""
        number = int(issue["number"])
        pr = self._open_lane_pull(repo, number)
        if pr is None:
            return
        loom = brain_hold.loom_logins(self.trusted)
        found = brain_hold.setter(self.gh.paginate("/repos/%s/issues/%d/events" % (repo, number)), loom)
        if not found.at or self.now - found.at < brain_hold.STALL_AGE:
            return
        sha = str((pr.get("head") or {}).get("sha") or "")
        key = brain_hold.STALL_MARKER % sha
        if not sha or any(key in str(c.get("body") or "") for c in self._comments(repo, number)):
            return
        if self._person_hold_settled(repo, issue):
            return
        notify.post(self.gh, repo, number, brain_hold.stall_ask(
            repo, number, int(pr["number"]), sha, (self.now - found.at) / 3600), notify.ASK)
        if not needs_human(_labels(issue)):
            self.gh.rest("POST", "/repos/%s/issues/%d/labels" % (repo, number),
                         {"labels": ["loom:human"]})
        self.actions += 1
        _say("sent %s#%d to a person: its pull request #%s waited on the brain"
             % (repo, number, pr["number"]))

    def _hold_repair(self, repo: str, issue: Dict[str, Any], comments: Sequence[Dict[str, Any]],
                     note: str) -> Optional[bool]:
        """For a held loom:pr ticket: True when its pull request's body was
        rebuilt from the ticket (bus/pr_repair.py, as _repair_plan_body) or
        was rebuilt on this head and now passes every check; None while its
        checks run or a rebuilt body waits for the plan check to read it
        (REVIEW_GRACE); False otherwise: no lane pull request, another
        failing check, or a body the ticket cannot fill."""
        ticket = int(issue["number"])
        pr = self._open_lane_pull(repo, ticket)
        if pr is None:
            return False
        number = int(pr["number"])
        full = self.gh.rest("GET", "/repos/%s/pulls/%d" % (repo, number)).data or {}
        sha = str((full.get("head") or {}).get("sha") or "")
        if not sha:
            return False
        runs = self._runs[sha] = self._check_runs(repo, sha)
        if any(r.get("status") != "completed" for r in runs):
            return None
        failing = [str(r.get("name") or "") for r in runs if r.get("conclusion") not in GREEN]
        marker = PLAN_REPAIR_MARKER % sha
        repaired_at = max((_ts(c.get("created_at")) for c in comments
                           if marker in str(c.get("body") or "")), default=0.0)
        if repaired_at:
            return self._repaired_before(repo, ticket, failing, repaired_at, note)
        if failing != [self.plan_check]:
            return False
        found = self._plan_found(repo, number, full, issue)
        if found is None or not found["changed"]:
            return False
        self._apply_plan_body(repo, number, issue, found, marker, also=note)
        self._lift_plan_hold(repo, number, issue, comments)
        return True

    def _repaired_before(self, repo: str, ticket: int, failing: Sequence[str],
                         repaired_at: float, note: str) -> Optional[bool]:
        """_hold_repair for a body already rebuilt on this head: True (with
        the note) once every check passes, None while the plan check may not
        have read it yet (REVIEW_GRACE), else False."""
        if not failing:
            self._status_note(repo, ticket, note)
            return True
        if list(failing) == [self.plan_check] and self.now - repaired_at <= REVIEW_GRACE:
            return None
        return False

    def _hold_hand_off(self, repo: str, issue: Dict[str, Any], note: str) -> None:
        """Put a held ticket in the hand-off pool (HANDOFF_LABEL) without
        needs-brain, out of its goal's in-flight count (brain._in_flight): a
        queued or briefed ticket goes back to queued with no lane, as
        _hand_off does; a running, pr or failed one is left loom:failed, as
        the station's stopped fix rounds are; any other state keeps its
        state. One note on its status comment, edited in place."""
        number, state, old = int(issue["number"]), _state(issue), _lane(issue)
        names = _labels(issue)
        if state in ("queued", "briefed"):
            kept = [x for x in brain._moved_labels(names, "queued", None)
                    if not x.startswith("lane:")]
        elif state in ("running", "pr", "failed"):
            kept = brain._moved_labels(names, "failed", None)
        else:
            kept = [x for x in names if x != brain_hold.LABEL]
        kept = list(dict.fromkeys(kept + [HANDOFF_LABEL]))
        self._relabel(repo, issue, kept)
        if old and "lane:" + old not in kept:
            self.load[old] = self.load.get(old, 0) - 1
        self._status_note(repo, number, note)
        _say("handed off %s#%d: its needs-brain hold went unanswered past %d hours"
             % (repo, number, brain_hold.HOLD_AGE // 3600))

    def lane_for(self, repo: str) -> Optional[str]:
        """The first free lane by cost the repo may use (lanes_for), else its
        least-loaded lane that is up and not at a limit; None when it has
        none. count_load first."""
        lanes = lanes_for(self._is_private(repo))
        free = next((x for x in lanes if self._free(x)), None)
        if free is not None:
            return free
        up = [x for x in lanes if self._takes_work(x)]
        return pick_lane(up, self.load) if up else None

    # -- the pass --------------------------------------------------------
    def run(self) -> None:
        tickets = {repo: self._tickets(repo) for repo in self.repos}
        self.count_load(tickets)
        before = _placements(tickets)
        for repo in self.repos:
            self._repo_pass(repo, tickets[repo])
            # Outside _repo_pass: its MAX_ACTIONS return must not skip this.
            self._guarded(lambda r, _: self._rereview_degraded(r), repo, {})
        self._no_lane_moves(tickets, before)

    def _repo_pass(self, repo: str, tickets: Dict[int, Dict[str, Any]]) -> None:
        # Check results can recover on the same SHA between passes.
        self._overlap_health.clear()
        self._overlap_unknown.clear()
        # GitHub.paginate asks for 100 a page and follows every page.
        all_prs = [p for p in self.gh.paginate("/repos/%s/pulls?state=open" % repo)
                   if isinstance(p, dict)]
        self._guarded(lambda r, _: self._settle_answers(r), repo, {})
        closed_numbers = self._close_superseded_prs(repo, all_prs, tickets)
        prs = [p for p in all_prs if self._trusted(p) and int(p.get("number") or 0) not in closed_numbers]
        linked = {a[1]: pr for pr in prs for a in [self._association(repo, pr)] if a}
        # Read first, so an expired lock comes off even when nothing lands.
        self._guarded(lambda r, _: self._lock(r, prs), repo, {})
        for pr in landing_order(prs, tickets, linked):
            if self.actions >= MAX_ACTIONS:
                return
            self._guarded(self.pull_request, repo, pr, tickets)
        self._guarded(lambda r, _: self._hygiene(r, prs, tickets), repo, {})
        self._guarded(lambda r, _: self._close_unmerged_follow_ups(r), repo, {})
        for issue in list(tickets.values()):
            if brain_hold.LABEL in _labels(issue):
                self._guarded(self._escalate_brain_stall, repo, issue)
        steps = {"failed": lambda r, i: self.failed(r, i, linked), "briefed": self.briefed,
                 "running": self.running, "merged": self.settle_merged,
                 "shipped": self.settle_merged, "verified": self.settle_merged}
        for issue in list(tickets.values()):
            state = _state(issue)
            step = steps.get(state)
            if self.actions >= MAX_ACTIONS:
                return
            names = _labels(issue)
            if state in ("briefed", "running", "failed") and labels.BUILD_WAIT_LABELS.intersection(names):
                continue
            if HANDOFF_LABEL in names and state in (
                    "queued", "briefed", "running", "failed"):
                continue  # the second operator's session has it (docs/BRAIN.md)
            if person_claim(issue) and state in ("briefed", "failed"):
                # A person claimed it (loom#2003): no rung move, no stall
                # move, no runaway hold on work no lane will take.
                continue
            if step is not None:
                self._guarded(step, repo, issue)

    @staticmethod
    def _guarded(step: Callable[..., None], repo: str, item: Dict[str, Any], *rest: Any) -> bool:
        """Log item failures and return False. A rate limit or outage stops the pass."""
        try:
            step(repo, item, *rest)
        except RateLimited:
            raise
        except (GitHubError, ValueError, KeyError, TypeError) as err:
            _say("%s on %s#%s failed: %s" % (getattr(step, "__name__", "step"), repo,
                                             item.get("number"), err))
            return False
        return True


def due(state_dir: str, now: float) -> bool:
    """True at most every FACTORY_CHECK seconds; records the run."""
    path = os.path.join(state_dir, "factory.json")
    try:
        with open(path) as fh:
            last = float(json.load(fh).get("ran", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        last = 0.0
    # A small negative age (the clock stepped back) still waits; a stored time
    # far in the future (a clock that was wrong) is ignored, so the factory
    # is never shut out until that time comes round.
    if -FACTORY_CHECK < now - last < FACTORY_CHECK:
        return False
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"ran": now}, fh)
    os.replace(tmp, path)
    return True


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["credit-slots"]:
        print("\n".join(SHARED_CREDIT))
    else:
        sys.exit("usage: python3 -m bus.factory credit-slots")
