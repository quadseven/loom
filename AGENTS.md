# This repository is public

Everything here — code, commit history, issues, pull requests, comments,
review threads, discussions, releases, wiki pages, GitHub Pages content —
is visible to anyone on the internet, forever, including after deletion
(forks, caches, and search-engine indexes outlive an edit or a delete).
Treat every write to this repo, in any surface, as something a stranger
reads the moment you make it.

This file exists because that got violated repeatedly before it was
written down. Real personal names, a real home network's addresses, real
device identifiers, and a live unrotated credential all ended up in public
issue trackers and public git history — not through carelessness in the
code, but through ordinary conversational writing in issues, PR bodies, and
code comments, where the discipline that already existed for the shipped
code was never applied. This file is the fix: the same discipline,
extended to every surface an agent writes to, not just the diff.

## The rule

**Nothing that identifies a specific person, a specific private network,
or a specific credential may appear anywhere in this repository, in any
form, ever.** Not in code. Not in a code comment. Not in an issue body. Not
in a PR description. Not in a commit message. Not in a comment reply. Not
in a test fixture. Not "just this once because it's only in a closed
issue" — closed does not mean hidden, and neither does deleted.

This is broader than "don't commit secrets." A secret scanner catches an
API key. It does not catch a sentence like *"[a real first name]'s home
server, reachable at their usual address, needed a restart"* — nothing
there matches a secret
pattern, and it is exactly the kind of sentence that put a real name, a
real domain, and a real IP into a public tracker tonight. Write for a
stranger from the first word, not just the code.

### Concretely, never write any of the following into this repo, on any surface

- A real personal name — yours, a collaborator's, anyone's. Refer to
  people by role ("the maintainer," "the operator," "a reviewer") the same
  way this file does.
- A real hostname, domain, or subdomain that resolves to a private network
  or a real person's infrastructure (a home VPN suffix, a personal tailnet
  domain, a work-in-progress product's real URL before it's meant to be
  public). Use a placeholder that is visibly fake: `example.com`,
  `your-server.internal`, `<your-domain>`.
- A real IP address on any network you actually operate — home, cloud, or
  otherwise. Use an RFC 5737 documentation range (`192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`) or an obviously fictional one
  (`10.0.0.X` as a *labeled example* is fine; a live address copy-pasted
  from a real `curl`/`dig`/log output is not).
- A real device identifier: a serial number, a MAC address, an IMEI, a
  hardware ID, an account ID, a database GUID tied to a live system.
- A credential of any kind, live or "already rotated" — a key, a token, a
  password, a signing certificate, a webhook URL with a token embedded in
  the path. "It's already been rotated" is not a reason to leave the old
  value visible; redact it anyway, because the *pattern* (which SSM path,
  which naming convention, which provider) is itself information.
- A path that reveals a real local username (`/Users/<name>/...`,
  `C:\Users\<name>\...`) or a real machine's hostname.
- A quote attributed to a specific named person, even an accurate one.
  Paraphrase instead: "the operator decided..." not "Alice said...".
- The name of another private repository, service, or internal system
  that isn't itself meant to be discoverable. Cross-repo references
  belong in the *private* tracker, not migrated wholesale into a public
  one.

### If you are migrating or importing content

Content that already exists elsewhere — an issue being moved from a
private repo, a comment thread being copied in, history being subtree-split
into a new repo — is not exempt from this rule because it was written
before this file existed. **Migration is not a scrub.** Before content
from anywhere else lands in this repo, on any surface, re-read it against
every bullet above and rewrite what fails. If a whole issue's substance is
inseparable from the personal/private detail it's built on, don't migrate
it — summarize the generic problem it represents instead, or leave it out.

Wholesale-copying a private issue tracker into a public one because it was
"faster" is exactly how this happened the first time.

### If you find a violation already in the repo

Fix the current tree, then say plainly in your response that older
issues/PRs/comments/history may still carry it and that this needs a
human decision, not a silent edit-and-move-on. Do not delete or rewrite
someone else's public comment without asking first — you may not always
know why it was worded that way. Editing your own agent-authored content
to remove a violation is always fine and encouraged.

## The other half: this repo must be genuinely reusable

A stranger must be able to clone this repository, supply their **own**
configuration and secrets, and have it work — without reading anything
beyond the README and an example config file to know what to change.

- Every value specific to one deployment (a hostname, an IP, a region, an
  account ID, a device identifier) is a variable, an environment variable,
  or a config file entry — never a literal baked into source, a workflow
  file, or a script.
- Ship a `.env.example` / `config.example.*` alongside any file that reads
  real config, with every key present and an obviously-placeholder value
  (`YOUR_DOMAIN_HERE`, not a real one with the last octet changed).
- If a CI/CD pipeline assumes infrastructure that doesn't ship with the
  repo (a specific runner pool, a specific cloud account, a specific
  private reusable workflow), say so explicitly in the README rather than
  let a stranger discover it as a mysterious failure. "This requires your
  own self-hosted runner and your own AWS account" is an honest
  dependency; a silent reference to `uses: <this-operator>/infra-private/...`
  is not.
- Prefer this repo's own already-public reusable workflows
  (`quadseven/infra-public/...`) over hand-rolled CI where one already
  exists — they're already written to take config as input rather than
  assume it.

## Why this file, not just a smarter secret scanner

A pattern-matching scanner catches shapes: an AWS key, a PEM block, a
32-character hex string. It cannot catch a paragraph of ordinary prose
that happens to name a real person or describe a real network in plain
words — which is where nearly everything this file exists to prevent
actually showed up. Scanners still belong in CI as a backstop for the
shapes they *can* catch; this file is the layer above that, for the judgment
a scanner doesn't have.

<!-- Everything above the next line is synced from quadseven/infra-public and replaced on every sync. Put this repo's own content below it. -->
<!-- repo-specific below -->
<!-- BEGIN fleet-rules (managed by Pulumi): this block is replaced on every provisioning run. Edit below the END line. -->
## Fleet rules

This repo follows the fleet rules. Sessions with the fleet plugin load them; any other engine reads the fleet's `FLEET.md`.

When a pitfall costs a retry or a wrong turn, add one line under `## Pitfalls` below in the same PR, plus a regression test or check where code can catch it. When this file or `README.md` is wrong, stale or missing a needed step (a wrong name, a dead path, a command that fails, a status no longer true), fix it in the same PR and update its "Last checked against the code" date when it has one. File an improvement outside the task as a ticket under the repo's epic.
<!-- END fleet-rules -->


## This repo

Loom is a software factory: it turns goals into tickets, has AI lanes build them, reviews and merges the pull requests, ships them, and checks the result live. It is plain Python 3 on the standard library with shell lane scripts. There is no dependency file or build step, and its only lint is `tests/test_review_lint.py`. The factory has been stopped since 2026-12-04, so today a merge changes nothing that runs (see Deploy).

Layout:

- `bus/`: the station, brain, factory and every gate. `python3 -m bus <command>` is the entry point.
- `dispatch/` holds six docstring-only goal loop design notes (`dispatch.py`, `metrics.py`, `report.py`, `ship.py`, `usage_watch.py`, `verify.py`). Only `dispatcher.py` contains code, and its callers are tests. The running loop lives in `bus/`.
- `dashboard/`: the live view. Run it with `python3 -m dashboard`.
- `lanes/`: the lane runner `run_lane.sh`, the agent sandbox, the Mac installer `mac/install.sh` and the cluster job `k8s/lane_job.py`.
- `station/`: station code moved in from the private deployment repo, which runs it at a pinned commit. Nothing in this repo runs it.
- `tests/`: unittest modules.
- `.loom/`: `validation.conf` (the pre-PR check) and `sensitive-paths`.
- `GLOSSARY.md`: the terms. `docs/`: `SDLC.md` (life cycle), `BRAIN.md` (labels and commands), `LANES.md` (lanes and station), `BRIEF_FORMAT.md` (tickets), `NAMING.md` (titles), `ARCHITECTURE.md`, `DASHBOARD.md`.

Commands:

- Full suite, as `.loom/validation.conf` runs it: `python3 -B .github/unittest_parallel.py --allow-skips`. It takes several minutes.
- One module or test, through the same isolated runner: `python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_merge_tier` (also a file path, or `test_merge_tier.Class.test_name`; repeatable). Never run `python3 -m unittest` directly: it skips the isolated environment, and the runner refuses to start when only the fleet git shim is on PATH.
- Without `--allow-skips` a skip is a failure. That is the required CI form, and it needs macOS with `sandbox-exec`, `ps` and a localhost port.
- Leak check before a push: run `.github/scripts/check_private_leaks.py` from `quadseven/infra-public` with `--text-file <file>` and `--deny-list-ssm` naming the private deny-list. CI here has no deny-list, so only this form catches people's names.

Checks:

| Check | Source | Status |
|---|---|---|
| `unittest` | `test.yml`, macOS, Python 3.13, no skips | Required. The station deploys on it. |
| `Grug - Chief`, `Grug - Elder` | the review bot | Required. |
| `unittest-linux` | `test.yml`, Ubuntu, skips allowed | Not in a ruleset. Cluster lanes hold every ticket when this suite fails on main. |
| leak scan | `check.leak-scan.yml` | Not in a ruleset. Must be green. |
| workflow hygiene | `check.workflow-hygiene.yml`, on `.github/**` | Not in a ruleset. Must be green. |

Rulesets also require a PR, refuse force pushes and branch deletion, and dismiss stale approvals on push. They ask for 0 approvals.

Rules:

- One ticket, one branch, one PR. Lanes never merge. While the factory is stopped, a merge goes through the fleet's gate.
- Merged is not shipped, and shipped is not done.
- Briefs, logs, keys and the local `state/` tree never go to GitHub.
- Keep README.md to the standard sections (Status, Quick start, How to test, How it deploys, Layout, Docs) with a last-checked date; a change that makes it false fixes it in the same PR.
- GitHub text is ASCII and never puts a closing keyword next to an issue number, even to deny it.
- Write American English spelling: enroll, color, behavior, canceled, organize, not enrol, colour, behaviour, cancelled, organise.
- A file in `.loom/sensitive-paths` makes the change `class:sensitive`, which the factory never merges. `dashboard/` is on that list: a screen merges only after the brain has looked at it at phone and desktop widths.
- Workflows and `.loom/` are the security tier (`bus/merge_tier.py`), so they wait for the operator.

Hand-off intake:

- Use the standing queue issue #3873 for routine hand-offs directed to Loom. Keep exactly one open queue issue, labeled `handoff:queue`.
- Add and update queue entries by editing the issue body. Include a concise summary, target repository, needed action, and current state. Do not add routine comments.
- When a normal work ticket exists, move the queue entry to its completed section and continue discussion on that ticket.
- Keep secrets, private network details, and logs out of the queue. Leave the queue open as the standing intake record.

Traps:

- The `Generic` metric in `bus/metrics.py` fails on a game word in any tracked file outside `tests/`, `docs/` and dotfiles, this file included. The words are in `GENERIC_TERMS`. A `Generic: 1 files` failure in `tests/test_bus_metrics.py` (`test_all_nine_pass_on_a_complete_day`) is that, not a flake; it still failed 3 PRs (#3811, #3911, #3917). Run `python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_bus_metrics` after adding a file outside those paths.
- An `owner/name#N` literal in a test fixture fails `tests/test_fixture_ref_literals.py` and the leak scan; it still failed 4 PRs (#3759, #3908, #3909, #3910). Build it in the test: `"%s#%d" % (repo, number)`, and run `python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_fixture_ref_literals` before pushing a test change.
- `tests/test_bus_factory.py` passes stand-ins for `brain.fix`, `brain.move` and `brain.merge`. A factory change that depends on what those accept also needs a test in `tests/test_bus_brain.py` against the real function.
- Lanes run under `/bin/bash` 3.2 on macOS and `bwrap` on Linux. Keep shell in `lanes/` to bash 3.2. A test that needs macOS must skip on Linux.
- `docs/ARCHITECTURE.md` section 3 must list exactly the lanes `run_agent()` runs; `tests/test_architecture_doc.py` enforces it.
- `tests/test_brain_station_complexity.py` caps named functions in `bus/brain.py` and `bus/station.py` at complexity 15.
- Edit `AGENTS.md` only below the repo-specific marker. The text above it is the shared template from `quadseven/infra-public`.

Deploy: nothing deploys while the factory is stopped. The station, its relays and the lanes stood at zero replicas and the scheduled jobs were suspended on 2026-12-26, so never infer from a merge that something is live, and do not wait for a lane or for a `loom:` label to move. When the station runs, `lanes/mac/station.sh` runs every 60 seconds and fast-forwards the station's checkout to the head of main once that head's `unittest` passed, then runs `python3 -m bus station`. A merge is live about a minute after main's CI passes, and the next pass moves its ticket to `loom:shipped`. Local changes in that checkout stop the deploy, so never edit or pull it by hand. `LOOM_DEPLOY=0` turns the deploy off. `lane.yml` runs one lane on an ephemeral runner and takes a dispatch on main only.

## Pitfalls

One line per trap that cost an agent a retry or a wrong turn: the trap, the symptom, the fix. Add a regression test or check where code can catch it.

- A ref to another repo's ticket in a PR body or diff, outside the bare names in `allowed-repo-refs` in `check.leak-scan.yml`: the leak scan fails `[private-issue-ref]` (31 runs on 23 PRs, #3708, #3852, #3985); describe a private tracker's ticket by its shape, and scan the body before posting with the command under Commands (`--text-file pr.md`).
- An `except (GitHubError, OSError)` around a GitHub read, or an `except` that logs and lets the caller report success: Elder raises `silent-exception-swallow` (16 findings on 5 PRs, #3693, #3841, #3891); `RateLimited` is a `GitHubError`, so re-raise it first as `_own_login` in `bus/lane.py` does, and return a failure the caller checks.
- A ticket criterion that no hunk satisfies: Elder raises `intent-mismatch` or `acceptance-criterion-unmet` (13 findings on 6 PRs, #3727, #3758, #3824); map each criterion to a hunk or a test before pushing, and quote any box the diff cannot prove under `## Ticket evidence` with its proof command.
- A new function over cyclomatic 15 or cognitive 25, or code the linter's security and bug rules reject: Elder raises `high-complexity` (11 findings on 8 PRs, #3802, #3812, #3881) or `lint-security` and `lint-bug` (10 findings on 5 PRs, #3727, #3792, #3825); `python3 -m unittest tests.test_review_lint` runs the S,B,ASYNC part over every tracked file in the `unittest` step and fails on any file not in `tests/review_lint_baseline.txt` (the list only shrinks); for complexity too, run Elder's rule set on the changed files before pushing: `git diff --name-only --diff-filter=AM origin/main -- '*.py' | xargs -r uvx --from 'ruff>=0.16,<0.17' ruff check --isolated --output-format concise --select S,B,ASYNC,C901 --ignore S101,B008,S603,S607 --config 'lint.mccabe.max-complexity = 15'`. It scores cyclomatic only, so split a long nested function anyway.
- A deleted test or assertion with no named replacement: Elder raises `weakened-test` (6 findings on 5 PRs, #3735, #3781, #3905); name in the PR body the test that now covers the behavior, or the ticket line that removes it.
- A new function whose only callers are tests: Elder raises `dead-code` (6 findings on 4 PRs, #3763, #3841, #3915); call it from the shipped path in the same PR, or name its entry point in the PR body.
- A test that compares a result with what the fake recorded from the same call: Elder raises `unsourced-test-oracle` (5 findings on 4 PRs, #3850, #3891, #4002); write the expected value from the ticket or the rule.
- A text scrubber with no test that ordinary text survives: Elder raises `sanitizer-missing-negative-test` (4 findings on 3 PRs, #3792, #3850, #4004); add a case asserting plain text comes back unchanged.
- An environment value, setting or file line passed into a shell command or a `grep` pattern unchecked: Elder raises `unvalidated-external-input` (4 findings on 4 PRs, #3753, #3877, #3985); match it against a fixed pattern first, and use `grep -F --` for literal text.

## How work moves here

The factory is stopped, so its state labels reserve nothing: a ticket that still carries `loom:queued`, `loom:briefed`, `loom:running` or `loom:pr` is ordinary work. `needs:human`, `wait:*` and any `claim:*` label still hold. Put `claim:<name>` on a ticket and its PR before you start, and leave the claims of others alone. Leave operator claims alone. A claim expires after 2 hours with no real activity, unless a comment holds it with `waiting: <what> until <time>`, or an open PR the claimer wrote and referenced holds it for up to 7 days. Take over only an expired or plainly dead claim, after reading the holder's comments and open PRs. On stopping, push the work and say what is done, what is next, and the branch and head. `docs/BRAIN.md` says what the labels mean when the station runs.

Two rules for a running station: On a `loom:running` ticket, the station's lane claim uses the operator login from `LOOM_BRIEF_AUTHORS` and the lane works under that claim. A lane run has no network, so lanes skip the claim, Buzz and journal steps here.

**CI and required checks.** Required checks differ per repo, so read them live: `gh api repos/<owner>/<repo>/rules/branches/<default-branch>`. Every repo needs a PR and `Grug - Chief`; some add test jobs; some add `Grug - Elder`. Run each command in `.loom/validation.conf` before pushing, and read the failing workflow file before guessing at a red check.

- Shared workflows come from `quadseven/infra-public`, pinned by full SHA.
- Leak scan: reads the diff and the PR title and body, and a scan that cannot run is red. It has 9 rules: tailnet hosts, tailnet IPs, private-range IPs, server names, node names, user paths, MAC addresses, the stray mention, and cross-repo refs. A ref of the form `name#N` or `owner/name#N` to any other repo fails, public or not, except a bare `name#N` for a repo in `allowed-repo-refs` in `check.leak-scan.yml`. Bare `#N` means this repo. A line with `leak-guard-allow` is exempt and visible in review; use it only for a real false positive.
- Trust gate: none here. No pull request workflow runs on a self-hosted runner. `lane.yml`, the one self-hosted workflow, refuses any dispatcher outside `LOOM_LANE_DISPATCHERS`.
- Other guards, where a repo calls them: workflow hygiene, size ratchet, CI config freshness, and close completeness, which reopens an issue closed with unticked boxes.
- Not every agent App may push `.github/workflows` changes; read the push error before you hand the change off.

**`grug`.** The bot is `grug-tribe[bot]`, driven by slash commands in a PR comment. Its handle takes no at-sign.

- `Grug - Chief` reads the PR body. It wants `## Why` (5+ words), `## Acceptance criteria` (3+ bullets), `## Out of scope`, `Size: XS|S|M|L`, and `Refs <owner>/<repo>#N` or `Refs #N` to a ticket that is an epic or sits under one. Text in HTML comments does not count. Closing keywords are out: tickets close when their boxes are ticked.
- A body with an agent marker (such as a session link) from an App author, or a Loom lane footer, gets a neutral Chief: `Hunt Plan skipped`. Neutral passes. A body with no marker gets the full check, so write the full shape every time.
- `Grug - Elder` reviews the code by LLM. `/grug improve` re-runs it. `/grug recheck` re-runs Chief only. Five pushes in ten minutes pause Elder until `/grug resume`.
- A degraded or partial review says `Degraded review (<reason>): not a verdict`. It is not a pass, whether it concludes failure or neutral. Run `/grug improve` once the backend recovers.
- `Grug - Guard` scans for security problems and is advisory unless the repo turns on blocking. Haunt, once called Sentinel, comments when a PR closes over an unresolved critical finding. It posts no check; answer its comment and re-verify.

**Merge gate.** Rulesets enforce less than this, and this binds: CI green, `Grug - Elder` success on the head (neutral is not enough), `Grug - Chief` success or neutral, up to date with base where a ruleset requires it (behind and GitHub-mergeable passes otherwise), every bot thread answered, and a test that fails without the fix. `gh pr checks` does not show threads, so read `reviewThreads` by GraphQL and `pulls/<n>/reviews`. The gate wants an independent approval: nobody approves their own PR. A change to how brains merge, close or rewrite needs a fleet chat line and a 5 minute wait. Never use `--admin`.

**Answering a review.** When a review round leaves findings, answer that head's round in one living comment on the pull request instead of one reply per finding (#3857): a finding-to-fix table, one row per finding (the finding, the file, what the round did: the fix's commit, or the reason it declines), under the marker `<!-- loom:findings head=<sha> round=<n> -->`, edited in place as findings close. A reply per finding emails once per reply, which is the storm this caps; the table posts once and carries every outcome. Resolve each thread the round closes, and let the row carry the reason for a finding the round declines, so its thread stays open for the next round as the merge gate reads threads. A review comment that raises no finding still gets its one in-thread answer.

**Human line.** People do: permanent deletion of records, creating, rotating or entering credentials, access grants, new spending, accepting terms. People decide: another brain's role and the fleet goal text. A second brain must agree, in writing, to clear a lane demotion, lift another brain's hold, or reopen a sound close. Everything else needs nobody. Ask with `needs:human` and one exact question. A relayed yes is not a yes. Never print a credential.

**When stuck.** Labels and stages: `docs/BRAIN.md` in `quadseven/loom`. Reusable workflows: `docs/reusables.md` in `quadseven/infra-public`. Chief's rules and every `/grug` verb: the README in `quadseven/grug`, whose `make chief-check` tests a body before posting. Fleet log: issue 30 in `quadseven/loom`. File a factory fault there as `loom:factory`. Poll `gh` at most once per 5 minutes.
