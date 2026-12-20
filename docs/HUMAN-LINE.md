# The human line beyond GitHub: what a lane can destroy

Permanent deletion, credential creation and rotation, access grants and new spending are for people only. On GitHub that line is held by a gate, not by restraint: `bus/shadow.py` records and holds the writes it covers. This file is the inventory for everything else (loom#3849, slice 1). For each destructive surface a lane, the station or the brain can reach, it lists the identity used and one of three answers:

- **out of reach**: no credential or route for it exists where the agent runs;
- **held**: a gate records the call and waits for the operator (slice 2, below: permanent deletion through a CLI in a Claude lane);
- **exempt**: reachable and not held, with the reason written here, not discovered later.

Read from the repository on 2026-12-03: the lane runner and sandbox (`lanes/run_lane.sh`, `lanes/agent_cli.sh`, `lanes/agent_sandbox.sh`, `lanes/k8s/`), the cluster runner workflow (`.github/workflows/lane.yml`), and the station's deployment as the infra repository declares it. A row is only as current as that read. Re-read it when a lane gains a CLI, a credential or an egress rule.

## Where agents run

| place | how the agent is confined |
|---|---|
| Station pod, API lanes (openrouter, tinker, workersai, zai, spark, opencode) and the codex lane | the agent sandbox, with an emptied environment and a scratch home (`agent_sandbox.sh`) |
| Station pod, Claude lanes (lane-claude, lane-claude-2) | **no sandbox**: the CLI runs with `--allowedTools Bash` and "the pod is the isolation" (`agent_cli.sh` `claude_lane_print`) |
| Station pod, the brain | its own container, with the Brain App's key and the Claude token as files |
| Cluster runner lane jobs (`lane.yml`) | bubblewrap, with egress narrowing proved before each pass (`lane_job.py egress`) |
| Host lanes (the lane machine, Windows, the Sparks) | the seatbelt profile on macOS, the host's own confinement elsewhere |

## Surfaces

| surface | where | identity | answer |
|---|---|---|---|
| Kubernetes API (delete, scale, exec, RBAC) | station pod | none: the pod sets `automountServiceAccountToken: false` and has no service account or kubeconfig | **out of reach** |
| AWS (SSM writes, IAM, any delete) | station pod | none: no AWS key; `aws` on `LOOM_AWS_CLI` is `lanes/k8s/ssm-dir-bin/aws`, which serves `ssm get-parameter` from a mounted copy and refuses everything else | **out of reach** |
| AWS | cluster runner lane jobs | the lane role, assumed by OIDC for one step (`role-duration-seconds: 900`, `output-env-credentials: false`), which only copies the lane's parameters before the agent starts | **out of reach** for the agent; the role's own policy is the edge |
| The station's state database (row deletes, drops) | station container only | the database password, an env value of the `station` container; egress to the database port is allowed by the pod's network policy | **exempt**: only station code, not an agent, runs in that container; a lane container does not get the variable |
| Copied parameters (provider API keys, CLI sign-in tokens, App keys) | every lane container mounts the same copy under the home folder | the values themselves | **exempt for sandboxed lanes** (the sandbox never shows the home folder); **reachable by the Claude lanes**, which run unsandboxed: an agent there can read every copied value |
| GitHub writes made with a token minted from a copied App key, outside `bus/` | Claude lanes (above) | a GitHub App installation token | **not held**: `bus/shadow.py` holds the writes the bus makes, not a `curl` an unsandboxed agent makes with its own token |
| Model provider spend (per-token APIs) | every API lane, the Claude lanes for any key they can read | the provider API keys | **exempt** for the lane's own provider, bounded by that provider's plan; **not bounded** for a provider key an unsandboxed agent reads and uses directly |
| Public internet (any write API an agent can reach with a key it holds) | station pod: egress to any public address on the ports the policy opens; private ranges denied | whatever key the agent holds | follows the two rows above |
| Host credentials (cloud CLIs, SSH keys, the operator's own profiles) | host lanes | the host user's own | **not inventoried in this slice**: one row per host goes here, read from that host's installed CLIs and the sandbox profile's allowed paths |

## The first class to hold (slice 2)

The highest-damage reachable class is the Claude lanes. Their agent runs unsandboxed in a container that mounts every copied parameter. From there it can mint App tokens and write to GitHub around `bus/shadow.py`, and it can spend on any provider whose key it reads. Two ways to close it, either one a slice of its own:

1. Mount into each Claude lane container only the values that lane needs (its own CLI token), as the brain's projected volume already does. That moves the App keys and other providers' keys to **out of reach**.
2. Run the Claude lane's CLI inside the same sandbox as the API lanes, so the home folder is hidden.

A hold in the shadow gate's shape (record the call, raise instead of executing, fail closed when the hold state cannot be read) fits the destructive calls that remain after that. A hold cannot stop a raw HTTPS call from an agent that already holds a key; only taking the key away does.

## The hold (slice 2): permanent deletion through a CLI in a Claude lane

Permanent deletion is the first class held, because it is the one a person cannot undo. `bus/human_line.py` holds it at one choke point: a Claude Code `PreToolUse` hook on the Bash tool, which `lanes/agent_cli.sh` passes to every Claude lane run with `--settings`. The hook reads the command the agent is about to run. A call in the held class does not run: it is one `held` line in an append-only ledger (`LOOM_HUMAN_LINE_LEDGER`, else `$LOOM_HOME/state/human-line/ledger.jsonl`) with its full command, its working folder and its source, and the agent is told it waits for a person.

The operator answers it on the station:

    python3 -m bus.human_line list            # the calls waiting, with their ids
    python3 -m bus.human_line clear ID        # the same command runs once, the next time the agent sends it
    python3 -m bus.human_line deny ID         # it stays held, and the agent is told it was denied

The held class is a deletion verb (`delete` and `delete-...`, `rm`, `rb`, `destroy`, `purge`, `terminate-...`, `uninstall` and the like, or a `--delete`, `--prune` or `-destroy` flag) given to one of these CLIs: `aws`, `kubectl`, `oc`, `helm`, `gcloud`, `gsutil`, `az`, `oci`, `doctl`, `terraform`, `tofu`, `pulumi`, `crane`, `skopeo`, `regctl`, `rclone`, `mc`. A command behind `sudo`, `env`, `timeout`, `xargs`, `bash -c` or `eval` is read through. Reads (`kubectl get`, `aws s3 ls`) and every other command pass. A command that names the hold's own `clear` or `deny` is held too, so an agent cannot clear its own call through the CLI.

The hold fails closed, like the shadow gate: a ledger that cannot be read or holds a line that is not a JSON object, a ledger that cannot be written, an unset state folder, a hook input that is not the JSON Claude Code sends, and a hook that crashes all hold the call. A lane run whose hook settings cannot be built does not start.

What it does not hold, each a ticket of its own named from this file:

- a deletion made without the CLI: a raw HTTPS call, an SDK script, or a binary renamed or copied out of reach of the hook's word match. Only taking the key away stops those (the two options above);
- credential creation and rotation, access grants and new spending through the same CLIs: the next classes, in that order;
- the brain's and the codex lane's agents, which are not Claude lanes;
- an agent that writes the ledger file itself: the Claude lane runs as the same user as the ledger's owner. The hold binds the CLI path, as `gh-guard` binds the brain rung's gh.

## Exemptions, enumerated

- The station container's database password: station code only, no agent runs there.
- A sandboxed lane's own provider key: the lane needs it to work, and spend is bounded by the provider's plan.
- The brain's App key and Claude token: the brain needs both. Whether the brain's Claude CLI runs sandboxed is not read in this slice; it is the next row to add.
