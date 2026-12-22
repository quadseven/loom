# Loom

Loom keeps an operator's goals moving by turning them into tickets and spreading the work across every subscription, key and local model the operator has, within each one's limits.

Loom runs on Rex. The terms under "The system" are current. A term marked Retired names a part of the launchd factory that stopped on 2026-12-04.

## The system

**Loom**:
The whole system: its stations, brains and lanes, and the code in this repo that they run.
_Avoid_: the fleet, Rex fleet, factory

**Station**:
One Rex server that hosts brains and lanes, such as the operator's own server or a public one.
_Avoid_: pod, Rex, host

**Mastermind**:
The operator's main Claude session; every brain reports to it.
_Avoid_: overseer, main agent

**Brain**:
The agent that leads one area, such as the backlog brain or the security brain: it picks the area's tickets, starts lanes on them, and reports to the mastermind.
_Avoid_: lead, area lead, watcher

**Lane**:
A worker running one engine on one ticket, from claim to pull request.
_Avoid_: crusher, herd worker

**Stone**:
The current ticket of a goal: the one its brain works next.
_Avoid_: next ticket, focus

## Goals and work

Titles and kind labels follow docs/NAMING.md: the label carries the kind, and a title has one leading kind word at most (`Goal:`, `Epic:`, `Map:`).

**Goal**:
A durable outcome the operator wants, defined by a home issue in the project's own repo and labelled `loom:goal`.
_Avoid_: project, mission, objective

**Backlog goal home**:
The goal home that holds a repo's whole backlog, labelled `loom:goal` and `loom:backlog`; triage runs on it every hour.
_Avoid_: backlog issue, Backlog: title

**Goal home**:
The issue in a project repo that states a goal, its success condition and its rules; its children are the goal's epics.
_Avoid_: goal file, GOAL.md

**Epic**:
A finite chunk of work under a goal: an issue labelled `epic` with a done-when, holding at most 15 tickets, closed when its done-when holds. A goal's children are epics, and a goal has at most 6 open at once.
_Avoid_: milestone, project, initiative

**Ticket**:
One scoped unit of work in an epic, an issue in the project's repo with Why, What, Acceptance criteria, Size and Out of scope.
_Avoid_: task, job, story

**Map**:
A wayfinder map: one issue labelled `wayfinder:map` that plans an unclear piece of work as decision tickets, resolved one at a time until the way is clear and the work can be filed as tickets.
_Avoid_: roadmap, plan, spec

**Ticket state**:
Where a ticket stands, carried by the one state label on it: `loom:triage`, `loom:queued`, `loom:briefed`, `loom:running`, `loom:pr`, `loom:failed`, `loom:merged`, `loom:shipped` or `loom:verified`.
_Avoid_: status, label

**Brief**:
A ticket rendered for one lane: everything a worker needs to do it, and nothing else.
_Avoid_: prompt, assignment

## Doing the work

**Factory lane** (Retired):
In the launchd factory, a worker that turned a brief into a pull request with one inference source. The current term is Lane, above.

**Runner**:
The process on the lane machine that takes a lane's briefs one at a time and opens the pull request; the agent inside it never pushes or merges.
_Avoid_: poller, daemon

**Factory station** (Retired):
In the launchd factory, the process on the lane machine that turned briefed tickets into local briefs for the runners and reported each outcome. The current term is Station, above.

**Heartbeat**:
A lane's latest report of whether it can take work right now, and why not.
_Avoid_: status, ping

**Lane status**:
The one issue in this repo labelled `loom:lanes`, whose comment the station keeps current with a table of lane, available and heartbeat time.
_Avoid_: heartbeat, dashboard

**Quota**:
The usage a lane's inference source still allows before its limit, window or credit runs out.
_Avoid_: budget, allowance

**Pace**:
A subscription's used share of its window minus the share of the window elapsed, in percentage points; behind or ahead past `LOOM_PACE_SLACK` (default 10), else on pace.
_Avoid_: burn rate, velocity

**Demotion**:
A lane or model the scorecard benches from build tickets: its bad outcomes in the last `LOOM_LANE_DEMOTE_DAYS` days reach `LOOM_LANE_DEMOTE_AT` (default 3) and are at least `LOOM_LANE_DEMOTE_RATE` (default 0.1) of its pull requests in that window; it lifts when a completed refresh finds either below again.
_Avoid_: ban, disable

**Validation contract**:
A repo's `.loom/validation.conf`: the interpreter, submodules, setup and check its CI uses, which the runner prepares before the agent and runs again on the agent's commit; only a passing check opens the pull request.
_Avoid_: test config, CI file

**Transcript**:
The full record of one agent session on one brief: the brief, the agent's messages and every tool call with its result.
_Avoid_: log, chat history

## Deciding

**Factory brain** (Retired):
In the launchd factory, the single orchestrator the operator talked to. The current terms are Brain and Mastermind, above.

**Tick lock**:
The branch one tick holds while it works, so two ticks never run at once; the commit on it names the holder and when the hold expires, and the tick deletes it when it is done.
_Avoid_: mutex, lease

**Ship**:
Merge a reviewed pull request and roll it out under the project's own rules.
_Avoid_: deploy, release

**Verify**:
Confirm on the live system that a shipped change shows its proof and moved the metric it targets.
_Avoid_: test, check

**Audit**:
The brain re-reading the evidence of a proof a lane's verify run made; a failed audit moves the ticket back to shipped and holds that lane's verify runs for a day.

**Ask block**:
The comment a brain writes on an ask ticket after checking the live facts: a hidden `<!-- loom:ask v1 -->` marker, then `Ask:` (one question), `Recommend:` (the advised answer) and `Why:` (one line); see `docs/ASK_BLOCK.md`.
_Avoid_: ask summary, triage note

**Vetted ask**:
An ask with an ask block by a brain. Only vetted asks are digest items or tag the operator; the others are with the brains, and station, lane and invariant upkeep is vetted only when the block adds `Needs person: yes`.
_Avoid_: approved ask, confirmed ask

**Close reason**:
The plain-English comment `bus/closing.py` posts in the thread before any close or reopen. A close with no reason is refused.

**Close audit**:
A check of what git holds for a ticket's close: each commit the closer cited, whether the default branch carries it, and which merged pull request delivered it. `bus.brain audit-close` prints it; the station reopens an unproven close by anyone else, once per ticket.
_Avoid_: review, recheck

**Journal**:
The comment the brain leaves on a goal's home issue for each tick that changed something (shipped, briefed, waiting, asks and cost), with a five-line report every two hours.
_Avoid_: log, summary

**Workhorse**:
An agent that works a backlog in counted batches and reports by overwriting its own journal issue in place rather than commenting; the brain decides, the workhorse does the counted work.
_Avoid_: batch brain, sweeper

## Tenants

**Tenant**:
A walled-off owner of work and data, such as the operator's own organization or a business; each tenant has its own Loom with its own engines, bots, secrets and state, and no tenant's Loom reads or discusses another's work.
_Avoid_: org, workspace, account, customer

**Surface**:
One place messages reach a tenant's Loom from, such as one Discord server, one Google Chat workspace or one Slack team; every surface belongs to exactly one tenant, and a message from a surface no tenant has registered is refused.
_Avoid_: channel, platform, integration

**Engine**:
An inference backend a tenant's Loom may run models on, such as a subscription, a free provider or owned hardware; each tenant names its own engines and uses no others.
_Avoid_: provider, backend, model

**Bot**:
A named identity inside one tenant that people address on its surfaces, such as the tenant's Loom or a specialist like research; a bot never speaks for another tenant.
_Avoid_: agent, persona, assistant
