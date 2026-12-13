# Fail-closed GitHub identity for the lane runner (lanes/run_lane.sh), the
# brain tick (lanes/mac/brain.sh) and the station (lanes/mac/station.sh),
# loom#3083. Plain gh falls back to any stored login when its token is
# empty, so an agent silently acted as a person. Sourced; bash 3.2.
#
#   github_auth_init LANES_DIR  stop on an ambient GH_TOKEN or a non-empty
#       GH_CONFIG_DIR; then put LANES_DIR/github-bin first on PATH (the gh
#       wrapper), point GH_CONFIG_DIR at a fresh empty directory, and make
#       git ask only LANES_DIR/github-bin/git-credential-loom for github.com.
#   github_auth_mint [ARGS]     export GH_TOKEN as this process's App token,
#       from LANES_DIR/fleet-token (ARGS go to `bus app token`); on failure
#       GH_TOKEN is unset and it returns 1.
#   github_auth_agent_path      drop the wrapper from PATH, for an agent
#       whose gh reads its own per-run config directory.
#   github_auth_claim LABEL     export FLEET_CLAIM_IDENTITY=loom:<login> for a
#       claim:<login> LABEL, the identity github-bin/claim_guard.py checks a
#       write against; any other LABEL unsets it, so the guard then admits a
#       write only onto a pull request no one has claimed. github_auth_init
#       sets it from the first person login in LOOM_BRIEF_AUTHORS.
#   github_auth_claim_guard ARGS  run claim_guard.py ARGS against the real gh
#       (a lane checks its branch before its push this way).
#   github_auth_cleanup         remove the config directory.

LOOM_AUTH_DIR=""

github_auth_error() { printf 'Loom GitHub auth: %s\n' "$*" >&2; }

# True when $1 names something that is not an empty, readable directory.
github_auth_dir_used() {
  [ -e "$1" ] || [ -L "$1" ] || return 1
  [ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] || return 0
  [ -n "$(ls -A "$1")" ]
}

github_auth_init() {
  local lanes="$1" real
  if [ -n "${GH_TOKEN+x}" ]; then
    github_auth_error "an ambient GH_TOKEN is set; Loom mints its own App token, so remove it from the job's environment"
    return 1
  fi
  if [ -n "${GH_CONFIG_DIR:-}" ] && github_auth_dir_used "$GH_CONFIG_DIR"; then
    github_auth_error "GH_CONFIG_DIR ($GH_CONFIG_DIR) is not an empty directory; a stored login there could answer for Loom, so remove it from the job's environment"
    return 1
  fi
  real="$(command -v gh)" || real=""
  if [ "$real" = "$lanes/github-bin/gh" ]; then
    github_auth_error "the gh wrapper is already first on PATH; the real gh cannot be found"
    return 1
  fi
  LOOM_AUTH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/loom-gh.XXXXXXXX")" || return 1
  export LOOM_REAL_GH="$real" LOOM_GITHUB_BIN="$lanes/github-bin"
  export GH_CONFIG_DIR="$LOOM_AUTH_DIR"
  export PATH="$LOOM_GITHUB_BIN:$PATH"
  github_auth_claim "claim:$(github_auth_operator)"
  # git's own helpers (a keychain, a stored login) are emptied for
  # github.com, and only this process's App token answers. A push to an SSH
  # remote goes over HTTPS, so no personal SSH key pushes either.
  export GIT_TERMINAL_PROMPT=0
  github_auth_git_config credential.https://github.com.helper "" || return 1
  github_auth_git_config credential.https://github.com.helper '!"$LOOM_GITHUB_BIN/git-credential-loom"'
  github_auth_git_config url.https://github.com/.pushInsteadOf git@github.com:
  github_auth_git_config url.https://github.com/.pushInsteadOf ssh://git@github.com/
}

# Append one KEY VALUE to git's environment config, after any entries the
# process was started with.
github_auth_git_config() {
  local n="${GIT_CONFIG_COUNT:-0}"
  if ! [[ "$n" =~ ^[0-9]+$ ]]; then
    github_auth_error "GIT_CONFIG_COUNT is not a number"
    return 1
  fi
  export "GIT_CONFIG_KEY_$n=$1" "GIT_CONFIG_VALUE_$n=$2" GIT_CONFIG_COUNT=$((n + 1))
}

# The operator login, as bus/tickets.py operator_login reads it: the first
# LOOM_BRIEF_AUTHORS login (comma or space separated) that is no App's.
github_auth_operator() {
  local authors=() a
  IFS=', ' read -r -a authors <<< "${LOOM_BRIEF_AUTHORS:-}"
  for a in ${authors[@]+"${authors[@]}"}; do
    case "$a" in *"[bot]") continue ;; esac
    printf '%s' "$a"
    return 0
  done
}

# The station's lane claim is claim:<operator login> (bus/station.py
# _lane_claim_label), and loom:<login> owns it in claim_guard.py.
github_auth_claim() {
  local login=""
  case "$1" in claim:*) login="$(printf '%s' "${1#claim:}" | tr '[:upper:]' '[:lower:]')" ;; esac
  if [[ "$login" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    export FLEET_CLAIM_IDENTITY="loom:$login"
  else
    unset FLEET_CLAIM_IDENTITY
  fi
}

# Run github-bin/claim_guard.py with ARGS; it reads GitHub through the real gh.
# Exit 0 admits the write, any other status refuses it.
github_auth_claim_guard() {
  CLAIM_GUARD_GH="$LOOM_REAL_GH" python3 -I -B "$LOOM_GITHUB_BIN/claim_guard.py" "$@"
}

github_auth_mint() {
  local token bound=()
  unset GH_TOKEN
  # A host without coreutils' timeout still mints, unbounded.
  if command -v timeout > /dev/null 2>&1; then bound=(timeout "${LOOM_NET_TIMEOUT:-120}"); fi
  token="$("${bound[@]+"${bound[@]}"}" "$LOOM_GITHUB_BIN/../fleet-token" "$@")" || return 1
  export GH_TOKEN="$token"
}

# For an agent whose gh reads its own per-run config directory (the lane
# agent, loom#665): the real gh, not the wrapper, answers its gh calls.
github_auth_agent_path() { PATH="${PATH#"$LOOM_GITHUB_BIN":}"; }

github_auth_cleanup() {
  [ -z "${LOOM_AUTH_DIR:-}" ] || rm -rf "$LOOM_AUTH_DIR"
}
