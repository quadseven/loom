# Loom

Loom is a software factory that turns a goal issue into tickets, has AI coding lanes build them, reviews and merges the pull requests, ships them, and checks the result.

Last checked against the code: 2026-12-13.

## Status

- Loom now runs on Rex. Each Rex server is a station, each area lead is a brain that reports to the mastermind, and each worker running one engine on one ticket is a lane. `GLOSSARY.md` defines the terms.
- The station code is moving into this repo from a private deployment repo, a pinned commit at a time. The deployment repo keeps the manifests, secrets and site settings, and runs this repo's code at a pinned commit, never the head of main.
- Retired: the launchd factory described in the rest of this file and in `docs/`. It stopped on 2026-12-04 and does not restart. Its code stays on main until the retirement finishes, and then leaves; git history keeps it.

## Quick start

The steps below install the retired launchd factory. They stay only until its code leaves main; do not use them to start Loom.

Tests and a local dashboard need only Python 3 and `gh`. The full factory needs macOS with launchd, plus `gh`, `jq`, coreutils `timeout`, a GitHub identity, and AWS SSM for lane keys. Cluster lanes need a self-hosted runner set and an AWS role of the operator's own (`docs/LANES.md`).

```sh
git clone https://github.com/quadseven/loom.git && cd loom
python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_merge_tier
LOOM_REPOS=YOUR_OWNER/YOUR_REPO python3 -m dashboard
```

To run the factory, export the keys you need from `.env.example`, including
`LOOM_REPOS`, `LOOM_REPO_OWNERS`, `LOOM_STATUS_REPO` and `LOOM_BRIEF_AUTHORS`.
Set `LOOM_SWEEP_REPOS` for repos that should receive sweep actions. Before
starting local lanes, set `LOOM_INFRA_PUBLIC_REPO` to the scanner source
repository or `LOOM_LEAK_SCANNER` to a local scanner script, and configure the
deny-list SSM parameter for your deployment. Then run `bash lanes/mac/install.sh`
and label one issue in each project `loom:goal`.

For rolling pod log evidence, set `LOOM_LOG_CAPTURE` and
`LOOM_LOG_CAPTURE_RETENTION_HOURS` in the station environment before install.
The station needs `kubectl` with read access to the pods and their logs.
The optional evidence service can read the captures from the same `LOOM_HOME`.

## How to test

- Required `unittest` check: `python3 -B .github/unittest_parallel.py`. CI runs it on macOS with Python 3.13 over only the tests marked `sandbox_caps.macos_only` (the Linux job runs the rest), and any skip fails it; `--all-modules` runs every test on a Mac.
- Lane pre-PR check and `unittest-linux`: `python3 -B .github/unittest_parallel.py --allow-skips`.
- One module: `python3 -B .github/unittest_parallel.py --allow-skips --only tests.test_merge_tier`.
- Leak scan: `check.leak-scan.yml`, on every pull request, from the public `quadseven/infra-public` repo. Workflow hygiene: `check.workflow-hygiene.yml`, on `.github/**`.
- `Grug - Chief` and `Grug - Elder` are the review bot's required checks. They run on GitHub only.

## How it deploys

A merge to main deploys nothing by itself. The station pulls it:

1. launchd runs `lanes/mac/station.sh` every 60 seconds from the runtime clone, the checkout `lanes/mac/install.sh` ran from.
2. The script fetches main and fast-forwards the clone to the head if `unittest` passed there, or else to the newest of the last 8 commits that passed.
3. It stays put on local changes, on another branch, on a fetch or check read failure, on a non-fast-forward, or on a commit an open revert ticket names. `LOOM_DEPLOY=0` turns the deploy off.
4. It records the revision in `state/station/deployed.json` and runs `python3 -m bus station`, which moves the merged tickets to `loom:shipped`.
5. launchd starts each lane from the same clone every minute, so the next lane pass runs the new code. A brain tick starts from the clone and refreshes its own working checkout.

These do not follow that path:

- Agent settings live in the launchd plists. A settings change needs `lanes/mac/install.sh` run again, which replaces and restarts the agents.
- The transcript viewer and `com.loom.dashboard` are long-running. They keep their old code until restarted.
- The cluster dashboard runs a pinned commit. When `dashboard/` changes, the station opens a `pin-bump` pull request in the private deployment repo, and the dashboard moves when that merges.
- Cluster lanes check out main at each dispatch.
- A managed repo ships under the rules on its own goal home.

Never edit or pull the runtime clone by hand: local changes stop the deploy.

## Layout

- `station/`: station code moved in from the deployment repo. So far it holds `bin/claim-label`, which nothing in this repo runs; its header comment lists the settings.

Everything below belongs to the retired launchd factory.

- `bus/`: the station, brain, factory and gates. `python3 -m bus <command>` is the entry point.
- `lanes/`: the lane runner, the agent sandbox, the Mac installer and the cluster job.
- `dashboard/`: the live view.
- `dispatch/` holds six docstring-only goal loop design notes. Only
  `dispatcher.py` contains code, and only `tests/test_dispatcher.py` and the
  configuration tests call it. The running loop lives in `bus/`.
- `tests/`: unittest modules.
- `docs/`: long reference. `GLOSSARY.md`: the terms.
- `.loom/`: the pre-PR check and the sensitive path list.

## Docs

- `docs/OVERVIEW.md`: how a ticket moves, the terms and the rules
- `docs/SDLC.md`: the life cycle from ticket to verified
- `docs/ARCHITECTURE.md`: the components
- `docs/BRAIN.md`: labels, tickets and the brain's commands
- `docs/MUSE.md`: what one brain tick does
- `docs/LANES.md`: lanes, the station and the installer
- `docs/USAGE_ROUTING.md`: how work follows usage limits
- `docs/ASK_BLOCK.md`: how a brain vets an ask before it reaches the operator
- `docs/BRIEF_FORMAT.md`: how a ticket is written
- `docs/NAMING.md`: kind labels and title rules
- `docs/DASHBOARD.md`: dashboard settings
- `docs/EVIDENCE.md`: the optional evidence endpoint
- `docs/FABRIC_REVIEWS.md`: how the station checks that scheduled Fabric reviews produced their expected notes
- `docs/HEALTH.md`: how a project reports live problems
- `docs/HUMAN-LINE.md`: inventory of destructive surfaces beyond GitHub and what a lane can reach
- `docs/LANDING.md`: automated pull request merge endpoints, gates and entry points
- `docs/LANES_ON_K8S.md`: design for running every lane subscription on cluster runners (not built)
- `docs/LANE_RUNNERS_PLAN.md`: plan for moving launchd lanes to ephemeral cluster runners
- `docs/MERGE_ROTA.md`: merge-queue SLO owner table by UTC weekday and daily merge journal
- `docs/OPERATOR_BUDGET.md`: how the station samples the operator's GitHub REST quota hourly
- `docs/BUSINESS-MODE.md`: design for pointing Loom at a private business repo (not built)

### Roll source pins

Moved to `docs/ROLL_PINS.md`. The `roll-pin-off` invariant issue points here.
