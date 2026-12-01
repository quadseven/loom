# The per-run memory cap shared by the lane runner (lanes/run_lane.sh) and the
# station's rewrite agent (lanes/rewrite_agent.sh): the cap's arithmetic, the
# sampler of a process tree's resident memory and the watchdog that stops the
# tree. Sourced, never run. A runaway opencode process grew about 100 MB a
# second on 2026-12-01 and killed whole containers.

# The process groups in the tree under pid $1: the agent's job-control
# subshell and everything below it. `timeout` puts itself in a group of its
# own, so killing one group is not enough.
agent_groups() {
  local c
  ps -o pgid= -p "$1" 2>/dev/null | tr -d ' '
  for c in $(pgrep -P "$1" 2>/dev/null); do agent_groups "$c"; done
}

# The per-run memory cap, in KB, for the agent's whole process tree: the
# agent CLI and every command it starts. LOOM_AGENT_MEM_GB when set (a number
# of GB; 0 turns the cap off). Else this container's share: 85 percent of its
# memory limit (cgroup v2 memory.max, or the file LOOM_CGROUP_MEMORY_MAX
# names) divided by the slots in LOOM_POD_SLOTS, but never under 4 GB unless
# the 85 percent itself is: an agent that runs a repo's own test suite holds
# 3.5 to 4.1 GB (one large Python suite, measured 2026-12-01), and a runaway
# stopped at 4 GB still leaves the container's other slots their room. With
# no limit (a Mac) 4 GB.
agent_mem_cap_kb() {
  local gb="${LOOM_AGENT_MEM_GB:-}" max slots share floor=$((4 * 1048576))
  if [ -n "$gb" ] && ! [[ "$gb" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "LOOM_AGENT_MEM_GB=$gb is not a number of GB; using the default cap" >&2
    gb=""
  fi
  if [ -n "$gb" ]; then
    awk -v g="$gb" 'BEGIN { printf "%d\n", g * 1048576 }'
    return 0
  fi
  max="$(cat "${LOOM_CGROUP_MEMORY_MAX:-/sys/fs/cgroup/memory.max}" 2> /dev/null)"
  slots="$(printf '%s\n' "${LOOM_POD_SLOTS:-}" | wc -w | tr -d ' ')"
  [[ "$slots" =~ ^[1-9][0-9]*$ ]] || slots=1
  if ! [[ "$max" =~ ^[0-9]+$ ]]; then
    echo "$floor"
    return 0
  fi
  max=$(( max * 85 / 102400 ))
  share=$(( max / slots ))
  [ "$share" -ge "$floor" ] || share="$floor"
  [ "$share" -le "$max" ] || share="$max"
  echo "$share"
}

# The resident memory, in KB, of pid $1 and every process below it.
agent_tree_rss_kb() {
  ps -A -o pid=,ppid=,rss= 2> /dev/null | awk -v root="$1" '
    { parent[$1] = $2; rss[$1] = $3 }
    END {
      total = 0
      for (p in rss) {
        q = p
        for (i = 0; i < 128 && q > 1; i++) {
          if (q == root) { total += rss[p]; break }
          q = parent[q]
        }
      }
      print total
    }'
}

# Run outside the sandbox, beside the agent, while the cap is on: samples the
# agent tree's resident memory every LOOM_AGENT_MEM_POLL seconds (default 1:
# a runaway grew about 100 MB a second, and the cap leaves the container
# 15 percent)
# and, over the cap, records why in AGENT_MEM_OVER (default LOCK/mem-over; the
# reason reads "<AGENT_MEM_WHO> processes held N MB, over the M MB
# <AGENT_MEM_LABEL>") and kills every process group in the tree. Only this
# run's tree is read and stopped; the other slots' agents in the same
# container are not its descendants. An address-space limit (ulimit -v)
# cannot do this: the opencode CLI is a Bun binary
# that reserves 75 to 90 GB of address space while resident in a few hundred
# MB, and Node and Go CLIs reserve large ranges too.
agent_mem_watchdog() {
  local agent="$1" cap="$2" poll="${LOOM_AGENT_MEM_POLL:-1}" rss group groups
  local over="${AGENT_MEM_OVER:-${LOCK:-}/mem-over}"
  local who="${AGENT_MEM_WHO:-}" label="${AGENT_MEM_LABEL:-}"
  [ -n "$who" ] || who="the agent's"
  [ -n "$label" ] || label="per-run memory cap (LOOM_AGENT_MEM_GB)"
  [[ "$poll" =~ ^[1-9][0-9]{0,3}$ ]] || poll=1
  set +m
  while kill -0 "$agent" 2> /dev/null; do
    rss="$(agent_tree_rss_kb "$agent")"
    if [[ "$rss" =~ ^[0-9]+$ ]] && [ "$rss" -gt "$cap" ]; then
      printf "%s processes held %s MB, over the %s MB %s\n" \
        "$who" "$((rss / 1024))" "$((cap / 1024))" "$label" > "$over"
      groups="$(agent_groups "$agent" | sort -u)"
      for group in $groups; do
        case "$group" in "$agent"|0|1) continue ;; esac
        kill -KILL -- "-$group" 2> /dev/null || true
      done
      kill -KILL -- "-$agent" 2> /dev/null || true
      return
    fi
    sleep "$poll"
  done
}

# The cap, in KB, for one rewrite agent of the station (lanes/rewrite_agent.sh):
# up to LOOM_REWRITE_JOBS of them (5, bus/station.REWRITE_PER_PASS) run at once
# beside the station itself, inside the station container's memory limit.
# LOOM_REWRITE_MEM_GB when set (a number of GB; 0 turns the cap off). Else
# 85 percent of the container's memory limit (cgroup v2 memory.max, or the
# file LOOM_CGROUP_MEMORY_MAX names), less LOOM_REWRITE_MEM_RESERVE_GB for the
# station process (default 2), divided by the jobs; never under 1 GB (a
# tools-denied agent reading one issue holds far less) unless the 85 percent
# itself is. With no limit (a Mac) 2 GB. At the station's 8 GiB the share is
# 983 MB, so the floor applies: 5 x 1 GB and the reserve stay under 8 GiB.
rewrite_mem_cap_kb() {
  local gb="${LOOM_REWRITE_MEM_GB:-}" max jobs="${LOOM_REWRITE_JOBS:-5}" reserve share
  local floor=1048576 reserve_gb="${LOOM_REWRITE_MEM_RESERVE_GB:-2}"
  if [ -n "$gb" ] && ! [[ "$gb" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "LOOM_REWRITE_MEM_GB=$gb is not a number of GB; using the default cap" >&2
    gb=""
  fi
  if [ -n "$gb" ]; then
    awk -v g="$gb" 'BEGIN { printf "%d\n", g * 1048576 }'
    return 0
  fi
  [[ "$jobs" =~ ^[1-9][0-9]{0,2}$ ]] || jobs=5
  [[ "$reserve_gb" =~ ^[0-9]+([.][0-9]+)?$ ]] || reserve_gb=2
  reserve="$(awk -v g="$reserve_gb" 'BEGIN { printf "%d\n", g * 1048576 }')"
  max="$(cat "${LOOM_CGROUP_MEMORY_MAX:-/sys/fs/cgroup/memory.max}" 2> /dev/null)"
  if ! [[ "$max" =~ ^[0-9]+$ ]]; then
    echo $((2 * 1048576))
    return 0
  fi
  max=$(( max * 85 / 102400 ))
  share=$(( (max - reserve) / jobs ))
  [ "$share" -ge "$floor" ] || share="$floor"
  [ "$share" -le "$max" ] || share="$max"
  echo "$share"
}
