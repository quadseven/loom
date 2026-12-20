# Loom agent CLIs, sourced by lanes/run_lane.sh (one brief on a lane) and
# lanes/mac/brain.sh (one brain tick on whichever lane has usage): how the
# subscription lanes run their agent headless, and how a failed run is
# classed. The opencode lanes run through opencode_run (lanes/agent_sandbox.sh).
#
# The caller sets MODEL and AGENT_TIMEOUT (seconds).
# shellcheck shell=bash disable=SC2034 # FAIL_CLASS, RETRY_AT and FAIL_REASON are read by the caller

# Run lane $1's agent CLI on prompt $3, as the lane runner does ($2 = lane)
# or as the brain does ($2 = brain). A lane run edits one tree: codex is
# sandboxed to it with no network, and claude asks for nothing it cannot
# answer in print mode. A brain tick reads and writes GitHub and works from
# its own checkout, so its agent gets the network and skips every prompt, and
# it runs only in the cluster pod: full access on a desktop would read the
# operator's home too (see #3901).
# Neither reads the keychain: both CLIs keep their sign-in in a file.
# A codex lane run has no network, so uv could not fetch the packages a test
# needs and the run failed on a DNS error (loom#1665). When the runner names
# the repo's uv cache in the checks' shared uv directory (AGENT_UV_DIR/cache,
# with the read-only managed Pythons in AGENT_UV_PYTHON; loom#3591), uv runs
# offline from it: that cache is the one extra directory codex may write (uv
# locks its cache), the Pythons are not writable, and the network stays
# closed.
# A codex lane run writes its final message to AGENT_LAST_MESSAGE when the
# runner names one: the reason a run that committed nothing quotes
# (loom#1799), instead of whatever the agent printed last.
#
# A lane-only Codex home for a codex lane run, under the run's scratch home
# (AGENT_HOME): the operator's model and provider config (config.toml) and
# sign-in (auth.json, or the cluster sign-in file LOOM_CODEX_AUTH_FILE
# names) are copied in, and nothing else. The user-level AGENTS.md in the
# operator's Codex home is never copied, and one an earlier run left in the
# lane home is removed before the run: that file told a lane run to read a
# personal startup file and do a chat duty at task start, so the run
# stopped with no commit and its ticket was parked as work (loom#3227).
# Session rollouts stay where the station reads them: the lane home's
# sessions folder links to the operator's, so usage readings that read
# session logs keep seeing lane runs. Prints the lane home; a run that
# cannot prepare one does not run at all, rather than run under the
# operator's personal instructions.
codex_lane_home() {
  local src="${CODEX_HOME:-$HOME/.codex}" dest="${AGENT_HOME:-}/.codex"
  [ -n "${AGENT_HOME:-}" ] || { echo "no AGENT_HOME for a codex lane run" >&2; return 2; }
  mkdir -p "$dest" || return 2
  rm -f "$dest/AGENTS.md" || return 2
  if [ "$src" != "$dest" ]; then
    if [ -f "$src/config.toml" ]; then
      cp "$src/config.toml" "$dest/config.toml" || return 2
    else
      rm -f "$dest/config.toml" || return 2
    fi
    if [ -n "${LOOM_CODEX_AUTH_FILE:-}" ] && [ -f "$LOOM_CODEX_AUTH_FILE" ]; then
      cp "$LOOM_CODEX_AUTH_FILE" "$dest/auth.json" || return 2
      chmod 600 "$dest/auth.json" || return 2
    elif [ -f "$src/auth.json" ]; then
      cp "$src/auth.json" "$dest/auth.json" || return 2
      chmod 600 "$dest/auth.json" || return 2
    else
      rm -f "$dest/auth.json" || return 2
    fi
    # A Codex home with no sessions folder yet gets one, so the first run's
    # session lands where the lane meter reads it (loom#3630).
    mkdir -p "$src/sessions" 2> /dev/null || true
    if [ -d "$src/sessions" ]; then
      if [ -L "$dest/sessions" ]; then
        rm -f "$dest/sessions" || return 2
        ln -s "$src/sessions" "$dest/sessions" || return 2
      elif [ ! -e "$dest/sessions" ]; then
        ln -s "$src/sessions" "$dest/sessions" || return 2
      fi
    fi
  fi
  printf '%s\n' "$dest"
}

# The token file claude slot $1 (default SLOT, else claude) signs in with:
# LOOM_<SLOT>_AUTH_FILE, else LOOM_CLAUDE_AUTH_FILE. A second account runs on
# its own slot (claude-2 with LOOM_CLAUDE_2_AUTH_FILE), and its meter is that
# slot's own (state/usage/<slot>.meter.json), so each account is capped alone
# (bus/usage_cap.py). Empty when neither is set.
claude_auth_file() {
  local slot="${1:-${SLOT:-claude}}" var
  [[ "$slot" =~ ^[a-z][a-z0-9-]*$ ]] || slot=claude
  var="LOOM_$(printf '%s' "$slot" | tr '[:lower:]-' '[:upper:]_')_AUTH_FILE"
  printf '%s' "${!var:-${LOOM_CLAUDE_AUTH_FILE:-}}"
}

# The --settings JSON that puts the human-line hold (bus/human_line.py,
# docs/HUMAN-LINE.md, loom#3849) in front of a Claude lane's Bash tool: a
# permanent deletion through a cloud or cluster CLI does not run and waits for
# the operator. The ledger is LOOM_HUMAN_LINE_LEDGER, else under LOOM_HOME;
# with neither, the hook holds every call in the class.
claude_hold_settings() {
  local root="${LOOM_ROOT:-}" ledger=()
  [ -n "$root" ] || root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)" || return 2
  if [ -n "${LOOM_HUMAN_LINE_LEDGER:-}" ]; then
    ledger=(--ledger "$LOOM_HUMAN_LINE_LEDGER")
  elif [ -n "${LOOM_HOME:-}" ]; then
    ledger=(--ledger "$LOOM_HOME/state/human-line/ledger.jsonl")
  fi
  (cd "$root" && python3 -EsB -m bus.human_line settings --root "$(pwd -P)" \
    --source "${SLOT:-claude}" ${ledger[@]+"${ledger[@]}"})
}

claude_lane_print() {
  # The brief is the first argument; any further arguments are CLI options.
  local brief="$1" auth hold
  shift
  # No hold, no run: a lane whose hook cannot be built does not start.
  hold="$(claude_hold_settings)" || {
    echo "refusing a Claude lane run: the human-line hold could not be set up (bus/human_line.py)" >&2
    return 2
  }
  auth="$(claude_auth_file)"
  if [ -n "$auth" ] && [ -f "$auth" ]; then
    # A cluster pod has no operator settings file. In print mode the CLI
    # needs permission to edit and run tests. The pod is the isolation.
    # --allowedTools takes a list, so the brief goes over stdin: written
    # after it, the CLI read the brief as a tool name and exited with no
    # prompt on every run.
    printf '%s' "$brief" | CLAUDE_CODE_OAUTH_TOKEN="$(cat "$auth")" timeout "$AGENT_TIMEOUT" \
      env ${CLAUDE_LANE_ENV[@]+"${CLAUDE_LANE_ENV[@]}"} \
      claude -p --model "$MODEL" --settings "$hold" --permission-mode acceptEdits --allowedTools Bash "$@"
  else
    timeout "$AGENT_TIMEOUT" env ${CLAUDE_LANE_ENV[@]+"${CLAUDE_LANE_ENV[@]}"} \
      claude -p --model "$MODEL" --settings "$hold" "$@" "$brief" < /dev/null
  fi
}

claude_lane_cli() {
  local slot="${SLOT:-claude}" root="${LOOM_ROOT:-}"
  if [ -z "${LOOM_HOME:-}" ] || [ -z "$root" ]; then
    claude_lane_print "$1"
    return $?
  fi
  claude_lane_print "$1" --output-format stream-json --verbose |
    (unset CLAUDE_CODE_OAUTH_TOKEN; cd "$root" && python3 -EsB -m bus.meter \
      --claude-stream "$LOOM_HOME/state/usage/$slot.meter.json")
  return "${PIPESTATUS[0]}"
}

agent_cli() {
  local uv_env=() uv_dir=() last=() codex_home="" effort=()
  # LOOM_CODEX_EFFORT: the reasoning effort of a codex lane run, passed as
  # `-c model_reasoning_effort=...` over the Codex home's config.toml (none,
  # minimal, low, medium, high, xhigh or max; max is the most the model takes).
  # Unset: the config.toml's own setting.
  if [ "$1:$2" = codex:lane ] && [ -n "${LOOM_CODEX_EFFORT:-}" ]; then
    case "$LOOM_CODEX_EFFORT" in
      none|minimal|low|medium|high|xhigh|max) effort=(-c "model_reasoning_effort=\"$LOOM_CODEX_EFFORT\"") ;;
      *) echo "LOOM_CODEX_EFFORT must be none, minimal, low, medium, high, xhigh or max" >&2; return 2 ;;
    esac
  fi
  # A brain run (below) starts its agent with full access: Codex with
  # danger-full-access, Claude with bypassPermissions. It reads and writes
  # GitHub from its own checkout, and on a desktop it would read the
  # operator's home as well, where no sandbox flag hides the cloud
  # credentials and the CLI login (see #3901). The fleet runs the brain in a
  # cluster pod that carries only the lane role, so outside a pod a brain run
  # is refused instead of started. The repo already takes
  # KUBERNETES_SERVICE_HOST as the marker of a run in the pod
  # (lanes/agent_sandbox.sh, docs/LANES.md).
  if [ "$2" = brain ] && [ -z "${KUBERNETES_SERVICE_HOST:-}" ]; then
    echo "refusing a brain run outside the cluster pod: its agent needs full access (see #3901)" >&2
    return 2
  fi
  [ "$1:$2" = codex:lane ] && [ -n "${AGENT_LAST_MESSAGE:-}" ] && last=(--output-last-message "$AGENT_LAST_MESSAGE")
  if [ "$1:$2" = codex:lane ] && [ -n "${AGENT_UV_DIR:-}" ]; then
    uv_env=("UV_CACHE_DIR=$AGENT_UV_DIR/cache" "UV_PYTHON_INSTALL_DIR=$AGENT_UV_PYTHON"
            UV_OFFLINE=1 UV_MANAGED_PYTHON=1 UV_PYTHON_DOWNLOADS=never PIP_NO_INDEX=1)
    uv_dir=(--add-dir "$AGENT_UV_DIR/cache")
  fi
  CLAUDE_LANE_ENV=()
  if [ "$1:$2" = claude:lane ]; then
    # The Claude agent runs unsandboxed with the lane's real home, so its
    # package installs and tool downloads grew ~/.cache and ~/.local without
    # bound. Give its uv this repo's size-capped shared cache (the one
    # bound_check_uv_cache prunes, as for codex) and send every other cache
    # to a folder in the per-run agent home, which drop_run_scratch removes.
    # Never the managed Pythons: this agent can write wherever it likes, and
    # the runner relies on that directory being read-only to agents. HOME and
    # ~/.claude are left alone, so the lane's sign-in keeps working.
    [ -z "${AGENT_UV_DIR:-}" ] || CLAUDE_LANE_ENV+=("UV_CACHE_DIR=$AGENT_UV_DIR/cache")
    if [ -n "${AGENT_HOME:-}" ]; then
      rm -rf "$AGENT_HOME/cache" && mkdir -p "$AGENT_HOME/cache" &&
        CLAUDE_LANE_ENV+=("XDG_CACHE_HOME=$AGENT_HOME/cache")
    fi
  fi
  case "$1:$2" in
    claude:lane) claude_lane_cli "$3" ;;
    claude:brain) timeout "$AGENT_TIMEOUT" claude -p --model "$MODEL" \
      --permission-mode bypassPermissions "$3" < /dev/null ;;
    codex:lane) codex_home="$(codex_lane_home)" || return 2
      CODEX_HOME="$codex_home" timeout "$AGENT_TIMEOUT" env ${uv_env[@]+"${uv_env[@]}"} codex exec --sandbox workspace-write \
      ${uv_dir[@]+"${uv_dir[@]}"} --model "$MODEL" ${effort[@]+"${effort[@]}"} ${last[@]+"${last[@]}"} "$3" < /dev/null ;;
    codex:brain) timeout "$AGENT_TIMEOUT" codex exec --sandbox danger-full-access \
      --skip-git-repo-check --model "$MODEL" "$3" < /dev/null ;;
    *) echo "no agent CLI for lane $1 ($2)" >&2; return 2 ;;
  esac
}

# What ended a failed run. A provider limit: a usage, rate or quota limit, or
# an HTTP 429 or 402 answer. An expired or refused key: what the provider says
# when it will not take the key, or an HTTP 401. A transient fault: the
# network or the provider's servers. The limit and credit patterns are matched
# against the whole run output (the last lines only missed a usage limit that
# the CLI printed before more output); the auth and transient patterns stay on
# the short tail (the last five non-blank lines), so a ticket that is about
# expired keys or network errors is not read as a fault, and the reason shown
# to people stays the short tail.
# A bare "quota" is no limit: a timed-out agent's git log or a file it read
# can say it, and three Spark lanes were held an hour on a commit subject
# (2026-10-20). Providers say the quota is reached, exceeded or exhausted.
# A full shared free pool ("has no lane available; retry after 1s") is a
# short limit, not the agent's failure (18 runs, 2026-10-21).
LIMIT_RE='usage limit|rate[ _-]?limit|has no lane available|quota (reached|exceeded|exhausted|resets?)|exceeded (your |the )?(current )?quota|resource[ _]exhausted|too many requests|insufficient[ _](credit|balance|funds)|credit balance is too low|payment required|hit your (weekly |daily |session )?limit'
# A bare HTTP status counts only in the short tail: a repo's own test output
# printed "status=error detail=http 402", and a codex run that exited 0 was
# classed out of credit and its lane parked a day (2026-10-21).
LIMIT_CODE_RE='(http|status|code|error)[^0-9a-z]{0,3}(429|402)([^0-9]|$)'
KEY_STATE='expired|revoked|invalid|incorrect|disabled'
# A CLI that signs in through a browser (agy) and finds its sign-in lapsed
# waits for a login nobody gives, then says "authentication timed out" or
# "authentication failed": that is auth, not transient (2026-10-24). It is the
# lane's sign-in that lapsed, not a key, whatever key parameter the lane names.
SIGNIN_RE="error:[ ]*authentication[ ]+(timed[ ]+out|failed)"
AUTH_RE="($KEY_STATE)[ _-]*api[ _-]*key|api[ _-]*key([ _-]*(is|was|has|been|are))*[ _-]*($KEY_STATE)|(http|status|code|error)[^0-9a-z]{0,3}401([^0-9]|\$)|$SIGNIN_RE"
# A quota on the whole account, not one model: every model of the lane is
# limited until it resets (agy, 2026-10-18: "Individual quota reached ...
# Resets in 67h", but only the model that ran was marked, so the lane stayed
# available and took a claim every few minutes).
ACCOUNT_QUOTA_RE='individual quota reached|quota (exceeded|reached) for (this|the|your) (account|project|user|organization)'
OUT_OF_CREDIT_RE='credit balance is too low|insufficient[ _](credit|balance|funds)|payment required'
CREDIT_CODE_RE='(http|status|code|error)[^0-9a-z]{0,3}402([^0-9]|$)'
NET_RE='econnreset|econnrefused|etimedout|enotfound|eai_again|socket hang up|network error|fetch failed|connection (reset|refused|closed)|could not resolve host|overloaded|service unavailable|bad gateway|gateway timeout|internal server error|(http|status|code|error)[^0-9a-z]{0,3}(500|502|503|504|529)([^0-9]|$)'
# When the provider says its limit lifts: an epoch after "limit reached|" or a
# "reset" key, or a "retry after" / "try again in" / "resets in" duration.
EPOCH_RE='(limit reached\||reset[a-z_-]*["'"'"': =]+)([0-9]{10})([^0-9]|$)'
AFTER_RE='(retry[ -]after|try again in|resets? in)[^0-9]{0,3}([0-9]+) ?(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)?([^0-9a-z]|$)'
# A daily allowance with no reset time given lifts at the next midnight UTC
# (Workers AI: "used up your daily free allocation of 10,000 neurons";
# OpenRouter: "free-models-per-day"). The fixed hour retried it, and failed,
# every hour until then (2026-10-19).
DAILY_RE='daily (free )?(allocation|allowance|limit|quota)|per[ _-]day'
MONTHLY_RE='copilot.*(allowance|limit|quota|usage|request)|monthly ([a-z]+ )*(allocation|allowance|limit|quota)|per[ _-]month|resets? (at|on) the first of (the )?month'
# A model the agent CLI no longer offers (opencode drops one models.dev marks
# deprecated) rests the lane LIMIT_WAIT, then the lane checks the CLI's model
# list before it claims (model_listed in run_lane.sh). A day's rest assumed
# the model stays gone; free catalogs rotate within hours (2026-10-21: zen's
# model was listed again within 13 hours, with the lane parked for 11 more).
MODEL_GONE_RE='ProviderModelNotFoundError: Model not found'
# GitHub Copilot Free's spent allowance. These words hold a lane for a month,
# so they count only on the copilot lane and only in the last lines of its run:
# a ticket, a diff or a file the agent read can say them on any lane.
COPILOT_ALLOWANCE_RE='exceeded your [a-z ]*allowance|you have no quota'
# A provider that cannot serve one request: opencode-go's 400
# "[prompt_rendering_failed] The request could not be rendered into a prompt
# for this model" ended two runs while about 30 others on the same model
# finished (2026-10-25). The fault is the provider's, so the run is transient
# and names it, and the ticket does not climb the model ladder (loom#1749).
# It is no limit: the lane and model stay available.
PROVIDER_FAULT_RE='prompt_rendering_failed'
# The same kind of fault in another form: the openrouter lane's Cohere model
# answers some requests with a non-retryable 400 naming a message the provider
# itself dropped, "[Cohere] missing required parameter: 'messages[60].content'".
# Eight run logs ended on it from 2026-10-31, five parked as work (loom#2754).
PROVIDER_PARAM_FAULT_RE="missing required parameter: 'messages\\[[0-9]+\\]"
# A provider answering HTTP 410 because the model it was asked for has reached
# its end of life. The ticket did not choose the model, so the run is no work
# failure and keeps its rung (loom#3243).
PROVIDER_RETIRED_RE="Gone.*has reached its end of life|has reached its end of life.*Gone"
# The agy CLI's own ending: its root agent went idle, it waited on a
# background task it had left running, and the wait was interrupted. Two runs
# that had finished their work and a green suite ended this way and were
# parked as the ticket's work (loom#2984). Both lines must be in the tail.
CLI_BACKGROUND_WAIT_RE='root agent idle; waiting up to [^[:cntrl:]]* background task'
CLI_INTERRUPTED_RE='(^|[[:cntrl:]])error: interrupted'
LIMIT_WAIT=3600
LIMIT_WAIT_MAX=86400
# A reset time the provider states ("try again at 11:46 PM", "try again at
# Oct 24th, 2026 4:43 PM") holds the lane until then, up to a week: codex
# said when its limit reset and the lane retried hourly anyway, a ticket
# round each time (2026-10-21).
RESET_WAIT_MAX=$((7 * 86400))

# The epoch of the reset time or duration stated in $1 ("try again at ...",
# "resets in ..."), read as the machine's local time or now plus the duration,
# the time of day alone meaning its next occurrence; prints nothing when $1
# states none.
stated_reset() {
  python3 -c '
import re, sys, time
from datetime import datetime, timedelta
m = re.search(r"(?:try again at|resets) (?:([A-Za-z]{3}) ([0-9]{1,2})(?:st|nd|rd|th)?, ([0-9]{4}) )?([0-9]{1,2})(?::([0-9]{2}))? ?([AP]M)", sys.argv[1], re.I)
done = False
if m:
    hour = int(m.group(4)) % 12 + (12 if m.group(6).upper() == "PM" else 0)
    minute = int(m.group(5)) if m.group(5) else 0
    now = time.time()
    try:
        if m.group(1):
            at = datetime.strptime("%s %s %s" % (m.group(1).title(), m.group(2), m.group(3)), "%b %d %Y")
            print(int(at.replace(hour=hour, minute=minute).timestamp()))
        else:
            today = datetime.fromtimestamp(now).replace(hour=hour, minute=minute, second=0, microsecond=0)
            # Compared as epochs: a clock change repeats an hour, and a time in
            # it comes twice. A skipped time reads as the hour after the skip.
            stamps = []
            for day in (today, today + timedelta(days=1)):
                first = day.timestamp()
                stamps += [first, max(first, day.replace(fold=1).timestamp())]
            print(int(min(s for s in stamps if s > now)))
        done = True
    except ValueError:
        pass
if not done:
    m = re.search(r"(?:try again in|resets? in)[:\s]\s*((?:[0-9]+\s*[a-z]+[.,\s]*(?:and\s+)?)+)", sys.argv[1], re.I)
    if m:
        units = {
            "d": 86400, "day": 86400, "days": 86400,
            "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
            "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
            "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
        }
        parts = re.findall(r"([0-9]+)\s*([a-z]+)", m.group(1), re.I)
        if parts and all(u.lower() in units for _, u in parts):
            seconds = sum(int(v) * units[u.lower()] for v, u in parts)
            if seconds > 0:
                print(int(time.time() + seconds))
' "$1" 2>/dev/null
}

# Sets FAIL_CLASS (auth, limit, transient or work) for a run that ended with
# exit status $1 and output $2, where $3 is "edited" when the agent changed
# the tree. $2 is the run's whole output (from LOG_START in the lane runner,
# log_start in the brain) and $4 is the short tail (its last five non-blank
# lines); limit patterns use the whole output for ordinary failures and the
# tail for clean exits, timeouts and signals. Auth and transient patterns use
# the tail. On limit also sets RETRY_AT, and STATED_RETRY_AT when the provider
# gives a reset time or duration. A key the provider will not take is
# auth: no retry and no attempt can fix it, so the runner takes its lanes
# offline until the operator renews it. A crash before any edit, a timeout,
# a signal, a network fault or a provider fault on one request is transient;
# anything else is work. FAIL_REASON names a provider fault for the park line.
# An agent CLI's JSON events that carry the work, not the provider's word:
# tool results, the model's own text and reasoning, step markers (opencode
# --format json). Code about rate limits that a tool read is no limit: two
# Spark lanes were held an hour on such tool results (2026-10-21). A provider
# error arrives as its own line ({"type":"error",...} or plain text).
WORK_EVENT_RE='^\{"type":"(tool_use|text|reasoning|step_start|step_finish)"'

# Stdin without the agent's work events, for the limit and credit patterns.
provider_text() {
  grep --line-buffered -vE "$WORK_EVENT_RE" || true
}

# The epoch the next UTC month begins.
next_utc_month() {
  python3 -c 'from datetime import datetime, timezone; n=datetime.now(timezone.utc); y=n.year+(n.month==12); m=1 if n.month==12 else n.month+1; print(int(datetime(y,m,1,tzinfo=timezone.utc).timestamp()))'
}

classify_failure() {
  local status="$1" whole="$2" edited="$3" now n tail cap stated monthly=0 seen
  tail="${4:-$whole}"
  # A clean exit wrote its answer; a timeout or signal stopped the run before
  # an answer. Earlier output can be text the agent read, so these endings use
  # only the final lines as provider-limit evidence.
  seen="$whole"
  if [ "$status" -eq 0 ] || [ "$status" -eq 124 ] || [ "$status" -gt 128 ]; then
    seen="$tail"
  fi
  FAIL_CLASS=work RETRY_AT="" STATED_RETRY_AT="" OUT_OF_CREDIT="" FAIL_REASON=""
  now="$(date +%s)"
  shopt -s nocasematch
  if [[ "$tail" =~ $AUTH_RE ]]; then
    FAIL_CLASS=auth
  elif [ "$status" -ne 0 ] && [[ "$tail" =~ $PROVIDER_FAULT_RE ]]; then
    FAIL_CLASS=transient FAIL_REASON="provider could not render the prompt (prompt_rendering_failed)"
  elif [ "$status" -ne 0 ] && [[ "$tail" =~ $PROVIDER_PARAM_FAULT_RE ]]; then
    FAIL_CLASS=transient FAIL_REASON="provider fault: the provider rejected its own request (missing required parameter in messages)"
  elif [ "$status" -ne 0 ] && [[ "$tail" =~ $PROVIDER_RETIRED_RE ]]; then
    FAIL_CLASS=transient FAIL_REASON="provider fault: the provider retired the requested model (HTTP 410, end of life)"
  elif [ "$status" -ne 0 ] && [[ "$tail" =~ $CLI_BACKGROUND_WAIT_RE ]] &&
       [[ "$tail" =~ $CLI_INTERRUPTED_RE ]]; then
    FAIL_CLASS=transient FAIL_REASON="the agent CLI was interrupted while it waited on a background task after its root agent went idle"
  elif [[ "$seen" =~ $MODEL_GONE_RE ]]; then
    FAIL_CLASS=limit RETRY_AT=$((now + LIMIT_WAIT))
  elif [ "${LANE:-}" = copilot ] && [[ "$tail" =~ $COPILOT_ALLOWANCE_RE ]]; then
    FAIL_CLASS=limit RETRY_AT="$(next_utc_month)"
  elif [[ "$seen" =~ $LIMIT_RE ]] || [[ "$tail" =~ $LIMIT_CODE_RE ]]; then
    FAIL_CLASS=limit RETRY_AT=$((now + LIMIT_WAIT)) cap=$LIMIT_WAIT_MAX
    # A reset time or duration the provider states wins: codex's five-hour
    # limit says "purchase more credits or try again at 10:28 AM", agy's
    # "Resets in 87h14m1s" (2026-10-21).
    if stated="$(stated_reset "$seen")" && [ -n "$stated" ]; then
      RETRY_AT="$stated" cap=$RESET_WAIT_MAX
    elif [[ "$seen" =~ $OUT_OF_CREDIT_RE ]] || [[ "$tail" =~ $CREDIT_CODE_RE ]]; then
      OUT_OF_CREDIT=1 RETRY_AT=$((now + LIMIT_WAIT_MAX))
    elif [[ "$seen" =~ $EPOCH_RE ]]; then
      RETRY_AT="${BASH_REMATCH[2]}" stated="${BASH_REMATCH[2]}"
    elif [[ "$seen" =~ $AFTER_RE ]]; then
      n="${BASH_REMATCH[2]}"
      case "${BASH_REMATCH[3]}" in h*) n=$((n * 3600)) ;; m*) n=$((n * 60)) ;; esac
      RETRY_AT=$((now + n)) stated=$((now + n))
    elif [[ "$seen" =~ $DAILY_RE ]]; then
      RETRY_AT=$((now - now % 86400 + 86400))
    elif [[ "$seen" =~ $MONTHLY_RE ]]; then
      monthly=1
      RETRY_AT="$(next_utc_month)"
    fi
    [ "$RETRY_AT" -ge $((now + 60)) ] || RETRY_AT=$((now + 60))
    if [ "$monthly" -eq 0 ] && [ "$RETRY_AT" -gt $((now + cap)) ]; then
      RETRY_AT=$((now + cap))
    fi
    [ -z "$stated" ] || STATED_RETRY_AT="$RETRY_AT"
  elif [ "$status" -ne 0 ]; then
    if [ "$status" -eq 124 ] || [ "$status" -gt 128 ] || [ "$edited" != edited ] ||
       [[ "$tail" =~ $NET_RE ]]; then
      FAIL_CLASS=transient
    fi
  fi
  shopt -u nocasematch
}
