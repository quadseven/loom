# Brief format

Briefs are markdown files dropped into `briefs/<lane>/`, one per ticket. The
lane runner reads the fields and sections shown below to prepare the work and
open a pull request.

`Repo` must use `owner/name` form, and its owner must be listed in the
runner's space-separated `LOOM_REPO_OWNERS` setting. `Branch` must start with
`loom/` and contain only letters, numbers, dots, underscores, hyphens, and
slashes after the prefix. `Base` is optional; when present, it names the
branch to start from and the pull request target. `Model` is optional; without
it the runner uses the lane default (`LOOM_CODEX_MODEL` or
`LOOM_CLAUDE_MODEL`). Every run passes its model to the CLI explicitly, and the
pull request footer names the lane and the model. A model from the other
lane's family is refused.

A ticket's `Model:` line is either a hard pin or a default. A hard pin binds
however long the ticket waits: the ticket carries `class:sensitive` or
`tier:security`. Any other pin is a default, whoever opened the ticket (agent
sessions post as the person account, and every lane may try every ticket,
loom#3550, loom#3592): a queued ticket whose pinned model has had no free
lane for `LOOM_PIN_FALLBACK_MINUTES` (default 30, `0` turns it off) takes
the first free lane by cost with that lane's own model, and loses the line
(docs/BRAIN.md, Tickets no lane takes). A pin the model ladder wrote when it
climbed waits for its rung instead (loom#3191).

When a ticket body says `Builds on #N`, briefing reads open pull request N and
uses its head branch as `Base` only for a trusted, non-draft lane pull request
whose head belongs to the same repository. The case-insensitive declaration
must occupy the whole line. The runner starts from that branch and targets it
when opening the lane pull request.

`Repairs incident: #7` names an open base-check factory incident in the
factory repository. `bus.brain brief --repairs-incident 7` writes this
header, and the station preserves it in the lane brief. The runner verifies
that the incident belongs to the same repository (using its opaque alias
for a private repository). Only then can a clean, red baseline admit the
repair agent. Environment failures and interrupted or timed-out checks
still hold the run. The baseline remains recorded as red; final validation
must pass before any pull request opens. Closed, missing, unreadable or
unrelated incidents grant no exception.

`Fix-PR` is optional and written only by the station: it names the open pull
request already on `Branch`. The runner then clones that branch instead of
creating it, runs the agent with the brief and its closing `## Fix` section,
pushes onto the branch fast-forward only, and comments on the pull request
instead of opening one. If the pull request is no longer open, the brief is
parked.

`Deliverable: answer` marks a diagnosis ticket whose result is text. The agent
writes `.loom/answer.md`; the runner validates and posts it as one ticket
comment, then labels the ticket `loom:answered` for the brain to review. It
does not push a branch or open a pull request. Without this header, a run
still needs to produce a commit. An answer brief with no issue number (from
`Issue:` or the ticket name) is parked too.

`Deliverable: verify` is written only by the station (a ticket cannot ask for
it) and hands a lane one shipped ticket to verify. The agent changes no code
and writes `verify.json`; the runner copies it to the lane's log folder, moves
the brief to `done/`, and opens no pull request (docs/LANES.md, "Verify runs").

`Deliverable: review` is written only by the station (a ticket cannot ask for
it) and hands a lane one pull request to review for the station's review
sweep. The agent changes no code and writes
`review.json`; the runner copies it to the lane's log folder, moves the
brief to `done/`, and opens no pull request (docs/LANES.md, "The review
sweep").

`Deliverable: base-check` is written only by the station (a ticket cannot ask
for it) for a repo an open base-check incident holds. The runner runs setup
and the base check on the default branch, runs no agent, and opens no pull
request: a pass closes the incident and moves the brief to `done/`, a fail
updates the incident and parks the brief (docs/LANES.md). Any `Deliverable:`
value other than `answer`, `verify`, `review` or `base-check` parks the brief.

`Budget:` caps one run: `Budget: 45m 40f` is at most 45 minutes of agent time
and 40 page reads through the fetch broker (docs/BUSINESS-MODE.md, section
15). The runner lowers its agent timeout to the minutes, gives the fetch
broker the fetch budget, and a run that reaches either parks as a work
failure naming the budget. The station writes it on a business repo's briefs
(45m 40f by default), and a ticket may carry its own. A malformed value is
refused like any other bad header.

The ticket's `Not before:`, `After:`, `Priority:` and `Foundational:` lines
decide when and in what order the station claims it (docs/BRAIN.md); they
stay on the ticket and are not written into the brief.

`Foundational: yes` marks an epic child that its siblings build on.
`bus.brain brief --foundational` writes it in the ticket's header block; any
other value is refused. At the same priority, a ticket that blocks more open issues
goes first, then a `Foundational: yes` ticket, then the oldest.

A new build ticket names the test that proves it. At least one acceptance box
names a test file path (`tests/test_totals.py`), a command that runs tests in
CI or a throwaway environment (`go test ./internal/ledger/...`), or a test
that fails without the change. Proof is that test, run at build time, not an
observation of the live system after the fact (owner ruling of 2026-11-19).
`bus.brain brief` and the rewrite refuse a body whose boxes name none, so it
goes back to its writer before it is filed. Answer tickets and tickets
already on the board are exempt. A ticket eligible for the buildable
deliverable below can use its required regression test when `## What`
declares a `Proof:` request.

Both write the marker `<!-- loom:test-named -->` into the body of the ticket
they file. A ticket that reaches the board another way (a person puts the
ticket label on a hand-written issue) carries no marker: when it was created
at or after 2026-11-28T00:00:00Z and none of its boxes names a test, it gets
no lane. The station's claim, the factory's queue and a lane's own claim
share one reading (`bus/brief_check.py` `hand_filed_verdict`), and the ticket
gains `needs-brain` and one note naming the missing box. The cutoff is the
ticket's own creation time, so a ticket created before it is never held by
this rule, whatever it contains. A regression or revert ticket is exempt,
and so is a ticket Loom files from a template of its own (a validation
contract, an adopted pull request, criteria a lane left unbuilt), which
carries the marker too. The marker is words in the body and is trusted only
as far as the body is: the station's trust rules (docs/BRAIN.md, Trust)
check the body's author and last editor before any lane sees the ticket.

A `Live:` box can name a read-only check Loom can run by itself. Examples
include an `https://` URL, a `gh api <path>` read, a read-only `kubectl get
...` or `kubectl rollout status ...`, a `log:<source>` or `sql:` step for the
repo's adapter, a `SELECT`, or a quoted log string with a time window
("within 24 hours"). A quoted log string needs a time window.
A `Live:` box without a runnable check is allowed when a standalone `Proof:`
line under `## What` requests a throwaway-environment check that answers it.
The one templated Live box of a health or friction intake ticket is proved
by the station's own absence tracking.

When the criteria are all live or include only one generic test-or-row box
alongside the live boxes, the build brief asks for the fix, a regression test,
and a request to the repository's proof pipeline.

Right after the ticket body, a build brief carries a `## Proof checks`
section: each acceptance criterion restated as the check that proves it
(the lane's pull request ticking it, the station's verify run observing it
live, or the operator's own hand, by the criterion's kind). The pull
request body answers criterion by criterion. For the buildable deliverable
above, every live box stays unticked with `not built: checked after merge`.

After the ticket body, a station brief carries two sections when they have
anything to say. `## Operator notes` quotes the ticket's newest five comments
by the operator's own logins and trusted briefers (never a `[bot]` login, a
factory marker comment or a claim line), oldest first, each clipped to 1500
characters, every line prefixed `> `. `## Linked pull requests` lists the
pull requests, in any repo, that reference the ticket on its timeline, merged
or open, one `owner/name#N, merged YYYY-MM-DD: title` line each. The lane is
told a note outranks the ticket where they disagree. Before building, the
lane checks the ticket's premise in the current code. If the issue is absent
or already fixed, it writes a no-change Intent summary citing what it read.

The agent edits files in the checked-out repository and leaves the result on
the requested branch. The runner commits any remaining changes, pushes that
branch, and opens the pull request. Lanes never merge pull requests.

```markdown
# Brief: T0001-<slug>

Repo: <owner/name>
Branch: loom/T0001-<slug>
Base: <target branch, optional>
Model: <model id, optional>
Deliverable: answer (optional; the station also writes verify, review and base-check; any other value parks the brief)

# T0001: <short title>

## Why
<why this change is needed>

## What
<what to change>

## Acceptance criteria
- [ ] <observable result>

## Size
<XS, S, M, or L>

## Out of scope
- <work this brief does not include>

## Operator steps before merge
<optional: steps a person takes before the change deploys, or none>

## Definition of done
- [ ] Acceptance criteria are met
- [ ] Changes are left on the requested branch for the runner
- [ ] Never merge, never close issues or PRs, never push to another branch
- [ ] No personal names, hostnames, domains, IPs, or local paths; ASCII only
- [ ] Write American English spelling: enroll, color, behavior, canceled, organize, not enrol, colour, behaviour, cancelled, organise.
```

The `# T0001: <short title>` heading becomes the pull request title; without
it the title is the ticket id.

When you have a diff estimate, put a line such as `Estimated diff: 650 lines`
after the size letter. Loom asks the brain to split a brief when its estimate
exceeds 800 lines or its What or acceptance criteria span multiple platforms.
File the slices separately and use `After:` to name their dependencies.

The runner uses the `Why`, `What`, `Acceptance criteria`, `Size`, `Out of
scope` and `Operator steps before merge` sections when it builds the pull
request body. Keep these headings exactly as written; the one exception is
the criteria, which the runner also reads under `## Acceptance` and in any
case. A build ticket with no criteria under either heading is not
dispatchable: the station holds it for the brain before any brief is
written, since no criterion could be restated as the check that proves it
(bus/brief_check.py); the runner still parks such a brief as a work
failure before the agent runs, as the backstop for briefs it is handed
any other way, since its pull request body could not pass the review bot's
plan check. The body carries the standard Acceptance criteria bullets when
the ticket states fewer than the three that check wants, so a ticket with
one criterion still opens a body the check accepts. A brief whose change
needs a person first (a data migration, a cutover, a VM resize) names those
steps in `Operator steps before merge`: the pull request is then held for
the operator instead of merging (docs/BRAIN.md, Operator holds).
