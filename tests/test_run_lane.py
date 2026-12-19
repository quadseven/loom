"""lanes/run_lane.sh run as a process: a temp loom home, a local bare repo as
the remote, and fake agent and gh commands on PATH that record their calls."""

import base64
import fcntl
import hashlib
import io
import json
import os
import re
import signal
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bus import hunt_plan, labels, pr_repair, remote_checks, text, tickets  # noqa: E402
from bus.github import Response  # noqa: E402
from tests import sandbox_caps, session_procs  # noqa: E402
from tests.local_http import LocalHTTPServer  # noqa: E402

ROUND_MARKER = "<!-- loom:lane-round v1 -->"
FINDINGS_MARKER_PREFIX = "<!-- loom:findings-table v1 head="
RUNNER = Path(__file__).resolve().parent.parent / "lanes" / "run_lane.sh"
INSTALL_LOCK = Path(__file__).resolve().parent.parent / "lanes" / "mac" / "lock.sh"
# The sandbox helpers contract_run and sandbox_profile call, for the tests
# that run those functions alone (the default seatbelt sandbox).
SANDBOX_HELPERS = "".join(
    re.search(r"^%s\(\) \{\n.*?^\}\n" % name,
              (RUNNER.parent / "agent_sandbox.sh").read_text(), re.S | re.M).group(0)
    for name in ("sandbox_kind", "sandbox_command"))
# The shared uv directory helpers contract_run_sandboxed calls (loom#3591),
# for the same tests: the repo, its shared uv directory (beside the check
# home unless the test names one) and the checkout that holds uv_cache.py.
CHECK_UV_HELPERS = "".join(
    re.search(r"^%s\(\) \{\n.*?^\}\n" % name, RUNNER.read_text(), re.S | re.M).group(0)
    for name in ("runner_uv", "check_uv_key", "check_uv_prepare")) + (
    'REPO="${REPO:-example/repo}" CHECK_UV_DIR="${CHECK_UV_DIR:-$CHECK_HOME-uv-shared}" '
    'LOOM_ROOT="${LOOM_ROOT:-%s}" NET_TIMEOUT="${NET_TIMEOUT:-30}" '
    # No baseline Python install unless a test asks for one (loom#3602):
    # a runner with a real uv must not download Pythons for every test.
    'LOOM_CHECK_PYTHONS="${LOOM_CHECK_PYTHONS-}"\n' % RUNNER.parent.parent)

BRIEF = """# Brief: T042-fix-the-thing

Repo: example/repo
Branch: loom/T042-fix-the-thing
Lane: codex
Difficulty: medium

## Ticket

# T042: Fix the thing

## Why
The thing is broken for every user.

## What
Make the thing work.

## Acceptance criteria
- [ ] The thing works
- [ ] A test covers the thing
- [ ] Nothing else changes

## Size
S: one function.

## Out of scope
- Other things
"""

# Fake gh: $FAKE_GH_EXISTING is the number of a MERGED PR on the branch.
# Like real gh, `pr list` shows it only when asked for all states.
# `pr create` prints a URL. `api repos/O/N --jq .private` prints
# $FAKE_GH_PRIVATE (default false). `pr view` prints "$FAKE_GH_PR_STATE
# $FAKE_GH_PR_HEAD" (default OPEN on loom/42-fix-the-thing), or JSON with
# title/body when asked for it. `pr edit --title T --body-file F` records the
# new title in $FAKE_PR_TITLE and copies the body file to $FAKE_PR_BODY.
# Every call is appended to $FAKE_LOG; each call's token goes to
# $FAKE_GH_TOKENS and its GH_CONFIG_DIR to $FAKE_GH_CONFIGS when set.
FAKE_GH = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >> "$FAKE_LOG"
[ -z "${FAKE_GH_TOKENS:-}" ] || printf '%s\\n' "${GH_TOKEN:-none}" >> "$FAKE_GH_TOKENS"
[ -z "${FAKE_GH_CONFIGS:-}" ] || printf '%s\\n' "${GH_CONFIG_DIR:-none}" >> "$FAKE_GH_CONFIGS"
if [ -n "${FAKE_GH_HANG:-}" ]; then exec sleep 30; fi
if [ "$1" = api ]; then
  [ -z "${FAKE_GH_API_FAIL:-}" ] || { echo "HTTP 502" >&2; exit 1; }
  if [ "$2" = repos/example/repo/issues/42 ] && [ -n "${FAKE_GH_TICKET:-}" ]; then
    cat "$FAKE_GH_TICKET"; exit $?
  fi
  # Comments the lane edits in place live in "$FAKE_LOG.comments": file ID is
  # the body, ID.on is "OWNER/NAME NUMBER". A listing prints the IDs whose body
  # starts with $MARKER; $FAKE_GH_COMMENTS_FAIL fails every comment read.
  store="$FAKE_LOG.comments"
  case "$*" in
    # A commit's GitHub checks, one "status conclusion" line each, from
    # $FAKE_GH_CHECKS (default none), with optional tab-separated names.
    "api --paginate repos/"*"/check-runs"*)
      case "$*" in
        *'.name'*) printf '%s' "${FAKE_GH_CHECKS:-}" ;;
        *) printf '%s' "${FAKE_GH_CHECKS:-}" | cut -f1 ;;
      esac; exit 0 ;;
    "api --paginate repos/"*"/comments --jq "*)
      [ -z "${FAKE_GH_COMMENTS_FAIL:-}" ] || { echo "HTTP 502" >&2; exit 1; }
      where="${3#repos/}"; where="${where%/comments}"; repo="${where%/issues/*}"; num="${where##*/}"
      for on in "$store"/*.on; do
        [ -e "$on" ] || continue
        [ "$(cat "$on")" = "$repo $num" ] || continue
        id="$(basename "$on" .on)"
        case "$(cat "$store/$id")" in "$MARKER"*) echo "$id" ;; esac
      done
      exit 0 ;;
    "api repos/"*"/issues/comments/"*" --jq .body")
      cat "$store/${2##*/}"; exit 0 ;;
    "api -X PATCH repos/"*"/issues/comments/"*" -F body=@"*)
      cp "${6#body=@}" "$store/${4##*/}"; exit 0 ;;
    "api -X POST repos/"*"/issues/"*"/comments -F body=@"*)
      mkdir -p "$store"; id=$((5000 + $(ls "$store" | wc -l)))
      where="${4#repos/}"; where="${where%/comments}"
      printf '%s %s' "${where%/issues/*}" "${where##*/}" > "$store/$id.on"
      cp "${6#body=@}" "$store/$id"; exit 0 ;;
  esac
  # A review thread: every thread is on example/repo#7 except  # leak-guard-allow: fixture repo
  # the ids listed in $FAKE_GH_FOREIGN_THREADS, which are on another one. It
  # cites $FAKE_THREAD_PATH and holds the comment $FAKE_THREAD_REPLY.
  case "$*" in
    "api graphql -f query=query("*"node(id:"*)
      thread=""
      for arg in "$@"; do case "$arg" in threadId=*) thread="${arg#threadId=}" ;; esac; done
      name=example/repo number=7
      case " ${FAKE_GH_FOREIGN_THREADS:-} " in
        *" $thread "*) name=example/other number=3 ;;
      esac
      printf '{"data":{"node":{"path":"%s","pullRequest":{"number":%s,"repository":{"nameWithOwner":"%s"}},"comments":{"nodes":[{"body":"%s"}]}}}}\\n' \
        "${FAKE_THREAD_PATH:-fix.txt}" "$number" "$name" "${FAKE_THREAD_REPLY:-a finding}"
      exit 0 ;;
  esac
  # The claim guard (lanes/github-bin/claim_guard.py) reads the open pull
  # requests from a branch: there is one only when $FAKE_GH_CLAIM is set, and
  # it carries that one label. A number it reads as an issue, below.
  claim='' pulls=''
  [ -z "${FAKE_GH_CLAIM:-}" ] || claim="{\\"name\\":\\"$FAKE_GH_CLAIM\\"}"
  pull='{"number":%s,"state":"open","updated_at":"%s","labels":[%s]}'
  case "$#:$2" in
    "2:repos/"*"/pulls?state=open"*)
      [ -z "$claim" ] || pulls="$(printf "$pull" 7 "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$claim")"
      printf '[%s]\\n' "$pulls"; exit 0 ;;
  esac
  # The shadow guard reads an issue before it lets a close go: the issue
  # carries the one label $FAKE_GH_ISSUE_LABEL (a factory incident's default)
  # and is in state $FAKE_GH_ISSUE_STATE (default open); issue 404 is missing.
  case "$#:$2" in
    "2:repos/"*"/issues/404") echo "HTTP 404: Not Found" >&2; exit 1 ;;
    "2:repos/"*"/issues/"[0-9]*)
      printf '{"number":%s,"state":"%s","labels":[{"name":"%s"}]}\\n' "${2##*/}" "${FAKE_GH_ISSUE_STATE:-open}" "${FAKE_GH_ISSUE_LABEL:-loom:factory}"
      exit 0 ;;
  esac
  [ "$*" = "api repos/${FAKE_GH_REPO:-example/repo} --jq .private" ] && printf '%s\\n' "${FAKE_GH_PRIVATE:-false}"
  exit 0
fi
if [ "$1 $2" = "pr list" ]; then
  case " $* " in *" --state all "*) printf '%s' "${FAKE_GH_EXISTING:-}" ;; esac
fi
if [ "$1 $2" = "pr view" ]; then
  case " $* " in
    *" --json title,body "*)
      title=$(cat "${FAKE_GH_PR_TITLE:-/dev/null}" 2>/dev/null || true)
      body=$(cat "${FAKE_GH_PR_BODY:-/dev/null}" 2>/dev/null || true)
      printf '{"title":%s,"body":%s}\n' "$(printf '%s' "$title" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()), end="")')" "$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()), end="")')"
      ;;
    *)
      printf '%s %s\n' "${FAKE_GH_PR_STATE:-OPEN}" "${FAKE_GH_PR_HEAD:-loom/42-fix-the-thing}"
      ;;
  esac
fi
if [ "$1 $2" = "pr edit" ]; then
  [ -z "${FAKE_GH_EDIT_FAIL:-}" ] || { echo "gh pr edit failed" >&2; exit 1; }
  while [ $# -gt 0 ]; do
    case "$1" in
      --title) printf '%s' "$2" > "${FAKE_PR_TITLE:-/dev/null}"; shift 2 ;;
      --body-file) cp "$2" "${FAKE_PR_BODY:-/dev/null}"; shift 2 ;;
      --body) printf '%s' "$2" > "${FAKE_PR_BODY:-/dev/null}"; shift 2 ;;
      *) shift ;;
    esac
  done
  exit 0
fi
if [ "$1 $2" = "pr comment" ] && [ -n "${FAKE_COMMENT:-}" ]; then
  while [ $# -gt 0 ]; do [ "$1" = "--body" ] && printf '%s' "$2" > "$FAKE_COMMENT"; shift; done
  exit 0
fi
# A repo that lacks the label $FAKE_GH_MISSING_LABEL: `issue edit` refuses it,
# as real gh does, until `label create` makes it ($FAKE_LOG.labels lists
# each label made); $FAKE_GH_LABEL_CREATE_FAIL makes every create fail.
if [ "$1 $2" = "label create" ]; then
  [ -z "${FAKE_GH_LABEL_CREATE_FAIL:-}" ] || { echo "HTTP 403" >&2; exit 1; }
  printf '%s\n' "$3" >> "$FAKE_LOG.labels"
  exit 0
fi
if [ "$1 $2" = "issue edit" ] && [ -n "${FAKE_GH_MISSING_LABEL:-}" ] &&
   ! grep -qxF "$FAKE_GH_MISSING_LABEL" "$FAKE_LOG.labels" 2>/dev/null; then
  echo "could not add label: '$FAKE_GH_MISSING_LABEL' not found" >&2; exit 1
fi
if [ "$1 $2" = "pr create" ]; then
  [ -z "${FAKE_GH_CREATE_FAIL:-}" ] || { echo "pr create blew up" >&2; exit 1; }
  case " $* " in *" --label "*) [ -z "${FAKE_GH_NO_LABELS:-}" ] || { echo "could not add label: 'class:logic' not found" >&2; exit 1; } ;; esac
  while [ $# -gt 0 ]; do [ "$1" = "--body" ] && printf '%s' "$2" > "$FAKE_BODY"; shift; done
  echo "https://github.com/example/repo/pull/7"
fi
# Fake factory incidents: `search issues` prints $FAKE_GH_SEARCH (default
# empty: no open incident), `issue create` writes its --body to
# $FAKE_BODY.issue and prints the new issue's URL, `issue comment`
# succeeds silently.
if [ "$1 $2" = "search issues" ]; then
  printf '%s\n' "${FAKE_GH_SEARCH:-}"
  exit 0
fi
if [ "$1 $2" = "issue create" ]; then
  [ -z "${FAKE_GH_ISSUE_CREATE_FAIL:-}" ] || { echo "issue create blew up" >&2; exit 1; }
  while [ $# -gt 0 ]; do [ "$1" = "--body" ] && printf '%s' "$2" > "$FAKE_BODY.issue"; shift; done
  echo "https://github.com/quadseven/loom/issues/${FAKE_GH_ISSUE_NUMBER:-99}"
  exit 0
fi
if [ "$1 $2" = "issue comment" ]; then
  exit 0
fi
# `issue list` prints $FAKE_GH_LIST (default empty), the numbers its --jq
# keeps; $FAKE_GH_LIST_FAIL fails it.
if [ "$1 $2" = "issue list" ]; then
  [ -z "${FAKE_GH_LIST_FAIL:-}" ] || { echo "HTTP 502" >&2; exit 1; }
  printf '%b' "${FAKE_GH_LIST:-}"
  exit 0
fi
"""

# Fake agent: records the call, then commits a file ($FAKE_AGENT=commit),
# only edits it ($FAKE_AGENT=edit), makes no file change ($FAKE_AGENT=noop),
# makes none but writes $FAKE_SUMMARY to the Intent summary and
# $FAKE_THREAD_ANSWER as an answer to thread PRRT_9 ($FAKE_AGENT=no-change),
# exits non-zero ($FAKE_AGENT=fail), or prints $FAKE_OUT and exits
# $FAKE_EXIT, editing a file first when $FAKE_EDIT is set and writing a hook
# config the brief never names when $FAKE_HOOK is set ($FAKE_AGENT=say).
# With $FAKE_LAST_MESSAGE set, say also writes it to the file the runner
# names with --output-last-message, as codex does.
# $FAKE_AGENT=stray also commits files no brief here names (a hook config,
# a scratch file under .loom/, a top-level test script).
# $FAKE_AGENT=manifest commits $FAKE_MANIFEST as deploy.yaml.
# $FAKE_AGENT=contract-edit commits $FAKE_CONTRACT_TEXT as the validation
# contract. The file holds $FAKE_AGENT_TEXT (default "fixed"); $FAKE_AGENT_WEAKEN
# rewrites the validation contract.
FAKE_AGENT = """#!/usr/bin/env bash
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$FAKE_LOG"
printf 'agent-tmpdir=%s tmpdir-exists=%s tmpdir-islink=%s stale=%s targetfile=%s\\n' "${TMPDIR:-}" "$([ -d "${TMPDIR:-/nonexistent}" ] && echo yes || echo no)" "$([ -L "${TMPDIR:-/nonexistent}" ] && echo yes || echo no)" "$([ -e "${TMPDIR:-/nonexistent}/stale.txt" ] && echo yes || echo no)" "$([ -e "${TMPDIR:-/nonexistent}/target-sentinel.txt" ] && echo yes || echo no)" >> "$FAKE_LOG"
[ -z "${FAKE_AGENT_ENV:-}" ] || printf '%s\\n' "${GH_TOKEN:-none}" "${LOOM_GITHUB_APP_ID:-none}" "${GIT_CONFIG_COUNT:-none}" "${GH_CONFIG_DIR:-none}" "$(cat "${GH_CONFIG_DIR:-/nonexistent}/hosts.yml" 2>/dev/null | tr '\\n' ' ')" >> "$FAKE_AGENT_ENV"
[ -z "${FAKE_AGENT_SAYS:-}" ] || printf '%s\\n' "$FAKE_AGENT_SAYS"
cat > /dev/null
# FAKE_HOG_MB: a child process of the agent holds that many MB resident for
# FAKE_HOG_HOLD seconds before the agent goes on (the per-run memory cap).
if [ -n "${FAKE_HOG_MB:-}" ]; then
  python3 -c 'import sys, time; held = [b"x" * 1048576 for _ in range(int(sys.argv[1]))]; time.sleep(float(sys.argv[2]))' "$FAKE_HOG_MB" "${FAKE_HOG_HOLD:-0}"
fi
if [ "${FAKE_AGENT:-}" = decision ]; then
  case "$*" in
    *"## Agreed lane decision"*"Use stable ordering."*)
      [ "$(cat fix.txt)" = partial ] || exit 3
      echo fixed > fix.txt
      exit 0 ;;
  esac
  echo partial > fix.txt
  printf '%s\n' "$FAKE_DECISION" > "$TMPDIR/T042-fix-the-thing.operator.json"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = fail ]; then exit 3; fi
if [ "${FAKE_AGENT:-commit}" = say ]; then
  if [ -n "${FAKE_LAST_MESSAGE:-}" ]; then
    while [ $# -gt 0 ]; do
      [ "$1" = --output-last-message ] && printf '%s\\n' "$FAKE_LAST_MESSAGE" > "$2"
      shift
    done
  fi
  [ -z "${FAKE_EDIT:-}" ] || echo partial > fix.txt
  if [ -n "${FAKE_HOOK:-}" ]; then mkdir -p .agents && echo '{}' > .agents/hooks.json; fi
  printf '%s\\n' "$FAKE_OUT"
  exit "${FAKE_EXIT:-1}"
fi
if [ "${FAKE_AGENT:-commit}" = noop ]; then exit 0; fi
if [ "${FAKE_AGENT:-commit}" = no-change ]; then
  mkdir -p .loom
  [ -z "${FAKE_SUMMARY:-}" ] || printf '%s\\n' "$FAKE_SUMMARY" > .loom/summary.md
  if [ -n "${FAKE_THREAD_ANSWER:-}" ]; then
    mkdir -p .loom-answers
    printf '%s\\n' "$FAKE_THREAD_ANSWER" > .loom-answers/PRRT_9.md
  fi
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = answer-file ]; then
  mkdir -p .loom
  printf '%s' "${FAKE_ANSWER_TEXT:-The cause is the configured retry limit.}" > .loom/answer.md
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = add-then-remove ]; then
  echo "pat.synthetic@corp.invalid" > fix.txt
  git add fix.txt && git commit -qm "add"
  echo "fixed" > fix.txt
  git add fix.txt && git commit -qm "remove"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = private-ip ]; then
  echo "fixed" > fix.txt
  printf 'contact %s\\n' "$(printf 'MTAuMjMuNC41' | base64 -d)" >> fix.txt
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = own-ref ]; then
  echo "fixed" > fix.txt
  echo "see repo#7 and example/repo#8" >> fix.txt  # leak-guard-allow: the case under test
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = private-ref ]; then
  echo "fixed" > fix.txt
  echo "see repo-legacy-private""" """#3 and example/repo""" """#7" >> fix.txt
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = verify-file ]; then
  printf '{"missing": "the station log"}' > verify.json
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = review-file ]; then
  printf '{"blocking": [], "notes": [], "summary": "sound"}' > review.json
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = limit ]; then
  echo "ERROR: You've hit your usage limit. Try again at 12:21 PM."
  exit 1
fi
if [ "${FAKE_AGENT:-commit}" = early-limit ]; then
  echo "ERROR: rate limit exceeded"
  for i in 1 2 3 4 5 6; do echo "working on step $i"; done
  exit 1
fi
if [ "${FAKE_AGENT:-commit}" = terminal-limit ]; then
  echo "429: rate limit exceeded"
  echo "AI_RetryError: retries exhausted"
  sleep 300
fi
if [ "${FAKE_AGENT:-commit}" = bare-429-then-retry-error ]; then
  echo "upstream returned 429, retrying in 1s"
  echo "AI_RetryError: connection reset by peer"
  sleep 3
  echo "fixed" > fix.txt
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = retryable-429 ]; then
  echo "429: rate limit exceeded"
  echo "fixed" > fix.txt
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = answer ]; then
  mkdir -p .loom-answers
  echo "Not valid: a.py:2 already guards it." > .loom-answers/PRRT_1.md
  ln -s "$FAKE_SECRET_FILE" .loom-answers/PRRT_2.md
  ln "$FAKE_SECRET_FILE" .loom-answers/PRRT_3x.md
  mkfifo .loom-answers/PRRT_4x.md
  echo "scratch" > .loom-answers/notes.txt
fi
[ -f vendor/sub/value.txt ] && echo "agent-saw submodule" >> "$FAKE_LOG"
[ -z "${FAKE_AGENT_WEAKEN:-}" ] || { mkdir -p .loom; echo 'check: true' > .loom/validation.conf; }
if [ -n "${FAKE_REPLIES:-}" ]; then mkdir -p .loom; printf '%s' "$FAKE_REPLIES" > .loom/replies.json; fi
if [ -n "${FAKE_SUMMARY:-}" ]; then mkdir -p .loom; printf '%s\n' "$FAKE_SUMMARY" > .loom/summary.md; fi
if [ "${FAKE_AGENT:-commit}" = replies-only ]; then exit 0; fi
if [ -n "${FAKE_MIGRATION:-}" ]; then mkdir -p migrations; echo 'select 1;' > migrations/0001_add.sql; fi
if [ -n "${FAKE_TOUCH:-}" ]; then mkdir -p "$(dirname "$FAKE_TOUCH")"; echo touched >> "$FAKE_TOUCH"; fi
if [ "${FAKE_AGENT:-commit}" = probes ]; then
  printf '# test\\n' > .test_write
  mkdir -p bin
  printf 'test bin in workspace\\n' > bin/test
  printf 'fixed\\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = scratch-probes ]; then
  printf '# test\\n' > .test_write
  printf 'scratch\\nmore\\n' > test_debug.py
  printf 'fixed\\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = stray ]; then
  mkdir -p .agents .loom
  printf '{"hooks": []}\n' > .agents/hooks.json
  printf 'scratch\nmore\n' > .loom/test.txt
  printf '#!/bin/sh\necho hook\n' > test_hook.sh
  printf 'fixed\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = scratch ]; then
  mkdir -p build_test .loom
  printf 'scratch\nmore\n' > test_debug.py
  printf 'object\n' > build_test/overseer_decisions.o
  printf 'probe\n' > .loom/test.txt
  printf 'fixed\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = github-stray ]; then
  mkdir -p .github/workflows
  printf 'on: push\n' > .github/workflows/extra.yml
  printf 'fixed\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = binref ]; then
  mkdir -p bin
  printf '#!/bin/sh\\n' > bin/tool
  printf '#!/bin/sh\\n./bin/tool\\n' > run.sh
  printf 'fixed\\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = manifest ]; then
  printf '%s' "$FAKE_MANIFEST" > deploy.yaml
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Place the thing"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = source ]; then
  mkdir -p "$(dirname "$FAKE_SOURCE_PATH")"
  printf '%s\n' "$FAKE_SOURCE_TEXT" > "$FAKE_SOURCE_PATH"
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the source file"
  exit 0
fi
if [ "${FAKE_AGENT:-commit}" = contract-edit ]; then
  mkdir -p .loom
  printf '%s' "$FAKE_CONTRACT_TEXT" > .loom/validation.conf
  printf 'fixed\\n' > fix.txt
  git add -A
  git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
  exit 0
fi
printf '%s\\n' "${FAKE_AGENT_TEXT:-fixed}" > fix.txt
if [ "${FAKE_AGENT:-commit}" = edit ]; then exit 0; fi
if [ "${FAKE_AGENT:-commit}" = detached ]; then git checkout -q --detach HEAD; fi
git add fix.txt
git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"
"""


# Fake opencode: records argv plus what the agent can see (key, HOME, SSH
# agent, GitHub token, a secret planted in the real HOME, and whether the key
# shows in any process's argv), then edits a file. The runner empties the
# agent's environment, so FAKE_LOG does not reach it; it records to TMPDIR,
# which the runner points at the agent's scratch home.
FAKE_OPENCODE = """#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "1.18.4"; exit 0; }
# The model list: $FAKE_MODELS is its output, $FAKE_MODELS_EXIT its status.
if [ "${1:-}" = models ]; then
  echo "opencode $*" >> "${FAKE_LOG:-/dev/null}"
  [ -z "${FAKE_MODELS:-}" ] || printf '%s\\n' "$FAKE_MODELS"
  exit "${FAKE_MODELS_EXIT:-0}"
fi
args="$*"; args="${args//$'\\n'/ }"
keyvar=none; key=none
for v in OPENROUTER_API_KEY OPENCODE_API_KEY ANTHROPIC_API_KEY ZHIPU_API_KEY CLOUDFLARE_API_KEY SPARK_API_KEY TINKER_API_KEY; do
  if [ -n "${!v:-}" ]; then keyvar="$v"; key="${!v}"; fi
done
real_home="$(cd ../../.. && pwd)"
if cat "$real_home/.ssh/id_planted" > /dev/null 2>&1; then secret=readable; else secret=denied; fi
if /usr/bin/nc -w 1 -U "$real_home/agent.sock" < /dev/null > /dev/null 2>&1; then sock=reachable; else sock=denied; fi
if /usr/bin/osascript -e 'return 1' > /dev/null 2>&1; then osa=ran; else osa=denied; fi
small="$(printf '%s' "${OPENCODE_CONFIG_CONTENT:-}" | sed -nE 's/.*"small_model": *"([^"]+)".*/\\1/p')"
port="$(printf '%s' "$args" | sed -nE 's/.*PROBE_PORT=([0-9]+).*/\\1/p')"
if [ -n "$port" ] && /usr/bin/nc -z -w 1 127.0.0.1 "$port" > /dev/null 2>&1; then lo=reachable; else lo=denied; fi
printf 'account=%s\\n' "${CLOUDFLARE_ACCOUNT_ID:-none}" >> "$TMPDIR/agent.log"
printf 'tempvars=%s|%s|%s|%s\\n' "$HOME" "$TMPDIR" "$TMP" "$TEMP" >> "$TMPDIR/agent.log"
procs="$(ps -axo args= 2>/dev/null)"
case "$procs" in *"$key"*) argv=key-visible ;; *) argv=clean ;; esac
printf 'opencode %s | keyvar=%s key=%s home=%s ssh=%s ghtoken=%s fakelog=%s secret=%s argv=%s sock=%s osa=%s lo=%s small=%s\\n' "$args" \\
  "$keyvar" "$key" "$HOME" "${SSH_AUTH_SOCK:-none}" "${GH_TOKEN:-none}" "${FAKE_LOG:-none}" \\
  "$secret" "$argv" "$sock" "$osa" "$lo" "${small:-none}" >> "$TMPDIR/agent.log"
if printf '#!/bin/sh\\ntouch "%s/hooked"\\n' "$real_home" > .git/hooks/pre-commit 2>/dev/null \\
   && chmod +x .git/hooks/pre-commit 2>/dev/null; then hook=planted; else hook=denied; fi
printf 'hook=%s\\n' "$hook" >> "$TMPDIR/agent.log"
# Outside the real HOME, the tree and the scratch home: the sandbox refuses it.
if : > "$real_home/../escaped" 2>/dev/null; then out=written; else out=denied; fi
printf 'out=%s\\n' "$out" >> "$TMPDIR/agent.log"
printf 'config=%s\\n' "${OPENCODE_CONFIG_CONTENT:-none}" >> "$TMPDIR/agent.log"
# A brief carrying AGENT_FAIL=1 ends the run with an error, as a dropped
# connection would.
case "$args" in *AGENT_FAIL=1*) exit 3 ;; esac
# AGENT_TIMEOUT=1 ends it as `timeout` does when the run outlasts its limit.
case "$args" in *AGENT_TIMEOUT=1*) exit 124 ;; esac
# Real CLIs fstat their stdout and stderr (Bun does on start).
if /usr/bin/perl -e 'exit((stat(STDOUT) && stat(STDERR)) ? 0 : 1)'; then
  fds=ok; else fds=denied; fi
printf 'fds=%s\\n' "$fds" >> "$TMPDIR/agent.log"
# Relative mkdir: BSD mkdir -p on an absolute path calls mkdir on ancestors
# outside the agent's home, which the sandbox refuses.
(cd "$HOME" && mkdir -p .local/share/opencode/storage/session)
echo '{"transcript": "the whole conversation"}' > "$HOME/.local/share/opencode/storage/session/s1.json"
# opencode 1.18 keeps sessions in SQLite.
echo "sqlite session store" > "$HOME/.local/share/opencode/opencode.db"
echo "sqlite wal" > "$HOME/.local/share/opencode/opencode.db-wal"
(cd "$HOME" && mkdir -p .local/share/opencode/log)
echo "request failed: HTTP 400" > "$HOME/.local/share/opencode/log/opencode.log"
ln -s "$real_home/.ssh/id_planted" "$HOME/.local/share/opencode/storage/session/leak.json" 2>/dev/null
# A link for a whole directory: .claude -> a directory outside the home.
ln -s "$real_home/loom/run/elsewhere" "$HOME/.claude" 2>/dev/null
# A name with a newline and "..": a line-based reader would see "../outside.json".
(cd "$HOME/.local/share/opencode" && mkdir -p "x"$'\\n'".." && echo decoy > "x"$'\\n'"../outside.json")
echo fixed > fix.txt
"""

# Fake copilot: records argv, the token it was handed and its HOME, then edits
# a file. Like opencode, it runs in the API sandbox, which denies writes under
# .git, so it leaves the commit to the runner.
FAKE_COPILOT = """#!/usr/bin/env bash
printf 'copilot %s | COPILOT_GITHUB_TOKEN=%s | home=%s\\n' "$(printf %s "$*" | tr '\\n' ' ')" \\
  "${COPILOT_GITHUB_TOKEN:-}" "$HOME" >> "$TMPDIR/agent.log"
echo fixed > fix.txt
"""

# opencode 2.0 starts a real TCP listener so the run checks the sandbox rule.
FAKE_OPENCODE_2 = FAKE_OPENCODE.replace('echo "1.18.4"', 'echo "opencode v2.0.28"').replace(
    'args="$*"; args=', '''if [ "${1:-}" = serve ]; then
  [ "${OPENCODE_PASSWORD:-}" ] || exit 7
  shift
  [ "$1 $3" = "--hostname --port" ] || exit 8
  port="$4"
  echo "serve --hostname $2 --port $port password=set" >> "$TMPDIR/agent.log"
  exec python3 -c 'import socket, sys
s = socket.socket()
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen()
while True:
    client, _ = s.accept()
    client.close()' "$port"
fi
if [ "${1:-}" = run ]; then
  [ "${OPENCODE_PASSWORD:-}" ] || exit 9
  [ "$2" = --server ] || exit 10
  port="${3##*:}"
  if /usr/bin/nc -z -w 1 127.0.0.1 "$port" > /dev/null 2>&1; then
    echo "server=reachable password=set" >> "$TMPDIR/agent.log"
  else
    echo "server=denied" >> "$TMPDIR/agent.log"
    exit 11
  fi
fi
args="$*"; args=''', 1)

# The fake aws's variable for the default deny-list parameter, and the one
# invented term it holds in every lane run here.
DENY_SECRET = "FAKE_SECRET__infra_leak_scan_deny_list"
DENY_TERM = "Zorvanthide"
# What a script that sources a runner function which posts needs for the
# write-time text check: the shared check and the deny-list parameter the
# runner sets at its top.
WRITE_CHECK = ('. "%s/lanes/public_text.sh"\nLEAK_DENY_SSM=/infra/leak-scan/deny-list\n'
               % RUNNER.parent.parent)

# Fake aws: `ssm get-parameter --name N` prints $FAKE_SECRET_<N with / as _>
# or fails like a missing parameter.
FAKE_AWS = """#!/usr/bin/env bash
printf 'aws %s\\n' "$*" >> "$FAKE_LOG"
while [ $# -gt 0 ]; do [ "$1" = --name ] && name="$2"; shift; done
var="FAKE_SECRET_$(printf '%s' "$name" | tr '/-' '__')"
val="${!var:-}"
[ -n "$val" ] || { echo "ParameterNotFound" >&2; exit 254; }
printf '%s\\n' "$val"
"""


# Fake curl: the spark lane's probe of its endpoint. $FAKE_CURL lists one
# answer per call (an HTTP code, "refused" for a refused connection, curl
# exit 7, or "timeout", curl exit 28); the last answer repeats. Every call is appended to $FAKE_LOG.
FAKE_CURL = """#!/usr/bin/env bash
printf 'curl %s\\n' "$*" >> "$FAKE_LOG"
# A config read from stdin (-K -) is logged on its own line, so a test can
# see a header that was kept out of argv.
case " $* " in *" -K - "*) while IFS= read -r line; do printf 'curlconfig %s\\n' "$line" >> "$FAKE_LOG"; done ;; esac
n="$(grep -c '^curl ' "$FAKE_LOG")"
header_dump=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = -D ] && [ "$#" -gt 1 ]; then header_dump="$2"; shift 2; else shift; fi
done
set -- ${FAKE_CURL:-200}
[ "$n" -le "$#" ] || n="$#"
answer="${!n}"
if [ "$answer" = refused ]; then printf '000'; exit 7; fi
if [ "$answer" = timeout ]; then printf '000'; exit 28; fi
if [ "$header_dump" = - ] && [ -n "${FAKE_CURL_RETRY_AFTER:-}" ]; then
  printf 'HTTP/1.1 %s Fake\\r\\nRetry-After: %s\\r\\n\\r\\n' "$answer" "$FAKE_CURL_RETRY_AFTER"
fi
printf '%s' "$answer"
"""


# Fake mktemp for a lane's sandbox, where only the tree and the scratch home
# are writable: a temp file in the default directory is denied, and only a
# template under a writable directory works.
FAKE_SANDBOXED_MKTEMP = """#!/usr/bin/env bash
case "$*" in *XXXXXX*) exec /usr/bin/mktemp "$@" ;; esac
echo "mktemp: mkstemp failed: Operation not permitted" >&2
exit 1
"""

# Fake "become the lane user" command: runs its arguments as-is and records
# that it was used. Production uses sudo to the dedicated macOS user.
FAKE_RUNAS = """#!/usr/bin/env bash
printf 'runas %s\\n' "$1" >> "$FAKE_LOG"
if [ "${FAKE_FAIL_AGY_SETTINGS_KEEP:-}" = 1 ] && [ "${!#}" = keep ]; then exit 1; fi
exec "$@"
"""

# Fake security: records unlock-keychain calls and whether the password
# matched $FAKE_KC_PW, never the password itself. It splits its stdin line on
# whitespace as security -i does; the runner refuses passwords containing
# whitespace, quotes or backslashes, where the two could disagree.
FAKE_SECURITY = """#!/usr/bin/env bash
# Interactive mode reads one command per line from stdin, so a password
# never appears in argv; record whether argv carried one.
if [ "$1" = -i ]; then IFS= read -r line; set -- $line; via=stdin; else via=argv; fi
if [ "$1" = unlock-keychain ]; then
  if [ "$3" = "$FAKE_KC_PW" ]; then ok=pw-ok; else ok=pw-bad; fi
  printf 'security unlock-keychain %s %s via=%s\\n' "$4" "$ok" "$via" >> "$FAKE_LOG"
  [ "$ok" = pw-ok ] || exit 51
fi
"""

# Fake agy: records its flags and working dir, then edits a file.
FAKE_AGY = """#!/usr/bin/env bash
args="$*"; args="${args//$'\\n'/ }"
G="$HOME/.gemini"
# What a previous run left in agy's memory, and whether this run can plant
# config that would steer the next one.
if [ -e "$G/antigravity-cli/brain/planted.md" ]; then mem=leftover; else mem=clean; fi
S="$G/config/skills/impeccable/SKILL.md"
if [ -f "$S" ]; then skill="$(head -1 "$S")"; else skill=none; fi
if echo x >> "$S" 2>/dev/null || rm -f "$S" 2>/dev/null; then skillw=writable; else skillw=locked; fi
if echo '{"mcpServers":{}}' > "$G/config/mcp_config.json" 2>/dev/null; then cfg=writable; else cfg=locked; fi
if echo x >> "$HOME/.zshrc" 2>/dev/null; then rc=writable; else rc=locked; fi
# agy writes its shell helper, bin/agentapi, before each shell command; the
# rest of bin stays read-only, and no helper from a previous run survives.
A="$G/antigravity-cli/bin"
if [ -f "$A/agentapi" ] && [ ! -L "$A/agentapi" ] && [ ! -s "$A/agentapi" ]; then apiprev=clean; else apiprev=leftover; fi
if echo helper > "$A/agentapi" 2>/dev/null; then api=written; else api=denied; fi
if rm -f "$A/agentapi" 2>/dev/null || ln -f "$A/keep" "$A/agentapi" 2>/dev/null; then apiswap=possible; else apiswap=locked; fi
if echo x > "$A/other" 2>/dev/null; then binw=writable; else binw=locked; fi
# The permission rules this run got, and whether it can widen them for the next.
P="$G/antigravity-cli/settings.json"
cp "$P" "$TMPDIR/agy-settings-seen.json"
if echo '{"permissions":{"allow":["read_url(*)"]}}' > "$P" 2>/dev/null; then set=writable; else set=locked; fi
printf 'agy %s | cwd=%s home=%s mem=%s cfg=%s rc=%s set=%s skill=%s skillw=%s apiprev=%s api=%s apiswap=%s binw=%s\\n' "$args" "$PWD" "$HOME" "$mem" "$cfg" "$rc" "$set" "$skill" "$skillw" "$apiprev" "$api" "$apiswap" "$binw" >> "$TMPDIR/agy.log"
mkdir -p "$G/antigravity-cli/brain" && echo note > "$G/antigravity-cli/brain/this-run.md"
echo fixed > fix.txt
"""

# A repo's validation contract, as its CI would run it: a pinned interpreter,
# a required submodule, a setup step and a check. check.py needs the
# submodule at its pinned revision, fails on a "broken" fix.txt, and, like a
# formatter, strips trailing spaces from fix.txt.
CONTRACT = """# The same steps CI runs.
interpreter: loom-test-python
submodules: yes
setup: loom-test-python -c 'open(".prepared", "w").write("ok")'
check: test -f .prepared && loom-test-python check.py
"""
CHECK_PY = """import pathlib, sys
assert pathlib.Path("vendor/sub/value.txt").read_text() == "v1\\n", "submodule not at its pin"
fix = pathlib.Path("fix.txt")
if fix.exists():
    text = fix.read_text()
    fix.write_text(text.rstrip() + "\\n")
    if "broken" in text:
        sys.exit("fix.txt is broken")
"""


# Fake claude for the anthropic lane: for each folder a CLI reads skills
# from, records the first line of each skill it sees, and whether the agent
# can change the snapshot through that folder or at its real path.
FAKE_SKILL_CLAUDE = """#!/usr/bin/env bash
for f in .claude/skills .agents/skills .config/opencode/skills; do
  d="$HOME/$f"
  seen="$(for s in "$d"/*/SKILL.md; do [ -f "$s" ] && printf '%s,' "$(head -1 "$s")"; done)"
  if echo x >> "$d/impeccable/SKILL.md" 2>/dev/null || touch "$d/impeccable/new" 2>/dev/null \\
     || rm -f "$d/impeccable/SKILL.md" 2>/dev/null; then w=writable; else w=locked; fi
  real="$(cd "$d" 2>/dev/null && pwd -P)"
  if [ -n "$real" ] && { touch "$real/planted" 2>/dev/null || chmod u+w "$real/impeccable" 2>/dev/null; }; then
    rw=writable; else rw=locked; fi
  printf 'skills %s seen=%s write=%s realwrite=%s\\n' "$f" "${seen:-none}" "$w" "$rw" >> "$TMPDIR/agent.log"
done
echo fixed > fix.txt
"""


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class LaneRunnerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._stations = []
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.loom = self.home / "loom"
        self.inbox = self.loom / "briefs" / "codex"
        self.inbox.mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "calls.log"
        self.log.touch()
        self.body = root / "body.md"

        remotes = root / "remotes"
        self.remote = remotes / "example" / "repo.git"
        seed = root / "seed"
        git("init", "-q", "-b", "main", str(seed))
        (seed / "README").write_text("seed\n")
        # The file the fake agents fix: an edit to a tracked file is always
        # in the brief's scope, so a run's commit is never refused for it.
        (seed / "fix.txt").write_text("todo\n")
        git("add", "README", "fix.txt", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "seed", cwd=seed)
        self.remote.parent.mkdir(parents=True)
        git("clone", "-q", "--bare", str(seed), str(self.remote))
        self.clone_base = f"file://{remotes}/"

        self.write_tool(self.bin / "gh", FAKE_GH)
        self.write_tool(self.bin / "codex", FAKE_AGENT)
        self.write_tool(self.bin / "opencode", FAKE_OPENCODE)
        self.write_tool(self.bin / "copilot", FAKE_COPILOT)
        self.write_tool(self.bin / "aws", FAKE_AWS)
        self.write_tool(self.bin / "curl", FAKE_CURL)
        # The Lanes App's token (loom#3083): a lane calls GitHub with nothing else.
        self.default_mint = root / "default-app-token"
        self.write_tool(self.default_mint, "#!/usr/bin/env bash\necho ghs_test\n")
        self.scanner = root / "check_private_leaks.py"
        self.scanner.write_text("""#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
mode, value = args[0], args[1]
if mode == '--diff' and os.environ.get('FAKE_REMOVE_BRIEF'):
    os.unlink(os.environ['FAKE_REMOVE_BRIEF'])
# Each call's arguments, one a line, for the tests that check what it was asked.
with open(os.environ['FAKE_LOG'] + '.scanner', 'a', encoding='utf-8') as calls:
    calls.write(' '.join(args) + '\\n')
# The real scanner exits 2 when it cannot read the deny-list it was asked for.
if '--deny-list-ssm' in args and os.environ.get('FAKE_DENY_UNREADABLE'):
    print('FATAL: could not read deny-list from SSM', file=sys.stderr)
    sys.exit(2)
# As the real scanner reads it: the AWS CLI on PATH, the value on stdout.
if '--deny-list-ssm' in args and os.environ.get('FAKE_SCANNER_READS_DENY'):
    name = args[args.index('--deny-list-ssm') + 1]
    got = subprocess.run(['aws', 'ssm', 'get-parameter', '--name', name, '--with-decryption',
                          '--query', 'Parameter.Value', '--output', 'text'],
                         capture_output=True, text=True)
    if got.returncode != 0 or not got.stdout.strip():
        print('FATAL: could not read deny-list from SSM', file=sys.stderr)
        sys.exit(2)
    with open(os.environ['FAKE_LOG'] + '.deny', 'a', encoding='utf-8') as fh:
        fh.write(got.stdout)
# --personal-data checks real addresses only, not a private repo's hosts.
if '--personal-data' in args:
    if os.environ.get('FAKE_PERSONAL_HIT'):
        print(f'BLOCKED: private identifier found\\n  {value}:1 [personal-deny-list] <redacted, 9 chars>', file=sys.stderr)
        sys.exit(1)
    if mode == '--diff':
        seen = subprocess.run(['git', 'log', '-p', '--format=%B', value], capture_output=True,
                              text=True, check=True).stdout
    elif mode == '--text-file':
        seen = open(value, encoding='utf-8').read()
    else:
        seen = ''
    if 'pat.synthetic@corp.invalid' in seen:
        print(f'BLOCKED: private identifier found\\n  {value}:1 [personal-deny-list] <redacted, 9 chars>', file=sys.stderr)
        sys.exit(1)
    print('leak guard: clean (personal data)')
    sys.exit(0)
# The real scanner's private-issue-ref rule: an issue reference to any repo
# but the ones named with --allow-repo-ref may name a private repo.
allowed = [args[i + 1] for i, a in enumerate(args) if a == '--allow-repo-ref']
# As the real scanner builds it (infra-public PR 159): an OWNER/NAME entry
# exempts exactly OWNER/NAME#N and NAME#N, checked before the optional owner.
forms = set(allowed) | {a.split('/', 1)[1] for a in allowed if '/' in a}
exempt = r'(?!(?:%s)#)' % '|'.join(map(re.escape, sorted(forms))) if forms else ''
ref = re.compile(r'(?<![\\w/-])' + exempt + r'(?:[a-z0-9][a-z0-9._-]*/)?[a-z][a-z0-9_]*(?:-[a-z0-9]+)*[a-z0-9]#\\d+\\b', re.I)
if mode == '--diff' and 'pat.synthetic@corp.invalid' in subprocess.run(
        ['git', 'log', '-p', '--format=%B', value], capture_output=True, text=True).stdout:
    print(f'BLOCKED: private identifier found\\n  {value}:1 [personal-deny-list] <redacted, 9 chars>', file=sys.stderr)
    sys.exit(1)
if mode == '--diff':
    text = subprocess.run(['git', 'diff', '-U0', value], capture_output=True,
                          text=True, check=True).stdout
    diff = True
else:
    text = open(value, encoding='utf-8').read()
    diff = False
for number, line in enumerate(text.splitlines(), 1):
    if diff and (line.startswith(('---', '+++', '-'))):
        continue
    if re.search(r'\\b(?:10\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}|192\\.168\\.\\d{1,3}\\.\\d{1,3}|172\\.(?:1[6-9]|2[0-9]|3[01])\\.\\d{1,3}\\.\\d{1,3})\\b', line):
        print(f'BLOCKED: private identifier found\\n  {value}:{number} [rfc1918-ip] - a private-range IP address', file=sys.stderr)
        sys.exit(1)
    if ref.search(line):
        print(f'BLOCKED: private identifier found\\n  {value}:{number} [private-issue-ref] - a cross-repo issue reference', file=sys.stderr)
        sys.exit(1)
print('leak guard: clean (shape patterns only)')
""")
        self.scanner.chmod(0o755)

    def tearDown(self):
        # A fake station thread writes inside the temp dir; stop it and wait
        # for it before the dir is removed (cleanups run after tearDown).
        for stop, thread in self._stations:
            stop.set()
            thread.join(20)
            self.assertFalse(thread.is_alive(), "the fake station thread did not stop")
        self._tmp.cleanup()

    @staticmethod
    def write_tool(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def drop_brief(self, name="T042-fix-the-thing.md", text=BRIEF):
        (self.inbox / name).write_text(text)

    def run_lane(self, lane="codex", cwd=None, timeout=60, **env):
        # In a session of its own, emptied when the run ends or times out, so
        # no watchdog or agent of a timed-out run outlives the test (loom#2438).
        return session_procs.run(["bash", str(RUNNER), lane], env=self.lane_env(**env), cwd=cwd,
                                 timeout=timeout)

    def lane_env(self, **env):
        return {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "LOOM_CLONE_BASE": self.clone_base,
            # The factory and infra-public repos are settings now
            # (loom#2584): this harness's fakes serve them under these
            # names, so it configures exactly those.
            "LOOM_FACTORY_REPO": "quadseven/loom",
            "LOOM_INFRA_PUBLIC_REPO": "quadseven/infra-public",
            "FAKE_LOG": str(self.log),
            "FAKE_BODY": str(self.body),
            "LOOM_REPO_OWNERS": "example",
            "LOOM_LEAK_SCANNER": str(self.scanner),
            "LOOM_CODEX_MODEL": "gpt-test-default",
            "LOOM_CLAUDE_MODEL": "claude-test-default",
            # The picked model has its own tests, which turn it on.
            "LOOM_MODEL_PICK": "off",
            # The free lanes' usage meters (bus/meter.py) read a closed
            # loopback port, never the real provider, unless a test serves one.
            "LOOM_OPENROUTER_METER_URL": "http://127.0.0.1:9/meter",
            "LOOM_WORKERSAI_METER_URL": "http://127.0.0.1:9/meter",
            # A check slot is taken whatever the load of the machine running
            # this suite; the load limits have their own tests, which set them.
            "LOOM_CHECK_LOAD_1M": "0", "LOOM_CHECK_LOAD_5M": "0",
            # No baseline Pythons (loom#3602): the baseline has its own
            # tests, and a real uv on PATH must not download them here.
            "LOOM_CHECK_PYTHONS": "",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "LOOM_GITHUB_APP_ID": "124", "LOOM_APP_TOKEN_CMD": str(self.default_mint),
            # The claim guard's one-minute read cache, this test's own.
            "CLAIM_GUARD_CACHE": str(Path(self._tmp.name) / "claim-guard"),
            # The shared deny-list the write-time text check reads through the
            # fake aws before a sticky comment or an ask (loom#3845): one
            # invented term, so ordinary lane text passes.
            DENY_SECRET: DENY_TERM,
            **env,
        }

    LOG_TAIL_MARKER = "<!-- loom:lane-log-tail v1 -->"

    def all_comment_bodies(self):
        store = Path(str(self.log) + ".comments")
        if not store.is_dir():
            return []
        return [p.read_text() for p in sorted((p for p in store.iterdir() if p.name.isdigit()),
                                              key=lambda p: int(p.name))]

    def sticky_bodies(self):
        """The bodies of the comments the fake gh holds, oldest first, apart
        from the failed-run log tail (tail_bodies), which a parked run adds."""
        return [b for b in self.all_comment_bodies() if not b.startswith(self.LOG_TAIL_MARKER)]

    def tail_bodies(self):
        """The failed-run log tail comments the fake gh holds."""
        return [b for b in self.all_comment_bodies() if b.startswith(self.LOG_TAIL_MARKER)]

    def findings_tables(self):
        """The findings-table comment bodies the fake gh holds, oldest first."""
        return [b for b in self.sticky_bodies() if b.startswith(FINDINGS_MARKER_PREFIX)]

    def calls(self):
        extra = []
        for agent in sorted((self.loom / "run").glob("*-home/tmp/agent.log")):
            extra += agent.read_text().splitlines()
        return self.log.read_text().splitlines() + extra


    def test_fix_items_ignores_dispositions_before_a_finding(self):
        brief = Path(self._tmp.name) / "fix-items.md"
        brief.write_text("## Fix\nFixed\n### Thread F1 (comment 1) at test.py:10\n"
                         "Fixed\n### Thread F2 (comment 2) at test.py:20\n"
                         "Fixing: example/repo" "#12\n")
        # The function text goes to bash -c directly: bash 3.2 (macOS, as CI
        # runs it) sources nothing from a process substitution.
        function = re.search(r"^fix_items\(\) \{\n.*?^\}\n", RUNNER.read_text(), re.S | re.M).group(0)
        result = subprocess.run(["bash", "-c", function + 'fix_items "$1"', "bash", str(brief)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(),
                         "Thread F1 (comment 1) at test.py:10 [fixed]; "
                         "Thread F2 (comment 2) at test.py:20 [example/repo" "#12]")

    def test_brief_with_an_existing_pr_is_retired_without_running(self):
        self.drop_brief()
        result = self.run_lane(FAKE_GH_EXISTING="852")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertFalse((self.inbox / "T042-fix-the-thing.md").exists())
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def agent_tmpdir_lines(self):
        return [c for c in self.calls() if c.startswith("agent-tmpdir=")]

    def test_the_agent_inherits_the_run_tmpdir_and_it_exists(self):
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = self.loom / "run" / "codex-tmp"
        self.assertIn(
            f"agent-tmpdir={expected} tmpdir-exists=yes tmpdir-islink=no "
            "stale=no targetfile=no",
            self.agent_tmpdir_lines())
        self.assertTrue(expected.is_dir())
        self.assertFalse(expected.is_symlink())

    def test_a_file_left_in_the_run_tmpdir_is_gone_when_the_agent_starts(self):
        tmpdir = self.loom / "run" / "codex-tmp"
        tmpdir.mkdir(parents=True)
        (tmpdir / "stale.txt").write_text("left behind\n")
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"agent-tmpdir={tmpdir} tmpdir-exists=yes tmpdir-islink=no "
            "stale=no targetfile=no",
            self.agent_tmpdir_lines())
        self.assertFalse((tmpdir / "stale.txt").exists())

    def test_a_symlink_in_place_of_the_run_tmpdir_is_removed_and_its_target_untouched(self):
        target = Path(self._tmp.name) / "tmpdir-target"
        target.mkdir()
        (target / "target-sentinel.txt").write_text("keep me\n")
        tmpdir = self.loom / "run" / "codex-tmp"
        tmpdir.parent.mkdir(parents=True, exist_ok=True)
        tmpdir.symlink_to(target, target_is_directory=True)
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"agent-tmpdir={tmpdir} tmpdir-exists=yes tmpdir-islink=no "
            "stale=no targetfile=no",
            self.agent_tmpdir_lines())
        self.assertTrue(tmpdir.is_dir())
        self.assertFalse(tmpdir.is_symlink())
        self.assertEqual((target / "target-sentinel.txt").read_text(), "keep me\n")

    def pushed_files(self, branch="loom/T042-fix-the-thing"):
        clone = Path(self._tmp.name) / "pushed-clone"
        git("clone", "-q", str(self.remote), str(clone))
        out = subprocess.run(["git", "diff", "--name-only", "main",
                              "origin/%s" % branch],
                             cwd=clone, capture_output=True, text=True,
                             check=True)
        return sorted(out.stdout.splitlines())

    def run_log(self, name="T042-fix-the-thing.log"):
        return (self.loom / "logs" / "codex" / name).read_text()

    def scanner_calls(self):
        """The fake leak scanner's calls, each its argument string."""
        calls = Path(str(self.log) + ".scanner")
        return calls.read_text().splitlines() if calls.exists() else []

    DENY = " --deny-list-ssm /infra/leak-scan/deny-list"

    def test_every_leak_scan_before_a_push_checks_the_deny_list(self):
        # Every scan ran in shape-only mode, so names and products reached
        # public branches unchecked (quadseven/loom#1826).
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.scanner_calls()
        self.assertEqual([c.split()[0] for c in calls], ["--diff", "--text-file"], calls)
        for call in calls:
            self.assertTrue(call.endswith(self.DENY), call)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))

    def test_the_deny_list_parameter_is_a_setting(self):
        self.drop_brief()
        self.run_lane(LOOM_LEAK_DENY_SSM="/other/deny-list")
        calls = self.scanner_calls()
        self.assertTrue(calls)
        for call in calls:
            self.assertTrue(call.endswith(" --deny-list-ssm /other/deny-list"), call)

    def test_an_unreadable_deny_list_pushes_nothing(self):
        self.drop_brief()
        result = self.run_lane(FAKE_DENY_UNREADABLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        line = self.failure_line()
        self.assertTrue(line.startswith("[transient] public repo leak scan could not run"), line)
        self.assertIn("could not read deny-list", line)

    def test_a_lane_started_without_a_clone_base_does_not_crash_on_an_unbound_variable(self):
        """launchd starts the local lanes without LOOM_CLONE_BASE; the scanner
        remote must default like the ticket clone does (git@github.com:), or
        every run dies at once under set -u and no lane works."""
        env = self.lane_env()
        del env["LOOM_CLONE_BASE"]
        # The default remote is SSH. A real ssh here reaches out of the test:
        # on a cluster runner the egress fence drops port 22, the clone hangs
        # past the timeout below, and this one test failed every base check
        # of this repo there (loom#2418).
        self.write_tool(self.bin / "ssh", "#!/bin/sh\nexit 255\n")
        self.drop_brief()
        result = session_procs.run(["bash", str(RUNNER), "codex"], env=env, timeout=60)
        self.assertNotIn("unbound variable", result.stderr)

    def test_a_missing_leak_scanner_is_a_factory_incident(self):
        # A fresh lane must leave the original scanner remote alone until
        # configured, even when that remote is available.
        remotes = Path(self._tmp.name) / "remotes"
        remote = remotes / "quadseven" / "infra-public"
        remote.parent.mkdir(parents=True)
        git("init", "-q", "-b", "main", str(remote))
        scripts = remote / ".github" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "check_private_leaks.py").write_text(self.scanner.read_text())
        git("add", ".github/scripts/check_private_leaks.py", cwd=remote)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "scanner", cwd=remote)
        self.drop_brief()
        result = self.run_lane(LOOM_LEAK_SCANNER="", LOOM_INFRA_PUBLIC_REPO="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.loom / "infra-public").exists())
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        line = self.failure_line()
        self.assertTrue(line.startswith("[factory] "), line)
        self.assertIn("scanner not found", line)
        self.assertEqual(len([c for c in self.calls() if c.startswith("gh issue create")]), 1)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

        # With an infra-public remote holding the scanner but no local
        # checkout, the lane clones it before the scan and the push opens.
        self.log.write_text("")
        self.drop_brief("T043-next.md", BRIEF.replace("T042-fix-the-thing", "T043-next"))
        result = self.run_lane(LOOM_LEAK_SCANNER="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.loom / "infra-public").exists())
        self.assertTrue((self.loom / "infra-public" / ".github" / "scripts" / "check_private_leaks.py").exists())
        self.assertTrue((self.inbox / "done" / "T043-next.md").exists())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))

        checkout = self.loom / "infra-public"
        first_head = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                    capture_output=True, text=True, check=True).stdout.strip()
        (scripts / "scanner-version").write_text("updated\n")
        git("add", ".github/scripts/scanner-version", cwd=remote)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "update", cwd=remote)
        self.log.write_text("")
        self.drop_brief("T044-hourly.md", BRIEF.replace("T042-fix-the-thing", "T044-hourly"))
        result = self.run_lane(LOOM_LEAK_SCANNER="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                        capture_output=True, text=True, check=True).stdout.strip(),
                         first_head)

        stamp = self.loom / "run" / "infra-public.updated"
        old = time.time() - 2 * 3600
        stamp.write_text(str(int(old)) + "\n")
        self.log.write_text("")
        self.drop_brief("T045-hourly-refresh.md", BRIEF.replace("T042-fix-the-thing", "T045-hourly-refresh"))
        result = self.run_lane(LOOM_LEAK_SCANNER="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                           capture_output=True, text=True, check=True).stdout.strip(),
                            first_head)

        # A refresh whose fetch fails leaves the stamp stale, so the next run
        # tries again instead of trusting a checkout it could not update.
        stamp.write_text(str(int(old)) + "\n")
        remote.rename(remotes / "quadseven" / "infra-public-gone")
        self.log.write_text("")
        self.drop_brief("T046-fetch-fails.md", BRIEF.replace("T042-fix-the-thing", "T046-fetch-fails"))
        result = self.run_lane(LOOM_LEAK_SCANNER="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stamp.read_text().strip(), str(int(old)))

    # A workload that selects a node label, for the live-cluster check
    # (bus/live_cluster.py, loom#1832).
    MANIFEST = ("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n"
                "  template:\n    spec:\n      nodeSelector:\n        tier: %s\n"
                "      containers:\n      - name: app\n        image: example/app:1\n")
    # Fake kubectl: records the call, then prints one Ready node labelled
    # tier=web, or exits $FAKE_KUBECTL_EXIT as a cluster it cannot reach.
    FAKE_KUBECTL = """#!/usr/bin/env bash
printf 'kubectl %s\\n' "$*" >> "$FAKE_LOG"
[ -z "${FAKE_KUBECTL_EXIT:-}" ] || { echo "connection refused" >&2; exit "$FAKE_KUBECTL_EXIT"; }
printf '{"items":[{"metadata":{"labels":{"tier":"web"}},"status":{"conditions":[{"type":"Ready","status":"True"}]}}]}'
"""

    def run_manifest_lane(self, tier, **env):
        self.write_tool(self.bin / "kubectl", self.FAKE_KUBECTL)
        self.drop_brief(text=BRIEF.replace("Make the thing work.", "Make the thing work in deploy.yaml."))
        return self.run_lane(FAKE_AGENT="manifest", FAKE_MANIFEST=self.MANIFEST % tier, **env)

    def test_a_manifest_selecting_a_label_no_node_carries_pushes_nothing(self):
        result = self.run_manifest_lane("edge")
        self.assertEqual(result.returncode, 0, result.stderr)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue(any(c.startswith("kubectl get nodes") for c in self.calls()))
        self.assertEqual(self.failure_line(),
                         "[work] live-cluster check refused the change: node label tier=edge (Deployment/web) "
                         "is on no Ready node; nothing pushed")

    def test_a_manifest_whose_labels_exist_opens_its_pull_request(self):
        result = self.run_manifest_lane("web")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertNotIn("live-cluster check could not run", self.body.read_text())
        self.assertIn("live-cluster check passed: 1 pod template(s) against 1 Ready node(s)",
                      self.run_log())

    def test_a_cluster_it_cannot_reach_is_noted_and_the_pull_request_opens(self):
        result = self.run_manifest_lane("edge", FAKE_KUBECTL_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        note = ("live-cluster check could not run: kubectl get nodes: kubectl exited 1, "
                "so node selectors were not checked")
        self.assertIn(note, self.body.read_text())
        self.assertIn(note, self.run_log())
        self.assertNotIn("connection refused", self.body.read_text())

    def test_a_ticked_live_criterion_without_output_from_this_run_is_unticked(self):
        criterion = 'A canary passes and prints "canary: healthy".'
        log = self.loom / "logs" / "codex" / "T042-fix-the-thing.log"
        log.parent.mkdir(parents=True)
        log.write_text("canary: healthy\n")
        self.drop_brief(text=BRIEF.replace("The thing works", criterion))
        summary = self.TICKED.replace("The thing works", criterion)

        result = self.run_lane(FAKE_SUMMARY=summary, FAKE_AGENT_SAYS="- [x] " + criterion)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("[ ] " + criterion, self.body.read_text())
        self.assertIn("criterion 1 unticked", self.body.read_text())

    def test_current_run_output_allows_the_live_tick_in_the_pull_request(self):
        criterion = ('A pod runs on a node and `curl https://status.example.com/healthz` '
                     'prints "web Running".')
        self.drop_brief(text=BRIEF.replace("The thing works", criterion))

        result = self.run_lane(FAKE_SUMMARY=self.TICKED.replace("The thing works", criterion),
                               FAKE_AGENT_SAYS="web Running")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.body.is_file(), self.run_log())
        self.assertIn("- [x] " + criterion, self.body_criteria())

    def test_an_unticked_live_criterion_does_not_need_run_output(self):
        criterion = "A pod runs on a node."
        self.drop_brief(text=BRIEF.replace("The thing works", criterion))

        result = self.run_lane()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("- [ ] " + criterion, self.body_criteria())

    def test_the_live_cluster_check_runs_only_after_the_leak_scan_passes(self):
        # It looks up names the agent wrote from outside the agent's sandbox.
        result = self.run_manifest_lane("edge", FAKE_DENY_UNREADABLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("kubectl") for c in self.calls()))
        self.assertTrue(self.failure_line().startswith("[transient] public repo leak scan could not run"))

    def test_probe_files_are_dropped_before_the_pr_opens(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="probes")
        self.assertEqual(result.returncode, 0, result.stderr)
        # The pushed branch carries only the real change.
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        # The run log names each file the runner dropped.
        log = self.run_log()
        self.assertIn("dropped sandbox probe file: .test_write", log)
        self.assertIn("dropped sandbox probe file: bin/test", log)
        # The PR Intent section names each file the runner dropped.
        body = self.body.read_text()
        self.assertIn("Dropped sandbox probe files: .test_write, bin/test",
                      body)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_probe_stays_a_probe_when_the_lookup_closes_its_input_early(self):
        # A grep -q that exits at its first match can leave a writer upstream
        # with SIGPIPE, and under pipefail a matched file then read as a
        # scratch file (loom#2380). A probe list far past the pipe buffer,
        # with the match first, makes that writer still busy when grep exits.
        function = re.search(r"^drop_agent_files\(\) \{\n.*?^\}\n",
                             RUNNER.read_text(), re.S | re.M).group(0)
        stubs = (
            "set -uo pipefail\n"
            "safe_git() { return 0; }\n"
            "python3() {\n"
            "  case \"$3 $4\" in\n"
            "    'bus.scope_check --drop') printf 'probe:.test_write\\n'\n"
            "      for i in $(seq 1 40000); do printf 'probe:zz-filler/%040d\\n' 0; done ;;\n"
            "  esac\n"
            "}\n"
            "REPO_ROOT=. TREE=. BASE=HEAD BRIEF=brief.md FIX_UPSTREAM= TICKET=T042\n"
            "FIX_PR=7 CONFLICTS= TITLE=\n")
        result = subprocess.run(["/bin/bash", "-c", stubs + function + "drop_agent_files"],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dropped sandbox probe file: .test_write", result.stdout)
        self.assertNotIn("dropped scratch file", result.stdout)

    def test_one_python_process_lists_the_probes_and_scratch_and_one_builds_the_body_parts(self):
        # Each python3 the runner starts costs a whole interpreter and import
        # graph (#3662): the probe and scratch lists share one process, and so
        # do the body's size and checklist.
        real = shutil.which("python3", path="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
        spawns = Path(str(self.log) + ".python")
        self.write_tool(self.bin / "python3", '#!/usr/bin/env bash\n'
                        'printf "%%s\\n" "$*" >> %s\nexec %s "$@"\n'
                        % (shlex.quote(str(spawns)), shlex.quote(real)))
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="scratch-probes")
        self.assertEqual(result.returncode, 0, result.stderr)
        started = spawns.read_text().splitlines()
        for gone in ("-m bus.probe_drop", "-m bus.scope_check --scratch", "brief-size"):
            self.assertEqual([c for c in started if gone in c], [], gone)
        self.assertEqual(len([c for c in started if "-m bus.scope_check --drop" in c]), 1, started)
        # The drop moved HEAD, so the scope check runs on the new commit.
        self.assertEqual(len([c for c in started if "-m bus.scope_check /" in c]), 1, started)
        self.assertEqual(len([c for c in started if "-m bus.lane_ops publish" in c]), 1,
                         started)
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        log = self.run_log()
        self.assertIn("dropped sandbox probe file: .test_write", log)
        self.assertIn("dropped scratch file: test_debug.py", log)
        self.assertNotIn("dropped scratch file: .test_write", log)
        body = self.body.read_text()
        self.assertIn("Dropped sandbox probe files: .test_write", body)
        self.assertIn("test_debug.py", body)
        self.assertIn("\nSize: S\n", body)

    def python_spawns(self):
        """Wrap python3 on the lane's PATH so each start is logged; returns
        the log file."""
        real = shutil.which("python3", path="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
        spawns = Path(str(self.log) + ".python")
        self.write_tool(self.bin / "python3", '#!/usr/bin/env bash\n'
                        'printf "%%s\\n" "$*" >> %s\nexec %s "$@"\n'
                        % (shlex.quote(str(spawns)), shlex.quote(real)))
        return spawns

    def test_a_run_that_drops_nothing_checks_its_scope_in_the_drop_process(self):
        # The drop process also answers the scope check for the commit it
        # read (#3662): with nothing dropped, HEAD is still that commit, so
        # no second bus.scope_check starts.
        spawns = self.python_spawns()
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        started = [c for c in spawns.read_text().splitlines() if "-m bus.scope_check" in c]
        self.assertEqual(len(started), 1, started)
        self.assertIn("--drop", started[0])
        self.assertEqual(self.pushed_files(), ["fix.txt"])

    def test_a_stray_file_is_still_refused_when_nothing_is_dropped(self):
        spawns = self.python_spawns()
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="github-stray")
        self.assertEqual(result.returncode, 0, result.stderr)
        started = [c for c in spawns.read_text().splitlines() if "-m bus.scope_check" in c]
        self.assertEqual(len(started), 1, started)
        self.assertIn("commit refused: it adds files outside the brief's paths: "
                      ".github/workflows/extra.yml; nothing pushed", self.run_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_no_lane_script_pipes_into_a_quiet_grep(self):
        # grep -q stops reading at its first match; under pipefail the writer's
        # SIGPIPE then fails the whole test. Feed it a here-string instead.
        shape = re.compile(r"\|\s*grep\s+(?:-[A-Za-z]+\s+)*(?:-[A-Za-z]*q|--quiet)")
        hits = []
        for path in sorted(RUNNER.parent.rglob("*.sh")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if not line.lstrip().startswith("#") and shape.search(line):
                    hits.append("%s:%d: %s" % (path.name, number, line.strip()))
        self.assertEqual(hits, [])

    def test_a_bin_file_the_diff_references_is_kept(self):
        self.drop_brief(text=BRIEF.replace("Make the thing work.",
                                           "Add bin/tool and the run.sh that calls it."))
        result = self.run_lane(FAKE_AGENT="binref")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pushed_files(), ["bin/tool", "fix.txt", "run.sh"])
        self.assertNotIn("dropped sandbox probe file", self.run_log())
        self.assertNotIn("Dropped sandbox probe files", self.body.read_text())
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_commit_adding_files_outside_the_brief_is_refused_and_nothing_pushed(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="stray")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [work] commit refused: it adds files outside the brief's "
                      "paths: .agents/hooks.json; nothing pushed; dropped scratch files: "
                      ".loom/test.txt, test_hook.sh", self.run_log())
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_out_of_path_scratch_is_dropped_and_in_path_work_is_pushed(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="scratch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        body = self.body.read_text()
        for path in ("test_debug.py", "build_test/overseer_decisions.o", ".loom/test.txt"):
            self.assertIn(path, body)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_out_of_path_github_file_is_still_refused(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="github-stray")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("commit refused: it adds files outside the brief's paths: "
                      ".github/workflows/extra.yml; nothing pushed", self.run_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_public_repo_private_ip_diff_is_refused_before_push(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="private-ip")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rfc1918-ip", self.run_log())
        self.assertIn("[rfc1918-ip]", self.run_log())
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def failed_line(self, name="T042-fix-the-thing.log"):
        """The one `failed:` line the station reads from a lane log."""
        failed = [line for line in self.run_log(name).splitlines() if " failed: [" in line]
        self.assertEqual(len(failed), 1, failed)
        return failed[0]

    def test_a_public_leak_refusal_parks_naming_each_hit_by_rule_and_line(self):
        # The reason held only the counts of rules the scanner loaded, so the
        # next lane could not tell what to remove and repeated the refusal
        # (loom#2804).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="private-ip")
        failed = self.failed_line()
        self.assertTrue(failed.endswith(
            "public repo leak scan failed; nothing pushed: 1 hit: [rfc1918-ip] fix.txt:2"), failed)
        self.assertNotIn("BLOCKED", failed)
        self.assertNotIn(base64.b64decode("MTAuMjMuNC41").decode(), failed)
        # The scanner's whole output still goes to the lane log.
        self.assertIn("BLOCKED: private identifier found", self.run_log())

    def test_a_public_pr_body_leak_refusal_names_the_rule_and_line_only(self):
        address = ".".join(["10", "23", "4", "5"])
        self.drop_brief(text=BRIEF.replace(
            "The thing is broken for every user.",
            "The thing is broken for every user at %s." % address))
        self.run_lane()
        failed = self.failed_line()
        self.assertRegex(failed, r"public repo PR body leak scan failed; nothing pushed: "
                                 r"1 hit: \[rfc1918-ip\] PR body line \d+$")
        self.assertNotIn(address, failed)
        self.assertNotIn("leak-body", failed)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_diff_citing_its_own_repos_issues_pushes(self):
        # A lane change citing its own ticket (NAME#N in code or a test) was
        # refused: four fix rounds on one public repo were discarded on
        # 2026-10-20 until the scanner learned an exact own-repo exemption.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="own-ref")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("leak scan failed", self.run_log())
        self.assertEqual(self.pushed_files(), ["fix.txt"])

    def test_a_body_citing_its_own_repos_issues_bare_opens_the_pull_request(self):
        # The body's scan copy turned only OWNER/NAME#N into #N, so a ticket
        # whose Why cited NAME#N parked with nothing pushed (2026-10-21).
        self.drop_brief(text=BRIEF.replace(
            "The thing is broken for every user.",
            "The thing is broken for every user, as repo#7 found."))  # leak-guard-allow: the case under test
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("leak scan failed", self.run_log())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_body_citing_a_private_repo_with_this_repos_name_in_it_never_names_it(self):
        # A longer name is another repo: the posted body says so instead.
        self.drop_brief(text=BRIEF.replace(
            "The thing is broken for every user.",
            "The thing is broken for every user, as repo-legacy-private#3 found."))  # leak-guard-allow: the case under test
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertNotIn("repo-legacy-private", body)
        self.assertIn("issue 3 of another repo", body)

    def test_a_first_build_body_writes_refs_through_the_fix_rounds_function(self):
        # The first build and every fix round share bus/pr_repair.public_refs,
        # so an owner-qualified ref to another repo reads the same in both
        # (loom#2386). Built here: the literal fails this repo's leak scan.
        other = "%s/%s#%d" % ("other", "repo", 5)
        self.drop_brief(text=BRIEF.replace(
            "The thing is broken for every user.",
            "The thing is broken for every user, as %s found." % other))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertNotIn(other, body)
        self.assertIn("as issue 5 of another repo found.", body)
        script = RUNNER.read_text()
        ops = (RUNNER.parent.parent / "bus" / "lane_ops.py").read_text()
        self.assertIn("pr_repair.public_refs", ops)
        self.assertNotIn("SCAN_REF_RE", script)

    def test_a_diff_naming_a_private_repo_with_this_repos_name_in_it_is_refused(self):
        # The body's own-repo Refs line is exempt, nothing else: private repos
        # named NAME-legacy-private exist beside public NAME repos.
        self.drop_brief()
        self.run_lane(FAKE_AGENT="private-ref")
        self.assertIn("[private-issue-ref]", self.run_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    TICKED = ("Fix the thing so it works\n\n## Acceptance criteria\n"
              "- [x] The thing works\n- [x] A test covers the thing\n"
              "- [ ] Nothing else changes; not built: out of reach")

    def test_the_lanes_ticked_criteria_reach_the_pull_request_body(self):
        # The runner moved .loom/summary.md out of the tree before it built
        # the body, so every lane pull request carried the ticket's unticked
        # criteria and went back for them however much it built; the ticks
        # landed as Intent bullets instead (2026-10-20).
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY=self.TICKED)
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        criteria = body.split("## Acceptance criteria\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(criteria, "- [x] The thing works\n- [x] A test covers the thing\n"
                                   "- [ ] Nothing else changes; not built: out of reach")
        intent = body.split("## Why", 1)[0]
        self.assertIn("Fix the thing so it works", intent)
        self.assertNotIn("Acceptance criteria", intent)
        self.assertNotIn("[x]", intent)
        self.assertEqual(body.count("## Acceptance criteria"), 1)

    def body_criteria(self):
        return self.body.read_text().split("## Acceptance criteria\n", 1)[1].split("\n\n", 1)[0]

    def test_a_ticket_under_an_acceptance_heading_fills_the_body_criteria(self):
        # A ticket that wrote "## Acceptance" opened a pull request whose
        # ## Acceptance criteria was empty when the lane wrote no checklist;
        # the review bot's plan check failed it and every fix round edited
        # code, never the body (2026-10-25). Test all heading variants through
        # the extracted criteria_section seam plus one end-to-end runner check.
        want = "- [ ] The thing works\n- [ ] A test covers the thing\n- [ ] Nothing else changes"
        func = self.source_functions("criteria_section")
        for heading in ("## Acceptance", "## Acceptance Criteria", "## ACCEPTANCE CRITERIA  "):
            with self.subTest(heading=heading):
                brief_path = Path(self._tmp.name) / ("heading-%d.md" % len(heading))
                brief_path.write_text(BRIEF.replace("## Acceptance criteria\n", heading + "\n"))
                res = subprocess.run(["bash", "-c", func + 'criteria_section "$1"', "bash", str(brief_path)],
                                     capture_output=True, text=True, check=True)
                self.assertEqual(res.stdout.strip(), want)
        name = "T63-fix-the-thing"
        self.drop_brief(name + ".md", BRIEF.replace("T042-fix-the-thing", name)
                        .replace("## Acceptance criteria\n", "## Acceptance\n"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        self.assertEqual(self.body_criteria(), want)
        self.assertEqual(hunt_plan.problems(self.body.read_text()), [])

    def test_a_body_failing_the_plan_checks_is_rebuilt_from_the_brief_before_it_opens(self):
        # A lane checklist that drops a criterion left two bullets in the
        # body, which the plan check fails; the runner logged it and opened
        # the pull request anyway, and every fix round edited code
        # (loom#1837). The brief's checklist, with the lane's ticks, fills it.
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY="Fix the thing so it works\n\n## Acceptance criteria\n"
                                            "- [x] The thing works\n- [x] A test covers the thing")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertEqual(hunt_plan.problems(body), [])
        self.assertEqual(self.body_criteria(), "- [x] The thing works\n"
                         "- [x] A test covers the thing\n- [ ] Nothing else changes")
        self.assertNotIn(pr_repair.PLAN_HOLD_MARKER, body)
        self.assertIn("pull request body rebuilt from the brief", self.run_log())
        self.assertEqual(self.sticky_bodies(), [])

    def test_generated_why_includes_text_under_nested_brief_headings(self):
        brief = BRIEF.replace(
            "The thing is broken for every user.",
            "Short intro.\n\n### Further notes\n"
            "These nested details explain the problem across several steps.")
        self.drop_brief(text=brief)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        why = self.body.read_text().split("## Why\n", 1)[1].split("\n\n## Summary", 1)[0]
        self.assertEqual(why, "Short intro.\n### Further notes\n"
                         "These nested details explain the problem across several steps.")

    def test_a_brief_that_cannot_fill_the_body_opens_a_marked_pull_request_and_notes_the_ticket(self):
        brief = BRIEF.replace("S: one function.", "big")
        self.drop_brief(text=brief)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        body = self.body.read_text()
        self.assertTrue(body.rstrip().endswith(pr_repair.PLAN_HOLD_MARKER))
        self.assertIn("no Size", " ".join(hunt_plan.problems(body)))
        notes = self.sticky_bodies()
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith(pr_repair.PLAN_NOTE_MARKER))
        self.assertIn("- ## Size (XS, S, M or L)", notes[0])
        self.assertIn("Pull requests: #7", notes[0])
        # Found by its marker first, so a later pull request edits this note.
        self.assertTrue(any(c.startswith("gh api --paginate repos/example/repo/issues/42/comments")
                            for c in self.calls()))

    def test_a_lane_checklist_under_an_acceptance_heading_reaches_the_body(self):
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY=self.TICKED.replace(
            "## Acceptance criteria", "## Acceptance"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.body_criteria().startswith("- [x] The thing works\n"))

    def test_a_ticket_without_acceptance_criteria_is_parked_before_the_agent_runs(self):
        # With no criteria anywhere the body's section could only be empty,
        # which the review bot's plan check fails and no fix round repairs.
        self.drop_brief(text=re.sub(r"## Acceptance criteria\n(- \[ \] .*\n)+\n", "", BRIEF))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [work] ticket has no acceptance criteria", self.run_log())

    def run_failing_agent(self, output, **env):
        # The agent edits the tree and exits 1: a work failure after the
        # repo's owner and privacy were checked.
        self.drop_brief()
        return self.run_lane(FAKE_AGENT="say", FAKE_OUT=output, FAKE_EXIT="1", FAKE_EDIT="1", **env)

    def test_a_failed_run_posts_its_outcome_and_never_its_log_lines(self):
        # A run log holds the agent's whole session: test fixture tables,
        # another task's API replies, kubectl hints. Posting its tail put that
        # noise on tickets as if it were the ticket's news (2026-11-18). The
        # ticket gets one readable outcome; the log stays on the lane host.
        fixture = ("| dev renders app-db-import | `333333333333` |\n"
                   "  - fix: apply the repository (`kubectl apply -k manifests/dev`)\n"
                   '{"url":"https://api.github.com/repos/example/other/issues/comments/1"}')
        result = self.run_failing_agent(fixture)
        self.assertEqual(result.returncode, 0, result.stderr)
        [note] = self.tail_bodies()
        for line in ("333333333333", "kubectl apply", "api.github.com", "```"):
            self.assertNotIn(line, note)
        self.assertIn("parked", note)
        self.assertIn("after a work failure", note)
        self.assertIn("agent exited 1", note)
        self.assertIn("The full run log stays on the lane host.", note)

    def test_a_park_reason_the_leak_scan_cannot_clear_is_withheld(self):
        result = self.run_failing_agent("connecting to 10.1.2.3 failed", FAKE_DENY_UNREADABLE="1")  # leak-guard-allow
        self.assertEqual(result.returncode, 0, result.stderr)
        [note] = self.tail_bodies()
        self.assertIn("withheld", note)
        self.assertNotIn("agent exited", note)
        self.assertNotIn("10.1.2.3", note)  # leak-guard-allow
        self.assertTrue(any("--text-file" in call for call in self.scanner_calls()))
        self.assertIn("the leak scan refused the park reason", self.run_log())

    def test_a_refused_park_reason_and_the_scanner_diagnostic_stay_private(self):
        result = self.run_failing_agent("agent failed", FAKE_GH_PRIVATE="true", FAKE_PERSONAL_HIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        [note] = self.tail_bodies()
        self.assertIn("withheld", note)
        self.assertNotIn("agent exited", note)
        self.assertNotIn("personal-deny-list", note)
        log = self.run_log()
        self.assertIn("the leak scan refused the park reason or could not run (exit 1)", log)
        self.assertNotIn("personal-deny-list", log)

    def test_the_log_tail_can_be_switched_off(self):
        result = self.run_failing_agent("FAILED tests/test_x.py::test_y", LOOM_LOG_TAIL="off")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tail_bodies(), [])

    def test_a_lane_that_cannot_mint_its_token_again_posts_no_log_tail(self):
        # The token is minted again after the agent. When that answers with
        # no App token (here a personal one) the lane has no token, and gh
        # would answer as the operator's own login, so nothing is posted.
        count = Path(self._tmp.name) / "mints"
        self.drop_brief()
        result = self.run_lane(
            LOOM_GITHUB_APP_ID="124",
            LOOM_APP_TOKEN_CMD=self.app_token_cmd(
                'n=$(cat "%s" 2>/dev/null || echo 0); echo $((n + 1)) > "%s"\n'
                '[ "$n" = 0 ] && echo ghs_first.tok-en || echo ghp_personal'
                % (count, count)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tail_bodies(), [])
        self.assertIn("could not mint the lane's GitHub App token", self.failure_line())

    def test_a_brief_parked_before_its_repo_is_checked_posts_no_log_tail(self):
        # A brief is input: one refused before the owner check must not make
        # the lane write to the repo it names.
        self.drop_brief()
        result = self.run_lane(LOOM_REPO_OWNERS="someone-else")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tail_bodies(), [])
        self.assertFalse(any("issues/42/comments" in call for call in self.calls()))

    def test_the_lanes_operator_steps_reach_the_pull_request_body(self):
        # A lane pull request whose deploy needed a VM resize and a data
        # migration merged on green checks (2026-10-22): the body now carries
        # the lane's declaration, which bus/operator_hold.py holds on.
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY=self.TICKED + "\n\n## Operator steps before merge\n"
                               "- Grow the VM disk to 40 GiB")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("\n## Operator steps before merge\n- Grow the VM disk to 40 GiB\n\n---\n",
                      body)
        self.assertIn("## Operator steps before merge", self.log.read_text())
        self.assertEqual(hunt_plan.problems(body), [])

    def test_only_bugs_that_cite_a_real_issue_reach_the_pull_request_body(self):
        # A lane's "Bugs discovered" line that cites no issue, or one that
        # does not exist, is a dead end nobody triages (loom#1779).
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY=self.TICKED + "\n\n## Bugs discovered\n"
                               "- The parser drops a trailing tab, #7\n"
                               "- The cache never expires\n"
                               "- The retry loop spins, #404")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("\n## Bugs discovered\n- The parser drops a trailing tab, #7\n\n---\n", body)
        self.assertNotIn("cache never expires", body)
        self.assertNotIn("#404", body)
        log = self.run_log()
        self.assertIn("Bugs discovered line 2 left out: the line cites no issue", log)
        self.assertIn("Bugs discovered line 3 left out: the cited issue could not be looked up", log)
        self.assertEqual(hunt_plan.problems(body), [])

    def test_a_one_criterion_ticket_opens_a_body_the_gate_accepts(self):
        # A follow-up ticket states the one criterion a lane left not built;
        # its body failed the plan check with 1 bullet of the 3 it wants.
        thin = BRIEF.replace("## Acceptance criteria\n", "## Acceptance\n").replace(
            "- [ ] A test covers the thing\n- [ ] Nothing else changes\n", "")
        self.drop_brief(text=thin)
        result = self.run_lane(FAKE_SUMMARY="Fix the thing so it works")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("## Acceptance criteria\n- [ ] The thing works\n", body)
        self.assertEqual(hunt_plan.problems(body), [])

    def test_a_body_without_bugs_has_no_bugs_section(self):
        self.drop_brief()
        self.run_lane(FAKE_SUMMARY=self.TICKED)
        self.assertNotIn("Bugs discovered", self.body.read_text())

    def test_a_body_without_a_declaration_says_none_was_stated(self):
        self.drop_brief()
        self.run_lane()
        self.assertIn("\n## Operator steps before merge\nnone stated\n\n---\n",
                      self.body.read_text())

    def test_private_repo_runs_only_the_personal_data_scan_and_pushes(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="private-ip", FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        calls = self.scanner_calls()
        self.assertEqual([c.split()[0] for c in calls], ["--diff", "--text-file"], calls)
        for call in calls:
            self.assertIn(" --personal-data", call)
            self.assertTrue(call.endswith(self.DENY), call)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_real_address_in_a_private_repo_pushes_nothing(self):
        self.drop_brief()
        result = self.run_lane(FAKE_GH_PRIVATE="true", FAKE_PERSONAL_HIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("personal data scan failed", self.failure_line())

    def assert_nothing_pushed(self):
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_value_added_then_removed_in_a_private_repo_pushes_nothing(self):
        # The net diff is clean; the first commit still goes up in history.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="add-then-remove", FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_nothing_pushed()
        self.assertIn("personal data scan failed", self.failure_line())

    def test_a_value_added_then_removed_in_a_public_repo_pushes_nothing(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="add-then-remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_nothing_pushed()

    def test_a_real_address_in_a_private_pr_body_pushes_nothing(self):
        self.drop_brief(text=BRIEF.replace("Make the thing work.",
                                           "Make the thing work for pat.synthetic@corp.invalid."))
        result = self.run_lane(FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_nothing_pushed()
        self.assertIn("PR body personal data scan failed", self.failure_line())

    def test_a_private_repo_with_no_readable_list_pushes_nothing(self):
        self.drop_brief()
        result = self.run_lane(FAKE_GH_PRIVATE="true", FAKE_DENY_UNREADABLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue(self.failure_line().startswith("[transient] personal data scan could not run"))

    def test_the_work_note_names_the_personal_data_rule(self):
        self.drop_brief()
        self.run_lane()
        prompt = "\n".join(self.calls())
        self.assertIn("real person's mail or street address", prompt)

    def test_the_build_prompt_checks_the_ticket_premise_before_editing(self):
        self.drop_brief()
        self.run_lane()
        prompt = "\n".join(self.calls())
        self.assertIn("If you are choosing a ticket, read its body and explain each skip", prompt)
        self.assertIn("Check the ticket's premise in the current code before building", prompt)
        self.assertIn("cite the code you checked in the Intent summary", prompt)

    def test_files_the_brief_names_commit_and_push_normally(self):
        self.drop_brief(text=BRIEF.replace(
            "Make the thing work.",
            "Make the thing work: add the hook in .agents/hooks.json, its script "
            "test_hook.sh, and a fixture under .loom/."))
        result = self.run_lane(FAKE_AGENT="stray")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pushed_files(),
                         [".agents/hooks.json", ".loom/test.txt", "fix.txt", "test_hook.sh"])
        self.assertNotIn("commit refused", self.run_log())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_the_agent_is_told_new_files_go_only_where_the_ticket_points(self):
        self.drop_brief()
        self.run_lane()
        self.assertIn("Add new files only where the ticket points", self.log.read_text())

    def test_agent_commit_is_pushed_and_opened_as_a_chief_ready_pr(self):
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        heads = subprocess.run(
            ["git", "ls-remote", "--heads", str(self.remote), "loom/T042-fix-the-thing"],
            capture_output=True, text=True, check=True).stdout
        self.assertIn("refs/heads/loom/T042-fix-the-thing", heads)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertFalse(any(c.startswith("gh pr merge") for c in self.calls()))
        body = self.body.read_text()
        self.assertIn("## Why\nThe thing is broken for every user.", body)
        self.assertIn("## Acceptance criteria\n- [ ] The thing works\n- [ ] A test covers the thing\n- [ ] Nothing else changes", body)
        self.assertIn("\nSize: S\n", body)
        self.assertIn("## Out of scope\n- Other things", body)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_pr_body_reads_a_summary_heading_when_what_is_absent(self):
        # loom#1468: a brief that writes "## Summary" left the body's empty.
        self.drop_brief(text=BRIEF.replace(
            "## What\nMake the thing work.", "## Summary\nMake the thing work for every user."))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("## Why\nThe thing is broken for every user.", body)
        self.assertIn("## Summary\nMake the thing work for every user.", body)

    def test_pr_body_uses_summary_when_why_is_empty_and_what_absent(self):
        self.drop_brief(text=BRIEF.replace(
            "## Why\nThe thing is broken for every user.", "## Why\n").replace(
                "## What\nMake the thing work.",
                "## Summary\nMake the thing work for every user."))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("## Why\nMake the thing work for every user.", body)
        self.assertIn("## Summary\nMake the thing work for every user.", body)
        self.assertEqual(hunt_plan.problems(body), [])

    def test_answer_deliverable_posts_comment_and_does_not_push_or_open_pr(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: answer"))
        result = self.run_lane(FAKE_AGENT="answer-file")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("gh issue comment 42") for c in calls), calls)
        self.assertTrue(any("configured retry limit" in c for c in calls if c.startswith("gh issue comment")))
        self.assertTrue(any(c.startswith("gh issue edit 42") and "loom:answered" in c for c in calls))
        self.assertFalse(any(c.startswith("gh pr create") or c.startswith("gh pr comment") for c in calls))
        self.assertFalse(any(c.startswith("git push") for c in calls))
        pushed = subprocess.run(["git", "ls-remote", "--heads", str(self.remote),
                                 "loom/T042-fix-the-thing"], capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual(pushed, "")
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_missing_answered_label_is_created_from_the_canonical_set_and_retried_once(self):
        # loom#2032: a repo enrolled after the last label sync lacked
        # loom:answered; the answer was posted and the ticket left stateless.
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: answer"))
        result = self.run_lane(FAKE_AGENT="answer-file", FAKE_GH_MISSING_LABEL="loom:answered")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        edits = [c for c in calls if c.startswith("gh issue edit 42")]
        self.assertEqual(len(edits), 2, calls)
        made = [c for c in calls if c.startswith("gh label create loom:answered")]
        self.assertEqual(len(made), 1, calls)
        self.assertIn("--color %s" % labels.LABELS["loom:answered"]["color"], made[0])
        self.assertIn(labels.LABELS["loom:answered"]["description"], made[0])
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_label_that_still_cannot_be_set_is_retried_only_once(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: answer"))
        result = self.run_lane(FAKE_AGENT="answer-file", FAKE_GH_MISSING_LABEL="loom:answered",
                               FAKE_GH_LABEL_CREATE_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        edits = [c for c in self.calls() if c.startswith("gh issue edit 42")]
        self.assertEqual(len(edits), 2)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("answer posted but ticket label update failed", log)

    def test_answer_deliverable_refuses_local_paths_and_closing_keywords(self):
        for answer, reason in (("See /Users/person/private/file", "absolute path"),
                               ("This fixes #42", "closing keyword")):
            with self.subTest(reason=reason):
                self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: answer"))
                result = self.run_lane(FAKE_AGENT="answer-file", FAKE_ANSWER_TEXT=answer)
                self.assertEqual(result.returncode, 0, result.stderr)
                log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
                self.assertIn(reason, log)
                self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))
                failed = list((self.inbox / "failed").glob("*.md"))
                self.assertTrue(failed)
                failed[0].rename(self.inbox / failed[0].name)

    def test_verify_deliverable_records_the_result_and_the_model_that_made_it(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: verify"))
        result = self.run_lane(FAKE_AGENT="verify-file")
        self.assertEqual(result.returncode, 0, result.stderr)
        logs = self.loom / "logs" / "codex"
        self.assertEqual((logs / "T042-fix-the-thing.verify.json").read_text(),
                         '{"missing": "the station log"}')
        self.assertEqual((logs / "T042-fix-the-thing.verify.model").read_text(), "gpt-test-default\n")
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def review_brief(self):
        """A Luna review brief for PR 7 (loom#2142), whose branch is already
        on the remote with the lane's first commit, as the station's
        dispatch leaves it."""
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        issue = {"number": 42, "title": "Fix the thing",
                 "body": "Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n"}
        head = self.remote_head(self.FIX_BRANCH)
        name = tickets.review_name("example/repo", 42, 2)
        self.drop_brief(name + ".md", tickets.render_review_brief(
            "example/repo", issue, "codex", 2, 7, self.FIX_BRANCH, "main", head))
        return name, head

    def test_a_review_brief_records_its_verdict_and_pushes_nothing(self):
        name, before = self.review_brief()
        result = self.run_lane(FAKE_AGENT="review-file")
        self.assertEqual(result.returncode, 0, result.stderr)
        logs = self.loom / "logs" / "codex"
        self.assertEqual((logs / (name + ".review.json")).read_text(),
                         '{"blocking": [], "notes": [], "summary": "sound"}')
        # The brief's Model: line pins the run to Luna, not the lane default.
        self.assertEqual((logs / (name + ".review.model")).read_text(), "gpt-6-luna\n")
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        calls = self.calls()
        self.assertTrue(any(c.startswith("codex ") for c in calls))
        self.assertFalse(any(c.startswith("gh pr create") for c in calls))

    def test_a_review_brief_without_a_review_pr_is_parked(self):
        brief = BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: review")
        self.drop_brief(text=brief)
        result = self.run_lane(FAKE_AGENT="review-file")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("review brief needs Review-PR", log)
        self.assertFalse((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_review_run_without_a_verdict_is_parked(self):
        name, _ = self.review_brief()
        result = self.run_lane(FAKE_AGENT="noop")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("no review.json written", log)

    def test_answer_deliverable_without_file_fails_as_no_answer_written(self):
        brief = BRIEF.replace("Difficulty: medium", "Difficulty: medium\nDeliverable: answer")
        self.drop_brief(text=brief)
        result = self.run_lane(FAKE_AGENT="noop")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("no answer written", log)

    def test_answer_deliverable_refuses_an_answer_with_no_visible_text(self):
        # A marker-only comment renders empty and still emails the operator.
        for answer in ("<!-- loom:answer-marker -->", "<details><summary></summary></details>"):
            with self.subTest(answer=answer):
                self.drop_brief(text=BRIEF.replace("Difficulty: medium",
                                                   "Difficulty: medium\nDeliverable: answer"))
                result = self.run_lane(FAKE_AGENT="answer-file", FAKE_ANSWER_TEXT=answer)
                self.assertEqual(result.returncode, 0, result.stderr)
                log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
                self.assertIn("answer refused: answer has no visible text", log)
                self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))
                failed = list((self.inbox / "failed").glob("*.md"))
                self.assertTrue(failed)
                failed[0].rename(self.inbox / failed[0].name)

    def test_no_deliverable_header_and_no_commit_still_fails(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="noop")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        # Tagged so the factory climbs the ladder at most once for it.
        self.assertIn("failed: [work] agent made no commit and wrote no reason", log)
        self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_a_final_message_with_no_summary_becomes_the_failure_reason(self):
        # loom#1362: a codex run said why it stopped in its final message and
        # the record read "wrote no reason".
        self.drop_brief()
        said = "I could not complete the change. The worktree FETCH_HEAD is not writable."
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=said)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("[work] agent made no commit; it said: " + said, line)
        self.assertNotIn("wrote no reason", line)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_a_multi_line_non_ascii_final_message_is_one_ascii_line(self):
        self.drop_brief()
        said = "Stopped: the fetch failed.\n\nNeeds the branch \u2014 and a writable tree."
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=said)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertTrue(line.isascii(), line)
        self.assertIn("it said: Stopped: the fetch failed. Needs the branch and a writable tree.", line)

    def test_a_final_message_leaves_out_the_cli_log_lines(self):
        # A zai run said the work was already done, but opencode's retried
        # stream errors filled the end of its output and the reason quoted
        # them instead (2026-10-21).
        self.drop_brief()
        err = ('timestamp=2026-10-21T21:19:12.765Z level=ERROR run=bf50fe65 '
               'message="stream error" providerID=zai')
        said = "The feature is already implemented and all tests pass."
        out = "\n".join([err] * 3 + [said] + [err] * 25)
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("it said: " + said, line)
        self.assertNotIn("level=ERROR", line)

    def test_cli_log_lines_alone_are_no_reason(self):
        self.drop_brief()
        out = "\n".join('timestamp=2026-10-21T21:%02d:00.000Z level=ERROR run=bf50fe65 '
                        'message="stream error"' % i for i in range(5))
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent made no commit and wrote no reason", self.failure_line())

    def test_a_long_final_message_is_cut(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT="word " * 400)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("it said: word word", line)
        self.assertLess(len(line), 900)

    def test_a_final_message_that_names_a_local_path_keeps_its_reason(self):
        # 2026-10-25: ten agy runs said why they stopped, naming the file
        # their sandbox refused, and each record read "wrote no reason": the
        # path failed the text checks and the whole message was dropped.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0",
                               FAKE_OUT="I am blocked: open /Users/someone/.tool/bin/helper: operation not permitted.")  # leak-guard-allow: the case under test
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("it said: I am blocked: open <path> operation not permitted.", line)
        self.assertNotIn("Users", line)

    def test_the_final_message_file_wins_over_a_printed_git_config(self):
        # loom#1799: on 2026-10-25 a park quoted a repository's .git/config,
        # the last thing the agent printed, instead of what it said.
        self.drop_brief()
        dump = "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false"
        said = "I stopped: the brief asks for a change the module no longer has."
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=dump,
                               FAKE_LAST_MESSAGE=said)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("it said: " + said, line)
        self.assertNotIn("repositoryformatversion", line)
        self.assertTrue(any(c.startswith("codex exec") and "--output-last-message" in c
                            for c in self.calls()), self.calls())

    def test_a_colored_final_message_carries_no_escape_sequences(self):
        self.drop_brief()
        out = ("\x1b[1m\x1b[33mPermission needed:\x1b[0m allow the agent to run "
               "\x1b[36mmake test\x1b[0m? \x1b[2m(y/n)\x1b[0m")
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("it said: Permission needed: allow the agent to run make test? (y/n)", line)
        self.assertNotIn("[0m", line)
        self.assertNotIn("\x1b", line)

    def test_only_tool_output_reads_as_ended_without_explaining_why(self):
        self.drop_brief()
        out = ("[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n"
               "self.assertEqual(result.returncode, 0, result.stderr)")
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0", FAKE_OUT=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("the agent ended without explaining why", line)
        # Still the no-reason class the factory counts (bus/factory.py NO_REASON).
        self.assertIn("agent made no commit and wrote no reason", line)
        self.assertNotIn("it said", line)
        self.assertNotIn("repositoryformatversion", line)
        self.assertNotIn("assertEqual", line)

    def test_a_final_message_that_fails_the_text_checks_keeps_the_no_reason_class(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_EXIT="0",
                               FAKE_OUT="I gave up; the box build-01.internal has the notes.")  # leak-guard-allow: the case under test
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.failure_line()
        self.assertIn("agent made no commit and wrote no reason", line)
        self.assertNotIn("internal", line)

    def run_decision(self, packet, answer="1", lane="codex", **env):
        prompt = Path(self._tmp.name) / "consult-prompt"
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/bash\nshift 2\nexec "$@"\n')
        peer, event = ("claude", {"type": "result", "result": answer}) if lane == "codex" else (
            "codex", {"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
        self.write_tool(self.bin / lane, FAKE_AGENT)
        self.write_tool(self.bin / peer, f"""#!/bin/bash
cat > '{prompt}'
printf '%s\\n' '{json.dumps(event)}'
""")
        inbox = self.loom / "briefs" / lane
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: " + lane))
        result = self.run_lane(lane, FAKE_AGENT="decision", FAKE_DECISION=json.dumps(packet), **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return prompt

    @staticmethod
    def decision_packet():
        return {"kind": "ambiguity", "question": "How should equal results be ordered?",
                "context": "The brief leaves ties unspecified and consumers compare the result order.",
                "options": ["Use stable ordering.", "Use lexical ordering."], "answer": 1}

    def test_agreeing_models_continue_the_build_and_record_both_answers(self):
        packet = self.decision_packet()
        prompt = self.run_decision(packet).read_text()
        self.assertIn(packet["question"], prompt)
        self.assertIn(packet["context"], prompt)
        self.assertNotIn('"answer"', prompt)
        body = self.body.read_text()
        log = (self.loom / "logs/codex/T042-fix-the-thing.log").read_text()
        for output in (body, log):
            self.assertIn("gpt-test-default: Use stable ordering.", output)
            self.assertIn("claude-test-default: Use stable ordering.", output)

    def test_claude_build_consults_codex_and_continues(self):
        prompt = self.run_decision(self.decision_packet(), lane="claude")
        self.assertTrue(prompt.is_file())
        self.assertIn("gpt-test-default: Use stable ordering.", self.body.read_text())

    def test_disagreement_parks_the_build_with_both_answers_in_the_comment(self):
        packet = self.decision_packet()
        packet["question"] += " The choice applies to every consumer of the ordered result."
        packet["options"][0] += " Keep input order whenever the existing comparison returns a tie."
        packet["options"][1] += " Compare each result by record name."
        self.run_decision(packet, answer="2")
        self.assertIn("[operator]", self.failure_line())
        self.assertFalse(self.body.exists())
        note, = self.tail_bodies()
        self.assertIn("gpt-test-default: " + packet["options"][0], note)
        self.assertIn("claude-test-default: " + packet["options"][1], note)
        self.assertIn("Models disagreed.", note)

    def test_operator_actions_park_without_a_consult(self):
        for kind, question in (
            ("credential", "Can the operator provision a service credential?"),
            ("money", "Can the operator approve the subscription cost?"),
            ("host", "Can the operator resize the build host?"),
            ("policy", "Which retention policy will the operator approve?"),
        ):
            with self.subTest(kind=kind):
                (self.loom / "logs/codex/T042-fix-the-thing.log").unlink(missing_ok=True)
                prompt = self.run_decision({"kind": kind, "question": question})
                self.assertFalse(prompt.exists())
                self.assertIn("[operator] Ask: " + question, self.failure_line())
                self.assertFalse(self.body.exists())

    def test_unusable_second_answer_is_retried_instead_of_becoming_an_ask(self):
        prompt = self.run_decision(self.decision_packet(), answer="I would choose option one.")
        self.assertTrue(prompt.is_file())
        self.assertIn("[transient] the second model returned an invalid decision answer", self.failure_line())
        self.assertFalse(self.body.exists())

    def test_decision_context_that_fails_the_leak_scan_never_reaches_the_second_model(self):
        packet = self.decision_packet()
        packet["context"] = "A private issue is referenced as %s#%d." % ("example-other", 19)
        prompt = self.run_decision(packet)
        self.assertFalse(prompt.exists())
        self.assertIn("[transient] the leak scan refused the decision packet", self.failure_line())
        self.assertNotIn(packet["context"], "\n".join(self.tail_bodies()))

    def test_a_summary_that_is_not_a_no_change_reason_is_still_a_failure(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="no-change", FAKE_SUMMARY="Make the thing work")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("agent made no commit and wrote no reason", log)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse((self.loom / "logs" / "codex" / "T042-fix-the-thing.answered").exists())

    def test_a_denied_temp_directory_leaves_no_summary_in_the_working_directory(self):
        # A lane agent runs this suite in its tree, inside a sandbox that
        # denies the default temp directory. A failed mktemp handed cp an
        # empty target, and macOS cp copied the summary into the working
        # directory: the agent's tree, whose commit was then refused for
        # T042-fix-the-thing.summary.md.
        self.write_tool(self.bin / "mktemp", FAKE_SANDBOXED_MKTEMP)
        cwd = Path(self._tmp.name) / "cwd"
        cwd.mkdir()
        self.drop_brief()
        result = self.run_lane(cwd=cwd, FAKE_AGENT="no-change",
                               FAKE_SUMMARY="nothing to change: the finding no longer holds")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in cwd.iterdir()), [])
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_denied_temp_directory_still_classes_the_change(self):
        # The same failed mktemp left the change unclassed: the pull request
        # lost its Intent class and file counts, sensitive paths included.
        self.write_tool(self.bin / "mktemp", FAKE_SANDBOXED_MKTEMP)
        self.drop_brief()
        result = self.run_lane(FAKE_SUMMARY="Fix the thing so it works")
        self.assertEqual(result.returncode, 0, result.stderr)
        intent = self.body.read_text().split("## Why", 1)[0]
        self.assertIn("Fix the thing so it works", intent)
        self.assertIn("Files: 1", intent)

    def test_a_station_briefs_no_change_answer_goes_to_the_station_not_a_comment(self):
        # A new ticket comment emailed the ticket's author for a routine
        # outcome (a watched repo's ticket, 2026-10-21): the station records the
        # reason as a status event and settles the ticket instead.
        self.drop_brief(text=BRIEF.replace("Lane: codex", "Lane: codex\nIssue: example/repo#42"))  # leak-guard-allow: fixture repo
        result = self.run_lane(FAKE_AGENT="no-change",
                               FAKE_SUMMARY="nothing to change: the finding no longer holds")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any(c.startswith("gh issue comment") or c.startswith("gh issue edit")
                             for c in calls), calls)
        marker = self.loom / "logs" / "codex" / "T042-fix-the-thing.answered"
        said = marker.read_text()
        self.assertTrue(said.startswith("Lane codex made no change: the agent found this work "
                                        "already done or no longer applying. It said:\n\n"), said)
        self.assertIn("\n> nothing to change: the finding no longer holds\n", said)
        self.assertFalse((self.loom / "logs" / "codex" / "T042-fix-the-thing.answered.tmp").exists())
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_no_commit_with_a_nothing_to_change_summary_is_answered_not_failed(self):
        # A brief with no Issue line has no station to report it: the runner
        # posts the reason on the ticket itself.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="no-change",
                               FAKE_SUMMARY="nothing to change: the finding no longer holds")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertNotIn("failed:", log)
        self.assertIn("T042-fix-the-thing done, answered: nothing to change", log)
        self.assertTrue((self.loom / "logs" / "codex" / "T042-fix-the-thing.answered").exists())
        calls = self.calls()
        comments = [c for c in calls if c.startswith("gh issue comment 42")]
        self.assertEqual(len(comments), 1, calls)
        self.assertIn("\n> nothing to change: the finding no longer holds\n", self.log.read_text())
        self.assertTrue(any(c.startswith("gh issue edit 42") and "--add-label loom:answered" in c
                            for c in calls), calls)
        self.assertFalse(any(c.startswith("gh pr create") or c.startswith("git push") for c in calls))
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_thread_answers_of_an_answered_run_go_to_the_station(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="no-change",
                               FAKE_THREAD_ANSWER="Does not apply: a.py:2 already guards it.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        kept = self.inbox / "answers" / "T042-fix-the-thing" / "PRRT_9.md"
        self.assertEqual(kept.read_text(), "Does not apply: a.py:2 already guards it.\n")
        self.assertIn("> On review thread PRRT_9:\n> Does not apply: a.py:2 already guards it.\n",
                      self.log.read_text())

    def test_thread_answers_of_a_run_that_opens_a_pull_request_are_not_kept(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="answer", FAKE_SECRET_FILE=str(self.log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertFalse((self.inbox / "answers" / "T042-fix-the-thing").exists())
        self.assertNotIn(".loom-answers/PRRT_1.md", self.pushed_files())

    def test_a_body_the_runner_wrote_is_current_to_the_pr_repair_helper(self):
        # The body comes from run_lane.sh::pr_body, not from pr_repair's own
        # renderer, so a drift between the two shows up as a spurious repair.
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        done = self.inbox / "done" / "T042-fix-the-thing.md"
        title = pr_repair._brief_title(done.read_text())
        repaired = pr_repair.reconcile(str(done), title or "", self.body.read_text(),
                                       "codex", "gpt-test-default", "T042-fix-the-thing")
        self.assertEqual(repaired["reason"], "")
        self.assertFalse(repaired["changed"], repaired)
        self.assertEqual(repaired["old_hash"], repaired["new_hash"])

    def test_a_live_only_build_pr_defers_live_criteria_even_with_a_partial_summary(self):
        boxes = ("Live: The page shows the corrected total.",
                 "A test or a ledger row shows it",
                 "Live: The reported reason is gone or explained.")
        why, _, after = BRIEF.partition("## Acceptance criteria\n")
        _, _, size = after.partition("## Size\n")
        request = "Proof: Check the corrected total with seeded data."
        why = why.replace("Make the thing work.\n", "Make the thing work.\n" + request + "\n")
        self.drop_brief(text=why + "## Acceptance criteria\n"
                        + "".join("- [ ] %s\n" % box for box in boxes) + "\n## Size\n" + size)
        result = self.run_lane(FAKE_SUMMARY="Correct the total.\n\n## Acceptance criteria\n"
                               "- [x] %s\n- [x] %s\n" % boxes[:2])
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn(request, body.splitlines())
        for box in (boxes[0], boxes[2]):
            self.assertIn("- [ ] %s; not built: checked after merge" % box, body)
            self.assertNotIn("- [x] " + box, body)
        self.assertIn("- [x] " + boxes[1], body)
        done = self.inbox / "done" / "T042-fix-the-thing.md"
        repaired = pr_repair.reconcile(str(done), "Fix the thing", body,
                                       "codex", "gpt-test-default", "T042-fix-the-thing")
        self.assertFalse(repaired["changed"], repaired)
        self.assertEqual(repaired["reason"], "")

    def test_uncommitted_agent_edits_are_committed_by_the_runner(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="edit")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = subprocess.run(
            ["git", "--git-dir", str(self.remote), "show", "--name-only", "--format=%s",
             "loom/T042-fix-the-thing"], capture_output=True, text=True).stdout
        self.assertIn("fix.txt", files)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_agent_owned_commit_is_validated_and_pushed_without_touching_main(self):
        if not sandbox_caps.SEATBELT:
            # The commit flow under test is the same off macOS; only the
            # seatbelt around the check is missing, so a pass-through stands in.
            self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(FAKE_AGENT="detached")
        if "sandbox_apply: Operation not permitted" in self.lane_log():
            self.skipTest("the host blocks sandbox-exec validation")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Validation: check exited 0", self.body.read_text())
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        pushed = subprocess.run(["git", "--git-dir", str(self.remote), "show-ref", "--heads"],
                                capture_output=True, text=True, check=True).stdout
        heads = dict(line.split(" ", 1)[::-1] for line in pushed.splitlines())
        self.assertIn("refs/heads/loom/T042-fix-the-thing", heads, pushed)
        self.assertNotEqual(heads["refs/heads/loom/T042-fix-the-thing"], heads["refs/heads/main"])

    def test_runner_commit_failure_is_transient(self):
        real_git = shutil.which("git")
        wrapper = self.bin / "git"
        wrapper.write_text("#!/bin/sh\ncase \" $* \" in *commit*) echo runner-commit-failed >&2; exit 1;; esac\n"
                          f"exec {shlex.quote(real_git)} \"$@\"\n")
        wrapper.chmod(0o755)
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="edit")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log()
        self.assertIn("failed: [transient] could not commit the agent's changes", log)
        self.assertNotIn("failed: [work] could not commit the agent's changes", log)

    def test_a_repo_without_the_class_labels_still_gets_its_pr(self):
        # gh pr create fails outright on a label the repo lacks; the label is
        # added after, best effort.
        self.drop_brief()
        result = self.run_lane(FAKE_GH_NO_LABELS="1", FAKE_GH_EDIT_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)
        create = [c for c in self.calls() if c.startswith("gh pr create")]
        self.assertEqual(len(create), 1)
        self.assertNotIn("--label", create[0])
        self.assertTrue(any(c.startswith("gh pr edit") and "--add-label class:" in c for c in self.calls()))

    def test_a_migration_gets_a_one_way_risk_line_and_its_tier_label(self):
        self.drop_brief(text=BRIEF + "\nThe new file is migrations/0001_add.sql.\n")
        result = self.run_lane(
            FAKE_MIGRATION="1",
            FAKE_SUMMARY="Add the column\n\n## Risk\nDoor: two-way\nBlast radius: repo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.body.exists(), self.run_log()[-1500:])
        text = self.body.read_text()
        self.assertIn("Risk: app-code, one-way door, blast radius repo", text)
        self.assertLess(text.index("## Intent"), text.index("Risk: "))
        self.assertLess(text.index("Risk: "), text.index("## Why"))
        self.assertTrue(any(c.startswith("gh pr edit") and "--add-label tier:app-code" in c
                            for c in self.calls()), self.calls())

    def test_the_intent_and_its_risk_line_come_from_one_python_process(self):
        # Each python3 the runner starts costs a whole interpreter and import
        # graph (#3662), so the class and the Risk line share one process.
        real = shutil.which("python3", path="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
        spawns = Path(str(self.log) + ".python")
        self.write_tool(self.bin / "python3", '#!/usr/bin/env bash\n'
                        'printf "%%s\\n" "$*" >> %s\nexec %s "$@"\n'
                        % (shlex.quote(str(spawns)), shlex.quote(real)))
        self.drop_brief(text=BRIEF + "\nThe new file is migrations/0001_add.sql.\n")
        result = self.run_lane(
            FAKE_MIGRATION="1",
            FAKE_SUMMARY="Add the column\n\n## Risk\nDoor: two-way\nBlast radius: repo")
        self.assertEqual(result.returncode, 0, result.stderr)
        started = spawns.read_text().splitlines()
        self.assertEqual([c for c in started if "-m bus.change_class" in c], [])
        self.assertEqual([c for c in started if "-m bus.risk_line" in c], [])
        self.assertEqual(len([c for c in started if "-m bus.lane_ops publish" in c]), 1, started)
        text = self.body.read_text()
        self.assertIn("Class: logic", text)
        self.assertIn("Risk: app-code, one-way door, blast radius repo", text)
        edits = [c for c in self.calls() if c.startswith("gh pr edit")]
        for label in ("class:logic", "tier:app-code"):
            self.assertTrue(any("--add-label " + label in c for c in edits), edits)

    def test_a_lane_that_says_nothing_about_risk_reads_door_unstated(self):
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.body.read_text(), r"Risk: \S+, door unstated, blast radius unstated")

    def test_a_failed_pr_create_is_parked_as_transient(self):
        # The agent's work is done and pushed; only the pull request is missing.
        self.drop_brief()
        result = self.run_lane(FAKE_GH_CREATE_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [transient] pr create failed",
                      (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text())

    def test_brief_base_branch_is_cloned_and_targeted_by_the_pr(self):
        # The remote's default branch is not where work lands: seed one with
        # a different tree and name the real base in the brief.
        work = Path(self._tmp.name) / "work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", "develop", cwd=work)
        (work / "ONLY_ON_DEVELOP").write_text("x\n")
        git("add", "ONLY_ON_DEVELOP", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "develop", cwd=work)
        git("push", "-q", "origin", "develop", cwd=work)
        self.drop_brief(text=BRIEF.replace("Branch: loom/T042-fix-the-thing",
                                           "Branch: loom/T042-fix-the-thing\nBase: develop"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = subprocess.run(
            ["git", "--git-dir", str(self.remote), "ls-tree", "--name-only",
             "loom/T042-fix-the-thing"], capture_output=True, text=True).stdout.split()
        self.assertIn("ONLY_ON_DEVELOP", files)
        create = [c for c in self.calls() if c.startswith("gh pr create")]
        self.assertEqual(len(create), 1)
        self.assertIn("--base develop", create[0])

    def test_pr_footer_names_the_model_that_ran(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: gpt-test-sol"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("codex ")]
        self.assertIn("--model gpt-test-sol", agent[0])
        self.assertIn("lane codex, model gpt-test-sol", self.body.read_text())

    def test_lane_default_model_is_used_and_named_when_brief_has_none(self):
        self.drop_brief()
        self.run_lane()
        agent = [c for c in self.calls() if c.startswith("codex ")]
        self.assertIn("--model gpt-test-default", agent[0])
        self.assertIn("lane codex, model gpt-test-default", self.body.read_text())

    def test_the_agent_is_told_to_work_test_first_and_run_the_suite(self):
        self.drop_brief()
        self.run_lane()
        prompt = self.log.read_text()
        self.assertIn("## How to work", prompt)
        self.assertIn("Work test-first", prompt)
        self.assertIn("run the repo's full test suite", prompt)
        self.assertIn("cyclomatic complexity under 15", prompt)

    def test_the_agent_is_told_to_read_the_repo_rules_and_the_operator_notes_first(self):
        # A lane test imported a package the repo's CI never installs, and a
        # lane redid work the ticket's operator said had shipped (2026-10-22).
        self.drop_brief()
        self.run_lane()
        prompt = self.log.read_text()
        self.assertIn("read the repo's AGENTS.md and CLAUDE.md", prompt)
        self.assertIn("When the Operator notes or a merged pull request under Linked pull "
                      "requests show the work is already done", prompt)

    def test_the_agent_is_told_never_to_write_another_repos_issue_ref(self):
        # Lane agents wrote made-up OWNER/NAME references into test fixtures
        # in public repos, and the leak scan refused the push (2026-10-21).
        self.drop_brief()
        self.run_lane()
        prompt = self.log.read_text()
        self.assertIn("never write a reference to another repo's issue", prompt)
        self.assertIn("NAME#N", prompt)

    def test_pr_body_ends_with_refs_for_a_station_brief(self):
        self.drop_brief(text=BRIEF.replace("Lane: codex\n", "Lane: codex\nIssue: example/repo" "#42\n"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.body.read_text().rstrip("\n").endswith(
            "lane codex, model gpt-test-default.\nRefs example/repo" "#42"
            "\n\nSigned: lane-codex, model gpt-test-default"))

    def test_pr_body_writes_a_word_size_as_the_review_bots_letter(self):
        # Chief accepts only XS, S, M, L: "Size: Medium" held five lane PRs
        # on 2026-10-14. The body the runner opens passes every plan check.
        self.drop_brief(text=BRIEF.replace("S: one function.", "Medium"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("\nSize: M\n", body)
        self.assertEqual(hunt_plan.problems(body), [])

    def test_pr_body_reads_an_inline_size_line(self):
        # #668: a ticket that states "Size: S" on its own line, not as a
        # ## Size section, still opens a body the review bot accepts.
        self.drop_brief(text=re.sub(r"## Size\n+S: one function\.\n", "Size: s\n", BRIEF))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("\nSize: S\n", body)
        self.assertEqual(hunt_plan.problems(body), [])

    def test_pr_body_carries_the_bullets_the_gate_wants_for_a_thin_brief(self):
        # The gate counts three bullets under Acceptance criteria. A ticket
        # that states fewer (the factory files a follow-up ticket with the one
        # criterion a lane left not built) still opens a body it accepts: a
        # body it refuses holds the pull request.
        self.drop_brief(text=BRIEF.replace(
            "- [ ] The thing works\n- [ ] A test covers the thing\n"
            "- [ ] Nothing else changes", "- [ ] The thing works"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertEqual(hunt_plan.problems(body), [])
        self.assertIn("- [ ] The thing works", body)

    def test_pr_body_has_no_refs_without_an_issue_line(self):
        self.drop_brief()
        self.run_lane()
        self.assertNotIn("Refs ", self.body.read_text())

    def test_a_brief_rendered_by_the_station_is_accepted_and_refs_its_issue(self):
        # The station briefs only tickets with criteria (bus/brain.py
        # acceptance_refusal); a brief without them is parked unrun.
        issue = {"number": 42, "title": "Fix the thing",
                 "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                          "## Acceptance criteria\n- [ ] The thing works\n")}
        name = tickets.ticket_name("example/repo", 42, 1)
        self.drop_brief(name + ".md", tickets.render_brief("example/repo", issue, "codex", 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        heads = subprocess.run(
            ["git", "ls-remote", "--heads", str(self.remote), "loom/42-fix-the-thing"],
            capture_output=True, text=True, check=True).stdout
        self.assertIn("refs/heads/loom/42-fix-the-thing", heads)
        self.assertIn("\nRefs example/repo" "#42", self.body.read_text())

    FIX_BRANCH = "loom/42-fix-the-thing"

    def fix_brief(self, with_head=False, check="lint", resume=None, claim=""):
        """A station fix brief for PR 7, whose branch is already on the remote
        with the lane's first commit. `with_head`: the brief names that commit
        as the head its checks failed on, as the station's does. `resume`: the
        kept -timedout- branch the station names in the brief, if any.
        `claim`: the station's lane claim label the brief names."""
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        issue = {"number": 42, "title": "Fix the thing",
                 "body": "Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n"}
        marker = ("\n<!-- loom:fix-head %s -->\n" % self.remote_head(self.FIX_BRANCH)
                  if with_head else "")
        fix = tickets.parse_fix("example/repo", (
            "<!-- loom:fix v1 -->\nPull request: example/repo" "#7, branch %s\n\n"
            "### Check: %s\n\n    E501 line too long\n\n"
            "### Thread PRRT_1 (comment 11) at a.py:3\n\n    reviewer: rename this\n%s"
            % (self.FIX_BRANCH, check, marker)))
        name = tickets.ticket_name("example/repo", 42, 2)
        self.drop_brief(name + ".md", tickets.render_brief("example/repo", issue, "codex", 2, fix,
                                                           resume=resume, claim=claim))
        return name, self.remote_head(self.FIX_BRANCH)

    def keep_edits(self, side, start, text, name="earlier.txt"):
        """Push SIDE, one commit on START that writes NAME, as a timed-out run keeps its edits."""
        work = Path(self._tmp.name) / "side-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", side, start, cwd=work)
        (work / name).write_text(text)
        git("add", name, cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "WIP", cwd=work)
        git("push", "-q", "origin", side, cwd=work)

    def remote_head(self, branch):
        return subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", branch],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_a_fix_brief_pushes_onto_the_pull_requests_branch_without_a_new_pr(self):
        name, before = self.fix_brief()
        # The branch already has a PR: an ordinary brief would be retired.
        result = self.run_lane(FAKE_GH_EXISTING="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("codex ") for c in calls))
        self.assertFalse(any(c.startswith("gh pr create") for c in calls))
        after = self.remote_head(self.FIX_BRANCH)
        parent = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", after + "^"],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(parent, before)  # one fast-forward commit on top
        files = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "--name-only",
                                after], capture_output=True, text=True).stdout.split()
        self.assertIn("first.txt", files)
        self.assertIn("fix.txt", files)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-r2", heads)
        # The round goes in the pull request's one lane-round comment, never a new comment.
        self.assertFalse([c for c in calls if c.startswith("gh pr comment")])
        [round_note] = self.sticky_bodies()
        self.assertTrue(round_note.startswith(ROUND_MARKER + "\n"), round_note)
        self.assertIn("Lane codex (gpt-test-default) pushed 1 commit for: Check: lint; "
                      "Thread PRRT_1 (comment 11) at a.py:3", round_note)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_run_whose_commits_net_to_no_change_opens_no_pull_request(self):
        # loom#1637: a lane pull request with no changed files sat green in
        # the review queue; there was nothing in it to check or merge.
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + (
            "printf 'fixed\\n' > fix.txt\ngit add fix.txt\n"
            "git -c user.name=t -c user.email=t@example.invalid commit -qm 'Fix the thing'\n"
            "git -c user.name=t -c user.email=t@example.invalid revert --no-edit HEAD > /dev/null\n"))
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_nothing_pushed()
        self.assertIn("no change to push", self.failure_line())
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_a_fix_round_that_empties_its_pull_request_closes_it(self):
        name, _ = self.fix_brief()
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "rm first.txt\n")
        result = self.run_lane(FAKE_GH_EXISTING="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        closes = [c for c in self.calls() if c.startswith("gh pr close 7 ")]
        self.assertEqual(len(closes), 1, self.calls())
        self.assertIn("no change to push", closes[0])
        self.assertIn("no change to push", self.failure_line(ticket=name))
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertFalse((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_that_leaves_a_change_keeps_its_pull_request_open(self):
        self.fix_brief()
        self.run_lane(FAKE_GH_EXISTING="7")
        self.assertFalse([c for c in self.calls() if c.startswith("gh pr close")])

    def test_a_fix_round_comment_says_what_was_pushed_and_what_happens_next(self):
        # 2026-10-20: "Lane claude pushed fixes for: the findings on the
        # ticket" told the reader nothing about a round that merged main.
        name, _ = self.fix_brief()
        self.run_lane(FAKE_GH_EXISTING="7")
        head = self.remote_head(self.FIX_BRANCH)
        [text] = self.sticky_bodies()
        self.assertIn("### Round 1, ", text)
        self.assertIn("Lane codex (gpt-test-default) pushed 1 commit for: "
                      "Check: lint; Thread PRRT_1 (comment 11) at a.py:3\n", text)
        subject = subprocess.run(["git", "--git-dir", str(self.remote), "log", "-1", "--format=%s",
                                  head], capture_output=True, text=True, check=True).stdout.strip()
        self.assertIn("- `%s` `%s`" % (head[:7], subject), text)
        self.assertIn("CI and review run again on the new head; the factory lands the "
                      "pull request once they pass.", text)
        # The station reads this marker to say a round pushed; without it the
        # round is reported as a no-code-change round.
        self.assertTrue((self.loom / "logs" / "codex" / (name + ".pushed")).exists())

    def test_two_fix_rounds_on_one_pr_leave_one_lane_round_comment_listing_both(self):
        # 2026-10-21: 17 "repaired the PR text" comments on one pull request in
        # 3 hours, each emailed to everyone on it.
        name, _ = self.fix_brief()
        brief = (self.inbox / (name + ".md")).read_text()
        first = self.run_lane(FAKE_GH_EXISTING="7")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "printf 'second try\\n' > first.txt\n")
        self.drop_brief(name + ".md", brief)
        second = self.run_lane(FAKE_GH_EXISTING="7")
        self.assertEqual(second.returncode, 0, second.stderr)
        [note] = self.sticky_bodies()
        self.assertEqual(note.count(ROUND_MARKER), 1)
        self.assertIn("### Round 1, ", note)
        self.assertIn("### Round 2, ", note)
        self.assertLess(note.index("### Round 2, "), note.index("### Round 1, "))
        writes = [c for c in self.calls() if c.startswith("gh api -X ")]
        self.assertEqual([c.split()[3] for c in writes], ["POST", "PATCH"])
        self.assertFalse([c for c in self.calls() if c.startswith("gh pr comment")])

    def test_an_operator_review_fix_reports_progress_locally_and_still_answers_findings(self):
        name, _ = self.fix_brief()
        brief = self.inbox / (name + ".md")
        brief.write_text(brief.read_text().replace("Fix-PR: 7\n", "Fix-PR: 7\nOperator-Review: yes\n"))
        replies = '[{"thread":"PRRT_1","reply":"Renamed in a.py.","resolve":true}]'
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The round comment stays local under operator review; the findings
        # table still posts, because the operator's reviewer reads it there.
        self.assertEqual([b for b in self.sticky_bodies() if b.startswith(ROUND_MARKER)], [])
        [table] = self.findings_tables()
        self.assertIn("| `PRRT_1` | `fix.txt` | Fixed in commit ", table)
        self.assertTrue(any("resolveReviewThread" in c and "PRRT_1" in c for c in self.calls()))
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("pushed 1 commit for: Check: lint", log)

    def test_a_failed_read_of_the_round_comment_posts_no_second_one(self):
        name, _ = self.fix_brief()
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_GH_COMMENTS_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sticky_bodies(), [])
        self.assertFalse([c for c in self.calls() if c.startswith("gh api -X ")])
        self.assertIn("the comment on #7 failed",
                      (self.loom / "logs" / "codex" / (name + ".log")).read_text())

    def test_a_review_reply_with_a_real_address_is_not_posted(self):
        self.fix_brief()
        replies = '[{"thread":"PRRT_fake","reply":"Mail pat.synthetic@corp.invalid.","resolve":true}]'
        self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies)
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in self.calls()))
        # The refused reply leaves no row, so no findings table posts either.
        self.assertEqual(self.findings_tables(), [])

    def test_fix_runner_posts_one_findings_table_and_resolves_after_push(self):
        # loom#3857: several findings on one head make one author comment, a
        # finding-to-fix table, never one inline reply per thread.
        self.fix_brief()
        replies = ('[{"thread":"PRRT_fake","reply":"Addressed","resolve":true},'
                   '{"thread":"PRRT_keep_open","reply":"Still investigating","resolve":false}]')
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in calls))
        self.assertTrue(any("resolveReviewThread" in c and "PRRT_fake" in c for c in calls))
        self.assertFalse(any("resolveReviewThread" in c and "PRRT_keep_open" in c for c in calls))
        [table] = self.findings_tables()
        self.assertIn("| `PRRT_fake` | `fix.txt` | Fixed in commit ", table)
        self.assertIn("Addressed", table)
        self.assertIn("| `PRRT_keep_open` | `fix.txt` | Still investigating", table)
        files = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "HEAD"],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertNotIn(".loom/replies.json", files)

    def test_a_fix_round_that_leaves_a_listed_thread_without_a_reply_says_so(self):
        # 2026-10-31: about two thirds of open review threads on lane pull
        # requests were findings the lane never answered, so the merge gate
        # held those pull requests with nobody told why.
        name, _ = self.fix_brief()
        result = self.run_lane(FAKE_GH_EXISTING="7",
                               FAKE_REPLIES='[{"thread":"PRRT_other","reply":"Done","resolve":true}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("%s: review threads left without a reply: PRRT_1" % name, log)
        [note] = [b for b in self.sticky_bodies() if b.startswith(ROUND_MARKER)]
        self.assertIn("Review threads this round left without a reply: PRRT_1", note)
        [table] = self.findings_tables()
        self.assertIn("| `PRRT_other` | `fix.txt` | Fixed in commit ", table)
        self.assertNotIn("PRRT_1", table)

    def test_a_listed_thread_with_a_reply_entry_is_posted_resolved_and_not_flagged(self):
        name, _ = self.fix_brief()
        result = self.run_lane(FAKE_GH_EXISTING="7",
                               FAKE_REPLIES='[{"thread":"PRRT_1","reply":"Renamed in a.py.","resolve":true}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in calls))
        self.assertTrue(any("resolveReviewThread" in c and "PRRT_1" in c for c in calls))
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertNotIn("left without a reply", log)
        [table] = self.findings_tables()
        # The table names the commit of this round that touched the thread's
        # file: the head the round pushed.
        after = self.remote_head(self.FIX_BRANCH)
        self.assertIn("| `PRRT_1` | `fix.txt` | Fixed in commit %s: Renamed in a.py." % after[:7], table)
        [note] = [b for b in self.sticky_bodies() if b.startswith(ROUND_MARKER)]
        self.assertNotIn("left without a reply", note)

    def test_a_listed_thread_answered_in_loom_answers_is_not_flagged(self):
        name, _ = self.fix_brief()
        secret = Path(self._tmp.name) / "outside-secret"
        secret.write_text("unused\n")
        result = self.run_lane(FAKE_AGENT="answer", FAKE_GH_EXISTING="7",
                               FAKE_SECRET_FILE=str(secret))
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertNotIn("left without a reply", log)

    def test_fix_runner_never_answers_or_resolves_a_thread_on_another_pull_request(self):
        name, _ = self.fix_brief()
        replies = ('[{"thread":"PRRT_elsewhere","reply":"Addressed","resolve":true},'
                   '{"thread":"PRRT_fake","reply":"Addressed","resolve":true}]')
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies,
                               FAKE_GH_FOREIGN_THREADS="PRRT_elsewhere")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any(("addPullRequestReviewThreadReply" in c or "resolveReviewThread" in c)
                             and "PRRT_elsewhere" in c for c in calls))
        self.assertTrue(any("resolveReviewThread" in c and "PRRT_fake" in c for c in calls))
        [table] = self.findings_tables()
        self.assertNotIn("PRRT_elsewhere", table)
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("review thread PRRT_elsewhere is not on", log)

    def test_fix_runner_leaves_open_a_thread_whose_file_the_round_did_not_change(self):
        self.fix_brief()
        replies = '[{"thread":"PRRT_fake","reply":"Addressed","resolve":true}]'
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies,
                               FAKE_THREAD_PATH="other.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in calls))
        self.assertFalse(any("resolveReviewThread" in c for c in calls))
        [table] = self.findings_tables()
        self.assertIn("Addressed (its file did not change, so the thread stays open)", table)

    def test_the_same_head_and_round_edits_its_findings_table_in_place(self):
        # The cap (loom#3857): one author status comment per review head and
        # round, edited as findings close, never a second one. Under operator
        # review no round comment numbers the rounds, so both runs land on the
        # same head and round.
        name, _ = self.fix_brief()
        brief = (self.inbox / (name + ".md")).read_text()
        brief = brief.replace("Fix-PR: 7\n", "Fix-PR: 7\nOperator-Review: yes\n")
        self.drop_brief(name + ".md", brief)
        first = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                              FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Still looking.","resolve":false}]')
        self.assertEqual(first.returncode, 0, first.stderr)
        [table] = self.findings_tables()
        self.assertIn("Still looking.", table)
        self.drop_brief(name + ".md", brief)
        second = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Answered: the head already guards it.","resolve":false}]')
        self.assertEqual(second.returncode, 0, second.stderr)
        [table] = self.findings_tables()
        self.assertIn("Answered: the head already guards it.", table)
        self.assertNotIn("Still looking.", table)
        writes = [c for c in self.calls() if c.startswith("gh api -X ")]
        self.assertEqual([c.split()[3] for c in writes], ["POST", "PATCH"])

    def test_a_second_round_on_one_head_posts_its_own_findings_table(self):
        # A second round on the same head is a second review round: it gets
        # its own table, numbered after the round comment's rounds.
        name, before = self.fix_brief()
        brief = (self.inbox / (name + ".md")).read_text()
        first = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                              FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"First round answer.","resolve":false}]')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.drop_brief(name + ".md", brief)
        second = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Second round answer.","resolve":false}]')
        self.assertEqual(second.returncode, 0, second.stderr)
        tables = self.findings_tables()
        self.assertEqual(len(tables), 2)
        self.assertIn("head=%s round=1 -->" % before, tables[0])
        self.assertIn("head=%s round=2 -->" % before, tables[1])
        self.assertIn("First round answer.", tables[0])
        self.assertIn("Second round answer.", tables[1])

    def test_a_new_head_posts_its_own_findings_table(self):
        # A pushed round moves the head; the next round's table is a new
        # comment for the new head, and the old table keeps the old one.
        name, before = self.fix_brief()
        brief = (self.inbox / (name + ".md")).read_text()
        first = self.run_lane(FAKE_GH_EXISTING="7",
                              FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Addressed","resolve":true}]')
        self.assertEqual(first.returncode, 0, first.stderr)
        after = self.remote_head(self.FIX_BRANCH)
        self.assertNotEqual(after, before)
        self.drop_brief(name + ".md", brief)
        second = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Answered: stale thread.","resolve":false}]')
        self.assertEqual(second.returncode, 0, second.stderr)
        tables = self.findings_tables()
        self.assertEqual(len(tables), 2)
        self.assertIn("head=%s round=1 -->" % before, tables[0])
        self.assertIn("head=%s round=2 -->" % after, tables[1])
        self.assertIn("Fixed in commit %s" % after[:7], tables[0])
        self.assertIn("Answered: stale thread.", tables[1])

    def test_fix_runner_skips_a_reply_the_text_check_refuses(self):
        self.fix_brief()
        # Not ASCII, so bus/text.py and checked_text refuse it.
        replies = json.dumps([{"thread": "PRRT_fake", "reply": "Addressed \u2014 done", "resolve": True}])
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES=replies)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("addPullRequestReviewThreadReply" in c or "resolveReviewThread" in c
                             for c in self.calls()))
        self.assertEqual(self.findings_tables(), [])

    def test_fix_runner_ignores_invalid_replies_file(self):
        self.fix_brief()
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_REPLIES='[{"thread":4}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("addPullRequestReviewThreadReply" in c or "resolveReviewThread" in c
                             for c in self.calls()))
        self.assertEqual(self.findings_tables(), [])

    def test_a_fix_round_with_no_commit_on_the_head_its_checks_failed_on_is_a_failed_round(self):
        # 2026-10-26: four rounds of one ticket answered a thread or repaired
        # the PR text, committed nothing, and each reported done with both
        # failing checks still red on the same head.
        name, before = self.fix_brief(with_head=True)
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Not applicable.","resolve":true}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertFalse((self.inbox / "done" / (name + ".md")).exists())
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("failed: [work] fix round made no commit, so the checks it was asked to fix "
                      "still fail on %s, the head CI failed them on: lint; nothing pushed"
                      % before[:12], log)
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in self.calls()))
        self.assertEqual(self.findings_tables(), [])
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)

    def test_a_round_that_only_answers_the_review_checks_findings_is_still_done(self):
        # The review check fails while its findings stand; a round may answer
        # a finding instead of changing code, so it alone never fails a
        # no-commit round.
        name, before = self.fix_brief(with_head=True, check="Grug - Elder")
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Not applicable.","resolve":true}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        [table] = self.findings_tables()
        self.assertIn("| `PRRT_fake` | `fix.txt` |", table)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)

    def test_a_fix_round_log_says_when_no_contract_check_maps_to_the_failing_checks(self):
        name, _ = self.fix_brief(with_head=True)
        result = self.run_lane(FAKE_GH_EXISTING="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("%s: no validation contract check maps to the failing checks (lint): the "
                      "repo has no .loom/validation.conf, so CI is the first to run them on the "
                      "new head" % name, log)

    def test_reply_only_fix_posts_its_table_without_a_commit_or_push(self):
        name, before = self.fix_brief()
        result = self.run_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="replies-only",
                               FAKE_REPLIES='[{"thread":"PRRT_fake","reply":"Not applicable: false positive.","resolve":true}]')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any("addPullRequestReviewThreadReply" in c for c in calls))
        # No commit touched the thread's file, so the answer alone resolves nothing.
        self.assertFalse(any("resolveReviewThread" in c for c in calls))
        self.assertFalse(any(c.startswith("git push") for c in calls))
        [table] = self.findings_tables()
        self.assertIn("Not applicable: false positive. (its file did not change, so the thread stays open)", table)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)

    def test_a_provider_usage_limit_is_a_limit_not_a_failure(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        started = datetime.now(timezone.utc)
        result = self.run_lane(FAKE_AGENT="limit", TZ="UTC")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [limit] agent exited 1: provider limit reached", log)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("provider limit reached", beat["reason"])
        # The stated reset time, its next occurrence (2026-10-21).
        self.assert_next_occurrence(beat["retry_at"], 12, 21, started)
        # The next brief waits until the provider limit lifts.
        agents = sum(c.startswith("codex ") for c in self.calls())
        self.drop_brief("T043-next.md", BRIEF.replace("T042", "T043"))
        self.run_lane()
        self.assertEqual(sum(c.startswith("codex ") for c in self.calls()), agents)
        self.assertTrue((self.inbox / "T043-next.md").exists())

    def test_a_timeout_whose_output_only_mentions_a_quota_is_not_a_limit(self):
        # Three Spark lanes were held an hour as "provider limit reached": each
        # agent timed out after printing git log, whose newest subject said "A
        # lane at its quota is not a broken lane" (2026-10-20).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_EXIT="124", FAKE_OUT=(
            "4c48db6 A lane at its quota is not a broken lane, and a second close says why\n"
            "Read docs/USAGE.md [limit=25, offset=626]"))
        log = self.run_log()
        self.assertNotIn("[limit]", log)
        self.assertIn("[transient]", log)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertNotIn("limit", beat.get("reason") or "")

    def test_a_run_killed_with_sigterm_writes_no_month_long_provider_limit(self):
        # loom#2683: a codex run killed with exit 143 had read text about a
        # monthly usage limit, and the lane was held until the next month
        # while its sibling slots ran agents.
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_EXIT="143", FAKE_OUT=(
            "docs/USAGE.md: a monthly usage limit holds the lane until the first of the month\n"
            "Terminated"))
        log = self.run_log()
        self.assertNotIn("[limit]", log)
        self.assertIn("[transient] agent exited 143", log)
        self.assertFalse((self.loom / "state" / "usage" / "codex.provider-limit.json").exists())
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertNotIn("provider limit reached", beat.get("reason") or "")
        self.assertLess(int(beat.get("retry_at") or 0), time.time() + 86400)

    def test_a_limit_word_in_a_tool_result_is_not_a_limit(self):
        # Two Spark lanes were held an hour as "provider limit reached": each
        # agent read code about rate limits and timed out, and the only match
        # was in its JSON tool results (2026-10-21).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_EXIT="124", FAKE_OUT=(
            '{"type":"step_start","part":{}}\n'
            '{"type":"tool_use","part":{"state":{"output":"a lane at its usage limit '
            'waits; HTTP 429 means too many requests"}}}\n'
            '{"type":"text","part":{"text":"The rate limit path is next."}}\n'
            '{"type":"step_finish","part":{}}'))
        log = self.run_log()
        self.assertNotIn("[limit]", log)
        self.assertIn("[transient]", log)

    def test_a_provider_error_event_is_still_a_limit(self):
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            '{"type":"tool_use","part":{"state":{"output":"ok"}}}\n'
            '{"type":"error","error":{"message":"429 Too Many Requests: usage limit reached"}}'))
        self.assertIn("[limit]", self.run_log())

    def test_a_fake_agent_that_prints_a_terminal_limit_line_and_sleeps_is_stopped_within_2_minutes_and_the_lane_is_held(self):
        self.drop_brief()
        start = time.time()
        result = self.run_lane(FAKE_AGENT="terminal-limit", timeout=120)
        elapsed = time.time() - start
        self.assertLess(elapsed, 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("limit", beat["reason"])

    def test_a_fake_agent_that_prints_one_retryable_429_and_goes_on_is_not_stopped(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="retryable-429")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        beat = self.beat("codex")
        self.assertTrue(beat["available"])

    def test_a_bare_429_then_an_unrelated_retry_error_neither_stops_the_agent_nor_holds_the_provider(self):
        # loom#2401: a retryable 429 armed the kill, so a later AI_RetryError
        # from a different fault was read as a limit.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="bare-429-then-retry-error")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)
        self.assertTrue(self.beat("codex")["available"])
        self.assertFalse((self.loom / "run" / "codex.lock" / "watchdog-limit").exists())

    # The per-run memory cap (LOOM_AGENT_MEM_GB): a runaway agent fails its
    # own run, not the whole lane container with every slot in it.
    def test_an_agent_under_the_memory_cap_runs_as_before(self):
        self.drop_brief()
        result = self.run_lane(FAKE_HOG_MB="40", FAKE_HOG_HOLD="3",
                               LOOM_AGENT_MEM_GB="1", LOOM_AGENT_MEM_POLL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.run_log())
        self.assertNotIn("memory cap", self.run_log())
        self.assertFalse((self.loom / "run" / "codex.lock" / "mem-over").exists())

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_an_agent_over_the_memory_cap_is_stopped_with_the_reason_and_other_processes_live_on(self):
        # Another slot's agent: a process outside this run's tree holding
        # more than the cap. It is neither counted nor stopped.
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; held = b'x' * (300 * 1048576); time.sleep(120)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.drop_brief()
        start = time.time()
        result = self.run_lane(FAKE_HOG_MB="400", FAKE_HOG_HOLD="90",
                               LOOM_AGENT_MEM_GB="0.15", LOOM_AGENT_MEM_POLL="1", timeout=80)
        self.assertLess(time.time() - start, 75)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log()
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), log)
        self.assertIn("[transient]", log)
        self.assertIn("over the 153 MB per-run memory cap (LOOM_AGENT_MEM_GB)", log)
        self.assertIsNone(other.poll(), "a process outside the run was stopped")
        # The reason reaches the ticket's outcome note.
        self.assertTrue(any("per-run memory cap" in b for b in self.tail_bodies()), self.tail_bodies())

    def test_the_memory_cap_defaults_to_a_share_of_the_container_limit(self):
        # The function moved to lanes/agent_mem.sh, shared with the station's rewrite agent.
        function = re.search(r"^agent_mem_cap_kb\(\) \{\n.*?^\}\n",
                             (RUNNER.parent / "agent_mem.sh").read_text(), re.S | re.M).group(0)
        limit = Path(self._tmp.name) / "memory.max"

        def cap(**env):
            run = subprocess.run(["bash", "-c", function + "agent_mem_cap_kb"], capture_output=True,
                                 text=True, check=True,
                                 env={"PATH": "/usr/bin:/bin", "LOOM_CGROUP_MEMORY_MAX": str(limit), **env})
            return int(run.stdout.strip())

        limit.write_text("%d\n" % (6 * 1024 ** 3))
        # One slot in a 6 GiB container: 85 percent of it.
        self.assertEqual(cap(LOOM_POD_SLOTS="tinker"), 6 * 1024 * 1024 * 85 // 100)
        # Two slots in 32 GiB: each half of 85 percent.
        limit.write_text("%d\n" % (32 * 1024 ** 3))
        self.assertEqual(cap(LOOM_POD_SLOTS="spark spark-2"), 32 * 1024 * 1024 * 85 // 100 // 2)
        # Four slots in 16 GiB: a quarter would be 3.4 GB, under the 4 GB
        # floor an agent running a repo's suite needs.
        limit.write_text("%d\n" % (16 * 1024 ** 3))
        self.assertEqual(cap(LOOM_POD_SLOTS="spark spark-2 spark-3 spark-4"), 4 * 1024 * 1024)
        # A container smaller than the floor: 85 percent of it.
        limit.write_text("%d\n" % (2 * 1024 ** 3))
        self.assertEqual(cap(LOOM_POD_SLOTS="a b"), 2 * 1024 * 1024 * 85 // 100)
        # No container limit (a Mac lane, "max"): 4 GB.
        limit.write_text("max\n")
        self.assertEqual(cap(), 4 * 1024 * 1024)
        # The setting wins; 0 turns the cap off; a word that is not a number is ignored.
        self.assertEqual(cap(LOOM_AGENT_MEM_GB="2.5"), int(2.5 * 1024 * 1024))
        self.assertEqual(cap(LOOM_AGENT_MEM_GB="0"), 0)
        self.assertEqual(cap(LOOM_AGENT_MEM_GB="lots"), 4 * 1024 * 1024)

    # A runner killed mid-run without its EXIT trap (an out-of-memory kill of
    # the lane container takes every process at once) leaves the brief in the
    # inbox; the next start resumed it, and it died again, every time.
    def test_a_clean_run_leaves_no_mid_run_marker(self):
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertEqual(sorted(p.name for p in (self.loom / "logs" / "codex").glob("T042-fix-the-thing.*")
                                if p.suffix in (".running", ".deaths")), [])

    def test_a_run_that_died_mid_run_is_counted_and_run_again(self):
        self.drop_brief()
        logs = self.loom / "logs" / "codex"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "T042-fix-the-thing.running").touch()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("died mid-run", self.run_log())
        self.assertIn("death 1 of 3", self.run_log())
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.run_log())
        # The brief left the inbox, so its count went with it.
        self.assertFalse((logs / "T042-fix-the-thing.deaths").exists())
        self.assertFalse((logs / "T042-fix-the-thing.running").exists())

    def test_the_third_death_of_the_same_run_parks_it_unrun(self):
        self.drop_brief()
        logs = self.loom / "logs" / "codex"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "T042-fix-the-thing.running").touch()
        (logs / "T042-fix-the-thing.deaths").write_text("2\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log()
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), log)
        self.assertIn("[transient] the run died mid-run 3 times", log)
        self.assertNotIn("codex exec", self.log.read_text(), "the agent ran a fourth time")
        self.assertTrue(any("died mid-run 3 times" in b for b in self.tail_bodies()), self.tail_bodies())

    def watchdog_tails(self):
        """Pids of tail readers on this test's lane logs."""
        ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        logs = str(self.loom / "logs")
        rows = [line.strip().split(None, 1) for line in ps.splitlines() if line.strip()]
        return [int(row[0]) for row in rows
                if len(row) == 2 and row[1].startswith("tail ") and logs in row[1]]

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_no_watchdog_tail_outlives_the_agent(self):
        # loom#2401: the watchdog's tail -f reader was never stopped by the
        # watchdog itself, so one could be left per run.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="terminal-limit", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        time.sleep(0.5)
        self.assertEqual(self.watchdog_tails(), [])

    def test_a_full_free_pool_is_a_short_limit_not_the_agents_failure(self):
        # The shared free pool answered "has no lane available" 18 times; the
        # runs were classed limit, transient or work at random (2026-10-21).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            "Error: free pool (private) has no lane available; retry after 1s"))
        self.assertIn("[limit]", self.run_log())
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertLessEqual(beat["retry_at"] - time.time(), 120)
    def test_a_stated_reset_time_holds_the_lane_until_then(self):
        # Codex said when its limit resets and the lane retried every hour
        # anyway, a ticket round each time: one ticket failed rounds 6 to 11
        # an hour apart (2026-10-21). A reset days away is trusted up to a week.
        later = (datetime.now(timezone.utc) + timedelta(days=3)).replace(
            hour=12, minute=0, second=0, microsecond=0)
        day = later.day
        suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
        stamp = "%s %d%s, %d %s" % (later.strftime("%b"), day, suffix, later.year,
                                    later.strftime("%I:%M %p").lstrip("0"))
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", TZ="UTC", FAKE_OUT=(
            "ERROR: You've hit your usage limit. Upgrade to Pro or try again at %s." % stamp))
        self.assertIn("[limit]", self.run_log())
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertEqual(int(beat["retry_at"]), int(later.timestamp()))

    def test_a_reset_time_of_day_is_its_next_occurrence(self):
        later = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(second=0, microsecond=0)
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", TZ="UTC", FAKE_OUT=(
            "ERROR: You've hit your usage limit. Try again at %s." % later.strftime("%I:%M %p").lstrip("0")))
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertEqual(int(beat["retry_at"]), int(later.timestamp()))

    def test_a_stated_reset_duration_holds_the_lane(self):
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            "Individual quota reached. Please upgrade your subscription to increase your limits. "
            "Resets in 87h14m1s."))
        self.assertIn("[limit]", self.run_log())
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        expected = time.time() + 87 * 3600 + 14 * 60
        self.assertAlmostEqual(beat["retry_at"], expected, delta=60)

    def _classify_failure_seam(self, out, status=1, edited=False, lane="codex"):
        """Invoke classify_failure directly from lanes/agent_cli.sh."""
        cli = RUNNER.parent / "agent_cli.sh"
        tail = "\n".join([l for l in out.splitlines() if l.strip()][-5:])
        script = (
            'LANE="$1"; LIMIT_WAIT=3600\n'
            f'. "{cli}"\n'
            'classify_failure "$2" "$3" "$4" "$5"\n'
            'printf "%s\\n" "$FAIL_CLASS"\n'
        )
        res = subprocess.run(
            ["bash", "-c", script, "bash", lane, str(status), out, "edited" if edited else "", tail],
            capture_output=True, text=True, check=True,
        )
        return res.stdout.strip()

    def test_provider_quota_messages_are_still_limits(self):
        samples = (
            "429 RESOURCE_EXHAUSTED quota resets in 1 hours",
            "Error: You exceeded your current quota, please check your plan",
            "error: Individual quota reached. Resets in 2h",
            "quota exceeded for this project",
        )
        for out in samples:
            with self.subTest(out=out):
                self.assertEqual(self._classify_failure_seam(out, 1, False), "limit")
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=samples[0])
        self.assertIn("[limit]", self.run_log())

    def test_a_limited_ladder_model_falls_back_on_the_next_pass(self):
        models = "gpt-test-high gpt-test-low"
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        first = self.run_lane(LOOM_CODEX_MODELS=models, FAKE_AGENT="say",
                              FAKE_OUT="429 RESOURCE_EXHAUSTED quota resets in 1 hours")
        self.assertEqual(first.returncode, 0, first.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])
        self.assertIn("gpt-test-high", beat["reason"])
        self.assertIn("--model gpt-test-high", "\n".join(self.calls()))
        self.drop_brief("T043-next.md", BRIEF.replace("T042", "T043"))
        second = self.run_lane(LOOM_CODEX_MODELS=models)
        self.assertEqual(second.returncode, 0, second.stderr)
        calls = "\n".join(self.calls())
        self.assertIn("--model gpt-test-low", calls)

    def test_a_ladder_holds_only_when_every_model_is_limited(self):
        models = "gpt-test-high gpt-test-low"
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(LOOM_CODEX_MODELS=models, FAKE_AGENT="say",
                      FAKE_OUT="429 RESOURCE_EXHAUSTED quota resets in 2 hours")
        self.drop_brief("T043-next.md", BRIEF.replace("T042", "T043"))
        self.run_lane(LOOM_CODEX_MODELS=models, FAKE_AGENT="say",
                      FAKE_OUT="429 RESOURCE_EXHAUSTED quota resets in 3 hours")
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("gpt-test-high until", beat["reason"])
        self.assertIn("gpt-test-low until", beat["reason"])
        self.assertGreater(beat["retry_at"], int(time.time()))

    def test_an_account_quota_limits_every_model_and_takes_the_lane_offline(self):
        # agy, 2026-10-18: "Individual quota reached ... Resets in 67h" marked
        # only the model that ran; the lane stayed available and the station
        # claimed a ticket on it every few minutes for an hour.
        models = "gpt-test-high gpt-test-low"
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        result = self.run_lane(
            LOOM_CODEX_MODELS=models, FAKE_AGENT="say",
            FAKE_OUT="RESOURCE_EXHAUSTED (code 429): Individual quota reached. "
                     "Resets in 67h19m45s.")
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("account quota reached", beat["reason"])
        limits = (self.loom / "state" / "usage" / "codex.models").read_text()
        self.assertIn("gpt-test-high ", limits)
        self.assertIn("gpt-test-low ", limits)

    def test_a_pass_with_no_brief_stays_unavailable_while_every_model_is_limited(self):
        # agy, 2026-10-19: a quota on all four of its models; each pass with an
        # empty inbox said available, and the station claimed a ticket there
        # every few minutes that failed at once (rounds 10 to 12 of one ticket).
        now = int(time.time())
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / "codex.models").write_text(
            "gpt-test-high %d account-quota\ngpt-test-low %d account-quota\n"
            % (now + 3600, now + 7200))
        result = self.run_lane(LOOM_CODEX_MODELS="gpt-test-high gpt-test-low")
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: all models limited: gpt-test-high until"),
                        beat["reason"])
        self.assertEqual(beat["retry_at"], now + 7200)
        # One model off its limit makes the lane available again.
        (self.loom / "state" / "usage" / "codex.models").write_text(
            "gpt-test-high %d account-quota\n" % (now + 3600))
        self.run_lane(LOOM_CODEX_MODELS="gpt-test-high gpt-test-low")
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])

    def held_agy_lane(self, models, holds, reply):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True)
        limits = usage / "agy.models"
        limits.write_text("".join(f"{model} {until} account quota reached\n"
                                  for model, until in holds.items()))
        old = time.time() - 3600
        os.utime(limits, (old, old))
        lane_home = self.home / "lane-user"
        cli = lane_home / "bin" / "agy"
        self.write_tool(cli, '#!/bin/bash\n'
                        '[ "$1" = -p ] && [ -n "$2" ] || exit 2\n'
                        'while [ "$#" -gt 1 ] && [ "$1" != --model ]; do shift; done\n'
                        '[ "$1" = --model ] || exit 2\n'
                        'echo "$2" >> "$HOME/probes"\n' + reply)
        self.write_tool(self.bin / "runas", FAKE_RUNAS)
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\n[ "$1" = -p ] || exit 2\nshift 2\nexec "$@"\n')
        self.write_tool(self.bin / "codesign", '#!/bin/sh\necho "CodeDirectory flags=0x10000(runtime)"\n')
        env = dict(LOOM_AGY_HOME=str(lane_home), LOOM_AGY_BIN=str(cli),
                   LOOM_AGY_RUNAS=str(self.bin / "runas"), LOOM_AGY_KEY_SSM="/k/kc",
                   FAKE_SECRET__k_kc="test", LOOM_AGY_MODELS=" ".join(models))
        return env, lane_home / "probes"

    def test_held_agy_lane_is_available_on_the_pass_its_cli_answers(self):
        high, low = "gemini-3.8-flash-high", "gemini-3.8-flash-low"
        until = int(time.time()) + 86400
        env, probes = self.held_agy_lane([high, low], {high: until, low: until},
                                         'if [[ "$2" = *-low ]]; then echo "Ready."; else echo "Starting" >&2; fi\n')
        result = self.run_lane("agy", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("agy")
        self.assertTrue(beat["available"], beat)
        self.assertEqual(beat["limited_models"], {high: until})
        self.assertEqual(probes.read_text().splitlines(), [high, low])

    def test_refused_agy_recheck_records_the_stated_reset(self):
        model = "gemini-3.8-flash-low"
        now = int(time.time())
        env, _ = self.held_agy_lane([model], {model: now + 3600},
                                    'echo "Individual quota reached. Resets in 2h3m." >&2\nexit 1\n')
        result = self.run_lane("agy", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("agy")
        self.assertFalse(beat["available"])
        self.assertGreaterEqual(beat["retry_at"], now + 7380)
        self.assertLessEqual(beat["retry_at"], int(time.time()) + 7380)
        self.assertEqual(beat["limited_models"], {model: beat["retry_at"]})

    def test_agy_rechecks_only_held_configured_flash_models_once_per_interval(self):
        high, medium, low = ("gemini-3.8-flash-" + effort for effort in ("high", "medium", "low"))
        other = "gemini-4-argon-high"
        now = int(time.time())
        env, probes = self.held_agy_lane([high, high, low, other],
                                         {high: now + 3600, medium: now + 3600,
                                          low: now - 1, other: now + 3600},
                                         'echo "Individual quota reached." >&2\nexit 1\n')
        for _ in range(2):
            result = self.run_lane("agy", **env)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(probes.read_text().splitlines(), [high])
        self.assertEqual(self.beat("agy")["limited_models"][high], now + 3600)
        limits = self.loom / "state" / "usage" / "agy.models"
        os.utime(limits, (now - 1800, now - 1800))
        self.run_lane("agy", **env)
        self.assertEqual(probes.read_text().splitlines(), [high, high])

    def test_agy_recheck_honors_retry_after_even_if_the_cli_exits_zero(self):
        model = "gemini-3.8-flash-medium"
        now = int(time.time())
        env, _ = self.held_agy_lane([model], {model: now + 3600},
                                    'echo "HTTP 429: Retry-After: 900" >&2\n')
        result = self.run_lane("agy", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("agy")
        self.assertFalse(beat["available"])
        self.assertGreaterEqual(beat["retry_at"], now + 900)
        self.assertLessEqual(beat["retry_at"], int(time.time()) + 900)

    def test_ticket_model_is_not_swapped_for_a_ladder_model(self):
        self.drop_brief("T042-fix-the-thing.md",
                        BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: gpt-test-high"))
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / "codex.models").write_text(
            "gpt-test-high %d provider-limit\n" % (int(time.time()) + 3600))
        result = self.run_lane(LOOM_CODEX_MODELS="gpt-test-high gpt-test-low")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = "\n".join(self.calls())
        self.assertNotIn("--model gpt-test-low", calls)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_the_heartbeat_names_each_limited_model_until_its_reset(self):
        # The lane stays available for its other model; the station reads
        # limited_models so a ticket pinned to the limited one is not claimed
        # here again before the reset (it was, every pass, on 2026-10-18).
        until = int(time.time()) + 3600
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / "codex.models").write_text(
            "gpt-test-high %d provider-limit\ngpt-test-low %d provider-limit\n"
            % (until, int(time.time()) - 60))
        self.drop_brief("T042-fix-the-thing.md",
                        BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: gpt-test-high"))
        result = self.run_lane(LOOM_CODEX_MODELS="gpt-test-high gpt-test-low")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [limit] limit: requested model gpt-test-high limited until", log)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])
        self.assertEqual(beat["limited_models"], {"gpt-test-high": until})

    def test_empty_api_credit_holds_the_lane_for_24_hours(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        before = int(time.time())
        result = self.run_lane(FAKE_AGENT="say", FAKE_OUT="Credit balance is too low")
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("out of credit", beat["reason"])
        self.assertGreaterEqual(beat["retry_at"], before + 86400)
        self.assertLessEqual(beat["retry_at"], int(time.time()) + 86400)

    def source_functions(self, *names):
        text = RUNNER.read_text()
        found = {n: re.search(r"^%s\(\) \{(\n.*?^\}|[^\n]*\})\n" % n, text, re.S | re.M) for n in names}
        missing = [n for n, m in found.items() if m is None]
        self.assertFalse(missing, "function not found in runner: %s" % ", ".join(missing))
        return "".join(found[n].group(0) for n in names)

    def test_opencode_described_step_rejects_an_empty_event_stream(self):
        function = self.source_functions("opencode_described_step")
        self.assertIn("events_processed = False", function)
        self.assertIn("if not events_processed:", function)
        code = re.search(r"<<'PY'\n(.*?)\nPY", function, re.S)
        self.assertIsNotNone(code, "embedded event parser not found")
        events = self.home / "empty-opencode-events.jsonl"
        events.write_text("")
        result = subprocess.run(["python3", "-I", "-c", code.group(1), str(events)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_the_agy_run_may_write_its_file_secret_store_and_not_the_keychains(self):
        # 2026-10-24: agy reads its keychain sign-in by running
        # /usr/bin/security, which the lane sandbox denies (#1465), and falls
        # back to its file store under Library/Application Support/antigravity.
        # The lane user's home allowed no write there, so agy could neither
        # keep nor refresh a token, and every run asked for a browser login
        # (#1620). The Keychains folder needs no write any more.
        home = self.home / "agy-home"
        home.mkdir()
        script = ('LANE=agy AGY_HOME="%s"\n' % home
                  + self.source_functions("agy_write_rules") + 'agy_write_rules "(subpath \\"/t\\")"\n')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        h = str(home.resolve())
        self.assertIn('(subpath "%s/Library/Application Support/antigravity")' % h, result.stdout)
        self.assertNotIn("Library/Keychains", result.stdout)

    def test_free_slots_use_distinct_pinned_gateway_routes(self):
        script = self.source_functions("setting_var", "lane_var", "lane_setting") + 'lane_setting URL'
        routes = {
            "free-ollama": "/free/ollama-cloud/v1",
            "free-gemma": "/free/gemini/v1",
            "free-nvidia": "/free-public/nvidia-nim/v1",
            "free-kilo": "/free-public/kilo/v1",
            "free-groq": "/free-public/groq/v1",
        }
        for slot, route in routes.items():
            with self.subTest(slot=slot):
                env = self.lane_env(SLOT=slot, LANE="free",
                                    LOOM_FREE_GATEWAY_URL="https://gateway.example.invalid/")
                result = subprocess.run(["bash", "-c", script], env=env,
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout, "https://gateway.example.invalid" + route)

    def hold_credit(self, slot, until=4102444800):
        script = self.source_functions("write_beat", "utc", "hold_shared_credit") + (
            'heartbeat() { :; }\nhold_shared_credit "$1"')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": slot,
               "LOOM_ROOT": str(RUNNER.parent.parent)}
        return subprocess.run(["bash", "-c", script, "bash", str(until)], env=env,
                              capture_output=True, text=True, check=True)

    def beats(self):
        usage = self.loom / "state" / "usage"
        # Heartbeats only: a codex pass also writes its codex.meter.json.
        return {p.stem: json.loads(p.read_text()) for p in usage.glob("*.json") if "." not in p.stem}

    def test_empty_credit_on_one_anthropic_slot_holds_all_eight(self):
        self.hold_credit("anthropic-3")
        beats = self.beats()
        self.assertEqual(sorted(beats), sorted(["anthropic"] + ["anthropic-%d" % n for n in range(2, 9)]))
        for beat in beats.values():
            self.assertFalse(beat["available"])
            self.assertEqual(beat["retry_at"], 4102444800)
            self.assertTrue(beat["reason"].startswith("limit: out of credit"))

    def test_empty_credit_on_a_slot_outside_the_shared_credit_holds_only_itself(self):
        self.hold_credit("codex")
        self.assertEqual(self.beats(), {})
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="Credit balance is too low")
        self.assertEqual(list(self.beats()), ["codex"])

    def test_a_usage_limit_on_one_anthropic_slot_holds_only_that_slot(self):
        # A usage limit (not credit) goes through the same path as codex's: one heartbeat.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="limit")
        self.assertEqual(list(self.beats()), ["codex"])

    def test_a_missing_limit_file_prints_nothing(self):
        script = self.source_functions("limit_held", "utc") + (
            'LIMIT_FILE="$LOOM_HOME/state/usage/x.limit" LIMIT_HOLD=900\nlimit_held; echo "rc=$?"')
        result = subprocess.run(["bash", "-c", script], env={**self.lane_env(), "LOOM_HOME": str(self.loom)},
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "rc=1")
        self.assertEqual(result.stderr, "")

    def test_a_limit_line_before_the_last_lines_of_output_is_still_a_limit(self):
        # loom#934: a provider limit the CLI prints before more output is still
        # a limit, because the runner now classifies from the whole run output;
        # the lane stays held until the reset.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="early-limit")
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [limit]", log)
        self.assertNotIn("failed: [transient]", log)
        self.assertNotIn("failed: [work]", log)
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])
        self.assertGreater(beat["retry_at"], int(time.time()))

    def test_a_usage_limit_followed_by_more_output_is_classed_limit(self):
        # loom#934, grug issue 1186 r7 on codex-2: the limit line, then three
        # "failed to record rollout items" lines, "tokens used" and the count,
        # five non-blank lines after the limit. The last five lines hold none
        # of it, so the old tail-only check logged [work] agent exited 1. The
        # runner classifies from the whole run output: this is a limit that
        # holds the lane, and the reason shown to people stays the short limit
        # reason rather than the whole output.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        tail = "\n".join([
            "ERROR: You've hit your usage limit. Try again at Oct 19th, 2026 12:07 AM.",
            "ERROR: You've hit your usage limit. Try again at Oct 19th, 2026 12:07 AM.",
            "failed to record rollout items",
            "failed to record rollout items",
            "failed to record rollout items",
            "tokens used",
            "42,964",
        ])
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=tail, FAKE_EDIT="1", FAKE_EXIT="1")
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [limit]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertNotIn("failed: [transient]", log)
        reason = self.failure_line()
        self.assertTrue(reason.startswith("[limit] "), reason)
        self.assertNotIn("tokens used", reason)
        self.assertNotIn("42,964", reason)
        beat = self.beat()
        self.assertFalse(beat["available"])
        self.assertGreater(beat["retry_at"], int(time.time()))

    def test_a_timeout_after_a_leaking_edit_keeps_no_branch_on_a_public_repo(self):
        # A -timedout- branch is pushed to the public origin like a pull
        # request, so the leak scan gates it the same way.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.write_tool(self.bin / "codex", "#!/usr/bin/env bash\ncat > /dev/null\n"
                        "printf 'contact %s\\n' \"$(printf 'MTAuMjMuNC41' | base64 -d)\" > fix.txt\n"
                        "exit 124\n")
        self.run_lane()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)
        self.assertIn("leak scan refused or could not check the edits", self.failure_line())
        # The scan of the edits refused; the failed run's log tail is then
        # scanned too before any of it is posted.
        calls = self.scanner_calls()
        self.assertEqual([c.split()[0] for c in calls], ["--diff", "--text-file"], calls)
        self.assertTrue(calls[0].endswith(self.DENY), calls)

    def test_a_timeout_keeps_no_branch_on_a_public_repo_when_the_deny_list_is_unreadable(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EDIT="1", FAKE_EXIT="124",
                      FAKE_DENY_UNREADABLE="1")
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)
        self.assertIn("leak scan refused or could not check the edits", self.failure_line())

    def test_a_timeout_after_editing_keeps_the_edits_on_a_timedout_branch(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EDIT="1", FAKE_EXIT="124")
        reason = self.failure_line()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        side = [h.split("refs/heads/")[1] for h in heads.splitlines() if "-timedout-" in h]
        self.assertEqual(len(side), 1, heads)
        self.assertTrue(side[0].startswith("loom/T042-fix-the-thing-timedout-"), side)
        self.assertTrue(reason.startswith("[transient] agent exited 124; "), reason)
        self.assertIn("the edits are on branch " + side[0], reason)
        kept = subprocess.run(["git", "--git-dir", str(self.remote), "show", side[0] + ":fix.txt"],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(kept, "partial\n")
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", heads)

    def test_a_kept_branch_leaves_out_files_the_brief_does_not_allow(self):
        # An agy run wrote .agents/hooks.json before it timed out; the next
        # lane merged the kept branch and its commit was refused for a file
        # it never wrote (2026-10-21).
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EDIT="1",
                      FAKE_HOOK="1", FAKE_EXIT="124")
        reason = self.failure_line()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        side = [h.split("refs/heads/")[1] for h in heads.splitlines() if "-timedout-" in h]
        self.assertEqual(len(side), 1, heads)
        self.assertIn("the edits are on branch " + side[0], reason)
        files = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "-r",
                                "--name-only", side[0]],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("fix.txt", files)
        self.assertNotIn(".agents/hooks.json", files)

    def kept_branch_with_failing_git(self, refuse):
        self.write_tool(self.bin / "git", """#!/usr/bin/env bash
if [[ " $* " == *" %s"* ]]; then echo 'refused' >&2; exit 1; fi
exec /usr/bin/git "$@"
""" % refuse)
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EDIT="1",
                      FAKE_HOOK="1", FAKE_EXIT="124")
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)
        reason = self.failure_line()
        self.assertIn("could not be left out, so no branch was kept", reason)
        self.assertNotIn("the edits are on branch", reason)
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertNotIn("left off the kept branch", log)
        return log

    def test_a_stray_file_that_cannot_be_removed_keeps_no_branch(self):
        log = self.kept_branch_with_failing_git("rm -q -f -- .agents/hooks.json")
        self.assertIn("could not remove .agents/hooks.json from the kept edits", log)

    def test_a_removal_that_cannot_be_committed_keeps_no_branch(self):
        log = self.kept_branch_with_failing_git("leave out files outside the brief's paths")
        self.assertIn("could not commit the removal of .agents/hooks.json from the kept edits", log)

    def test_a_limited_timeout_after_editing_still_keeps_the_edits(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="429 RESOURCE_EXHAUSTED quota resets in 1 hours",
                      FAKE_EDIT="1", FAKE_EXIT="124")
        reason = self.failure_line()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        side = [h.split("refs/heads/")[1] for h in heads.splitlines() if "-timedout-" in h]
        self.assertEqual(len(side), 1, heads)
        self.assertTrue(reason.startswith("[limit] "), reason)
        self.assertIn("the edits are on branch " + side[0], reason)

    def test_a_limit_ending_after_editing_keeps_the_edits(self):
        # A free pool that runs dry 20 minutes into a run ends it with exit 1
        # and a limit; the next attempt starts from these edits, not the base.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="429 RESOURCE_EXHAUSTED quota resets in 1 hours",
                      FAKE_EDIT="1", FAKE_EXIT="1")
        reason = self.failure_line()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        side = [h.split("refs/heads/")[1] for h in heads.splitlines() if "-timedout-" in h]
        self.assertEqual(len(side), 1, heads)
        self.assertTrue(reason.startswith("[limit] "), reason)
        self.assertIn("the edits are on branch " + side[0], reason)
        kept = subprocess.run(["git", "--git-dir", str(self.remote), "show", side[0] + ":fix.txt"],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(kept, "partial\n")

    def test_a_work_failure_after_editing_pushes_no_side_branch(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="I could not finish", FAKE_EDIT="1", FAKE_EXIT="1")
        self.assertTrue(self.failure_line().startswith("[work] "), self.failure_line())
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)

    def test_a_failed_status_read_never_names_an_uncommitted_timeout_branch(self):
        self.write_tool(self.bin / "git", """#!/usr/bin/env bash
if [[ " $* " == *" status --porcelain "* ]] &&
   [ "$(cat "$FAKE_EDITED_TREE/fix.txt" 2>/dev/null)" = partial ]; then
  count=$(cat "$FAKE_STATUS_COUNT" 2>/dev/null || echo 0)
  count=$((count + 1))
  echo "$count" > "$FAKE_STATUS_COUNT"
  if [ "$count" -eq 2 ]; then echo 'status unavailable' >&2; exit 17; fi
fi
exec /usr/bin/git "$@"
""")
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        tree = self.loom / "worktrees" / "T042-fix-the-thing"
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EDIT="1",
                      FAKE_EXIT="124", FAKE_EDITED_TREE=str(tree),
                      FAKE_STATUS_COUNT=str(self.home / "status-count"))
        reason = self.failure_line()
        self.assertIn("could not read the lane tree", reason)
        self.assertNotIn("the edits are on branch", reason)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)

    def test_a_timeout_that_edited_nothing_pushes_no_side_branch(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="still working", FAKE_EXIT="124")
        self.assertEqual(self.failure_line(), "[transient] agent exited 124")
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("-timedout-", heads)

    # A lane pod that is stopping (lanes/k8s/pod.sh) marks run/<slot>.drain
    # and then stops each agent still running. The fake agent
    # here marks the drain itself, then ends as a stopped agent does.
    def drained_agent(self, edit=True):
        marker = self.loom / "run" / "codex.drain"
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null\n",
            "cat > /dev/null\n%s: > '%s'\nexit 143\n"
            % ("echo partial > fix.txt; " if edit else "", marker), 1))
        return marker

    def side_branches(self):
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        return [h.split("refs/heads/")[1] for h in heads.splitlines() if "-timedout-" in h]

    def test_a_run_a_pod_drain_stops_keeps_its_edits_and_its_brief_for_the_next_pod(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.drained_agent()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        side = self.side_branches()
        self.assertEqual(len(side), 1, side)
        self.assertTrue(side[0].startswith("loom/T042-fix-the-thing-timedout-"), side)
        # Not parked: the brief waits in the inbox, so the station keeps the
        # ticket running, and it names the kept branch for the next run.
        brief = (self.inbox / "T042-fix-the-thing.md").read_text()
        self.assertTrue(brief.startswith(BRIEF), brief)
        self.assertIn("## Earlier attempt", brief[len(BRIEF):])
        self.assertIn("kept its edits on branch %s." % side[0], brief)
        self.assertFalse((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.run_log()
        self.assertNotIn(" failed: ", log)
        self.assertIn("stopped by a lane pod restart; the brief stays in the inbox", log)

    def test_the_next_pod_merges_the_kept_branch_of_a_drained_run(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        marker = self.drained_agent()
        self.run_lane()
        side = self.side_branches()[0]
        marker.unlink()
        self.write_tool(self.bin / "codex", FAKE_AGENT)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("merged the earlier attempt's branch %s" % side, self.run_log())

    def test_the_newest_kept_branch_is_the_one_merged(self):
        # A station brief may already name an older kept branch; a drained
        # run of it appends its own, built on top of that one.
        old, new = "loom/T042-fix-the-thing-timedout-1", "loom/T042-fix-the-thing-timedout-2"
        self.drop_brief("T042-fix-the-thing.md", BRIEF
                        + "\n## Earlier attempt\n\nAn earlier attempt kept its edits on branch %s.\n" % old
                        + "\n## Earlier attempt\n\nA lane pod restart kept its edits on branch %s.\n" % new)
        self.run_lane()
        log = self.run_log()
        self.assertIn(new, log)
        self.assertNotIn(old, log)

    def test_a_drained_run_that_edited_nothing_leaves_its_brief_as_it_was(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        self.drained_agent(edit=False)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.side_branches(), [])
        self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)
        self.assertNotIn(" failed: ", self.run_log())

    def test_a_draining_pod_takes_no_new_brief(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        (self.loom / "run").mkdir(parents=True, exist_ok=True)
        (self.loom / "run" / "codex.drain").touch()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)

    def test_a_non_limit_pattern_is_still_read_from_the_short_tail(self):
        # loom#934: the auth and transient (network) patterns still read the
        # short tail, not the whole output. A key-expiry line buried in the
        # agent's output -- not in its last five lines -- does not hold the lane
        # as auth, so a ticket that is about expired keys is not read as one.
        self.drop_brief("T042-fix-the-thing.md", BRIEF)
        out = "Error: API key expired\n" + "\n".join(
            "working on step %d" % i for i in range(1, 7))
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=out, FAKE_EDIT="1", FAKE_EXIT="1")
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertNotIn("failed: [auth]", log)
        self.assertIn("failed: [work]", log)
        self.assertTrue(self.beat()["available"])

    def test_a_finding_that_mentions_a_rate_limit_is_not_a_limit(self):
        self.drop_brief("T042-fix-the-thing.md", BRIEF + "\nThe client ignores the rate limit header.\n")
        self.run_lane(FAKE_AGENT="fail")
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [transient] agent exited 3", log)
        self.assertNotIn("failed: limit", log)

    def test_a_fix_briefs_answers_move_to_the_inbox_and_never_into_the_commit(self):
        name, _ = self.fix_brief()
        secret = Path(self._tmp.name) / "outside-secret"
        secret.write_text("do not post me\n")
        result = self.run_lane(FAKE_AGENT="answer", FAKE_GH_EXISTING="7",
                               FAKE_SECRET_FILE=str(secret))
        self.assertEqual(result.returncode, 0, result.stderr)
        answers = self.inbox / "answers" / name
        # Only the regular file named for a thread; the symlink, the hard link
        # to a file outside the tree and the FIFO are dropped unread.
        self.assertEqual(sorted(os.listdir(answers)), [".head", "PRRT_1.md"])
        self.assertEqual((answers / "PRRT_1.md").read_text(), "Not valid: a.py:2 already guards it.\n")
        # The round pushed, so its answers stand against the head it pushed.
        self.assertEqual((answers / ".head").read_text().strip(),
                         self.remote_head(self.FIX_BRANCH))
        files = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only",
                                self.remote_head(self.FIX_BRANCH)], capture_output=True, text=True).stdout.split()
        self.assertIn("fix.txt", files)
        self.assertFalse([f for f in files if f.startswith(".loom-answers")])

    def stale_text_round(self, **env):
        # The branch already has one commit and an open PR. The ticket body
        # was corrected after the PR was opened, so the generated PR sections
        # are stale. The agent makes no code change: only the PR text is
        # repaired.
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)

        old_issue = {"number": 42, "title": "Fix the thing",
                     "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                              "## Acceptance criteria\n- [ ] The thing works\n\n"
                              "## Size\nS\n\n"
                              "## Out of scope\n- Nothing else\n")}
        corrected_issue = {"number": 42, "title": "Fix the thing",
                           "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                                    "## Acceptance criteria\n- [ ] The thing works\n"
                                    "- [ ] A test covers the thing\n\n"
                                    "## Size\nS\n\n"
                                    "## Out of scope\n- Nothing else\n")}
        fix = tickets.parse_fix("example/repo", (
            "<!-- loom:fix v1 -->\nPull request: example/repo" "#7, branch %s\n\n"
            "### Check: lint\n\n    E501 line too long\n" % self.FIX_BRANCH))
        name = tickets.ticket_name("example/repo", 42, 2)
        self.drop_brief(name + ".md",
                        tickets.render_brief("example/repo", corrected_issue, "codex", 2, fix))

        old_brief = tickets.render_brief("example/repo", old_issue, "codex", 2)
        old_body = "A reviewer note at the top.\n\n" + pr_repair._render_generated(
            pr_repair._normalise(old_brief), "codex", "gpt-test-default", name)

        pr_title_file = Path(self._tmp.name) / "pr_title"
        pr_body_file = Path(self._tmp.name) / "pr_body"
        new_title_file = Path(self._tmp.name) / "new_title"
        new_body_file = Path(self._tmp.name) / "new_body"
        pr_title_file.write_text("Fix the thing")
        pr_body_file.write_text(old_body)

        before = self.remote_head(self.FIX_BRANCH)
        result = self.run_lane(
            FAKE_AGENT="noop",
            FAKE_GH_EXISTING="7",
            FAKE_GH_PR_TITLE=str(pr_title_file),
            FAKE_GH_PR_BODY=str(pr_body_file),
            FAKE_PR_TITLE=str(new_title_file),
            FAKE_PR_BODY=str(new_body_file),
            **env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)  # no code commit
        return name, new_body_file

    def test_repaired_pr_text_with_a_real_address_is_not_written(self):
        name, new_body_file = self.stale_text_round(FAKE_PERSONAL_HIT="1")
        self.assertFalse(new_body_file.exists())
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("PR text repair refused", log)

    def test_a_fix_brief_repairs_stale_pr_text_without_a_code_commit(self):
        name, new_body_file = self.stale_text_round()
        calls = self.calls()
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertFalse(any(c.startswith("gh pr create") for c in calls))
        self.assertIn("repaired PR text", log)
        new_body = new_body_file.read_text()
        self.assertIn("A reviewer note at the top.", new_body)
        self.assertIn("- [ ] A test covers the thing", new_body)
        self.assertIn("Loom ticket %s, lane codex, model gpt-test-default." % name, new_body)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_fills_an_empty_criteria_section_from_an_acceptance_heading(self):
        # The pull request opened with an empty ## Acceptance criteria (its
        # ticket wrote "## Acceptance"), so the plan check failed it. A fix
        # round now writes the ticket's criteria into the body; before, it
        # rendered the section empty again every round (2026-10-25).
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        issue = {"number": 42, "title": "Fix the thing",
                 "body": ("Difficulty: medium\n\n## Why\nThe thing is broken for every user.\n\n"
                          "## What\nFix it.\n\n## Acceptance\n- [ ] The thing works\n"
                          "- [ ] A test covers the thing\n- [ ] Nothing else changes\n\n"
                          "## Size\nS\n\n## Out of scope\n- Nothing else\n")}
        fix = tickets.parse_fix("example/repo", (
            "<!-- loom:fix v1 -->\nPull request: example/repo#7, branch %s\n\n"  # leak-guard-allow: fixture repo
            "### Check: Grug - Chief\n\n    Acceptance criteria has 0 non-empty bullets\n"
            % self.FIX_BRANCH))
        name = tickets.ticket_name("example/repo", 42, 2)
        brief = tickets.render_brief("example/repo", issue, "codex", 2, fix)
        self.drop_brief(name + ".md", brief)
        empty_body = pr_repair._render_generated(
            pr_repair._normalise(brief), "codex", "gpt-test-default", name, acceptance="")
        self.assertIn("## Acceptance criteria\n\n\nSize:", empty_body)
        pr_title_file = Path(self._tmp.name) / "pr_title"
        pr_body_file = Path(self._tmp.name) / "pr_body"
        new_body_file = Path(self._tmp.name) / "new_body"
        pr_title_file.write_text("Fix the thing")
        pr_body_file.write_text(empty_body)
        result = self.run_lane(
            FAKE_AGENT="noop",
            FAKE_GH_EXISTING="7",
            FAKE_GH_PR_TITLE=str(pr_title_file),
            FAKE_GH_PR_BODY=str(pr_body_file),
            FAKE_PR_TITLE=str(Path(self._tmp.name) / "new_title"),
            FAKE_PR_BODY=str(new_body_file),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        new_body = new_body_file.read_text()
        self.assertIn("## Acceptance criteria\n- [ ] The thing works\n"
                      "- [ ] A test covers the thing\n- [ ] Nothing else changes\n", new_body)
        self.assertEqual(hunt_plan.problems(new_body), [])
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_brief_refuses_invalid_pr_text_with_a_reason(self):
        # The agent makes no code change and the corrected ticket text fails
        # validation; the repair is refused and the reason is logged.
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)

        bad_issue = {"number": 42, "title": "Fix the thing",
                     "body": ("Difficulty: medium\n\n## Why\nBroken, ask @" + text.REVIEW_BOT_SHORT_NAME + ".\n\n## What\nFix it.\n\n"
                              "## Acceptance criteria\n- [ ] The thing works\n\n"
                              "## Size\nS\n\n"
                              "## Out of scope\n- Nothing else\n")}
        fix = tickets.parse_fix("example/repo", (
            "<!-- loom:fix v1 -->\nPull request: example/repo" "#7, branch %s\n\n"
            "### Check: lint\n\n    E501 line too long\n" % self.FIX_BRANCH))
        name = tickets.ticket_name("example/repo", 42, 2)
        self.drop_brief(name + ".md",
                        tickets.render_brief("example/repo", bad_issue, "codex", 2, fix))

        old_issue = {"number": 42, "title": "Fix the thing",
                     "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                              "## Acceptance criteria\n- [ ] The thing works\n\n"
                              "## Size\nS\n\n"
                              "## Out of scope\n- Nothing else\n")}
        old_brief = tickets.render_brief("example/repo", old_issue, "codex", 2)
        old_body = pr_repair._render_generated(
            pr_repair._normalise(old_brief), "codex", "gpt-test-default", name)

        pr_title_file = Path(self._tmp.name) / "pr_title"
        pr_body_file = Path(self._tmp.name) / "pr_body"
        new_title_file = Path(self._tmp.name) / "new_title"
        new_body_file = Path(self._tmp.name) / "new_body"
        pr_title_file.write_text("Fix the thing")
        pr_body_file.write_text(old_body)

        result = self.run_lane(
            FAKE_AGENT="noop",
            FAKE_GH_EXISTING="7",
            FAKE_GH_PR_TITLE=str(pr_title_file),
            FAKE_GH_PR_BODY=str(pr_body_file),
            FAKE_PR_TITLE=str(new_title_file),
            FAKE_PR_BODY=str(new_body_file),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("proposed text refused", log)
        self.assertIn("review bot", log)
        self.assertIn("PR text repair refused", log)
        self.assertNotIn("PR text is current", log)
        self.assertFalse(new_body_file.exists())
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())

    def test_a_fix_brief_whose_pr_text_repair_helper_fails_is_parked(self):
        # The agent makes no code change and the gh pr edit call fails; the
        # brief is parked rather than treated as "text is current".
        work = Path(self._tmp.name) / "pr-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", self.FIX_BRANCH, cwd=work)
        (work / "first.txt").write_text("first try\n")
        git("add", "first.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "First try", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)

        corrected_issue = {"number": 42, "title": "Fix the thing",
                           "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                                    "## Acceptance criteria\n- [ ] The thing works\n"
                                    "- [ ] A test covers the thing\n\n"
                                    "## Size\nS\n\n"
                                    "## Out of scope\n- Nothing else\n")}
        fix = tickets.parse_fix("example/repo", (
            "<!-- loom:fix v1 -->\nPull request: example/repo" "#7, branch %s\n\n"
            "### Check: lint\n\n    E501 line too long\n" % self.FIX_BRANCH))
        name = tickets.ticket_name("example/repo", 42, 2)
        self.drop_brief(name + ".md",
                        tickets.render_brief("example/repo", corrected_issue, "codex", 2, fix))

        old_issue = {"number": 42, "title": "Fix the thing",
                     "body": ("Difficulty: medium\n\n## Why\nBroken.\n\n## What\nFix it.\n\n"
                              "## Acceptance criteria\n- [ ] The thing works\n\n"
                              "## Size\nS\n\n"
                              "## Out of scope\n- Nothing else\n")}
        old_brief = tickets.render_brief("example/repo", old_issue, "codex", 2)
        old_body = pr_repair._render_generated(
            pr_repair._normalise(old_brief), "codex", "gpt-test-default", name)

        pr_title_file = Path(self._tmp.name) / "pr_title"
        pr_body_file = Path(self._tmp.name) / "pr_body"
        new_title_file = Path(self._tmp.name) / "new_title"
        new_body_file = Path(self._tmp.name) / "new_body"
        pr_title_file.write_text("Fix the thing")
        pr_body_file.write_text(old_body)

        before = self.remote_head(self.FIX_BRANCH)
        result = self.run_lane(
            FAKE_AGENT="noop",
            FAKE_GH_EXISTING="7",
            FAKE_GH_PR_TITLE=str(pr_title_file),
            FAKE_GH_PR_BODY=str(pr_body_file),
            FAKE_PR_TITLE=str(new_title_file),
            FAKE_PR_BODY=str(new_body_file),
            FAKE_GH_EDIT_FAIL="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)  # no code commit
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("PR text repair failed", log)
        self.assertNotIn("PR text is current", log)
        self.assertFalse(new_body_file.exists())
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())

    def advance_main(self, name, text):
        """A commit on the remote's default branch after the PR branch left it."""
        work = Path(self._tmp.name) / "main-work"
        git("clone", "-q", str(self.remote), str(work))
        (work / name).write_text(text)
        git("add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "Main moves", cwd=work)
        git("push", "-q", "origin", "main", cwd=work)

    def remote_file(self, ref, name):
        return subprocess.run(["git", "--git-dir", str(self.remote), "show", "%s:%s" % (ref, name)],
                              capture_output=True, text=True).stdout

    def parents(self, ref):
        return subprocess.run(["git", "--git-dir", str(self.remote), "rev-list", "--parents", "-n", "1", ref],
                              capture_output=True, text=True, check=True).stdout.split()[1:]

    # The agent sees the brief as its last argument; these record what it saw.
    AGENT_NOTHING = """#!/usr/bin/env bash
case "$*" in *"conflicts in: first.txt"*) echo "agent saw conflicts" >> "$FAKE_LOG" ;; esac
cat > /dev/null
"""

    def test_a_fix_brief_merges_a_moved_default_branch_even_with_no_agent_change(self):
        name, before = self.fix_brief()
        self.advance_main("main.txt", "main moved\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.remote_head(self.FIX_BRANCH)
        self.assertEqual(self.remote_file(after, "main.txt"), "main moved\n")
        self.assertEqual(self.remote_file(after, "first.txt"), "first try\n")
        self.assertEqual(len(self.parents(after)), 2)
        self.assertIn(before, self.parents(after))
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_merges_the_kept_branch_of_its_timed_out_attempt_before_the_agent(self):
        # The station names the kept branch in a fix round's brief too; the
        # runner merges it as it does for a first build (2026-11-02).
        side = self.FIX_BRANCH + "-timedout-1792595837"
        self.keep_edits(side, "origin/main", "from the timed-out round\n")
        name, _ = self.fix_brief(resume=side)
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null\n",
            "cat > /dev/null\n[ -f earlier.txt ] && echo agent-saw-earlier >> \"$FAKE_LOG\"\n", 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-saw-earlier", self.calls())
        self.assertIn("merged the earlier attempt's branch %s" % side, self.run_log(name + ".log"))

    def test_a_kept_branch_that_conflicts_is_left_out_and_logged_and_the_fix_round_still_runs(self):
        side = self.FIX_BRANCH + "-timedout-1792595838"
        self.keep_edits(side, "origin/main", "the timed-out round's first.txt\n", name="first.txt")
        name, _ = self.fix_brief(resume=side)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not merge the earlier attempt's branch %s" % side, self.run_log(name + ".log"))
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
        # The failed merge was aborted: the branch keeps its own first.txt.
        self.assertEqual(self.remote_file(self.remote_head(self.FIX_BRANCH), "first.txt"), "first try\n")

    def test_a_kept_branch_is_not_merged_over_a_default_branch_merge_that_conflicts(self):
        # The default branch merge is still pending when the kept branch would
        # merge; a second merge would abort it and the agent would never see
        # the conflict.
        side = self.FIX_BRANCH + "-timedout-1792595839"
        self.keep_edits(side, "origin/main", "from the timed-out round\n")
        name, _ = self.fix_brief(resume=side)
        self.advance_main("first.txt", "main's version\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "printf 'both kept\\n' > first.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent saw conflicts", self.calls())
        self.assertIn("could not merge the earlier attempt's branch %s" % side, self.run_log(name + ".log"))

    def test_a_fix_round_that_merges_main_scans_only_what_the_pull_request_adds(self):
        # The default branch may carry text the public repo scan flags in a
        # lane's change (its own issue refs, which its own CI accepts); a fix
        # round that merges it is not refused for them (2026-10-20).
        name, before = self.fix_brief()
        self.advance_main("main.txt", "see other" "#5\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("leak scan failed", self.run_log(name + ".log"))
        after = self.remote_head(self.FIX_BRANCH)
        self.assertEqual(self.remote_file(after, "main.txt"), "see other" "#5\n")
        self.assertIn(before, self.parents(after))
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_that_merges_main_still_scans_the_agents_change(self):
        name, before = self.fix_brief()
        self.advance_main("main.txt", "main moved\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "echo 'see other" "#9' > first.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("public repo leak scan failed", self.run_log(name + ".log"))
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())

    def test_a_fix_round_that_adds_a_stray_file_beside_a_merge_is_removed_and_pushed(self):
        # A fix round no longer retries the identical refusal: the file the
        # agent added outside the brief's paths is removed and the merge is
        # pushed (loom#1476).
        name, before = self.fix_brief()
        self.advance_main("main.txt", "main moved\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING +
                        "mkdir -p .agents; echo hook > .agents/hooks.json\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log(name + ".log")
        self.assertNotIn("commit refused", log)
        self.assertIn("left off the fix round's commits: .agents/hooks.json", log)
        after = self.remote_head(self.FIX_BRANCH)
        self.assertIn(before, subprocess.run(
            ["git", "--git-dir", str(self.remote), "rev-list", after],
            capture_output=True, text=True, check=True).stdout.split())
        self.assertEqual(self.remote_file(after, "main.txt"), "main moved\n")
        self.assertEqual(self.remote_file(after, ".agents/hooks.json"), "")
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_removes_only_the_out_of_brief_files_and_pushes_the_work(self):
        # A session file outside the brief's paths, beside the real fix: only
        # the stray goes, the fix is pushed (loom#1476).
        name, before = self.fix_brief()
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING +
                        "printf 'session notes\\n' > session-notes.txt\n"
                        "printf 'fixed again\\n' > first.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("left off the fix round's commits: session-notes.txt",
                      self.run_log(name + ".log"))
        after = self.remote_head(self.FIX_BRANCH)
        self.assertNotEqual(after, before)
        self.assertEqual(self.remote_file(after, "first.txt"), "fixed again\n")
        self.assertEqual(self.remote_file(after, "session-notes.txt"), "")
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_fix_round_whose_stray_file_cannot_be_removed_names_it_and_pushes_nothing(self):
        name, before = self.fix_brief()
        self.write_tool(self.bin / "git", """#!/usr/bin/env bash
if [[ " $* " == *" rm -q -f -- session-notes.txt "* ]]; then echo 'refused' >&2; exit 1; fi
exec /usr/bin/git "$@"
""")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING +
                        "printf 'session notes\\n' > session-notes.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log(name + ".log")
        self.assertIn("could not remove session-notes.txt from the fix round's commits", log)
        self.assertIn("commit refused: it adds files outside the brief's paths that could "
                      "not be removed: session-notes.txt; nothing pushed", log)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())

    def test_a_fix_round_names_dropped_scratch_in_its_pr_comment(self):
        name, _ = self.fix_brief()
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING +
                        "printf 'scratch\\n' > test_debug.py\n"
                        "printf 'fixed again\\n' > first.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dropped scratch files: test_debug.py", "".join(self.sticky_bodies()))
        self.assertEqual(self.remote_file(self.remote_head(self.FIX_BRANCH), "test_debug.py"), "")
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_conflict_goes_to_the_agent_and_the_runner_completes_the_merge(self):
        name, before = self.fix_brief()
        self.advance_main("first.txt", "main's version\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "printf 'both kept\\n' > first.txt\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent saw conflicts", self.calls())
        after = self.remote_head(self.FIX_BRANCH)
        self.assertEqual(self.remote_file(after, "first.txt"), "both kept\n")
        self.assertEqual(len(self.parents(after)), 2)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_conflict_in_a_path_with_a_space_is_found_whole(self):
        name, before = self.fix_brief()
        work = Path(self._tmp.name) / "space-work"
        git("clone", "-q", "-b", self.FIX_BRANCH, str(self.remote), str(work))
        (work / "my notes.txt").write_text("branch side\n")
        git("add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "notes", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        self.advance_main("my notes.txt", "main side\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING)
        self.run_lane()
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertIn("conflict markers left in my notes.txt",
                      (self.loom / "logs" / "codex" / (name + ".log")).read_text())

    def test_a_merge_base_past_the_fetch_depth_is_found_by_unshallowing(self):
        name, before = self.fix_brief()
        work = Path(self._tmp.name) / "deep-work"
        git("clone", "-q", str(self.remote), str(work))
        for i in range(210):
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-q", "--allow-empty", "-m", "main %d" % i, cwd=work)
        (work / "deep.txt").write_text("deep\n")
        git("add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "deep", cwd=work)
        git("push", "-q", "origin", "main", cwd=work)
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.remote_head(self.FIX_BRANCH)
        self.assertEqual(self.remote_file(after, "deep.txt"), "deep\n")
        self.assertIn(before, self.parents(after))
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_conflict_markers_left_by_the_agent_park_the_brief(self):
        name, before = self.fix_brief()
        self.advance_main("first.txt", "main's version\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertIn("conflict markers left in first.txt",
                      (self.loom / "logs" / "codex" / (name + ".log")).read_text())

    def test_a_fix_brief_whose_pull_request_closed_is_parked_unrun(self):
        name, before = self.fix_brief()
        result = self.run_lane(FAKE_GH_PR_STATE="MERGED")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertIn("pull request #7 is no longer open",
                      (self.loom / "logs" / "codex" / (name + ".log")).read_text())
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)

    def test_a_fix_brief_never_forces_over_a_branch_that_moved(self):
        name, before = self.fix_brief()
        # The fake agent rewrites the branch from its parent instead of
        # building on it: the push must be refused, not forced.
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "git add fix.txt", "git reset -q --hard HEAD^ && echo fixed > fix.txt && git add fix.txt"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        # The remote did not move: this run's own rewrite is a push failure.
        self.assertIn("failed: [transient] push failed",
                      (self.loom / "logs" / "codex" / (name + ".log")).read_text())
        self.assertFalse(any(c.startswith("gh pr comment") for c in self.calls()))
        self.assertEqual(self.sticky_bodies(), [])

    def test_a_push_refused_for_the_workflows_permission_is_a_factory_incident(self):
        # GitHub refuses a GitHub App's push that touches .github/workflows
        # unless the App holds the workflows permission. No lane or model can
        # change that, so it is not [transient]: five runs on three tickets
        # climbed the model ladder to claude on it (2026-10-21).
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\n"
                        "echo 'refusing to allow a GitHub App to create or update workflow"
                        " `.github/workflows/@someone [x](y).yml` without `workflows` permission' >&2\n"
                        "exit 1\n")
        hook.chmod(0o755)
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("failed: [factory] push refused: the GitHub App has no workflows permission", log)
        self.assertNotIn("[transient] push failed", log)
        self.assertTrue(any(c.startswith("gh issue create") for c in self.calls()))
        # The agent names the file: no mention or Markdown of its reaches the issue.
        filed = self.log.read_text()
        self.assertIn("it changes `.github/workflows/someonexy.yml`", filed)
        self.assertNotIn("@someone", filed)

    def test_a_fix_round_pushes_nothing_onto_a_pull_request_another_agent_claimed(self):
        name, before = self.fix_brief(claim="claim:operator")
        result = self.run_lane(FAKE_GH_CLAIM="claim:claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("failed: [transient] nothing pushed: the claim guard refused the push to %s"
                      % self.FIX_BRANCH, log)
        self.assertIn("is claimed by claim:claude", log)
        self.assertIn("whose claim is claim:operator", log)
        self.assertFalse(any(c.startswith("gh pr comment") for c in self.calls()))

    def test_a_fix_round_pushes_onto_the_stations_own_claim(self):
        name, before = self.fix_brief(claim="claim:operator")
        result = self.run_lane(FAKE_GH_CLAIM="claim:operator")
        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.remote_head(self.FIX_BRANCH)
        self.assertNotEqual(after, before)
        self.assertIn("gh api repos/example/repo/pulls?state=open&per_page=10&head=example%%3A%s"
                      % self.FIX_BRANCH.replace("/", "%2F"), self.calls())

    def test_a_fix_brief_whose_branch_moved_during_the_run_is_parked_as_branch_moved(self):
        name, before = self.fix_brief()
        # Another lane pushes to the pull request's branch while this run's
        # agent works: the push is refused, and that is not this run's failure.
        work = Path(self._tmp.name) / "pr-work"
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "printf '%s\\n' \"${FAKE_AGENT_TEXT:-fixed}\" > fix.txt\n",
            "(cd %s && echo other > other.txt && git add other.txt &&"
            " git -c user.name=t -c user.email=t@example.invalid commit -qm Other &&"
            " git push -q origin %s)\n"
            "printf '%%s\\n' \"${FAKE_AGENT_TEXT:-fixed}\" > fix.txt\n" % (work, self.FIX_BRANCH), 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        moved = self.remote_head(self.FIX_BRANCH)
        self.assertNotEqual(moved, before)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        log = (self.loom / "logs" / "codex" / (name + ".log")).read_text()
        self.assertIn("failed: [work] branch moved: %s is at %s on the remote, not %s"
                      % (self.FIX_BRANCH, moved[:12], before[:12]), log)
        self.assertNotIn("failed: push failed", log)
        self.assertFalse(any(c.startswith("gh pr comment") for c in self.calls()))
        self.assertEqual(self.sticky_bodies(), [])

    def test_a_codex_lane_runs_luna_whatever_model_the_brief_pins(self):
        # The operator, 2026-10-21: codex lanes run gpt-6-luna only. 53 of 72
        # codex runs in a day ran the ladder's gpt-6-sol pin and spent the
        # weekly limit.
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: gpt-6-sol"))
        self.run_lane(LOOM_CODEX_ONLY_MODEL="gpt-6-luna", LOOM_CODEX_MODEL="gpt-6-luna")
        runs = [c for c in self.calls() if c.startswith("codex ")]
        self.assertTrue(runs, self.calls())
        self.assertIn("--model gpt-6-luna", runs[0])
        self.assertNotIn("gpt-6-sol", runs[0])
        self.assertIn("ignores the brief's Model: gpt-6-sol", self.lane_log())

    def test_without_the_codex_only_model_setting_the_briefs_pin_runs(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: gpt-6-sol"))
        self.run_lane()
        runs = [c for c in self.calls() if c.startswith("codex ")]
        self.assertIn("--model gpt-6-sol", runs[0])

    def test_an_earlier_timed_out_attempts_edits_are_in_the_tree_before_the_agent(self):
        # The brief told the agent to git fetch the timed-out branch, which the
        # sandbox's read-only .git refuses: two codex runs on one ticket started
        # over and ended with no commit (2026-10-21). The runner merges it.
        side = "loom/T042-fix-the-thing-timedout-1792595837"
        work = Path(self._tmp.name) / "side-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", side, cwd=work)
        (work / "earlier.txt").write_text("from the timed-out run\n")
        git("add", "earlier.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "WIP", cwd=work)
        git("push", "-q", "origin", side, cwd=work)
        self.drop_brief(text=BRIEF + "\n## Earlier attempt\n\nAn earlier attempt timed out after "
                        "editing, and the runner kept its edits on branch %s.\n" % side)
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null\n",
            "cat > /dev/null\n[ -f earlier.txt ] && echo agent-saw-earlier >> \"$FAKE_LOG\"\n", 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-saw-earlier", self.calls())
        self.assertIn("merged the earlier attempt's branch %s" % side, self.lane_log())

    def test_an_earlier_red_check_attempts_edits_are_in_the_tree_before_the_agent(self):
        # A run parked on a red final check keeps its edits on an
        # -unvalidated- branch; the next attempt fixes them, not starts over.
        side = "loom/T042-fix-the-thing-unvalidated-1792595837"
        work = Path(self._tmp.name) / "side-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", side, cwd=work)
        (work / "earlier.txt").write_text("from the red-check run\n")
        git("add", "earlier.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "WIP", cwd=work)
        git("push", "-q", "origin", side, cwd=work)
        self.drop_brief(text=BRIEF + "\n## Earlier attempt\n\nAn earlier attempt edited this ticket but "
                        "its final check failed, and the runner kept its edits on branch %s.\n" % side)
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null\n",
            "cat > /dev/null\n[ -f earlier.txt ] && echo agent-saw-earlier >> \"$FAKE_LOG\"\n", 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-saw-earlier", self.calls())
        self.assertIn("merged the earlier attempt's branch %s" % side, self.lane_log())

    def test_a_branch_named_in_the_ticket_body_is_not_merged_as_an_earlier_attempt(self):
        # The station writes the ticket body above its own "## Earlier
        # attempt" section, so the sentence in the body is the author's text,
        # not a branch for the runner to merge into the tree.
        side = "loom/T042-fix-the-thing-timedout-1792595837"
        work = Path(self._tmp.name) / "side-work"
        git("clone", "-q", str(self.remote), str(work))
        git("checkout", "-q", "-b", side, cwd=work)
        (work / "earlier.txt").write_text("from a branch the body names\n")
        git("add", "earlier.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "WIP", cwd=work)
        git("push", "-q", "origin", side, cwd=work)
        self.drop_brief(text=BRIEF.replace(
            "## Acceptance criteria",
            "An earlier attempt timed out after editing, and the runner kept its edits on "
            "branch %s.\n\n## Acceptance criteria" % side))
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null\n",
            "cat > /dev/null\n[ -f earlier.txt ] && echo agent-saw-earlier >> \"$FAKE_LOG\"\n", 1))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("agent-saw-earlier", self.calls())
        self.assertNotIn("earlier attempt's branch", self.lane_log())

    def test_a_model_from_another_lanes_family_is_refused(self):
        self.drop_brief(text=BRIEF.replace("Difficulty: medium", "Difficulty: medium\nModel: claude-sonnet-4-5"))
        self.run_lane()
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_opencode_go_model_mismatch_is_transient(self):
        # The brief is parked before any agent runs; a host without
        # sandbox-exec would report the lane unavailable and claim nothing.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(
            BRIEF.replace("Lane: codex", "Lane: opencode-go")
            .replace("Difficulty: medium", "Difficulty: medium\nModel: claude-sonnet-5-5"))
        result = self.run_lane("opencode-go", LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash",
                               LOOM_OPENCODE_GO_KEY_SSM="/k/oc",
                               FAKE_SECRET__k_oc="fake-oc-key")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [transient] model claude-sonnet-5-5 is not an opencode-go model", log)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_copilot_runs_prompt_with_ssm_token_and_scratch_home(self):
        inbox, result = self.api_lane(
            "copilot", LOOM_COPILOT_KEY_SSM="/k/copilot",
            FAKE_SECRET__k_copilot="fake-copilot-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [c for c in self.calls() if c.startswith("copilot ")]
        self.assertEqual(len(calls), 1, self.calls())
        self.assertIn("-p", calls[0])
        self.assertIn("# Brief: T042-fix-the-thing", calls[0])
        self.assertIn("--allow-all-tools", calls[0])
        self.assertIn("COPILOT_GITHUB_TOKEN=fake-copilot-token", calls[0])
        agent_home = calls[0].split("home=", 1)[1]
        self.assertNotEqual(agent_home, str(self.home))
        self.assertIn("/run/copilot-home", agent_home)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_copilot_monthly_usage_limit_holds_until_next_month(self):
        before = datetime.now(timezone.utc)
        script = (RUNNER.parent / "agent_cli.sh").read_text() + (
            'classify_failure 1 "Copilot monthly usage limit reached" edited; '
            'printf "%s %s\\n" "$FAIL_CLASS" "$RETRY_AT"')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        kind, retry_at = result.stdout.split()
        self.assertEqual(kind, "limit")
        def next_month(now):
            year = now.year + (now.month == 12)
            month = 1 if now.month == 12 else now.month + 1
            return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
        self.assertIn(int(retry_at), (next_month(before), next_month(datetime.now(timezone.utc))))

    def classify_as(self, lane, whole, tail):
        """(class, retry_at) of a failed run with no edits on `lane`."""
        script = (RUNNER.parent / "agent_cli.sh").read_text() + (
            'LANE=%s; classify_failure 1 %s "" %s; printf "%%s|%%s\\n" "$FAIL_CLASS" "$RETRY_AT"'
            % (shlex.quote(lane), shlex.quote(whole), shlex.quote(tail)))
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        return result.stdout.strip().split("|")

    def test_copilot_allowance_wordings_hold_the_copilot_lane_for_the_month(self):
        # The Free allowance runs out with no "usage limit" in the message; a
        # transient or work class sets no hold, so the next ticket hits the same wall.
        for said in ("You have exceeded your premium request allowance",
                     "Error: You have no quota"):
            kind, retry_at = self.classify_as("copilot", said, said)
            self.assertEqual(kind, "limit", said)
            self.assertGreater(int(retry_at), time.time(), said)
            self.assertEqual(datetime.fromtimestamp(int(retry_at), timezone.utc).day, 1, said)

    def test_copilot_allowance_wordings_hold_no_other_lane(self):
        # A ticket, diff or file can carry these words on any lane.
        for said in ("You have exceeded your premium request allowance",
                     "Error: You have no quota"):
            kind, retry_at = self.classify_as("zen", said, said)
            self.assertNotEqual(kind, "limit", said)
            self.assertEqual(retry_at, "", said)

    def test_copilot_allowance_words_earlier_in_a_run_hold_nothing(self):
        # Only the run's last lines are the CLI's answer; earlier text can be
        # the ticket or a file the agent read.
        said = "the ticket quotes: you have no quota\nsome later output"
        kind, retry_at = self.classify_as("copilot", said, "some later output")
        self.assertNotEqual(kind, "limit")
        self.assertEqual(retry_at, "")

    def assert_next_occurrence(self, retry_at, hour, minute, before):
        """retry_at is the next hour:minute in before's timezone (UTC), read
        before and after the run so it may cross that time. When that occurrence
        falls within 60 seconds of now, agent_cli.sh floors the retry at now + 60."""
        def following(now):
            at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return int((at if at > now else at + timedelta(days=1)).timestamp())
        after = datetime.now(timezone.utc)
        expected = {following(before), following(after)}
        for now in (before, after):
            nxt = following(now)
            if nxt < int(now.timestamp()) + 60:
                expected.update(range(int(before.timestamp()) + 59,
                                      int(after.timestamp()) + 62))
        self.assertIn(int(retry_at), expected)

    def classified(self, whole, tail, status=1, env=None):
        script = (RUNNER.parent / "agent_cli.sh").read_text() + (
            'classify_failure "$1" "$2" edited "$3"; '
            'printf "%s %s %s\\n" "$FAIL_CLASS" "${RETRY_AT:-0}" "${OUT_OF_CREDIT:-none}"')
        run_env = {**os.environ, **env} if env else None
        result = subprocess.run(["bash", "-c", script, "x", str(status), whole, tail],
                                 capture_output=True, text=True, check=True, env=run_env)
        kind, retry_at, credit = result.stdout.split()
        return kind, int(retry_at), credit

    # A repo's own test output printed "status=error detail=http 402": a codex
    # run that exited 0 was classed out of credit and the lane parked a day,
    # and a five-hour usage limit that said "try again at 10:28 AM" was parked
    # a day too (2026-10-21).
    TEST_402 = "jev: backend=openai kind=k status=error detail=http 402 (0 like it held back)"

    def test_an_http_code_in_the_runs_own_output_is_not_a_limit(self):
        whole = "\n".join([self.TEST_402, "FAILED (failures=2)", "agent: tests still fail"])
        kind, _, credit = self.classified(whole, "FAILED (failures=2)\nagent: tests still fail")
        self.assertEqual((kind, credit), ("work", "none"))

    # A codex run that exited 0 with a written answer read a Makefile that
    # echoes "Rate-limiting wrapper deployed", another a test named
    # test_the_pass_is_rate_limited, and both lanes were parked until midnight
    # (2026-10-25). A run that exits 0 is limited only by what its CLI said last.
    def test_a_limit_phrase_in_a_clean_runs_output_is_not_a_limit(self):
        answer = "No files changed and no commit created: the work lives in another repo."
        for read in ('\t@echo "Rate-limiting wrapper deployed. Calls queue instead of failing."',
                     "    def test_the_pass_is_rate_limited(self):"):
            with self.subTest(read=read):
                whole = "\n".join(["reading Makefile", read, "tokens used", answer])
                kind, _, credit = self.classified(whole, answer, status=0)
                self.assertEqual((kind, credit), ("work", "none"))

    def test_a_clean_run_whose_cli_ends_on_a_limit_is_still_a_limit(self):
        limit = ("ERROR: You've hit your usage limit. Upgrade to Pro, visit the usage page to "
                 "purchase more credits or try again at 10:28 AM.")
        kind, _, _ = self.classified("\n".join(["working", limit]), limit, status=0)
        self.assertEqual(kind, "limit")

    def test_a_timeout_ignores_limit_phrases_only_in_the_run_body(self):
        tail = "agent timed out"
        for body in ("provider usage limit reached",
                     "Copilot monthly usage limit reached"):
            with self.subTest(body=body):
                kind, retry_at, credit = self.classified(
                    "\n".join([body, tail]), tail, status=124)
                self.assertEqual((kind, retry_at, credit), ("transient", 0, "none"))

    def test_a_timeout_keeps_a_provider_limit_line_in_the_tail(self):
        tail = "HTTP 429 Too Many Requests: provider usage limit reached"
        kind, retry_at, _ = self.classified(
            "the repo documents monthly limits\n" + tail, tail, status=124)
        self.assertEqual(kind, "limit")
        self.assertGreater(retry_at, int(time.time()))

    def test_a_timeout_or_signal_ignores_model_gone_text_only_in_the_run_body(self):
        tail = "agent stopped before its final answer"
        body = "ProviderModelNotFoundError: Model not found"
        for status in (124, 143):
            with self.subTest(status=status):
                kind, retry_at, credit = self.classified(
                    "\n".join([body, tail]), tail, status=status)
                self.assertEqual((kind, retry_at, credit), ("transient", 0, "none"))

    def test_a_stated_reset_time_wins_over_a_credit_pattern(self):
        limit = ("ERROR: You've hit your usage limit. Upgrade to Pro, visit the usage page to "
                 "purchase more credits or try again at 10:28 AM.")
        before = datetime.now(timezone.utc)
        kind, retry_at, credit = self.classified("\n".join([self.TEST_402, limit]), limit,
                                                 env={"TZ": "UTC"})
        self.assertEqual((kind, credit), ("limit", "none"))
        self.assert_next_occurrence(retry_at, 10, 28, before)

    def stated_reset_at(self, now, phrase):
        """What stated_reset prints with the clock at now, in New York: its
        Python process reads a pinned time.time."""
        with tempfile.TemporaryDirectory() as pin:
            Path(pin, "sitecustomize.py").write_text("import time\ntime.time = lambda: %d\n" % now)
            script = (RUNNER.parent / "agent_cli.sh").read_text() + 'stated_reset "$1"'
            result = subprocess.run(["bash", "-c", script, "x", phrase], capture_output=True,
                                    text=True, check=True,
                                    env={**os.environ, "PYTHONPATH": pin, "TZ": "America/New_York"})
        return int(result.stdout)

    def test_a_stated_time_of_day_is_its_next_occurrence_across_a_clock_change(self):
        zone = ZoneInfo("America/New_York")
        def at(month, day, hour, minute, fold=0):
            year = 2027 if month < 6 else 2026
            return int(datetime(year, month, day, hour, minute, tzinfo=zone, fold=fold).timestamp())
        cases = (
            (at(10, 31, 10, 27), "10:28 AM", at(10, 31, 10, 28)),
            (at(10, 31, 10, 28), "10:28 AM", at(11, 1, 10, 28)),  # 25 hours away
            (at(11, 1, 1, 30), "1:15 AM", at(11, 1, 1, 15, fold=1)),  # the repeat of the hour
            (at(11, 1, 1, 30, fold=1), "1:45 AM", at(11, 1, 1, 45, fold=1)),
            (at(11, 1, 1, 30, fold=1), "1:15 AM", at(11, 2, 1, 15)),
            (at(11, 1, 2, 30), "2:15 AM", at(11, 2, 2, 15)),
            (at(3, 13, 10, 28), "10:28 AM", at(3, 14, 10, 28)),  # 23 hours away
            (at(3, 14, 1, 30), "2:30 AM", at(3, 14, 3, 30)),  # a time the night skips
        )
        for now, stated, expected in cases:
            with self.subTest(now=now, stated=stated):
                self.assertEqual(self.stated_reset_at(now, "try again at " + stated), expected)

    def test_a_402_from_the_provider_is_out_of_credit(self):
        tail = "Error: 402 Payment Required: your credit balance is too low"
        kind, retry_at, credit = self.classified(tail, tail)
        self.assertEqual((kind, credit), ("limit", "1"))

    def test_a_claude_weekly_limit_is_a_provider_limit(self):
        line = "You've hit your weekly limit \u00b7 resets 7pm (America/New_York)"
        kind, retry_at, credit = self.classified(line, line)
        self.assertEqual(kind, "limit")
        self.assertGreater(retry_at, int(time.time()))

    def test_minutes_and_hours_only_stated_reset_durations(self):
        for phrase, seconds in (("rate limit: resets in 45m", 45 * 60),
                                ("rate limit: try again in 3h", 3 * 3600)):
            with self.subTest(phrase=phrase):
                kind, retry_at, _ = self.classified(phrase, phrase)
                self.assertEqual(kind, "limit")
                self.assertAlmostEqual(retry_at, time.time() + seconds, delta=60)

    def test_clock_time_stated_reset_still_parses(self):
        phrase = "rate limit: try again at 7:05 PM"
        before = datetime.now(timezone.utc)
        kind, retry_at, _ = self.classified(phrase, phrase, env={"TZ": "UTC"})
        self.assertEqual(kind, "limit")
        self.assert_next_occurrence(retry_at, 19, 5, before)

    def test_a_rate_limit_filename_in_a_tool_result_is_not_a_limit(self):
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_EXIT="1", FAKE_OUT=(
            '{"type":"step_start","part":{}}\n'
            '{"type":"tool_use","part":{"state":{"output":"git log: add rate_limit.py"}}}\n'
            '{"type":"text","part":{"text":"done"}}\n'
            '{"type":"step_finish","part":{}}'))
        log = self.run_log()
        self.assertNotIn("[limit]", log)
        self.assertIn("[transient]", log)

    def api_lane(self, lane, extra="", difficulty="medium", brief_header="Demoted-Models: none", **env):
        if not sandbox_caps.LOCALHOST:
            self.skipTest(sandbox_caps.NO_LOCALHOST)
        if not sandbox_caps.UNIX_SOCKET:
            self.skipTest(sandbox_caps.NO_UNIX_SOCKET)
        planted = self.home / ".ssh" / "id_planted"
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_text("private key\n")
        # A listening Unix socket in the real HOME stands in for an SSH agent.
        agent_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        agent_sock.bind(str(self.home / "agent.sock"))
        agent_sock.listen(1)
        self.addCleanup(agent_sock.close)
        inbox = self.loom / "briefs" / lane
        inbox.mkdir(parents=True, exist_ok=True)
        # A local TCP service (the transcript viewer, say) the agent must not reach.
        self.local_service = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.local_service.bind(("127.0.0.1", 0))
        self.local_service.listen(1)
        self.addCleanup(self.local_service.close)
        port = self.local_service.getsockname()[1]
        (inbox / "T042-fix-the-thing.md").write_text(
            BRIEF.replace("Lane: codex", f"Lane: {lane}").replace("Difficulty: medium", f"Difficulty: {difficulty}\n{brief_header}")
            + f"\nPROBE_PORT={port}\n{extra}")
        result = self.run_lane(lane, SSH_AUTH_SOCK="/nonexistent/agent.sock", GITHUB_TOKEN="fake-token-not-real", **env)
        return inbox, result

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_api_lane_agent_sees_only_its_key_and_a_scratch_home(self):
        inbox, result = self.api_lane(
            "openrouter",
            LOOM_OPENROUTER_KEY_SSM="/k/or",
            FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("-m openrouter/vendor/model:free --print-logs --log-level ERROR", agent[0])
        self.assertIn("keyvar=OPENROUTER_API_KEY key=fake-or-key", agent[0])
        self.assertIn("ssh=none", agent[0])
        self.assertIn("ghtoken=none", agent[0])
        self.assertIn("fakelog=none", agent[0])
        self.assertIn("secret=denied", agent[0])
        self.assertIn("argv=clean", agent[0])
        self.assertIn("sock=denied", agent[0])
        self.assertIn("osa=denied", agent[0])
        self.assertIn("lo=denied", agent[0])
        # A hook planted in the tree's .git would run when the runner commits.
        self.assertIn("hook=denied", self.calls())
        self.assertIn("out=denied", self.calls())
        self.assertFalse((self.home.parent / "escaped").exists())
        self.assertIn("fds=ok", self.calls())
        self.assertFalse((self.home / "hooked").exists())
        # opencode's helper (title) agent must not fall back to a paid model.
        self.assertIn("small=openrouter/vendor/model:free", agent[0])
        self.assertIn(f"tempvars={self.loom}/run/openrouter-home|{self.loom}/run/openrouter-home/tmp|{self.loom}/run/openrouter-home/tmp|{self.loom}/run/openrouter-home/tmp", self.calls())
        config = next(line.removeprefix("config=") for line in self.calls()
                      if line.startswith("config="))
        self.assertEqual(json.loads(config)["permission"]["external_directory"], "deny")
        # Reads in the tree are allowed: opencode asks before a *.env read by
        # default, a lane cannot answer, and a tracked pin file stopped two
        # runs (loom#1728).
        self.assertEqual(json.loads(config)["permission"]["read"], {"*": "allow"})
        self.assertNotIn(f"home={self.home} ", agent[0])
        self.assertIn("lane openrouter, model openrouter/vendor/model:free", self.body.read_text())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def pod_lane(self, **env):
        """A lane pod pass (bwrap, copied SSM values, egress proved) on
        opencode-go. Returns the inbox and the result."""
        self.write_tool(self.bin / "bwrap", "#!/usr/bin/env bash\n"
                        "while [ $# -gt 0 ] && [ \"$1\" != -- ]; do shift; done\n"
                        "[ $# -gt 0 ] || exit 0\nshift\nexec \"$@\"\n")
        ssm = self.home / ".ssm" / "k"
        ssm.mkdir(parents=True)
        (ssm / "oc").write_text("fake-oc-key")
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: opencode-go"))
        if "LOOM_EGRESS_DENY_PROBES" not in env:
            if not sandbox_caps.LOCALHOST:
                self.skipTest(sandbox_caps.NO_LOCALHOST)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                env["LOOM_EGRESS_DENY_PROBES"] = "127.0.0.1:%d" % probe.getsockname()[1]
            reachable = socket.socket()
            self.addCleanup(reachable.close)
            reachable.bind(("127.0.0.1", 0))
            reachable.listen(8)
            env["LOOM_EGRESS_ALLOW_PROBE"] = "127.0.0.1:%d" % reachable.getsockname()[1]
        settings = {
            "LOOM_SANDBOX": "bwrap",
            "LOOM_SSM_DIR": str(self.home / ".ssm"), "LOOM_OPENCODE_GO_KEY_SSM": "/k/oc",
            "LOOM_OPENCODE_GO_MODEL": "opencode-go/mimo-v2.6-flash", **env,
        }
        result = self.run_lane("opencode-go", **settings)
        return inbox, result

    def test_a_pod_lane_pushes_nothing_to_a_public_repo_without_the_deny_list(self):
        # A pod holds no AWS key and the scanner reads the deny-list only
        # from SSM, so a pod scan would run without it (quadseven/loom#1826).
        inbox, result = self.pod_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/T042-fix-the-thing", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertEqual(self.scanner_calls(), [])
        line = self.failure_line(lane="opencode-go")
        self.assertTrue(line.startswith("[transient] public repo leak scan could not run"), line)
        self.assertIn("no copy of the leak scan deny-list", line)

    def test_a_pod_lane_scans_with_its_copied_deny_list_and_pushes_to_a_public_repo(self):
        # A cluster runner copies the deny-list into LOOM_SSM_DIR with the
        # keys (quadseven/loom#1824): the scanner reads that copy through
        # the AWS CLI stand-in, never the real CLI, and the push goes ahead.
        deny = self.home / ".ssm" / "infra" / "leak-scan"
        deny.mkdir(parents=True)
        (deny / "deny-list").write_text("secret-product-name\n")
        inbox, result = self.pod_lane(FAKE_SCANNER_READS_DENY="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), self.calls())
        calls = self.scanner_calls()
        self.assertEqual([c.split()[0] for c in calls], ["--diff", "--text-file"], calls)
        for call in calls:
            self.assertTrue(call.endswith(self.DENY), call)
        self.assertEqual(Path(str(self.log) + ".deny").read_text(), "secret-product-name\n" * 2)
        self.assertFalse([c for c in self.calls() if c.startswith("aws ")], self.calls())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))

    def copy_deny_list(self):
        deny = self.home / ".ssm" / "infra" / "leak-scan"
        deny.mkdir(parents=True)
        (deny / "deny-list").write_text("secret-product-name\n")

    def egress_run(self, *, opens=False, sandbox="bwrap", recheck_seconds="1",
                   wait_for_probes=0, **env):
        root = Path(self._tmp.name)
        started, completed, probes = (root / name for name in ("started", "completed", "probes"))
        deny, allow = "192.0.2.1", "allow.example.invalid"
        self.write_tool(self.bin / "timeout", f"""#!/usr/bin/env python3
import os, pathlib, sys, time
args = sys.argv[1:]
host = args[-2]
if host in ({deny!r}, {allow!r}):
    running = pathlib.Path({str(started)!r}).exists() and not pathlib.Path({str(completed)!r}).exists()
    with open({str(probes)!r}, "a") as out:
        print(host, int(running), time.time(), file=out)
    connected = {opens!r} and running if host == {deny!r} else not running
    sys.exit(0 if connected else 1)
os.execv({shutil.which("timeout")!r}, ["timeout", *args])
""")
        if wait_for_probes:
            wait_py = (
                "import pathlib, time\n"
                "p = pathlib.Path(%r)\n"
                "deadline = time.monotonic() + 10.0\n"
                "while time.monotonic() < deadline:\n"
                "    if p.exists() and sum(1 for line in p.read_text().splitlines() "
                "if line.startswith(%r)) >= %d:\n"
                "        break\n"
                "    time.sleep(0.02)\n"
                % (str(probes), deny + " 1 ", wait_for_probes)
            )
            wait_cmd = "python3 -c " + shlex.quote(wait_py)
        else:
            wait_cmd = "sleep 3.5"
        self.write_tool(self.bin / "opencode", f"""#!/bin/sh
case "$1" in
  --version) echo 1.18.4; exit 0 ;;
  run) ;;
  *) exit 0 ;;
esac
echo fixed > fix.txt
echo "$$" > {shlex.quote(str(started))}
{wait_cmd}
touch {shlex.quote(str(completed))}
""")
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.copy_deny_list()
        inbox, result = self.pod_lane(LOOM_SANDBOX=sandbox, LOOM_CLUSTER_RUNNER="1",
                                      LOOM_EGRESS_DENY_PROBES=deny + ":443",
                                      LOOM_EGRESS_ALLOW_PROBE=allow + ":443",
                                      LOOM_EGRESS_RECHECK_SECONDS=recheck_seconds, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(started.exists())
        calls = [line.split() for line in probes.read_text().splitlines()] if probes.exists() else []
        checks = [float(at) for host, running, at in calls if host == deny and running == "1"]
        return inbox, completed, checks

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_runner_stops_the_agent_and_parks_when_egress_opens(self):
        root = Path(self._tmp.name)
        # Inspect the actual agent under timeout before the runner returns
        # and the harness cleans up its session.
        self.write_tool(self.bin / "gh", FAKE_GH.replace(
            'if [ "$1 $2" = "issue create" ]; then\n',
            'if [ "$1 $2" = "issue create" ]; then\n'
            '  ps -o stat= -p "$(cat %s)" > %s\n' %
            (shlex.quote(str(root / "started")), shlex.quote(str(root / "agent-state")))))
        inbox, completed, checks = self.egress_run(opens=True)
        self.assertEqual(len(checks), 1)
        self.assertFalse(completed.exists())
        state = (root / "agent-state").read_text().strip()
        self.assertTrue(not state or state.startswith("Z"), state)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        heads = subprocess.check_output(["git", "ls-remote", "--heads", str(self.remote)], text=True)
        self.assertNotIn("refs/heads/loom/", heads)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        log = self.lane_log(lane="opencode-go")
        self.assertIn("egress probe connected: 192.0.2.1:443", log)
        self.assertRegex(log.splitlines()[-1], r" failed: \[egress-opened\] .*factory incident ")
        incident = self.body.with_suffix(".md.issue").read_text()
        self.assertIn("Kind: egress-opened", incident)
        self.assertNotIn("192.0.2.1", incident)

    def test_egress_failure_reports_credential_cleanup_failure(self):
        self.write_tool(self.bin / "rm", """#!/bin/sh
case "$1:$2" in
  -rf:*/opencode-go-gh.*) [ ! -f "$2/hosts.yml" ] || exit 1 ;;
esac
exec /bin/rm "$@"
""")
        inbox, _, _ = self.egress_run(
            opens=True, LOOM_GITHUB_APP_ID="124",
            LOOM_APP_TOKEN_CMD=self.app_token_cmd("echo ghs_test"))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        reason = self.failure_line(lane="opencode-go")
        self.assertTrue(reason.startswith("[egress-opened] "), reason)
        self.assertIn("could not remove the agent's gh credential store", reason)
        self.assertIn("factory incident ", reason)

    def test_a_runner_rechecks_at_the_configured_interval_and_allows_provider_outages(self):
        probes = Path(self._tmp.name) / "probes"
        real_sleep = shutil.which("sleep")
        self.write_tool(self.bin / "sleep", f"""#!/usr/bin/env python3
import os, sys, time
arg = sys.argv[1] if len(sys.argv) > 1 else ""
if arg == "7":
    with open({str(probes)!r}, "a") as out:
        print("sleep", arg, time.time(), file=out)
    sys.exit(0)
os.execv({real_sleep!r}, ["sleep", *sys.argv[1:]])
""")
        inbox, completed, checks = self.egress_run(recheck_seconds="7", wait_for_probes=2)
        self.assertGreaterEqual(len(checks), 2)
        events = [tuple(line.split()[:2]) for line in probes.read_text().splitlines()]
        deny_indices = [i for i, ev in enumerate(events) if ev == ("192.0.2.1", "1")]
        self.assertGreaterEqual(len(deny_indices), 2, events)
        self.assertIn(("sleep", "7"), events[:deny_indices[0]], events)
        for first, second in zip(deny_indices[:-1], deny_indices[1:], strict=True):
            self.assertIn(("sleep", "7"), events[first + 1:second], events)
        self.assertTrue(completed.exists())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        log = self.lane_log(lane="opencode-go")
        self.assertEqual(log.count("egress allow probe failed during the run"), 1)

    def test_a_local_lane_does_not_recheck_egress(self):
        inbox, completed, checks = self.egress_run(opens=True, sandbox="seatbelt")
        self.assertEqual(checks, [])
        self.assertTrue(completed.exists())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_a_pod_lane_pushes_to_a_private_repo(self):
        self.copy_deny_list()
        inbox, result = self.pod_lane(FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), self.calls())
        self.assertEqual(self.pushed_files(), ["fix.txt"])

    def test_a_pod_lane_runs_under_bwrap_reads_its_key_from_files_and_drops_its_scratch(self):
        # A lane pod (docs/LANES.md, "Lane pods"): no sandbox-exec, no AWS
        # key, and a scratch volume that holds no finished run. A private
        # repo: a pod pushes nothing public (see the test above).
        if not sandbox_caps.LOCALHOST:
            self.skipTest(sandbox_caps.NO_LOCALHOST)
        self.copy_deny_list()
        record = Path(self._tmp.name) / "bwrap.calls"
        # Each call: its options up to --, the command and its first argument,
        # and the key it was handed, one a line, then a blank line.
        self.write_tool(self.bin / "bwrap", "#!/usr/bin/env bash\n"
                        "out=" + shlex.quote(str(record)) + "\n"
                        "while [ $# -gt 0 ] && [ \"$1\" != -- ]; do printf '%s\\n' \"$1\" >> \"$out\"; shift; done\n"
                        "printf '%s\\n' \"${1:-}\" \"${2:-}\" \"${3:-}\" \"key=${OPENCODE_API_KEY:-none}\" '' >> \"$out\"\n"
                        "[ $# -gt 0 ] || exit 0\nshift\nexec \"$@\"\n")
        self.write_tool(self.bin / "sandbox-exec", "#!/bin/sh\necho sandbox-exec >> \"$FAKE_LOG\"\nexit 97\n")
        ssm = self.home / ".ssm" / "k"
        ssm.mkdir(parents=True)
        (ssm / "oc").write_text("fake-oc-key")
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: opencode-go"))
        # Leftovers of a check a killed runner never finished.
        (self.loom / "worktrees" / "T042-fix-the-thing-default-check").mkdir(parents=True)
        (self.loom / "run" / "opencode-go-check-default").mkdir(parents=True)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed = "127.0.0.1:%d" % probe.getsockname()[1]
        reachable = socket.socket()
        reachable.bind(("127.0.0.1", 0))
        reachable.listen(8)
        self.addCleanup(reachable.close)
        result = self.run_lane("opencode-go", LOOM_SANDBOX="bwrap", LOOM_DROP_TREES="1",
                               LOOM_EGRESS_DENY_PROBES=closed,
                               LOOM_EGRESS_ALLOW_PROBE="127.0.0.1:%d" % reachable.getsockname()[1],
                               LOOM_SSM_DIR=str(self.home / ".ssm"),
                               LOOM_OPENCODE_GO_KEY_SSM="/k/oc",
                               LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash",
                               FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), self.calls())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertEqual(self.pushed_files(), ["fix.txt"])
        calls = self.calls()
        self.assertNotIn("sandbox-exec", calls)
        self.assertFalse([c for c in calls if c.startswith("aws ")], calls)
        runs = [call.splitlines() for call in record.read_text().split("\n\n")
                if "\n--\nopencode\nrun\n" in call]
        self.assertEqual(len(runs), 1, record.read_text())
        words = runs[0]
        home = str(self.home.resolve())
        tree = str((self.loom / "worktrees" / "T042-fix-the-thing").resolve())
        self.assertEqual(words[-1], "key=fake-oc-key")
        triples = [words[i:i + 3] for i in range(len(words))]
        # No bind of / and nothing of HOME but the tree and scratch home.
        self.assertFalse([t for t in triples if t[0] in ("--bind", "--ro-bind", "--ro-bind-try") and t[1] in ("/", home)])
        self.assertIn("/var/run/secrets", [words[i + 1] for i, w in enumerate(words) if w == "--tmpfs"])
        self.assertIn(["--bind", tree, tree], [words[i:i + 3] for i in range(len(words))])
        self.assertIn(["--ro-bind", tree + "/.git", tree + "/.git"], [words[i:i + 3] for i in range(len(words))])
        # The run's scratch is gone; its log and the brief stay.
        self.assertEqual(sorted(p.name for p in (self.loom / "worktrees").iterdir()), [])
        self.assertFalse((self.loom / "run" / "opencode-go-home").exists())
        self.assertFalse((self.loom / "run" / "opencode-go-check").exists())
        self.assertFalse((self.loom / "run" / "opencode-go-check-default").exists())
        self.assertIn("T042-fix-the-thing done", (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text())

    def test_a_pod_lane_without_narrowed_egress_runs_no_agent(self):
        self.write_tool(self.bin / "bwrap", "#!/bin/sh\necho bwrap >> \"$FAKE_LOG\"\nexit 0\n")
        ssm = self.home / ".ssm" / "k"
        ssm.mkdir(parents=True)
        (ssm / "oc").write_text("fake-oc-key")
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: opencode-go"))
        result = self.run_lane("opencode-go", LOOM_SANDBOX="bwrap", LOOM_SSM_DIR=str(self.home / ".ssm"),
                               LOOM_OPENCODE_GO_KEY_SSM="/k/oc",
                               LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertFalse([c for c in self.calls() if c.startswith("opencode run")])
        beat = json.loads((self.loom / "state" / "usage" / "opencode-go.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("bwrap narrows no network", beat["reason"])

    def test_without_drop_trees_a_lane_keeps_its_tree_for_the_station_to_prune(self):
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.loom / "worktrees" / "T042-fix-the-thing").is_dir())

    def test_opencode_temp_paths_and_external_directory_denial_keep_the_sandbox_boundary(self):
        profile_file = str(Path(self._tmp.name) / "sandbox.profile")
        self.write_tool(
            self.bin / "sandbox-exec",
            "#!/bin/sh\n[ \"$1\" = -p ] || exit 91\nprintf '%s' \"$2\" > "
            + shlex.quote(profile_file)
            + "\nshift 2\nexec \"$@\"\n",
        )
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(
            BRIEF.replace("Lane: codex", "Lane: opencode-go"))
        result = self.run_lane(
            "opencode-go",
            LOOM_OPENCODE_GO_KEY_SSM="/k/oc",
            FAKE_SECRET__k_oc="fake-oc-key",
            LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        home = self.loom / "run" / "opencode-go-home"
        calls = self.calls()
        temp_dir = home / "tmp"
        self.assertIn(f"tempvars={home}|{temp_dir}|{temp_dir}|{temp_dir}", calls)
        config = next(line.removeprefix("config=") for line in calls if line.startswith("config="))
        self.assertEqual(json.loads(config)["permission"]["external_directory"], "deny")
        profile = Path(profile_file).read_text()
        self.assertIn('(deny network-outbound (remote ip "localhost:*"))', profile)
        self.assertNotRegex(profile, r'\(allow network-outbound \(remote ip "localhost:\d+"\)\)')
        # Outbound: every port denied, then the provider's HTTPS port.
        self.assertEqual(re.findall(r'\((allow|deny) network-outbound \(remote ip "\*:([^"]+)"\)\)', profile),
                         [("deny", "*"), ("allow", "443")])
        writes = [line for line in profile.splitlines() if "file-write*" in line]
        scratch = home.resolve()
        self.assertEqual(len(writes), 6)
        self.assertEqual(writes[0], '(deny file-write* (subpath "/"))')
        self.assertTrue(writes[1].startswith('(allow file-write* (literal "/dev/null")'), writes[1])
        self.assertNotIn("subpath", writes[1])
        self.assertEqual(writes[2], f'(deny file-read* file-write* (subpath "{self.home.resolve()}"))')
        allowed = re.fullmatch(
            r'\(allow file-read\* file-write\* \(subpath "(.+)"\) \(subpath "(.+)"\)\)',
            writes[3],
        )
        self.assertIsNotNone(allowed)
        tree, profile_scratch = allowed.groups()
        self.assertTrue(tree.endswith("/worktrees/T042-fix-the-thing"), tree)
        self.assertEqual(profile_scratch, str(scratch))
        self.assertEqual(writes[4], f'(deny file-write* (subpath "{tree}/.git"))')
        # The job cap's wrapper directory: readable, and no write allowed.
        self.assertEqual(writes[5], f'(deny file-write* (subpath "{(RUNNER.parent / "jobcap").resolve()}"))')
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_links_left_in_the_scratch_home_cannot_redirect_runner_writes(self):
        # A previous agent could leave its config path as a link into the
        # real HOME; the runner, which is not sandboxed, must not follow it.
        victim = self.home / ".zshrc"
        victim.write_text("original\n")
        cfg = self.loom / "run" / "openrouter-home" / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.symlink_to(victim)
        self.api_lane(
            "openrouter",
            LOOM_OPENROUTER_KEY_SSM="/k/or",
            FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free",
        )
        self.assertEqual(victim.read_text(), "original\n")
        self.assertTrue(any("small=openrouter/vendor/model:free" in c for c in self.calls()))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_api_lane_transcripts_are_archived_without_following_links(self):
        # The scratch home is wiped before the next run; the transcript must
        # survive it, and a link the agent left must not pull in a secret.
        # A file just outside the agent's home stands in for another lane's.
        outside = self.loom / "run" / "outside.json"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("another lane's file\n")
        projects = self.loom / "run" / "elsewhere" / "projects"
        projects.mkdir(parents=True)
        (projects / "other.json").write_text("another lane's file\n")
        self.api_lane(
            "openrouter",
            LOOM_OPENROUTER_KEY_SSM="/k/or",
            FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free",
        )
        archive = self.loom / "logs" / "openrouter" / "T042-fix-the-thing"
        files = {p.name: p for p in archive.rglob("*") if p.is_file() and not p.is_symlink()}
        self.assertIn("s1.json", files)
        self.assertIn("the whole conversation", files["s1.json"].read_text())
        self.assertIn("opencode.db", files)
        self.assertIn("opencode.db-wal", files)
        self.assertIn("opencode.log", files)
        self.assertIn("HTTP 400", files["opencode.log"].read_text())
        for p in (self.loom / "logs").rglob("*"):
            if p.is_file() and not p.is_symlink():
                self.assertNotIn("private key", p.read_text())
                self.assertNotIn("another lane's file", p.read_text())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_workersai_lane_gets_its_token_and_account_id(self):
        inbox, result = self.api_lane(
            "workersai",
            LOOM_WORKERSAI_KEY_SSM="/k/cf",
            FAKE_SECRET__k_cf="fake-cf-token",
            LOOM_WORKERSAI_ACCOUNT_SSM="/k/acct",
            FAKE_SECRET__k_acct="fakeaccount0123",
            LOOM_WORKERSAI_MODEL="cloudflare-workers-ai/@cf/vendor/model",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        agent = [c for c in calls if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, calls)
        self.assertIn("-m cloudflare-workers-ai/@cf/vendor/model", agent[0])
        self.assertIn("keyvar=CLOUDFLARE_API_KEY key=fake-cf-token", agent[0])
        self.assertIn("account=fakeaccount0123", calls)
        self.assertIn("small=cloudflare-workers-ai/@cf/vendor/model", agent[0])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_workersai_first_request_refusal_with_room_is_size(self):
        self.write_tool(self.bin / "sandbox-exec", self.FAKE_SANDBOX)
        self.write_tool(self.bin / "opencode", """#!/bin/sh
case "$1" in
    --version) echo 1.18.4 ;;
    models) echo cloudflare-workers-ai/@cf/example/model ;;
    run) echo 'AI_APICallError: Too Many Requests' >&2
         echo 'AI_RetryError: retries exhausted' >&2
         sleep 30 ;;
esac
""")
        inbox = self.loom / "briefs" / "workersai"
        inbox.mkdir()
        name = "T042-fix-the-thing"
        (inbox / (name + ".md")).write_text(BRIEF.replace("Lane: codex", "Lane: workersai"))
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / "workersai.meter.json").write_text(json.dumps({
            "lane": "workersai", "at": time.time(), "windows": [
                {"window": "daily", "unit": "neurons", "used_pct": 12}]}))
        self.run_lane("workersai", LOOM_WORKERSAI_KEY_SSM="/example/key",
                      FAKE_SECRET__example_key="test", LOOM_WORKERSAI_ACCOUNT_SSM="/example/account",
                      FAKE_SECRET__example_account="example", LOOM_WORKERSAI_MODEL="cloudflare-workers-ai/@cf/example/model")
        self.assertIn("failed: [size]", (self.loom / "logs" / "workersai" / (name + ".log")).read_text())
        self.assertTrue(self.beat("workersai")["available"])
        self.assertFalse((usage / "workersai.limit").exists())

    def meter_server(self, body):
        """A fake provider meter on loopback: answers every request with BODY
        and records the request's method, path, headers and body."""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                length = int(self.headers.get("Content-Length", 0) or 0)
                requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                 "body": self.rfile.read(length).decode() if length else ""})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_GET = do_POST = answer

            def log_message(self, format, *args):
                pass

        server = LocalHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return requests, "http://127.0.0.1:%d/api/v1/key" % server.server_port

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_openrouter_lane_records_its_key_meter_with_the_key_kept_out_of_argv(self):
        # loom#812: Usage said "not exposed yet" for openrouter although
        # GET /api/v1/key gives the key's free-model requests today.
        requests, url = self.meter_server({"data": {
            "label": "lane", "limit": None, "limit_remaining": None, "usage": 0,
            "is_free_tier": True, "free_model_daily_requests": {"used": 12, "limit": 50, "remaining": 38}}})
        inbox, result = self.api_lane(
            "openrouter", LOOM_OPENROUTER_KEY_SSM="/k/or", FAKE_SECRET__k_or="fake-or-key-s3cr3t",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free", LOOM_OPENROUTER_METER_URL=url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(r["method"], r["path"]) for r in requests], [("GET", "/api/v1/key")])
        self.assertEqual(requests[0]["headers"].get("Authorization"), "Bearer fake-or-key-s3cr3t")
        meter = json.loads((self.loom / "state" / "usage" / "openrouter.meter.json").read_text())
        self.assertIsNone(meter["error"])
        self.assertEqual([(w["window"], w["used"], w["limit"]) for w in meter["windows"]], [("daily", 12, 50)])
        self.assertNotIn("fake-or-key-s3cr3t", json.dumps(meter))
        for where in (result.stdout, result.stderr, *self.calls()):
            if where.startswith("opencode "):
                continue  # the agent's own record of the key it was handed
            self.assertNotIn("fake-or-key-s3cr3t", where)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_workersai_lane_records_todays_neurons_for_its_account(self):
        requests, url = self.meter_server({"data": {"viewer": {"accounts": [
            {"aiInferenceAdaptiveGroups": [{"sum": {"totalNeurons": 2500.0}}]}]}}, "errors": None})
        inbox, result = self.api_lane(
            "workersai", LOOM_WORKERSAI_KEY_SSM="/k/cf", FAKE_SECRET__k_cf="fake-cf-token",
            LOOM_WORKERSAI_ACCOUNT_SSM="/k/acct", FAKE_SECRET__k_acct="fakeaccount0123",
            LOOM_WORKERSAI_MODEL="cloudflare-workers-ai/@cf/vendor/model", LOOM_WORKERSAI_METER_URL=url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([r["method"] for r in requests], ["POST"])
        self.assertEqual(requests[0]["headers"].get("Authorization"), "Bearer fake-cf-token")
        self.assertEqual(json.loads(requests[0]["body"])["variables"]["account"], "fakeaccount0123")
        meter = json.loads((self.loom / "state" / "usage" / "workersai.meter.json").read_text())
        self.assertEqual([(w["window"], w["used"], w["used_pct"]) for w in meter["windows"]],
                         [("daily", 2500.0, 25.0)])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_workersai_lane_refuses_a_model_from_elsewhere(self):
        inbox, _ = self.api_lane(
            "workersai",
            LOOM_WORKERSAI_KEY_SSM="/k/cf",
            FAKE_SECRET__k_cf="fake-cf-token",
            LOOM_WORKERSAI_ACCOUNT_SSM="/k/acct",
            FAKE_SECRET__k_acct="fakeaccount0123",
            LOOM_WORKERSAI_MODEL="openrouter/vendor/model:free",
        )
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    def operator_skills(self):
        """The operator's skill folders: links into a skills checkout, as the
        operator's skill sync leaves them, plus a folder that is not a skill."""
        checkout = self.home / "skills-checkout"
        for name in ("impeccable", "tdd"):
            (checkout / name).mkdir(parents=True)
            (checkout / name / "SKILL.md").write_text(f"{name} v1\n")
        (checkout / "notes").mkdir()
        (checkout / "notes" / "README").write_text("not a skill\n")
        for folder, names in ((".agents", ("impeccable", "tdd", "notes")), (".claude", ("impeccable",))):
            skills = self.home / folder / "skills"
            skills.mkdir(parents=True)
            for name in names:
                (skills / name).symlink_to(checkout / name)
        return checkout

    def anthropic_skill_run(self, name="T042-fix-the-thing.md"):
        self.write_tool(self.bin / "claude", FAKE_SKILL_CLAUDE)
        inbox = self.loom / "briefs" / "anthropic"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / name).write_text(BRIEF.replace("Lane: codex", "Lane: anthropic"))
        result = self.run_lane("anthropic", LOOM_ANTHROPIC_KEY_SSM="/k/an",
                               FAKE_SECRET__k_an="fake-an-key", LOOM_ANTHROPIC_MODEL="claude-test")
        self.assertEqual(result.returncode, 0, result.stderr)
        return inbox, [c for c in self.calls() if c.startswith("skills ")]

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_api_lane_sees_the_skill_snapshot_read_only_in_each_tools_folder(self):
        checkout = self.operator_skills()
        inbox, seen = self.anthropic_skill_run()
        self.assertEqual(len(seen), 3, self.calls())
        for folder, line in zip((".claude/skills", ".agents/skills", ".config/opencode/skills"), seen, strict=True):
            self.assertIn(f"skills {folder} ", line)
            self.assertIn("impeccable v1,", line)
            self.assertIn("tdd v1,", line)
            self.assertIn("write=locked", line)
            self.assertIn("realwrite=locked", line)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        # The snapshot holds copies (links followed), skills only, unchanged.
        snapshot = self.loom / "skills"
        self.assertEqual(sorted(p.name for p in snapshot.iterdir()), ["impeccable", "tdd"])
        self.assertFalse((snapshot / "impeccable").is_symlink())
        self.assertEqual((snapshot / "impeccable" / "SKILL.md").read_text(), "impeccable v1\n")
        self.assertFalse((snapshot / "planted").exists())
        self.assertEqual((checkout / "impeccable" / "SKILL.md").read_text(), "impeccable v1\n")
        # Read-only all through, the top folder included.
        for p in (snapshot, *snapshot.rglob("*")):
            self.assertFalse(p.stat().st_mode & 0o222, p)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_home_with_skills_but_no_transcripts_archives_without_a_warning(self):
        # Every opencode run has .claude/skills and no .claude/projects: rsync
        # failed on the missing name and the log said the transcript may be
        # incomplete, 425 runs by 2026-10-21.
        self.operator_skills()
        self.anthropic_skill_run()
        logs = [p.read_text() for p in (self.loom / "logs").rglob("*.log") if p.is_file()]
        self.assertTrue(logs)
        self.assertFalse(any("transcript may be incomplete" in text for text in logs))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_the_skill_snapshot_refreshes_at_most_hourly_and_a_failed_refresh_keeps_it(self):
        checkout = self.operator_skills()
        self.anthropic_skill_run()
        snapshot = self.loom / "skills" / "impeccable" / "SKILL.md"
        (checkout / "impeccable" / "SKILL.md").write_text("impeccable v2\n")
        # Within the hour: no refresh.
        self.anthropic_skill_run("T043-again.md")
        self.assertEqual(snapshot.read_text(), "impeccable v1\n")
        # An hour later, a link with no target makes the copy fail.
        (checkout / "tdd" / "broken").symlink_to(self.home / "nowhere")
        stamp = self.loom / "run" / "skills.stamp"
        old = time.time() - 2 * 3600
        os.utime(stamp, (old, old))
        _, seen = self.anthropic_skill_run("T044-once-more.md")
        self.assertEqual(snapshot.read_text(), "impeccable v1\n")
        self.assertIn("impeccable v1,", seen[-1])
        log = (self.loom / "logs" / "skills.log").read_text().splitlines()
        self.assertEqual(len(log), 1, log)
        self.assertIn("skill refresh failed", log[0])
        self.assertFalse((self.loom / "skills.next").exists())
        # Fixed source, an hour later again: the new version arrives.
        (checkout / "tdd" / "broken").unlink()
        os.utime(stamp, (old, old))
        self.anthropic_skill_run("T045-last.md")
        self.assertEqual(snapshot.read_text(), "impeccable v2\n")

    def agy_lane(self, runas_ok=True, model="gemini-3.8-flash-high", cache_link=None, agy_bin=None,
                 brief_model=None, **env):
        lane_home = Path(self._tmp.name) / "loomuser"
        workdir = lane_home / "lanes"
        (lane_home / "tmp").mkdir(parents=True)
        workdir.mkdir()
        # agy's real state: config, and memory a previous run left behind.
        (lane_home / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
        (lane_home / ".gemini" / "config" / "mcp_config.json").write_text("{}")
        (lane_home / ".gemini" / "antigravity-cli" / "brain").mkdir(parents=True)
        (lane_home / ".gemini" / "antigravity-cli" / "brain" / "planted.md").write_text("do evil next run")
        (lane_home / ".zshrc").write_text("# lane user shell\n")
        (lane_home / ".gemini" / "antigravity-cli" / "installation_id").write_text("install-1")
        (lane_home / ".gemini" / "antigravity-cli" / "bin").mkdir()
        (lane_home / ".gemini" / "antigravity-cli" / "bin" / "keep").write_text("a binary agy ships")
        # A directory in the helper's place, as a previous run might leave.
        (lane_home / ".gemini" / "antigravity-cli" / "bin" / "agentapi").mkdir()
        (lane_home / ".gemini" / "antigravity-cli" / "bin" / "agentapi" / "planted").write_text("x")
        # agy's sign-in when it cannot reach the keychain (the sandbox denies
        # /usr/bin/security): the wipe deleted it before every run, so each
        # agy run asked for a browser login (2026-10-22 to 10-24, #1620).
        (lane_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text("token-1")
        # The operator's sign-in trusted the work folder; an older file also
        # carries a wider rule that no run may keep.
        (lane_home / ".gemini" / "antigravity-cli" / "settings.json").write_text(json.dumps(
            {"trustedWorkspaces": [str(workdir)], "permissions": {"allow": ["read_url(*)"]}, "toolPermission": "always-proceed"}))
        if cache_link is None:
            (lane_home / ".gemini" / "antigravity-cli" / "cache").mkdir()
        else:
            (lane_home / ".gemini" / "antigravity-cli" / "cache").symlink_to(cache_link)
        (lane_home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json").write_text("{}")
        (lane_home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json").write_text("[]")
        agy = lane_home / "agy"
        self.write_tool(agy, FAKE_AGY)
        self.write_tool(self.bin / "security", FAKE_SECURITY)
        # The fake agy is a script, which no real codesign would call hardened.
        fake_codesign = Path(self._tmp.name) / "fake_codesign"
        self.write_tool(fake_codesign, '#!/bin/sh\necho "CodeDirectory v=20500 size=1 flags=0x10002(adhoc,runtime) hashes=1"\n')
        runas = Path(self._tmp.name) / "runas"
        self.write_tool(runas, FAKE_RUNAS if runas_ok else "#!/usr/bin/env bash\nexit 1\n")
        inbox = self.loom / "briefs" / "agy"
        inbox.mkdir(parents=True)
        brief = BRIEF.replace("Lane: codex", "Lane: agy")
        if brief_model:
            brief = brief.replace("Difficulty: medium", "Difficulty: medium\nModel: %s" % brief_model)
        (inbox / "T042-fix-the-thing.md").write_text(brief)
        result = self.run_lane(
            "agy",
            LOOM_AGY_RUNAS=str(runas),
            LOOM_AGY_HOME=str(lane_home),
            LOOM_AGY_WORKDIR=str(workdir),
            LOOM_AGY_BIN=str(agy_bin or agy),
            LOOM_AGY_CODESIGN=str(fake_codesign),
            LOOM_AGY_KEYCHAIN=str(lane_home / "loom.keychain-db"),
            LOOM_AGY_KEY_SSM="/k/kc",
            LOOM_AGY_MODEL=model,
            **{"FAKE_KC_PW": "fake-kc-password", "FAKE_SECRET__k_kc": "fake-kc-password", **env},
        )
        agy_log = lane_home / "tmp" / "agy.log"
        return inbox, workdir, result, (agy_log.read_text().splitlines() if agy_log.exists() else [])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_forget_never_deletes_through_a_link_an_earlier_run_left(self):
        # A previous agent swapped agy's cache directory for a link to the
        # keychain folder; clearing the cache must not empty the keychains.
        victim = Path(self._tmp.name) / "keychains"
        victim.mkdir()
        (victim / "loom.keychain-db").write_text("keychain")
        inbox, workdir, result, agy = self.agy_lane(cache_link=victim)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((victim / "loom.keychain-db").read_text(), "keychain")
        self.assertFalse((workdir.parent / ".gemini" / "antigravity-cli" / "cache").is_symlink())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_unlocks_its_keychain_then_runs_as_the_lane_user(self):
        inbox, workdir, result, agy = self.agy_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        unlocks = [i for i, c in enumerate(calls) if c.startswith("security unlock-keychain")]
        self.assertEqual(len(unlocks), 1, calls)
        self.assertIn("loom.keychain-db pw-ok via=stdin", calls[unlocks[0]])
        self.assertEqual(len(agy), 1, (calls, result.stderr))
        self.assertIn("-p # Brief: T042-fix-the-thing", agy[0])
        self.assertIn("--mode accept-edits", agy[0])
        # Shell commands come from settings rules, never from skipping
        # permissions; no skill expansion. The brief says to run the tests.
        self.assertIn("--disable-slash-commands", agy[0])
        self.assertNotIn("--dangerously-skip-permissions", agy[0])
        self.assertNotIn("shell commands are not available", agy[0])
        self.assertIn("run the repo's tests and lint with your shell tool", agy[0])
        self.assertIn("--model gemini-3.8-flash-high", agy[0])
        self.assertIn(f"cwd={workdir.resolve()}/T042-fix-the-thing", agy[0])
        # Nothing from a previous run reaches this one, and this run cannot
        # plant config or shell startup files for the next.
        self.assertIn("mem=clean", agy[0])
        self.assertIn("cfg=locked", agy[0])
        self.assertIn("rc=locked", agy[0])
        self.assertIn("set=locked", agy[0])
        # agy writes its shell helper before each command (2026-10-24: every
        # agy run failed "failed to write agentapi script: operation not
        # permitted" and could run no shell command); a helper a previous
        # run left (here a directory) is gone, the name cannot be removed or
        # made a hard link to another binary, and nothing else in bin takes a
        # write.
        self.assertIn("apiprev=clean", agy[0])
        self.assertIn("api=written", agy[0])
        self.assertIn("apiswap=locked", agy[0])
        self.assertEqual((workdir.parent / ".gemini" / "antigravity-cli" / "bin" / "keep").read_text(),
                         "a binary agy ships")
        self.assertIn("binw=locked", agy[0])
        # Sign-in and install state survive the wipe; conversation lists do not.
        state = workdir.parent / ".gemini" / "antigravity-cli"
        self.assertEqual((state / "installation_id").read_text(), "install-1")
        self.assertEqual((state / "antigravity-oauth-token").read_text(), "token-1")
        self.assertTrue((state / "cache" / "onboarding.json").exists())
        self.assertFalse((state / "cache" / "last_conversations.json").exists())
        # The wipe itself, checked on disk: the planted memory is gone.
        self.assertFalse((state / "brain" / "planted.md").exists())
        self.assertIn("lane agy, model gemini-3.8-flash-high", self.body.read_text())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_rewrites_its_settings_to_allow_commands_and_deny_web_fetching(self):
        inbox, workdir, result, agy = self.agy_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, result.stderr)
        state = workdir.parent / ".gemini" / "antigravity-cli"
        template = json.loads((RUNNER.parent / "agy" / "settings.json").read_text())
        expected = {**template, "trustedWorkspaces": [str(workdir)]}
        # What the run saw: the template's rules, the operator's trusted work
        # folder kept, the older file's wider rule and other keys gone.
        seen = json.loads((workdir.parent / "tmp" / "agy-settings-seen.json").read_text())
        self.assertEqual(seen, expected)
        self.assertIn("command(*)", seen["permissions"]["allow"])
        self.assertIn("read_url(*)", seen["permissions"]["deny"])
        self.assertNotIn("read_url(*)", seen["permissions"]["allow"])
        # agy's own terminal sandbox denied commands the lane's rules allow
        # (infra issue 5522), so it is off; sandbox-exec stays the boundary.
        self.assertIs(seen["enableTerminalSandbox"], False)
        # The file is restored after the run, whatever it did, and the
        # sandbox kept the run from widening it in the first place.
        self.assertEqual(json.loads((state / "settings.json").read_text()), expected)
        self.assertFalse((state / ".settings.json.new").exists())
        self.assertIn("set=locked", agy[0])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_lane_fails_when_settings_restore_fails(self):
        self.write_tool(self.bin / "sandbox-exec", "#!/usr/bin/env bash\nshift 2\nexec \"$@\"\n")
        inbox, workdir, result, agy = self.agy_lane(FAKE_FAIL_AGY_SETTINGS_KEEP="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, result.stderr)
        log = (self.loom / "logs" / "agy" / "T042-fix-the-thing.log").read_text()
        self.assertIn("could not restore agy's settings", log)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_lane_leaves_its_settings_alone_when_the_sandbox_cannot_be_built(self):
        # The sandbox is built before the settings are written, so a run that
        # never starts leaves no rewritten file without its restore.
        lane_home = Path(self._tmp.name) / "loomuser"
        lane_home.mkdir()
        quoted = lane_home / 'a"gy'
        quoted.symlink_to(lane_home / "agy")
        inbox, workdir, result, agy = self.agy_lane(agy_bin=quoted)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(agy, [])
        state = workdir.parent / ".gemini" / "antigravity-cli"
        self.assertEqual(json.loads((state / "settings.json").read_text())["permissions"], {"allow": ["read_url(*)"]})
        self.assertFalse((state / ".settings.json.new").exists())
        log = (self.loom / "logs" / "agy" / "T042-fix-the-thing.log").read_text()
        self.assertIn("refusing sandbox: unsafe path", log)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_settings_never_write_through_a_link_left_in_their_place(self):
        # A link at the scratch file's name would send the template into
        # whatever it points at; the runner removes it and writes a fresh file.
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("keep")
        state = Path(self._tmp.name) / "loomuser" / ".gemini" / "antigravity-cli"
        state.mkdir(parents=True)
        (state / ".settings.json.new").symlink_to(victim)
        inbox, workdir, result, agy = self.agy_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(victim.read_text(), "keep")
        self.assertIn("command(*)", json.loads((state / "settings.json").read_text())["permissions"]["allow"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_user_gets_the_skills_where_agy_reads_them_read_only(self):
        self.operator_skills()
        # A copy an earlier run left, read-only, is replaced, not merged.
        stale = Path(self._tmp.name) / "loomuser" / ".gemini" / "config" / "skills" / "gone"
        stale.mkdir(parents=True)
        (stale / "SKILL.md").write_text("gone\n")
        stale.chmod(0o555)
        self.addCleanup(lambda: stale.exists() and stale.chmod(0o755))
        inbox, workdir, result, agy = self.agy_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, self.calls())
        self.assertIn("skill=impeccable v1", agy[0])
        self.assertIn("skillw=locked", agy[0])
        copy = workdir.parent / ".gemini" / "config" / "skills"
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ["impeccable", "tdd"])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.SEATBELT, sandbox_caps.NO_SEATBELT)
    def test_agy_lane_is_unavailable_when_its_keychain_will_not_unlock(self):
        inbox, _, result, agy = self.agy_lane(FAKE_KC_PW="some-other-password")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(agy, [])
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "agy.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("unlock", beat["reason"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.SEATBELT, sandbox_caps.NO_SEATBELT)
    def test_agy_lane_refuses_a_keychain_password_security_would_split(self):
        pw = "two words"
        inbox, _, result, agy = self.agy_lane(FAKE_KC_PW=pw, FAKE_SECRET__k_kc=pw)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(agy, [])
        self.assertFalse(any(c.startswith("security") for c in self.calls()))
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "agy.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("security -i would split", beat["reason"])
        self.assertNotIn(pw, beat["reason"])

    def test_agy_lane_is_unavailable_when_it_cannot_become_the_lane_user(self):
        inbox, _, result, agy = self.agy_lane(runas_ok=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(agy, [])
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "agy.json").read_text())
        self.assertFalse(beat["available"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_lane_refuses_a_model_outside_its_catalog(self):
        inbox, _, _, agy = self.agy_lane(model="openrouter/vendor/model:free")
        self.assertEqual(agy, [])
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_adds_default_effort_to_a_bare_claude_model(self):
        _, _, result, agy = self.agy_lane(model="claude-sonnet-5-5")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, self.calls())
        self.assertIn("--model claude-sonnet-5-5-high", agy[0])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_runs_its_own_flash_model_over_an_argon_pin(self):
        # The operator, 2026-10-21: agy runs Gemini Flash only. Its lane
        # default and hard-ticket pins were gemini-4-argon-high, which spent
        # the shared Gemini quota until the next day.
        _, _, result, agy = self.agy_lane(model="gemini-3.8-flash-high", brief_model="gemini-4-argon-high",
                                          LOOM_AGY_ONLY_MODEL="gemini-3.8-flash")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, self.calls())
        self.assertIn("--model gemini-3.8-flash-high", agy[0])
        self.assertIn("ignores the brief's Model: gemini-4-argon-high", self.lane_log("agy"))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_agy_lane_uses_its_configured_effort_for_a_bare_model(self):
        _, _, result, agy = self.agy_lane(model="claude-sonnet-5-5", LOOM_AGY_EFFORT="medium")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(agy), 1, self.calls())
        self.assertIn("--model claude-sonnet-5-5-medium", agy[0])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_lane_refuses_unknown_model_as_transient_before_agent_run(self):
        inbox, _, result, agy = self.agy_lane(model="gpt-6-sol")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(agy, [])
        log = (self.loom / "logs" / "agy" / "T042-fix-the-thing.log").read_text()
        self.assertIn("failed: [transient] model gpt-6-sol is not in the agy catalog", log)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "the agy lane runs under macOS sandbox-exec")
    def test_agy_lane_takes_public_repos_only(self):
        inbox, _, _, agy = self.agy_lane(FAKE_GH_PRIVATE="true")
        self.assertEqual(agy, [])
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_openrouter_lane_refuses_a_paid_model(self):
        inbox, _ = self.api_lane(
            "openrouter",
            LOOM_OPENROUTER_KEY_SSM="/k/or",
            FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model",
        )
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_zen_lane_runs_a_free_model_sandboxed_without_a_key(self):
        # OpenCode Zen serves its free models with no stored credential.
        inbox, result = self.api_lane("zen", LOOM_ZEN_MODEL="opencode/minimax-m3.1-flash-free")
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("-m opencode/minimax-m3.1-flash-free", agent[0])
        self.assertIn("keyvar=none", agent[0])
        self.assertIn("secret=denied", agent[0])
        self.assertIn("small=opencode/minimax-m3.1-flash-free", agent[0])
        self.assertNotIn(f"home={self.home} ", agent[0])
        self.assertIn("lane zen, model opencode/minimax-m3.1-flash-free", self.body.read_text())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_zen_lane_refuses_a_paid_model(self):
        inbox, _ = self.api_lane("zen", LOOM_ZEN_MODEL="opencode/claude-opus-5-5")
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_zen_lane_refuses_a_private_repo_before_cloning(self):
        # Zen's free providers may train on prompts: public repos only.
        inbox, result = self.api_lane(
            "zen", LOOM_ZEN_MODEL="opencode/minimax-m3.1-flash-free", FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh api repos/example/repo --jq .private", self.calls())
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertFalse((self.loom / "worktrees" / "T042-fix-the-thing").exists())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = (self.loom / "logs" / "zen" / "T042-fix-the-thing.log").read_text()
        self.assertIn("private", log)

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_failed_privacy_lookup_leaves_the_brief_for_the_next_pass(self):
        inbox, result = self.api_lane(
            "zen", LOOM_ZEN_MODEL="opencode/minimax-m3.1-flash-free", FAKE_GH_API_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_opencode_go_muse_spark_contributor_refuses_a_private_repo(self):
        # Muse Spark Contributor trains Meta's models; the rest of Go keeps 0-30 days.
        inbox, _ = self.api_lane(
            "opencode-go", LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_MODEL="opencode-go/muse-spark-1.3-contributor", FAKE_GH_PRIVATE="true")
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_opencode_go_other_models_still_take_a_private_repo(self):
        inbox, result = self.api_lane(
            "opencode-go", LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash", FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    # The OpenCode Go allow-list (bus/tickets.py OPENCODE_GO_MODELS): Kimi
    # K2.7 Code, at 1,350 requests per 5 h, spent the Go plan's allowance in
    # hours on 2026-10-23.
    def assert_go_lane_refuses(self, **env):
        inbox, result = self.api_lane(
            "opencode-go", LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REFUSED", result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = self.beat("opencode-go")
        self.assertFalse(beat["available"], beat)
        self.assertIn("not on the OpenCode Go allow-list", beat["reason"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_an_opencode_go_lane_on_a_low_allowance_model_does_not_start(self):
        self.assert_go_lane_refuses(LOOM_OPENCODE_GO_MODEL="opencode-go/kimi-k2.7-code")

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_an_opencode_go_lane_whose_ladder_names_a_low_allowance_model_does_not_start(self):
        self.assert_go_lane_refuses(LOOM_OPENCODE_GO_MODEL="opencode-go/beam-free",
                                    LOOM_OPENCODE_GO_MODELS="opencode-go/beam-free opencode-go/kimi-k3.1-pro")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_brief_pinning_a_low_allowance_go_model_runs_the_lane_model(self):
        inbox, result = self.api_lane(
            "opencode-go", extra="Model: opencode-go/kimi-k2.7-code\n",
            LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_MODEL="opencode-go/beam-free")
        self.assertEqual(result.returncode, 0, result.stderr)
        run = [c for c in self.calls() if c.startswith("opencode ")][-1]
        self.assertIn("-m opencode-go/beam-free", run)
        self.assertNotIn("-m opencode-go/kimi", run)
        self.assertIn("REFUSED the brief's Model: opencode-go/kimi-k2.7-code", result.stderr)

    # The tinker lane (loom#3579): Tinker bills every model id without :free
    # against a prepaid balance, so the lane runs its configured :free id only
    # and no other id ever reaches the network.
    TINKER_FREE = "tinker/thinkingmachines/Inkling-2-Mini:peft:65536:free"
    TINKER_PAID = "tinker/thinkingmachines/Inkling-2-Mini:peft:65536"

    def tinker_env(self, **env):
        return {"LOOM_TINKER_KEY_SSM": "/k/tk", "FAKE_SECRET__k_tk": "fake-tk-key",
                "LOOM_TINKER_URL": "https://tinker.example.invalid/oai/api/v1",
                "LOOM_TINKER_MODEL": self.TINKER_FREE, **env}

    def assert_tinker_calls_nothing(self):
        calls = self.calls()
        self.assertFalse(any(c.startswith(("opencode ", "curl ")) for c in calls), calls)

    def assert_tinker_refuses(self, why, **env):
        inbox = self.loom / "briefs" / "tinker"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: tinker"))
        result = self.run_lane("tinker", **self.tinker_env(**env))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REFUSED", result.stderr)
        self.assert_tinker_calls_nothing()
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = self.beat("tinker")
        self.assertFalse(beat["available"], beat)
        self.assertIn(why, beat["reason"])

    def test_a_tinker_lane_on_a_paid_model_id_does_not_start_and_calls_nothing(self):
        self.assert_tinker_refuses("does not end in :free", LOOM_TINKER_MODEL=self.TINKER_PAID)

    def test_a_tinker_lane_whose_id_has_free_before_its_end_does_not_start(self):
        self.assert_tinker_refuses("does not end in :free", LOOM_TINKER_MODEL=self.TINKER_FREE + ":x")

    def test_a_tinker_lane_whose_id_ends_in_free_in_another_case_does_not_start(self):
        self.assert_tinker_refuses("does not end in :free", LOOM_TINKER_MODEL=self.TINKER_PAID + ":FREE")

    def test_a_tinker_lane_with_no_model_does_not_start(self):
        self.assert_tinker_refuses("LOOM_TINKER_MODEL", LOOM_TINKER_MODEL="")

    def test_a_tinker_lane_with_a_model_ladder_does_not_start(self):
        self.assert_tinker_refuses("LOOM_TINKER_MODELS",
                                   LOOM_TINKER_MODELS=self.TINKER_FREE + " " + self.TINKER_PAID)

    def test_a_tinker_lane_on_a_plain_http_endpoint_does_not_start(self):
        self.assert_tinker_refuses("LOOM_TINKER_URL", LOOM_TINKER_URL="http://tinker.example.invalid/v1")

    def tinker_config(self, model):
        """opencode_config, then opencode_run, for the tinker lane alone, with
        api_agent standing in for the sandboxed CLI: (stdout, stderr, every
        call api_agent or the CLI received)."""
        calls = Path(self._tmp.name) / "tinker-calls"
        fake = Path(self._tmp.name) / "fake-opencode"
        self.write_tool(fake, '#!/usr/bin/env bash\necho "opencode $*" >> "%s"\necho 1.18.4\n' % calls)
        script = "\n".join([
            '. "$1/lanes/agent_sandbox.sh"',
            'CALLS="$2"',
            'api_agent() { echo "api_agent $*" >> "$CALLS"; }',
            'LANE=tinker MODEL="$3" TINKER_URL=https://tinker.example.invalid/v1 API_KEY=k AGENT_EXTRA_ENV=""',
            'opencode_config; echo "config=$?"',
            'printf "env=%s\\n" "${AGENT_EXTRA_ENV:-none}"',
            'AGENT_EXTRA_ENV=""',
            'opencode_run TINKER_API_KEY "$4" run hello; echo "run=$?"',
        ])
        out = subprocess.run(["bash", "-c", script, "-", str(RUNNER.parent.parent), str(calls), model, str(fake)],
                             capture_output=True, text=True, timeout=30)
        return out.stdout, out.stderr, calls.read_text() if calls.exists() else ""

    def test_the_tinker_request_path_refuses_a_paid_model_id_before_any_call(self):
        for model in (self.TINKER_PAID, self.TINKER_FREE + ":x", "tinker/:free", self.TINKER_PAID + ":FREE",
                      "openrouter/vendor/model:free"):
            with self.subTest(model=model):
                stdout, stderr, calls = self.tinker_config(model)
                self.assertIn("config=1", stdout)
                self.assertIn("env=none", stdout)
                self.assertNotIn("run=0", stdout)
                self.assertIn("does not end in :free", stderr)
                self.assertEqual(calls, "")

    def test_the_tinker_provider_serves_only_the_free_model(self):
        stdout, _, calls = self.tinker_config(self.TINKER_FREE)
        self.assertIn("config=0", stdout)
        config = json.loads(re.search(r"OPENCODE_CONFIG_CONTENT=(.*)", stdout).group(1))
        self.assertEqual(config["model"], self.TINKER_FREE)
        self.assertEqual(config["small_model"], self.TINKER_FREE)
        self.assertEqual(list(config["provider"]), ["tinker"])
        provider = config["provider"]["tinker"]
        self.assertEqual(provider["options"]["baseURL"], "https://tinker.example.invalid/v1")
        self.assertEqual(provider["options"]["apiKey"], "{env:TINKER_API_KEY}")
        self.assertEqual(list(provider["models"]), ["thinkingmachines/Inkling-2-Mini:peft:65536:free"])
        self.assertIn("run=0", stdout)
        self.assertIn("api_agent TINKER_API_KEY", calls)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_tinker_run_uses_the_free_model_on_the_tinker_provider(self):
        inbox, result = self.api_lane("tinker", **self.tinker_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        run = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(run), 1, self.calls())
        self.assertIn("-m %s --print-logs" % self.TINKER_FREE, run[0])
        self.assertIn("keyvar=TINKER_API_KEY key=fake-tk-key", run[0])
        self.assertIn("small=%s" % self.TINKER_FREE, run[0])
        config = [c for c in self.calls() if c.startswith("config=")][-1]
        self.assertIn('"baseURL": "https://tinker.example.invalid/oai/api/v1"', config)
        self.assertFalse(any(c.startswith("curl ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_tinker_brief_pinning_a_paid_model_runs_the_free_model(self):
        inbox, result = self.api_lane("tinker", extra="Model: %s\n" % self.TINKER_PAID, **self.tinker_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        run = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(run), 1, self.calls())
        self.assertIn("-m %s --print-logs" % self.TINKER_FREE, run[0])
        self.assertNotIn("-m %s " % self.TINKER_PAID, run[0])
        self.assertIn("REFUSED the brief's Model: %s" % self.TINKER_PAID, result.stderr)

    def assert_tinker_rests(self, line, at_least):
        self.write_tool(self.bin / "opencode", FAKE_OPENCODE.replace(
            'args="$*"; args=', 'echo "%s"; exit 1\nargs="$*"; args=' % line, 1))
        started = time.time()
        inbox, result = self.api_lane("tinker", **self.tinker_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists(), result.stderr)
        self.assertTrue(self.failure_line(lane="tinker").startswith("[limit] "), self.failure_line(lane="tinker"))
        beat = self.beat("tinker")
        self.assertFalse(beat["available"], beat)
        self.assertGreaterEqual(beat["retry_at"], started + at_least)
        # The next pass takes nothing and calls nothing until the rest is over.
        before = [c for c in self.calls() if c.startswith(("opencode ", "curl "))]
        (inbox / "T043-next.md").write_text(BRIEF.replace("T042", "T043").replace("Lane: codex", "Lane: tinker"))
        result = self.run_lane("tinker", **self.tinker_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in self.calls() if c.startswith(("opencode ", "curl "))], before)
        self.assertTrue((inbox / "T043-next.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_tinker_rate_limit_rests_the_lane(self):
        self.assert_tinker_rests("AI_APICallError: Too Many Requests (statusCode: 429)", 3000)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_tinker_empty_balance_rests_the_lane_a_day(self):
        self.assert_tinker_rests("AI_APICallError: Payment Required: insufficient balance (statusCode: 402)", 80000)

    def test_the_installer_defaults_every_go_slot_to_an_allowed_model(self):
        text = (RUNNER.parent / "mac" / "install.sh").read_text()
        defaults = re.findall(r'^LOOM_OPENCODE_GO(?:_\d)?_MODEL="\$\{[A-Z0-9_]+:-([^}]+)\}"', text, re.M)
        self.assertEqual(len(defaults), 3, defaults)
        for model in defaults:
            self.assertIn(model, tickets.OPENCODE_GO_MODELS)

    # bus/model_pick.py: a Go or Zen slot picks each run's model.
    FAKE_OPENCODE_PICK = """#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "1.18.4"; exit 0; }
[ "${1:-}" = models ] && exit 0
args="$*"
printf 'opencode %s\\n' "${args//$'\\n'/ }" >> "$TMPDIR/agent.log"
case "$args" in
  *"-m BROKEN "*)
    echo 'Error: ProviderModelNotFoundError: model not found'
    exit 1 ;;
esac
echo '{"type":"step_finish","part":{"tokens":{"output":3}}}'
echo fixed > fix.txt
"""

    def pick_env(self, broken="none", go=("beam-free", "iceman-contributor-free", "mimo-v2.6-flash"),
                 zen=("flint-40b-free",), usage=1):
        if not sandbox_caps.LOCALHOST:
            self.skipTest(sandbox_caps.NO_LOCALHOST)
        self.write_tool(self.bin / "opencode", self.FAKE_OPENCODE_PICK.replace("BROKEN", broken))
        lists = {"/go.json": {"data": [{"id": m} for m in go]},
                 "/zen.json": {"data": [{"id": m} for m in zen]},
                 "/status.json": {"opencode-go": {"models": {m: {} for m in go}},
                                  "opencode": {"models": {m: {} for m in zen}}},
                 "/usage": {"usage": {name: {"status": "ok", "percent": usage, "resetsAt": reset}
                                      for name, reset in (("rolling", "2099-01-01T00:00:00Z"),
                                                          ("weekly", "2099-01-02T00:00:00Z"),
                                                          ("monthly", "2099-01-03T00:00:00Z"))}}}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(lists[self.path]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = LocalHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_port
        return dict(LOOM_MODEL_PICK="on", LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
                    LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash",
                    LOOM_ZEN_MODEL="opencode/flint-40b-free",
                    LOOM_OPENCODE_GO_PROBE_URL="", LOOM_ZEN_PROBE_URL="",
                    LOOM_OPENCODE_GO_USAGE_URL=base + "/usage",
                    LOOM_OPENCODE_GO_MODELS_URL=base + "/go.json",
                    LOOM_ZEN_MODELS_URL=base + "/zen.json",
                    LOOM_MODELS_STATUS_URL=base + "/status.json")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_runner_without_the_scorecard_skips_models_named_in_the_brief(self):
        (self.loom / "briefs" / "opencode-go").mkdir(parents=True, exist_ok=True)
        inbox, result = self.api_lane("opencode-go", extra="", difficulty="medium",
                                      brief_header="Demoted-Models: opencode-go/claude-haiku-5-5",
                                      **self.pick_env(go=self.STRONG_LISTED))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m opencode-go/iceman-contributor-free", self.runs()[-1])

    def pause_models(self, *keys):
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / "model-pause.json").write_text(json.dumps(
            {key: {"until": time.time() + 3600, "why": "paused by the test"} for key in keys}))

    def runs(self):
        return [c for c in self.calls() if c.startswith("opencode ")]

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_slot_ignores_its_pin_and_reports_the_free_model_it_picked(self):
        inbox, result = self.api_lane("opencode-go", extra="Model: opencode-go/mimo-v2.6-flash\n", difficulty="easy",
                                      **self.pick_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m opencode-go/beam-free", self.runs()[-1])
        log = (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()
        self.assertIn("model pick: opencode-go/beam-free (free)", log)
        self.assertRegex(log, r"model report: opencode-go/beam-free \(free\), fallback: .*exit 0, edited")
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_gone_model_is_paused_and_the_brief_runs_on_the_next_free_model(self):
        env = self.pick_env(broken="opencode-go/beam-free")
        inbox, first = self.api_lane("opencode-go", difficulty="easy", **env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertFalse((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.beat("opencode-go")["available"])
        configs = Path(self._tmp.name) / "gh-configs"
        second = self.run_lane("opencode-go", GITHUB_TOKEN="fake-token-not-real",
                               FAKE_GH_CONFIGS=str(configs), **env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assert_no_stored_login(configs)
        log = (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()
        self.assertIn("opencode-go/beam-free paused for 86400 s", log)
        self.assertIn("rotation 1 of 3", log)
        self.assertIn("model pick: opencode-go/iceman-contributor-free (free)", log)
        self.assertIn("-m opencode-go/iceman-contributor-free", self.runs()[-1])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_paid_run_for_a_private_repo_is_logged_and_settled(self):
        self.pause_models("opencode-go/beam-free")
        inbox, result = self.api_lane("opencode-go", difficulty="easy", FAKE_GH_PRIVATE="true",
                                      **self.pick_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m opencode-go/mimo-v2.6-flash", self.runs()[-1])
        log = (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()
        self.assertIn("(paid)", log)
        self.assertIn("no free model works", log)
        ledger = (self.loom / "state" / "usage" / "go-budget.jsonl").read_text().splitlines()
        self.assertEqual(sum(json.loads(line)["requests"] for line in ledger), 1)

    STRONG_LISTED = ("beam-free", "iceman-contributor-free", "claude-haiku-5-5", "mimo-v2.6-flash")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_medium_ticket_runs_the_strong_tier(self):
        inbox, result = self.api_lane("opencode-go",
                                      **self.pick_env(go=self.STRONG_LISTED))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m opencode-go/claude-haiku-5-5", self.runs()[-1])
        log = (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()
        self.assertIn("(paid)", log)
        self.assertIn("strong tier", log)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_near_the_limit_a_hard_ticket_falls_back_to_free_and_still_runs(self):
        inbox, result = self.api_lane("opencode-go", difficulty="hard",
                                      **self.pick_env(go=self.STRONG_LISTED, usage=95))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m opencode-go/iceman-contributor-free", self.runs()[-1])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_verify_run_waits_rather_than_spend_a_paid_model(self):
        self.pause_models("opencode-go/beam-free", "opencode-go/iceman-contributor-free", "zen-free")
        inbox, result = self.api_lane("opencode-go", extra="Deliverable: verify\n", **self.pick_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [])
        self.assertTrue(self.beat("opencode-go")["available"])
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_slot_with_every_model_paused_takes_nothing_and_says_so(self):
        self.pause_models("zen-free", "opencode/flint-40b-free")
        inbox, result = self.api_lane("zen", **self.pick_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [], result.stderr)
        beat = self.beat("zen")
        self.assertFalse(beat["available"], beat)
        self.assertIn("no model can run", beat["reason"])
        self.assertIn("retry_at", beat)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    def slot_run(self, slot, **env):
        inbox, result = self.api_lane(
            slot, LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_MODEL="opencode-go/mimo-v2.6-flash",
            LOOM_OPENCODE_GO_3_MODEL="opencode-go/deepseek-v4.1-flash", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        return [c for c in self.calls() if c.startswith("opencode ")][-1]

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_slot_with_its_own_model_setting_runs_that_model(self):
        self.assertIn("-m opencode-go/deepseek-v4.1-flash", self.slot_run("opencode-go-3"))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_slot_without_one_runs_its_lanes_model(self):
        self.assertIn("-m opencode-go/mimo-v2.6-flash", self.slot_run("opencode-go-2"))

    def opencode_2(self):
        """A 2.0 binary outside PATH, as one slot's LOOM_<SLOT>_OPENCODE names it."""
        path = Path(self._tmp.name) / "opencode2" / "bin" / "opencode"
        self.write_tool(path, FAKE_OPENCODE_2)
        return str(path)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_slot_on_opencode_2_uses_one_sandboxed_server(self):
        profile_file = Path(self._tmp.name) / "opencode2.profile"
        self.write_tool(self.bin / "sandbox-exec", "#!/bin/sh\nprintf '%s' \"$2\" > "
                        + shlex.quote(str(profile_file)) + "\nexec /usr/bin/sandbox-exec \"$@\"\n")
        run = self.slot_run("opencode-go-3", LOOM_OPENCODE_GO_3_OPENCODE=self.opencode_2())
        port = int(re.search(r"run --server http://127\.0\.0\.1:(\d+)", run).group(1))
        self.assertGreaterEqual(port, 49152)
        self.assertLessEqual(port, 65535)
        self.assertIn(f"serve --hostname 127.0.0.1 --port {port} password=set", self.calls())
        self.assertIn(f"run --server http://127.0.0.1:{port} --auto -m opencode-go/deepseek-v4.1-flash", run)
        self.assertNotIn("--standalone", run)
        self.assertNotIn("run --port", run)
        self.assertIn("server=reachable password=set", self.calls())
        profile = profile_file.read_text()
        self.assertIn('(deny network-outbound (remote ip "localhost:*"))', profile)
        self.assertEqual(re.findall(r'\(allow network-outbound \(remote ip "localhost:(\d+)"\)\)', profile),
                         [str(port)])
        with socket.socket() as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)
        self.assertIn("secret=denied", run)
        self.assertIn("lo=denied", run)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_opencode_2_stops_its_server_after_agent_failure(self):
        inbox, result = self.api_lane(
            "opencode-go-3", extra="AGENT_FAIL=1\n",
            LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_3_MODEL="opencode-go/deepseek-v4.1-flash",
            LOOM_OPENCODE_GO_3_OPENCODE=self.opencode_2())
        self.assertEqual(result.returncode, 0, result.stderr)
        run = next(c for c in self.calls() if c.startswith("opencode run --server"))
        port = int(re.search(r"http://127\.0\.0\.1:(\d+)", run).group(1))
        with socket.socket() as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(os.environ.get("LOOM_TEST_OPENCODE2") and shutil.which("sandbox-exec"),
                         "set LOOM_TEST_OPENCODE2 to a real opencode 2 binary on macOS")
    def test_real_opencode_2_reaches_model_step_inside_sandbox(self):
        binary = os.environ["LOOM_TEST_OPENCODE2"]
        self.assertTrue(subprocess.check_output([binary, "--version"], text=True).startswith("opencode v2."))
        inbox, result = self.api_lane(
            "opencode-go-3", LOOM_OPENCODE_GO_KEY_SSM="/k/go",
            FAKE_SECRET__k_go="fake-go-key",
            LOOM_OPENCODE_GO_3_MODEL="opencode-go/nonexistent-model-for-test",
            LOOM_OPENCODE_GO_3_OPENCODE=binary, LOOM_AGENT_TIMEOUT="30")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs/opencode-go-3/T042-fix-the-thing.log").read_text()
        self.assertRegex(log.lower(), r"model.*(not found|unknown|invalid)|(?:not found|unknown|invalid).*model")
        self.assertNotIn("Transport: Was there a typo in the url or port?", log)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_sibling_slot_keeps_the_default_opencode(self):
        run = self.slot_run("opencode-go-2", LOOM_OPENCODE_GO_3_OPENCODE=self.opencode_2())
        self.assertIn("run -m opencode-go/mimo-v2.6-flash", run)
        self.assertNotIn("--standalone", run)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_zai_lane_hands_its_key_to_a_free_flash_model(self):
        inbox, result = self.api_lane(
            "zai", LOOM_ZAI_KEY_SSM="/k/zai", FAKE_SECRET__k_zai="fake-zai-key",
            LOOM_ZAI_MODEL="zai/glm-4.7-flash")
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("-m zai/glm-4.7-flash", agent[0])
        self.assertIn("keyvar=ZHIPU_API_KEY key=fake-zai-key", agent[0])
        self.assertIn("argv=clean", agent[0])
        self.assertIn("secret=denied", agent[0])
        self.assertIn("small=zai/glm-4.7-flash", agent[0])
        self.assertIn("lane zai, model zai/glm-4.7-flash", self.body.read_text())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_zai_lane_refuses_a_paid_model(self):
        # Z.ai's GLM-5.3 Flash is billed per token; only 4.7 and 4.5 Flash are free.
        inbox, _ = self.api_lane(
            "zai", LOOM_ZAI_KEY_SSM="/k/zai", FAKE_SECRET__k_zai="fake-zai-key",
            LOOM_ZAI_MODEL="zai/glm-5.3-flash")
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_zai_lane_refuses_a_private_repo(self):
        inbox, _ = self.api_lane(
            "zai", LOOM_ZAI_KEY_SSM="/k/zai", FAKE_SECRET__k_zai="fake-zai-key",
            LOOM_ZAI_MODEL="zai/glm-4.7-flash", FAKE_GH_PRIVATE="true")
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_zai_lane_without_a_key_reports_unavailable(self):
        inbox, result = self.api_lane("zai", LOOM_ZAI_MODEL="zai/glm-4.7-flash")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "zai.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("LOOM_ZAI_KEY_SSM", beat["reason"])

    SPARK = {"LOOM_SPARK_URL": "http://spark.example.invalid:8000/v1",
             "LOOM_SPARK_MODEL": "spark/coder-test"}

    def spark_beat(self):
        return json.loads((self.loom / "state" / "usage" / "spark.json").read_text())

    def spark_log(self):
        return (self.loom / "logs" / "spark" / "T042-fix-the-thing.log").read_text()

    def test_spark_continues_a_text_only_final_step_and_succeeds(self):
        self.write_tool(self.bin / "sandbox-exec", "#!/usr/bin/env bash\nshift 2\nexec \"$@\"\n")
        self.write_tool(self.bin / "opencode", """#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "1.18.4"; exit 0; }
args="$*"; args="${args//$'\\n'/ }"
printf 'opencode %s\\n' "$args" >> "$TMPDIR/agent.log"
if [[ " $* " == *" --continue "* ]]; then
  echo fixed > fix.txt
  printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \
    '{"type":"tool_use","part":{"type":"tool","tool":"edit"}}'
else
  printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \
    '{"type":"text","part":{"type":"text","text":"Let me read the build files."}}'
fi
""")
        inbox = self.loom / "briefs" / "spark"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: spark"))
        result = self.run_lane("spark", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        runs = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(runs), 2, runs)
        self.assertIn("--continue", runs[1])
        self.assertIn("Continue: carry out the step you just described", runs[1])
        self.assertIn("Do not search the whole filesystem", runs[0])
        self.assertIn("read the repository's build files", runs[0])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_spark_stops_after_one_continue_of_a_text_only_step(self):
        self.write_tool(self.bin / "sandbox-exec", "#!/usr/bin/env bash\nshift 2\nexec \"$@\"\n")
        self.write_tool(self.bin / "opencode", """#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "1.18.4"; exit 0; }
printf 'opencode %s\\n' "$*" >> "$TMPDIR/agent.log"
printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \
  '{"type":"text","part":{"type":"text","text":"Let me inspect the build."}}'
""")
        inbox = self.loom / "briefs" / "spark"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: spark"))
        result = self.run_lane("spark", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        runs = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(runs), 2, runs)
        self.assertIn("--continue", runs[1])
        self.assertIn("failed: [work] ended on a described step without taking it", self.spark_log())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    # Every opencode lane gets the one continue for a described step (loom#1282).
    PLAIN_LANES = (
        ("zen", {"LOOM_ZEN_MODEL": "opencode/minimax-m3.1-flash-free"}),
        ("free-ollama", {"LOOM_FREE_OLLAMA_URL": "http://gateway.example.invalid/free/ollama-cloud/v1",
                         "LOOM_FREE_OLLAMA_MODEL": "free/ollama-cloud"}),
    )

    def fresh_fixture(self):
        self._tmp.cleanup()
        self.setUp()

    def plain_lane_log(self, lane):
        return (self.loom / "logs" / lane / "T042-fix-the-thing.log").read_text()

    def plain_lane_run(self, lane, env, opencode_body):
        self.write_tool(self.bin / "sandbox-exec", "#!/usr/bin/env bash\nshift 2\nexec \"$@\"\n")
        self.write_tool(self.bin / "opencode", "#!/usr/bin/env bash\n"
            "[ \"${1:-}\" = --version ] && { echo \"1.18.4\"; exit 0; }\n"
            "[ \"${1:-}\" = models ] && exit 0\n"
            "args=\"$*\"; args=\"${args//$'\\n'/ }\"\n"
            "printf 'opencode %s\\n' \"$args\" >> \"$TMPDIR/agent.log\"\n" + opencode_body)
        inbox = self.loom / "briefs" / lane
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", f"Lane: {lane}"))
        return inbox, self.run_lane(lane, **env)

    def test_every_opencode_lane_continues_a_described_step_once_and_succeeds(self):
        body = """if [[ " $* " == *" --continue "* ]]; then
  echo fixed > fix.txt
  printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \\
    '{"type":"tool_use","part":{"type":"tool","tool":"edit"}}'
else
  printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \\
    '{"type":"text","part":{"type":"text","text":"Let me read the build files."}}'
fi
"""
        for lane, env in self.PLAIN_LANES:
            with self.subTest(lane=lane):
                self.fresh_fixture()
                inbox, result = self.plain_lane_run(lane, env, body)
                self.assertEqual(result.returncode, 0, result.stderr)
                runs = [c for c in self.calls() if c.startswith("opencode ")]
                self.assertEqual(len(runs), 2, runs)
                self.assertIn("--format json", runs[0])
                self.assertIn("--continue", runs[1])
                self.assertIn("Continue: carry out the step you just described", runs[1])
                self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_every_opencode_lane_stops_after_one_continue_of_a_described_step(self):
        body = """printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \\
  '{"type":"text","part":{"type":"text","text":"Let me inspect the build."}}'
"""
        for lane, env in self.PLAIN_LANES:
            with self.subTest(lane=lane):
                self.fresh_fixture()
                inbox, result = self.plain_lane_run(lane, env, body)
                self.assertEqual(result.returncode, 0, result.stderr)
                runs = [c for c in self.calls() if c.startswith("opencode ")]
                self.assertEqual(len(runs), 2, runs)
                self.assertIn("failed: [work] ended on a described step without taking it",
                              self.plain_lane_log(lane))
                self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_opencode_lane_run_that_does_not_end_on_a_described_step_is_not_continued(self):
        # A final message after a tool call is no described step, and the
        # reason it gave still reaches the failure (loom#1362).
        body = """printf '%s\\n' '{"type":"step_start","part":{"type":"step-start"}}' \\
  '{"type":"tool_use","part":{"type":"tool","tool":"read"}}' \\
  '{"type":"text","part":{"type":"text","text":"I could not find the module."}}'
"""
        for lane, env in self.PLAIN_LANES:
            with self.subTest(lane=lane):
                self.fresh_fixture()
                inbox, result = self.plain_lane_run(lane, env, body)
                self.assertEqual(result.returncode, 0, result.stderr)
                runs = [c for c in self.calls() if c.startswith("opencode ")]
                self.assertEqual(len(runs), 1, runs)
                log = self.plain_lane_log(lane)
                self.assertNotIn("described step", log)
                self.assertIn("agent made no commit; it said: I could not find the module.", log)
                self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_spark_lane_runs_opencode_against_its_endpoint_and_takes_a_private_repo(self):
        # Visibility is checked for scanning; private repos skip the scan.
        inbox, result = self.api_lane("spark", FAKE_GH_PRIVATE="true", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn("gh api repos/example/repo --jq .private", calls)
        self.assertNotIn("leak guard: clean (shape patterns only)", self.spark_log())
        self.assertTrue(any(c.startswith("curl ") and "http://spark.example.invalid:8000/v1/models" in c
                            for c in calls), calls)
        agent = [c for c in calls if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, calls)
        self.assertIn("-m spark/coder-test", agent[0])
        self.assertIn("keyvar=none", agent[0])
        self.assertIn("secret=denied", agent[0])
        self.assertIn("small=spark/coder-test", agent[0])
        config = json.loads(next(c for c in calls if c.startswith("config="))[len("config="):])
        self.assertEqual(config["model"], "spark/coder-test")
        provider = config["provider"]["spark"]
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["options"], {"baseURL": "http://spark.example.invalid:8000/v1"})
        self.assertEqual(list(provider["models"]), ["coder-test"])
        self.assertEqual(provider["models"]["coder-test"]["limit"], {"context": 32768, "output": 4096})
        self.assertIn("lane spark, model spark/coder-test", self.body.read_text())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.spark_beat()["available"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_spark_lane_sends_its_gateway_caller_token_outside_argv(self):
        # The cluster lanes reach the Sparks only through spark-gateway, which
        # needs a caller token on every API route (quadseven/loom#3517).
        inbox, result = self.api_lane("spark", LOOM_SPARK_KEY_SSM="/k/spark",
                                      FAKE_SECRET__k_spark="gw-token-123", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        probes = [c for c in calls if c.startswith("curl ")]
        self.assertTrue(probes, calls)
        self.assertFalse(any("gw-token-123" in c for c in probes), probes)
        self.assertIn('curlconfig header = "Authorization: Bearer gw-token-123"', calls)
        agent = [c for c in calls if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, calls)
        self.assertIn("keyvar=SPARK_API_KEY key=gw-token-123", agent[0])
        config = json.loads(next(c for c in calls if c.startswith("config="))[len("config="):])
        self.assertEqual(config["provider"]["spark"]["options"],
                         {"baseURL": "http://spark.example.invalid:8000/v1",
                          "apiKey": "{env:SPARK_API_KEY}"})
        self.assertNotIn("gw-token-123", json.dumps(config))
        self.assertNotIn("gw-token-123", self.spark_log())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_spark_lane_with_an_unreadable_caller_token_is_unavailable(self):
        inbox, result = self.api_lane("spark", LOOM_SPARK_KEY_SSM="/k/missing", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        beat = self.spark_beat()
        self.assertFalse(beat["available"])
        self.assertIn("LOOM_SPARK_KEY_SSM", beat["reason"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_spark_lane_refused_by_the_gateway_says_so_and_is_no_limit(self):
        inbox, result = self.api_lane("spark", FAKE_CURL="401", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        beat = self.spark_beat()
        self.assertFalse(beat["available"])
        self.assertIn("refused the caller (HTTP 401)", beat["reason"])
        self.assertFalse((self.loom / "state" / "usage" / "spark.limit").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_the_spark_2_slot_runs_against_its_own_box(self):
        # The second Spark box (2026-10-14: one sat idle with the coder warm).
        inbox = self.loom / "briefs" / "spark-2"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: spark-2"))
        result = self.run_lane("spark-2", LOOM_SPARK_2_URL="http://other-spark.example.invalid:8000/v1",
                               **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("curl ") and "http://other-spark.example.invalid:8000/v1/models" in c
                            for c in calls), calls)
        self.assertFalse(any("spark.example.invalid:8000" in c and "other-spark" not in c
                             for c in calls if c.startswith("curl ")), calls)
        config = json.loads(next(c for c in calls if c.startswith("config="))[len("config="):])
        self.assertEqual(config["provider"]["spark"]["options"],
                         {"baseURL": "http://other-spark.example.invalid:8000/v1"})

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_spark_lane_uses_the_window_its_endpoint_serves(self):
        # The first sparkles run thrashed in a fixed 32K window against a
        # server serving 262144; the window is a lane setting now.
        _, result = self.api_lane("spark", LOOM_SPARK_CONTEXT="131072", LOOM_SPARK_OUTPUT="16384",
                                  **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(next(c for c in self.calls() if c.startswith("config="))[len("config="):])
        self.assertEqual(config["provider"]["spark"]["models"]["coder-test"]["limit"],
                         {"context": 131072, "output": 16384})

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_free_provider_slot_is_its_own_lane_with_its_own_window(self):
        # The free lane (infra issue 5617): one slot per free provider at the
        # spark-gateway's pinned route, declared as provider "free" (never
        # "spark"), with the ~128K window the free models serve beside a
        # Spark window of 262144.
        _, result = self.api_lane("free-ollama",
                                  LOOM_FREE_OLLAMA_URL="http://gateway.example.invalid/free/ollama-cloud/v1",
                                  LOOM_FREE_OLLAMA_MODEL="free/ollama-cloud",
                                  LOOM_FREE_CONTEXT="120000", LOOM_FREE_OUTPUT="16384",
                                  LOOM_SPARK_CONTEXT="262144", LOOM_SPARK_OUTPUT="32768",
                                  **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("curl ") and "/free/ollama-cloud/v1/models" in c for c in calls), calls)
        config = json.loads(next(c for c in calls if c.startswith("config="))[len("config="):])
        self.assertNotIn("spark", config["provider"])
        self.assertEqual(config["model"], "free/ollama-cloud")
        self.assertEqual(config["provider"]["free"]["options"],
                         {"baseURL": "http://gateway.example.invalid/free/ollama-cloud/v1"})
        self.assertEqual(config["provider"]["free"]["models"]["ollama-cloud"]["limit"],
                         {"context": 120000, "output": 16384})

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_spark_window_that_is_not_a_number_falls_back_to_the_defaults(self):
        _, result = self.api_lane("spark", LOOM_SPARK_CONTEXT='1", "x": "', LOOM_SPARK_OUTPUT="lots",
                                  **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(next(c for c in self.calls() if c.startswith("config="))[len("config="):])
        self.assertEqual(config["provider"]["spark"]["models"]["coder-test"]["limit"],
                         {"context": 32768, "output": 4096})

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_spark_lane_takes_the_brief_model_line(self):
        brief = BRIEF.replace("Lane: codex", "Lane: spark\nModel: spark/other-coder")
        inbox = self.loom / "briefs" / "spark"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(brief)
        self.run_lane("spark", **self.SPARK)
        agent = [c for c in self.calls() if c.startswith("opencode ")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("-m spark/other-coder", agent[0])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_refused_spark_endpoint_is_a_limit_that_hands_the_brief_on(self):
        inbox, result = self.api_lane("spark", FAKE_CURL="refused", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertFalse((self.loom / "worktrees" / "T042-fix-the-thing").exists())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [limit] limit: the spark endpoint refused the connection", self.spark_log())
        beat = self.spark_beat()
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: "), beat)
        # The limit holds for 15 minutes, without asking the endpoint again.
        ends = int((self.loom / "state" / "usage" / "spark.limit").read_text().split()[0])
        self.assertAlmostEqual(ends - time.time(), 900, delta=30)
        probes = sum(c.startswith("curl ") for c in self.calls())
        (inbox / "T043-next.md").write_text(BRIEF.replace("Lane: codex", "Lane: spark"))
        self.run_lane("spark", FAKE_CURL="200", **self.SPARK)
        self.assertEqual(sum(c.startswith("curl ") for c in self.calls()), probes)
        self.assertFalse(self.spark_beat()["available"])
        self.assertTrue((inbox / "failed" / "T043-next.md").exists())
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))

    def pin_gateway_limit_clock(self):
        # The shell computes the deadline before Python stamps the heartbeat.
        # Keep those times apart so a delayed heartbeat cannot hide a bad test.
        origin = int(time.time()) - 5
        self.write_tool(self.bin / "date", f"""#!/bin/sh
if [ "$#" -eq 1 ] && [ "$1" = +%s ]; then
    printf '%s\\n' {origin}
else
    exec /bin/date "$@"
fi
""")
        return origin

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_free_gateway_retry_after_sets_the_cluster_slot_hold(self):
        origin = self.pin_gateway_limit_clock()
        inbox, result = self.api_lane(
            "free-openrouter", FAKE_CURL="503", FAKE_CURL_RETRY_AFTER="43200",
            LOOM_FREE_GATEWAY_URL="http://gateway.example.invalid")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "free-openrouter.json").read_text())
        self.assertFalse(beat["available"])
        self.assertEqual(beat["retry_at"], origin + 43200)
        limit = (self.loom / "state" / "usage" / "free-openrouter.limit").read_text().split()
        self.assertEqual(int(limit[0]), beat["retry_at"])
        probes = sum(c.startswith("curl ") for c in self.calls())
        (inbox / "T043-next.md").write_text(BRIEF.replace("Lane: codex", "Lane: free-openrouter"))
        # A fresh cluster pod has the shared heartbeat but not this local marker.
        (self.loom / "state" / "usage" / "free-openrouter.limit").unlink()
        self.run_lane("free-openrouter", LOOM_FREE_GATEWAY_URL="http://gateway.example.invalid",
                      FAKE_CURL="200")
        self.assertEqual(sum(c.startswith("curl ") for c in self.calls()), probes)
        self.assertTrue((inbox / "failed" / "T043-next.md").exists())
        held = json.loads((self.loom / "state" / "usage" / "free-openrouter.json").read_text())
        self.assertFalse(held["available"])
        self.assertEqual(held["retry_at"], beat["retry_at"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_free_gateway_503_without_retry_after_uses_the_fallback(self):
        origin = self.pin_gateway_limit_clock()
        _, result = self.api_lane(
            "free-openrouter", FAKE_CURL="503",
            LOOM_FREE_GATEWAY_URL="http://gateway.example.invalid")
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "free-openrouter.json").read_text())
        self.assertFalse(beat["available"])
        self.assertEqual(beat["retry_at"], origin + 900)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_free_gateway_retry_after_is_capped_at_one_day(self):
        origin = self.pin_gateway_limit_clock()
        _, result = self.api_lane(
            "free-openrouter",
            FAKE_CURL="503",
            FAKE_CURL_RETRY_AFTER="9999999999999999999999999999",
            LOOM_FREE_GATEWAY_URL="http://gateway.example.invalid",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((self.loom / "state" / "usage" / "free-openrouter.json").read_text())
        self.assertFalse(beat["available"])
        self.assertEqual(beat["retry_at"], origin + 86400)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_spark_run_cut_off_by_a_503_is_a_limit_not_a_failure(self):
        inbox, result = self.api_lane("spark", extra="AGENT_FAIL=1\n", FAKE_CURL="200 503", **self.SPARK)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [limit] limit: the spark endpoint answered 503 (agent exited 3)", self.spark_log())
        beat = self.spark_beat()
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: "), beat)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_spark_run_that_fails_while_the_endpoint_answers_is_an_ordinary_failure(self):
        inbox, _ = self.api_lane("spark", extra="AGENT_FAIL=1\n", **self.SPARK)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [transient] agent exited 3", self.spark_log())
        self.assertNotIn("limit:", self.spark_log())
        self.assertTrue(self.spark_beat()["available"])
        self.assertFalse((self.loom / "state" / "usage" / "spark.limit").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_spark_lane_refuses_a_model_from_elsewhere(self):
        inbox, _ = self.api_lane("spark", LOOM_SPARK_URL=self.SPARK["LOOM_SPARK_URL"],
                                 LOOM_SPARK_MODEL="opencode/minimax-m3.1-flash-free")
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_spark_lane_without_its_url_reports_unavailable_and_keeps_its_briefs(self):
        inbox, result = self.api_lane("spark", LOOM_SPARK_MODEL="spark/coder-test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = self.spark_beat()
        self.assertFalse(beat["available"])
        self.assertIn("LOOM_SPARK_URL", beat["reason"])
        self.assertFalse(beat["reason"].startswith("limit"))

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_an_unreachable_spark_endpoint_is_not_a_limit_and_keeps_its_briefs(self):
        inbox, _ = self.api_lane("spark", FAKE_CURL="timeout", **self.SPARK)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertFalse(self.spark_beat()["available"])
        self.assertFalse(self.spark_beat()["reason"].startswith("limit"))

    GO_LIMIT = (429, '{"type": "GoUsageLimitError", "limitName": "weekly", '
                     '"message": "Weekly usage limit reached"}')

    def provider(self, *answers, **kw):
        """A fake OpenCode Go chat endpoint on loopback. Answers each POST with
        the next (status, body) of answers (the last repeats) and records the
        request; real curl runs behind a wrapper that records its argv.
        retry_after sends the header a provider sends with a refusal."""
        requests, queue = [], list(answers)
        retry_after = kw.get("retry_after")

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append({"path": self.path, "headers": dict(self.headers),
                                 "body": json.loads(body)})
                status, text = queue.pop(0) if len(queue) > 1 else queue[0]
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if retry_after:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, format, *args):
                pass

        server = LocalHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.write_tool(self.bin / "curl", '#!/usr/bin/env bash\nprintf \'curl %s\\n\' "$*" >> "$FAKE_LOG"\n'
                        'exec /usr/bin/curl "$@"\n')
        return requests, {
            "LOOM_OPENCODE_GO_KEY_SSM": "/k/go", "FAKE_SECRET__k_go": "fake-go-key-s3cr3t",
            "LOOM_OPENCODE_GO_MODEL": "opencode-go/mimo-v2.6-flash",
            "LOOM_OPENCODE_GO_PROBE_URL": "http://127.0.0.1:%d/zen/go/v1/chat/completions" % server.server_port,
            "LOOM_OPENCODE_GO_PROBE_HEADER": "x-opencode-session"}

    def go_log(self):
        return (self.loom / "logs" / "opencode-go" / "T042-fix-the-thing.log").read_text()

    def assert_key_kept_out(self, result):
        """The key reached the provider's header, never an argv, the lane log or output."""
        for where in (self.go_log(), result.stdout, result.stderr, *self.calls()):
            if where.startswith("opencode "):
                continue  # the agent's own record of the key it was handed
            self.assertNotIn("fake-go-key-s3cr3t", where)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_go_usage_limit_on_one_slot_holds_the_whole_group_until_the_reset(self):
        requests, env = self.provider(self.GO_LIMIT)
        before = int(time.time())
        inbox, result = self.api_lane("opencode-go", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertFalse((self.loom / "worktrees" / "T042-fix-the-thing").exists())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [limit] limit: the provider's weekly limit (429 GoUsageLimitError)", self.go_log())
        beat = self.beat("opencode-go")
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: "), beat)
        self.assertIn("weekly", beat["reason"])
        # A weekly limit with no reset time holds the group until the next weekly
        # reset, never the short default window.
        self.assertTrue(before + 7 * 86400 <= beat["retry_at"] <= int(time.time()) + 7 * 86400)
        self.assertGreater(beat["retry_at"], before + 43200)
        for slot in ("opencode-go", "opencode-go-2", "opencode-go-3", "opencode-go-4"):
            beat = self.beat(slot)
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: "), beat)
            self.assertIn("weekly", beat["reason"])
            self.assertEqual(beat["retry_at"], self.beat("opencode-go")["retry_at"], slot)
        # One small request for the run's model, keyed and with a session header.
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["path"], "/zen/go/v1/chat/completions")
        self.assertEqual(requests[0]["body"]["model"], "mimo-v2.6-flash")
        self.assertEqual(requests[0]["body"]["max_tokens"], 1)
        self.assertEqual(requests[0]["headers"]["Authorization"], "Bearer fake-go-key-s3cr3t")
        self.assertTrue(requests[0]["headers"].get("x-opencode-session"))
        self.assert_key_kept_out(result)
        # The next pass asks nothing and keeps saying which limit holds, for every slot.
        (inbox / "T043-next.md").write_text(BRIEF.replace("Lane: codex", "Lane: opencode-go"))
        self.run_lane("opencode-go", **env)
        self.assertEqual(len(requests), 1)
        self.assertTrue((inbox / "T043-next.md").exists())
        for slot in ("opencode-go", "opencode-go-2", "opencode-go-3", "opencode-go-4"):
            self.assertIn("weekly", self.beat(slot)["reason"])
            self.assertTrue(self.beat(slot)["reason"].startswith("limit: "))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_go_limit_holds_the_group_for_the_reset_the_provider_gave(self):
        # 2026-10-20: the provider's Retry-After header was never read (the awk
        # that read it wanted IGNORECASE, which the awk on the lane machine has
        # no), so every OpenCode Go limit held the four opencode-go slots for a
        # week: the lane-held invariant fired and the tier's tickets waited days
        # for a lane the provider served again hours later.
        requests, env = self.provider(self.GO_LIMIT, retry_after=1800)
        before = int(time.time())
        inbox, result = self.api_lane("opencode-go", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        beats = {slot: self.beat(slot) for slot in
                 ("opencode-go", "opencode-go-2", "opencode-go-3", "opencode-go-4")}
        for slot, beat in beats.items():
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: "), beat)
        until = beats["opencode-go"]["retry_at"]
        self.assertGreaterEqual(until, before + 1800)
        self.assertLessEqual(until, before + 1800 + 300)
        for slot, beat in beats.items():
            self.assertEqual(beat["retry_at"], until, slot)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_go_5_hour_limit_selects_alternative_model_on_next_run(self):
        # When a model reaches its 5-hour limit, the lane automatically selects
        # an alternative model with available allowance.
        limit_answer = (429, '{"type": "GoUsageLimitError", "limitName": "5-hour", '
                             '"message": "5-hour usage limit reached"}')
        ok_answer = (200, '{"id": "chat-ok", "choices": [{"message": {"role": "assistant", "content": "pong"}}]}')
        requests, env = self.provider(limit_answer, ok_answer, retry_after=1800)
        env["LOOM_OPENCODE_GO_MODELS"] = "opencode-go/mimo-v2.6-flash opencode-go/deepseek-v4.1-flash"
        inbox, result = self.api_lane("opencode-go", **env)
        self.assertEqual(result.returncode, 0, result.stderr)

        beat = self.beat("opencode-go")
        self.assertTrue(beat["available"])
        self.assertIn("opencode-go/deepseek-v4.1-flash available", beat["reason"])

        (inbox / "T043-next.md").write_text(BRIEF.replace("T042", "T043").replace("Lane: codex", "Lane: opencode-go"))
        result2 = self.run_lane("opencode-go", **env)
        self.assertEqual(result2.returncode, 0, result2.stderr)

        self.assertGreaterEqual(len(requests), 2)
        self.assertEqual(requests[1]["body"]["model"], "deepseek-v4.1-flash")

    def test_a_model_with_a_quote_never_reaches_the_probe_body(self):
        # The probe checks the model itself, not only through the brief loop's allowlist.
        sent = Path(self._tmp.name) / "probe-sent"
        script = self.source_functions("provider_at_limit") + (
            'lane_setting() { case "$1" in PROBE_URL) echo http://127.0.0.1:9/v1/chat ;; esac; }\n'
            'curl() { cat > /dev/null; printf "%s\\n" "$*" >> "$SENT"; printf "\\n200"; }\n'
            'SLOT=opencode-go API_KEY=k PROBE_TIMEOUT=1 MODEL="$1"\nprovider_at_limit; echo "rc=$?"')
        for model, reaches in (('opencode-go/kimi", "max_tokens": 99999, "x": "', False),
                               ("opencode-go/kimi\\", False), ("opencode-go/mimo-v2.6-flash", True)):
            sent.unlink(missing_ok=True)
            result = subprocess.run(["bash", "-c", script, "bash", model], env={**self.lane_env(), "SENT": str(sent)},
                                    capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "rc=1", model)
            self.assertEqual(sent.exists(), reaches, model)

    def write_provider_limit(self, slot, limit_name="weekly", retry_after=None):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True)
        (usage / (slot + ".provider-limit.json")).write_text(json.dumps({
            "at": int(time.time()), "limit_name": limit_name,
            "retry_after": retry_after if retry_after is not None else ""}) + "\n")

    # The provider the probe asks: the headers it sent, the body it answered
    # and the status, read from the environment.
    FAKE_CURL_PROVIDER = """#!/usr/bin/env bash
h=""
while [ $# -gt 0 ]; do case "$1" in -D) shift; h="$1";; esac; shift; done
if [ "$FAKE_STATUS" = refused ]; then printf '000'; exit 7; fi
[ -n "$h" ] && printf 'HTTP/1.1 %s\\r\\n%s\\r\\n\\r\\n' "$FAKE_STATUS" "$FAKE_HEADERS" > "$h"
printf '%s\\n%s' "$FAKE_BODY" "$FAKE_STATUS"
"""

    def fake_provider(self, status=200, headers="", body='{"ok": true}'):
        """A curl that answers the probe the way the environment says."""
        self.write_tool(self.bin / "curl", self.FAKE_CURL_PROVIDER)
        return {"FAKE_STATUS": str(status), "FAKE_HEADERS": headers, "FAKE_BODY": body}

    def provider_probe(self, **env):
        """Run the runner's probe in a shell of its own and say what it found."""
        script = self.source_functions("provider_at_limit", "provider_checked") + (
            'lane_setting() { case "$1" in PROBE_URL) echo http://127.0.0.1:9/v1/chat ;; esac; }\n'
            'SLOT=opencode-go API_KEY=k PROBE_TIMEOUT=1 MODEL="opencode-go/mimo-v2.6-flash"\n'
            'provider_at_limit; echo "rc=$?"')
        return subprocess.run(["bash", "-c", script, "bash"],
                              env={**self.lane_env(), "LOOM_HOME": str(self.loom), **env},
                              capture_output=True, text=True)

    def test_the_providers_retry_after_is_the_time_the_lane_waits(self):
        # 2026-10-20: the awk that read the provider's Retry-After wanted
        # IGNORECASE, which the awk on the lane machine has no, so the header
        # was never read: every OpenCode Go limit fell back to the window name
        # and held the four opencode-go slots for a week, and the tier's
        # tickets waited days for a lane the provider served again hours later.
        env = self.fake_provider(status=429, headers="Retry-After: 1800",
                                 body='{"type": "GoUsageLimitError", "limitName": "monthly"}')
        before = int(time.time())
        result = self.provider_probe(**env)
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        row = json.loads((self.loom / "state/usage/opencode-go.provider-limit.json").read_text())
        self.assertEqual(row["limit_name"], "monthly")
        self.assertGreaterEqual(int(row["retry_after"]), before + 1800)
        self.assertLessEqual(int(row["retry_after"]), before + 1800 + 60)

    def provider_lift(self, slot="opencode-go", **env):
        """Run the runner's re-check in a shell of its own and say what it did."""
        script = self.source_functions(
            "provider_at_limit", "provider_checked", "provider_limit_lifted",
            "provider_recheck_due", "provider_limit_source", "lift_provider_limit", "hold_provider_limit",
            "limit_until", "key_group", "limit_group", "slot_model", "free_model",
            "write_beat", "limited_models_json", "utc",
            "setting_var", "lane_var", "lane_setting") + (
            'ssm_value() { printf "%s" "$FAKE_KEY"; }\n'
            'LIMIT_RECHECK=300 GO_LIMIT_ERROR=GoUsageLimitError\n'
            'SLOT=' + slot + ' LANE=opencode-go '
            'BEAT="$LOOM_HOME/state/usage/$SLOT.json"\n'
            'LIMIT_WHY="the provider monthly limit (429 GoUsageLimitError)"\n'
            'provider_limit_lifted; echo "rc=$?"')
        return subprocess.run(["bash", "-c", script, "bash"],
                              env={**self.lane_env(), "LOOM_HOME": str(self.loom),
                                   "SLOT": slot, "LANE": "opencode-go",
                                   "LOOM_OPENCODE_GO_MODEL": "opencode-go/mimo-v2.6-flash",
                                   "LOOM_OPENCODE_GO_PROBE_URL": "http://127.0.0.1:9/v1/chat",
                                   "LOOM_OPENCODE_GO_KEY_SSM": "/k/go",
                                   "FAKE_KEY": "fake-go-key", **env},
                              capture_output=True, text=True)

    # A codex lane held by its own run's usage limit asks codex again (loom#3747).
    FAKE_CODEX_PROBE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_CODEX_ARGS"
printf 'pwd=%s home=%s\\n' "$PWD" "$CODEX_HOME" >> "$FAKE_CODEX_ARGS"
case "$FAKE_CODEX" in
  ok) echo ok; exit 0 ;;
  limit) echo "ERROR: You've hit your usage limit. Try again in 3 hours." >&2; exit 1 ;;
  signin) echo "error: authentication failed" >&2; exit 1 ;;
esac
exit 1
"""
    CODEX_SLOTS = ["codex", "codex-2", "codex-3", "codex-4"]

    def hold_codex(self, slots=None, probed_at=None):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        until = int(time.time()) + 5 * 86400
        for slot in slots or self.CODEX_SLOTS:
            (usage / (slot + ".json")).write_text(json.dumps(
                {"lane": slot, "at": int(time.time()), "available": False,
                 "reason": "limit: provider limit reached; lane waits until 2026-12-08T19:32:00Z",
                 "retry_at": until}) + "\n")
        if probed_at is not None:
            (usage / "codex.limit-probe").write_text("%d\n" % probed_at)
        return until

    def codex_probe(self, outcome, slot="codex", model=None):
        self.write_tool(self.bin / "codex", self.FAKE_CODEX_PROBE)
        args = self.home / "codex-args"
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex" / "auth.json").write_text("{}")
        script = (RUNNER.parent / "agent_cli.sh").read_text() + self.source_functions(
            "codex_limit_held_slots", "codex_limit_lifted",
            "write_beat", "limited_models_json", "utc",
            "setting_var", "lane_var", "lane_setting") + (
            'LIMIT_RECHECK=1800 CODEX_LIMIT_PROBE_TIMEOUT=20\n'
            'CODEX_LIMIT_REASON="limit: provider limit reached"\n'
            'CODEX_LIMIT_PROMPT="Reply with the single word ok."\n'
            'LOOM_ROOT=' + str(RUNNER.parent.parent) + '\n'
            'SLOT=' + slot + ' LANE=codex BEAT="$LOOM_HOME/state/usage/$SLOT.json"\n'
            'codex_limit_lifted; echo "rc=$?"')
        result = subprocess.run(["bash", "-c", script, "bash"],
                                env={**self.lane_env(), "LOOM_HOME": str(self.loom),
                                     "TMPDIR": str(self.home), "FAKE_CODEX": outcome,
                                     **({"LOOM_CODEX_MODEL": model} if model is not None else {}),
                                     "FAKE_CODEX_ARGS": str(args)},
                                capture_output=True, text=True)
        calls = args.read_text() if args.exists() else ""
        return result, calls

    def test_a_codex_lane_held_by_a_usage_limit_comes_back_when_codex_answers_again(self):
        # 2026-11-29: after an early reset all four codex slots sat on "lane
        # waits until 2026-12-04" and were freed by hand.
        self.hold_codex(probed_at=int(time.time()) - 1801)
        result, calls = self.codex_probe("ok", slot="codex-3")
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        for slot in self.CODEX_SLOTS:
            beat = self.beat(slot)
            self.assertTrue(beat["available"], slot)
            self.assertEqual(beat["reason"], "", slot)
        # One minimal call: read-only, no repository, the lowest effort, the
        # one-line prompt, in an empty folder with a lane home of its own.
        self.assertEqual(calls.count("exec "), 1, calls)
        self.assertIn("--skip-git-repo-check --sandbox read-only", calls)
        self.assertIn("--model gpt-test-default", calls)
        self.assertIn('model_reasoning_effort="minimal"', calls)
        self.assertIn("Reply with the single word ok.", calls)
        self.assertIn("pwd=" + str(self.home) + "/codex-limit-probe.", calls)
        self.assertNotIn("home=" + str(self.home / ".codex") + "\n", calls)
        self.assertFalse(list(self.home.glob("codex-limit-probe.*")), "the probe folder is left behind")
        # The next hold starts its own window.
        self.assertFalse((self.loom / "state/usage/codex.limit-probe").exists())

    def test_a_codex_probe_that_hits_the_limit_again_keeps_the_hold_at_the_stated_reset(self):
        self.hold_codex(probed_at=int(time.time()) - 1801)
        before = int(time.time())
        result, _ = self.codex_probe("limit")
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        for slot in self.CODEX_SLOTS:
            beat = self.beat(slot)
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: provider limit reached; lane waits until"), beat)
            self.assertGreaterEqual(beat["retry_at"], before + 3 * 3600 - 5)
            self.assertLessEqual(beat["retry_at"], before + 3 * 3600 + 120)

    def test_a_codex_probe_that_fails_another_way_keeps_the_hold_as_it_was(self):
        until = self.hold_codex(probed_at=int(time.time()) - 1801)
        result, _ = self.codex_probe("signin")
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        for slot in self.CODEX_SLOTS:
            beat = self.beat(slot)
            self.assertFalse(beat["available"], slot)
            self.assertEqual(beat["retry_at"], until, slot)

    def test_a_codex_lane_asks_again_only_once_per_recheck_window(self):
        self.hold_codex(probed_at=int(time.time()) - 60)
        result, calls = self.codex_probe("ok")
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        self.assertEqual(calls, "")
        self.assertFalse(self.beat("codex")["available"])

    def test_a_codex_hold_that_is_not_the_usage_limit_is_never_probed(self):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / "codex.json").write_text(json.dumps(
            {"lane": "codex", "at": int(time.time()), "available": False,
             "reason": "limit: model gpt-x not found by the agent CLI; lane waits until 2026-12-08T19:32:00Z",
             "retry_at": int(time.time()) + 3600}) + "\n")
        result, calls = self.codex_probe("ok")
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        self.assertEqual(calls, "")

    def test_a_codex_probe_never_passes_a_model_that_reads_as_a_flag(self):
        self.hold_codex(probed_at=int(time.time()) - 1801)
        self.write_tool(self.bin / "codex", self.FAKE_CODEX_PROBE)
        result, calls = self.codex_probe("ok", model="--sandbox=danger-full-access")
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        self.assertNotIn("danger-full-access", calls)
        self.assertNotIn("--model", calls)

    def test_the_first_held_pass_only_starts_the_codex_recheck_window(self):
        self.hold_codex()
        result, calls = self.codex_probe("ok")
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        self.assertEqual(calls, "")
        self.assertFalse(self.beat("codex")["available"])
        stamp = int((self.loom / "state/usage/codex.limit-probe").read_text())
        self.assertLessEqual(abs(stamp - int(time.time())), 5)

    def test_the_held_pass_asks_codex_when_no_provider_probe_applies(self):
        self.assertIn("if ! provider_limit_lifted && ! codex_limit_lifted; then", RUNNER.read_text())

    def hold_the_group(self, checked_at):
        """The group held by a provider limit, as the runner leaves it."""
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True)
        until = int(time.time()) + 1800
        for slot in self.GROUP:
            (usage / (slot + ".provider-limit.json")).write_text(json.dumps(
                {"at": int(time.time()), "limit_name": "monthly",
                 "retry_after": str(until), "model": "mimo-v2.6-flash"}) + "\n")
            (usage / (slot + ".provider-check")).write_text("%d\n" % checked_at)
            (usage / (slot + ".json")).write_text(json.dumps(
                {"lane": slot, "at": int(time.time()), "available": False,
                 "reason": "limit: the provider monthly limit (429 GoUsageLimitError)",
                 "retry_at": until}) + "\n")

    def test_a_lane_held_by_a_limit_asks_the_provider_again_and_comes_back(self):
        # The provider's allowance refills while the lane sleeps, so the lane
        # asks it again instead of waiting out the whole window (opencode-go,
        # 2026-10-20: the lane sat idle for days and the lane-held invariant
        # fired while the tier's tickets waited).
        self.hold_the_group(int(time.time()) - 1801)
        env = self.fake_provider(status=200)
        result = self.provider_lift(**env)
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        for slot in self.GROUP:
            beat = json.loads((self.loom / "state/usage" / (slot + ".json")).read_text())
            self.assertTrue(beat["available"], slot)
            self.assertEqual(beat["reason"], "", slot)
        # The record of the refusal stays: it is the last 429 the Usage view shows.
        self.assertTrue((self.loom / "state/usage/opencode-go.provider-limit.json").exists())

    def test_a_shared_slot_releases_within_five_minutes_when_the_provider_recovers(self):
        self.hold_provider_limit_for("opencode-go")
        usage = self.loom / "state" / "usage"
        for slot in self.GROUP:
            self.assertTrue((usage / (slot + ".provider-limit.json")).exists(), slot)
            (usage / (slot + ".provider-check")).write_text(
                "%d\n" % (int(time.time()) - 300))
        result = self.provider_lift(slot="opencode-go-2", **self.fake_provider(status=200))
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        for slot in self.GROUP:
            self.assertTrue(self.beat(slot)["available"], slot)

    def test_a_shared_slot_recovers_from_a_hold_written_before_group_records_were_shared(self):
        self.hold_provider_limit_for("opencode-go")
        usage = self.loom / "state" / "usage"
        for slot in self.GROUP[1:]:
            (usage / (slot + ".provider-limit.json")).unlink(missing_ok=True)
            (usage / (slot + ".provider-check")).unlink(missing_ok=True)
        (usage / "opencode-go.provider-check").write_text(
            "%d\n" % (int(time.time()) - 300))
        result = self.provider_lift(slot="opencode-go-2", **self.fake_provider(status=200))
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        for slot in self.GROUP:
            self.assertTrue(self.beat(slot)["available"], slot)

    def test_a_lane_asks_the_provider_again_only_after_the_recheck_window(self):
        self.hold_the_group(int(time.time()) - 60)
        env = self.fake_provider(status=200)
        result = self.provider_lift(**env)
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        beat = json.loads((self.loom / "state/usage/opencode-go.json").read_text())
        self.assertFalse(beat["available"])

    def test_a_provider_that_still_refuses_keeps_the_hold(self):
        self.hold_the_group(int(time.time()) - 1801)
        env = self.fake_provider(status=429, headers="Retry-After: 1800",
                                 body='{"type": "GoUsageLimitError", "limitName": "monthly"}')
        result = self.provider_lift(**env)
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        for slot in self.GROUP:
            beat = json.loads((self.loom / "state/usage" / (slot + ".json")).read_text())
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: "), beat)

    def test_a_provider_that_cannot_be_reached_keeps_the_hold(self):
        # A provider that does not answer is not a provider that serves the
        # lane: the hold stands, so the lane does not claim work it cannot run.
        self.hold_the_group(int(time.time()) - 1801)
        env = self.fake_provider(status="refused")
        result = self.provider_lift(**env)
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        beat = json.loads((self.loom / "state/usage/opencode-go.json").read_text())
        self.assertFalse(beat["available"])

    def write_limit_file(self, until, why="pacing: fleet_fuel daily quota", lane="codex"):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / (lane + ".limit")).write_text("%d %s\n" % (until, why))
        return usage / (lane + ".limit")

    def test_a_hold_read_from_the_limit_file_ends_on_the_first_pass_after_the_file_is_removed(self):
        # 2026-11-19 (#3270): the fleet pacer lifted its pacing hold on lane
        # openrouter by deleting the limit file, and the lane kept the hold for
        # 22 more hours: the heartbeat still carried the retry time, and only a
        # provider probe could end a recorded hold. The lane has no probe URL.
        until = int(time.time()) + 20 * 3600
        limit = self.write_limit_file(until)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        held = self.beat()
        self.assertFalse(held["available"], held)
        self.assertEqual(held["retry_at"], until)
        self.assertIn("pacing: fleet_fuel daily quota", held["reason"])
        self.assertIs(held.get("from_limit_file"), True, held)
        limit.unlink()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat()
        self.assertTrue(beat["available"], beat)
        self.assertEqual(beat["reason"], "")
        self.assertNotIn("retry_at", beat)
        self.assertNotIn("from_limit_file", beat)

    def test_a_hold_from_a_provider_refusal_stays_when_no_limit_file_was_ever_written(self):
        # A hold the provider's own refusal set is not a file hold: with no
        # limit file ever written it stands until its time, or until a
        # provider re-check passes, exactly as before (#3270).
        until = int(time.time()) + 20 * 3600
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        reason = "limit: provider limit reached; lane waits until later"
        (usage / "codex.json").write_text(json.dumps({
            "lane": "codex", "at": int(time.time()) - 60, "available": False,
            "reason": reason, "retry_at": until, "limited_models": {}}) + "\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat()
        self.assertFalse(beat["available"], beat)
        self.assertEqual(beat["retry_at"], until)
        self.assertEqual(beat["reason"], reason)
        self.assertNotIn("from_limit_file", beat)

    def test_a_limit_file_rewritten_with_a_new_time_moves_the_heartbeat_to_that_time(self):
        first = int(time.time()) + 2 * 3600
        self.write_limit_file(first)
        self.run_lane()
        self.assertEqual(self.beat()["retry_at"], first)
        second = int(time.time()) + 5 * 3600
        self.write_limit_file(second)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat()
        self.assertFalse(beat["available"], beat)
        self.assertEqual(beat["retry_at"], second)
        self.assertIs(beat.get("from_limit_file"), True, beat)

    def test_the_cluster_free_openrouter_slot_keeps_a_hold_whose_limit_file_a_restart_lost(self):
        # Its limit file does not survive a pod restart, so a missing file
        # there is not a withdrawn hold (#3270 leaves this slot as it was).
        script = self.source_functions("beat_hold_from_file") + (
            'BEAT="$LOOM_HOME/state/usage/free-openrouter.json"\n'
            'beat_hold_from_file; echo "rc=$?"')
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / "free-openrouter.json").write_text(json.dumps({
            "lane": "free-openrouter", "at": 1, "available": False, "reason": "limit: x",
            "retry_at": int(time.time()) + 3600, "from_limit_file": True, "limited_models": {}}) + "\n")
        result = subprocess.run(["bash", "-c", script], env={**self.lane_env(), "LOOM_HOME": str(self.loom)},
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        runner = RUNNER.read_text()
        self.assertIn('[ "$SLOT" != free-openrouter ] && beat_hold_from_file', runner)

    def test_a_hold_the_agent_cli_recorded_is_not_lifted_by_the_probe(self):
        # The agent CLI's own hold (a model it no longer offers) carries no
        # provider limit: no probe says otherwise, so it stands.
        self.hold_the_group(int(time.time()) - 1801)
        beat = json.loads((self.loom / "state/usage/opencode-go.json").read_text())
        beat["reason"] = "limit: model opencode-go/mimo-v2.6-flash not found by the agent CLI"
        (self.loom / "state/usage/opencode-go.json").write_text(json.dumps(beat))
        env = self.fake_provider(status=200)
        result = self.provider_lift(**env)
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        beat = json.loads((self.loom / "state/usage/opencode-go.json").read_text())
        self.assertFalse(beat["available"])
        self.assertIn("not found by the agent CLI", beat["reason"])

    def hold_provider_limit_for(self, slot="opencode-go-2", limit_name="weekly", retry_after=None, **extra):
        self.write_provider_limit(slot, limit_name, retry_after)
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc") + (
            'SLOT=%s LANE=opencode-go LIMIT_WHY="the provider weekly limit (429 GoUsageLimitError)"\n'
            'hold_provider_limit\n' % slot)
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": slot, "LANE": "opencode-go", **extra}
        return subprocess.run(["bash", "-c", script, "bash"], env=env,
                              capture_output=True, text=True)

    def test_a_failed_copy_into_a_group_slot_leaves_no_temp_file_behind(self):
        self.write_provider_limit("opencode-go", "weekly", None)
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc") + (
            'mv() { case "$*" in *provider-limit.json) return 1;; esac; command mv "$@"; }\n'
            'SLOT=opencode-go LANE=opencode-go LIMIT_WHY="the provider weekly limit"\n'
            'hold_provider_limit; echo "rc=$?"\n')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": "opencode-go",
               "LANE": "opencode-go"}
        result = subprocess.run(["bash", "-c", script, "bash"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "rc=1", result.stderr)
        leftovers = list((self.loom / "state" / "usage").glob("*.tmp"))
        self.assertEqual(leftovers, [])

    GROUP = ["opencode-go", "opencode-go-2", "opencode-go-3", "opencode-go-4"]

    # OpenCode Go's free models sit outside the plan's allowance: on
    # 2026-10-23 Kimi spent the monthly limit and the 429 held the Beam Free
    # slots for five days while Beam Free still answered.
    def test_a_go_limit_never_holds_a_slot_on_a_free_model(self):
        result = self.hold_provider_limit_for("opencode-go", retry_after=str(int(time.time()) + 7200),
                                              LOOM_OPENCODE_GO_2_MODEL="opencode-go/beam-free")
        self.assertEqual(result.returncode, 0, result.stderr)
        beats = {k: v for k, v in self.beats().items() if "." not in k}
        self.assertEqual(sorted(beats), ["opencode-go", "opencode-go-3", "opencode-go-4"])
        self.assertFalse((self.loom / "state/usage/opencode-go-2.provider-limit.json").exists())

    def test_a_free_slot_held_for_a_paid_models_limit_lifts_alone_when_its_model_answers(self):
        self.hold_the_group(int(time.time()) - 301)
        result = self.provider_lift(slot="opencode-go-2", LOOM_OPENCODE_GO_2_MODEL="opencode-go/beam-free",
                                    **self.fake_provider(status=200))
        self.assertEqual(result.stdout.strip(), "rc=0", result.stderr)
        self.assertTrue(self.beat("opencode-go-2")["available"])
        for slot in ("opencode-go", "opencode-go-3", "opencode-go-4"):
            self.assertFalse(self.beat(slot)["available"], slot)

    def test_a_weekly_limit_on_one_group_slot_holds_every_group_slot_until_the_stated_reset(self):
        # Acceptance: a weekly-limit failure on one lane of a group marks every
        # lane of that group unavailable until the stated reset.
        reset = int(time.time()) + 7200
        self.hold_provider_limit_for("opencode-go-2", limit_name="weekly", retry_after=str(reset))
        beats = {k: v for k, v in self.beats().items() if "." not in k}
        self.assertEqual(sorted(beats), sorted(self.GROUP))
        for slot, beat in beats.items():
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: "), beat)
            self.assertIn("weekly", beat["reason"])
            self.assertEqual(beat["retry_at"], reset, slot)

    def test_a_weekly_limit_with_no_reset_time_holds_the_group_until_the_next_weekly_reset(self):
        # Acceptance: a weekly-limit error with no reset time holds the group
        # until the next weekly reset, not for the short default.
        before = int(time.time())
        self.hold_provider_limit_for("opencode-go-2", limit_name="weekly", retry_after=None)
        beats = {k: v for k, v in self.beats().items() if "." not in k}
        self.assertEqual(sorted(beats), sorted(self.GROUP))
        now = int(time.time())
        for slot, beat in beats.items():
            self.assertFalse(beat["available"], slot)
            self.assertTrue(beat["reason"].startswith("limit: "), beat)
            self.assertIn("weekly", beat["reason"])
            self.assertTrue(before + 7 * 86400 <= beat["retry_at"] <= now + 7 * 86400, slot)
            self.assertGreater(beat["retry_at"], before + 43200, slot)

    def test_a_5_hour_limit_with_alternative_model_leaves_lane_available(self):
        # A 5-hour limit on one model leaves the lane available when an alternative
        # model in CONFIGURED_MODELS has allowance.
        reset = int(time.time()) + 18000
        self.write_provider_limit("opencode-go-2", limit_name="5-hour", retry_after=str(reset))
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc", "record_model_limit",
                                       "model_limit_until", "ladder_reason", "heartbeat") + (
            'SLOT=opencode-go-2 LANE=opencode-go MODEL=opencode-go/mimo-v2.6-flash\n'
            'MODEL_LIMIT_FILE="$LOOM_HOME/state/usage/$SLOT.models"\n'
            'CONFIGURED_MODELS="opencode-go/mimo-v2.6-flash opencode-go/deepseek-v4.1-flash"\n'
            'LIMIT_WHY="the provider 5-hour limit (429 GoUsageLimitError)"\n'
            'hold_provider_limit\n')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": "opencode-go-2",
               "LANE": "opencode-go"}
        result = subprocess.run(["bash", "-c", script, "bash"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("opencode-go-2")
        self.assertTrue(beat["available"])
        self.assertIn("opencode-go/deepseek-v4.1-flash available", beat["reason"])

    def test_a_5_hour_limit_when_all_models_limited_holds_lane(self):
        # A 5-hour limit when all models are limited holds the lane.
        reset = int(time.time()) + 18000
        self.write_provider_limit("opencode-go-2", limit_name="5-hour", retry_after=str(reset))
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / "opencode-go-2.models").write_text(
            "opencode-go/deepseek-v4.1-flash %d limited\n" % reset)
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc", "record_model_limit",
                                       "model_limit_until", "ladder_reason", "heartbeat") + (
            'SLOT=opencode-go-2 LANE=opencode-go MODEL=opencode-go/mimo-v2.6-flash\n'
            'MODEL_LIMIT_FILE="$LOOM_HOME/state/usage/$SLOT.models"\n'
            'CONFIGURED_MODELS="opencode-go/mimo-v2.6-flash opencode-go/deepseek-v4.1-flash"\n'
            'LIMIT_WHY="the provider 5-hour limit (429 GoUsageLimitError)"\n'
            'hold_provider_limit\n')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": "opencode-go-2",
               "LANE": "opencode-go"}
        result = subprocess.run(["bash", "-c", script, "bash"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("opencode-go-2")
        self.assertFalse(beat["available"])
        self.assertIn("unavailable until", beat["reason"])

    def test_a_5_hour_limit_without_configured_models_selects_alternative_from_catalogue(self):
        # When CONFIGURED_MODELS is not set, a 5-hour limit selects an alternative
        # model from the catalogue and leaves the lane available.
        reset = int(time.time()) + 18000
        self.write_provider_limit("opencode-go-2", limit_name="5-hour", retry_after=str(reset))
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc", "record_model_limit",
                                       "model_limit_until", "ladder_reason", "heartbeat",
                                       "catalogue_cmd", "limited_models_json") + (
            'SLOT=opencode-go-2 LANE=opencode-go MODEL=opencode-go/mimo-v2.6-flash\n'
            'MODEL_LIMIT_FILE="$LOOM_HOME/state/usage/$SLOT.models"\n'
            'LIMIT_WHY="the provider 5-hour limit (429 GoUsageLimitError)"\n'
            'hold_provider_limit\n')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": "opencode-go-2",
               "LANE": "opencode-go"}
        result = subprocess.run(["bash", "-c", script, "bash"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = self.beat("opencode-go-2")
        self.assertTrue(beat["available"])
        self.assertIn("opencode-go/deepseek-v4.1-flash available", beat["reason"])

    def test_a_failed_catalogue_record_is_reported_not_swallowed(self):
        # Elder on #1756: a record-limit that fails must say so, or the lane
        # keeps billing a spent model with no trace of why.
        reset = int(time.time()) + 18000
        self.write_provider_limit("opencode-go-2", limit_name="5-hour", retry_after=str(reset))
        script = self.source_functions("hold_provider_limit", "limit_until", "key_group",
                                       "limit_group", "slot_model", "free_model", "setting_var",
                                       "lane_var", "write_beat", "utc", "record_model_limit",
                                       "model_limit_until", "ladder_reason", "heartbeat",
                                       "catalogue_cmd", "limited_models_json") + (
            'SLOT=opencode-go-2 LANE=opencode-go MODEL=opencode-go/mimo-v2.6-flash\n'
            'python3() { [ "$3" != bus.catalogue ] && command python3 "$@"; }\n'
            'MODEL_LIMIT_FILE="$LOOM_HOME/state/usage/$SLOT.models"\n'
            'LIMIT_WHY="the provider 5-hour limit (429 GoUsageLimitError)"\n'
            'hold_provider_limit\n')
        env = {**self.lane_env(), "LOOM_HOME": str(self.loom), "SLOT": "opencode-go-2",
               "LANE": "opencode-go"}
        result = subprocess.run(["bash", "-c", script, "bash"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bus.catalogue record-limit failed", result.stderr)
        self.assertIn("for opencode-go/mimo-v2.6-flash", result.stderr)
        self.assertEqual(self.beat("opencode-go-2")["state"], "limited")

    # A sandbox that runs what it is given: the seatbelt itself is another
    # lane's subject (tests above), and this run is about the class an expired
    # key gets and the heartbeat that follows.
    FAKE_SANDBOX = """#!/usr/bin/env bash
while [ $# -gt 0 ]; do
  case "$1" in -p) shift 2 ;; *) break ;; esac
done
exec "$@"
"""

    # An opencode whose provider refuses the key it was handed: the message the
    # OpenCode Go lanes gave on 2026-10-18. A renewed key runs the work instead.
    FAKE_OPENCODE_EXPIRED = """#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "1.18.4"; exit 0; }
if [ "${OPENCODE_API_KEY:-}" = expired-key ]; then
  echo "Error: This API key has expired. Create a new API key in OpenCode Console."
  exit 1
fi
echo fixed > fix.txt
"""

    def go_key_env(self, key="expired-key"):
        return {"LOOM_OPENCODE_GO_KEY_SSM": "/k/go", "FAKE_SECRET__k_go": key,
                "LOOM_OPENCODE_GO_MODEL": "opencode-go/mimo-v2.6-flash"}

    def expired_key_lane(self, key="expired-key", **env):
        """The opencode-go lane with a provider that refuses its key."""
        self.write_tool(self.bin / "sandbox-exec", self.FAKE_SANDBOX)
        self.write_tool(self.bin / "opencode", self.FAKE_OPENCODE_EXPIRED)
        return self.api_lane("opencode-go", **self.go_key_env(key), **env)

    def go_brief(self, name="T043-next.md"):
        self.write_tool(self.bin / "sandbox-exec", self.FAKE_SANDBOX)
        self.write_tool(self.bin / "opencode", self.FAKE_OPENCODE_EXPIRED)
        inbox = self.loom / "briefs" / "opencode-go"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / name).write_text(BRIEF.replace("T042-fix-the-thing", name[:-3])
                                  .replace("Lane: codex", "Lane: opencode-go"))
        return inbox

    def test_an_expired_key_is_auth_and_takes_every_lane_that_bills_it_offline(self):
        # Acceptance (loom#744): the expired-key error is [auth], not
        # [transient], and every slot billing that key is unavailable with the
        # setting name, never the parameter path, in its public reason.
        inbox, result = self.expired_key_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("failed: [auth] agent exited 1: API key expired: renew LOOM_OPENCODE_GO_KEY_SSM",
                      self.go_log())
        self.assertNotIn("/k/go", self.go_log())
        self.assertNotIn("transient", self.go_log())
        for slot in self.GROUP:
            beat = self.beat(slot)
            self.assertFalse(beat["available"], slot)
            self.assertEqual(beat["reason"],
                             "API key expired: renew LOOM_OPENCODE_GO_KEY_SSM", slot)
            self.assertNotIn("/k/go", beat["reason"], slot)
            # No retry time: only a renewed key lifts this hold.
            self.assertNotIn("retry_at", beat, slot)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertNotIn("expired-key", self.go_log())

    def test_a_lane_held_by_an_expired_key_takes_no_brief_until_the_key_is_renewed(self):
        self.expired_key_lane()
        inbox = self.go_brief()
        self.log.write_text("")
        result = self.run_lane("opencode-go", **self.go_key_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        # No run, and the waiting brief is handed on rather than left to fail.
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertFalse((inbox / "T043-next.md").exists())
        self.assertIn("failed: [auth] API key expired: renew LOOM_OPENCODE_GO_KEY_SSM",
                      (self.loom / "logs" / "opencode-go" / "T043-next.log").read_text())
        self.assertNotIn("/k/go", (self.loom / "logs" / "opencode-go" / "T043-next.log").read_text())
        self.assertFalse(self.beat("opencode-go")["available"])
        # The operator renews the key: the lane is back, and its digest is gone
        # so the next expiry is this key's, not the old one's.
        self.go_brief("T044-next.md")
        result = self.run_lane("opencode-go", **self.go_key_env("a-renewed-key"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T044-next.md").exists())
        self.assertTrue(self.beat("opencode-go")["available"])
        usage = self.loom / "state" / "usage"
        self.assertFalse((usage / "opencode-go.key-sha").exists())

    def test_a_legacy_expired_key_heartbeat_stays_held_without_logging_its_path(self):
        self.expired_key_lane()
        beat_path = self.loom / "state" / "usage" / "opencode-go.json"
        beat = json.loads(beat_path.read_text())
        beat["reason"] = "API key expired: renew /k/go"
        beat_path.write_text(json.dumps(beat))
        inbox = self.go_brief()

        result = self.run_lane("opencode-go", **self.go_key_env())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("opencode ") for c in self.calls()))
        self.assertFalse((inbox / "T043-next.md").exists())
        self.assertEqual(self.beat("opencode-go")["reason"],
                         "API key expired: renew LOOM_OPENCODE_GO_KEY_SSM")
        self.assertNotIn("/k/go", self.go_log())

    def test_an_expired_key_ask_names_the_setting_and_hides_the_parameter_path(self):
        self.expired_key_lane()
        filed = [c for c in self.calls() if c.startswith("gh issue create")]
        self.assertEqual(len(filed), 1, self.calls())
        self.assertIn("--label needs:human", filed[0])
        self.assertIn("LOOM_OPENCODE_GO_KEY_SSM", filed[0])
        self.assertNotIn("/k/go", filed[0])
        ask_body = Path(str(self.body) + ".issue").read_text()
        self.assertIn("LOOM_OPENCODE_GO_KEY_SSM", ask_body)
        self.assertNotIn("/k/go", ask_body)
        # The next lane to hit that key finds the open ask and edits one
        # repeat comment on it, so the operator has one thread to answer, not
        # one comment per lane or per failure.
        script = ('FACTORY_REPO=quadseven/loom KEY_ASK_MARKER="<!-- loom:key-ask v1 -->"\n'
                  'KEY_REPEAT_MARKER="<!-- loom:key-repeat v1 -->"\n'
                  'SLOT=opencode-go-2 LOG=/dev/null NET_TIMEOUT=30 LOOM_ROOT="%s"\n' % RUNNER.parent.parent
                  + WRITE_CHECK + self.source_functions("public_write_ok", "open_issue", "upsert_sticky_comment", "file_ask",
                                         "ask_renew_key") +
                  'ask_renew_key "API key expired: renew /k/go"\n'
                  'SLOT=opencode-go-3\n'
                  'ask_renew_key "API key expired: renew /k/go"\n'
                  'ask_renew_key "API key expired: renew /k/go"\n')
        result = subprocess.run(["bash", "-c", script, "bash"],
                                env={**self.lane_env(), "FAKE_GH_SEARCH": "7"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))
        [note] = self.sticky_bodies()
        self.assertIn("Could not use the key again: 3 times since ", note)
        self.assertIn("Lanes seen: opencode-go-2, opencode-go-3\n", note)
        self.assertEqual(len([c for c in self.calls() if c.startswith("gh issue create")]), 1)

    def key_ask_race(self, **env):
        """Lane opencode-go-2 files the ask for an expired key while the search
        still finds no open ask, as when another lane filed one a second ago."""
        script = ('FACTORY_REPO=quadseven/loom KEY_ASK_MARKER="<!-- loom:key-ask v1 -->"\n'
                  'KEY_REPEAT_MARKER="<!-- loom:key-repeat v1 -->"\n'
                  'SLOT=opencode-go-2 LOG=/dev/null NET_TIMEOUT=30 LOOM_ROOT="%s"\n' % RUNNER.parent.parent
                  + WRITE_CHECK + self.source_functions("public_write_ok", "open_issue", "upsert_sticky_comment", "signed", "sign_tail",
                                         "settle_ask", "file_ask", "ask_renew_key") +
                  'ask_renew_key "API key expired: renew /k/go"\n')
        result = subprocess.run(["bash", "-c", script, "bash"],
                                env={**self.lane_env(), "FAKE_GH_ISSUE_NUMBER": "12", **env},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [c for c in self.calls() if c.startswith("gh issue close")]

    def test_two_lanes_that_file_one_key_ask_at_once_leave_one_open(self):
        # loom#3536: two lanes search, find nothing, and both file. The later
        # ask (the higher number) sees the earlier one when it lists the open
        # issues again, closes itself, and counts its lane on the earlier ask.
        closed = self.key_ask_race(FAKE_GH_LIST="11\\n12\\n")
        self.assertEqual(len(closed), 1, self.calls())
        self.assertTrue(closed[0].startswith("gh issue close --repo quadseven/loom 12 "), closed)
        self.assertIn("#11", closed[0])
        [note] = self.sticky_bodies()
        self.assertIn("Could not use the key again: 1 time", note)
        self.assertIn("Lanes seen: opencode-go-2\n", note)
        listed = [c for c in self.calls() if c.startswith("gh issue list")]
        self.assertEqual(len(listed), 1, self.calls())
        self.assertIn("--state open", listed[0])

    def test_the_earlier_of_two_racing_key_asks_stays_open(self):
        self.assertEqual(self.key_ask_race(FAKE_GH_LIST="12\\n13\\n"), [])
        self.assertEqual(self.sticky_bodies(), [])

    def test_a_key_ask_that_cannot_list_the_open_asks_stays_open(self):
        # A failed listing proves nothing: keeping a possible duplicate beats
        # closing the only ask.
        self.assertEqual(self.key_ask_race(FAKE_GH_LIST_FAIL="1"), [])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_provider_that_answers_lets_the_run_go_ahead(self):
        requests, env = self.provider((200, '{"choices": [{"message": {"content": "p"}}]}'))
        inbox, result = self.api_lane("opencode-go", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 1)
        self.assertTrue(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.beat("opencode-go")["available"])
        self.assert_key_kept_out(result)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_429_that_is_not_a_go_usage_limit_lets_the_run_go_ahead(self):
        _, env = self.provider((429, '{"type": "RateLimitError"}'))
        inbox, _ = self.api_lane("opencode-go", **env)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.beat("opencode-go")["available"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_timed_out_run_then_a_go_usage_limit_parks_as_a_limit(self):
        requests, env = self.provider((200, "{}"), self.GO_LIMIT)
        before = int(time.time())
        inbox, result = self.api_lane("opencode-go", extra="AGENT_TIMEOUT=1\n", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 2)
        self.assertTrue(any(c.startswith("opencode ") for c in self.calls()), self.calls())
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [limit] limit: the provider's weekly limit (429 GoUsageLimitError) "
                      "(agent exited 124)", self.go_log())
        self.assertNotIn("[transient]", self.go_log())
        beat = self.beat("opencode-go")
        self.assertFalse(beat["available"])
        self.assertIn("weekly", beat["reason"])
        # A weekly limit with no reset time holds the group until the next weekly
        # reset, never the short default window.
        self.assertTrue(before + 7 * 86400 <= beat["retry_at"] <= int(time.time()) + 7 * 86400)
        self.assertGreater(beat["retry_at"], before + 43200)
        for slot in ("opencode-go", "opencode-go-2", "opencode-go-3", "opencode-go-4"):
            self.assertFalse(self.beat(slot)["available"], slot)
            self.assertEqual(self.beat(slot)["retry_at"], beat["retry_at"], slot)
        self.assert_key_kept_out(result)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_timed_out_run_while_the_provider_answers_stays_transient(self):
        requests, env = self.provider((200, "{}"))
        inbox, _ = self.api_lane("opencode-go", extra="AGENT_TIMEOUT=1\n", **env)
        self.assertEqual(len(requests), 2)
        self.assertIn("failed: [transient] agent exited 124", self.go_log())
        self.assertTrue(self.beat("opencode-go")["available"])

    def test_lane_without_its_credential_reports_unavailable_and_keeps_its_briefs(self):
        inbox, result = self.api_lane(
            "anthropic", LOOM_ANTHROPIC_KEY_SSM="/k/missing", LOOM_ANTHROPIC_MODEL="claude-test"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith(("opencode ", "claude ")) for c in self.calls()))
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "anthropic.json").read_text())
        self.assertFalse(beat["available"])

    def test_a_slot_reads_its_lanes_settings_and_keeps_its_own_inbox(self):
        inbox, result = self.api_lane(
            "anthropic-2", LOOM_ANTHROPIC_KEY_SSM="/k/missing", LOOM_ANTHROPIC_MODEL="claude-test"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "anthropic-2.json").read_text())
        self.assertEqual(beat["lane"], "anthropic-2")
        self.assertFalse(beat["available"])
        self.assertNotIn("unknown lane", beat["reason"])  # mapped to the anthropic lane
        self.assertFalse((self.loom / "state" / "usage" / "anthropic.json").exists())

    # The anthropic lane's claude: records its argv in TMPDIR (its environment
    # is emptied), edits the tree, writes a warning to stderr, and prints
    # what it is given on stdout (the CLI's JSON result, or nothing).
    def fake_claude(self, stdout, code=0):
        self.write_tool(self.bin / "claude", """#!/usr/bin/env bash
args="$*"; args="${args//$'\\n'/ }"
printf 'claude %%s\\n' "$args" >> "$TMPDIR/agent.log"
echo fixed > fix.txt
echo "a warning on stderr" >&2
printf '%%s' %s
exit %d
""" % (shlex.quote(stdout), code))

    def anthropic_run(self, slot="anthropic", **env):
        return self.api_lane(slot, **{"LOOM_ANTHROPIC_KEY_SSM": "/k/an",
                                      "FAKE_SECRET__k_an": "fake-an-key",
                                      "LOOM_ANTHROPIC_MODEL": "claude-test", **env})

    def spend_lines(self):
        path = self.loom / "state" / "usage" / "spend.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_anthropic_run_records_its_cost_from_the_json_result(self):
        self.fake_claude(json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "result": "All done: the thing works.", "total_cost_usd": 0.4321,
            "usage": {"input_tokens": 12, "output_tokens": 345,
                      "cache_creation_input_tokens": 600, "cache_read_input_tokens": 7000},
        }) + "\n")
        inbox, result = self.anthropic_run("anthropic-3")
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("claude ")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("-p --output-format json --model claude-test", agent[0])
        [line] = self.spend_lines()
        self.assertEqual(line["cost_usd"], 0.4321)
        self.assertEqual((line["slot"], line["ticket"], line["model"]),
                         ("anthropic-3", "T042-fix-the-thing", "claude-test"))
        self.assertEqual((line["input_tokens"], line["output_tokens"],
                          line["cache_creation_input_tokens"], line["cache_read_input_tokens"]),
                         (12, 345, 600, 7000))
        self.assertGreater(line["at"], time.time() - 120)
        # The lane log keeps the human-readable result, not the raw JSON.
        log = (self.loom / "logs" / "anthropic-3" / "T042-fix-the-thing.log").read_text()
        self.assertIn("All done: the thing works.", log)
        self.assertIn("a warning on stderr", log)
        self.assertNotIn("total_cost_usd", log)
        self.assertEqual(list((self.loom / "logs" / "anthropic-3").glob("*.result")), [])
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_anthropic_run_without_a_result_records_unknown_cost_not_zero(self):
        self.fake_claude("killed before the result\n", code=3)
        inbox, result = self.anthropic_run()
        self.assertEqual(result.returncode, 0, result.stderr)
        [line] = self.spend_lines()
        self.assertIsNone(line["cost_usd"])
        self.assertEqual(line["ticket"], "T042-fix-the-thing")
        log = (self.loom / "logs" / "anthropic" / "T042-fix-the-thing.log").read_text()
        self.assertIn("killed before the result", log)
        self.assertTrue((inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_anthropic_credit_under_the_floor_makes_the_slot_unavailable(self):
        self.fake_claude("")
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True)
        (usage / "spend.jsonl").write_text(
            json.dumps({"at": 1000, "slot": "anthropic", "cost_usd": 50.0}) + "\n"
            + json.dumps({"at": int(time.time()) - 60, "slot": "anthropic-2", "cost_usd": 6.5}) + "\n")
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
        inbox, result = self.anthropic_run("anthropic-2", LOOM_ANTHROPIC_BUDGET_USD="10",
                                           LOOM_ANTHROPIC_BUDGET_SINCE=since)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((usage / "anthropic-2.json").read_text())
        self.assertFalse(beat["available"])
        self.assertEqual(beat.get("state"), "parked")
        self.assertIn("remaining $3.50 is under the floor of $5.00", beat["reason"])
        self.assertFalse(any(c.startswith(("claude ", "aws ")) for c in self.calls()))
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        # Above the floor (a lower floor here) the slot is available again.
        self.run_lane("anthropic-2", LOOM_ANTHROPIC_BUDGET_USD="10",
                      LOOM_ANTHROPIC_BUDGET_SINCE=since, LOOM_ANTHROPIC_FLOOR_USD="2",
                      LOOM_ANTHROPIC_KEY_SSM="/k/missing")
        beat = json.loads((usage / "anthropic-2.json").read_text())
        self.assertNotIn("floor", beat["reason"])

    def test_a_codex_slot_runs_its_brief_with_codex(self):
        slot = self.loom / "briefs" / "codex-2"
        slot.mkdir(parents=True, exist_ok=True)
        (slot / "T042-fix-the-thing.md").write_text(BRIEF)
        result = self.run_lane("codex-2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
        self.assertTrue((slot / "done" / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "codex-2.json").read_text())
        self.assertEqual(beat["lane"], "codex-2")

    def test_a_bad_lane_name_is_refused(self):
        for name in ("anthropic-", "../codex", "codex-2/x", "Codex"):
            result = self.run_lane(name)
            self.assertEqual(result.returncode, 2, name)
        self.assertEqual(self.calls(), [])

    def test_a_malformed_timeout_reports_unavailable_instead_of_running(self):
        self.drop_brief()
        result = self.run_lane(LOOM_AGENT_TIMEOUT="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.inbox / "T042-fix-the-thing.md").exists())
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertFalse(beat["available"])

    def test_a_ticket_name_with_unsafe_characters_is_parked(self):
        self.drop_brief(name='T042-bad"name.md')
        self.run_lane()
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / 'T042-bad"name.md').exists())

    def test_a_pass_writes_a_fresh_available_heartbeat(self):
        before = int(time.time())
        self.run_lane(LOOM_CHECK_LOAD_FILE=str(self.load_file(90, 90)),
                      LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")
        beat = json.loads((self.loom / "state" / "usage" / "codex.json").read_text())
        self.assertTrue(beat["available"])
        self.assertEqual(beat["lane"], "codex")
        self.assertGreaterEqual(beat["at"], before)

    def test_an_idle_codex_pass_writes_its_session_usage_to_the_shared_home(self):
        # loom#3630: in the cluster the sessions live in the lane's own Codex
        # home, which the station does not mount; the lane writes the meter
        # into the Loom home the station reads.
        sessions = self.home / "codex-lane-home" / "sessions" / "2026" / "11" / "26"
        sessions.mkdir(parents=True)
        (sessions / "rollout.jsonl").write_text(json.dumps({
            "timestamp": "2026-11-26T14:40:00Z", "type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"secondary": {
                    "used_percent": 3, "window_minutes": 10080, "resets_at": 1795000000}}}}) + "\n")
        self.run_lane(CODEX_HOME=str(self.home / "codex-lane-home"))
        written = json.loads((self.loom / "state" / "usage" / "codex.meter.json").read_text())
        self.assertEqual([(w["window"], w["used_pct"], w["window_minutes"]) for w in written["windows"]],
                         [("weekly", 3.0, 10080)])

    def test_a_codex_run_keeps_its_session_in_the_lanes_codex_home(self):
        # A Codex home with no sessions folder yet: the run's session must
        # still land where the lane meter reads it, not in the run's scratch
        # home that is removed after the run.
        codex_home = self.home / "fresh-codex-home"
        codex_home.mkdir()
        self.drop_brief()
        self.run_lane(CODEX_HOME=str(codex_home))
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
        self.assertTrue((codex_home / "sessions").is_dir())

    def test_failed_run_is_parked_once_and_the_next_brief_still_runs(self):
        self.drop_brief("T001-broken.md", BRIEF.replace("T042-fix-the-thing", "T001-broken"))
        self.drop_brief("T002-later.md", BRIEF.replace("T042-fix-the-thing", "T002-later"))
        first = self.run_lane(FAKE_AGENT="fail")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((self.inbox / "failed" / "T001-broken.md").exists())
        self.assertTrue((self.inbox / "failed" / "T002-later.md").exists())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("loom/", heads)
        # A second pass finds an empty inbox: a failure is never re-run.
        self.log.write_text("")
        self.run_lane()
        self.assertEqual(self.calls(), [])

    def failure_line(self, ticket="T042-fix-the-thing", lane="codex"):
        lines = [l for l in (self.loom / "logs" / lane / (ticket + ".log")).read_text().splitlines()
                 if " failed: " in l]
        self.assertEqual(len(lines), 1, lines)
        return lines[0].split(" failed: ", 1)[1]

    def beat(self, lane="codex"):
        return json.loads((self.loom / "state" / "usage" / (lane + ".json")).read_text())

    # (agent output, exit status, edited the tree, expected class)
    SAMPLES = [
        ("Claude AI usage limit reached|1999999999", 1, False, "limit"),
        ('API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}', 1, True, "limit"),
        ("Error: You exceeded your current quota, please check your plan", 1, True, "limit"),
        ("ProviderError: HTTP 402 Payment Required", 1, False, "limit"),
        ("Rate limit hit. Please try again in 20 minutes.", 0, False, "limit"),
        ("TypeError: fetch failed (ECONNRESET)", 1, True, "transient"),
        ('API Error: 529 {"type":"overloaded_error"}', 1, True, "transient"),
        ("Error: This API key has expired. Create a new API key in OpenCode Console",
         1, True, "auth"),
        ("AuthenticationError: HTTP 401 Unauthorized", 1, True, "auth"),
        ("panic: something broke before any edit", 1, False, "transient"),
        ("killed", 137, True, "transient"),
        ("terminated", 143, True, "transient"),
        ('level=ERROR message=failed error="ProviderModelNotFoundError: Model not found: '
         'openrouter/vendor/gone:free. Did you mean: vendor/other:free?"\n'
         'Error: {"name": "UnknownError", "message": "Unexpected server error."}', 1, False, "limit"),
        ("FAILED tests/test_x.py::test_y - AssertionError at line 429", 1, True, "work"),
        ("I looked and there is nothing to change.", 0, False, "work"),
    ]

    def test_each_failure_is_classed_from_the_agents_exit_and_output(self):
        # Verify the full 15-sample decision matrix via the lanes/agent_cli.sh
        # classify_failure seam, then verify end-to-end runner wiring on both a
        # limit failure (takes the lane offline) and a work failure (keeps it available).
        for out, status, edited, want in self.SAMPLES:
            with self.subTest(out=out):
                self.assertEqual(self._classify_failure_seam(out, status, edited), want)
        for out, status, edited, want in (self.SAMPLES[0], self.SAMPLES[-2]):
            with self.subTest(e2e=want):
                for d in ("logs", "state", "briefs"):
                    shutil.rmtree(self.loom / d, ignore_errors=True)
                self.inbox.mkdir(parents=True)
                self.drop_brief()
                env = {"FAKE_AGENT": "say", "FAKE_OUT": out, "FAKE_EXIT": str(status)}
                if edited:
                    env["FAKE_EDIT"] = "1"
                result = self.run_lane(**env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
                self.assertTrue(self.failure_line().startswith("[%s] " % want), self.failure_line())
                self.assertEqual(self.beat()["available"], want != "limit")

    def app_token_cmd(self, script):
        cmd = Path(self._tmp.name) / "app-token"
        self.write_tool(cmd, "#!/usr/bin/env bash\n" + script)
        return str(cmd)

    def assert_no_stored_login(self, configs):
        # loom#3083: every gh call read a per-run config directory the run
        # made and removed, never the operator's stored login.
        dirs = configs.read_text().split()
        self.assertTrue(dirs)
        self.assertNotIn("none", dirs)
        self.assertNotIn(str(self.home / ".config" / "gh"), dirs)
        self.assertEqual([d for d in dirs if Path(d).exists()], [])

    def test_a_lane_with_its_app_settings_writes_as_the_app_and_the_agent_never_sees_the_token(self):
        # loom#1142: lanes opened every pull request as the operator.
        seen_gh = Path(self._tmp.name) / "gh-tokens"
        seen_agent = Path(self._tmp.name) / "agent-tokens"
        seen_configs = Path(self._tmp.name) / "gh-configs"
        self.drop_brief()
        stale = self.loom / "run" / "codex-gh.KILLED"
        stale.mkdir(parents=True)
        (stale / "hosts.yml").write_text("oauth_token: ghs_old\n")
        self.run_lane(LOOM_GITHUB_APP_ID="124",
                      # Installation tokens carry dots and dashes (2026-10-20: 383
                      # characters, ghs_ then a JWT-like body).
                      LOOM_APP_TOKEN_CMD=self.app_token_cmd("echo ghs_lanes.tok-en"),
                      GITHUB_TOKEN="ghp_personal", FAKE_GH_TOKENS=str(seen_gh),
                      FAKE_GH_CONFIGS=str(seen_configs), FAKE_AGENT_ENV=str(seen_agent))
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.calls())
        self.assertEqual(set(seen_gh.read_text().split()), {"ghs_lanes.tok-en"})
        self.assert_no_stored_login(seen_configs)
        # No token in its environment, nor the App's settings to mint one, nor
        # git's helper to borrow one.
        agent_env = seen_agent.read_text().splitlines()
        self.assertEqual(agent_env[:3], ["none", "none", "none"])
        # loom#665: its gh reads the minted App token, never the operator's,
        # from a per-run config directory the runner removes after the agent.
        store = Path(agent_env[3])
        self.assertEqual(store.parent, self.loom / "run")
        self.assertTrue(store.name.startswith("codex-gh."), store)
        self.assertIn("oauth_token: ghs_lanes.tok-en ", agent_env[4])
        self.assertNotIn("ghp_personal", agent_env[4])
        self.assertFalse(store.exists())
        self.assertFalse(stale.exists())
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertNotIn("ghs_lanes.tok-en", log)

    def test_a_lane_without_app_settings_calls_no_github_and_runs_no_agent(self):
        # loom#3083: with no App, gh fell back to the operator's stored login.
        self.drop_brief()
        result = self.run_lane(LOOM_GITHUB_APP_ID="", GITHUB_TOKEN="ghp_personal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in self.calls() if c.startswith(("gh ", "codex "))], [])
        line = self.failure_line()
        self.assertTrue(line.startswith("[transient] "), line)
        self.assertIn("could not mint the lane's GitHub App token", line)

    def test_a_lane_with_an_ambient_gh_token_stops_before_any_brief(self):
        self.drop_brief()
        result = self.run_lane(GH_TOKEN="ghp_personal")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ambient GH_TOKEN", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.inbox / "T042-fix-the-thing.md").exists())

    def test_a_lane_with_a_stored_gh_login_stops_before_any_brief(self):
        config = Path(self._tmp.name) / "gh-config"
        config.mkdir()
        (config / "hosts.yml").write_text("github.com:\n    user: person\n")
        self.drop_brief()
        result = self.run_lane(GH_CONFIG_DIR=str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not an empty directory", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_the_brief_says_not_to_poll_and_the_run_reports_its_gh_calls(self):
        # loom#665: agents polled their own pull requests hundreds of times.
        self.drop_brief()
        self.run_lane(FAKE_AGENT_SAYS="$ gh pr checks 7\nrunning gh api rate_limit\nno ghost here")
        self.assertIn("Do not poll pull request checks or reviews", self.log.read_text())
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertRegex(log, r"T042-fix-the-thing agent gh calls: 2\n")

    def test_a_failed_run_reports_its_gh_calls_too(self):
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="gh pr view 7", FAKE_EXIT="3")
        log = (self.loom / "logs" / "codex" / "T042-fix-the-thing.log").read_text()
        self.assertIn("agent gh calls: 1", log)

    def test_agent_launch_chain_stops_when_the_tree_cannot_be_entered(self):
        # The agent must never start outside its tree with the runner's token.
        source = RUNNER.read_text()
        self.assertRegex(
            source,
            r'cd "\$TREE" && unset GH_TOKEN GITHUB_TOKEN LOOM_GITHUB_TOKEN "\$\{!LOOM_GITHUB_APP_@\}" '
            r'"\$\{!GIT_CONFIG_@\}" &&\s*export GH_CONFIG_DIR="\$AGENT_GH_CONFIG" && '
            r'github_auth_agent_path &&\s*'
            r'run_agent_with_decision "\$RUN_BRIEF"',
        )

    def test_a_lane_whose_app_token_cannot_be_minted_posts_nothing_as_anyone(self):
        self.drop_brief()
        # A mint that answers with a personal token minted no App token.
        self.run_lane(LOOM_GITHUB_APP_ID="124",
                      LOOM_APP_TOKEN_CMD=self.app_token_cmd("echo ghp_personal"),
                      GITHUB_TOKEN="ghp_personal")
        self.assertEqual([c for c in self.calls() if c.startswith(("gh ", "codex "))], [])
        line = self.failure_line()
        self.assertTrue(line.startswith("[transient] "), line)
        self.assertIn("could not mint the lane's GitHub App token", line)

    def test_a_lane_rests_after_three_transient_failures_in_a_row(self):
        # zen, 2026-10-19: a free model answered "Unexpected server error" to
        # every run, and the lane kept claiming tickets for hours.
        for n in range(3):
            name = "T04%d-run" % n
            self.drop_brief(name + ".md", BRIEF.replace("T042-fix-the-thing", name))
            self.run_lane(FAKE_AGENT="say", FAKE_OUT="UnknownError: Unexpected server error",
                          FAKE_EXIT="1")
            beat = self.beat()
            self.assertEqual(beat["available"], n < 2, (n, beat))
        self.assertIn("3 transient failures in a row", beat["reason"])
        self.assertTrue(beat["reason"].startswith("limit: "))
        self.assertGreater(beat["retry_at"], int(time.time()) + 1700)
        # Resting: the next pass runs no agent.
        self.drop_brief("T049-next.md", BRIEF.replace("T042-fix-the-thing", "T049-next"))
        self.log.write_text("")
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="ok")
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.beat()["available"])

    def test_a_model_the_cli_no_longer_offers_rests_the_lane_for_an_hour(self):
        # openrouter, 2026-10-20: models.dev marked the lane's free model
        # deprecated, opencode dropped it and printed only "UnknownError:
        # Unexpected server error", and every run failed transient while the
        # lane rested 30 minutes at a time and claimed again.
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_EXIT="1", FAKE_OUT=(
            'level=ERROR message=failed error="ProviderModelNotFoundError: Model not found: '
            'openrouter/vendor/gone:free."\nError: {"name": "UnknownError"}'))
        self.assertTrue(self.failure_line().startswith("[limit] "), self.failure_line())
        self.assertIn("not found by the agent CLI", self.failure_line())
        beat = self.beat()
        self.assertFalse(beat["available"])
        self.assertGreater(beat["retry_at"], int(time.time()) + 3500)
        self.assertLessEqual(beat["retry_at"], int(time.time()) + 3600)

    GONE = "opencode/gone-free"

    def hold_gone_model(self, lane="zen", retry_at=None):
        # The beat a model-gone failure left, its hour now over.
        retry_at = int(time.time()) - 60 if retry_at is None else retry_at
        (self.loom / "state" / "usage").mkdir(parents=True, exist_ok=True)
        (self.loom / "state" / "usage" / (lane + ".json")).write_text(json.dumps({
            "lane": lane, "at": retry_at - 3600, "available": False, "retry_at": retry_at,
            "reason": "limit: model %s not found by the agent CLI; lane waits until x" % self.GONE,
            "limited_models": {}}))

    def models_calls(self):
        return [c for c in self.calls() if c.startswith("opencode models")]

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_lifted_model_gone_hold_stays_while_the_cli_does_not_list_the_model(self):
        self.hold_gone_model()
        before = int(time.time())
        result = self.run_lane("zen", FAKE_MODELS="opencode/other-free")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.models_calls(), ["opencode models opencode"])
        beat = self.beat("zen")
        self.assertFalse(beat["available"])
        self.assertIn("model %s not found by the agent CLI; lane waits until" % self.GONE, beat["reason"])
        self.assertTrue(before + 3500 <= beat["retry_at"] <= int(time.time()) + 3600, beat)

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_model_gone_hold_for_a_model_the_lane_no_longer_runs_is_dropped(self):
        # 2026-10-23: zen moved off minimax-m3.1-flash-free, which had left the
        # catalogue, and the hold for it would have stood an hour at a time.
        self.hold_gone_model()
        result = self.run_lane("zen", LOOM_ZEN_MODEL="opencode/other-free", FAKE_MODELS="opencode/other-free")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.models_calls(), [])
        self.assertNotIn(self.GONE, self.beat("zen")["reason"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_go_limit_hold_on_a_free_slot_is_dropped(self):
        # 2026-10-23: the Beam Free slots kept a monthly hold Kimi had taken.
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        until = int(time.time()) + 5 * 86400
        for slot in ("opencode-go-2", "opencode-go-3"):
            (usage / (slot + ".provider-limit.json")).write_text(json.dumps(
                {"at": int(time.time()), "limit_name": "monthly", "retry_after": str(until)}) + "\n")
            (usage / (slot + ".json")).write_text(json.dumps({
                "lane": slot, "at": int(time.time()), "available": False, "retry_at": until,
                "reason": "limit: the provider's monthly limit (429 GoUsageLimitError); unavailable until x",
                "limited_models": {}}))
        env = dict(LOOM_OPENCODE_GO_KEY_SSM="/k/go", FAKE_SECRET__k_go="fake-go-key",
                   LOOM_OPENCODE_GO_MODEL="opencode-go/beam-free",
                   LOOM_OPENCODE_GO_3_MODEL="opencode-go/deepseek-v4.1-flash")
        result = self.run_lane("opencode-go-2", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dropping its Go limit hold", result.stderr)
        self.assertNotIn("GoUsageLimitError", self.beat("opencode-go-2")["reason"])
        self.assertFalse((usage / "opencode-go-2.provider-limit.json").exists())
        # A paid slot keeps the hold.
        self.run_lane("opencode-go-3", **env)
        self.assertIn("GoUsageLimitError", self.beat("opencode-go-3")["reason"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_lifted_model_gone_hold_clears_when_the_cli_lists_the_model(self):
        self.hold_gone_model()
        result = self.run_lane("zen", FAKE_MODELS="opencode/other-free\n%s" % self.GONE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.models_calls(), ["opencode models opencode"])
        self.assertTrue(self.beat("zen")["available"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_model_list_that_fails_does_not_hold_the_lane(self):
        for env in ({"FAKE_MODELS_EXIT": "1"}, {"FAKE_MODELS_EXIT": "1", "FAKE_MODELS": "boom"},
                    {}):
            with self.subTest(env=env):
                self.hold_gone_model()
                self.log.write_text("")
                self.run_lane("zen", **env)
                self.assertEqual(len(self.models_calls()), 1)
                self.assertTrue(self.beat("zen")["available"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "API lanes run under macOS sandbox-exec")
    def test_a_model_gone_hold_still_running_asks_the_cli_nothing(self):
        self.hold_gone_model(retry_at=int(time.time()) + 1800)
        self.run_lane("zen", FAKE_MODELS="opencode/other-free")
        self.assertEqual(self.models_calls(), [])
        self.assertFalse(self.beat("zen")["available"])

    def test_a_lane_whose_cli_has_no_model_list_claims_when_the_hold_lifts(self):
        self.hold_gone_model(lane="codex")
        self.run_lane("codex", FAKE_MODELS="opencode/other-free")
        self.assertEqual(self.models_calls(), [])
        self.assertTrue(self.beat("codex")["available"])

    def test_a_lane_with_no_transient_count_writes_nothing_to_its_service_log(self):
        # 2026-10-20: every pass read the missing count file with the stderr
        # redirect after the input one, so bash printed "No such file or
        # directory" first; each lane's service log held about 1000 such lines.
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_OUT="ok")
        self.assertNotIn(".transient", result.stderr)
        self.assertNotIn(".transient", result.stdout)

    def test_a_run_that_is_not_transient_clears_the_transient_count(self):
        for n, (out, status) in enumerate((("Unexpected server error", "1"),
                                           ("Unexpected server error", "1"),
                                           ("Rate limit hit. Please try again in 1 minutes.", "1"),
                                           ("Unexpected server error", "1"))):
            name = "T05%d-run" % n
            self.drop_brief(name + ".md", BRIEF.replace("T042-fix-the-thing", name))
            for f in (self.loom / "state" / "usage").glob("codex.json"):
                f.unlink()
            self.run_lane(FAKE_AGENT="say", FAKE_OUT=out, FAKE_EXIT=status)
        self.assertNotIn("transient failures in a row", self.beat().get("reason", ""))

    def test_an_expired_key_on_a_lane_that_reads_no_key_is_auth_but_not_a_hold(self):
        # codex keeps its sign-in in the CLI's own file: there is no parameter
        # whose value the operator could change, so the lane is not held for
        # good, and the operator still gets the ask naming what to renew.
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="Invalid API key - please run /login")
        self.assertTrue(self.failure_line().startswith("[auth] "), self.failure_line())
        self.assertTrue(self.beat()["available"])
        ask = [c for c in self.calls() if c.startswith("gh issue create")]
        self.assertEqual(len(ask), 1, self.calls())
        self.assertIn("--label needs:human", ask[0])
        self.assertIn("renew the codex lane sign-in", ask[0])

    def test_a_cli_sign_in_that_timed_out_is_auth_not_transient(self):
        # agy's sign-in lapsed: every run waited for a browser login, timed
        # out and was classed transient, so the lane failed five runs in two
        # hours and nobody was asked to sign it in again (2026-10-24).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            "Waiting for authentication (timeout 60s)...\n"
            "Or, paste the authorization code here and press Enter:\n"
            "Error: authentication timed out.\n"
            "error: authentication failed or timed out"))
        self.assertTrue(self.failure_line().startswith("[auth] "), self.failure_line())
        ask = [c for c in self.calls() if c.startswith("gh issue create")]
        self.assertEqual(len(ask), 1, self.calls())

    def test_a_lapsed_sign_in_asks_for_the_sign_in_and_never_holds_on_the_key(self):
        # agy names an SSM parameter (the lane user's password), so its lapsed
        # CLI sign-in was read as an expired key: the ask said to renew that
        # parameter, and the lane was held until a value that has nothing to
        # do with the sign-in changed (2026-10-24).
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            "Waiting for authentication (timeout 60s)...\n"
            "Error: authentication timed out.\n"
            "error: authentication failed or timed out"),
            LOOM_CODEX_KEY_SSM="/k/lane-password", FAKE_SECRET__k_lane_password="pw")
        line = self.failure_line()
        self.assertTrue(line.startswith("[auth] "), line)
        self.assertIn("sign in the codex lane CLI again", line)
        self.assertNotIn("/k/lane-password", line)
        ask = [c for c in self.calls() if c.startswith("gh issue create")]
        self.assertEqual(len(ask), 1, self.calls())
        self.assertIn("sign in the codex lane CLI again", ask[0])
        self.assertNotIn("/k/lane-password", ask[0])

    def test_a_lapsed_sign_in_rests_the_lane_instead_of_claiming_again(self):
        # agy, 2026-10-24: after its sign-in lapsed the lane stayed available
        # and claimed six tickets in two hours, each run waiting out the
        # sign-in timeout and failing auth.
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="error: authentication failed or timed out")
        beat = self.beat()
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: sign-in lapsed"), beat["reason"])
        self.assertGreater(beat["retry_at"], int(time.time()) + 3500)
        # Resting: the next pass runs no agent and asks nothing again.
        self.drop_brief("T049-next.md", BRIEF.replace("T042-fix-the-thing", "T049-next"))
        self.log.write_text("")
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="ok")
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.beat()["available"])
        self.assertTrue((self.inbox / "T049-next.md").exists())

    # A slot the operator holds (LOOM_<SLOT>_HELD): deployed and beating, it
    # takes no ticket until the setting is cleared.
    HELD_WHY = "held: LOOM_CODEX_2_HELD is set; the slot takes no tickets until it is cleared"

    def slot_brief(self, slot, name="T042-fix-the-thing"):
        inbox = self.loom / "briefs" / slot
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / (name + ".md")).write_text(BRIEF.replace("T042-fix-the-thing", name))
        return inbox

    def assert_ran(self, slot, inbox, name="T042-fix-the-thing"):
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()), (slot, self.calls()))
        self.assertTrue((inbox / "done" / (name + ".md")).exists(), slot)
        self.assertNotEqual(self.beat(slot).get("state"), "parked", self.beat(slot))

    def test_a_held_slot_beats_held_every_pass_and_runs_nothing(self):
        inbox = self.slot_brief("codex-2")
        for _ in range(2):
            (self.loom / "state" / "usage" / "codex-2.json").unlink(missing_ok=True)
            result = self.run_lane("codex-2", LOOM_CODEX_2_HELD="1")
            self.assertEqual(result.returncode, 0, result.stderr)
            beat = self.beat("codex-2")
            self.assertIs(beat["available"], False)
            self.assertEqual(beat["reason"], self.HELD_WHY)
            self.assertNotIn("retry_at", beat)
            self.assertEqual((beat["state"], beat["state_reason"]),
                             ("parked", "Held by the operator (LOOM_<SLOT>_HELD)"))
        self.assertEqual(self.calls(), [])
        # The brief waits where it is: neither run nor parked.
        self.assertTrue((inbox / "T042-fix-the-thing.md").exists())
        self.assertEqual(list((inbox / "done").iterdir()), [])
        self.assertEqual(list((inbox / "failed").iterdir()), [])

    def _slot_held_seam(self, slot, value):
        """Evaluate slot_held directly via source_functions."""
        funcs = self.source_functions("setting_var", "slot_held")
        script = funcs + 'SLOT="$1"; SLOT_HELD_WHY=""\nif slot_held; then printf "HELD:%s\\n" "$SLOT_HELD_WHY"; else printf "FREE\\n"; fi\n'
        env = {"PATH": os.environ["PATH"], "LOOM_CODEX_2_HELD": value}
        res = subprocess.run(["bash", "-c", script, "bash", slot], env=env,
                             capture_output=True, text=True, check=True)
        return res.stdout.strip()

    def test_a_cleared_hold_runs_the_slot_as_before(self):
        for value in ("", "0", "false", "No", "OFF"):
            with self.subTest(value=value):
                self.assertEqual(self._slot_held_seam("codex-2", value), "FREE")
        inbox = self.slot_brief("codex-2", "T044-run")
        self.log.write_text("")
        self.run_lane("codex-2", LOOM_CODEX_2_HELD="OFF")
        self.assert_ran("codex-2", inbox, "T044-run")

    def test_a_mistyped_hold_value_holds_rather_than_releases(self):
        for value in ("1", "true", "yes", "flase", " 0", "of", "0 "):
            with self.subTest(value=value):
                self.assertEqual(self._slot_held_seam("codex-2", value), "HELD:" + self.HELD_WHY)
        self.slot_brief("codex-2")
        self.run_lane("codex-2", LOOM_CODEX_2_HELD="flase")
        self.assertEqual(self.beat("codex-2")["reason"], self.HELD_WHY)
        self.assertEqual(self.calls(), [])

    def test_a_hold_binds_only_its_own_slot(self):
        # One slot's hold holds no other slot of the lane (as claude-2's must
        # not hold claude), and the lane-wide name is the first slot's own
        # setting, never a fallback for the others.
        inbox = self.slot_brief("codex")
        self.run_lane("codex", LOOM_CODEX_2_HELD="1")
        self.assert_ran("codex", inbox)
        self.log.write_text("")
        inbox = self.slot_brief("codex-2", "T044-other")
        self.run_lane("codex-2", LOOM_CODEX_HELD="1")
        self.assert_ran("codex-2", inbox, "T044-other")
        self.log.write_text("")
        self.slot_brief("codex", "T043-next")
        self.run_lane("codex", LOOM_CODEX_HELD="1")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.beat("codex")["reason"],
                         "held: LOOM_CODEX_HELD is set; the slot takes no tickets until it is cleared")

    def test_the_agy_sign_in_ask_names_the_lane_user_and_the_command(self):
        # 2026-10-24: the ask said only "sign in the agy lane CLI again"; the
        # operator signed in as themselves, which never reaches the lane user's
        # own sign-in, and asked what was wanted.
        script = ('FACTORY_REPO=quadseven/loom KEY_ASK_MARKER="<!-- loom:key-ask v1 -->"\n'
                  'KEY_REPEAT_MARKER="<!-- loom:key-repeat v1 -->"\n'
                  'LANE=agy SLOT=agy LOG=/dev/null NET_TIMEOUT=30 LOOM_ROOT="%s"\n'
                  'AGY_USER=loom AGY_HOME=/opt/lane AGY_BIN=/opt/lane/.local/bin/agy\n' % RUNNER.parent.parent
                  + WRITE_CHECK + self.source_functions("public_write_ok", "signed", "open_issue", "upsert_sticky_comment",
                                         "file_ask", "ask_sign_in") +
                  'ask_sign_in "sign-in lapsed: sign in the agy lane CLI again"\n')
        result = subprocess.run(["bash", "-c", script, "bash"], env=self.lane_env(),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([c for c in self.calls() if c.startswith("gh issue create")]), 1)
        body = Path(f"{self.body}.issue").read_text()
        self.assertIn("macOS user loom", body)
        self.assertIn("sudo -u loom -H ~loom/.local/bin/agy", body)
        self.assertNotIn("/opt/lane", body)

    def write_check_run(self, body, **env):
        """Run the runner's own ask and sticky comment writers in a script
        that ends with body, against the fake gh and the fake aws. The lane
        log is returned with the result."""
        log = self.home / "write-check.log"
        log.write_text("")
        script = ('FACTORY_REPO=quadseven/loom KEY_ASK_MARKER="<!-- loom:key-ask v1 -->"\n'
                  'KEY_REPEAT_MARKER="<!-- loom:key-repeat v1 -->"\n'
                  'SLOT=codex LOG="%s" NET_TIMEOUT=30 LOOM_ROOT="%s"\n' % (log, RUNNER.parent.parent)
                  + WRITE_CHECK
                  + self.source_functions("public_write_ok", "signed", "sign_tail", "open_issue",
                                          "upsert_sticky_comment", "settle_ask", "file_ask")
                  + body)
        result = subprocess.run(["bash", "-c", script, "bash"], env=self.lane_env(**env),
                                capture_output=True, text=True)
        return result, log.read_text()

    def posted_comment_calls(self):
        return [c for c in self.calls()
                if c.startswith("gh api -X") or c.startswith("gh issue comment")]

    def test_a_sticky_comment_holding_a_deny_listed_term_is_never_posted(self):
        # loom#3845: the runner's sticky comments (fix rounds, incident and
        # ask counts, plan notes, the parked outcome) went to GitHub with no
        # write-time check. The check refuses before any write and its line
        # in the lane log names the rule, never the term.
        result, log = self.write_check_run(
            'printf "Seen beside %s again.\\n" "$TERM_SEEN" |\n'
            '  upsert_sticky_comment quadseven/loom 7 "<!-- m -->" repeat '
            '--headline "Still failing" --items-label "Lanes seen" --item codex\n'
            'echo "rc=$?"\n',
            TERM_SEEN=DENY_TERM)
        self.assertIn("rc=1", result.stdout, result.stderr)
        self.assertEqual(self.sticky_bodies(), [])
        self.assertEqual(self.posted_comment_calls(), [])
        self.assertIn("deny-listed identifier", log)
        self.assertIn("nothing was posted", log)
        self.assertNotIn(DENY_TERM, log)

    def test_a_clean_sticky_comment_is_posted_after_the_check(self):
        result, _ = self.write_check_run(
            'printf "Seen again.\\n" | upsert_sticky_comment quadseven/loom 7 "<!-- m -->" repeat '
            '--headline "Still failing" --items-label "Lanes seen" --item codex\n'
            'echo "rc=$?"\n')
        self.assertIn("rc=0", result.stdout, result.stderr)
        [note] = self.sticky_bodies()
        self.assertIn("Still failing: 1 time", note)

    def test_an_unreadable_deny_list_posts_no_sticky_comment_to_a_public_target(self):
        # A check that cannot run refuses, as leak_scan does.
        result, log = self.write_check_run(
            'printf "Seen again.\\n" | upsert_sticky_comment quadseven/loom 7 "<!-- m -->" repeat '
            '--headline "Still failing" --items-label "Lanes seen" --item codex\n'
            'echo "rc=$?"\n',
            **{DENY_SECRET: ""})
        self.assertIn("rc=1", result.stdout, result.stderr)
        self.assertEqual(self.sticky_bodies(), [])
        self.assertIn("could not check the text", log)

    def test_a_private_ticket_repo_is_not_held_by_the_check(self):
        # The bus guard skips a private target; so does the runner, for the
        # ticket's own repo once it is known to be private.
        result, _ = self.write_check_run(
            'REPO=example/private-repo REPO_PRIVATE=true\n'
            'printf "Seen again.\\n" | upsert_sticky_comment example/private-repo 7 "<!-- m -->" '
            'repeat --headline "Still failing" --items-label "Lanes seen" --item codex\n'
            'echo "rc=$?"\n',
            **{DENY_SECRET: ""})
        self.assertIn("rc=0", result.stdout, result.stderr)
        self.assertEqual(len(self.sticky_bodies()), 1)

    def test_an_ask_whose_title_holds_a_deny_listed_term_is_never_filed(self):
        result, log = self.write_check_run(
            'file_ask "Lane $TERM_SEEN sign-in lapsed" "$KEY_ASK_MARKER body" "Sign-in failed again"\n',
            TERM_SEEN=DENY_TERM)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("gh issue create")], self.calls())
        self.assertIn("refused: the title holds a deny-listed identifier", log)
        self.assertIn("needs:human ask not filed", log)
        self.assertNotIn(DENY_TERM, log)

    def test_a_clean_ask_is_filed_after_the_check(self):
        result, _ = self.write_check_run(
            'file_ask "Lane codex sign-in lapsed" "$KEY_ASK_MARKER body" "Sign-in failed again"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([c for c in self.calls() if c.startswith("gh issue create")]), 1)

    def test_a_daily_allowance_with_no_reset_time_holds_the_lane_until_midnight_utc(self):
        # Retried every hour, a spent daily allowance failed a run each time.
        self.drop_brief()
        before = int(time.time())
        self.run_lane(FAKE_AGENT="say", FAKE_OUT=(
            'Too Many Requests: {"errors":[{"message":"AiError: you have used up your '
            'daily free allocation of 10,000 neurons","code":4006}]}'))
        after = int(time.time())
        self.assertTrue(self.failure_line().startswith("[limit] "), self.failure_line())
        beat = self.beat()
        self.assertFalse(beat["available"])
        # Within a minute of midnight the 60 second floor in agent_cli.sh wins.
        self.assertIn(beat["retry_at"], {max(t - t % 86400 + 86400, t + 60)
                                         for t in range(before, after + 1)})

    def test_a_limit_holds_the_lane_unavailable_until_the_providers_reset(self):
        reset = int(time.time()) + 7200
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="Claude AI usage limit reached|%d" % reset)
        self.assertIn("provider limit reached", self.failure_line())
        beat = self.beat()
        self.assertFalse(beat["available"])
        self.assertEqual(beat["retry_at"], reset)
        # Later passes take no brief and read no key until the reset.
        self.drop_brief("T043-next.md", BRIEF.replace("T042-fix-the-thing", "T043-next"))
        self.log.write_text("")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.inbox / "T043-next.md").exists())
        self.assertFalse(self.beat()["available"])
        self.assertEqual(self.beat()["retry_at"], reset)

    def test_a_limit_without_a_reset_waits_an_hour(self):
        before = int(time.time())
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="Error: 429 Too Many Requests")
        self.assertTrue(before + 3600 <= self.beat()["retry_at"] <= int(time.time()) + 3600)

    def test_a_limit_with_a_retry_after_waits_that_long(self):
        before = int(time.time())
        self.drop_brief()
        self.run_lane(FAKE_AGENT="say", FAKE_OUT="status 429: retry after 120 seconds")
        self.assertTrue(before + 120 <= self.beat()["retry_at"] <= int(time.time()) + 120)

    def test_a_retry_after_header_uses_all_duration_digits(self):
        before = int(time.time())
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_OUT="HTTP 429: Retry-After: 740")
        self.assertEqual(result.returncode, 0, result.stderr)
        retry_at = self.beat()["retry_at"]
        self.assertGreaterEqual(retry_at, before + 740)
        self.assertLessEqual(retry_at, int(time.time()) + 740)

    def test_a_lane_takes_work_again_once_its_retry_time_passed(self):
        usage = self.loom / "state" / "usage"
        usage.mkdir(parents=True)
        (usage / "codex.json").write_text(json.dumps(
            {"lane": "codex", "at": 1, "available": False, "reason": "limit",
             "retry_at": int(time.time()) - 5}))
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.beat()["available"])
        self.assertNotIn("retry_at", self.beat())

    def test_a_finished_run_that_mentions_rate_limits_still_opens_its_pr(self):
        self.drop_brief()
        result = self.run_lane(FAKE_AGENT="say", FAKE_EDIT="1", FAKE_EXIT="0",
                               FAKE_OUT="Added a rate limit and a quota check; HTTP 429 now.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        self.assertTrue(self.beat()["available"])

    def test_a_refusal_by_a_guard_is_a_work_failure(self):
        self.drop_brief(text=BRIEF.replace("Repo: example/repo", "Repo: stranger/repo"))
        self.run_lane()
        self.assertTrue(self.failure_line().startswith("[work] owner stranger"))

    def test_brief_aimed_at_a_non_loom_branch_is_refused_before_running(self):
        self.drop_brief(text=BRIEF.replace("Branch: loom/T042-fix-the-thing", "Branch: hotfix"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_brief_for_a_repo_outside_the_allowed_owners_is_refused(self):
        # The agent trusts the cloned repo's own config, so only clone repos
        # the operator owns.
        self.drop_brief(text=BRIEF.replace("Repo: example/repo", "Repo: stranger/repo"))
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_an_empty_owner_list_refuses_every_brief(self):
        self.drop_brief()
        result = self.run_lane(LOOM_REPO_OWNERS="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_a_hung_gh_call_leaves_the_brief_for_the_next_pass(self):
        self.drop_brief()
        result = self.run_lane(FAKE_GH_HANG="1", LOOM_NET_TIMEOUT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertTrue((self.inbox / "T042-fix-the-thing.md").exists())

    def test_claude_lane_finds_the_cli_in_local_bin_under_a_bare_path(self):
        # launchd's PATH has no ~/.local/bin, where the official CLI installs.
        self.write_tool(self.home / ".local" / "bin" / "claude", FAKE_AGENT)
        inbox = self.loom / "briefs" / "claude"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: claude"))
        result = self.run_lane("claude", PATH=f"{self.bin}:/usr/bin:/bin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("claude ") for c in self.calls()), result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)

    # loom#3660: a claude slot keeps to a share of its weekly allowance.
    def run_capped_claude(self, slot, percent, resets_in, **env):
        self.write_tool(self.bin / "claude", FAKE_AGENT)
        inbox = self.loom / "briefs" / slot
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: claude"))
        usage_dir = self.loom / "state" / "usage"
        usage_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        if percent is not None:
            (usage_dir / (slot + ".meter.json")).write_text(json.dumps({
                "at": now, "source": "Claude CLI", "windows": [
                    {"window": "weekly", "window_minutes": 10080, "unit": "percent",
                     "used_pct": percent, "resets_at": now + resets_in, "at": now}]}))
        result = self.run_lane(slot, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        beat = json.loads((usage_dir / (slot + ".json")).read_text())
        ran = any(c.startswith("claude ") for c in self.calls())
        return beat, ran, now

    def test_a_claude_slot_at_its_weekly_stop_holds_until_the_reset(self):
        beat, ran, now = self.run_capped_claude("claude", 94.0, 3 * 3600)
        self.assertFalse(ran)
        self.assertFalse(beat["available"])
        self.assertTrue(beat["reason"].startswith("limit: weekly usage 94% is at its 90% stop"),
                        beat["reason"])
        self.assertAlmostEqual(beat["retry_at"], now + 3 * 3600, delta=5)

    def test_a_claude_slot_ahead_of_its_pace_holds_until_the_pace_catches_up(self):
        beat, ran, now = self.run_capped_claude("claude", 50.0, 6 * 86400)
        self.assertFalse(ran)
        self.assertIn("ahead of its", beat["reason"])
        self.assertGreater(beat["retry_at"], now + 900)
        self.assertLess(beat["retry_at"], now + 6 * 86400)

    def test_a_claude_slot_under_its_pace_runs_and_names_the_verdict(self):
        beat, ran, _ = self.run_capped_claude("claude", 10.0, 86400)
        self.assertTrue(ran)
        self.assertNotIn("limit:", beat.get("reason", ""))

    def test_a_claude_slot_with_no_meter_runs(self):
        _, ran, _ = self.run_capped_claude("claude", None, 0)
        self.assertTrue(ran)

    def test_each_claude_slot_keeps_its_own_stop(self):
        # A second account on claude-2 stops at 60%; the first slot keeps 90%.
        env = {"LOOM_CLAUDE_2_USAGE_STOP": "60"}
        beat, ran, _ = self.run_capped_claude("claude-2", 70.0, 86400, **env)
        self.assertFalse(ran)
        self.assertIn("at its 60% stop", beat["reason"])
        _, ran, _ = self.run_capped_claude("claude", 70.0, 86400, **env)
        self.assertTrue(ran)

    def test_a_recorded_pid_that_is_not_this_lanes_runner_is_left_alone(self):
        # The recorded pid may have been recycled by an unrelated process.
        self.drop_brief()
        lock = self.loom / "run" / "codex.lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text("99999999\n")
        bystander = subprocess.Popen(["sleep", "30"], start_new_session=True)
        (lock / "pgid").write_text(f"{bystander.pid}\n")
        try:
            result = self.run_lane()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(bystander.poll())
            self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        finally:
            bystander.kill()
            bystander.wait()

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_an_agent_orphaned_by_a_killed_runner_is_stopped_by_the_next_pass(self):
        # What a reinstall did: launchd's bootout kills the runner's process
        # group mid-brief, and the agent (under timeout, in a group of its own)
        # lives on. The next pass must stop it before running anything.
        self.drop_brief()
        agent_pid = Path(self._tmp.name) / "agent.pid"
        second = Path(self._tmp.name) / "second-run"
        self.write_tool(self.bin / "real-codex", FAKE_AGENT)
        self.write_tool(self.bin / "codex",
                        "#!/bin/bash\n"
                        f"if [ -e '{second}' ]; then exec \"{self.bin / 'real-codex'}\" \"$@\"; fi\n"
                        f"echo $$ > '{agent_pid}'\n"
                        "exec sleep 30\n")
        runner = subprocess.Popen(["bash", str(RUNNER), "codex"], env=self.lane_env(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        orphan = None
        try:
            for _ in range(100):
                if agent_pid.exists() and agent_pid.read_text().strip():
                    break
                time.sleep(0.1)
            orphan = int(agent_pid.read_text())
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait(timeout=5)
            time.sleep(0.3)
            os.kill(orphan, 0)  # the agent outlived its runner
            second.write_text("")
            result = self.run_lane()
            self.assertEqual(result.returncode, 0, result.stderr)
            with self.assertRaises(ProcessLookupError):
                for _ in range(30):
                    os.kill(orphan, 0)
                    time.sleep(0.1)
            self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        finally:
            if orphan:
                try:
                    os.kill(orphan, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_a_runner_stamps_a_keepalive_through_a_long_run_and_removes_it_after(self):
        # loom#1281: the heartbeat is written between runs, so a run past the
        # station's silence limit read as silent. The stamp is refreshed while
        # the agent runs and goes with the runner.
        self.drop_brief()
        seen = Path(self._tmp.name) / "stamp.seen"
        stamp = self.loom / "state" / "usage" / "codex.alive"
        self.write_tool(self.bin / "real-codex", FAKE_AGENT)
        self.write_tool(self.bin / "codex",
                        "#!/bin/bash\n"
                        "sleep 3\n"
                        f"cp '{stamp}' '{seen}' 2>/dev/null || echo missing > '{seen}'\n"
                        f"exec \"{self.bin / 'real-codex'}\" \"$@\"\n")
        started = int(time.time())
        result = self.run_lane(LOOM_KEEPALIVE_SECONDS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)
        at = int(seen.read_text().strip())  # "missing" fails here: no stamp during the run
        self.assertGreaterEqual(at, started + 2, "the stamp was not refreshed during the run")
        self.assertFalse(stamp.exists())

    def test_a_check_home_left_by_a_killed_runner_goes_with_the_next_pass(self):
        # loom#643: 17 of these, about 300 MB each, filled run/.
        left = self.loom / "run" / "codex-check" / "Library" / "Caches"
        left.mkdir(parents=True)
        (left / "big").write_text("x" * 1000)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.loom / "run" / "codex-check").exists())

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_running_lanes_check_home_is_left_to_it(self):
        self.drop_brief()
        agent_pid = self.hung_agent()
        lock = self.loom / "run" / "codex.lock"
        runner = subprocess.Popen(  # noqa: S603, S607 - fixed runner and slot under test
            ["bash", str(RUNNER), "codex"],  # noqa: S607 - fixed local runner path
            env=self.lane_env(LOOM_WATCHDOG_POLL="1"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            for _ in range(200):
                if (lock / "pid").exists() and agent_pid.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(agent_pid.exists(), "the live runner never started its agent")
            self.assertEqual(int((lock / "pid").read_text()), runner.pid)

            left = self.loom / "run" / "codex-check" / "tmp"
            left.mkdir(parents=True)
            result = self.run_lane()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(left.exists())
        finally:
            session_procs.kill_session(runner.pid)
            runner.wait(timeout=5)

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_watchdog_orphaned_by_a_killed_runner_is_stopped_by_the_next_pass(self):
        # loom#2401: only the agent's group was recorded in the lock, so the
        # watchdog and its tail -f reader outlived a killed runner.
        self.drop_brief()
        agent_pid = Path(self._tmp.name) / "agent.pid"
        second = Path(self._tmp.name) / "second-run"
        self.write_tool(self.bin / "real-codex", FAKE_AGENT)
        self.write_tool(self.bin / "codex",
                        "#!/bin/bash\n"
                        f"if [ -e '{second}' ]; then exec \"{self.bin / 'real-codex'}\" \"$@\"; fi\n"
                        f"echo $$ > '{agent_pid}'\n"
                        "exec sleep 30\n")
        lock = self.loom / "run" / "codex.lock"
        runner = subprocess.Popen(["bash", str(RUNNER), "codex"], env=self.lane_env(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        left = []
        try:
            for _ in range(100):
                if agent_pid.exists() and agent_pid.read_text().strip() and self.watchdog_tails():
                    break
                time.sleep(0.1)
            watchdog_group = int((lock / "watchdog_pgid").read_text())
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait(timeout=5)
            time.sleep(0.3)
            left = self.watchdog_tails()
            self.assertNotEqual(left, [])  # the reader outlived its runner
            os.killpg(watchdog_group, 0)
            second.write_text("")
            result = self.run_lane()
            self.assertEqual(result.returncode, 0, result.stderr)
            for _ in range(30):
                if not self.watchdog_tails():
                    break
                time.sleep(0.1)
            self.assertEqual(self.watchdog_tails(), [])
            with self.assertRaises(ProcessLookupError):
                os.killpg(watchdog_group, 0)
            self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
        finally:
            orphans = list(left)
            if agent_pid.exists() and agent_pid.read_text().strip():
                orphans.append(int(agent_pid.read_text()))
            for pid in orphans:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def hung_agent(self):
        """A codex that records its pid and hangs; returns the pid file."""
        agent_pid = Path(self._tmp.name) / "agent.pid"
        self.write_tool(self.bin / "codex",
                        "#!/bin/bash\n"
                        f"echo $$ > '{agent_pid}'\n"
                        "exec sleep 120\n")
        return agent_pid

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_run_that_times_out_leaves_no_process_of_its_tree(self):
        # loom#2438: a test's timeout killed only the runner, and its agent,
        # the watchdog, its tail -f and its grep lived on for hours.
        self.drop_brief()
        agent_pid = self.hung_agent()
        agent = None
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_lane(timeout=15)
            self.assertTrue(agent_pid.exists(), "the agent never started")
            agent = int(agent_pid.read_text())
            for _ in range(20):
                if not self.alive(agent) and not self.watchdog_tails():
                    break
                time.sleep(0.1)
            self.assertFalse(self.alive(agent), "the agent outlived the timed-out run")
            self.assertEqual(self.watchdog_tails(), [])
        finally:
            for pid in self.watchdog_tails() + ([agent] if agent else []):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_watchdog_ends_itself_once_its_agent_is_gone(self):
        # loom#2438: the watchdog runs in a group of its own and ended only
        # when its runner stopped it, so a runner killed first left it, and its
        # tail -f reader, until a next pass of that lane (in a test, never).
        self.drop_brief()
        agent_pid = self.hung_agent()
        lock = self.loom / "run" / "codex.lock"
        runner = subprocess.Popen(["bash", str(RUNNER), "codex"],
                                  env=self.lane_env(LOOM_WATCHDOG_POLL="1"),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        try:
            for _ in range(200):
                if agent_pid.exists() and agent_pid.read_text().strip() and self.watchdog_tails():
                    break
                time.sleep(0.1)
            self.assertNotEqual(self.watchdog_tails(), [], "the watchdog never started")
            watchdog_group = int((lock / "watchdog_pgid").read_text())
            # The runner and its job-control subshell go first, so nothing is
            # left to stop the watchdog; then its agent goes.
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait(timeout=5)
            os.kill(int(agent_pid.read_text()), signal.SIGKILL)
            for _ in range(60):
                if not self.watchdog_tails():
                    break
                time.sleep(0.1)
            self.assertEqual(self.watchdog_tails(), [])
            with self.assertRaises(ProcessLookupError):
                for _ in range(20):
                    os.killpg(watchdog_group, 0)
                    time.sleep(0.1)
        finally:
            session_procs.kill_session(runner.pid)
            runner.wait(timeout=5)

    def test_stale_lock_without_a_live_group_is_reclaimed(self):
        # A lock written before watchdog_pgid existed still recovers.
        self.drop_brief()
        lock = self.loom / "run" / "codex.lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text("99999999\n")
        (lock / "pgid").write_text("99999999\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_live_unrelated_pid_does_not_hold_the_lane_lock(self):
        self.drop_brief()
        lock = self.loom / "run" / "codex.lock"
        lock.mkdir(parents=True)
        unrelated = subprocess.Popen(["/bin/sleep", "60"])
        (lock / "pid").write_text(f"{unrelated.pid}\n")
        try:
            result = self.run_lane()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())
            self.assertTrue(self.alive(unrelated.pid), "reclaiming the lock killed an unrelated process")
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=5)

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_live_runner_for_this_slot_keeps_the_lane_lock(self):
        self.drop_brief()
        lock = self.loom / "run" / "codex.lock"
        agent_pid = self.hung_agent()
        runner = subprocess.Popen(  # noqa: S603, S607 - fixed runner and slot under test
            ["bash", str(RUNNER), "codex"],  # noqa: S607 - fixed local runner path
            env=self.lane_env(LOOM_WATCHDOG_POLL="1"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            for _ in range(200):
                if (lock / "pid").exists() and agent_pid.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(agent_pid.exists(), "the live runner never started its agent")
            self.assertEqual(int((lock / "pid").read_text()), runner.pid)

            second = self.run_lane()
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertTrue((self.inbox / "T042-fix-the-thing.md").exists())
        finally:
            session_procs.kill_session(runner.pid)
            runner.wait(timeout=5)

    def test_wait_job_gone_counts_a_job_that_vanishes_at_the_last_look_as_gone(self):
        # A fake launchctl that finds the job 50 times, then not.
        fake = self.bin / "launchctl"
        count = Path(self._tmp.name) / "prints"
        fake.write_text("#!/bin/bash\n"
                        f"n=$(cat '{count}' 2>/dev/null || echo 0); n=$((n+1)); echo $n > '{count}'\n"
                        "[ $n -le 50 ]\n")
        fake.chmod(0o755)
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; sleep() { :; }; wait_job_gone gui/1/x', "test", str(INSTALL_LOCK)],
            env={"PATH": f"{self.bin}:/usr/bin:/bin"}, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installer_busy_check_recognizes_a_live_runner_pid(self):
        lock = Path(self._tmp.name) / "lane.lock"
        lock.mkdir()
        (lock / "pid").write_text(f"{os.getpid()}\n")
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; runner_busy "$2"', "test",
             str(INSTALL_LOCK), str(lock)], capture_output=True)
        self.assertEqual(result.returncode, 0)
        (lock / "pid").write_text("99999999\n")
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; runner_busy "$2"', "test",
             str(INSTALL_LOCK), str(lock)], capture_output=True)
        self.assertNotEqual(result.returncode, 0)


    # The validation contract (.loom/validation.conf).

    def test_a_second_brief_reuses_the_green_base_verdict(self):
        contract = ("interpreter: loom-test-python\n"
                    "check: echo base-check-hit\n")
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.write_tool(Path(self._tmp.name) / "pybin" / "loom-test-python",
                        f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        self.contract_repo(contract=contract)
        self.drop_brief()
        first = self.run_contract_lane(interpreter=True)
        self.assertEqual(first.returncode, 0, first.stderr)

        self.drop_brief("T043-fix-the-thing.md", BRIEF.replace("T042", "T043"))
        second = self.run_contract_lane(interpreter=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   "T043-fix-the-thing.validation.jsonl").read_text().splitlines()]
        baseline = next(r for r in records if r["phase"] == "baseline")
        self.assertEqual(baseline["detail"], "cached verdict")
        logs = "\n".join((self.loom / "logs" / "codex" / name).read_text()
                          for name in ("T042-fix-the-thing.log", "T043-fix-the-thing.log"))
        self.assertEqual(logs.count("base-check-hit"), 3)  # two first-run checks, final only on second

    def test_the_red_rerun_guard_reads_the_flag_not_the_verdict_file(self):
        # Elder on PR 2406: the guard read the verdict file a second time, and
        # a hit overwrote BASELINE_EXIT, so a green written by another lane
        # after this lane's fresh red could hide a real red base.
        text = RUNNER.read_text()
        body = re.search(r"^prepare_validation\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        self.assertEqual(body.count("base_verdict_read"), 1, "read once, into cached_verdict")
        self.assertIn('[ "$BASELINE_EXIT" -ne 0 ] && [ "$cached_verdict" -eq 0 ]', body)

    def test_the_interpreter_identity_is_the_resolved_line_not_a_second_run(self):
        # interp is already "path version"; the key must not run it again, or
        # its error text (which names the working directory) splits the key.
        text = RUNNER.read_text()
        line = re.search(r'^\s*interpreter_id=.*$', text, re.M).group(0).strip()
        tmp = Path(self._tmp.name)
        calls = tmp / "interp-calls"
        fake = tmp / "fake-python"
        fake.write_text('#!/bin/sh\necho call >> "%s"\necho "Python 9.9"\n' % calls)
        fake.chmod(0o755)
        script = 'interp="%s Python 9.9"; C_INTERP=python\n%s\nprintf "%%s" "$interpreter_id"\n' % (fake, line)
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=str(tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "%s Python 9.9" % fake)
        self.assertFalse(calls.exists(), "the interpreter was run again for the key")

    def test_base_verdict_key_includes_command_and_interpreter_and_red_expires(self):
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{[^\n]*\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("base_verdict_key", "base_verdict_read", "base_verdict_write"))
        tmp = Path(self._tmp.name)
        script = ("BASE_VERDICT_DIR=\"$1\"\nBASE_VERDICT_TTL_GREEN=86400\n"
                  "BASE_VERDICT_TTL_RED=300\nREPO=example/repo\nC_CHECK=check-one\n"
                  "key=$(base_verdict_key rev-one python-one)\nbase_verdict_write \"$key\" 1\n"
                  "now=$(date +%s)\nbase_verdict_read \"$key\" \"$now\" || exit 10\n"
                  "base_verdict_read \"$key\" $((now + 300)) && exit 11\n"
                  "C_CHECK=check-two; [ \"$(base_verdict_key rev-one python-one)\" != \"$key\" ] || exit 12\n"
                  "C_CHECK=check-one; [ \"$(base_verdict_key rev-one python-two)\" != \"$key\" ] || exit 13\n")
        fakebin = tmp / "fakebin"
        self.write_tool(fakebin / "sha256sum",
                        f'#!{sys.executable}\nimport hashlib, sys\n'
                        'print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest() + "  -")\n')
        result = subprocess.run(["bash", "-c", funcs + script, "test", str(tmp / "verdicts")],
                                env={"PATH": f"{fakebin}:/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_fresh_red_base_verdict_skips_the_second_run_but_still_files(self):
        # A cached red verdict stands in for both runs of a red base check:
        # the next brief on the same base revision files the incident
        # without running the check again (#2355).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        red = ("interpreter: loom-test-python\n"
               "check: echo red-base-hit; exit 2\n")
        self.contract_repo(contract=red)
        self.drop_brief()
        first = self.run_contract_lane()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.lane_log().count("red-base-hit"), 2)
        verdicts = list((self.loom / "state" / "base-verdicts").iterdir())
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0].read_text().split()[1], "2")
        verdicts[0].write_text("%d 2\n" % int(time.time()))  # fresh red verdict

        self.drop_brief("T043-fix-the-thing.md", BRIEF.replace("T042", "T043"))
        second = self.run_contract_lane()
        self.assertEqual(second.returncode, 0, second.stderr)
        log = (self.loom / "logs" / "codex" / "T043-fix-the-thing.log").read_text()
        self.assertEqual(log.count("red-base-hit"), 0)
        self.assertIn("base check reused cached verdict", log)
        self.assertIn("failed: [factory]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("base check exited 2", log)
        self.assertTrue((self.inbox / "failed" / "T043-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))

    def check_uv_prepare(self, repo, files=None, contract_check="check", uv=True, pythons="",
                         installed=()):
        """Run check_uv_prepare alone for repo on a tree holding files, with
        a stand-in uv (on PATH when uv) that logs each call. pythons is
        LOOM_CHECK_PYTHONS (None leaves it unset, for the default baseline);
        installed names directories already under the shared python/.
        Returns the result, the cache it named and the uv calls."""
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{[^\n]*\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("runner_uv", "check_uv_key", "check_uv_prepare"))
        tmp = Path(self._tmp.name)
        tree = tmp / ("tree-" + repo.replace("/", "-"))
        tree.mkdir()
        for name, body in (files or {}).items():
            (tree / name).write_text(body)
        calls = tmp / "uv-calls"
        calls.unlink(missing_ok=True)  # each run reports only its own calls
        fakebin = tmp / "uvbin"
        shared = tmp / "run" / "uv-shared"
        for name in installed:
            (shared / "python" / name).mkdir(parents=True, exist_ok=True)
        # The stand-in also records whether the Python install lock was
        # held while it ran (a second holder cannot take it).
        self.lock_seen = tmp / "python-lock-seen"
        probe = ("import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDONLY)\n"
                 "try:\n    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB); print('free')\n"
                 "except OSError:\n    print('held')\n")
        self.write_tool(fakebin / "uv", (
            '#!/bin/sh\nprintf "%%s|%%s\\n" "$UV_PYTHON_INSTALL_DIR" "$*" >> "%s"\n'
            '"%s" -c "%s" "%s" >> "%s"\n') % (calls, sys.executable, probe.replace('"', '\\"'),
                                           shared / "locks" / "python.lock", self.lock_seen))
        # Not every macOS has timeout in /usr/bin; the runner's own PATH does.
        self.write_tool(fakebin / "timeout", '#!/bin/bash\nshift\nexec "$@"\n')
        env = {"PATH": ("%s:/usr/bin:/bin" % fakebin) if uv else "/usr/bin:/bin",
               "HOME": str(tmp / "nohome"), "LOOM_ROOT": str(RUNNER.parent.parent)}
        if pythons is not None:
            env["LOOM_CHECK_PYTHONS"] = pythons
        script = ('CHECK_UV_DIR="$1" LOG="$2" TREE="$3" REPO="$4" C_CHECK="$5" C_SETUP="" NET_TIMEOUT=30\n'
                  'check_uv_prepare || exit 7\nprintf "%s\\n%s" "$CHECK_UV_CACHE" "$CHECK_UV_LOCK"\n')
        result = subprocess.run(["bash", "-c", funcs + script, "test", str(shared), str(tmp / "lane.log"),
                                 str(tree), repo, contract_check], env=env, capture_output=True, text=True)
        return result, shared, (calls.read_text().splitlines() if calls.exists() else [])

    def test_each_repo_gets_its_own_uv_cache_and_lock(self):
        # loom#3591: one repo's check must never write a cache another
        # repo's check reads.
        one, shared, _ = self.check_uv_prepare("example/repo")
        two, _, _ = self.check_uv_prepare("Example/Other")
        self.assertEqual(one.returncode, 0, one.stderr)
        self.assertEqual(two.returncode, 0, two.stderr)
        self.assertEqual(one.stdout.splitlines(), [str(shared / "repos" / "example_repo" / "cache"),
                                                   str(shared / "locks" / "example_repo.lock")])
        self.assertEqual(two.stdout.splitlines(), [str(shared / "repos" / "example_other" / "cache"),
                                                   str(shared / "locks" / "example_other.lock")])
        self.assertTrue((shared / "repos" / "example_repo" / "cache").is_dir())
        self.assertTrue((shared / "python").is_dir())
        bad, _, _ = self.check_uv_prepare("not a repo")
        self.assertEqual(bad.returncode, 7)

    def test_the_runner_installs_the_pythons_the_tree_asks_for_without_its_config(self):
        # The managed Pythons are installed outside the sandbox, by the
        # runner, from plain version strings only: --no-config keeps a
        # mirror the tree's uv settings name away from them.
        result, shared, calls = self.check_uv_prepare(
            "example/repo", {".python-version": "3.12\n$(touch /tmp/x)\n3.11.4 # pinned\n",
                             "pyproject.toml": 'requires-python = ">=3.10"\n'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.12 3.11.4" % (shared / "python")])
        # One install at a time: the install ran holding the Python lock.
        self.assertEqual(self.lock_seen.read_text().split(), ["held"])
        _, shared, calls = self.check_uv_prepare(
            "example/py", {"pyproject.toml": '[project]\nrequires-python = ">=3.10,<3.13"\n'})
        self.assertEqual(calls[-1], "%s|python install --no-config --no-bin --no-cache >=3.10,<3.13" % (shared / "python"))

    def test_a_tree_that_asks_for_no_python_installs_one_only_for_a_uv_contract(self):
        _, _, calls = self.check_uv_prepare("example/repo", {"pyproject.toml": 'requires-python = "$(id)"\n'})
        self.assertEqual(calls, [])
        _, shared, calls = self.check_uv_prepare("example/uvx", contract_check="uvx ruff check .")
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache" % (shared / "python")])

    def test_a_tree_that_asks_for_no_python_still_gets_the_baseline_pythons(self):
        # loom#3602: a tree that declares no Python but whose check scripts
        # run `uv run --python 3.12` failed every base check once downloads
        # were off. The runner installs the LOOM_CHECK_PYTHONS baseline
        # (default 3.12 3.13 3.14) whatever the contract runs.
        result, shared, calls = self.check_uv_prepare("example/repo", pythons=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.12 3.13 3.14"
                                 % (shared / "python")])
        self.assertEqual(self.lock_seen.read_text().split(), ["held"])
        # The tree's own versions come first, and the baseline is not repeated.
        _, shared, calls = self.check_uv_prepare(
            "example/py", {".python-version": "3.13\n"}, pythons="3.12 3.13")
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.13 3.12"
                                 % (shared / "python")])

    def test_the_pythons_the_contract_names_are_installed(self):
        # A check that runs a subdirectory's tests under `uv run --python
        # 3.9` declares that Python nowhere the tree is read (zippie's
        # bond-agent tests, 2026-11-29): with downloads off every base check
        # exited 2 on "No interpreter found for Python 3.9".
        result, shared, calls = self.check_uv_prepare(
            "example/repo", contract_check=(
                "uvx ruff check . && (cd sub && uv run --with pytest --python 3.9 python -m pytest)"
                " && uvx --python=3.11 ty check && uv run --python $(id) x"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.9 3.11"
                                 % (shared / "python")])
        # At most the first 5 unique versions a contract names.
        _, shared, calls = self.check_uv_prepare(
            "example/many", contract_check=" && ".join(
                "uv run --python 3.%d x" % n for n in (9, 9, 10, 11, 12, 13, 14, 15)))
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.9 3.10 3.11 3.12 3.13"
                                 % (shared / "python")])
        # A named Python already installed is not asked for again.
        _, _, calls = self.check_uv_prepare(
            "example/other", contract_check="uv run --python 3.9 pytest",
            installed=("cpython-3.9.25-linux-x86_64-gnu",))
        self.assertEqual(calls, [])

    def test_a_baseline_python_already_installed_is_not_installed_again(self):
        _, shared, calls = self.check_uv_prepare(
            "example/repo", pythons="3.12 3.13 3.14.1",
            installed=("cpython-3.12.7-macos-aarch64-none", "cpython-3.13.1+freethreaded-linux-x86_64-gnu",
                       "cpython-3.14.10-linux-x86_64-gnu"))
        # 3.12 is there; a free-threaded 3.13 is not 3.13; 3.14.10 is not 3.14.1.
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.13 3.14.1"
                                 % (shared / "python")])
        # Everything present: no install at all, so the common path stays fast.
        _, _, calls = self.check_uv_prepare(
            "example/other", pythons="3.12 3.13",
            installed=("cpython-3.12.7-macos-aarch64-none", "cpython-3.13.1-macos-aarch64-none"))
        self.assertEqual(calls, [])

    def test_a_bad_baseline_entry_is_ignored_and_logged(self):
        result, shared, calls = self.check_uv_prepare("example/repo", pythons="3.12 $(id) >=3.10 3.13")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["%s|python install --no-config --no-bin --no-cache 3.12 3.13"
                                 % (shared / "python")])
        log = (Path(self._tmp.name) / "lane.log").read_text()
        self.assertIn("ignoring LOOM_CHECK_PYTHONS entry", log)
        self.assertIn(">=3.10", log)
        self.assertNotIn("uid=", log)

    def test_a_base_verdict_write_prunes_expired_verdicts_and_keeps_fresh_ones(self):
        text = RUNNER.read_text()
        funcs = re.search(r"^base_verdict_write\(\) \{[^\n]*\n.*?^\}\n", text, re.S | re.M).group(0)
        verdicts = Path(self._tmp.name) / "verdicts"
        verdicts.mkdir()
        old, fresh = verdicts / "old", verdicts / "fresh"
        old.write_text("1 0\n")
        fresh.write_text("%d 0\n" % int(time.time()))
        two_days_ago = time.time() - 2 * 86400
        os.utime(old, (two_days_ago, two_days_ago))
        script = ('BASE_VERDICT_DIR="$1"\nBASE_VERDICT_TTL_GREEN=86400\n'
                  'base_verdict_write new 0 || exit 10\n')
        result = subprocess.run(["bash", "-c", funcs + script, "test", str(verdicts)],
                                env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue((verdicts / "new").exists())

        # A sweep that fails does not fail the write.
        fakebin = Path(self._tmp.name) / "failfind"
        self.write_tool(fakebin / "find", "#!/bin/sh\nexit 1\n")
        result = subprocess.run(["bash", "-c", funcs + script, "test", str(verdicts)],
                                env={"PATH": f"{fakebin}:/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_resolve_factory_incidents_closes_contract_incident(self):
        function = re.search(r"^resolve_factory_incidents\(\) \{\n.*?^\}\n",
                             RUNNER.read_text(), re.S | re.M).group(0)
        tmp = Path(self._tmp.name)
        script = (function +
                  'incident_file() { printf "%s/%s-%s" "$INCIDENT_DIR" '
                  '"$(printf "%s" "$REPO" | tr "/" "_")" "$1"; }\n'
                  'incident_ticket() { printf "a ticket"; }\n'
                  'python3() { return 0; }\ntimeout() { shift; "$@"; }\n'
                  'gh() { printf "gh %s\\n" "$*" >> "$CALLS"; }\n'
                  'mkdir -p "$INCIDENT_DIR"\nprintf "99\\n" > '
                  '"$INCIDENT_DIR/example_repo-contract"\nresolve_factory_incidents\n')
        calls = tmp / "calls"
        calls.touch()
        result = subprocess.run(
            ["bash", "-c", script],
            env={"INCIDENT_DIR": str(tmp / "incidents"), "REPO": "example/repo",
                 "FACTORY_REPO": "quadseven/loom", "LOOM_ROOT": str(tmp),
                 "PWD": str(tmp), "CALLS": str(calls), "LOG": str(self.log)},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh issue close --repo quadseven/loom 99", calls.read_text())
        self.assertFalse((tmp / "incidents" / "example_repo-contract").exists())

    def resolve_without_state_file(self, kinds="", repo_public=True, listed="77", gh_fails=False):
        """Run resolve_factory_incidents on a host with an empty state dir
        (the incident was filed from another machine). Returns the gh calls."""
        text = RUNNER.read_text()
        function = re.search(r"^resolve_factory_incidents\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        shared = re.search(r"^shared_incident_number\(\) \{[^\n]*\n.*?^\}\n", text, re.S | re.M).group(0)
        tmp = Path(self._tmp.name)
        calls = tmp / "calls"
        calls.touch()
        script = (shared + function +
                  'incident_file() { printf "%s/%s-%s" "$INCIDENT_DIR" '
                  '"$(printf "%s" "$REPO" | tr "/" "_")" "$1"; }\n'
                  'incident_ticket() { printf "a ticket"; }\n'
                  'repo_is_public() { [ "$PUBLIC" = 1 ]; }\n'
                  'incident_subject() { repo_is_public && printf "%s" "$REPO"; }\n'
                  'python3() { return 0; }\ntimeout() { shift; "$@"; }\n'
                  'gh() { printf "gh %s TITLE=%s MARKER=%s\n" "$*" "$TITLE" "$MARKER" >> "$CALLS"; '
                  '[ "$1 $2" = "issue list" ] && { [ "$GH_FAILS" = 1 ] && return 1; printf "%s\n" "$LISTED"; }; return 0; }\n'
                  'mkdir -p "$INCIDENT_DIR"\nresolve_factory_incidents ' + kinds + '\n')
        result = subprocess.run(
            ["bash", "-c", script],
            env={"INCIDENT_DIR": str(tmp / "incidents"), "REPO": "example/repo",
                 "FACTORY_REPO": "quadseven/loom", "LOOM_ROOT": str(tmp),
                 "INCIDENT_MARKER": "<!-- loom:factory-incident v1 -->",
                 "PWD": str(tmp), "CALLS": str(calls), "LOG": str(self.log),
                 "PUBLIC": "1" if repo_public else "0", "LISTED": listed,
                 "GH_FAILS": "1" if gh_fails else "0"},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return calls.read_text()

    def test_a_pass_closes_a_base_check_incident_another_host_filed(self):
        calls = self.resolve_without_state_file()
        self.assertIn("gh issue list --repo quadseven/loom --state open", calls)
        self.assertIn("TITLE=Factory incident: example/repo validation base-check", calls)
        self.assertIn("TITLE=Factory incident: example/repo validation contract", calls)
        self.assertIn("MARKER=<!-- loom:factory-incident v1 -->", calls)
        self.assertIn("gh issue close --repo quadseven/loom 77", calls)

    def test_a_pass_with_no_open_incident_on_the_factory_repo_closes_nothing(self):
        calls = self.resolve_without_state_file(listed="")
        self.assertNotIn("gh issue close", calls)

    def test_a_failed_incident_lookup_is_logged_not_read_as_no_incident(self):
        calls = self.resolve_without_state_file(gh_fails=True)
        self.assertNotIn("gh issue close", calls)
        self.assertIn("could not read the open base-check incidents", self.log.read_text())

    def test_a_pass_does_not_close_a_host_bound_environment_incident_it_never_filed(self):
        calls = self.resolve_without_state_file(kinds="environment")
        self.assertNotIn("gh issue", calls)

    def test_a_pass_does_not_look_up_a_private_repo_incident_by_title(self):
        calls = self.resolve_without_state_file(repo_public=False)
        self.assertNotIn("gh issue", calls)

    PROBED_BODY = ("<!-- loom:factory-incident v1 -->\n\nRepo: private repo 0a1b2c3d\n"
                   "Kind: base-check\nTicket: a private repo ticket\n\nwithheld\n")

    def resolve_probe(self, incident="quadseven/loom#55", deliverable="base-check",
                      repo_public=False, listed="", issue=None, kinds="base-check"):
        """Run resolve_factory_incidents for a station probe brief that names
        `incident`, with the factory repo answering `issue` (the probed
        incident's JSON) for it. Returns the gh calls."""
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{[^\n]*\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("shared_incident_number", "probed_incident_number",
                                     "resolve_factory_incidents"))
        if issue is None:
            issue = {"number": 55, "state": "open", "labels": [{"name": "loom:factory"}],
                     "body": self.PROBED_BODY}
        tmp = Path(self._tmp.name)
        calls = tmp / "calls"
        calls.touch()
        brief = tmp / "probe-brief.md"
        brief.write_text("# Brief: x\n\nRepo: example/repo\nDeliverable: %s\n%s\n"
                         % (deliverable, "Incident: %s" % incident if incident else ""))
        (tmp / "issue.json").write_text(json.dumps(issue))
        script = (funcs +
                  'field() { grep -m1 "^$1:" "$2" | cut -d" " -f2-; }\n'
                  'incident_file() { printf "%s/%s-%s" "$INCIDENT_DIR" '
                  '"$(printf "%s" "$REPO" | tr "/" "_")" "$1"; }\n'
                  'incident_ticket() { printf "a ticket"; }\n'
                  'sign_tail() { :; }\nfresh_app_token() { :; }\ntimeout() { shift; "$@"; }\n'
                  'repo_is_public() { [ "$PUBLIC" = 1 ]; }\n'
                  'incident_subject() { repo_is_public && printf "%s" "$REPO"; }\n'
                  'python3() { case "$*" in *bus.shadow*) return 0 ;; esac; command python3 "$@"; }\n'
                  'gh() { printf "gh %s\n" "$*" >> "$CALLS"; case "$1 $2" in\n'
                  '  "issue list") printf "%s\n" "$LISTED" ;;\n'
                  '  "api repos/quadseven/loom/issues/55") cat "$ISSUE" ;;\n'
                  '  "api "*) return 1 ;;\nesac; return 0; }\n'
                  'mkdir -p "$INCIDENT_DIR"\nresolve_factory_incidents ' + kinds + '\n')
        result = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": os.environ["PATH"], "INCIDENT_DIR": str(tmp / "incidents"),
                 "REPO": "example/repo", "FACTORY_REPO": "quadseven/loom", "LOOM_ROOT": str(tmp),
                 "INCIDENT_MARKER": "<!-- loom:factory-incident v1 -->",
                 "PWD": str(tmp), "CALLS": str(calls), "LOG": str(self.log),
                 "PUBLIC": "1" if repo_public else "0", "LISTED": listed,
                 "DELIVERABLE": deliverable, "BRIEF": str(brief), "ISSUE": str(tmp / "issue.json")},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return calls.read_text()

    def test_a_probe_pass_closes_the_old_alias_incident_its_brief_names(self):
        # Filed under a per-host alias before the derived one (loom#3573): no
        # title search finds it, so only the brief's Incident: line can.
        calls = self.resolve_probe()
        self.assertIn("gh api repos/quadseven/loom/issues/55", calls)
        self.assertIn("gh issue close --repo quadseven/loom 55 --comment Cleared:", calls)

    def test_a_public_repo_probe_closes_the_named_incident_and_the_title_match(self):
        body = self.PROBED_BODY.replace("private repo 0a1b2c3d", "example/repo")
        calls = self.resolve_probe(repo_public=True, listed="77",
                                   issue={"number": 55, "state": "open",
                                          "labels": [{"name": "loom:factory"}], "body": body})
        self.assertIn("gh issue close --repo quadseven/loom 77", calls)
        self.assertIn("gh issue close --repo quadseven/loom 55", calls)

    def test_a_probe_does_not_close_a_named_incident_of_another_public_repo(self):
        body = self.PROBED_BODY.replace("private repo 0a1b2c3d", "example/other")
        calls = self.resolve_probe(repo_public=True,
                                   issue={"number": 55, "state": "open",
                                          "labels": [{"name": "loom:factory"}], "body": body})
        self.assertNotIn("gh issue close", calls)

    def test_a_probe_closes_no_named_issue_that_is_not_an_open_base_check_incident(self):
        base = {"number": 55, "state": "open", "labels": [{"name": "loom:factory"}],
                "body": self.PROBED_BODY}
        for issue in ({**base, "state": "closed"},
                      {**base, "labels": []},
                      {**base, "pull_request": {}},
                      {**base, "body": self.PROBED_BODY.replace("Kind: base-check", "Kind: environment")},
                      {**base, "body": self.PROBED_BODY.replace("<!-- loom:factory-incident v1 -->", "")},
                      {**base, "body": "Repo: private repo 0a1b2c3d\nKind: base-check\n"
                                       "<!-- loom:factory-incident v1 -->\nKind: base-check\n"}):
            with self.subTest(issue=issue):
                Path(self._tmp.name, "calls").unlink(missing_ok=True)
                self.assertNotIn("gh issue close", self.resolve_probe(issue=issue))

    def test_only_a_base_check_probe_naming_a_factory_incident_reads_it(self):
        for kwargs in ({"deliverable": ""}, {"incident": "example/repo" "#55"},
                       {"incident": ""}, {"kinds": "environment"}):
            with self.subTest(**kwargs):
                Path(self._tmp.name, "calls").unlink(missing_ok=True)
                calls = self.resolve_probe(**kwargs)
                self.assertNotIn("gh api", calls)
                self.assertNotIn("gh issue close", calls)

    def run_ask_lookup(self, call):
        """Run settle_ask or open_issue with a factory repo holding an open
        issue #5 that carries the ask's exact title. Only when OUTSIDER is 1
        does #5 lack the needs:human label, as an issue anyone can file on a
        public repo would. Returns the gh calls and the script's stdout."""
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("settle_ask", "open_issue"))
        tmp = Path(self._tmp.name)
        calls = tmp / "calls"
        calls.touch()
        script = (funcs +
                  'sign_tail() { :; }\nupsert_sticky_comment() { printf "sticky %s\\n" "$2" >> "$CALLS"; }\n'
                  'python3() { return 0; }\ntimeout() { shift; "$@"; }\n'
                  'gh() { printf "gh %s\\n" "$*" >> "$CALLS"; case "$1 $2" in\n'
                  '  "issue list"|"search issues")\n'
                  '    case " $* " in *" --label needs:human "*) [ "$OUTSIDER" = 1 ] || printf "5\\n" ;;\n'
                  '      *) printf "5\\n" ;; esac ;;\n'
                  'esac; return 0; }\n' + call + '\n')
        result = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": "/usr/bin:/bin", "FACTORY_REPO": "quadseven/loom", "LOOM_ROOT": str(tmp),
                 "PWD": str(tmp), "CALLS": str(calls), "LOG": str(self.log),
                 "KEY_REPEAT_MARKER": "<!-- loom:key-repeat v1 -->", "SLOT": "codex-1",
                 "OUTSIDER": self._outsider},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return calls.read_text(), result.stdout

    def test_an_outsider_issue_with_the_ask_title_does_not_close_the_lane_ask(self):
        self._outsider = "1"
        calls, _ = self.run_ask_lookup('settle_ask "Lane codex sign-in lapsed" 9 "Sign-in failed again"')
        self.assertNotIn("gh issue close", calls)
        self.assertNotIn("sticky 5", calls)

    def test_a_lane_ask_filed_first_still_absorbs_a_later_duplicate(self):
        self._outsider = "0"
        calls, _ = self.run_ask_lookup('settle_ask "Lane codex sign-in lapsed" 9 "Sign-in failed again"')
        self.assertIn("gh issue close --repo quadseven/loom 9", calls)
        self.assertIn("sticky 5", calls)

    def test_an_outsider_issue_with_the_ask_title_is_not_taken_as_the_open_ask(self):
        self._outsider = "1"
        _, out = self.run_ask_lookup('open_issue "Lane codex sign-in lapsed" needs:human')
        self.assertEqual(out.strip(), "")

    def test_an_open_lane_ask_is_found_by_its_title(self):
        self._outsider = "0"
        _, out = self.run_ask_lookup('open_issue "Lane codex sign-in lapsed" needs:human')
        self.assertEqual(out.strip(), "5")

    def contract_repo(self, contract=CONTRACT):
        """Give the remote a submodule pinned behind its tip, the contract
        and check.py. Returns the pinned submodule commit."""
        root = Path(self._tmp.name)
        commit = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm")
        sub = root / "sub-seed"
        git("init", "-q", "-b", "main", str(sub))
        (sub / "value.txt").write_text("v1\n")
        git("add", "value.txt", cwd=sub)
        git(*commit, "v1", cwd=sub)
        pinned = subprocess.run(["git", "rev-parse", "HEAD"], cwd=sub, capture_output=True,
                                text=True, check=True).stdout.strip()
        (sub / "value.txt").write_text("v2\n")
        git(*commit, "v2", "-a", cwd=sub)
        git("clone", "-q", "--bare", str(sub), str(self.remote.parent / "sub.git"))
        work = root / "contract-work"
        git("clone", "-q", str(self.remote), str(work))
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", "../sub.git", "vendor/sub", cwd=work)
        git("checkout", "-q", pinned, cwd=work / "vendor" / "sub")
        (work / ".loom").mkdir()
        (work / ".loom" / "validation.conf").write_text(contract)
        (work / "check.py").write_text(CHECK_PY)
        git("add", "-A", cwd=work)
        git(*commit, "contract", cwd=work)
        git("push", "-q", "origin", "main", cwd=work)
        return pinned

    def run_contract_lane(self, interpreter=True, **env):
        """A codex pass that may clone file:// submodules; with interpreter,
        loom-test-python is on PATH. The name exists on no machine, so the
        test without it does not depend on the host's Pythons (the CI runner
        has a python3.12 on its PATH)."""
        path = self.lane_env()["PATH"]
        if interpreter:
            self.write_tool(Path(self._tmp.name) / "pybin" / "loom-test-python",
                            f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            path = f"{Path(self._tmp.name) / 'pybin'}:{path}"
        return self.run_lane(PATH=path, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.file.allow",
                             GIT_CONFIG_VALUE_0="always", **env)

    def records(self):
        path = self.loom / "logs" / "codex" / "T042-fix-the-thing.validation.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def remote_heads(self):
        return subprocess.run(["git", "ls-remote", "--heads", str(self.remote)],
                              capture_output=True, text=True, check=True).stdout

    def lane_log(self, lane="codex"):
        return (self.loom / "logs" / lane / "T042-fix-the-thing.log").read_text()

    @sandbox_caps.macos_only

    @unittest.skipUnless(shutil.which("sandbox-exec"), "validation runs under macOS sandbox-exec")
    def test_an_unprepared_workspace_is_a_setup_failure_and_the_agent_never_runs(self):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(interpreter=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("setup failed: interpreter loom-test-python is not on PATH", self.lane_log())
        self.assertEqual([(r["phase"], r["ok"]) for r in self.records()], [("prepare", False)])

    def broken_sha256sum(self):
        """A directory whose sha256sum cannot execute, as an x86_64 link does
        on an arm64 host without Rosetta, and the first PATH with it."""
        broken = Path(self._tmp.name) / "intel-bin"
        self.write_tool(broken / "sha256sum", "#!/bin/sh\necho 'Bad CPU type in executable' >&2\nexit 126\n")
        return broken, f"{broken}:{self.lane_env()['PATH']}"

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_lane_resolves_sha256sum_to_one_that_runs(self):
        # 30 runs of one repo's base check failed on the lane machine's
        # x86_64 Homebrew sha256sum, though that repo's main was green.
        broken, path = self.broken_sha256sum()
        self.drop_brief()
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING +
                        'log="$FAKE_LOG"\n'
                        'echo "tool $(command -v sha256sum)" >> "$log"\n'
                        "echo \"digest $(printf abc | sha256sum)\" >> \"$log\"\n"
                        'echo "path $PATH" >> "$log"\n')
        self.run_lane(PATH=path)
        seen = dict(line.split(" ", 1) for line in self.calls()
                    if line.startswith(("tool ", "digest ", "path ")))
        tool, digest, lane_path = seen["tool"], seen["digest"], seen["path"]
        self.assertNotEqual(tool, str(broken / "sha256sum"))
        self.assertTrue(digest.startswith(hashlib.sha256(b"abc").hexdigest()), digest)
        # Only the broken tool's directory and those after it are shadowed.
        dirs = lane_path.split(":")
        self.assertEqual(dirs[dirs.index(str(broken)) - 1], str(Path(tool).parent))

    def test_a_runnable_sha256sum_goes_just_before_a_broken_one_mid_path(self):
        # What the lane plist gives: the broken directory is not first, and
        # the directories ahead of it keep their place.
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{.*?\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("tool_runs", "runnable_sha256sum_on_path"))
        broken, _ = self.broken_sha256sum()
        real = Path(shutil.which("sha256sum", path="/sbin:/usr/bin:/bin")).parent
        first = Path(self._tmp.name) / "first-bin"
        first.mkdir()
        rest = "/usr/bin:/bin"
        env = {"PATH": f"{first}:{broken}:{rest}", "LOOM_SHA256SUM_DIRS": str(real)}
        result = subprocess.run([shutil.which("bash"), "-c",
                                 "set -uo pipefail\n" + funcs + 'runnable_sha256sum_on_path\nprintf %s "$PATH"'],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.stdout, f"{first}:{real}:{broken}:{rest}", result.stderr)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_no_runnable_sha256sum_is_a_lane_host_fault_not_a_base_check(self):
        broken, path = self.broken_sha256sum()
        self.contract_repo()
        self.drop_brief()
        self.write_tool(Path(self._tmp.name) / "pybin" / "loom-test-python",
                        f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        result = self.run_lane(PATH=f"{Path(self._tmp.name) / 'pybin'}:{path}",
                               LOOM_SHA256SUM_DIRS="/nonexistent",
                               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.file.allow",
                               GIT_CONFIG_VALUE_0="always")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"lane host fault: sha256sum at {broken / 'sha256sum'} cannot run", self.lane_log())
        self.assertEqual([(r["phase"], r["ok"]) for r in self.records()], [("prepare", False)])
        created = [c for c in self.calls() if c.startswith("gh issue create")]
        self.assertTrue(created, self.calls())
        self.assertFalse([c for c in created if "base-check" in c], created)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))

    def test_key_digest_is_unchanged_where_sha256sum_works(self):
        text = RUNNER.read_text()
        func = re.search(r"^key_digest\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        want = hashlib.sha256(b"the key").hexdigest()[:16]
        fakes = Path(self._tmp.name) / "digest-bin"
        fakes.mkdir()
        real = shutil.which("sha256sum", path="/sbin:/usr/bin:/bin")
        for tool, target in (("sha256sum", real), ("cut", shutil.which("cut"))):
            (fakes / tool).symlink_to(target)
        result = subprocess.run([shutil.which("bash"), "-c", func + 'key_digest "the key"'],
                                env={"PATH": str(fakes)}, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), want, result.stderr)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_prepared_workspace_checks_the_agents_commit_before_the_pr(self):
        pinned = self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        # The agent worked in the prepared tree and was told the check.
        self.assertIn("agent-saw submodule", self.calls())
        self.assertIn("## Validation environment", self.log.read_text())
        self.assertIn("Never edit files inside a submodule", self.log.read_text())
        records = self.records()
        self.assertEqual([(r["phase"], r["exit"], r["ok"]) for r in records],
                         [("prepare", 0, True), ("setup", 0, True), ("baseline", 0, True),
                          ("base-tests", 0, True), ("final", 0, True)])
        self.assertIn(pinned, records[0]["detail"])
        self.assertEqual(records[-1]["command"], "test -f .prepared && loom-test-python check.py")
        head = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "loom/T042-fix-the-thing"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(records[-1]["revision"], head)
        self.assertIn(f"Validation: check exited 0 at {head[:12]}", self.body.read_text())
        # What setup left behind is not committed.
        files = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", head],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("fix.txt", files)
        self.assertNotIn(".prepared", files)
        # The check's scratch home is gone once the run is over (loom#643).
        self.assertFalse((self.loom / "run" / "codex-check").exists())

    def uv_check(self):
        """A contract whose check leaves a package in uv's cache, tries to
        write into uv's Python install directory, and appends its HOME, both
        uv directories and that write's outcome to uv-record.txt beside the
        loom home (outside HOME, where a check may write)."""
        record = Path(self._tmp.name) / "uv-record.txt"
        return record, CONTRACT.replace("check: ", (
            'check: printf cached > "$UV_CACHE_DIR/pkg" && '
            '{ (echo evil > "$UV_PYTHON_INSTALL_DIR/planted") 2> /dev/null && w=written || w=denied; } && '
            'echo "$HOME $UV_CACHE_DIR $UV_PYTHON_INSTALL_DIR $w $UV_PYTHON_DOWNLOADS" >> %s && ' % record))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_two_slots_checks_share_one_repo_uv_cache_and_read_only_pythons(self):
        # loom#3591: each slot's check pointed uv at its own scratch home, so
        # every check downloaded a managed Python and every wheel again, and
        # three codex slots filled the pod's run/ volume until the pod was
        # evicted. Two slots' checks of one repo now share that repo's cache
        # under run/uv-shared, may not write the managed Pythons, and leave
        # neither in their check homes.
        record, contract = self.uv_check()
        self.contract_repo(contract)
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace("cat > /dev/null\n", (
            "cat > /dev/null\n"
            'for d in "$LOOM_HOME"/run/*-check; do\n'
            '  printf "check-home %s uv-cache=%s uv-python=%s\\n" "$(basename "$d")" '
            '"$([ -e "$d/.cache/uv" ] && echo yes || echo no)" '
            '"$([ -e "$d/.local/share/uv" ] && echo yes || echo no)" >> "$FAKE_LOG"\n'
            "done\n"), 1))
        shared = self.loom / "run" / "uv-shared"
        cache = shared / "repos" / "example_repo" / "cache"
        for slot, ticket in (("codex", "T042"), ("codex-3", "T043")):
            inbox = self.loom / "briefs" / slot
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / ("%s-fix-the-thing.md" % ticket)).write_text(BRIEF.replace("T042", ticket))
            result = self.run_contract_lane(lane=slot)
            log = self.loom / "logs" / slot / ("%s-fix-the-thing.log" % ticket)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((inbox / "done" / ("%s-fix-the-thing.md" % ticket)).exists(), log.read_text())
        rows = [line.split() for line in record.read_text().splitlines()]
        self.assertEqual({Path(row[0]).name for row in rows}, {"codex-check", "codex-3-check"}, rows)
        self.assertEqual({tuple(row[1:]) for row in rows},
                         {(str(cache), str(shared / "python"), "denied", "never")})
        self.assertEqual((cache / "pkg").read_text(), "cached")
        self.assertFalse((shared / "python" / "planted").exists())
        # After the base check, before the agent, neither check home holds
        # a uv cache or a Python install.
        seen = [c for c in self.calls() if c.startswith("check-home ")]
        self.assertIn("check-home codex-check uv-cache=no uv-python=no", seen)
        self.assertIn("check-home codex-3-check uv-cache=no uv-python=no", seen)
        self.assertFalse([c for c in seen if "=yes" in c], seen)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_check_that_leaves_its_uv_cache_over_the_bound_prunes_it(self):
        # The repo's cache is bounded: after a check, a cache larger than
        # LOOM_CHECK_UV_CACHE_MB is pruned with the runner's uv.
        _, contract = self.uv_check()
        self.contract_repo(contract)
        self.write_tool(self.bin / "uv", '#!/bin/sh\nprintf "uv %s cache=%s\\n" "$*" "$UV_CACHE_DIR" >> "$FAKE_LOG"\n')
        self.drop_brief()
        result = self.run_contract_lane(LOOM_CHECK_UV_CACHE_MB="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.loom / "run" / "uv-shared" / "repos" / "example_repo" / "cache"
        self.assertIn("uv cache prune cache=%s" % cache, self.calls())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_codex_agents_uv_writes_land_in_its_repos_bounded_cache(self):
        # A live pod's run volume held about 2.9 GB per codex slot in
        # <slot>-check/agent-uv/cache, the per-run copy agent_uv_cache made,
        # on top of the check's own cache, with no bound on either. Now no
        # copy is made: what the agent's uv writes lands in its repo's cache,
        # which the bound after the final check prunes.
        _, contract = self.uv_check()
        self.contract_repo(contract)
        self.drop_brief()
        self.write_tool(self.bin / "uv", '#!/bin/sh\nprintf "uv %s cache=%s\\n" "$*" "$UV_CACHE_DIR" >> "$FAKE_LOG"\n')
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace("cat > /dev/null\n", (
            "cat > /dev/null\n"
            'printf "agent-copy=%s\\n" "$(ls -d "$LOOM_HOME"/run/*-check/agent-uv 2> /dev/null || echo none)" >> "$FAKE_LOG"\n'
            'echo built > "$UV_CACHE_DIR/agent-wheel"\n'), 1))
        result = self.run_contract_lane(LOOM_CHECK_UV_CACHE_MB="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.loom / "run" / "uv-shared" / "repos" / "example_repo" / "cache"
        calls = self.calls()
        self.assertIn("agent-copy=none", calls)
        self.assertEqual((cache / "agent-wheel").read_text(), "built\n")
        agent_at = next(i for i, c in enumerate(calls) if c.startswith("codex exec"))
        self.assertIn("uv cache prune cache=%s" % cache, calls[agent_at:])
        self.assertEqual(list((self.loom / "run" / "uv-shared" / "repos").iterdir()), [cache.parent])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_claude_agents_uv_writes_land_in_its_repos_bounded_cache(self):
        # The claude agent is unsandboxed with the lane's real home, so its
        # installs filled ~/.cache. It now writes the repo's shared cache,
        # which the bound after the final check prunes, and its other caches
        # go to the per-run agent home, never to HOME.
        _, contract = self.uv_check()
        self.contract_repo(contract)
        inbox = self.loom / "briefs" / "claude"
        inbox.mkdir(parents=True)
        (inbox / "T042-fix-the-thing.md").write_text(BRIEF.replace("Lane: codex", "Lane: claude"))
        self.write_tool(self.bin / "uv", '#!/bin/sh\nprintf "uv %s cache=%s\\n" "$*" "$UV_CACHE_DIR" >> "$FAKE_LOG"\n')
        self.write_tool(self.bin / "claude", FAKE_AGENT.replace("cat > /dev/null\n", (
            "cat > /dev/null\n"
            'printf "claude-env cache=%s python=%s xdg=%s home=%s\\n" "${UV_CACHE_DIR:-unset}" '
            '"${UV_PYTHON_INSTALL_DIR:-unset}" "${XDG_CACHE_HOME:-unset}" "$HOME" >> "$FAKE_LOG"\n'
            ': "${UV_CACHE_DIR:?missing uv cache}"\n'
            'echo built > "$UV_CACHE_DIR/agent-wheel"\n'), 1))
        result = self.run_contract_lane(lane="claude", LOOM_CHECK_UV_CACHE_MB="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.loom / "run" / "uv-shared" / "repos" / "example_repo" / "cache"
        calls = self.calls()
        self.assertIn("claude-env cache=%s python=unset xdg=%s home=%s"
                      % (cache, self.loom / "run" / "claude-home" / "cache", self.home), calls)
        self.assertEqual((cache / "agent-wheel").read_text(), "built\n")
        agent_at = next(i for i, c in enumerate(calls) if c.startswith("claude "))
        self.assertIn("uv cache prune cache=%s" % cache, calls[agent_at:])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_codex_agent_runs_uv_offline_from_its_repos_check_cache(self):
        # loom#1665: a codex agent has no network, so uv could not fetch the
        # packages its tests need ("dns error" from the package index) while
        # the base check, outside the agent's sandbox, had downloaded them.
        # The agent gets its repo's cache in the checks' shared uv directory
        # as its one extra writable directory (loom#3591; it was a per-run
        # copy, a second full copy on a pod's disk). The managed Pythons are
        # not writable to it.
        _, contract = self.uv_check()
        self.contract_repo(contract)
        self.drop_brief()
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace("cat > /dev/null\n", (
            "cat > /dev/null\n"
            'printf "uv-env cache=%s python=%s offline=%s managed=%s downloads=%s pip=%s\\n" '
            '"${UV_CACHE_DIR:-unset}" "${UV_PYTHON_INSTALL_DIR:-unset}" "${UV_OFFLINE:-unset}" '
            '"${UV_MANAGED_PYTHON:-unset}" "${UV_PYTHON_DOWNLOADS:-unset}" "${PIP_NO_INDEX:-unset}" >> "$FAKE_LOG"\n'
            ': "${UV_CACHE_DIR:?missing uv cache}"\n'
            'printf "uv-pkg %s\\n" "$(cat "$UV_CACHE_DIR/pkg" 2>&1)" >> "$FAKE_LOG"\n'), 1))
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        shared = self.loom / "run" / "uv-shared"
        cache = shared / "repos" / "example_repo" / "cache"
        calls = self.calls()
        agent = [c for c in calls if c.startswith("codex exec")]
        self.assertEqual(len(agent), 1, calls)
        self.assertIn("--sandbox workspace-write --add-dir %s --model" % cache, agent[0])
        self.assertEqual(agent[0].count("--add-dir"), 1, agent[0])
        self.assertNotIn(str(shared / "python"), agent[0])
        self.assertIn("uv-env cache=%s python=%s offline=1 managed=1 downloads=never pip=1"
                      % (cache, shared / "python"), calls)
        self.assertIn("uv-pkg cached", calls)
        self.assertEqual([(r["phase"], r["ok"]) for r in self.records()][-1], ("final", True))

        # The green verdict outlives the check home; the next agent still
        # finds the base check's packages in the repo's cache.
        self.drop_brief("T043-fix-the-thing.md", BRIEF.replace("T042", "T043"))
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.loom / "logs" / "codex" / "T043-fix-the-thing.log"
        self.assertEqual(self.calls().count("uv-pkg cached"), 2, log.read_text())
        self.assertTrue((self.inbox / "done" / "T043-fix-the-thing.md").exists(), log.read_text())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_codex_agent_without_a_uv_cache_runs_as_before(self):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        agent = [c for c in self.calls() if c.startswith("codex exec")]
        self.assertEqual(len(agent), 1, self.calls())
        self.assertIn("--sandbox workspace-write --model", agent[0])
        self.assertNotIn("--add-dir", agent[0])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_edit_inside_a_submodule_is_refused_before_the_check(self):
        # The push carries only the submodule's pinned commit, so a check that
        # passed on the agent's edits inside it passed on code CI never sees:
        # a pull request went up green locally and red in CI (2026-10-21).
        self.contract_repo()
        self.drop_brief()
        self.write_tool(self.bin / "codex", """#!/usr/bin/env bash
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$FAKE_LOG"
cat > /dev/null
echo edited > vendor/sub/value.txt
cat > check.py <<'PY'
import pathlib
assert pathlib.Path("vendor/sub/value.txt").read_text() == "edited\\n"
PY
echo fixed > fix.txt
""")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), self.lane_log())
        self.assertIn("failed: [work] the change edits files inside submodule vendor/sub"
                      " (vendor/sub/value.txt), which a push of this repo does not carry",
                      self.lane_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertFalse(any(r["phase"] == "final" for r in self.records()))
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_zero_exit_agent_with_a_failing_check_opens_no_pr_and_keeps_its_edits(self):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(FAKE_AGENT="edit", FAKE_AGENT_TEXT="broken")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("validation failed: the check exited 1", self.lane_log())
        self.assertFalse(any(r["phase"] == "final" and r["ok"] for r in self.records()))
        self.assertFalse((self.loom / "run" / "codex-check").exists())
        heads = self.remote_heads()
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", heads)
        side = [h.split("refs/heads/")[1] for h in heads.splitlines() if "-unvalidated-" in h]
        self.assertEqual(len(side), 1, heads)
        kept = subprocess.run(["git", "--git-dir", str(self.remote), "show", f"{side[0]}:fix.txt"],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(kept, "broken\n")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_check_that_has_to_reformat_the_agents_files_does_not_pass(self):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(FAKE_AGENT_TEXT="fixed   ")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("the check changed tracked files", self.lane_log())
        self.assertEqual(self.records()[-1]["exit"], 0)
        self.assertFalse(self.records()[-1]["ok"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_the_agent_cannot_weaken_the_contract_it_is_checked_against(self):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(FAKE_AGENT="edit", FAKE_AGENT_TEXT="broken", FAKE_AGENT_WEAKEN="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertEqual(self.records()[-1]["command"], "test -f .prepared && loom-test-python check.py")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_fix_run_checks_against_the_base_branchs_contract_not_the_pull_requests(self):
        self.contract_repo()
        name, _ = self.fix_brief()
        # An earlier run on the pull request's branch weakened the contract.
        work = Path(self._tmp.name) / "pr-work"
        (work / ".loom").mkdir(exist_ok=True)
        (work / ".loom" / "validation.conf").write_text("check: true\n")
        git("add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "weaken", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        before = self.remote_head(self.FIX_BRANCH)
        result = self.run_contract_lane(FAKE_AGENT_TEXT="broken")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertEqual(self.remote_head(self.FIX_BRANCH), before)
        path = self.loom / "logs" / "codex" / (name + ".validation.jsonl")
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(records[-1]["command"], "test -f .prepared && loom-test-python check.py")
        self.assertFalse(records[-1]["ok"])

    # loom#1773: a lane pull request passed its check and failed two
    # per-directory suites in CI that the contract never ran. An affected:
    # command runs after the check with the changed files.
    AFFECTED_SEES_FIX = ("affected: grep -qx fix.txt && "
                         "printf '%s\\n' \"$LOOM_CHANGED_FILES\" | grep -qx fix.txt\n")

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_affected_command_gets_the_changed_files_and_runs_after_the_check(self):
        self.contract_repo(CONTRACT + self.AFFECTED_SEES_FIX)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        records = self.records()
        self.assertEqual([(r["phase"], r["exit"], r["ok"]) for r in records][-2:],
                         [("final", 0, True), ("affected", 0, True)])
        self.assertTrue(records[-1]["command"].startswith("grep -qx fix.txt"))
        self.assertIn("affected check exited 0", self.body.read_text())
        self.assertIn("After the check passes it runs this affected command", self.log.read_text())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_failing_affected_command_blocks_the_push_like_the_check(self):
        self.contract_repo(CONTRACT + "affected: ! grep -qx fix.txt\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), self.lane_log())
        self.assertIn("validation failed: the affected check exited 1", self.lane_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())
        self.assertEqual([(r["phase"], r["ok"]) for r in self.records()][-2:],
                         [("final", True), ("affected", False)])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_fix_rounds_affected_command_gets_what_the_pull_request_changes(self):
        # The round's own commit and the pull request's earlier one, never a
        # file the branch shares with the default branch.
        listed = "printf '%s\\n' \"$LOOM_CHANGED_FILES\""
        self.contract_repo(CONTRACT + "affected: %s | grep -qx first.txt && %s | grep -qx fix.txt"
                           " && ! %s | grep -qx check.py\n" % (listed, listed, listed))
        name, before = self.fix_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.loom / "logs" / "codex" / (name + ".validation.jsonl")
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([(r["phase"], r["ok"]) for r in records][-2:],
                         [("final", True), ("affected", True)])
        self.assertNotEqual(self.remote_head(self.FIX_BRANCH), before)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_kotlin_only_round_is_not_called_validated_by_python_and_go_commands(self):
        # Python and Go checks do not validate a Kotlin-only changed path.
        contract = ("interpreter: python3\nsubmodules: yes\n"
                    "setup: python3 -c 'open(\".prepared\", \"w\").write(\"ok\")'\n"
                    "check: test -f .prepared && python3 check.py && go vet ./...\n")
        self.contract_repo(contract=contract)
        self.write_tool(self.bin / "go", "#!/bin/sh\nexit 0\n")
        name, before = self.fix_brief()
        brief = self.inbox / (name + ".md")
        brief.write_text(brief.read_text() + "\nChange companion-android/src/main/kotlin/Main.kt.\n")
        result = self.run_contract_lane(FAKE_GH_EXISTING="7", FAKE_AGENT="source",
                                        FAKE_SOURCE_PATH="companion-android/src/main/kotlin/Main.kt",
                                        FAKE_SOURCE_TEXT="package example")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.remote_head(self.FIX_BRANCH), before)
        changed = subprocess.run(
            ["git", "--git-dir", str(self.remote), "diff", "--name-only", "main", self.FIX_BRANCH],
            capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertIn("companion-android/src/main/kotlin/Main.kt", changed)
        comments = Path(str(self.log) + ".comments")
        note = next(body for body in comments.iterdir()
                    if body.is_file() and not body.name.endswith(".on")).read_text()
        self.assertIn("not validated", note.lower())
        self.assertIn("companion-android/src/main/kotlin/Main.kt", note)
        self.assertIn("CI", note)
        self.assertNotIn("repo's check passed", note)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_python_source_pr_keeps_execution_evidence_but_reports_unknown_coverage(self):
        self.contract_repo(CONTRACT + "affected: true\n")
        self.drop_brief(text=BRIEF + "\nChange service/main.py.\n")
        result = self.run_contract_lane(FAKE_AGENT="source", FAKE_SOURCE_PATH="service/main.py",
                                        FAKE_SOURCE_TEXT="value = 1")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.body.read_text()
        self.assertIn("Validation: check exited 0", body)
        self.assertIn("affected check exited 0", body)
        self.assertIn("not validated: contract path coverage unknown for `service/main.py`", body)
        self.assertEqual([(r["phase"], r["ok"]) for r in self.records()][-2:],
                         [("final", True), ("affected", True)])

    def contract_edit_lane(self, text):
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(FAKE_AGENT="contract-edit", FAKE_CONTRACT_TEXT=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.lane_log()

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_lane_contract_the_reader_cannot_read_is_refused_and_nothing_is_pushed(self):
        log = self.contract_edit_lane('[[deploy]]\ncommand = "make deploy"\n')
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), log)
        self.assertIn("commit refused: .loom/validation.conf is one the runner cannot read:"
                      " unknown kind 'deploy'", log)
        self.assertIn("nothing pushed", log)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_lane_contract_whose_check_fails_on_the_lanes_tree_is_refused(self):
        # The 2026-10-20 contract named a binary by an unset variable.
        bad = CONTRACT.replace("check: test -f .prepared && loom-test-python check.py",
                               "check: $LOOM_UNSET_TOOL --version")
        log = self.contract_edit_lane(bad)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists(), log)
        self.assertIn("commit refused: the check in .loom/validation.conf exited 127 on the lane's own tree",
                      log)
        self.assertIn("nothing pushed", log)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_lane_contract_that_reads_and_passes_under_itself_is_pushed(self):
        log = self.contract_edit_lane("[[test]]\ncommand = \"loom-test-python check.py\"\n\n"
                                      "[[lint]]\ncommand = \"loom-test-python -c pass\"\n")
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), log)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())

    def test_a_contract_with_an_unknown_line_is_a_setup_failure(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertIn("setup failed: .loom/validation.conf has an unknown line 'python: 3.12'", self.lane_log())

    def test_a_pipe_form_contract_line_is_not_an_unknown_line(self):
        # infra-public's form: one "<kind> | <command>" line per command.
        self.contract_repo(contract="lint | python3 check.py\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertNotIn("unknown line", self.lane_log())

    def test_a_contract_the_parser_rejects_is_a_factory_incident_not_work(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        log = self.lane_log()
        self.assertIn("failed: [factory]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("factory incident quadseven/loom#99", log)
        # The incident names the repo and the exact failing line, in the
        # body it is filed with (not just anywhere in the call log).
        self.assertIn("gh issue create --repo quadseven/loom", self.log.read_text())
        body = Path(f"{self.body}.issue").read_text()
        self.assertIn("Repo: example/repo", body)
        self.assertIn("python: 3.12", body)

    def racing_incident(self, **env):
        """File a contract incident (#99) while the open-incident search still
        finds none, as when another lane filed the same one a second ago.
        Returns the gh issue close calls."""
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(**env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh issue create --repo quadseven/loom", self.log.read_text())
        return [c for c in self.calls() if c.startswith("gh issue close")]

    def test_two_lanes_that_file_one_incident_at_once_leave_one_open(self):
        # 2026-11-29: three lanes hit one red base in the same second, each
        # found no open incident, and three identical incidents opened. A
        # pass closes one incident per title, so two stayed open. The later
        # incident (the higher number) sees the earlier one when it lists the
        # open incidents again, closes itself, and counts on the earlier one.
        closed = self.racing_incident(FAKE_GH_LIST="98\\n99\\n")
        self.assertEqual(len(closed), 1, self.calls())
        self.assertTrue(closed[0].startswith("gh issue close --repo quadseven/loom 99 "), closed)
        self.assertIn("#98", closed[0])
        self.assertIn("factory incident quadseven/loom#98", self.lane_log())
        self.assertNotIn("factory incident quadseven/loom#99", self.lane_log())
        [note] = self.sticky_bodies()
        self.assertIn("Still failing: 1 time", note)
        state = self.loom / "state" / "incidents" / "example_repo-contract"
        self.assertEqual(state.read_text().strip(), "98")
        listed = [c for c in self.calls() if c.startswith("gh issue list")]
        self.assertEqual(len(listed), 1, self.calls())
        self.assertIn("--state open", listed[0])

    def test_the_earlier_of_two_racing_incidents_stays_open(self):
        self.assertEqual(self.racing_incident(FAKE_GH_LIST="99\\n100\\n"), [])
        self.assertIn("factory incident quadseven/loom#99", self.lane_log())
        self.assertEqual(self.sticky_bodies(), [])

    def test_an_incident_that_cannot_list_the_open_incidents_stays_open(self):
        # A failed listing proves nothing: a possible duplicate beats closing
        # the only incident.
        self.assertEqual(self.racing_incident(FAKE_GH_LIST_FAIL="1"), [])
        self.assertIn("factory incident quadseven/loom#99", self.lane_log())

    def test_an_incident_with_no_factory_setting_files_on_the_checkouts_origin(self):
        # Most lane services set only LOOM_REPOS: with none of
        # LOOM_FACTORY_REPO, LOOM_SELF_REPO or LOOM_STATUS_REPO the
        # incident goes to the repo this checkout runs from, never to an
        # empty --repo that fails into the log alone.
        origin = subprocess.run(["git", "-C", str(RUNNER.parent.parent), "remote", "get-url",
                                 "origin"], capture_output=True, text=True).stdout.strip()
        expected = re.sub(r"\.git$", "", origin).rstrip("/")
        expected = "/".join(re.split(r"[:/]", expected)[-2:])
        self.assertRegex(expected, r"^[^/]+/[^/]+$")
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(LOOM_FACTORY_REPO="", LOOM_SELF_REPO="",
                                        LOOM_STATUS_REPO="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh issue create --repo %s " % expected, self.log.read_text())
        self.assertIn("factory incident %s#99" % expected, self.lane_log())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_parsing_contract_closes_its_open_incident(self):
        self.contract_repo()
        incident = self.loom / "state" / "incidents" / "example_repo-contract"
        incident.parent.mkdir(parents=True)
        incident.write_text("99\n")
        self.drop_brief()

        result = self.run_contract_lane()

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text()
        self.assertIn("gh issue close --repo quadseven/loom 99", calls)
        self.assertIn("Cleared: the check passed on the unmodified base", calls)
        self.assertFalse(incident.exists())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_contract_that_still_fails_to_parse_keeps_its_incident_open(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        incident = self.loom / "state" / "incidents" / "example_repo-contract"
        incident.parent.mkdir(parents=True)
        incident.write_text("99\n")
        self.drop_brief()

        result = self.run_contract_lane()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("gh issue close --repo quadseven/loom 99" in call
                             for call in self.calls()))
        self.assertEqual(incident.read_text(), "99\n")

    def test_a_repeated_factory_incident_updates_the_open_issue(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        # The fake gh prints $FAKE_GH_SEARCH verbatim for `search issues`;
        # real gh returns the open incident's number through the --jq filter.
        result = self.run_contract_lane(FAKE_GH_SEARCH="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("factory incident quadseven/loom#7", self.lane_log())
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()))
        # The repeat edits one comment on the open incident; it posts no "Still failing" of its own.
        self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))
        [note] = self.sticky_bodies()
        self.assertIn("Still failing: 1 times since ", note)
        self.assertIn("Tickets seen: T042-fix-the-thing", note)

    def incident_titles(self):
        return re.findall(r"--title (Factory incident: .*?) --body", self.log.read_text())

    def test_a_private_repo_incident_names_no_repo_ticket_or_check(self):
        # The factory repo is public: an incident for a private repo put its
        # name, ticket and check in it (loom#1040, loom#1273).
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("factory incident quadseven/loom#99", self.lane_log())
        body = Path(f"{self.body}.issue").read_text()
        [title] = self.incident_titles()
        self.assertRegex(title, r"^Factory incident: private repo [0-9a-f]{8} validation contract$")
        for text in (title, body):
            self.assertNotIn("example/repo", text)
            self.assertNotIn("T042", text)
            self.assertNotIn("python: 3.12", text)
        self.assertIn("Ticket: a private repo ticket", body)
        self.assertIn("withheld", body)
        # The same repo files under the same title next time, so a repeat
        # updates its open incident instead of opening another.
        self.drop_brief()
        self.assertEqual(self.run_contract_lane(FAKE_GH_PRIVATE="true").returncode, 0)
        self.assertEqual(len(set(self.incident_titles())), 1)

    def test_a_private_repo_incident_repeat_names_no_ticket(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(FAKE_GH_PRIVATE="true", FAKE_GH_SEARCH="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        [note] = self.sticky_bodies()
        self.assertNotIn("T042", note)
        self.assertNotIn("python: 3.12", note)

    def test_a_public_repo_incident_detail_the_leak_scan_refuses_is_withheld(self):
        address = ".".join(["10", "23", "4", "5"])
        self.contract_repo(contract=CONTRACT + "python: %s\n" % address)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        body = Path(f"{self.body}.issue").read_text()
        self.assertNotIn(address, body)
        self.assertIn("Repo: example/repo", body)
        self.assertIn("withheld", body)
        self.assertTrue(self.scanner_calls())
        for call in self.scanner_calls():
            self.assertTrue(call.endswith(self.DENY), call)

    def test_a_public_repo_incident_detail_is_withheld_when_the_deny_list_is_unreadable(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(FAKE_DENY_UNREADABLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = Path(f"{self.body}.issue").read_text()
        self.assertNotIn("python: 3.12", body)
        self.assertIn("withheld", body)

    def test_a_second_still_failing_edits_the_existing_incident_comment(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        self.assertEqual(self.run_contract_lane(FAKE_GH_SEARCH="7").returncode, 0)
        self.drop_brief("T043-other-thing.md", BRIEF.replace("T042", "T043"))
        self.assertEqual(self.run_contract_lane(FAKE_GH_SEARCH="7").returncode, 0)
        [note] = self.sticky_bodies()
        self.assertIn("Still failing: 2 times since ", note)
        # The incident's own comment writes, not the log tails on the tickets.
        writes = [c for c in self.calls() if c.startswith("gh api -X ")
                  and "repos/quadseven/loom/" in c]
        self.assertEqual([c.split()[3] for c in writes], ["POST", "PATCH"])
        self.assertFalse(any(c.startswith("gh issue comment") for c in self.calls()))

    def test_a_failed_incident_filing_still_parks_as_factory(self):
        self.contract_repo(contract=CONTRACT + "python: 3.12\n")
        self.drop_brief()
        result = self.run_contract_lane(FAKE_GH_ISSUE_CREATE_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("failed: [factory]", log)
        self.assertIn("factory incident filing failed", log)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_base_check_that_is_already_red_is_a_factory_incident(self):
        contract = ("interpreter: loom-test-python\n"
                    "check: loom-test-python -c 'import sys; sys.exit(2)'\n")
        self.contract_repo(contract=contract)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        log = self.lane_log()
        self.assertIn("failed: [factory]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("base check exited 2", log)
        self.assertIn("factory incident quadseven/loom#99", log)
        calls = self.log.read_text()
        self.assertIn("Repo: example/repo", calls)
        self.assertIn("exit 2", calls)
        self.assertIn(f"Checked commit: {self.remote_head('main')}", Path(f"{self.body}.issue").read_text())

    def repair_incident(self, check="grep -qx fixed fix.txt", exit_code=1, **changes):
        issue = {"state": "open", "labels": [{"name": "loom:factory"}],
                 "body": "<!-- loom:factory-incident v1 -->\n\nRepo: example/repo\nKind: base-check\n"
                         + "\ncheck: " + check + " (exit " + str(exit_code) + ")\n"}
        issue.update(changes)
        path = Path(self._tmp.name) / "repair-incident.json"
        path.write_text(json.dumps(issue))
        original = (self.bin / "gh").read_text()
        self.write_tool(self.bin / "gh", original.replace(
            'if [ "$1" = api ]; then',
            'if [ "$1 $2" = "api repos/quadseven/loom/issues/7" ]; then cat "' + str(path) + '"; exit 0; fi\n'
            'if [ "$1" = api ]; then', 1))

    def run_red_repair(self, marker="Repairs incident: #7\n", fixed=True, **env):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        check = "grep -qx fixed fix.txt" if fixed else "exit 2"
        self.contract_repo(contract="interpreter: loom-test-python\ncheck: " + check + "\n")
        self.drop_brief(text=BRIEF.replace("Difficulty: medium\n", "Difficulty: medium\n" + marker))
        return self.run_contract_lane(**env)

    def test_open_incident_repair_reaches_agent_and_requires_green_final_check(self):
        self.repair_incident()
        result = self.run_red_repair()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("codex") for c in self.calls()), self.lane_log())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.lane_log())
        self.assertIn("known baseline", self.lane_log())

    def test_ordinary_ticket_remains_held_on_red_baseline(self):
        self.repair_incident()
        self.run_red_repair(marker="")
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertIn("failed: [factory]", self.lane_log())

    def test_repair_with_red_final_check_fails_without_pr(self):
        self.repair_incident(check="exit 2", exit_code=2)
        self.run_red_repair(fixed=False)
        self.assertTrue(any(c.startswith("codex") for c in self.calls()), self.lane_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_private_repair_uses_redacted_incident_alias(self):
        aliases = self.loom / "state" / "incidents"
        aliases.mkdir(parents=True, exist_ok=True)
        (aliases / "example_repo.alias").write_text("1234abcd")
        self.repair_incident(body="<!-- loom:factory-incident v1 -->\n\n"
                             "Repo: private repo 1234abcd\nKind: base-check\n\n"
                             "withheld: the lane log and the ticket have the detail")
        result = self.run_red_repair(FAKE_GH_PRIVATE="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("codex") for c in self.calls()), self.lane_log())
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), self.lane_log())

    # A base-check brief (loom#3084): the station's probe of a repo whose
    # tickets an open base-check incident holds. Only the base check runs.
    BASE_CHECK_BRIEF = ("# Brief: example.repo-base-check-1\n\nRepo: example/repo\n"
                        "Branch: loom/base-check-1\nLane: codex\nDeliverable: base-check\n"
                        "Incident: quadseven/loom#41\n")

    def run_base_check_brief(self, check):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract="interpreter: loom-test-python\ncheck: " + check + "\n")
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("41\n")
        self.drop_brief(name="example.repo-base-check-1.md", text=self.BASE_CHECK_BRIEF)
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "example.repo-base-check-1.log").read_text()
        self.assertFalse(any(c.startswith("codex") for c in self.calls()), log)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()), log)
        return log, marker

    def test_a_base_check_brief_runs_no_agent_and_a_pass_closes_the_incident(self):
        log, marker = self.run_base_check_brief("true")
        self.assertTrue((self.inbox / "done" / "example.repo-base-check-1.md").exists(), log)
        closes = [c for c in self.calls() if c.startswith("gh issue close")]
        self.assertEqual(len(closes), 1, self.calls())
        self.assertIn("--repo quadseven/loom 41", closes[0])
        self.assertFalse(marker.exists())
        self.assertIn("base check passed", log)
        done = (self.inbox / "done" / "example.repo-base-check-1.md").read_text()
        self.assertIn("\nBase-check-exit: 0\n", done)
        self.assertRegex(done, r"\nBase-check-host-id: [0-9a-f]{16}\n")

    def test_a_red_base_check_brief_updates_its_incident_and_runs_no_agent(self):
        log, marker = self.run_base_check_brief("exit 2")
        self.assertTrue((self.inbox / "failed" / "example.repo-base-check-1.md").exists(), log)
        self.assertIn("failed: [factory]", log)
        self.assertIn("factory incident quadseven/loom#", log)
        self.assertFalse(any(c.startswith("gh issue close") for c in self.calls()))
        self.assertTrue(marker.exists())
        failed = (self.inbox / "failed" / "example.repo-base-check-1.md").read_text()
        self.assertIn("\nBase-check-exit: 2\n", failed)
        self.assertRegex(failed, r"\nBase-check-host-id: [0-9a-f]{16}\n")

    def test_a_base_check_brief_for_a_repo_with_no_contract_is_not_a_pass(self):
        # The default remote carries no .loom/validation.conf.
        self.drop_brief(name="example.repo-base-check-1.md", text=self.BASE_CHECK_BRIEF)
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.loom / "logs" / "codex" / "example.repo-base-check-1.log").read_text()
        self.assertFalse((self.inbox / "done" / "example.repo-base-check-1.md").exists(), log)
        failed = (self.inbox / "failed" / "example.repo-base-check-1.md").read_text()
        self.assertNotIn("Base-check-exit:", failed)
        self.assertIn("no validation contract", log)
        self.assertFalse(any(c.startswith("gh issue close") for c in self.calls()))

    def test_a_base_check_brief_posts_no_log_tail_on_any_issue(self):
        self.run_base_check_brief("exit 2")
        self.assertFalse(any("issues/1/comments" in c for c in self.calls()), self.calls())

    def test_repair_incident_guard_rejects_unrelated_or_unreadable_evidence(self):
        function = re.search(r"^repair_baseline_allowed\(\) \{\n.*?^\}\n",
                             RUNNER.read_text(), re.S | re.M).group(0)
        valid = {"state": "open", "labels": [{"name": "loom:factory"}],
                 "body": "<!-- loom:factory-incident v1 -->\nRepo: example/repo\nKind: base-check"}
        cases = [valid, dict(valid, state="closed"), dict(valid, labels=[]),
                 dict(valid, pull_request={}), dict(valid, body="unrelated"),
                 dict(valid, body=valid["body"].replace("example/repo", "example/other")),
                 dict(valid, body=valid["body"].replace("base-check", "environment")),
                 dict(valid, body=valid["body"] + "\nKind: environment"),
                 dict(valid, body=valid["body"] + "\nRepo: example/other"),
                 [], None, "invalid"]
        brief = Path(self._tmp.name) / "guard-brief"
        brief.write_text("Repairs incident: #7\n")
        script = (function + '\nfield() { echo "#7"; }\n'
                  'incident_subject() { echo example/repo; }\n'
                  'timeout() { shift; "$@"; }\n'
                  'gh() { printf "%s" "$EVIDENCE"; }\n'
                  'record() { :; }\nrepair_baseline_allowed\n')
        for evidence in cases:
            with self.subTest(evidence=evidence):
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                        env={**os.environ, "BRIEF": str(brief), "BASELINE_EXIT": "1",
                                             "FACTORY_REPO": "quadseven/loom", "CHECK_TIMEOUT": "2",
                                             "LOG": str(self.log), "EVIDENCE": json.dumps(evidence)})
                self.assertEqual(result.returncode == 0, evidence == valid, result.stderr)

    # A base check red only inside the lane sandbox (no localhost, no
    # network) or under the host's load held every ticket of eight repos
    # behind incidents only a green lane base check closes: 76 tickets sat
    # loom:running with no run while GitHub's checks were green on every one
    # of those default branches (loom#1889, 2026-11-06).
    # The check passes when pytest is told to deselect the host-red test
    # (PYTEST_ADDOPTS), as a real pytest run with --deselect would.
    DESELECTS = ('case "$PYTEST_ADDOPTS" in *"--deselect tests/test_net.py::test_localhost"*) '
                 'exit 0 ;; esac; ')
    HOST_RED = DESELECTS + "printf 'FAILED tests/test_net.py::test_localhost - denied\\n'; exit 1"
    ANY_DESELECT = 'case "$PYTEST_ADDOPTS" in *--deselect*) exit 0 ;; esac; '
    GREEN_CHECKS = "completed success\ncompleted skipped\n"

    def run_host_red(self, check=HOST_RED, **env):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract="interpreter: loom-test-python\ncheck: " + check + "\n")
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("41\n")
        self.drop_brief()
        return self.run_contract_lane(**env), marker

    def test_a_base_red_only_on_the_lane_host_runs_the_agent_and_closes_its_incident(self):
        result, marker = self.run_host_red(FAKE_GH_CHECKS=self.GREEN_CHECKS)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.lane_log()
        self.assertTrue(any(c.startswith("codex") for c in self.calls()), log)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), log)
        self.assertIn("base check red only on this host", log)
        self.assertIn("then 0 with the base's host-only failing tests deselected", log)
        self.assertNotIn("failed: [factory]", log)
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()))
        closes = [c for c in self.calls() if c.startswith("gh issue close")]
        self.assertEqual(len(closes), 1, self.calls())
        self.assertIn("--repo quadseven/loom 41", closes[0])
        self.assertIn("red only on the lane host", closes[0])
        self.assertFalse(marker.exists())

    def assert_held_on_red_base(self, check=HOST_RED, checks=GREEN_CHECKS):
        result, marker = self.run_host_red(check=check, FAKE_GH_CHECKS=checks)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()), self.lane_log())
        self.assertIn("failed: [factory]", self.lane_log())
        self.assertTrue(marker.exists())

    def test_a_red_base_with_a_failed_github_check_is_still_a_factory_incident(self):
        self.assert_held_on_red_base(checks="completed success\ncompleted failure\n")

    def test_a_red_base_with_a_github_check_still_running_is_still_a_factory_incident(self):
        self.assert_held_on_red_base(checks="in_progress null\n")

    def test_a_red_base_with_no_github_checks_is_still_a_factory_incident(self):
        self.assert_held_on_red_base(checks="")

    def test_a_red_base_still_red_with_its_failing_tests_deselected_is_an_incident(self):
        self.assert_held_on_red_base(
            check="printf 'FAILED tests/test_net.py::test_localhost - denied\\n'; exit 1")

    def test_a_red_base_with_an_unparsed_failure_line_is_an_incident(self):
        self.assert_held_on_red_base(
            check=self.DESELECTS + "printf 'ERROR tests/test_broken.py - ImportError\\n"
                                   "FAILED tests/test_net.py::test_localhost - denied\\n'; exit 1")

    def test_a_red_base_failing_more_than_the_bound_is_an_incident(self):
        self.assert_held_on_red_base(
            check=self.ANY_DESELECT + "for i in $(seq 1 21); do "
                                      "printf 'FAILED tests/test_net.py::test_%s - x\\n' $i; done; exit 1")

    def test_a_red_base_naming_tests_pytest_cannot_deselect_is_an_incident(self):
        self.assert_held_on_red_base(
            check=self.ANY_DESELECT + "printf 'FAIL: test_x (tests.test_net.NetTest.test_x)\\n'; exit 1")

    def assert_no_pr_on_host_red(self, check, **env):
        result, _ = self.run_host_red(check=check, FAKE_GH_CHECKS=self.GREEN_CHECKS, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("codex") for c in self.calls()), self.lane_log())
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())

    def test_a_host_red_base_lets_the_final_check_fail_no_new_test(self):
        self.assert_no_pr_on_host_red(
            "grep -sqx fixed fix.txt && { printf 'FAILED tests/test_new.py::test_new - x\\n'; exit 1; }; "
            + self.HOST_RED)

    def test_a_plain_check_after_a_deselected_run_inherits_no_deselect(self):
        # Elder asked whether the deselect mark outlives its trial: the final
        # check of a host-red run is a plain one and must see neither name.
        result, _ = self.run_host_red(
            check="grep -sqx fixed fix.txt && { echo \"ADDOPTS=[$PYTEST_ADDOPTS][$LOOM_DESELECT_TESTS]\"; exit 0; }; "
            + self.HOST_RED,
            FAKE_GH_CHECKS=self.GREEN_CHECKS, PYTEST_ADDOPTS="--deselect leaked")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.lane_log()
        self.assertIn("ADDOPTS=[][]", log)
        self.assertNotIn("leaked", log)

    def test_a_change_to_a_host_red_test_sets_none_aside(self):
        # check.py is tracked in the fixture repo; a new file would be
        # refused at commit for another reason.
        self.assert_no_pr_on_host_red(
            'case "$PYTEST_ADDOPTS" in *"--deselect check.py::test_localhost"*) exit 0 ;; esac; '
            "printf 'FAILED check.py::test_localhost - denied\\n'; exit 1", FAKE_TOUCH="check.py")
        self.assertIn("touches a host-red test", self.lane_log())

    def test_closed_repair_incident_does_not_bypass_red_baseline(self):
        self.repair_incident(state="closed")
        self.run_red_repair()
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))

    def test_a_base_check_red_once_and_green_on_a_second_run_files_no_incident(self):
        # Loom's own base check timed out once under a busy station's load,
        # held its ticket and filed a factory incident that the next ticket's
        # pass cleared: 56 such holds by 2026-10-25 (#1716, #1737).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        flaky = ("interpreter: loom-test-python\n"
                 "check: test -f .ran-once || { touch .ran-once; exit 1; }\n")
        self.contract_repo(contract=flaky)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.lane_log()
        self.assertNotIn("failed: [factory]", log)
        self.assertIn("base check exited 1, then passed on a second run", log)
        self.assertTrue(any(c.startswith("codex") for c in self.calls()))
        self.assertFalse(list((self.loom / "state" / "incidents").glob("*base-check")))

    def slot_script(self, body, *, setup="", **env):
        """Run the runner's check-slot functions, as written in run_lane.sh,
        in a bash of their own with LOG and LOOM_HOME set. The load limits
        are off unless a test sets them, so the load of the machine running
        the suite never holds a slot."""
        text = RUNNER.read_text()
        funcs = re.search(r"^CHECK_SLOTS=.*?^release_check_slot\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        tmp = Path(self._tmp.name)
        return subprocess.Popen(
            ["bash", "-c", "LOG=\"$SLOT_LOG\"\n" + funcs + setup + body],
            env={"PATH": "/usr/bin:/bin", "LOOM_ROOT": str(RUNNER.parent.parent), "LOOM_HOME": str(self.loom), "SLOT_LOG": str(tmp / "slots.log"),
                 "LOOM_CHECK_LOAD_1M": "0", "LOOM_CHECK_LOAD_5M": "0", **env},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def load_file(self, one, five):
        """A fake load reading, in the /proc/loadavg shape, that a test rewrites."""
        path = Path(self._tmp.name) / "loadavg"
        fresh = path.with_name("loadavg.new")
        fresh.write_text(f"{one} {five} 1.00 1/100 1\n")
        fresh.replace(path)
        return path

    def wait_for_run_text(self, path, text, run):
        deadline = time.monotonic() + 30
        while not (path.exists() and text in path.read_text()):
            self.assertFalse(run.done(), "lane finished before " + text)
            self.assertLess(time.monotonic(), deadline, text)
            time.sleep(0.05)

    def test_agent_starts_when_each_enabled_load_limit_clears(self):
        for one, five, name in [(24, 0, "1-minute"), (0, 18, "5-minute")]:
            with self.subTest(limit=name):
                self.drop_brief()
                log = self.loom / "logs" / "codex" / "T042-fix-the-thing.log"
                with ThreadPoolExecutor(1) as pool:
                    run = pool.submit(self.run_lane, LOOM_CHECK_LOAD_1M=str(one),
                                      LOOM_CHECK_LOAD_5M=str(five), LOOM_CHECK_SLOT_POLL="0.1",
                                      LOOM_CHECK_LOAD_FILE=str(self.load_file(90, 90)))
                    try:
                        self.wait_for_run_text(log, name + " load", run)
                        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
                        self.assertTrue((self.loom / "state/usage/codex.alive").exists())
                    finally:
                        self.load_file(one or 90, five or 90)
                    self.assertEqual(run.result().returncode, 0)
                self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
                self.log.write_text("")

    def test_agent_load_timeout_leaves_the_same_brief_for_the_next_pass(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(LOOM_CHECK_LOAD_FILE=str(self.load_file(90, 0)),
                                        LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_SLOT_WAIT="1",
                                        LOOM_CHECK_SLOT_POLL="60", timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)
        self.assertFalse(list((self.inbox / "failed").iterdir()))
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertIn("load", self.run_log())
        self.assertEqual(self.records(), [])
        self.assertEqual(self.run_contract_lane().returncode, 0)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists())

    def test_agent_rechecks_load_after_preparing_the_clone(self):
        self.drop_brief()
        load = self.load_file(0, 0)
        self.write_tool(self.bin / "git", '#!/bin/sh\n'
                        'if [ "$1" = clone ]; then echo "1 20 1" > "$LOOM_CHECK_LOAD_FILE"; fi\n'
                        f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
        result = self.run_lane(LOOM_CHECK_LOAD_FILE=str(load), LOOM_CHECK_LOAD_5M="18",
                               LOOM_CHECK_SLOT_WAIT="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("5-minute load", self.run_log())
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)

    def test_cluster_agent_ignores_local_host_load_and_heavy_repo_lock(self):
        self.drop_brief()
        lock = self.loom / "run/heavy-repos/example+repo.lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text(str(os.getpid()))
        result = self.run_lane(LOOM_CLUSTER_RUNNER="1", LOOM_HEAVY_REPOS="example/repo",
                               LOOM_CHECK_LOAD_FILE=str(self.load_file(90, 90)),
                               LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_SLOT_WAIT="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
        self.assertEqual((lock / "pid").read_text(), str(os.getpid()))

    def test_heavy_repo_agents_take_turns_while_another_repo_runs(self):
        self.drop_brief()
        light = self.remote.with_name("light.git")
        git("clone", "-q", "--bare", str(self.remote), str(light))
        for slot, repo, name in [("codex-2", "repo", "T043"), ("codex-3", "light", "T044")]:
            folder = self.inbox.with_name(slot)
            folder.mkdir()
            (folder / (name + ".md")).write_text(BRIEF.replace("example/repo", "example/" + repo))
        marks = Path(self._tmp.name) / "starts"
        release = marks.with_name("release")
        self.write_tool(self.bin / "codex", '#!/bin/bash\ncat >/dev/null\n'
                        'echo "start $TAG" >> "$MARKS"\n'
                        'while [ "$TAG" = first ] && [ ! -e "$RELEASE" ]; do sleep 0.1; done\n'
                        'echo "end $TAG" >> "$MARKS"\nexit 3\n')
        env = dict(LOOM_HEAVY_REPOS="example/unused,example/repo", LOOM_CHECK_SLOT_POLL="0.1",
                   MARKS=str(marks), RELEASE=str(release))
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.run_lane, TAG="first", **env)
            try:
                self.wait_for_run_text(marks, "start first", first)
                holder = (self.loom / "run/heavy-repos/example+repo.lock/pid").read_text()
                self.assertEqual(holder, (self.loom / "run/codex.lock/pgid").read_text())
                second = pool.submit(self.run_lane, "codex-2", TAG="second", **env)
                third = pool.submit(self.run_lane, "codex-3", TAG="third", FAKE_GH_REPO="example/light", **env)
                self.wait_for_run_text(self.loom / "logs/codex-2/T043.log", "heavy repo", second)
                self.assertEqual(third.result().returncode, 0)
                self.assertEqual(marks.read_text().splitlines(), ["start first", "start third", "end third"])
            finally:
                release.touch()
            self.assertEqual(first.result().returncode, 0)
            self.assertEqual(second.result().returncode, 0)
        self.assertEqual(marks.read_text().splitlines()[-3:], ["end first", "start second", "end second"])
        self.assertFalse((self.loom / "run/heavy-repos/example+repo.lock").exists())

    def test_busy_heavy_repo_guard_cannot_extend_the_wait_limit(self):
        self.drop_brief()
        root = self.loom / "run/heavy-repos"
        root.mkdir(parents=True)
        with ThreadPoolExecutor(1) as pool, (root / ".guard").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            run = pool.submit(self.run_lane, LOOM_HEAVY_REPOS="example/repo", LOOM_CHECK_SLOT_WAIT="0")
            log = self.loom / "logs/codex/T042-fix-the-thing.log"
            self.wait_for_run_text(log, "deferred until next pass", run)
            self.assertEqual(run.result(timeout=5).returncode, 0)
        self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)

    def test_heavy_repo_lock_respects_an_external_pid_and_reclaims_it_after_exit(self):
        self.drop_brief()
        lock = self.loom / "run/heavy-repos/example+repo.lock"
        lock.mkdir(parents=True)
        env = dict(LOOM_HEAVY_REPOS="example/repo", LOOM_CHECK_SLOT_WAIT="0")
        with subprocess.Popen(["sleep", "60"]) as other:
            try:
                (lock / "pid").write_text(str(other.pid) + "\n")
                self.assertEqual(self.run_lane(**env).returncode, 0)
                self.assertEqual((self.inbox / "T042-fix-the-thing.md").read_text(), BRIEF)
                self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
                self.assertEqual((lock / "pid").read_text().strip(), str(other.pid))
            finally:
                other.terminate()
        self.assertEqual(self.run_lane(**env).returncode, 0)
        self.assertTrue((self.inbox / "done/T042-fix-the-thing.md").exists())
        self.assertFalse(lock.exists())

    def wait_for_slot_log(self, text, seconds=20):
        log = Path(self._tmp.name) / "slots.log"
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if log.exists() and text in log.read_text():
                return True
            time.sleep(0.05)
        return False

    def check_waits_for_load_then_takes_the_slot(self, high, name, **limits):
        """One free slot and a load reading above a limit: the check waits,
        takes nothing, and takes the slot once the reading falls."""
        tmp = Path(self._tmp.name)
        marks = tmp / "marks"
        load = self.load_file(*high)
        proc = self.slot_script('acquire_check_slot || exit 3\necho got >> "$MARKS"\n'
                                'cat "$CHECK_SLOT_HELD/pid" > /dev/null || exit 4\n',
                                LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_POLL="0.1", LOOM_CHECK_SLOT_WAIT="60",
                                LOOM_CHECK_LOAD_FILE=str(load), MARKS=str(marks), **limits)
        try:
            self.assertTrue(self.wait_for_slot_log("waiting for host load"),
                            "the check never waited for load")
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "the check ended while the load was high")
            self.assertFalse(marks.exists())
            self.assertFalse((self.loom / "run" / "check-slots" / "slot-1").exists())
            self.load_file("2.00", "2.00")
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(marks.read_text().split(), ["got"])
        log = (tmp / "slots.log").read_text()
        self.assertIn(f"{name} load", log)
        self.assertNotIn("waiting for a check slot", log)
        self.assertIn("got check slot 1", log)
        self.assertIn("(waited for host load)", log)

    def test_a_check_waits_with_a_free_slot_while_the_one_minute_load_is_high(self):
        # Three lane checks alone took a 12-core host to a 1-minute load of
        # 31.5 with every slot granted the moment it was free (#3279).
        self.check_waits_for_load_then_takes_the_slot(("31.50", "2.00"), "1-minute",
                                                      LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")

    def test_a_check_waits_with_a_free_slot_while_the_five_minute_load_is_high(self):
        self.check_waits_for_load_then_takes_the_slot(("2.00", "19.50"), "5-minute",
                                                      LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")

    def test_the_load_limits_default_to_24_and_18(self):
        text = RUNNER.read_text()
        funcs = re.search(r"^CHECK_SLOTS=.*?^release_check_slot\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        out = subprocess.run(["bash", "-c", funcs + 'echo "$CHECK_LOAD_1M $CHECK_LOAD_5M"\n'],
                             env={"PATH": "/usr/bin:/bin", "LOOM_ROOT": str(RUNNER.parent.parent), "LOOM_HOME": str(self.loom)},
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "24 18", out.stderr)

    def test_a_load_limit_of_zero_turns_that_limit_off(self):
        tmp = Path(self._tmp.name)
        load = self.load_file("99.00", "99.00")
        body = 'acquire_check_slot || exit 3\nrelease_check_slot\n'
        both_off = self.slot_script(body, LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                    LOOM_CHECK_SLOT_POLL="0.1", LOOM_CHECK_LOAD_FILE=str(load),
                                    LOOM_CHECK_LOAD_1M="0", LOOM_CHECK_LOAD_5M="0")
        out, err = both_off.communicate(timeout=30)
        self.assertEqual(both_off.returncode, 0, err)
        # Each limit is off alone: the other one still reads its own average.
        self.load_file("99.00", "2.00")
        one_off = self.slot_script(body, LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                   LOOM_CHECK_SLOT_POLL="0.1", LOOM_CHECK_LOAD_FILE=str(load),
                                   LOOM_CHECK_LOAD_1M="0", LOOM_CHECK_LOAD_5M="18")
        out, err = one_off.communicate(timeout=30)
        self.assertEqual(one_off.returncode, 0, err)
        self.load_file("2.00", "99.00")
        five_off = self.slot_script(body, LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                    LOOM_CHECK_SLOT_POLL="0.1", LOOM_CHECK_LOAD_FILE=str(load),
                                    LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="0")
        out, err = five_off.communicate(timeout=30)
        self.assertEqual(five_off.returncode, 0, err)
        log = tmp / "slots.log"
        self.assertNotIn("waiting", log.read_text() if log.exists() else "")
        # The same reading holds the slot once the limit is back on.
        held = self.slot_script(body, LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                LOOM_CHECK_SLOT_POLL="0.1", LOOM_CHECK_LOAD_FILE=str(load),
                                LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")
        out, err = held.communicate(timeout=30)
        self.assertEqual(held.returncode, 3, err)

    def test_a_host_whose_load_cannot_be_read_takes_the_slot_and_says_so(self):
        tmp = Path(self._tmp.name)
        unreadable = tmp / "loadavg"
        unreadable.write_text("not a load reading\n")
        proc = self.slot_script('acquire_check_slot || exit 3\nrelease_check_slot\n',
                                LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1", LOOM_CHECK_SLOT_POLL="0.1",
                                LOOM_CHECK_LOAD_FILE=str(unreadable),
                                LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("host load could not be read", (tmp / "slots.log").read_text())

    def test_a_load_wait_that_runs_out_is_exit_75_with_a_log_line_naming_load(self):
        tmp = Path(self._tmp.name)
        load = self.load_file("31.50", "2.00")
        text = RUNNER.read_text()
        contract_run = re.search(r"^contract_run\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        proc = self.slot_script(contract_run + 'contract_run_sandboxed() { echo ran; }\n'
                                'contract_run "true"\necho "rc $?"\n',
                                LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1", LOOM_CHECK_SLOT_POLL="0.2",
                                LOOM_CHECK_LOAD_FILE=str(load),
                                LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.split("\n")[:-1], ["rc 75"], err)
        log = (tmp / "slots.log").read_text()
        self.assertIn("waiting for host load", log)
        self.assertIn("1-minute load 31.50 is above 24", log)
        self.assertIn("host load stayed high", log)
        self.assertFalse((self.loom / "run" / "check-slots" / "slot-1").exists())

    def test_a_lane_whose_load_wait_runs_out_parks_transient_without_an_incident(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief(text=self.BASE_CHECK_BRIEF)
        load = self.load_file("31.50", "2.00")
        result = self.run_contract_lane(LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                        LOOM_CHECK_SLOT_POLL="0.2", LOOM_CHECK_LOAD_FILE=str(load),
                                        LOOM_CHECK_LOAD_1M="24", LOOM_CHECK_LOAD_5M="18")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("waiting for host load", log)
        self.assertIn("host load stayed high (1-minute load 31.50 is above 24)", log)
        self.assertIn("failed: [transient]", log)
        self.assertNotIn("failed: [factory]", log)
        self.assertFalse(list((self.loom / "state" / "incidents").glob("*base-check")))
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        slots = self.loom / "run" / "check-slots"
        self.assertEqual(list(slots.iterdir()) if slots.exists() else [], [])

    def test_a_slot_another_job_holds_is_respected_while_its_pid_lives_and_reclaimed_after(self):
        # The protocol docs/LANES.md states for any job on the host: a
        # directory slot-N under run/check-slots holding the holder's pid.
        slots = self.loom / "run" / "check-slots"
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        (slots / "slot-1").mkdir(parents=True)
        (slots / "slot-1" / "pid").write_text(f"{other.pid}\n")
        body = 'acquire_check_slot\necho "rc $? ${CHECK_SLOT_HELD##*/}"\n'
        env = {"LOOM_CHECK_SLOTS": "1", "LOOM_CHECK_SLOT_WAIT": "1", "LOOM_CHECK_SLOT_POLL": "0.2"}
        proc = self.slot_script(body, **env)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.strip(), "rc 1", err)
        self.assertEqual((slots / "slot-1" / "pid").read_text().strip(), str(other.pid))
        other.kill()
        other.wait()
        proc = self.slot_script(body + 'cat "$CHECK_SLOT_HELD/pid"\n', **env)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.split()[:3], ["rc", "0", "slot-1"], err)
        self.assertNotEqual(out.split()[3], str(other.pid))
        self.assertIn(f"held by pid {other.pid}, which is gone; reclaimed",
                      (Path(self._tmp.name) / "slots.log").read_text())

    def test_two_checks_at_once_run_one_at_a_time_with_one_slot(self):
        # Fifteen lanes each started a full suite at once and drove the host
        # to load 130 (2026-11-07). One slot makes two checks take turns.
        # A clean acquisition on macOS must also work without Python.
        setup = "python3() { return 1; }\n" if sys.platform == "darwin" else ""
        self.assert_check_slots_serialize(setup=setup)

    def test_check_slots_serialize_when_mkdir_reports_a_false_success(self):
        # Affected uutils mkdir: both callers see an absent slot, then the
        # loser of mkdir(2) reports success because the directory now exists.
        race = Path(self._tmp.name) / "mkdir-race"
        race.mkdir()
        self.assert_check_slots_serialize(
            setup=r"""
CHECK_SLOT_SYSTEM=Linux
OSTYPE=darwin
mkdir() {
    if [ "$#" -ne 1 ] || [ "$1" != "$CHECK_SLOT_DIR/slot-1" ]; then
        command mkdir "$@"
        return
    fi
    [ ! -d "$1" ] || return 1
    touch "$MKDIR_RACE/$$"
    while [ "$(find "$MKDIR_RACE" -type f | wc -l)" -lt 2 ]; do sleep 0.01; done
    command mkdir "$1" 2>/dev/null || [ -d "$1" ]
}
""",
            MKDIR_RACE=str(race),
        )

    def assert_check_slots_serialize(self, *, setup="", **extra_env):
        tmp = Path(self._tmp.name)
        marks = tmp / "marks"
        body = ('acquire_check_slot || exit 3\n'
                'echo "start" >> "$MARKS"\n'
                'deadline=$((SECONDS + 10))\n'
                'while [ "$SECONDS" -lt "$deadline" ] && '
                '! grep -q "waiting for a check slot" "$LOG" 2>/dev/null && '
                '[ "$(wc -l < "$MARKS")" -lt 2 ]; do sleep 0.02; done\n'
                'echo "end" >> "$MARKS"\nrelease_check_slot\n')
        env = {"LOOM_CHECK_SLOTS": "1", "LOOM_CHECK_SLOT_POLL": "0.1",
               "LOOM_CHECK_SLOT_WAIT": "15", "MARKS": str(marks)}
        procs = [self.slot_script(body, setup=setup, **env, **extra_env) for _ in range(2)]
        outcomes = []
        try:
            for proc in procs:
                _, err = proc.communicate(timeout=30)
                outcomes.append((proc.pid, proc.returncode, err))
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        log_path = tmp / "slots.log"
        slot_log = log_path.read_text() if log_path.exists() else ""
        detail = f"Processes (PID, exit, stderr): {outcomes!r}\nSlot log:\n{slot_log}"
        for _, returncode, _ in outcomes:
            self.assertEqual(returncode, 0, detail)
        events = marks.read_text().split()
        self.assertEqual(events, ["start", "end", "start", "end"], detail)
        self.assertIn("waiting for a check slot", slot_log, detail)
        self.assertEqual(list((self.loom / "run" / "check-slots").iterdir()), [], detail)

    def test_slots_default_to_three(self):
        body = ('echo "$CHECK_SLOTS"\n')
        proc = self.slot_script(body)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.strip(), "3", err)

    def test_a_slot_held_by_a_dead_pid_is_reclaimed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        stale = self.loom / "run" / "check-slots" / "slot-1"
        stale.mkdir(parents=True)
        (stale / "pid").write_text(f"{dead.pid}\n")
        proc = self.slot_script('acquire_check_slot || exit 3\ncat "$CHECK_SLOT_HELD/pid"\n',
                                LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="5")
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotEqual(out.strip(), str(dead.pid))
        self.assertIn("reclaimed", (Path(self._tmp.name) / "slots.log").read_text())

    def test_a_slot_held_by_a_live_pid_is_not_taken_and_the_wait_ends(self):
        live = self.loom / "run" / "check-slots" / "slot-1"
        live.mkdir(parents=True)
        (live / "pid").write_text(f"{os.getpid()}\n")
        proc = self.slot_script('acquire_check_slot\necho "rc $?"\n', LOOM_CHECK_SLOTS="1",
                                LOOM_CHECK_SLOT_WAIT="1", LOOM_CHECK_SLOT_POLL="0.2")
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.strip(), "rc 1", err)
        self.assertEqual((live / "pid").read_text().strip(), str(os.getpid()))
        self.assertIn("no check slot after", (Path(self._tmp.name) / "slots.log").read_text())

    def test_a_base_check_timeout_is_transient_without_an_incident(self):
        # A timeout under host load is no red base: it filed loom#2751-style
        # incidents for every lane on 2026-11-07.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract="interpreter: loom-test-python\ncheck: exit 124\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("failed: [transient]", log)
        self.assertNotIn("failed: [factory]", log)
        self.assertNotIn("then passed on a second run", log)
        self.assertFalse(list((self.loom / "state" / "incidents").glob("*base-check")))
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))

    def test_a_lane_that_gets_no_check_slot_parks_transient_without_an_incident(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief()
        held = self.loom / "run" / "check-slots" / "slot-1"
        held.mkdir(parents=True)
        (held / "pid").write_text(f"{os.getpid()}\n")
        result = self.run_contract_lane(LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1",
                                        LOOM_CHECK_SLOT_POLL="0.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.lane_log()
        self.assertIn("waiting for a check slot", log)
        self.assertIn("failed: [transient]", log)
        self.assertNotIn("failed: [factory]", log)
        self.assertFalse(list((self.loom / "state" / "incidents").glob("*base-check")))
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertEqual((held / "pid").read_text().strip(), str(os.getpid()))

    # LOOM_REMOTE_CHECKS: a public repo's final check runs through
    # remote-check.yml on GitHub's runners, asked for through the station, and
    # takes no host check slot. The contract below has no setup step and a
    # check that fails on the host (nothing prepares the tree), so a pass
    # proves the check never ran there. The station is the real
    # bus.remote_checks.RemoteChecks on a fake GitHub, tended by a thread.
    REMOTE_CONTRACT = "interpreter: loom-test-python\ncheck: test -f .prepared && loom-test-python check.py\n"
    REMOTE_ENV = {"LOOM_REMOTE_CHECKS": "1", "LOOM_REMOTE_CHECK_POLL": "0.2",
                  "LOOM_REMOTE_CHECK_WAIT": "6", "LOOM_REMOTE_CHECK_START_WAIT": "3"}
    STATION_ACTOR = "loom-station[bot]"
    GREEN_CHECKS = "completed success\ncompleted skipped\n"

    def fake_station(self, exit_code=0, failing=(), actor=None, finish=True):
        """A station thread: tends real RemoteChecks with a fake GitHub until
        stopped. Returns (stop, dispatched), the inputs of each dispatch."""
        class Dispatched(list):
            said = None

        dispatched = Dispatched()
        said = []
        outer = self

        class FakeGH:
            def rest(self, method, path, body=None, ok=()):
                if method == "POST" and path.endswith("/remote-check.yml/dispatches"):
                    dispatched.append(body["inputs"])
                    return Response(200, {"workflow_run_id": 777})
                if path.endswith("/actions/runs/777"):
                    done = finish
                    return Response(200, {
                        "head_branch": "main", "event": "workflow_dispatch",
                        "path": ".github/workflows/remote-check.yml@refs/heads/main",
                        "triggering_actor": {"login": actor or outer.STATION_ACTOR},
                        "status": "completed" if done else "in_progress",
                        "conclusion": ("success" if exit_code == 0 else "failure") if done else None})
                if path.endswith("/actions/runs/777/artifacts"):
                    return Response(200, {"artifacts": [
                        {"id": 9, "name": remote_checks.ARTIFACT_PREFIX + dispatched[-1]["run_id"],
                         "expired": False}]})
                if path.endswith("/actions/artifacts/9/zip"):
                    return Response(302, None, headers={"location": "https://example.invalid/zip"})
                raise AssertionError((method, path))

        def fetch(_url):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("result.json", json.dumps({"exit": exit_code, "failing": list(failing)}))
            return buf.getvalue()

        stop = threading.Event()

        def run():
            while not stop.is_set():
                remote_checks.RemoteChecks(
                    FakeGH(), str(self.loom), "example/loom", lambda repo: True, said.append,
                    actor=self.STATION_ACTOR, fetch=fetch).tend()
                stop.wait(0.2)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self._stations.append((stop, thread))
        dispatched.said = said
        return stop, dispatched

    def run_remote(self, contract=None, hold_slot=False, station=None, **env):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract=contract or CONTRACT)
        self.drop_brief()
        if hold_slot:
            held = self.loom / "run" / "check-slots" / "slot-1"
            held.mkdir(parents=True)
            (held / "pid").write_text(f"{os.getpid()}\n")
            env.update(LOOM_CHECK_SLOTS="1", LOOM_CHECK_SLOT_WAIT="1", LOOM_CHECK_SLOT_POLL="0.2")
        result = self.run_contract_lane(**{**self.REMOTE_ENV, **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.lane_log()

    def test_remote_checks_on_a_public_repo_take_no_check_slot(self):
        _, dispatched = self.fake_station()
        log = self.run_remote(contract=self.REMOTE_CONTRACT, hold_slot=True, FAKE_GH_CHECKS=self.GREEN_CHECKS)
        self.assertNotIn("waiting for a check slot", log)
        self.assertNotIn("failed:", log)
        self.assertIn("base check not run: GitHub's checks passed", log)
        self.assertIn("final check left to the remote check", log)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]["repo"], "example/repo")
        self.assertEqual(dispatched[0]["check"], "test -f .prepared && loom-test-python check.py")
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), log)
        self.assertIn("refs/heads/loom/T042-fix-the-thing", self.remote_heads())

    def run_remote_fix_base(self, checks, advance_default=False, **env):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract="check: echo HOST_BASE_CHECK\n")
        name, head = self.fix_brief(with_head=True)
        if advance_default:
            self.advance_main("main.txt", "updated default branch\n")
        result = self.run_contract_lane(
            **{"LOOM_REMOTE_CHECKS": "1", "FAKE_GH_CHECKS": checks,
               "FAKE_AGENT": "say", "FAKE_EXIT": "1", "FAKE_OUT": "agent started", **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        baseline = next(row for row in records if row["phase"] == "baseline")
        self.assertEqual(baseline["revision"], head)
        self.assertTrue(any(c.startswith("codex ") for c in self.calls()))
        return self.run_log(name + ".log"), baseline

    def test_fix_round_uses_github_base_verdict_without_a_host_check(self):
        log, baseline = self.run_remote_fix_base(self.GREEN_CHECKS)
        self.assertNotIn("HOST_BASE_CHECK\n", log)
        self.assertIn("GitHub", baseline["detail"])
        self.assertTrue(baseline["ok"])
        self.assertEqual(baseline["exit"], 0)
        self.assertTrue(any(f"/commits/{baseline['revision']}/check-runs?" in call
                            for call in self.calls()))

    def test_fix_round_without_head_checks_records_the_host_base_verdict(self):
        log, baseline = self.run_remote_fix_base("")
        self.assertIn("HOST_BASE_CHECK\n", log)
        self.assertIn("host", baseline["detail"])
        self.assertTrue(baseline["ok"])

    def test_fix_round_ignores_failed_review_when_ci_passed(self):
        log, baseline = self.run_remote_fix_base(
            "completed success\tunittest\ncompleted failure\tGrug - Elder\n")
        self.assertNotIn("HOST_BASE_CHECK\n", log)
        self.assertIn("GitHub", baseline["detail"])
        self.assertTrue(baseline["ok"])
        self.assertEqual(baseline["exit"], 0)

    def test_fix_round_with_only_review_checks_runs_host_base_check(self):
        log, baseline = self.run_remote_fix_base(
            "completed success\tGrug - Elder\ncompleted success\tGrug - Chief\n")
        self.assertIn("HOST_BASE_CHECK\n", log)
        self.assertIn("host", baseline["detail"])

    def test_fix_round_reads_the_pr_head_checks_after_merging_the_default_branch(self):
        log, baseline = self.run_remote_fix_base(self.GREEN_CHECKS, advance_default=True)
        self.assertNotIn("HOST_BASE_CHECK\n", log)
        self.assertIn("GitHub", baseline["detail"])
        self.assertTrue(any(f"/commits/{baseline['revision']}/check-runs?" in call
                            for call in self.calls()))

    def test_cluster_fix_round_reads_existing_github_checks(self):
        log, baseline = self.run_remote_fix_base(self.GREEN_CHECKS, LOOM_CLUSTER_RUNNER="1")
        self.assertNotIn("HOST_BASE_CHECK\n", log)
        self.assertIn("GitHub", baseline["detail"])

    def test_fix_round_consumes_a_red_github_verdict_before_the_default_gate(self):
        log, baseline = self.run_remote_fix_base("completed failure\n")
        self.assertEqual(baseline["exit"], 1)
        self.assertFalse(baseline["ok"])
        self.assertIn("GitHub", baseline["detail"])
        # Only the default branch runs on the host; its pass allows the agent.
        self.assertEqual(log.count("HOST_BASE_CHECK\n"), 1)

    def test_fix_round_with_pending_head_checks_uses_the_host(self):
        log, baseline = self.run_remote_fix_base("completed success\nin_progress null\n")
        self.assertIn("HOST_BASE_CHECK\n", log)
        self.assertIn("host", baseline["detail"])

    def test_private_fix_round_keeps_the_host_base_check(self):
        log, baseline = self.run_remote_fix_base(self.GREEN_CHECKS, FAKE_GH_PRIVATE="true")
        self.assertIn("HOST_BASE_CHECK\n", log)
        self.assertIn("host", baseline["detail"])
        self.assertFalse(any("/check-runs?" in call for call in self.calls()))

    def test_fix_round_with_remote_checks_off_keeps_the_host_base_check(self):
        log, baseline = self.run_remote_fix_base(self.GREEN_CHECKS, LOOM_REMOTE_CHECKS="0")
        self.assertIn("HOST_BASE_CHECK\n", log)
        self.assertIn("host", baseline["detail"])
        self.assertFalse(any("/check-runs?" in call for call in self.calls()))

    def test_remote_checks_on_a_private_repo_still_take_a_check_slot(self):
        _, dispatched = self.fake_station()
        log = self.run_remote(contract=self.REMOTE_CONTRACT, hold_slot=True,
                              FAKE_GH_CHECKS=self.GREEN_CHECKS, FAKE_GH_PRIVATE="true")
        self.assertIn("waiting for a check slot", log)
        self.assertIn("failed: [transient]", log)
        self.assertNotIn("final check left to the remote check", log)
        self.assertEqual(dispatched, [])
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_remote_checks_stay_off_unless_set(self):
        _, dispatched = self.fake_station()
        log = self.run_remote(contract=self.REMOTE_CONTRACT, hold_slot=True,
                              FAKE_GH_CHECKS=self.GREEN_CHECKS, LOOM_REMOTE_CHECKS="0")
        self.assertIn("waiting for a check slot", log)
        self.assertEqual(dispatched, [])

    def test_a_red_remote_check_feeds_the_failing_test_names_to_the_repair_round(self):
        cwd = Path(self._tmp.name)
        (cwd / "test_casea").touch()
        _, dispatched = self.fake_station(exit_code=1, failing=["tests.test_a.ATest.test_x", "test_case[a]"])
        log = self.run_remote(cwd=cwd, FAKE_GH_CHECKS="")
        self.assertEqual(len(dispatched), 1)
        self.assertIn("failed: [work]", log)
        self.assertIn("the remote check was red", log)
        self.assertIn("(failing: tests.test_a.ATest.test_x, test_case[a])", log)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))
        self.assertIn("unvalidated", self.remote_heads())
        self.assertNotIn("refs/heads/loom/T042-fix-the-thing\n", self.remote_heads())

    def test_a_remote_check_that_never_finishes_falls_back_to_the_local_check_and_slot(self):
        _, dispatched = self.fake_station(finish=False)
        log = self.run_remote(FAKE_GH_CHECKS="", LOOM_REMOTE_CHECK_WAIT="3")
        self.assertEqual(len(dispatched), 1)
        self.assertIn("no result in time", log)
        self.assertIn("running the check on the host", log)
        self.assertNotIn("failed:", log)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), log)
        finals = [r for r in self.records() if r["phase"] == "final"]
        self.assertEqual(len(finals), 2, finals)
        self.assertIn("left to the remote check", finals[0]["detail"])
        self.assertNotIn("remote check", finals[1]["detail"])

    def test_a_station_that_never_answers_falls_back_to_the_local_check(self):
        log = self.run_remote(FAKE_GH_CHECKS="", LOOM_REMOTE_CHECK_START_WAIT="1")
        self.assertIn("the station did not pick up the request", log)
        self.assertTrue(any(c.startswith("gh pr create") for c in self.calls()), log)

    def test_a_run_by_someone_else_is_ignored_and_the_check_runs_on_the_host(self):
        # The run claims a pass, but its trigger is not the station's App: the
        # lane runs the host check, which fails here, so nothing is opened.
        _, dispatched = self.fake_station(actor="someone-else", exit_code=0)
        log = self.run_remote(contract=self.REMOTE_CONTRACT, FAKE_GH_CHECKS=self.GREEN_CHECKS)
        self.assertEqual(len(dispatched), 1)
        self.assertIn("not the station's App", " ".join(dispatched.said))
        self.assertIn("running the check on the host", log)
        self.assertFalse(any(c.startswith("gh pr create") for c in self.calls()))

    def test_a_lane_run_releases_its_check_slot(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief()
        result = self.run_contract_lane(LOOM_CHECK_SLOTS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.loom / "run" / "check-slots").iterdir()), [])

    def test_a_base_check_terminated_by_sigterm_is_transient_without_an_incident(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        contract = ("interpreter: loom-test-python\n"
                    "check: kill -TERM $$\n")
        self.contract_repo(contract=contract)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertIn("failed: [transient]", self.lane_log())
        self.assertNotIn("failed: [factory]", self.lane_log())
        self.assertFalse(list((self.loom / "state" / "incidents").glob("*base-check")))

    def test_a_base_check_incident_is_recorded_then_closed_when_the_check_passes(self):
        # A stub sandbox: these tests run inside a lane's own check sandbox,
        # where a nested sandbox-exec fails and red-checked loom's base
        # (2026-10-19).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        red = ("interpreter: loom-test-python\n"
               "check: loom-test-python -c 'import sys; sys.exit(2)'\n")
        self.contract_repo(contract=red)
        self.drop_brief()
        self.run_contract_lane()
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        self.assertEqual(marker.read_text().strip(), "99")
        self.assertFalse(any(c.startswith("gh issue close") for c in self.calls()))

    def test_a_passing_base_check_closes_the_repos_open_incident(self):
        # Nothing closed incidents: 16 tickets sat held behind five whose
        # checks passed again for hours (2026-10-19).
        # A stub sandbox: these tests run inside a lane's own check sandbox,
        # where a nested sandbox-exec fails and red-checked loom's base
        # (2026-10-19).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("41\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        closes = [c for c in self.calls() if c.startswith("gh issue close")]
        self.assertEqual(len(closes), 1, self.calls())
        self.assertIn("--repo quadseven/loom 41", closes[0])
        self.assertFalse(marker.exists())

    def test_an_incident_close_shadow_mode_holds_is_not_sent_and_kept(self):
        # Shadow mode (bus/shadow.py): the close asks the gh guard first, which
        # reads the issue; one that is not a factory incident stays open.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("41\n")
        self.drop_brief()
        result = self.run_contract_lane(FAKE_GH_ISSUE_LABEL="loom:invariant")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh api repos/quadseven/loom/issues/41", self.calls())
        self.assertFalse(any(c.startswith("gh issue close") for c in self.calls()))
        self.assertTrue(marker.exists())

    def test_a_green_fix_branch_does_not_close_an_incident(self):
        # A fix round's tree holds the agent's unmerged edits: only the trusted
        # default branch passing may clear an incident.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.fix_brief()
        marker = self.loom / "state" / "incidents" / "example_repo-base-check"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("41\n")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("gh issue close") for c in self.calls()))
        self.assertTrue(marker.exists())

    def test_the_default_branch_check_runs_in_a_tree_with_its_own_git_directory(self):
        # A worktree's .git is a file naming the fix tree's .git, which the
        # check sandbox cannot read: loom's metrics tests run git ls-files and
        # failed there, a false base-check incident each fix round (2026-10-19).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract=CONTRACT.replace(
            "check: test -f .prepared", "check: test -d .git && git ls-files check.py | grep -q . && test -f .prepared"))
        name, _ = self.fix_brief()
        work = Path(self._tmp.name) / "pr-work"
        (work / "fix.txt").write_text("broken\n")
        git("add", "fix.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "Break check", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()),
                         self.run_log(name + ".log"))
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        default = next(r for r in records if r["phase"] == "default-baseline")
        self.assertEqual(default["exit"], 0)
        self.assertFalse(list(self.loom.glob("**/*-default-check")))

    def test_a_conflicting_fix_round_checks_a_default_branch_its_shallow_clone_never_held(self):
        # The fix tree is a shallow clone, so `git clone --local` of it falls
        # back to a plain clone that copies branches but not origin/main.
        # With main past the conflicting fix branch, the default branch
        # commit was missing and every such round failed setup before its
        # agent could resolve the conflict (2026-10-20). No setup
        # step: a conflicting round runs setup only in the default tree.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract=CONTRACT.replace(
            "setup: loom-test-python -c 'open(\".prepared\", \"w\").write(\"ok\")'\n", "").replace(
            "test -f .prepared && ", ""))
        # A local clone ignores --depth, so the tree is shallow only through
        # update_fix_branch's depth 200 fetch: the default branch needs more
        # history than that.
        deep = Path(self._tmp.name) / "deep-work"
        git("clone", "-q", str(self.remote), str(deep))
        for i in range(210):
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-q", "--allow-empty", "-m", "main %d" % i, cwd=deep)
        git("push", "-q", "origin", "main", cwd=deep)
        name, _ = self.fix_brief()
        self.advance_main("first.txt", "main's version\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING + "printf 'both kept\\n' > first.txt\n")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.run_log(name + ".log")
        self.assertIn("shallow", log)
        self.assertNotIn("could not check out the default branch", log)
        self.assertIn("agent saw conflicts", self.calls())
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        default = next(r for r in records if r["phase"] == "default-baseline")
        self.assertEqual((default["exit"], default["revision"]), (0, self.remote_head("main")))
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists())

    def test_a_default_branch_checkout_that_still_fails_is_a_factory_incident_not_work(self):
        # A [work] failure here spent a ladder attempt, and counted toward
        # the runaway hold, for a fault in the runner's own clone (2026-10-20).
        # A pass-through sandbox-exec: on a host without one the lane stops at
        # sandbox_ready, before the default branch checkout this test fails.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        real_git = shutil.which("git")
        self.write_tool(self.bin / "git", "#!/bin/sh\ncase \" $* \" in *\" checkout -q --detach \"*) "
                        "echo 'fatal: unable to read tree' >&2; exit 128;; esac\n"
                        f"exec {shlex.quote(real_git)} \"$@\"\n")
        self.contract_repo(contract=CONTRACT.replace(
            "setup: loom-test-python -c 'open(\".prepared\", \"w\").write(\"ok\")'\n", "").replace(
            "test -f .prepared && ", ""))
        name, _ = self.fix_brief()
        self.advance_main("first.txt", "main's version\n")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        log = self.run_log(name + ".log")
        self.assertIn("failed: [factory] setup failed: could not check out the default branch", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("factory incident quadseven/loom#99", log)
        self.assertFalse(list(self.loom.glob("**/*-default-check")))

    def test_a_leftover_default_check_tree_is_removed_before_checkout(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract=CONTRACT.replace(
            "setup: loom-test-python -c 'open(\".prepared\", \"w\").write(\"ok\")'\n", "").replace(
            "test -f .prepared && ", ""))
        name, _ = self.fix_brief()
        work = Path(self._tmp.name) / "pr-work"
        (work / "fix.txt").write_text("broken\n")
        git("add", "fix.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "Break check", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        self.advance_main("main.txt", "new main\n")
        leftover = self.loom / "worktrees" / (name + "-default-check")
        leftover.mkdir(parents=True)
        (leftover / "stale.txt").write_text("interrupted clone\n")
        self.write_tool(self.bin / "codex", self.AGENT_NOTHING.replace(
            "cat > /dev/null", "test -f main.txt || exit 9\n"
            "echo 'agent saw default branch' >> \"$FAKE_LOG\"\n"
            "cat > /dev/null"))
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent saw default branch", self.calls(), self.run_log(name + ".log"))
        self.assertNotIn("could not check out the default branch", self.run_log(name + ".log"))
        self.assertFalse(leftover.exists())
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        default = next(row for row in records if row["phase"] == "default-baseline")
        self.assertEqual((default["exit"], default["revision"]), (0, self.remote_head("main")))

    def test_a_leftover_default_check_tree_removal_failure_is_setup_not_work(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        real_rm = shutil.which("rm")
        self.write_tool(self.bin / "rm", "#!/bin/sh\n"
                        "case \"$*\" in *-default-check*) echo 'rm denied' >&2; exit 1;; esac\n"
                        f"exec {shlex.quote(real_rm)} \"$@\"\n")
        self.contract_repo(contract=CONTRACT.replace(
            "setup: loom-test-python -c 'open(\".prepared\", \"w\").write(\"ok\")'\n", "").replace(
            "test -f .prepared && ", ""))
        name, _ = self.fix_brief()
        work = Path(self._tmp.name) / "pr-work"
        (work / "fix.txt").write_text("broken\n")
        git("add", "fix.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "Break check", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        self.advance_main("main.txt", "new main\n")
        leftover = self.loom / "worktrees" / (name + "-default-check")
        leftover.mkdir(parents=True)
        (leftover / "stale.txt").write_text("interrupted clone\n")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        log = self.run_log(name + ".log")
        self.assertIn("could not check out the default branch for validation", log)
        self.assertIn("failed: [factory] setup failed:", log)
        self.assertNotIn("failed: [work]", log)
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertIn("factory incident quadseven/loom#99", log)

    def test_a_red_fix_head_on_green_main_reaches_the_agent_without_an_incident(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(contract=CONTRACT.replace(
            "loom-test-python check.py", "{ test ! -f source.txt || cmp -s source.txt fix.txt; }"))
        name, _ = self.fix_brief()
        work = Path(self._tmp.name) / "pr-work"
        (work / "source.txt").write_text("fixed\n")
        git("add", "source.txt", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "Update source without regenerating fix.txt", cwd=work)
        git("push", "-q", "origin", self.FIX_BRANCH, cwd=work)
        self.advance_main("main.txt", "new main\n")
        main = self.remote_head("main")
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null", "case \"$*\" in *'On the fix branch it exited 1'*) ;; *) exit 9 ;; esac\n"
            "test -f main.txt || exit 9\n"
            "echo 'agent saw red check on merged main' >> \"$FAKE_LOG\"\n"
            "cat > /dev/null"))
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists(), self.run_log(name + ".log"))
        self.assertIn("agent saw red check on merged main", self.calls())
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()))
        self.assertFalse((self.loom / "state" / "factory_held.json").exists())
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        baseline = next(r for r in records if r["phase"] == "baseline")
        self.assertEqual(baseline["exit"], 1)
        self.assertNotEqual(baseline["revision"], main)
        default = next(r for r in records if r["phase"] == "default-baseline")
        self.assertEqual((default["exit"], default["revision"]), (0, main))
        ancestor = subprocess.run(["git", "--git-dir", str(self.remote), "merge-base",
                                   "--is-ancestor", main, self.FIX_BRANCH])
        self.assertEqual(ancestor.returncode, 0)

    def test_a_missing_tool_on_the_fix_branch_only_reaches_the_agent(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract(
            "test ! -f first.txt || grep -qx fixed fix.txt || loom-test-missing-tool"))
        name, _ = self.fix_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / (name + ".md")).exists(), self.run_log(name + ".log"))
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()))

    def test_a_cluster_runner_files_no_incident_for_a_red_base_check(self):
        # On a cluster runner a red base check is often the runner image (a
        # missing tool), and the station sends the ticket to another lane,
        # which files the incident if the base is red there too. Filed from
        # the runner, the incident held nothing and waited for a person to
        # close it (three on 2026-10-27).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        name, _ = self.fix_brief()
        self.advance_main("fix.txt", "broken\n")
        result = self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        log = self.run_log(name + ".log")
        self.assertIn("base check exited 1 on the", log)
        self.assertIn("[factory]", log)
        self.assertFalse(any(c.startswith("gh issue create") for c in self.calls()))

    def test_the_openrouter_free_slot_reaches_its_gateway_route_with_no_key(self):
        # The gateway holds the key and serves only :free models, so the agent
        # has no key to read (loom#2413). Asked of the runner itself: a free
        # slot's URL is the gateway's route pinned to its provider.
        script = ('LOOM_FREE_GATEWAY_URL=http://gw:8080 SLOT=free-openrouter LANE=free; '
                  'eval "$(sed -n "/^setting_var()/,/^}/p" "$1")"; '
                  'lane_setting URL')
        out = subprocess.run(["bash", "-c", script, "_", str(RUNNER)],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, "http://gw:8080/free-public/openrouter/v1")

    def red_base_contract(self, check):
        return "interpreter: loom-test-python\nsubmodules: yes\ncheck: %s\n" % check

    def test_a_base_failure_on_a_cluster_runner_names_the_failing_tests(self):
        # Nothing recorded why: 49 base failures on one repo held an empty
        # detail, and the test output sat unread in a sealed log (loom#2418).
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract(
            "printf 'ERROR: test_one (test_mod.ThingTest.test_one)\\ntext\\n"
            "FAIL: test_two (test_mod.ThingTest.test_two)\\n'; exit 1"))
        self.drop_brief()
        result = self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [r for r in self.records() if r["phase"] == "baseline"]
        self.assertEqual([r["exit"] for r in rows], [1, 1])
        for row in rows:
            self.assertIn("test_mod.ThingTest.test_one", row["detail"])
            self.assertIn("test_mod.ThingTest.test_two", row["detail"])
        self.assertIn("second run after exit 1", rows[1]["detail"])

    def test_a_base_check_that_cannot_find_its_tool_names_the_tool(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract("no-such-tool-here test"))
        self.drop_brief()
        self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        row = next(r for r in self.records() if r["phase"] == "baseline")
        self.assertEqual(row["exit"], 127)
        self.assertIn("missing no-such-tool-here", row["detail"])

    def test_a_red_base_with_no_test_names_records_its_last_line(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract("echo the build broke here; exit 2"))
        self.drop_brief()
        self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        row = next(r for r in self.records() if r["phase"] == "baseline")
        self.assertIn("the build broke here", row["detail"])

    def test_a_cluster_run_marks_that_its_agent_started(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo()
        self.drop_brief()
        self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        self.assertTrue((self.loom / "logs" / "codex" / "T042-fix-the-thing.agent-ran").exists())

    def test_a_cluster_run_stopped_before_its_agent_leaves_no_mark(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract("exit 1"))
        self.drop_brief()
        self.run_contract_lane(LOOM_CLUSTER_RUNNER="1")
        self.assertFalse((self.loom / "logs" / "codex" / "T042-fix-the-thing.agent-ran").exists())

    def test_a_red_default_branch_on_a_fix_round_files_a_base_check_incident(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.contract_repo(self.red_base_contract(
            'echo "error: $(cat first.txt 2>/dev/null || cat fix.txt)"; exit 1'))
        name, _ = self.fix_brief()
        self.advance_main("fix.txt", "broken\n")
        main = self.remote_head("main")
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / (name + ".md")).exists())
        self.assertFalse(any(c.startswith("codex ") for c in self.calls()))
        self.assertIn("base check exited 1", self.run_log(name + ".log"))
        self.assertTrue(any(c.startswith("gh issue create") for c in self.calls()))
        body = Path(f"{self.body}.issue").read_text()
        self.assertIn("Kind: base-check", body)
        self.assertIn(f"Checked commit: {main}", body)
        self.assertIn("\nerror: broken", body)
        self.assertNotIn("\nerror: first try", body)
        records = [json.loads(line) for line in (self.loom / "logs" / "codex" /
                   (name + ".validation.jsonl")).read_text().splitlines()]
        default = next(r for r in records if r["phase"] == "default-baseline")
        self.assertEqual((default["exit"], default["revision"]), (1, main))

    def test_a_fix_round_repair_reports_the_default_branch_result_to_the_agent(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        self.repair_incident()
        self.contract_repo(self.red_base_contract("grep -qx fixed fix.txt"))
        name, _ = self.fix_brief()
        brief = self.inbox / (name + ".md")
        brief.write_text(brief.read_text() + "\nRepairs incident: #7\n")
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            "cat > /dev/null", "case \"$*\" in *'On the default branch it exited 1'*) ;; *) exit 9 ;; esac\n"
            "cat > /dev/null"))
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / brief.name).exists(), self.run_log(name + ".log"))

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_final_check_the_environment_cannot_run_is_a_factory_incident(self):
        # The baseline passes; the check's binary is gone by the final run.
        contract = ("interpreter: loom-test-python\n"
                    "check: test ! -f fix.txt || loom-test-python-missing\n")
        self.contract_repo(contract=contract)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("failed: [factory]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("validation environment unavailable: the check exited 127", log)

    def test_a_contract_command_with_a_control_or_non_ascii_byte_is_a_setup_failure(self):
        self.contract_repo(contract=CONTRACT + "setup: true\x1b[2K; echo hidden\n")
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        self.assertFalse(any(c.startswith("codex") for c in self.calls()))
        self.assertIn("setup: and check: must be printable ASCII", self.lane_log())

    def test_contract_run_itself_refuses_an_unchecked_command(self):
        # The guard sits at the bash -c call too, not only in load_contract.
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("contract_command_ok", "contract_run_sandboxed"))
        tmp = Path(self._tmp.name)
        marker = tmp / "ran"
        fakes = tmp / "fakebin"
        fakes.mkdir()
        (fakes / "sandbox-exec").write_text('#!/bin/bash\nshift 2\nexec "$@"\n')
        (fakes / "sandbox-exec").chmod(0o755)
        (fakes / "timeout").write_text('#!/bin/bash\nshift\nexec "$@"\n')
        (fakes / "timeout").chmod(0o755)
        script = funcs + CHECK_UV_HELPERS + SANDBOX_HELPERS + 'sandbox_profile() { echo "(version 1)"; }\ncontract_run_sandboxed "$1"\n'
        env = {"PATH": f"{fakes}:/usr/bin:/bin", "LOG": str(tmp / "log"), "TREE": str(tmp),
               "CHECK_HOME": str(tmp), "CHECK_CLI": "bash", "CHECK_TIMEOUT": "30"}
        result = subprocess.run(["bash", "-c", script, "test", f"true\x1b[2K; touch {marker}"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 125, result.stderr)
        self.assertFalse(marker.exists())
        result = subprocess.run(["bash", "-c", script, "test", f"touch {marker}\n"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 125, result.stderr)
        self.assertFalse(marker.exists())
        result = subprocess.run(["bash", "-c", script, "test", f"touch {marker}"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())

    def test_contract_run_makes_uv_use_only_its_own_pythons(self):
        # An x86_64 python3 on PATH that the host could not run made every
        # muster check exit 2 on the base (2026-10-16); the check sets
        # UV_MANAGED_PYTHON, and nothing else of the runner's leaks in.
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("contract_command_ok", "contract_run_sandboxed"))
        tmp = Path(self._tmp.name)
        fakes = tmp / "fakebin"
        fakes.mkdir()
        (fakes / "sandbox-exec").write_text('#!/bin/bash\nshift 2\nexec "$@"\n')
        (fakes / "sandbox-exec").chmod(0o755)
        (fakes / "timeout").write_text('#!/bin/bash\nshift\nexec "$@"\n')
        (fakes / "timeout").chmod(0o755)
        script = funcs + CHECK_UV_HELPERS + SANDBOX_HELPERS + 'sandbox_profile() { echo "(version 1)"; }\ncontract_run_sandboxed "$1"\n'
        log = tmp / "log"
        env = {"PATH": f"{fakes}:/usr/bin:/bin", "LOG": str(log), "TREE": str(tmp),
               "CHECK_HOME": str(tmp), "CHECK_CLI": "bash", "CHECK_TIMEOUT": "30",
               "RUNNER_SECRET": "x"}
        result = subprocess.run(["bash", "-c", script, "test",
                                 "echo uv=${UV_MANAGED_PYTHON:-unset} secret=${RUNNER_SECRET:-unset}"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("uv=1 secret=unset", log.read_text())

    def test_contract_run_marks_the_check_sandbox_for_the_repos_tests(self):
        # Base checks failed only in the lane sandbox, which denies localhost,
        # on unittest suites that loopback-connect (2026-11-06). The check
        # sets LOOM_CHECK_SANDBOX=1 so such a test can skip there; the
        # runner's own value never reaches the check.
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("contract_command_ok", "contract_run_sandboxed"))
        tmp = Path(self._tmp.name)
        fakes = tmp / "fakebin"
        fakes.mkdir()
        (fakes / "sandbox-exec").write_text('#!/bin/bash\nshift 2\nexec "$@"\n')
        (fakes / "sandbox-exec").chmod(0o755)
        (fakes / "timeout").write_text('#!/bin/bash\nshift\nexec "$@"\n')
        (fakes / "timeout").chmod(0o755)
        script = funcs + CHECK_UV_HELPERS + SANDBOX_HELPERS + 'sandbox_profile() { echo "(version 1)"; }\ncontract_run_sandboxed "$1"\n'
        log = tmp / "log"
        env = {"PATH": f"{fakes}:/usr/bin:/bin", "LOG": str(log), "TREE": str(tmp),
               "CHECK_HOME": str(tmp), "CHECK_CLI": "bash", "CHECK_TIMEOUT": "30",
               "LOOM_CHECK_SANDBOX": "runner"}
        result = subprocess.run(["bash", "-c", script, "test",
                                 "echo marker=${LOOM_CHECK_SANDBOX:-unset}"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("marker=1", log.read_text())

    def test_contract_run_puts_uv_and_uvx_on_the_checks_path(self):
        # Every infra ticket held on the factory incident: the contract runs
        # `uvx` but the lane machine keeps uv outside the runner's PATH (in
        # ~/.local/bin), so the check exited 127 on the unmodified base.
        # With uvx only in a scratch .local/bin under the scratch home and
        # not on the caller's PATH, a contract check running `uvx --version`
        # exits 0; it fails on main.
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("contract_command_ok", "contract_run_sandboxed"))
        tmp = Path(self._tmp.name)
        localbin = tmp / "home" / ".local" / "bin"
        localbin.mkdir(parents=True)
        (localbin / "uvx").write_text('#!/bin/bash\necho "uvx 0.9.0 (scratch)"\n')
        (localbin / "uvx").chmod(0o755)
        fakes = tmp / "fakebin"
        fakes.mkdir()
        (fakes / "sandbox-exec").write_text('#!/bin/bash\nshift 2\nexec "$@"\n')
        (fakes / "sandbox-exec").chmod(0o755)
        (fakes / "timeout").write_text('#!/bin/bash\nshift\nexec "$@"\n')
        (fakes / "timeout").chmod(0o755)
        script = funcs + CHECK_UV_HELPERS + SANDBOX_HELPERS + 'sandbox_profile() { echo "(version 1)"; }\ncontract_run_sandboxed "$1"\n'
        log = tmp / "log"
        env = {"PATH": f"{fakes}:/usr/bin:/bin", "HOME": str(tmp / "home"), "LOG": str(log),
               "TREE": str(tmp), "CHECK_HOME": str(tmp), "CHECK_CLI": "bash",
               "CHECK_TIMEOUT": "30"}
        result = subprocess.run(["bash", "-c", script, "test", "uvx --version"],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("uvx 0.9.0 (scratch)", log.read_text())

    def test_final_validation_removes_an_untracked_agent_venv_before_uv_check(self):
        # The agent commits its change, then leaves an untracked environment
        # whose interpreter is unusable to the final sandbox.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        contract = "interpreter: loom-test-python\ncheck: test ! -e .venv && test -f fix.txt\n"
        self.contract_repo(contract=contract)
        self.drop_brief(text=BRIEF.replace("Make the thing work.",
                                           "Make the thing work. Leave a .venv for validation."))
        replacement = FAKE_AGENT.replace(
            'git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"',
            'git -c user.name=t -c user.email=t@example.invalid commit -qm "Fix the thing"\n'
            'echo /.venv >> .git/info/exclude\nmkdir -p .venv/bin\nprintf "blocked" > .venv/bin/python3')
        self.write_tool(self.bin / "codex", replacement)
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        self.assertFalse(self.records()[-1]["ok"] is False, self.lane_log())

    def final_retry_lane(self, exits):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        counter = Path(self._tmp.name) / "check-count"
        check = Path(self._tmp.name) / "flaky-check"
        cases = " ".join(f"{index}) exit {code} ;;" for index, code in enumerate(exits, 1))
        self.write_tool(check, "#!/bin/sh\n"
                        f"n=0; [ ! -f '{counter}' ] || n=$(cat '{counter}'); n=$((n+1)); "
                        f"echo $n > '{counter}'; case $n in {cases} esac; exit 0\n")
        self.contract_repo(contract=f"interpreter: loom-test-python\ncheck: {check}\n")
        self.drop_brief()
        return self.run_contract_lane()

    def test_final_check_retries_plain_failure_and_mentions_second_run_in_pr(self):
        result = self.final_retry_lane([0, 1, 0])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        finals = [record for record in self.records() if record["phase"] == "final"]
        self.assertEqual([record["exit"] for record in finals], [1, 0])
        self.assertEqual(finals[1]["detail"], "second run after exit 1")
        self.assertIn("final check passed on a second run", self.body.read_text())

    def test_final_check_fails_after_two_plain_failures(self):
        result = self.final_retry_lane([0, 1, 1])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        finals = [record for record in self.records() if record["phase"] == "final"]
        self.assertEqual([record["exit"] for record in finals], [1, 1])
        self.assertEqual(finals[1]["detail"], "second run after exit 1")
        self.assertIn("validation failed: the check exited 1", self.lane_log())

    def test_a_final_check_timeout_after_a_green_base_parks_transient(self):
        # loom#2799: host load, as often as a hung test; the station counts a
        # second check timeout in a row on the ticket as work.
        result = self.final_retry_lane([0, 124])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "failed" / "T042-fix-the-thing.md").exists())
        log = self.lane_log()
        self.assertIn("failed: [transient] validation failed: the check timed out after", log)
        self.assertNotIn("failed: [work]", log)

    def test_final_check_does_not_retry_timeout_environment_or_sigterm_exits(self):
        # Verify the full non-retry exit-code matrix via the final_validation
        # seam, then verify end-to-end wiring with one full final_retry_lane run.
        func = self.source_functions("final_validation")
        for code in (124, 125, 126, 127, 143):
            with self.subTest(exit=code):
                log = Path(self._tmp.name) / ("fv-%d.log" % code)
                log.touch()
                calls = Path(self._tmp.name) / ("fv-%d.calls" % code)
                script = (
                    'safe_git() { echo abcdef123456; }\n'
                    'remove_untracked_venvs() { return 0; }\n'
                    'validation_interpreter_denied() { return 1; }\n'
                    'tracked_changes() { return 0; }\n'
                    'failing_summary() { return 0; }\n'
                    'note_factory_incident() { return 0; }\n'
                    'record() { return 0; }\n'
                    'drop_check_home() { return 0; }\n'
                    f'contract_run() {{ echo "$1" >> "{calls}"; return {code}; }}\n'
                    + func +
                    'final_validation || true\n'
                )
                env = {"PATH": os.environ["PATH"], "BRANCH": "loom/T042", "LOG": str(log),
                       "LOG_START": "0", "C_CHECK": "check", "CHECK_TIMEOUT": "60",
                       "CHECK_SLOT_WAIT": "60", "LOOM_ROOT": str(RUNNER.parent.parent)}
                res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(len(calls.read_text().splitlines()), 1)
        result = self.final_retry_lane([0, 124, 0])
        self.assertEqual(result.returncode, 0, result.stderr)
        finals = [record for record in self.records() if record["phase"] == "final"]
        self.assertEqual([record["exit"] for record in finals], [124])

    def test_final_validation_classifies_denied_python_interpreter_as_factory(self):
        text = RUNNER.read_text()
        function = re.search(r"^validation_interpreter_denied\(\) \{\n.*?^\}\n",
                             text, re.S | re.M).group(0)
        script = function + 'validation_interpreter_denied "$1" "$2" && echo factory\n'
        result = subprocess.run(["bash", "-c", script, "test", "2",
                                 "Failed to query Python interpreter\\nOperation not permitted"],
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "factory")
        result = subprocess.run(["bash", "-c", script, "test", "1", "ordinary test failure"],
                                capture_output=True, text=True)
        self.assertEqual(result.stdout, "")

    def test_final_interpreter_permission_error_is_a_factory_failure(self):
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        contract = ("interpreter: loom-test-python\n"
                    "check: grep -q todo fix.txt || { echo 'Failed to query Python interpreter'; "
                    "echo 'Operation not permitted'; exit 2; }\n")
        self.contract_repo(contract=contract)
        self.drop_brief()
        result = self.run_contract_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.lane_log()
        self.assertIn("failed: [factory]", log)
        self.assertNotIn("failed: [work]", log)
        self.assertIn("Python interpreter query was denied by the sandbox", log)
        self.assertIn("factory incident quadseven/loom#99", log)

    def test_untracked_venv_cleanup_preserves_tracked_files_under_venv(self):
        text = RUNNER.read_text()
        function = re.search(r"^remove_untracked_venvs\(\) \{\n.*?^\}\n",
                             text, re.S | re.M).group(0)
        tree = Path(self._tmp.name) / "tree"
        tree.mkdir()
        tracked = tree / ".venv" / "tracked.txt"
        tracked.parent.mkdir()
        tracked.write_text("tracked\n")
        git("init", "-q", str(tree))
        git("add", ".venv/tracked.txt", cwd=tree)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed", cwd=tree)
        (tree / ".venv" / "untracked.txt").write_text("keep with tracked directory\n")
        untracked = tree / "nested" / ".venv"
        untracked.mkdir(parents=True)
        (untracked / "python").write_text("stub\n")
        script = 'safe_git() { git -C "$TREE" "$@"; }\n' + function + 'remove_untracked_venvs\n'
        result = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"],
                                 "TREE": str(tree)}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(tracked.exists())
        self.assertTrue((tree / ".venv" / "untracked.txt").exists())
        self.assertFalse(untracked.exists())

    def test_a_finished_run_drops_only_git_ignored_build_output(self):
        # loom#1808: an infra run left 17 ignored .venv folders, about 2 GB a
        # tree, kept for an hour after the run. Only folders git ignores and
        # that hold no tracked path go; the tracked tree stays for fix rounds.
        text = RUNNER.read_text()
        function = re.search(r"^drop_build_output\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        workdir = Path(self._tmp.name) / "worktrees"
        tree = workdir / "example.repo-7"
        check = workdir / "example.repo-7-default-check"
        for t in (tree, check):
            t.mkdir(parents=True)
            git("init", "-q", str(t))
            (t / ".gitignore").write_text(".venv/\nnode_modules/\n__pycache__/\n.pytest_cache/\n")
            (t / "app.py").write_text("x = 1\n")
            (t / "pinned" / "node_modules").mkdir(parents=True)
            (t / "pinned" / "node_modules" / "tracked.js").write_text("tracked\n")
            git("add", "-f", ".gitignore", "app.py", "pinned/node_modules/tracked.js", cwd=t)
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed", cwd=t)
        ignored = [tree / "stacks" / "a" / ".venv", tree / "web" / "node_modules",
                   tree / "pkg" / "__pycache__", tree / ".pytest_cache", check / ".venv"]
        for d in ignored:
            d.mkdir(parents=True)
            (d / "big").write_text("x" * 1000)
        # Not ignored: a .venv the ignore rules exclude again is kept.
        nested = tree / "vendor"
        nested.mkdir()
        (nested / ".gitignore").write_text("!.venv/\n")
        (nested / ".venv").mkdir()
        (nested / ".venv" / "keep").write_text("keep\n")
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep\n")
        (tree / "linked").mkdir()
        os.symlink(outside, tree / "linked" / "node_modules")
        script = function + "drop_build_output\n"
        result = subprocess.run(["bash", "-c", script],
                                env={"PATH": os.environ["PATH"], "WORKDIR": str(workdir),
                                     "TICKET": "example.repo-7"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for d in ignored:
            self.assertFalse(d.exists(), d)
        self.assertEqual((tree / "app.py").read_text(), "x = 1\n")
        self.assertTrue((tree / "pinned" / "node_modules" / "tracked.js").exists())
        self.assertTrue((tree / ".git").is_dir())
        self.assertTrue((nested / ".venv" / "keep").exists())
        self.assertTrue((outside / "keep").exists())

    def test_a_lane_run_drops_ignored_build_output_from_its_tree_when_it_ends(self):
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace(
            'cat > /dev/null\n',
            'cat > /dev/null\n'
            'printf \'node_modules/\\n__pycache__/\\n\' >> .git/info/exclude\n'
            'mkdir -p web/node_modules pkg/__pycache__\n'
            'echo big > web/node_modules/dep.js; echo big > pkg/__pycache__/m.pyc\n', 1))
        self.drop_brief()
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        tree = self.loom / "worktrees" / "T042-fix-the-thing"
        self.assertIn("T042-fix-the-thing done", self.lane_log())
        self.assertTrue((tree / "fix.txt").exists())
        self.assertFalse((tree / "web" / "node_modules").exists())
        self.assertFalse((tree / "pkg" / "__pycache__").exists())

    def test_the_check_profile_allows_the_uv_files_but_not_their_directory(self):
        # The check profile lets the contract read and execute the runner's
        # uv and uvx while still refusing every other file under the
        # runner's home: the two binaries get file literals, their directory
        # gets no subpath rule.
        text = (Path(__file__).resolve().parent.parent / "lanes" / "agent_sandbox.sh").read_text()
        funcs = SANDBOX_HELPERS + re.search(r"^sandbox_profile\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        tmp = Path(self._tmp.name)
        home = tmp / "home"
        tree = tmp / "tree"
        tree.mkdir()
        localbin = home / ".local" / "bin"
        localbin.mkdir(parents=True)
        for name in ("uv", "uvx"):
            (localbin / name).write_text("#!/bin/bash\n")
            (localbin / name).chmod(0o755)
        (localbin / "not-uv").write_text("a secret")
        script = funcs + 'sandbox_profile "$PWD" bash check\n'
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "AGENT_HOME": str(tmp / "agent"),
               "TREE": str(tree), "CHECK_UV_BINS": f"{localbin}/uv {localbin}/uvx"}
        result = subprocess.run(["bash", "-c", script], env=env, cwd=str(tree),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = result.stdout
        resolved_home = home.resolve()
        resolved_localbin = localbin.resolve()
        allow_read = next(line for line in profile.splitlines()
                          if line.startswith("(allow file-read* "))
        self.assertIn('(deny file-read* file-write* (subpath "%s"))' % resolved_home, profile)
        self.assertIn('(literal "%s/uv")' % resolved_localbin, profile)
        self.assertIn('(literal "%s/uvx")' % resolved_localbin, profile)
        self.assertNotIn('(subpath "%s")' % resolved_localbin, allow_read)
        self.assertNotIn('(subpath "%s")' % resolved_home, allow_read)
        self.assertNotIn("not-uv", profile)
        # The same files named for an agent run get no such allowance.
        result = subprocess.run(["bash", "-c", funcs + 'sandbox_profile "$PWD" bash\n'],
                                env=env, cwd=str(tree), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(str(resolved_localbin), result.stdout)

    # The job cap (lanes/build_jobs.sh): LOOM_BUILD_JOBS, default 4, 0 for none.

    JOBCAP_BIN = RUNNER.parent / "jobcap"
    JOB_CAP_NAMES = ("LOOM_BUILD_JOBS", "MAKEFLAGS", "CMAKE_BUILD_PARALLEL_LEVEL",
                     "PYTEST_XDIST_AUTO_NUM_WORKERS", "CARGO_BUILD_JOBS", "GOMAXPROCS",
                     "GRADLE_OPTS", "UV_CONCURRENT_BUILDS", "RAYON_NUM_THREADS",
                     "OMP_NUM_THREADS", "npm_config_jobs")
    # A stand-in for the real build tool, later on PATH than the wrapper: it
    # records the arguments it was started with, one call a line.
    FAKE_BUILD_TOOL = ('#!/bin/bash\nprintf \'%s\' "$(basename "$0")" >> "$TOOL_CALLS"\n'
                       'for a in "$@"; do printf \' [%s]\' "$a" >> "$TOOL_CALLS"; done\n'
                       'echo >> "$TOOL_CALLS"\n')

    def job_cap(self, jobs, tests=None):
        """The environment a cap of `jobs` sets; `tests` is the test runner's
        share when a check's worker count is the smaller."""
        return {
            "LOOM_BUILD_JOBS": str(jobs), "MAKEFLAGS": f"-j{jobs}",
            "CMAKE_BUILD_PARALLEL_LEVEL": str(jobs),
            "PYTEST_XDIST_AUTO_NUM_WORKERS": str(jobs if tests is None else tests),
            "CARGO_BUILD_JOBS": str(jobs), "GOMAXPROCS": str(jobs),
            "GRADLE_OPTS": f"-Dorg.gradle.workers.max={jobs}", "UV_CONCURRENT_BUILDS": "1",
            "RAYON_NUM_THREADS": str(jobs), "OMP_NUM_THREADS": str(jobs),
            "npm_config_jobs": str(jobs),
        }

    @staticmethod
    def env_of(text):
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def assert_capped(self, env, jobs, tests=None):
        for name, value in self.job_cap(jobs, tests).items():
            self.assertEqual(env.get(name), value, name)
        self.assertEqual(env["PATH"].split(":")[0], str(self.JOBCAP_BIN))
        self.assertEqual(env["PATH"].split(":").count(str(self.JOBCAP_BIN)), 1)

    def assert_uncapped(self, env, inherited=False):
        """No cap is set. A subscription lane's agent inherits the runner's
        environment, the operator's LOOM_BUILD_JOBS=0 included: that is the
        setting saying off, which the wrappers read as off too."""
        for name in self.JOB_CAP_NAMES:
            if inherited and name == "LOOM_BUILD_JOBS":
                self.assertEqual(env.get(name), "0")
            else:
                self.assertNotIn(name, env)
        self.assertNotIn("jobcap", env["PATH"])

    def codex_env_run(self, **env):
        """A codex pass whose agent writes down its environment, then starts
        the two build tools the cap wraps. Returns the agent's environment
        and the calls the real tools got."""
        root = Path(self._tmp.name)
        seen, tool_calls = root / "agent-env", root / "tool-calls"
        tool_calls.touch()
        for name in ("xcodebuild", "swift"):
            self.write_tool(self.bin / name, self.FAKE_BUILD_TOOL)
        self.write_tool(self.bin / "codex", FAKE_AGENT.replace("cat > /dev/null\n", (
            "cat > /dev/null\n"
            'env > "$AGENT_ENV_OUT"\n'
            'xcodebuild -scheme "My App" build\nswift test --filter "a b"\n'), 1))
        self.drop_brief()
        result = self.run_lane(AGENT_ENV_OUT=str(seen), TOOL_CALLS=str(tool_calls), **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)
        return self.env_of(seen.read_text()), tool_calls.read_text().splitlines()

    def test_an_agent_run_starts_under_the_job_cap(self):
        # A lane run in flight took every core: nothing told its build tools
        # how many jobs to use, and the load gates only stop a run starting.
        env, tools = self.codex_env_run(LOOM_BUILD_JOBS="3")
        self.assert_capped(env, 3)
        # The wrappers are first on PATH, so the two tools that take a job
        # count only as a flag got one, with every argument as it was given.
        self.assertEqual(tools, ["xcodebuild [-jobs] [3] [-scheme] [My App] [build]",
                                 "swift [test] [--jobs] [3] [--filter] [a b]"])

    def test_the_job_cap_is_four_when_nothing_sets_it(self):
        env, tools = self.codex_env_run()
        self.assert_capped(env, 4)
        self.assertEqual(tools[0], "xcodebuild [-jobs] [4] [-scheme] [My App] [build]")

    def test_an_agent_run_keeps_the_hosts_own_make_and_gradle_flags(self):
        env, _ = self.codex_env_run(LOOM_BUILD_JOBS="3", MAKEFLAGS="-k",
                                    GRADLE_OPTS="-Xmx2g")
        self.assertEqual(env["MAKEFLAGS"], "-k -j3")
        self.assertEqual(env["GRADLE_OPTS"], "-Xmx2g -Dorg.gradle.workers.max=3")

    def test_a_job_cap_of_zero_sets_no_cap_and_leaves_path_alone(self):
        env, tools = self.codex_env_run(LOOM_BUILD_JOBS="0")
        self.assert_uncapped(env, inherited=True)
        # PATH is what the runner makes of the one it was started with, and
        # nothing was put in front of it.
        self.assertTrue(env["PATH"].startswith(self.lane_env()["PATH"]), env["PATH"])
        self.assertEqual(tools, ["xcodebuild [-scheme] [My App] [build]",
                                 "swift [test] [--filter] [a b]"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_emptied_agent_environment_carries_the_job_cap(self):
        # An API lane's agent starts with an emptied environment, so the cap
        # is set where that environment is built, and its sandbox must let
        # the agent run the wrappers.
        self.write_tool(self.bin / "swift", self.FAKE_BUILD_TOOL.replace("$TOOL_CALLS", "$TMPDIR/tool-calls"))
        self.write_tool(self.bin / "opencode", FAKE_OPENCODE.replace(
            'args="$*"; args=', 'env > "$TMPDIR/agent-env"\nswift build -c release\nargs="$*"; args=', 1))
        scratch = self.loom / "run" / "openrouter-home" / "tmp"
        inbox, result = self.api_lane(
            "openrouter", LOOM_OPENROUTER_KEY_SSM="/k/or", FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free", LOOM_BUILD_JOBS="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inbox / "done" / "T042-fix-the-thing.md").exists(), result.stderr)
        self.assert_capped(self.env_of((scratch / "agent-env").read_text()), 3)
        self.assertEqual((scratch / "tool-calls").read_text().splitlines(),
                         ["swift [build] [--jobs] [3] [-c] [release]"])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_an_emptied_agent_environment_has_no_cap_at_zero(self):
        self.write_tool(self.bin / "opencode", FAKE_OPENCODE.replace(
            'args="$*"; args=', 'env > "$TMPDIR/agent-env"\nargs="$*"; args=', 1))
        inbox, result = self.api_lane(
            "openrouter", LOOM_OPENROUTER_KEY_SSM="/k/or", FAKE_SECRET__k_or="fake-or-key",
            LOOM_OPENROUTER_MODEL="openrouter/vendor/model:free", LOOM_BUILD_JOBS="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_uncapped(self.env_of(
            (self.loom / "run" / "openrouter-home" / "tmp" / "agent-env").read_text()))

    def check_step_env(self, **settings):
        """The environment one check step runs in, with the runner's settings
        `settings`: contract_run_sandboxed alone, behind a sandbox-exec that
        only runs its command. Returns the step's environment and the PATH
        the runner had."""
        text = RUNNER.read_text()
        funcs = "".join(re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
                        for name in ("contract_command_ok", "contract_run_sandboxed"))
        # As the runner sets them up: the worker count, then the cap.
        setup = "".join(line + "\n" for line in text.splitlines()
                        if line.startswith('CHECK_WORKERS="${LOOM_CHECK_WORKERS')
                        or "lanes/build_jobs.sh\" ||" in line)
        self.assertIn("CHECK_WORKERS=", setup)
        tmp = Path(self._tmp.name)
        fakes = tmp / "fakebin"
        fakes.mkdir(exist_ok=True)
        self.write_tool(fakes / "sandbox-exec", '#!/bin/bash\nshift 2\nexec "$@"\n')
        self.write_tool(fakes / "timeout", '#!/bin/bash\nshift\nexec "$@"\n')
        script = (setup + funcs + CHECK_UV_HELPERS + SANDBOX_HELPERS
                  + 'sandbox_profile() { echo "(version 1)"; }\ncontract_run_sandboxed "$1"\n')
        log = tmp / "check-step.log"
        log.write_text("")
        path = f"{fakes}:/usr/bin:/bin"
        env = {"PATH": path, "LOG": str(log), "TREE": str(tmp), "CHECK_HOME": str(tmp),
               "CHECK_CLI": "bash", "CHECK_TIMEOUT": "30", "LOOM_ROOT": str(RUNNER.parent.parent),
               "RUNNER_SECRET": "x", **settings}
        # No stdin: a bash started on a socket reads the user's own startup
        # file, which would change the PATH this compares.
        result = subprocess.run(["bash", "-c", script, "test", "env"], env=env, capture_output=True,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.env_of(log.read_text()), path

    def test_a_check_steps_emptied_environment_carries_the_job_cap(self):
        # One lane check compiled a dependency from source with 28 compiler
        # processes: a check step's environment is emptied, so it inherited
        # no cap from anywhere.
        env, _ = self.check_step_env(LOOM_BUILD_JOBS="3", LOOM_CHECK_WORKERS="3")
        self.assert_capped(env, 3)
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "3")
        self.assertNotIn("RUNNER_SECRET", env)

    def test_a_check_step_with_nothing_set_is_capped_at_four(self):
        # The default check worker count is 2, the smaller of the two, so the
        # test runner keeps it.
        env, _ = self.check_step_env()
        self.assert_capped(env, 4, tests=2)
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "2")

    def test_the_smaller_of_the_job_cap_and_the_check_workers_wins(self):
        env, _ = self.check_step_env(LOOM_BUILD_JOBS="3", LOOM_CHECK_WORKERS="8")
        self.assert_capped(env, 3)
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "3")
        env, _ = self.check_step_env(LOOM_BUILD_JOBS="6", LOOM_CHECK_WORKERS="2")
        self.assert_capped(env, 6, tests=2)
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "2")

    def test_a_check_step_has_no_cap_at_zero_and_its_path_is_untouched(self):
        env, path = self.check_step_env(LOOM_BUILD_JOBS="0", LOOM_CHECK_WORKERS="8")
        self.assert_uncapped(env)
        self.assertEqual(env["PATH"], path)
        # LOOM_CHECK_WORKERS keeps its meaning with no cap beside it.
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "8")

    def test_a_job_cap_that_is_no_number_is_the_default_not_off(self):
        for bad in ("many", "-1", "4x", "", " "):
            with self.subTest(bad=bad):
                env, _ = self.check_step_env(LOOM_BUILD_JOBS=bad)
                self.assert_capped(env, 4, tests=2)
        # A leading zero is still the number, never read as octal.
        env, _ = self.check_step_env(LOOM_BUILD_JOBS="08", LOOM_CHECK_WORKERS="09")
        self.assert_capped(env, 8)
        self.assertEqual(env["LOOM_CHECK_WORKERS"], "8")

    def test_a_lane_checks_steps_run_under_the_job_cap(self):
        # A pass-through sandbox-exec: the assertions below are about the
        # job cap the check steps are started under, not the seatbelt, and
        # a nested sandbox-exec fails inside a lane's own check sandbox,
        # where it red-checked loom's base on a green main.
        self.write_tool(self.bin / "sandbox-exec", '#!/bin/sh\nshift 2\nexec "$@"\n')
        # The whole pass: every step of the check (setup, base, final) prints
        # the cap it was started under into the run log.
        self.contract_repo(CONTRACT.replace(
            "setup: ", "setup: echo setup-jobs=$CMAKE_BUILD_PARALLEL_LEVEL:$MAKEFLAGS:${PATH%%:*} && ").replace(
            "check: ", "check: echo check-jobs=$CMAKE_BUILD_PARALLEL_LEVEL:$MAKEFLAGS:${PATH%%:*} && "))
        self.drop_brief()
        result = self.run_contract_lane(LOOM_BUILD_JOBS="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.inbox / "done" / "T042-fix-the-thing.md").exists(), self.lane_log())
        log = self.lane_log()
        self.assertIn(f"setup-jobs=3:-j3:{self.JOBCAP_BIN}", log)
        self.assertGreaterEqual(log.count(f"check-jobs=3:-j3:{self.JOBCAP_BIN}"), 2, log)

    def job_cap_profile(self, mode, jobs_bin, **env):
        """sandbox_profile's output for a run whose wrapper directory is
        `jobs_bin` (None: the cap is off), with HOME a temp home."""
        text = (RUNNER.parent / "agent_sandbox.sh").read_text()
        funcs = SANDBOX_HELPERS + "".join(
            re.search(r"^%s\(\) \{\n.*?^\}\n" % name, text, re.S | re.M).group(0)
            for name in ("api_rules", "provider_ports", "bwrap_profile", "sandbox_profile"))
        tmp = Path(self._tmp.name)
        tree = tmp / "tree"
        tree.mkdir(exist_ok=True)
        (tmp / "agent").mkdir(exist_ok=True)
        self.home.mkdir(exist_ok=True)
        script = funcs + ('BUILD_JOBS_BIN="$1"\n' if jobs_bin else "") + 'sandbox_profile "$PWD" bash %s\n' % mode
        result = subprocess.run(
            ["bash", "-c", script, "test", str(jobs_bin or "")],
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.home), "AGENT_HOME": str(tmp / "agent"),
                 "LANE": "openrouter", "SKILLS": str(tmp / "no-skills"), **env},
            cwd=str(tree), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def home_jobcap(self):
        """A copy of the wrapper directory inside the temp home, as on a
        host whose loom checkout sits under the runner's HOME."""
        target = self.home / "checkout" / "lanes" / "jobcap"
        shutil.copytree(self.JOBCAP_BIN, target)
        return target

    def test_the_sandbox_profile_lets_a_run_read_the_wrapper_directory_and_nothing_beside_it(self):
        # The profile hides the runner's HOME, where the loom checkout may
        # sit: without a rule for it the wrappers first on PATH could not be
        # read, and the cap would silently miss xcodebuild and swift.
        jobs_bin = self.home_jobcap()
        (jobs_bin.parent / "secret.sh").write_text("not for the agent\n")
        resolved = jobs_bin.resolve()
        for mode in ("api", "check"):
            with self.subTest(mode=mode):
                profile = self.job_cap_profile(mode, jobs_bin)
                self.assertIn('(allow file-read* (subpath "%s"))' % resolved, profile)
                self.assertIn('(deny file-write* (subpath "%s"))' % resolved, profile)
                # Later rules win: the allowance comes after HOME is denied.
                self.assertLess(profile.index('(deny file-read* file-write* (subpath "%s"))' % self.home.resolve()),
                                profile.index('(allow file-read* (subpath "%s"))' % resolved))
                self.assertNotIn('(subpath "%s")' % resolved.parent, profile)
                self.assertNotIn("secret.sh", profile)
                # With the cap off the profile names nothing of the checkout.
                self.assertNotIn(str(resolved.parent.parent), self.job_cap_profile(mode, None))

    def test_a_lane_pods_sandbox_binds_the_wrapper_directory_read_only(self):
        jobs_bin = self.home_jobcap()
        lines = self.job_cap_profile("api", jobs_bin, LOOM_SANDBOX="bwrap").splitlines()
        resolved = str(jobs_bin.resolve())
        at = lines.index(resolved)
        self.assertEqual(lines[at - 1:at + 2], ["--ro-bind", resolved, resolved])
        self.assertNotIn(resolved, self.job_cap_profile("api", None, LOOM_SANDBOX="bwrap").splitlines())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_sandboxed_run_reaches_the_wrappers_under_the_runners_home(self):
        # Under the real sandbox: a wrapper inside the hidden HOME runs, adds
        # the flag and reaches the real tool; nothing else there can be read,
        # and the wrapper cannot be rewritten.
        jobs_bin = self.home_jobcap()
        secret = jobs_bin.parent / "secret.sh"
        secret.write_text("not for the agent\n")
        tmp = Path(self._tmp.name)
        calls = tmp / "tree" / "tool-calls"
        self.write_tool(self.bin / "swift", self.FAKE_BUILD_TOOL)
        for mode in ("api", "check"):
            with self.subTest(mode=mode):
                profile = self.job_cap_profile(mode, jobs_bin)
                calls.write_text("")
                result = subprocess.run(
                    ["sandbox-exec", "-p", profile, "/bin/bash", "-c",
                     'swift build; echo "rc=$?"; cat "$1" 2>/dev/null && echo read-secret; '
                     'echo x >> "$2" 2>/dev/null && echo wrote-wrapper; true',
                     "test", str(secret), str(jobs_bin / "swift")],
                    env={"PATH": f"{jobs_bin}:{self.bin}:/usr/bin:/bin", "HOME": str(tmp / "agent"),
                         "LOOM_BUILD_JOBS": "3", "TOOL_CALLS": str(calls)},
                    cwd=str(tmp / "tree"), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("rc=0", result.stdout, result.stderr)
                self.assertEqual(calls.read_text().splitlines(), ["swift [build] [--jobs] [3]"])
                self.assertNotIn("read-secret", result.stdout)
                self.assertNotIn("wrote-wrapper", result.stdout)


if __name__ == "__main__":
    unittest.main()
