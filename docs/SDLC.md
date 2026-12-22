# Software Development Life Cycle

This document describes the 8-stage Software Development Life Cycle (SDLC) of the quadseven/loom system - how a change moves from ticket to verified - including stage-specific code paths and labels.

## Stages

### brief

The `brief` stage is where a new ticket enters the system. The brain reads the issue and creates a work brief, then transitions it to `loom:briefed` state.

**Code involved:**
- `bus/brain.py` - `brief` function handles brief creation
- `bus/station.py` - polls for `loom:briefed` tickets and hands them to lanes
- `bus/labels.py` - defines the `loom:briefed` label

A brief includes the ticket's acceptance criteria, context, and any pre-specified constraints. Once brief is complete, the ticket is labeled `loom:briefed` and becomes eligible for lane assignment.

### run

The `run` stage assigns the brief to a lane (e.g., `spark`, `claude`, `codex`) via `bus/station.py`. The lane repository clones the repo, executes the brief, and attempts to make a commit.

**Code involved:**
- `bus/station.py` - claims `loom:briefed` tickets, runs lane scripts (`lanes/run_lane.sh`)
- `bus/handoff.py` - logs defer/done markers for stage transitions
- `bus/metrics.py` - records run duration and outcomes

If the lane succeeds, the branch is pushed and the ticket moves to `loom:pr`. If it fails, the ticket may be retried or moved to `loom:failed`.

### PR

The `PR` stage starts when a lane runner (`lanes/run_lane.sh`) pushes a branch and opens a pull request; the station then moves the ticket to `loom:pr`.

**Code involved:**
- `lanes/run_lane.sh` - lane runner pushes the branch and opens the pull request
- `bus/station.py` - reports lane outcomes and reconciles `loom:pr` ticket state
- `bus/factory.py` - `Factory.pull_request` tracks PR state transitions and checks merge readiness
- `bus/handoff.py` - logs `merge` stage handoff with revision reference

The PR carries the fix and links back to the original ticket. Once created, the ticket enters the `review` stage.

### review

The `review` stage involves automated and/or human review of the pull request. The brain, station, and factory monitor review threads, reply to findings, and send failing PRs back to a lane for fix rounds.

**Code involved:**
- `bus/brain.py` - `trusted_review_threads`, `reply_to_review`, and `fix` inspect trusted review threads, post replies, and send a PR back for a fix round
- `bus/factory.py` - `trusted_threads`, `answered_threads`, and `review_again` track open review threads and ask the review bot to judge an answered thread (`/grug improve` trigger)
- `bus/station.py` - `Station.hand_back` and `Station.run_factory` return PRs with failed checks or open findings and drive the factory pass
- `bus/handoff.py` - logs `merge` stage handoff before moving to `merge`

The review stage ends when all review comments are addressed and the PR is approved.

### merge

The `merge` stage is when the approved PR is squash-merged into the default branch. The brain's `merge` function orchestrates this.

**Code involved:**
- `bus/brain.py` - `merge` function executes the merge
- `bus/labels.py` - sets `loom:merged` label
- `bus/handoff.py` - logs `after merge` stage completion

After merge, the ticket transitions to `after merge` stage.

### after merge

The `after merge` stage watches the default branch and post-merge deploy signals to confirm the merge did not break CI or rollout.

**Code involved:**
- `bus/revert.py` - `Reverts` and `bisect` watch default branch CI and file a revert ticket when a lane merge turns it red
- `bus/deploy_watch.py` - `Watch` monitors post-merge deploy signals and opens a revert on a failed deploy
- `bus/station.py` - `Station.watch_default_branches` and `Station.watch_deploys` run post-merge CI and deploy-watch passes
- `bus/handoff.py` - logs `deploy` stage handoff

If default branch CI or a watched deploy turns red, the merge is reverted per the system's deploy health vigilance.

### deploy

The `deploy` stage rolls the merged change out to the target environment and moves the ticket from `loom:merged` to `loom:shipped`.

**Code involved:**
- `bus/station.py` - `Station.ship_deployed`, `Station.ship_merged`, and `Station.ship_workflows` move merged tickets to `loom:shipped` once deployed
- `bus/deploy_watch.py` - `Watch` and `outcome` track deploy workflow and live signals after auto-merge
- `bus/proof.py` - defines the proof record checked before verification and closure

The deploy stage ends when the change is live in the target environment.

### verify

The `verify` stage confirms the change meets acceptance criteria in production. The brain and station check live criteria, record proof (runtime metrics, logs, or docs revision), and post it on the ticket before closing.

**Code involved:**
- `bus/brain.py` - `verify_due`, `audit_proof`, and `close` list shipped tickets due for verification, audit proofs, and close verified tickets
- `bus/proof.py` - `check` and `render` validate the proof record and format the `<!-- loom:proof v1 -->` comment
- `bus/criteria_gate.py` - `run` and `unverified` execute runnable live checks and track acceptance criteria still needing evidence
- `bus/labels.py` - defines the `loom:verified` label

Once verified, the ticket is closed and marked `loom:verified`. If verification fails, the ticket re-enters the lifecycle.

## Principles

A live principle names the module that carries it. A planned one is not in the tree
yet and cites the open ticket that tracks it.

### Live principles

- **No merge queue or global lock**: each change proceeds independently; `bus/factory.py` merges a lane pull request on its own once it is green and its review-bot threads are answered, so lane order rather than a queue sets priority.
- **One change class per lane pull request**, written into the Intent section the runner opens: `bus/change_class.py` classifies the changed files as sensitive, logic, tests or docs (#227).
- **Merge rules follow the change class**: `bus/factory.py` lands a docs or tests pull request on checks and a review pass alone, and marks a sensitive one `needs-brain` for the brain instead (#228).
- **Who merges follows the risk tier**: `bus/merge_tier.py` gives each lane pull request a tier (docs-tests, app-code, deploy-config, security, cross-repo); Loom merges only `LOOM_AUTO_MERGE_TIERS` on its own, with a successful review, no open bad-work finding and under hourly caps, and holds the rest for the operator (#1502).
- **A pull request stack lands bottom-up**: `bus/factory.py` orders each open base pull request before its upper members, even when priority or age would otherwise put an upper member first.
- **Overlapping lane pull requests wait for the older build**: `bus/factory.py` compares same-base hunks when a pull request opens and holds the newer ticket with the older pull request number in its status. Before dispatching an existing-PR fix round, `bus/station.py` rechecks that canonical overlap-owned hold against the named peer and current hunks; ordinary review-fix waits remain dispatchable. Only trusted, non-draft, same-repository lane pulls with a ticket in the PR state count. An unhealthy peer stops blocking after the existing six-hour `STUCK_AGE` window, measured from a failed current-head check or the stable head commit for a conflict. Missing or future check clocks fall back to the head commit; if both clocks are unreadable, the wait explicitly reports that no expiry was inferred. A closed, landed or expired peer releases this overlap wait without removing unrelated wait labels.
- **The default branch is judged after every merge**: CI runs on it, and a red it did not see coming is bisected back to the merge that caused it; `bus/revert.py` files that revert as a ticket, which lands before other work (#229).
- **An auto-merge is watched after deploy, and a failed deploy is reverted**: `bus/deploy_watch.py` reads one deploy outcome per merge for `LOOM_POST_MERGE_WATCH` minutes (a repo's `.loom/deploy-signal` workflow and its Rollout titles, and the ticket's live check), opens a revert of a failed one, merges it only through the `loom:revert` path, and pages the operator (#1503).
- **A stale brief never reaches a build lane, and a health ticket names its cause**. `bus/brief_check.py` sends stale briefs and health tickets with missing causes to the brain. A cited merge predating a body edit is context for the new brief. `bus/operator_hold.py` holds a lane change to the health read or a threshold (#1504).
- **Each lane and model keeps a scorecard, and a lane that ships bad work is demoted**: `bus/scorecard.py` records review outcomes, send-backs, merges, reverts, failed deploys and audit verdicts per lane and model, and a lane whose bad outcomes reach `LOOM_LANE_DEMOTE_AT` and `LOOM_LANE_DEMOTE_RATE` of its pull requests in the window takes no build ticket until the operator clears it (#1505).
- **A blind settled difficulty is kept beside the brief's guess**: after a lane pull request merges, `bus/difficulty.py` scores its difficulty from the merged diff, fix rounds and review findings without reading the ticket's `Difficulty:` line, and the lane status comment shows agreement and bias per lane, model and kind over the last 14 days (#1778).
- **Review rounds measure revision cost, not routing**: `bus/scorecard.py` merged lane records also keep `rounds` and `score`. Each distinct head with a completed, substantive failed Elder check counts once; repeated checks on that head do not add rounds. Neutral, canceled, timed-out and degraded reviewer results do not count. A successful Elder check with a bot changes-requested review does not count as a failed head. Each distinct human changes-requested review adds one. The numeric difficulty is easy=1, medium=2, hard=3; the score subtracts rounds and floors at zero. The 14-day difficulty table reports total rounds and mean score per lane, model and kind using only successfully read review histories. Failed reads stay unknown (`-`) and are retried, including existing settled records. Full commit, review, and check pagination keeps large histories in the metric; rate limits or read failures leave no partial score. This metric does not change routing or demotion (#1846).
- **A goal home's `Trunk:` line names the branch its briefs and pull requests target**: `bus/brain.py` reads the line, targets it, and warns when work is headed somewhere else (#230).
- **One watcher per component log**: `bus/watch.py` reduces the lines a log gained into signatures and files one ticket per new repeated error (#231). An agent's sandbox refusal is counted on its run, not signed, and files one standing issue per lane, tool and denied path only when it hurt a run or keeps coming back (#1265).
- **The factory checks its own invariants**: `bus/invariants.py` reads what the station already has each pass and files one `loom:invariant` issue per breach on the factory's goal home, reopening it when a fixed breach comes back (#320); the kinds that restate visible state (stalled lane pull requests, failed plan checks, epic shape) are one tracking issue per kind and repo, its list edited in place (#2099).
- **A CI job a lane's validation never ran is a validation gap, not only a fix round**: `bus/ci_gap.py` maps a lane pull request's failing CI job to its workflow command, files one issue per repo per gap naming the line to add to `.loom/validation.conf`, tells the fix round to run the command, and counts the first-push CI red rate per repo for `bus.brain status`; a contract's `affected:` command runs the path-scoped suites on the changed files before the push, and a fix round's comment names the failing tests and a regenerate command first (#1773).
- **A leak-scan failure in a lane pull request's text is repaired in the text**: `bus/factory.py` rewrites each flagged line of the title and body instead of sending the change back as code (#232).
- **Stage handoff journaling**: `bus/journal.py` writes the goal journal and `bus/handoff.py` reads its defer and done markers, so a peer finishes stage work a stopped brain left behind (#103).
- **A failed lane run retries on another lane, and a lane at its provider limit stops taking work**: `bus/station.py` counts the retry lines on the ticket, caps them at `LOOM_RETRY_MAX`, and moves the ticket to the next lane in the brain's order (#112).
- **Deploy health vigilance**: a failed deploy or a 5xx endpoint stops the line; the factory in `bus/` is the one shipper and honors the deploy caps and roll windows on the goal home, and the station's live proof in `bus/` closes a shipped ticket only on live proof. (`dispatch/ship.py` and `dispatch/verify.py` are docstring-only design notes for these roles; they hold no code.)
- **Verify before ship**. A ticket closes only when every acceptance criterion has evidence. With `bus/criteria_gate.py`, the station runs available live checks, routes missing or failed checks to the brain or an existing wait, and asks a person about operator criteria. A tick or a verify lane's word is never evidence (#1501).
- **Proof-based closure**: a ticket closes on a proof record checked against its own acceptance criteria; `bus/proof.py` checks the record and `bus/brain.py` posts the `<!-- loom:proof v1 -->` comment before closing.

### Planned principles

- **A ticket nobody claimed moves to another lane and never climbs the ladder** (#259).
- **Escalation counts only work failures, and a failed pull request create is transient** (#261).
- **The station ships a Loom ticket when it deploys the commit that carries it** (#262).
- **The status and the resume list the shipped tickets due for verification, and the brain spends a share of each hour on them** (#263).
