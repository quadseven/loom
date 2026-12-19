"""lanes/mac/brain.sh run as a process: a copy of the script in a temp repo
whose origin is a local bare repo, and fake python3 (the bus lock), agent
CLIs (claude, codex, opencode, agy), gh and sandbox-exec commands on PATH
that record their calls. No real agent CLI ever runs."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LANES = Path(__file__).resolve().parent.parent / "lanes"
SCRIPT = LANES / "mac" / "brain.sh"

# Fake python3: `-m bus lock` exits $FAKE_LOCK (default 0), `-m bus yielded`
# exits $FAKE_YIELD (default 0), `-m bus unlock` exits 0, `-m bus.brain_memory
# handoff` prints $FAKE_PACKET and exits $FAKE_PACKET_EXIT (default 0), and
# `-m bus.shadow prompt` runs the real one under $FAKE_REAL_PYTHON or fails. Every call is appended to $FAKE_LOG.
FAKE_PYTHON = """#!/usr/bin/env bash
printf 'python3 %s\\n' "$*" >> "$FAKE_LOG"
if [ "$2 $3" = "bus.shadow prompt" ]; then
  # FAKE_REAL_PYTHON: run the real bus.shadow from the checkout; unset, the
  # command fails and the tick falls back to shadow for every repo.
  [ -n "${FAKE_REAL_PYTHON:-}" ] && exec "$FAKE_REAL_PYTHON" -B "$@"
  exit 1
fi
if [ "$2" = bus.brain_memory ]; then
  printf '%s\\n' "${FAKE_PACKET:-}"
  exit "${FAKE_PACKET_EXIT:-0}"
fi
if [ "$2" = bus.fabric ]; then
  printf 'fabric env LOOM_FABRIC_KEY_SSM=%s\\n' "${LOOM_FABRIC_KEY_SSM:-absent}" >> "$FAKE_LOG"
  printf '%s\\n' "${FAKE_FABRIC:-}"
  exit "${FAKE_FABRIC_EXIT:-0}"
fi
if [ "$3 $4" = "app token" ]; then
  # FAKE_APP_TOKEN: the Brain App's installation token; unset, minting fails.
  [ -n "${FAKE_APP_TOKEN:-}" ] || { echo "no App key" >&2; exit 2; }
  printf '%s\\n' "$FAKE_APP_TOKEN"
  exit 0
fi
if [ "$3 $4" = "app login" ]; then
  [ -n "${FAKE_APP_LOGIN:-}" ] || { echo "no App key" >&2; exit 2; }
  printf '%s\\n' "$FAKE_APP_LOGIN"
  exit 0
fi
if [ "$3" = lock ]; then
  [ -z "${FAKE_LOCK_LINE:-}" ] || printf '%s\\n' "$FAKE_LOCK_LINE"
  if [ -n "${FAKE_BACKGROUND_LOCK:-}" ]; then
    printf '%s\\n' "$FAKE_BACKGROUND_LOCK" >&2 &
    wait "$!"
  fi
  # FAKE_LOCK_FREE_AFTER=n: the lock is held for the first n tries.
  if [ -n "${FAKE_LOCK_FREE_AFTER:-}" ]; then
    n=$(grep -c ' lock ' "$FAKE_LOG")
    [ "$n" -gt "$FAKE_LOCK_FREE_AFTER" ] && exit 0 || exit 1
  fi
  exit "${FAKE_LOCK:-0}"
fi
[ "$3" = yielded ] && exit "${FAKE_YIELD:-0}"
if [ "$3" = step-pending ]; then
  # FAKE_PENDING=n: the first n reads find steps not run with time left.
  n=$(grep -c ' step-pending ' "$FAKE_LOG")
  if [ "$n" -le "${FAKE_PENDING:-0}" ]; then echo "not run yet: brief, triage"; exit 0; fi
  echo "every step ran"
  exit 1
fi
exit 0
"""

# Fake agent CLI NAME: records its arguments and working directory, prints
# $FAKE_<NAME>_OUT, then exits $FAKE_<NAME>_EXIT (default 0).
FAKE_AGENT = """#!/usr/bin/env bash
printf '%(name)s %%s\\n' "$*" >> "$FAKE_LOG"
printf 'env-%(name)s LOOM_FABRIC_KEY_SSM=%%s\\n' "${LOOM_FABRIC_KEY_SSM:-absent}" >> "$FAKE_LOG"
[ -n "${FAKE_AGENT_ENV:-}" ] && printf 'direct-thread env channel=%%s event=%%s\\n' \\
  "${LOOM_DIRECT_THREAD_CHANNEL:-}" "${LOOM_DIRECT_THREAD_EVENT:-}" >> "$FAKE_LOG"
printf 'cwd %%s\\n' "$PWD" >> "$FAKE_LOG"
printf 'gh-path-%(name)s %%s\\n' "$(command -v gh)" >> "$FAKE_LOG"
[ -z "${FAKE_%(var)s_OUT:-}" ] || printf '%%s\\n' "$FAKE_%(var)s_OUT"
exit "${FAKE_%(var)s_EXIT:-0}"
"""

# Fake opencode: a 1.x version, and a run that records its arguments and the
# GitHub and LOOM_REPOS settings it was given. The sandboxed agent's
# environment is emptied, so the log path is written into the script.
FAKE_OPENCODE = """#!/usr/bin/env bash
FAKE_LOG=@LOG@
[ "$1" = --version ] && { echo "opencode 1.4.0"; exit 0; }
printf 'opencode %s\\n' "$*" >> "$FAKE_LOG"
printf 'opencode env GH_TOKEN=%s GITHUB_TOKEN=%s LOOM_REPOS=%s HOME=%s\\n' \\
  "${GH_TOKEN:-}" "${GITHUB_TOKEN:-}" "${LOOM_REPOS:-}" "$HOME" >> "$FAKE_LOG"
printf 'opencode login %s\\n' "${LOOM_GITHUB_LOGIN:-none}" >> "$FAKE_LOG"
printf 'opencode cwd %s\\n' "$PWD" >> "$FAKE_LOG"
printf 'gh-path-opencode %s\\n' "$(command -v gh)" >> "$FAKE_LOG"
env | grep -E '^(LOOM_|SSL_CERT_FILE=)' | sed 's/^/opencode setting /' >> "$FAKE_LOG"
exit "${FAKE_OPENCODE_EXIT:-0}"
"""

FAKE_GH = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >> "$FAKE_LOG"
[ "$*" = "auth token" ] && echo gho_faketoken123
# The claim guard's read (lanes/github-bin/claim_guard.py): an open, unclaimed pull request.
case "$1 $2" in
  "api repos/"*"/issues/"[0-9]*) printf '{"number":%s,"state":"open","pull_request":{},"labels":[]}\\n' "${2##*/}" ;;
esac
exit 0
"""

FAKE_BUZZ = """#!/usr/bin/env bash
printf 'buzz %s\\n' "$*" >> "$FAKE_LOG"
[ -z "${FAKE_BUZZ_OUT:-}" ] || printf '%s\\n' "$FAKE_BUZZ_OUT"
[ -z "${FAKE_BUZZ_ERR:-}" ] || printf '%s\\n' "$FAKE_BUZZ_ERR" >&2
exit "${FAKE_BUZZ_EXIT:-0}"
"""

DIRECT_THREAD_CHANNEL = "116b0815-4938-4486-a5b6-e213f6a24d1f"
DIRECT_THREAD_EVENT = (
    "4835ea7e5bd9abda0b1c28934e8e91d98ad4a417ef541737478e6f1275c5a70d"
)
DIRECT_THREAD_CMD = (
    "buzz messages thread "
    "--channel %s "
    "--event %s" % (DIRECT_THREAD_CHANNEL, DIRECT_THREAD_EVENT)
)

# Fake sandbox-exec: saves the profile, drops "-p PROFILE" and runs the
# command unsandboxed.
FAKE_SANDBOX = """#!/usr/bin/env bash
printf '%s\\n' "$2" > @PROFILE@
shift 2
exec "$@"
"""

AGENTS = ("claude", "codex", "agy")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class BrainTickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.tmp)
        self.root = self.tmp / "root"
        (self.root / "lanes" / "mac").mkdir(parents=True)
        shutil.copy(SCRIPT, self.root / "lanes" / "mac" / "brain.sh")
        for shared in ("agent_cli.sh", "agent_sandbox.sh", "github_auth.sh", "fleet-token"):
            if (LANES / shared).exists():
                shutil.copy(LANES / shared, self.root / "lanes" / shared)
        shutil.copytree(LANES / "github-bin", self.root / "lanes" / "github-bin")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "MUSE.md").write_text("# Muse tick instructions\n")
        git("init", "-q", "-b", "main", cwd=self.root)
        git("add", ".", cwd=self.root)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "init", cwd=self.root)
        git("remote", "add", "origin", str(remote), cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.log = self.tmp / "calls.log"
        self.profile = self.tmp / "profile.sb"
        fakes = [("python3", FAKE_PYTHON), ("gh", FAKE_GH), ("buzz", FAKE_BUZZ),
                 ("sandbox-exec", FAKE_SANDBOX.replace("@PROFILE@", shlex.quote(str(self.profile)))),
                 ("opencode", FAKE_OPENCODE.replace("@LOG@", shlex.quote(str(self.log))))]
        fakes += [(n, FAKE_AGENT % {"name": n, "var": n.upper()}) for n in AGENTS]
        for name, body in fakes:
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.home = self.tmp / "loom"
        self.env = {
            "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
            "HOME": str(self.tmp),
            "LOOM_HOME": str(self.home),
            "LOOM_REPOS": "example/project",
            "LOOM_STATUS_REPO": "example/loom",
            "FAKE_LOG": str(self.log),
            # No other brain's slot bounds these ticks; the slot tests below
            # set their own (loom#2469).
            "LOOM_BRAIN_YIELD_AT": "",
            # The Brain App (loom#3083): every tick mints its token.
            "LOOM_GITHUB_APP_ID": "123",
            "FAKE_APP_TOKEN": "ghs_brain.tok-en",
            # The brain's agent runs with full access, which lanes/agent_cli.sh
            # allows only in a cluster pod (see #3901): these tests
            # run the tick as the pod does.
            "KUBERNETES_SERVICE_HOST": "192.0.2.1",
        }
        # The claude lane's runner says it has usage, as on the lane machine.
        self.usage("claude", True)

    def usage(self, lane, available, reason="", age=0):
        usage = self.home / "state" / "usage"
        usage.mkdir(parents=True, exist_ok=True)
        (usage / ("%s.json" % lane)).write_text(json.dumps(
            {"lane": lane, "at": int(time.time()) - age, "available": available,
             "reason": reason}) + "\n")

    def tick(self, **env):
        run = subprocess.run(
            ["bash", str(self.root / "lanes" / "mac" / "brain.sh")],
            env={**self.env, **env}, capture_output=True, text=True, timeout=60,
        )
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return run, calls

    def beat(self):
        state = self.home / "state"
        last = json.loads((state / "brain.json").read_text())
        return last, (state / "brain-ok").exists()

    def test_a_tick_retires_its_roll_trees_after_the_agent_and_before_the_unlock(self):
        # loom#2438: the roll trees in brain/work were never retired.
        self.tick()
        calls = self.log.read_text().splitlines()
        prune = calls.index("python3 -B -m bus.brain_trees prune")
        agent = max(i for i, c in enumerate(calls) if c.startswith("claude "))
        unlock = max(i for i, c in enumerate(calls) if " step unlock " in c)
        self.assertLess(agent, prune)
        self.assertLess(prune, unlock)

    def test_heartbeats_say_how_each_tick_ended(self):
        self.tick()
        last, ok = self.beat()
        self.assertEqual(("ok", 0), (last["outcome"], last["exit"]))
        self.assertTrue(ok)
        (self.home / "state" / "brain-ok").unlink()
        self.tick(FAKE_CLAUDE_EXIT="124")
        last, ok = self.beat()
        self.assertEqual(("failed", 124), (last["outcome"], last["exit"]))
        self.assertFalse(ok)

    def test_a_tick_outside_the_cluster_pod_starts_no_agent(self):
        # The brain's agent runs with full access, which a desktop must not
        # get: outside the pod lanes/agent_cli.sh refuses the run, so no
        # claude or codex CLI starts and the tick ends refused
        # (see #3901).
        run, calls = self.tick(KUBERNETES_SERVICE_HOST="")
        self.assertEqual([], [c for c in calls if c.startswith(("claude ", "codex "))])
        last, ok = self.beat()
        self.assertEqual(("failed", 2), (last["outcome"], last["exit"]))
        self.assertFalse(ok)
        self.assertIn("#3901", (self.home / "logs" / "brain.log").read_text())
        self.tick(FAKE_LOCK="1")
        last, ok = self.beat()
        self.assertEqual("skipped", last["outcome"])
        self.assertTrue(ok)

    def test_a_tick_that_ran_the_agent_records_its_start_and_model(self):
        # The station uploads the session once brain.json names its start.
        self.tick()
        last, _ = self.beat()
        self.assertIsInstance(last["started"], int)
        self.assertLessEqual(last["started"], last["at"])
        self.assertEqual("claude-opus-5-5", last["model"])
        self.tick(FAKE_LOCK="1")
        last, _ = self.beat()
        self.assertNotIn("started", last)

    def test_a_tick_that_ran_the_agent_names_its_holder(self):
        self.tick(LOOM_BRAIN_HOLDER="lane-two")
        last, _ = self.beat()
        self.assertEqual("lane-two", last["holder"])

    def test_the_handoff_packet_goes_into_the_prompt(self):
        dashboard = {"LOOM_TRANSCRIPT_URL": "https://dashboard.example.com/api/transcripts",
                     "LOOM_TRANSCRIPT_TOKEN_SSM": "/example/token",
                     "FAKE_PACKET": "## Open commitments (1)"}
        _, calls = self.tick(**dashboard)
        self.assertIn("python3 -m bus.brain_memory handoff", calls)
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertIn("Read this handoff packet before anything else.", claude[0])
        self.assertIn("## Open commitments (1)", "\n".join(calls))

    def test_fabric_is_not_asked_without_the_opt_in(self):
        # The Fabric question is opt-in (LOOM_BRAIN_FABRIC_ASK) and off by
        # default: a tick with only the key set makes no bus.fabric call,
        # the answer never reaches the prompt, and the tick still runs.
        run, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                               FAKE_FABRIC="Earlier decision: a fix was merged.")
        self.assertEqual(0, run.returncode)
        self.assertFalse(any("bus.fabric" in c for c in calls), calls)
        self.assertNotIn("Earlier decision: a fix was merged.", "\n".join(calls))
        self.assertEqual(1, len(self.agent_calls(calls, "claude")))
        # loom#2203: with the ask off, the configuration still never
        # reaches the brain child.
        self.assertIn("env-claude LOOM_FABRIC_KEY_SSM=absent", calls)
        self.log.unlink()
        run, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                               LOOM_BRAIN_FABRIC_ASK="",
                               FAKE_FABRIC="Earlier decision: a fix was merged.")
        self.assertEqual(0, run.returncode)
        self.assertFalse(any("bus.fabric" in c for c in calls), calls)

    def test_fabric_is_asked_by_the_wrapper_before_the_agent(self):
        _, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                             LOOM_BRAIN_FABRIC_ASK="1",
                             FAKE_FABRIC="Earlier decision: a fix was merged.")
        fabric_call = next(i for i, call in enumerate(calls)
                           if "bus.fabric ask" in call)
        agent_calls = [(i, call) for i, call in enumerate(calls)
                       if call.startswith("claude ")]
        self.assertLess(fabric_call, agent_calls[0][0])
        self.assertIn("Earlier decision: a fix was merged.", "\n".join(calls))
        # The configuration's name is part of no agent call's arguments.
        self.assertFalse(any("LOOM_FABRIC_KEY_SSM" in c
                             for c in calls if c.startswith("claude ")))

    def test_fabric_configuration_reaches_the_responder_but_not_the_child(self):
        # loom#2203: the wrapper's trusted Fabric request runs with the
        # configuration in its own environment; the agent child must never
        # see it, while the answer still reaches the prompt.
        _, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                             LOOM_BRAIN_FABRIC_ASK="1",
                             FAKE_FABRIC="Earlier decision: a fix was merged.")
        self.assertIn("fabric env LOOM_FABRIC_KEY_SSM=/example/fabric-key", calls)
        self.assertIn("env-claude LOOM_FABRIC_KEY_SSM=absent", calls)
        self.assertIn("Earlier decision: a fix was merged.", "\n".join(calls))
        # The dummy configuration value itself is in no agent call's
        # arguments or prompt (the ticket's test plan, literally).
        agent_lines = [c for c in calls
                       if c.startswith(("claude ", "codex ", "opencode "))]
        self.assertTrue(agent_lines)
        for line in agent_lines:
            self.assertNotIn("/example/fabric-key", line)
        # Unconfigured: no Fabric request is made and the child still runs
        # with the variable absent.
        self.log.unlink()
        _, calls = self.tick()
        self.assertFalse(any("bus.fabric" in c for c in calls))
        self.assertIn("env-claude LOOM_FABRIC_KEY_SSM=absent", calls)

    def test_fabric_configuration_does_not_reach_the_codex_child(self):
        self.usage("codex", True)
        _, calls = self.tick(LOOM_BRAIN_LADDER="codex",
                             LOOM_CODEX_MODEL="gpt-test-high",
                             LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                             LOOM_BRAIN_FABRIC_ASK="1",
                             FAKE_FABRIC="Earlier decision: a fix was merged.")
        self.assertIn("fabric env LOOM_FABRIC_KEY_SSM=/example/fabric-key", calls)
        self.assertIn("env-codex LOOM_FABRIC_KEY_SSM=absent", calls)

    def test_fabric_configuration_does_not_reach_the_spark_child(self):
        self.usage("spark", True)
        _, calls = self.tick(LOOM_BRAIN_LADDER="spark",
                             LOOM_SPARK_MODEL="spark/coder",
                             LOOM_SPARK_URL="http://spark.invalid:8000/v1",
                             LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                             LOOM_BRAIN_FABRIC_ASK="1",
                             FAKE_FABRIC="Earlier decision: a fix was merged.")
        self.assertIn("fabric env LOOM_FABRIC_KEY_SSM=/example/fabric-key", calls)
        self.assertFalse(any("LOOM_FABRIC_KEY_SSM" in c
                             for c in calls if c.startswith("opencode setting ")),
                         calls)
        # The spark child did run, with its recorded environment present,
        # and the Fabric answer reached its prompt.
        settings = [c for c in calls if c.startswith("opencode setting ")]
        self.assertIn("opencode setting LOOM_REPOS=example/project", settings)
        opencode = [c for c in calls if c.startswith("opencode run ")]
        self.assertEqual(1, len(opencode))
        self.assertIn("Earlier decision: a fix was merged.", "\n".join(calls))

    def test_a_failed_fabric_request_still_hides_the_configuration(self):
        # The responder failing must fail closed: no configuration in the
        # child environment, no Fabric context in the prompt, tick runs on.
        run, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                               LOOM_BRAIN_FABRIC_ASK="1",
                               FAKE_FABRIC="untrusted partial answer",
                               FAKE_FABRIC_EXIT="1")
        self.assertEqual(0, run.returncode)
        self.assertIn("env-claude LOOM_FABRIC_KEY_SSM=absent", calls)
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(1, len(claude))
        self.assertNotIn("untrusted partial answer", claude[0])
        self.assertIn("could not read Fabric context",
                      (self.home / "logs" / "brain.log").read_text())
        # The production shape of an unavailable responder (bus/fabric.py
        # answers a refusal or an unreachable service with an empty string
        # and exit 0) fails just as safely: no Fabric section in the prompt.
        self.log.unlink()
        run, calls = self.tick(LOOM_FABRIC_KEY_SSM="/example/fabric-key",
                               LOOM_BRAIN_FABRIC_ASK="1",
                               FAKE_FABRIC="")
        self.assertEqual(0, run.returncode)
        self.assertIn("env-claude LOOM_FABRIC_KEY_SSM=absent", calls)
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(1, len(claude))
        self.assertNotIn("Fabric workspace context", claude[0])

    def test_no_dashboard_or_a_failed_read_runs_the_tick_without_the_packet(self):
        _, calls = self.tick()
        self.assertFalse(any("bus.brain_memory" in c for c in calls))
        self.log.unlink()
        _, calls = self.tick(LOOM_TRANSCRIPT_URL="https://dashboard.example.com/api/transcripts",
                             LOOM_TRANSCRIPT_TOKEN_SSM="/example/token",
                             FAKE_PACKET="half a packet", FAKE_PACKET_EXIT="1")
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(1, len(claude))
        self.assertNotIn("handoff packet", claude[0])
        self.assertIn("could not read the handoff packet",
                      (self.home / "logs" / "brain.log").read_text())

    def test_no_repos_means_no_lock_and_no_model_call(self):
        run, calls = self.tick(LOOM_REPOS="")
        self.assertEqual(0, run.returncode)
        self.assertEqual([], calls)

    def test_a_held_lock_skips_the_tick_before_any_model_call(self):
        run, calls = self.tick(FAKE_LOCK="1")
        self.assertEqual(0, run.returncode)
        self.assertEqual(["python3 -m bus app token"], calls[:1])
        self.assertEqual(3, len(calls))
        self.assertIn("-m bus lock example/loom --holder lane-machine --minutes 45", calls[1])
        self.assertFalse(any(c.startswith("claude") for c in calls))

    # loom#2606: a stand-down for a peer's lock leaves its yield on that
    # lock, so the station counts it as alive, not stopped.
    def test_a_stand_down_for_a_held_lock_records_its_yield(self):
        lock_line = ("lock held by muse (not yours: you are lane-machine), "
                     "held 12m since 2030-01-02T12:00:00Z, expires 2030-01-02T12:30:00Z")
        stale_line = (lock_line.replace("held by muse", "held by stale-holder")
                      .replace("12:30:00Z", "12:45:00Z"))
        run, calls = self.tick(FAKE_LOCK="1", FAKE_LOCK_LINE=lock_line,
                               FAKE_BACKGROUND_LOCK=stale_line)
        self.assertEqual(0, run.returncode)
        self.assertEqual("python3 -m bus yielded example/loom --holder lane-machine", calls[-1])
        self.assertEqual(("skipped", True), (self.beat()[0]["outcome"], self.beat()[1]))
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertEqual(["brain: tick skipped: " + lock_line],
                         [line.split("] ", 1)[1] for line in log.splitlines()
                          if "brain: tick skipped:" in line])

    def test_muse_runs_despite_a_background_holder_message(self):
        stale_line = ("lock held by stale-holder (not yours: you are muse), "
                      "held 12m since 2030-01-02T12:00:00Z, expires 2030-01-02T12:45:00Z")
        lock_line = "lock acquired: yours (holder muse), expires 2030-01-02T12:30:00Z"
        run, calls = self.tick(LOOM_BRAIN_HOLDER="muse", FAKE_LOCK_LINE=lock_line,
                               FAKE_BACKGROUND_LOCK=stale_line)
        self.assertEqual(0, run.returncode)
        self.assertTrue(any(c.startswith("claude ") for c in calls))
        self.assertFalse(any(" -m bus yielded " in c for c in calls))
        self.assertEqual("ok", self.beat()[0]["outcome"])
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn(stale_line, log)
        self.assertIn(lock_line, log)
        self.assertNotIn("brain: tick skipped:", log)

    def test_a_failed_yield_record_is_logged_and_the_tick_still_ends_well(self):
        run, calls = self.tick(FAKE_LOCK="1", FAKE_YIELD="1")
        self.assertEqual(0, run.returncode)
        self.assertIn("no yield recorded", (self.home / "logs" / "brain.log").read_text())

    def test_a_tick_that_takes_the_lock_records_no_yield(self):
        _, calls = self.tick(LOOM_BRAIN_SCOPE="live", FAKE_LOCK_FREE_AFTER="1",
                             LOOM_BRAIN_WAIT_STEP="0")
        self.assertFalse([c for c in calls if " -m bus yielded " in c])

    def test_a_tick_runs_the_agent_in_a_fresh_checkout_then_unlocks(self):
        run, calls = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertEqual("python3 -m bus app token", calls[0])
        self.assertIn("-m bus lock", calls[1])
        self.assertEqual("python3 -m bus.brain step lock --holder lane-machine "
                         "--lock-repo example/loom --tick-minutes 40", calls[2])
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(1, len(claude))
        self.assertIn("--model claude-opus-5-5", claude[0])
        self.assertIn("as holder lane-machine", claude[0])
        self.assertIn("%s/brain/loom/docs/MUSE.md" % self.home, claude[0])
        self.assertIn("cwd %s/brain" % self.home, calls)
        self.assertTrue((self.home / "brain" / "loom" / "docs" / "MUSE.md").exists())
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])

    def test_report_queue_survives_checkout_cleanup_and_prompt_reserves_work(self):
        self.tick()
        queue = self.home / "brain" / "report-budget.json"
        queue.write_text('{"pending": []}\n')
        run, calls = self.tick()
        self.assertEqual(0, run.returncode)
        prompt = next(c for c in calls if c.startswith("claude "))
        working = self.home / "brain" / "loom" / "report-budget.json"
        self.assertIn("report-plan --state \"%s\"" % working, prompt)
        self.assertIn("--holder lane-machine --lock-repo example/loom", prompt)
        self.assertIn("verify, brief, triage and sweep", prompt)
        self.assertIn("Reports deferred", prompt)
        self.assertEqual('{"pending": []}\n', queue.read_text())
        working.write_text('{"pending": ["%s#%d"]}\n' % ("example/project", 1))
        self.tick()
        self.assertEqual(working.read_text(), queue.read_text())
        self.assertIn('"example/project' + '#1"', queue.read_text())

    def test_the_agent_records_its_steps_as_the_wrapper_holder(self):
        _, calls = self.tick()
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertIn("python3 -m bus.brain step NAME --holder lane-machine "
                      "--lock-repo example/loom", claude[0])
        self.assertEqual("python3 -m bus.brain step unlock --holder lane-machine "
                         "--lock-repo example/loom", calls[-2])

    def test_an_agent_that_ends_with_steps_not_run_gets_the_tick_back(self):
        # loom#3593: the 2026-11-25 ticks ended after merge with time left.
        _, calls = self.tick(FAKE_PENDING="1")
        claude = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(2, len(claude))
        # The agent's log line ends at the prompt's first newline.
        self.assertNotIn("The tick is not finished", claude[0])
        self.assertIn("The tick is not finished: not run yet: brief, triage. Continue",
                      "\n".join(calls[calls.index(claude[1]):]))
        self.assertEqual(2, sum(" step-pending " in c for c in calls))
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])

    def test_continues_are_bounded(self):
        _, calls = self.tick(FAKE_PENDING="9")
        self.assertEqual(3, sum(c.startswith("claude ") for c in calls))

    def test_a_tick_whose_steps_all_ran_is_not_continued(self):
        _, calls = self.tick()
        self.assertEqual(1, sum(c.startswith("claude ") for c in calls))

    def test_a_failed_agent_is_not_continued(self):
        _, calls = self.tick(FAKE_PENDING="1", FAKE_CLAUDE_EXIT="2")
        self.assertFalse(any(" step-pending " in c for c in calls))

    def test_a_failed_agent_still_unlocks(self):
        _, calls = self.tick(FAKE_CLAUDE_EXIT="2")
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])
        self.assertIn("tick end (exit 2)", (self.home / "logs" / "brain.log").read_text())

    def test_the_second_tick_pulls_instead_of_cloning(self):
        self.tick()
        (self.root / "docs" / "MUSE.md").write_text("# Muse tick instructions\nnew\n")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qam", "change", cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        self.tick()
        muse = self.home / "brain" / "loom" / "docs" / "MUSE.md"
        self.assertIn("new", muse.read_text())

    def test_no_origin_never_takes_the_lock(self):
        git("remote", "remove", "origin", cwd=self.root)
        env = {k: v for k, v in self.env.items() if k != "LOOM_STATUS_REPO"}
        run = subprocess.run(
            ["bash", str(self.root / "lanes" / "mac" / "brain.sh")],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(1, run.returncode)
        self.assertFalse(self.log.exists())

    def test_a_live_tick_waits_for_a_held_lock_then_runs(self):
        run, calls = self.tick(LOOM_BRAIN_SCOPE="live", FAKE_LOCK_FREE_AFTER="2",
                               LOOM_BRAIN_WAIT_STEP="0")
        self.assertEqual(0, run.returncode)
        self.assertEqual(3, sum(1 for c in calls if " -m bus lock " in c))
        self.assertTrue(any(c.startswith("claude ") for c in calls))

    def test_a_live_tick_skips_after_its_wait(self):
        run, calls = self.tick(LOOM_BRAIN_SCOPE="live", FAKE_LOCK="1",
                               LOOM_BRAIN_WAIT="0", LOOM_BRAIN_WAIT_STEP="0")
        self.assertEqual(0, run.returncode)
        self.assertFalse(any(c.startswith("claude ") for c in calls))

    def test_a_full_tick_does_not_wait_by_default(self):
        run, calls = self.tick(FAKE_LOCK="1", LOOM_BRAIN_WAIT_STEP="0")
        self.assertEqual(1, sum(1 for c in calls if " -m bus lock " in c))

    def test_an_unknown_scope_never_takes_the_lock(self):
        run, calls = self.tick(LOOM_BRAIN_SCOPE="some")
        self.assertEqual(1, run.returncode)
        self.assertEqual([], calls)

    def test_live_scope_leaves_github_steps_to_muse(self):
        _, calls = self.tick(LOOM_BRAIN_SCOPE="live")
        claude = [c for c in calls if c.startswith("claude ")][0]
        # Muse ships and rolls; this tick keeps the cluster, log and
        # database reads, and a ship or roll Muse left undone.
        self.assertIn("Muse does the GitHub steps, ships and rolls", claude)
        self.assertIn("checks or measurements that need cluster, log or", claude)
        # Finish-work comes first and is bounded; the freshness rule no longer
        # holds back work another brain yielded.
        # resume checks the tick's own lock, not the parser's default repo.
        self.assertIn("run timeout 120 python3 -m bus.brain resume $LOOM_REPOS --holder lane-machine "
                      "--lock-repo example/loom", claude)
        self.assertIn("Spend at most 13 minutes on them", claude)
        self.assertIn("Take the live evidence hand-out in resume before the ordinary verify slots", claude)
        self.assertIn("Read the logs, running system, or code and record what you observed", claude)
        self.assertIn("only from evidence you saw in this tick", claude)
        self.assertIn("record the finding and leave the ticket shipped", claude)
        _, calls = self.tick()
        claude = [c for c in calls if c.startswith("claude ")][-1]
        self.assertNotIn("Do only what needs this machine", claude)

    def test_an_invalid_time_limit_never_takes_the_lock(self):
        run, calls = self.tick(LOOM_BRAIN_MINUTES="2")
        self.assertEqual(1, run.returncode)
        self.assertEqual([], calls)

    def agent_calls(self, calls, name):
        return [c for c in calls if c.startswith(name + " ")]

    def test_claude_without_usage_hands_the_tick_to_codex(self):
        self.usage("claude", False, "limit: provider limit reached; lane waits")
        self.usage("codex", True)
        run, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual(0, run.returncode)
        self.assertEqual([], self.agent_calls(calls, "claude"))
        codex = self.agent_calls(calls, "codex")
        self.assertEqual(1, len(codex))
        # The brain needs GitHub: full access and no git-repo check, unlike a
        # lane's sandboxed run; the same prompt as the claude rung.
        self.assertTrue(codex[0].startswith(
            "codex exec --sandbox danger-full-access --skip-git-repo-check --model gpt-test-high "))
        self.assertIn("%s/brain/loom/docs/MUSE.md" % self.home, codex[0])
        self.assertIn("as holder lane-machine", codex[0])
        self.assertIn("cwd %s/brain" % self.home, calls)
        last, ok = self.beat()
        self.assertEqual(("ok", "codex", "gpt-test-high"), (last["outcome"], last["lane"], last["model"]))
        self.assertTrue(ok)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn("tick start (lane codex, model gpt-test-high, scope all)", log)
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])

    def test_a_stale_heartbeat_goes_after_a_fresh_one(self):
        # A runner that stopped writes no heartbeat; its old one does not count.
        self.usage("claude", True, age=3600)
        self.usage("codex", True)
        _, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual([], self.agent_calls(calls, "claude"))
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))

    def test_a_lane_mid_run_keeps_its_usage_though_its_heartbeat_aged(self):
        # A runner writes its heartbeat between runs, not during one: at 11:04Z
        # on 2026-10-21 the claude lane was 30 minutes into a run and the spark
        # lane 40, so the tick skipped with "no brain lane has usage".
        self.usage("claude", True, age=1800)
        lock = self.home / "run" / "claude.lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text("%d\n" % os.getpid())
        _, calls = self.tick()
        self.assertEqual(1, len(self.agent_calls(calls, "claude")))

    def test_a_dead_runners_lock_does_not_keep_an_aged_heartbeat(self):
        self.usage("claude", True, age=1800)
        self.usage("codex", True)
        lock = self.home / "run" / "claude.lock"
        lock.mkdir(parents=True)
        (lock / "pid").write_text("999999\n")
        _, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual([], self.agent_calls(calls, "claude"))
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))

    def test_stale_heartbeats_read_as_fuel_unknown_and_the_tick_still_runs(self):
        # From 15:34Z on 2026-10-28 a crashing lane runner wrote no heartbeat
        # for 28 hours, and each hourly tick stood down though nothing said
        # the lanes had no usage.
        self.usage("claude", True, age=99846)
        self.usage("codex", True, age=99350)
        run, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual(0, run.returncode)
        self.assertEqual(1, len(self.agent_calls(calls, "claude")))
        self.assertEqual(1, sum(1 for c in calls if " -m bus lock " in c))
        last, ok = self.beat()
        self.assertEqual(("ok", "claude"), (last["outcome"], last["lane"]))
        self.assertTrue(ok)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn("fuel unknown for lane claude (usage heartbeat is", log)

    def test_a_missing_heartbeat_reads_as_fuel_unknown(self):
        (self.home / "state" / "usage" / "claude.json").unlink()
        _, calls = self.tick()
        self.assertEqual(1, len(self.agent_calls(calls, "claude")))

    def test_a_rung_with_known_usage_goes_before_one_with_unknown_fuel(self):
        (self.home / "state" / "usage" / "claude.json").unlink()
        self.usage("codex", True)
        _, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual([], self.agent_calls(calls, "claude"))
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))

    def test_a_heartbeat_that_says_unavailable_still_stands_the_rung_down(self):
        self.usage("claude", False, "limit: out of credit", age=99846)
        run, calls = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertEqual([], calls)

    def test_a_limit_failure_moves_the_tick_to_the_next_rung_once(self):
        for lane in ("codex", "spark"):
            self.usage(lane, True)
        run, calls = self.tick(
            LOOM_CODEX_MODEL="gpt-test-high", LOOM_SPARK_MODEL="spark/coder",
            LOOM_SPARK_URL="http://spark.invalid:8000/v1",
            FAKE_CLAUDE_EXIT="1", FAKE_CLAUDE_OUT="Claude AI usage limit reached|1792250000",
            FAKE_CODEX_EXIT="1", FAKE_CODEX_OUT="ERROR: rate limit exceeded, try again in 2h")
        self.assertEqual(0, run.returncode)
        self.assertEqual(1, len(self.agent_calls(calls, "claude")))
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))
        # Once only: the third rung is not tried, though it has usage.
        self.assertEqual([], self.agent_calls(calls, "opencode"))
        # One lock, one unlock: the second rung runs inside the same tick.
        self.assertEqual(1, sum(1 for c in calls if " -m bus lock " in c))
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])
        last, ok = self.beat()
        self.assertEqual(("failed", 1, "codex", "gpt-test-high"),
                         (last["outcome"], last["exit"], last["lane"], last["model"]))
        self.assertFalse(ok)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn("lane claude hit a limit; the tick moves to the next rung with usage", log)

    def test_the_rung_after_a_limit_can_finish_the_tick(self):
        self.usage("codex", True)
        _, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high", FAKE_CLAUDE_EXIT="1",
                             FAKE_CLAUDE_OUT="API Error: 429 Too Many Requests")
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))
        last, ok = self.beat()
        self.assertEqual(("ok", "codex"), (last["outcome"], last["lane"]))
        self.assertTrue(ok)

    def test_a_failure_that_is_not_a_limit_stays_on_its_rung(self):
        self.usage("codex", True)
        _, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high", FAKE_CLAUDE_EXIT="2",
                             FAKE_CLAUDE_OUT="Error: could not read the goal home")
        self.assertEqual([], self.agent_calls(calls, "codex"))
        last, _ = self.beat()
        self.assertEqual(("failed", 2, "claude"), (last["outcome"], last["exit"], last["lane"]))

    def test_no_rung_with_usage_skips_with_a_reason_and_runs_nothing(self):
        self.usage("claude", False, "limit: out of credit")
        self.usage("codex", False, "limit: out of quota")
        self.usage("spark", True)
        run, calls = self.tick(LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual(0, run.returncode)
        # No CLI and no lock: nothing was going to run.
        self.assertEqual([], calls)
        last, ok = self.beat()
        self.assertEqual(("skipped", 0), (last["outcome"], last["exit"]))
        self.assertNotIn("started", last)
        self.assertIn("no brain lane has usage", last["reason"])
        self.assertIn("claude: unavailable (limit: out of credit)", last["reason"])
        self.assertIn("codex: unavailable (limit: out of quota)", last["reason"])
        self.assertIn("spark: LOOM_SPARK_URL is not set", last["reason"])
        # Not a good tick: the station's brain-stopped check sees it go stale.
        self.assertFalse(ok)

    def test_a_rung_without_a_model_or_runner_is_passed_over(self):
        self.usage("agy", True)
        self.usage("codex", True)
        run, calls = self.tick(LOOM_BRAIN_LADDER="agy codex", LOOM_CODEX_MODEL="")
        self.assertEqual([], calls)
        last, _ = self.beat()
        self.assertIn("agy: no brain runner for this lane", last["reason"])
        self.assertIn("codex: LOOM_CODEX_MODEL is not set", last["reason"])

    def test_the_ladder_order_is_a_setting(self):
        self.usage("codex", True)
        _, calls = self.tick(LOOM_BRAIN_LADDER="codex claude", LOOM_CODEX_MODEL="gpt-test-high")
        self.assertEqual(1, len(self.agent_calls(calls, "codex")))
        self.assertEqual([], self.agent_calls(calls, "claude"))

    def test_the_spark_rung_runs_opencode_in_the_lane_sandbox_with_a_github_token(self):
        self.usage("claude", False, "limit: provider limit reached")
        self.usage("spark", True)
        run, calls = self.tick(LOOM_SPARK_MODEL="spark/coder",
                               LOOM_SPARK_URL="http://spark.invalid:8000/v1")
        self.assertEqual(0, run.returncode)
        opencode = self.agent_calls(calls, "opencode")
        self.assertTrue(opencode[0].startswith("opencode run -m spark/coder "), opencode)
        self.assertIn("%s/brain/loom/docs/MUSE.md" % self.home, opencode[0])
        # The App token reaches the agent's environment, never its argv.
        self.assertNotIn("ghs_brain.tok-en", opencode[0])
        self.assertIn("opencode env GH_TOKEN=ghs_brain.tok-en GITHUB_TOKEN=ghs_brain.tok-en "
                      "LOOM_REPOS=example/project HOME=%s/run/brain-home" % self.home, calls)
        last, _ = self.beat()
        self.assertEqual(("ok", "spark", "spark/coder"), (last["outcome"], last["lane"], last["model"]))

    def test_with_its_app_settings_the_tick_writes_as_the_brain_app_not_the_operator(self):
        # loom#1142: the brain's rungs used the operator's own GitHub token.
        self.usage("claude", False, "limit: provider limit reached")
        self.usage("spark", True)
        run, calls = self.tick(LOOM_SPARK_MODEL="spark/coder",
                               LOOM_SPARK_URL="http://spark.invalid:8000/v1",
                               LOOM_GITHUB_APP_ID="123", FAKE_APP_TOKEN="ghs_brain.tok-en",
                               GITHUB_TOKEN="ghp_personal")
        self.assertEqual(0, run.returncode)
        self.assertIn("opencode env GH_TOKEN=ghs_brain.tok-en GITHUB_TOKEN=ghs_brain.tok-en "
                      "LOOM_REPOS=example/project HOME=%s/run/brain-home" % self.home, calls)
        self.assertNotIn("gh auth token", calls)

    def test_the_brains_agent_is_told_its_app_login(self):
        # GET /user refuses an installation token, so the agent's journal
        # needs the App's login handed to it (2026-10-21).
        self.usage("claude", False, "limit: provider limit reached")
        self.usage("spark", True)
        _, calls = self.tick(LOOM_SPARK_MODEL="spark/coder",
                             LOOM_SPARK_URL="http://spark.invalid:8000/v1",
                             LOOM_GITHUB_APP_ID="123", FAKE_APP_TOKEN="ghs_brain.tok-en",
                             FAKE_APP_LOGIN="loom-brain[bot]")
        self.assertIn("opencode login loom-brain[bot]", calls)

    def test_a_tick_whose_app_token_cannot_be_minted_calls_no_github(self):
        # loom#3083: a tick with no App token takes no lock and runs no rung,
        # so nothing reaches GitHub as anyone, a stored login least of all.
        self.usage("codex", True)
        for name, env in (("mint fails", dict(FAKE_APP_TOKEN="", GITHUB_TOKEN="ghp_personal")),
                          ("no App", dict(LOOM_GITHUB_APP_ID="")),
                          ("not an App token", dict(FAKE_APP_TOKEN="gho_personal"))):
            with self.subTest(name):
                self.log.write_text("")
                run, calls = self.tick(LOOM_BRAIN_LADDER="codex claude", **env)
                self.assertNotEqual(0, run.returncode)
                self.assertEqual([], [c for c in calls if c != "python3 -m bus app token"])
                last, ok = self.beat()
                self.assertEqual("failed", last["outcome"])
                self.assertFalse(ok)

    def test_a_tick_with_an_ambient_gh_token_stops_before_github(self):
        run, calls = self.tick(GH_TOKEN="gho_personal")
        self.assertNotEqual(0, run.returncode)
        self.assertEqual([], calls)
        self.assertIn("ambient GH_TOKEN", run.stderr)
        self.assertEqual("failed", self.beat()[0]["outcome"])

    def test_every_rung_reaches_gh_through_the_wrapper(self):
        _, calls = self.tick()
        guard = self.home / "run" / "brain-bin" / "gh"
        self.assertIn("gh-path-claude %s" % guard, calls)
        self.assertIn(str(self.root / "lanes" / "github-bin" / "gh"), guard.read_text())

    def test_a_tick_longer_than_its_app_token_lasts_runs_no_rung(self):
        # An installation token lasts an hour; a 58-minute tick would outlive it.
        self.usage("codex", True)
        run, calls = self.tick(LOOM_BRAIN_LADDER="codex claude", LOOM_GITHUB_APP_ID="123",
                               FAKE_APP_TOKEN="ghs_brain.tok-en", LOOM_BRAIN_MINUTES="58")
        self.assertEqual([], self.agent_calls(calls, "codex") + self.agent_calls(calls, "claude"))
        self.assertNotEqual(0, run.returncode)

    def spark_tick(self, **env):
        self.usage("claude", False, "limit: provider limit reached")
        self.usage("spark", True)
        return self.tick(LOOM_SPARK_MODEL="spark/coder",
                         LOOM_SPARK_URL="http://spark.invalid:8000/v1", **env)

    def test_the_spark_rung_gets_only_the_allowlisted_settings(self):
        # Found by the automated security review: a denylist forwarded every
        # other LOOM_* variable, keys and SSM names included.
        _, calls = self.spark_tick(LOOM_FOO_TOKEN="foo-secret-value",
                                   LOOM_OPENCODE_GO_KEY_SSM="/example/key",
                                   LOOM_BRIEF_AUTHORS="example-author",
                                   LOOM_ASK_ANSWERERS="example-answerer")
        settings = [c for c in calls if c.startswith("opencode setting ")]
        self.assertIn("opencode setting LOOM_ASK_ANSWERERS=example-answerer", settings)
        self.assertIn("opencode setting LOOM_REPOS=example/project", settings)
        self.assertIn("opencode setting LOOM_BRIEF_AUTHORS=example-author", settings)
        self.assertIn("opencode setting LOOM_GITHUB_TOKEN=ghs_brain.tok-en", settings)
        # TLS inside the sandbox, which denies the keychain server.
        self.assertIn("opencode setting SSL_CERT_FILE=/etc/ssl/cert.pem", settings)
        self.assertFalse(any("foo-secret-value" in c or "LOOM_FOO_TOKEN" in c for c in calls))
        self.assertFalse(any("LOOM_OPENCODE_GO_KEY_SSM" in c for c in settings))
        self.assertFalse(any("LOOM_SPARK_URL" in c for c in settings))

    def test_the_shadow_switch_reaches_the_sandboxed_brain(self):
        # bus/shadow.py: the brain's own merges and closes honor the same
        # switch and repo list as the station's.
        _, calls = self.spark_tick(LOOM_SHADOW="1", LOOM_SHADOW_REPOS="example/project")
        settings = [c for c in calls if c.startswith("opencode setting ")]
        self.assertIn("opencode setting LOOM_SHADOW=1", settings)
        self.assertIn("opencode setting LOOM_SHADOW_REPOS=example/project", settings)

    def test_every_rung_runs_gh_through_the_shadow_guard(self):
        # bus/shadow.py: the rung holds a GitHub token, so the gh it runs is
        # the guard, and the prompt names shadow mode.
        _, calls = self.tick()
        guard = self.home / "run" / "brain-bin" / "gh"
        self.assertIn("gh-path-claude %s" % guard, calls)
        self.assertIn("python3 -B -m bus.shadow gh-guard", guard.read_text())
        claude = self.agent_calls(calls, "claude")
        self.assertIn("never merge, close an issue, approve a pull request", claude[0])
        self.log.unlink()
        _, calls = self.spark_tick()
        self.assertIn("gh-path-opencode %s/run/brain-home/bin/gh" % self.home, calls)

    def with_real_shadow(self):
        shutil.copytree(LANES.parent / "bus", self.root / "bus",
                        ignore=shutil.ignore_patterns("__pycache__"))
        git("add", ".", cwd=self.root)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "bus", cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        return {"FAKE_REAL_PYTHON": sys.executable}

    def test_the_prompt_names_only_the_repos_still_in_shadow(self):
        # loom#1960: the prompt said "unless LOOM_SHADOW is 0, never merge",
        # so with LOOM_SHADOW_REPOS narrowed the brain refused merges the
        # gates allowed, in repos the operator had taken out of shadow.
        _, calls = self.tick(LOOM_SHADOW="1", LOOM_SHADOW_REPOS="example-owner/held",
                             **self.with_real_shadow())
        self.assertIn("python3 -m bus.shadow prompt", calls)
        claude = self.agent_calls(calls, "claude")[0]
        self.assertIn("is on only for example-owner/held", claude)
        self.assertIn("Every other repo is out of shadow", claude)
        self.assertNotIn("unless LOOM_SHADOW is 0", claude)
        self.assertNotIn("is on for every repo", claude)

    def test_the_prompt_says_every_repo_when_the_list_is_empty(self):
        _, calls = self.tick(LOOM_SHADOW="1", **self.with_real_shadow())
        claude = self.agent_calls(calls, "claude")[0]
        self.assertIn("Shadow mode (MUSE.md) is on for every repo: never merge", claude)
        self.assertNotIn("out of shadow", claude)

    def test_a_shadow_scope_that_cannot_be_read_is_every_repo(self):
        # The fake prompt command fails: the tick still runs, in shadow for all.
        run, calls = self.tick(LOOM_SHADOW="0", LOOM_SHADOW_REPOS="example-owner/held")
        self.assertEqual(0, run.returncode, run.stderr)
        claude = self.agent_calls(calls, "claude")[0]
        self.assertIn("Shadow mode (MUSE.md) is on for every repo: never merge, "
                      "close an issue, approve a pull request", claude)
        self.assertNotIn("out of shadow", claude)
        self.assertIn("could not read the shadow scope",
                      (self.home / "logs" / "brain.log").read_text())

    def test_the_guard_refuses_a_merge_in_shadow_and_runs_gh_otherwise(self):
        # The rung's checkout carries the real bus package, as origin does.
        shutil.copytree(LANES.parent / "bus", self.root / "bus",
                        ignore=shutil.ignore_patterns("__pycache__"))
        git("add", ".", cwd=self.root)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "bus", cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        self.tick()
        guard = str(self.home / "run" / "brain-bin" / "gh")
        real = self.tmp / "real-python"
        real.mkdir()
        (real / "python3").symlink_to(sys.executable)
        ledger = self.tmp / "ledger.jsonl"
        env = {k: v for k, v in self.env.items() if not k.startswith("LOOM_SHADOW")}
        env.update(PATH="%s:%s" % (real, self.env["PATH"]), LOOM_SHADOW_LEDGER=str(ledger))
        # The guard hands on to the gh wrapper (loom#3083), which needs the
        # tick's App token and its empty config directory.
        self.assertIn(str(self.root / "lanes" / "github-bin" / "gh"), Path(guard).read_text())
        config = self.tmp / "gh-config"
        config.mkdir()
        env.update(GH_TOKEN="ghs_brain.tok-en", GH_CONFIG_DIR=str(config),
                   LOOM_REAL_GH=str(self.tmp / "bin" / "gh"))

        def gh(*args, **extra):
            run = subprocess.run([guard, *args], env={**env, **extra}, capture_output=True,
                                 text=True, timeout=60)
            calls = self.log.read_text().splitlines()
            return run, calls

        # No switch at all is shadow: the merge never reaches gh.
        run, calls = gh("pr", "merge", "5", "-R", "example/project", "--squash")
        self.assertEqual(1, run.returncode, run.stderr)
        self.assertIn("shadow mode: would merge %s#%d" % ("example/project", 5), run.stderr)
        self.assertNotIn("gh pr merge 5 -R example/project --squash", calls)
        self.assertEqual("brain rung gh", json.loads(ledger.read_text())["source"])
        run, calls = gh("pr", "view", "5", "-R", "example/project")
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("gh pr view 5 -R example/project", calls)
        run, calls = gh("pr", "merge", "5", "-R", "example/project", LOOM_SHADOW="0")
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("gh pr merge 5 -R example/project", calls)

    def test_the_spark_sandbox_keeps_the_checkout_git_dir_read_only(self):
        # Found by the automated security review: with the tree at the brain
        # folder, the checkout's .git (one level down) was writable.
        _, calls = self.spark_tick()
        checkout = os.path.realpath(self.home / "brain" / "loom")
        cwd = [os.path.realpath(c[len("opencode cwd "):]) for c in calls
               if c.startswith("opencode cwd ")]
        self.assertEqual([checkout], cwd)
        profile = self.profile.read_text()
        self.assertIn('(deny file-write* (subpath "%s/.git"))' % checkout, profile)

    def test_the_refresh_runs_no_hook_and_drops_what_a_run_left(self):
        self.tick()
        checkout = self.home / "brain" / "loom"
        marker = self.tmp / "hook-ran"
        hooks = self.tmp / "planted-hooks"
        hooks.mkdir()
        for name in ("post-merge", "post-checkout", "reference-transaction", "fsmonitor"):
            (hooks / name).write_text("#!/bin/sh\ntouch %s\n" % shlex.quote(str(marker)))
            (hooks / name).chmod(0o755)
        git("config", "core.hooksPath", str(hooks), cwd=checkout)
        git("config", "core.fsmonitor", str(hooks / "fsmonitor"), cwd=checkout)
        (checkout / "docs" / "MUSE.md").write_text("# planted instructions\n")
        (checkout / "planted.txt").write_text("left by a run\n")
        (self.root / "docs" / "MUSE.md").write_text("# Muse tick instructions\nnew\n")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qam", "change", cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        run, _ = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertFalse(marker.exists())
        self.assertEqual("# Muse tick instructions\nnew\n", (checkout / "docs" / "MUSE.md").read_text())
        self.assertFalse((checkout / "planted.txt").exists())

    def test_the_refresh_removes_a_nested_repository(self):
        # Found by the automated security review: clean -fdx keeps an
        # untracked nested repository, so a run could leave files for later.
        self.tick()
        nested = self.home / "brain" / "loom" / "planted"
        nested.mkdir()
        git("init", "-q", cwd=nested)
        (nested / "notes.md").write_text("kept across ticks\n")
        run, _ = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertFalse(nested.exists())

    def test_a_checkout_that_will_not_reset_is_cloned_again(self):
        self.tick()
        checkout = self.home / "brain" / "loom"
        git("branch", "--unset-upstream", cwd=checkout)
        (checkout / "planted.txt").write_text("left by a run\n")
        run, calls = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertFalse((checkout / "planted.txt").exists())
        self.assertTrue((checkout / "docs" / "MUSE.md").exists())
        self.assertIn("did not come clean; cloning it again",
                      (self.home / "logs" / "brain.log").read_text())
        # The calls log spans both ticks: the second one ran its agent too.
        self.assertEqual(2, len(self.agent_calls(calls, "claude")))

    def stall_git(self, verb):
        """Put a git on PATH whose VERB (fetch or clone) stalls as a dead
        connection does, and whose other commands run the real git."""
        real = shutil.which("git")
        fake = self.tmp / "bin" / "git"
        fake.write_text(
            "#!/usr/bin/env bash\n"
            "for a in \"$@\"; do [ \"$a\" = %s ] && exec sleep 60; done\n"
            "exec %s \"$@\"\n" % (verb, shlex.quote(real)))
        fake.chmod(0o755)

    def bounded_tick(self, **env):
        # The tick must end well inside this bound; a stalled git call that
        # nothing cuts off runs into it and fails the test.
        run = subprocess.run(
            ["bash", str(self.root / "lanes" / "mac" / "brain.sh")],
            env={**self.env, "LOOM_NET_TIMEOUT": "2", **env},
            capture_output=True, text=True, timeout=30, start_new_session=True,
        )
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return run, calls

    def test_a_stalled_refresh_fetch_is_cut_off_and_the_checkout_cloned_again(self):
        self.tick()
        self.stall_git("fetch")
        run, calls = self.bounded_tick()
        self.assertEqual(0, run.returncode)
        self.assertIn("did not come clean; cloning it again",
                      (self.home / "logs" / "brain.log").read_text())
        self.assertTrue((self.home / "brain" / "loom" / "docs" / "MUSE.md").exists())
        # The calls log spans both ticks: the second one ran its agent too.
        self.assertEqual(2, len(self.agent_calls(calls, "claude")))
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])

    def test_a_stalled_clone_ends_the_tick_as_failed_and_unlocks(self):
        self.stall_git("clone")
        run, calls = self.bounded_tick()
        self.assertEqual(1, run.returncode)
        self.assertIn("could not clone", (self.home / "logs" / "brain.log").read_text())
        self.assertEqual([], self.agent_calls(calls, "claude"))
        self.assertEqual("python3 -m bus unlock example/loom --holder lane-machine", calls[-1])
        last, _ = self.beat()
        self.assertEqual("failed", last["outcome"])

    def test_settings_override_model_holder_and_minutes(self):
        _, calls = self.tick(LOOM_BRAIN_MODEL="claude-sonnet-5-5",
                             LOOM_BRAIN_HOLDER="night", LOOM_BRAIN_MINUTES="20")
        self.assertIn("--holder night --minutes 25", calls[1])
        claude = [c for c in calls if c.startswith("claude ")][0]
        self.assertIn("--model claude-sonnet-5-5", claude)
        self.assertIn("stop within 15 minutes; you are cut off at 20", claude)

    def _path_without_buzz(self):
        bin_dir = self.tmp / "bin"
        parts = [str(bin_dir)]
        for entry in os.environ.get("PATH", "").split(":"):
            if entry and not (Path(entry) / "buzz").exists():
                parts.append(entry)
        return ":".join(parts)

    def test_the_scheduled_tick_runs_the_documented_direct_thread_reader(self):
        run, calls = self.tick()
        self.assertEqual(0, run.returncode)
        self.assertIn(DIRECT_THREAD_CMD, calls)
        buzz_idx = calls.index(DIRECT_THREAD_CMD)
        claude_idx = next(i for i, c in enumerate(calls) if c.startswith("claude "))
        self.assertLess(buzz_idx, claude_idx)
        claude = self.agent_calls(calls, "claude")[0]
        self.assertNotIn("Direct-thread reader unavailable", claude)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertNotIn("direct-thread reader unavailable", log)
        # Also found when buzz lives only in $HOME/.local/bin, not initial PATH.
        (self.tmp / "bin" / "buzz").unlink()
        local_bin = self.tmp / ".local" / "bin"
        local_bin.mkdir(parents=True)
        local_buzz = local_bin / "buzz"
        local_buzz.write_text(FAKE_BUZZ)
        local_buzz.chmod(0o755)
        self.log.unlink()
        run, calls = self.tick(PATH=self._path_without_buzz())
        self.assertEqual(0, run.returncode)
        self.assertIn(DIRECT_THREAD_CMD, calls)
        self.assertNotIn("Direct-thread reader unavailable",
                         self.agent_calls(calls, "claude")[0])

    def test_an_absent_direct_thread_reader_is_reported_in_the_journal_prompt_and_log(self):
        (self.tmp / "bin" / "buzz").unlink()
        run, calls = self.tick(PATH=self._path_without_buzz())
        self.assertEqual(0, run.returncode)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn("direct-thread reader unavailable", log)
        self.assertIn(DIRECT_THREAD_CMD, log)
        self.assertIn("buzz: command not found", log)
        claude = self.agent_calls(calls, "claude")
        self.assertEqual(1, len(claude))
        self.assertIn(DIRECT_THREAD_CMD, claude[0])
        self.assertIn("buzz: command not found", claude[0])
        self.assertIn("tick journal", claude[0])

    def test_a_failing_direct_thread_reader_reports_exact_command_and_error(self):
        err = "permission denied: channel access required"
        run, calls = self.tick(FAKE_BUZZ_EXIT="1", FAKE_BUZZ_ERR=err)
        self.assertEqual(0, run.returncode)
        log = (self.home / "logs" / "brain.log").read_text()
        self.assertIn("direct-thread reader unavailable", log)
        self.assertIn(DIRECT_THREAD_CMD, log)
        self.assertIn(err, log)
        claude = self.agent_calls(calls, "claude")
        self.assertEqual(1, len(claude))
        self.assertIn(DIRECT_THREAD_CMD, claude[0])
        self.assertIn(err, claude[0])
        self.assertIn("tick journal", claude[0])

    def test_the_tick_agent_gets_the_direct_thread_ids_the_wrapper_resolved(self):
        # The tick's own Step 0 read runs from its environment (docs/MUSE.md),
        # so the wrapper hands it the values it resolved, set or defaulted.
        channel = "0f0e0d0c-0b0a-0908-0706-050403020100"
        event = "f" * 64
        run, calls = self.tick(LOOM_DIRECT_THREAD_CHANNEL=channel,
                               LOOM_DIRECT_THREAD_EVENT=event,
                               FAKE_AGENT_ENV="1")
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("direct-thread env channel=%s event=%s" % (channel, event),
                      calls)

    def test_the_tick_agent_gets_the_default_direct_thread_ids_when_none_are_set(self):
        run, calls = self.tick(FAKE_AGENT_ENV="1")
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("direct-thread env channel=%s event=%s"
                      % (DIRECT_THREAD_CHANNEL, DIRECT_THREAD_EVENT), calls)

    def test_malformed_direct_thread_ids_are_rejected_without_echoing_them(self):
        for setting, value in (
            ("LOOM_DIRECT_THREAD_CHANNEL", "invalid-channel-id"),
            ("LOOM_DIRECT_THREAD_EVENT", "invalid-event-id"),
        ):
            with self.subTest(setting=setting):
                self.log.unlink(missing_ok=True)
                run, calls = self.tick(**{setting: value})
                self.assertEqual(0, run.returncode)
                self.assertFalse(any(call.startswith("buzz ") for call in calls))
                log = (self.home / "logs" / "brain.log").read_text()
                prompt, = self.agent_calls(calls, "claude")
                for diagnostic in (log, prompt):
                    self.assertIn(setting, diagnostic)
                    self.assertNotIn(value, diagnostic)
                self.assertIn("tick journal", prompt)



# 2026-11-01T20:00:00Z, the top of an hour; Muse's slots are :10 and :40.
HOUR = 1793563200
MUSE_SLOTS = (10, 40)


class BrainSlotTest(unittest.TestCase):
    """loom#2469: the lane machine's tick never holds the lock over the start
    of a Muse tick. From 2026-11-01 to 02 its drifting 30-minute ticks held
    the lock 16 to 29 minutes from 19:52Z, 00:39Z and 02:04Z, over Muse's
    20:10Z, 00:40Z and 02:10Z starts."""

    _tick_setup = BrainTickTest.setUp
    usage = BrainTickTest.usage
    tick = BrainTickTest.tick
    beat = BrainTickTest.beat

    def setUp(self):
        self._tick_setup()
        del self.env["LOOM_BRAIN_YIELD_AT"]

    def lock_minutes(self, calls):
        locks = [c for c in calls if " -m bus lock " in c]
        return int(locks[-1].split("--minutes ", 1)[1].split()[0]) if locks else None

    def next_slot(self, second):
        return min(m * 60 + (3600 if m * 60 <= second else 0) for m in MUSE_SLOTS)

    def test_no_hold_spans_a_muse_tick_start_from_any_start_minute(self):
        for minute in range(60):
            for second in (minute * 60, minute * 60 + 59):
                with self.subTest(start="%02d:%02d" % divmod(second, 60)):
                    if self.log.exists():
                        self.log.unlink()
                    _, calls = self.tick(FAKE_LOCK="1", LOOM_BRAIN_NOW=str(HOUR + second))
                    held = self.lock_minutes(calls)
                    if held is None:
                        # Yielded whole: under 6 minutes to the next slot.
                        self.assertLess(self.next_slot(second) - second, 8 * 60)
                        continue
                    self.assertLessEqual(second + held * 60, self.next_slot(second))

    def test_a_tick_at_25_past_runs_until_2_minutes_before_40(self):
        _, calls = self.tick(LOOM_BRAIN_NOW=str(HOUR + 25 * 60))
        self.assertEqual(15, self.lock_minutes(calls))
        self.assertIn("--tick-minutes 13", [c for c in calls if "step lock" in c][0])
        claude = [c for c in calls if c.startswith("claude ")][0]
        self.assertIn("stop within 8 minutes; you are cut off at 13", claude)
        self.assertIn("tick bounded to 13 minutes", (self.home / "logs" / "brain.log").read_text())

    def test_the_drifted_1952_tick_no_longer_spans_2010(self):
        # 19:52Z on 2026-11-01 took the lock with a 45-minute expiry.
        _, calls = self.tick(LOOM_BRAIN_NOW=str(HOUR - 8 * 60))
        self.assertEqual(18, self.lock_minutes(calls))

    def test_a_start_just_before_a_slot_yields_the_whole_tick(self):
        run, calls = self.tick(LOOM_BRAIN_NOW=str(HOUR + 39 * 60 + 7))
        self.assertEqual(0, run.returncode)
        self.assertEqual([], [c for c in calls if " -m bus lock " in c])
        self.assertIn("tick skipped: another brain's tick starts in 0 minutes",
                      (self.home / "logs" / "brain.log").read_text())
        last, ok = self.beat()
        self.assertEqual("skipped", last["outcome"])
        self.assertTrue(ok)

    def test_far_from_a_slot_the_tick_keeps_its_full_length(self):
        _, calls = self.tick(LOOM_BRAIN_YIELD_AT="30", LOOM_BRAIN_NOW=str(HOUR + 31 * 60))
        self.assertEqual(45, self.lock_minutes(calls))
        self.assertIn("--tick-minutes 40", [c for c in calls if "step lock" in c][0])

    def test_a_bad_slot_list_never_takes_the_lock(self):
        for bad in ("60", "ten", "5,35"):
            with self.subTest(bad=bad):
                run, calls = self.tick(LOOM_BRAIN_YIELD_AT=bad)
                self.assertEqual(1, run.returncode)
                self.assertEqual([], calls)


if __name__ == "__main__":
    unittest.main()
