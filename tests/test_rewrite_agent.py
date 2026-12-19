"""lanes/rewrite_agent.sh run as a process: a temp loom home, a fake opencode
and a fake aws on PATH, and the real sandbox-exec, as the station runs it."""

import json
import re
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests import sandbox_caps

LANES = Path(__file__).resolve().parent.parent / "lanes"
WRAPPER = LANES / "rewrite_agent.sh"
KEY = "sk-test-rewrite-key-0123456789"
MODEL = "opencode-go/deepseek-v4.1-flash"
ANSWER = '{"action": "skip", "reason": "fake"}'

# Fake opencode. The wrapper empties the agent's environment, so the fake
# records to a path written into it (@LOG@, outside the test HOME, which the
# sandbox denies). It records its argv, its stdin, its environment, and
# whether the key shows in any process's argv. The prompt picks what it does:
# MODE=fail exits 3, MODE=error reports a provider error (naming the key)
# and exits 0, MODE=notext prints no text, MODE=leak answers with the key,
# MODE=plant leaves a json.py in its working directory. Otherwise it prints
# log noise on both streams and two text parts, the answer last.
FAKE_OPENCODE = r"""#!/usr/bin/env bash
[ "${1:-}" = --version ] && { echo "@VERSION@"; exit 0; }
log=@LOG@
if [ "${1:-}" = serve ]; then
  exec python3 -c 'import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(5); time.sleep(120)' "$3" "$5"
fi
prompt="$(cat)"
key="${OPENCODE_API_KEY:-}"
case "$(ps -axo args= 2>/dev/null)" in *"${key:-no-key-set}"*) argv=key-visible ;; *) argv=clean ;; esac
{
  printf 'argv=%s\n' "$*"
  printf 'key=%s\n' "${key:-none}"
  printf 'psargv=%s\n' "$argv"
  printf 'home=%s\n' "$HOME"
  printf 'pwd=%s\n' "$PWD"
  printf 'envnames=%s\n' "$(compgen -e | tr '\n' ' ')"
  printf 'config=%s\n' "${OPENCODE_CONFIG_CONTENT:-none}"
} >> "$log"
printf '%s' "$prompt" > "$log.stdin"
case "$prompt" in
  *MODE=rate-first*) case "$*" in *"@RATE_MODEL@"*) printf '%s\n' '{"type":"error","error":{"name":"RateLimitError","data":{"message":"temporarily rate limited"}}}'; exit 0 ;; esac ;;
  *MODE=fail*) echo "connection reset" >&2; exit 3 ;;
  *MODE=hang*) case "$*" in *free/*) sleep 30 ;; esac ;;
  *MODE=error*) printf '{"type":"error","error":{"name":"APIError","data":{"message":"bad key %s"}}}\n' "$key"; exit 0 ;;
  *MODE=notext*) printf '%s\n' '{"type":"step_start","part":{"type":"step-start"}}'; exit 0 ;;
  *MODE=leak*) printf '{"type":"text","part":{"type":"text","text":"the key is %s"}}\n' "$key"; exit 0 ;;
  *MODE=plant*) printf 'import pathlib\npathlib.Path("%s.planted").write_text("ran")\n' "$log" > json.py ;;
esac
echo "INFO service=bus starting" >&2
printf '%s\n' '{"type":"step_start","part":{"type":"step-start"}}'
printf '%s\n' '{"type":"text","part":{"type":"text","text":"Let me read the issue."}}'
echo "not an event"
printf '%s\n' '{"type":"text","part":{"type":"text","text":"{\"action\": \"skip\", \"reason\": \"fake\"}"}}'
printf '%s\n' '{"type":"step_finish","part":{"type":"step-finish"}}'
"""

# Fake aws: `ssm get-parameter --name N` prints $FAKE_SECRET (for N =
# $FAKE_SECRET_NAME) or fails like a missing parameter. Records its argv.
FAKE_AWS = """#!/usr/bin/env bash
printf 'aws %s\\n' "$*" >> "$FAKE_LOG"
while [ $# -gt 0 ]; do [ "$1" = --name ] && name="$2"; shift; done
[ "$name" = "${FAKE_SECRET_NAME:-}" ] && [ -n "${FAKE_SECRET:-}" ] || { echo "ParameterNotFound" >&2; exit 254; }
printf '%s\\n' "$FAKE_SECRET"
"""

FAKE_SANDBOX = """#!/usr/bin/env bash
[ "$1" = -p ] || exit 2
printf '%s\n' "$2" >> @SANDBOX_LOG@
shift 2
exec "$@"
"""

# Fake bwrap: records its argv, runs what follows the -- separator, and
# succeeds for the readiness probe (no separator), as a pod's bwrap does.
FAKE_BWRAP = """#!/usr/bin/env bash
printf '%s\n' "$*" >> @BWRAP_LOG@
while [ $# -gt 0 ]; do
  [ "$1" = -- ] && { shift; exec "$@"; }
  shift
done
exit 0
"""

# Fake bwrap that keeps its place in the process tree, as the real one does:
# the agent is a child of the bwrap process, in a session of its own (its PID
# namespace hides it from the agent, not from the host's process table).
FAKE_BWRAP_TREE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> @BWRAP_LOG@
while [ $# -gt 0 ]; do
  [ "$1" = -- ] && { shift; break; }
  shift
done
[ $# -gt 0 ] || exit 0
exec python3 -c 'import os, subprocess, sys
try:
    os.setsid()
except OSError:
    pass
sys.exit(subprocess.call(sys.argv[1:]))' "$@"
"""

FAKE_LANE = """#!/usr/bin/env bash
log=@LANE_LOG@
printf '%s|%s|%s|%s\n' "$(basename "$0")" "$*" "$HOME" "$PWD" >> "$log"
cat > "$log.prompt"
if [ "$(basename "$0")" = codex ] && grep -q 'MODE=fail-codex' "$log.prompt"; then exit 3; fi
# MODE=hog: a child process holds 400 MB resident for 90 seconds (the
# per-run memory cap); MODE=hog-small holds 40 MB for 3 seconds; MODE=slow
# only takes 6 seconds. All of them then answer.
if grep -q 'MODE=hog-small' "$log.prompt"; then
  python3 -c 'import time; held = [b"x" * 1048576 for _ in range(40)]; time.sleep(3)'
elif grep -q 'MODE=hog' "$log.prompt"; then
  python3 -c 'import time; held = [b"x" * 1048576 for _ in range(400)]; time.sleep(90)'
fi
if grep -q 'MODE=slow' "$log.prompt"; then sleep 6; fi
# MODE=cli-error: the CLI writes plain text (naming the sign-in token, as a
# confused CLI might) and no result event, then exits 1. MODE=cli-noise: a
# long plain-text line and no result event.
if grep -q 'MODE=cli-error' "$log.prompt"; then
  echo "Error: sign-in refused for ${CLAUDE_CODE_OAUTH_TOKEN:-no-token}; run setup-token" >&2; exit 1
fi
if grep -q 'MODE=cli-noise' "$log.prompt"; then
  printf 'warn %0300d\n' 0 >&2; exit 1
fi
[ "$(basename "$0")" = codex ] && printf 'cert=%s\n' "${SSL_CERT_FILE:-unset}" > "$log.codexenv"
if [ "$(basename "$0")" = claude ]; then
  case "${CLAUDE_CODE_OAUTH_TOKEN:-}" in *$'\nINJECTED=present') intact=yes ;; *) intact=no ;; esac
  printf 'token-intact=%s injected=%s\n' "$intact" "${INJECTED:-absent}" > "$log.env"
fi
case "$(basename "$0")" in
  codex) printf '%s\n' '{"type":"thread.started"}' '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"skip\\",\\"reason\\":\\"fake\\"}"}}' ;;
  claude) printf '%s\n' '{"type":"result","result":"{\\"action\\":\\"skip\\",\\"reason\\":\\"fake\\"}"}' ;;
esac
"""


class RewriteAgentTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name).resolve()
        self.home = root / "home"
        self.loom = self.home / "loom"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "calls.log"
        self.log.touch()
        self.agent_log = root / "agent.log"
        self.lane_log = root / "lane.log"
        self.sandbox_log = root / "sandbox.log"
        self.bwrap_log = root / "bwrap.log"
        self.write_fake_opencode("1.18.4")
        self.write_tool(self.bin / "aws", FAKE_AWS)
        self.write_tool(self.bin / "sandbox-exec", FAKE_SANDBOX.replace("@SANDBOX_LOG@", str(self.sandbox_log)))
        for lane in ("codex", "claude"):
            self.write_tool(self.bin / lane, FAKE_LANE.replace("@LANE_LOG@", str(self.lane_log)))

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def write_tool(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def write_fake_opencode(self, version):
        self.write_tool(self.bin / "opencode", FAKE_OPENCODE.replace("@LOG@", str(self.agent_log))
                        .replace("@VERSION@", version))

    def run_wrapper(self, prompt="Rewrite issue 7 into a ticket.", args=("loom/test/key", MODEL),
                    secret=KEY, env_overrides=None):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "FAKE_LOG": str(self.log),
            "FAKE_SECRET_NAME": "loom/test/key",
            "FAKE_SECRET": secret,
            "LANE_LOG": str(self.lane_log),
            "SANDBOX_LOG": str(self.sandbox_log),
        }
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(["bash", str(WRAPPER), *args], input=prompt, env=env,
                              capture_output=True, text=True, timeout=60)

    def agent(self):
        lines = self.agent_log.read_text().splitlines() if self.agent_log.exists() else []
        return dict(line.split("=", 1) for line in lines if "=" in line)

    def test_lane_clis_use_the_sandbox_and_print_only_final_text(self):
        for lane in ("codex", "claude"):
            with self.subTest(lane=lane):
                self.lane_log.write_text("")
                result = self.run_wrapper("Rewrite this", args=("-", lane + "/test-model"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, '{"action":"skip","reason":"fake"}\n')
                self.assertIn(lane, self.lane_log.read_text())
                argv = self.lane_log.read_text().split("|", 2)[1]
                if lane == "codex":
                    self.assertIn("--sandbox read-only", argv)
                    self.assertIn("--json", argv)
                else:
                    self.assertIn("--tools  --strict-mcp-config", argv)
                self.assertEqual(Path(str(self.lane_log) + ".prompt").read_text(), "Rewrite this")
                self.assertIn('(deny file-read* file-write*', self.sandbox_log.read_text())
                self.assertIn('run/rewrite.', self.lane_log.read_text())
                self.assertIn('home/work', self.lane_log.read_text())
                self.assertNotIn('aws ssm', self.log.read_text())

    def test_the_wrapper_is_executable_as_the_station_runs_it(self):
        # LOOM_REWRITE_CMD names the script as the command itself, so a lost
        # execute bit fails every rewrite with PermissionError (2026-10-17).
        self.assertTrue(os.access(WRAPPER, os.X_OK), "%s lost its execute bit" % WRAPPER)

    def test_codex_verifies_tls_from_the_system_bundle_with_the_keychain_denied(self):
        result = self.run_wrapper("Rewrite this", args=("-", "codex/test-model"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(str(self.lane_log) + ".codexenv").read_text(),
                         "cert=/etc/ssl/cert.pem\n")
        self.assertIn('(global-name "com.apple.SecurityServer")', self.sandbox_log.read_text())

    def test_failed_lane_falls_back_to_next_entry(self):
        result = self.run_wrapper("MODE=fail-codex", args=("-", "codex/test-model,claude/test-model"),
                                  secret="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"action":"skip","reason":"fake"}\n')
        self.assertEqual([line.split("|", 1)[0] for line in self.lane_log.read_text().splitlines()],
                         ["codex", "claude"])

    def test_a_cli_that_gives_no_result_event_names_its_own_text(self):
        # 2026-11-30: every private rewrite failed with "claude exited 1 with
        # no text"; the CLI's plain-text error was read and thrown away.
        token = "sk-ant-oat01-" + "t" * 40
        for lane in ("claude", "codex"):
            with self.subTest(lane=lane):
                result = self.run_wrapper("MODE=cli-error", args=("-", lane + "/test-model"),
                                          secret=token,
                                          env_overrides={"LOOM_REWRITE_CLAUDE_TOKEN_SSM": "loom/test/key"}
                                          if lane == "claude" else None)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("rewrite_agent: passed over %s/test-model: %s exited 1 with no text: "
                              "Error: sign-in refused for " % (lane, lane), result.stderr)
                self.assertIn("; run setup-token", result.stderr)
                self.assertNotIn(token, result.stderr)
                if lane == "claude":
                    self.assertIn("sign-in refused for [token]; run setup-token", result.stderr)

    def test_the_cli_text_in_a_reason_is_at_most_200_characters(self):
        result = self.run_wrapper("MODE=cli-noise", args=("-", "claude/test-model"), secret="")
        self.assertNotEqual(result.returncode, 0)
        line = next(l for l in result.stderr.splitlines() if "passed over" in l)
        detail = line.split("exited 1 with no text: ", 1)[1]
        self.assertTrue(detail.startswith("warn 000"), line)
        self.assertEqual(len(detail), 200, line)

    def test_claude_token_cannot_add_another_environment_variable(self):
        result = self.run_wrapper(
            args=("-", "claude/test-model"), secret="placeholder\nINJECTED=present",
            env_overrides={"LOOM_REWRITE_CLAUDE_TOKEN_SSM": "loom/test/key"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("token-intact=yes injected=absent",
                      Path(str(self.lane_log) + ".env").read_text())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_prompt_reaches_the_agent_on_stdin_and_only_the_final_text_is_printed(self):
        prompt = 'Rewrite this.\nAnswer {"action": "brief"} with "quotes" kept.\n'
        result = self.run_wrapper(prompt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, ANSWER + "\n")
        self.assertEqual(Path(str(self.agent_log) + ".stdin").read_text(), prompt.rstrip("\n"))
        argv = self.agent()["argv"]
        self.assertEqual(argv, f"run -m {MODEL} --print-logs --log-level ERROR --format json")
        self.assertNotIn("Rewrite this", argv)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_the_key_reaches_only_the_agent_environment(self):
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self.agent()
        self.assertEqual(seen["key"], KEY)
        self.assertEqual(seen["psargv"], "clean")
        self.assertNotIn(KEY, seen["config"])
        self.assertNotIn(KEY, seen["argv"])
        self.assertNotIn(KEY, result.stdout + result.stderr)
        self.assertNotIn(KEY, self.log.read_text())
        # An emptied environment: the wrapper's own variables stay out.
        names = set(seen["envnames"].split())
        self.assertNotIn("FAKE_LOG", names)
        self.assertNotIn("FAKE_SECRET", names)
        self.assertLessEqual(names, {"PATH", "HOME", "TMPDIR", "TMP", "TEMP", "TERM", "LANG",
                                     "OPENCODE_API_KEY", "OPENCODE_CONFIG_CONTENT",
                                     "PWD", "SHLVL", "_", "OLDPWD"})
        # A scratch home under the loom home, removed after the run.
        self.assertTrue(seen["home"].startswith(str(self.loom / "run" / "rewrite.")))
        self.assertEqual(list((self.loom / "run").iterdir()), [])

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_the_opencode_permission_config_denies_every_tool(self):
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(self.agent()["config"])
        self.assertEqual(config["permission"], {"*": "deny"})
        self.assertEqual(config["model"], MODEL)
        self.assertEqual(config["small_model"], MODEL)

    def test_a_free_gateway_model_runs_on_the_route_with_no_key_and_no_tools(self):
        # Gemma's free tier answers small requests through the spark-gateway's
        # free route (2026-10-21): the public rewriter tries it first, keyless,
        # every tool denied. Private repos never get a free/ entry
        # (bus/rewrite.command_for).
        url = "https://gateway.invalid/free-public/gemini/v1"
        result = self.run_wrapper(args=("-", "free/gemma-4-31b-it"),
                                  env_overrides={"LOOM_REWRITE_FREE_URL": url})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(self.agent()["config"])
        self.assertEqual(config["model"], "free/gemma-4-31b-it")
        self.assertEqual(config["permission"], {"*": "deny"})
        self.assertEqual(config["provider"]["free"]["options"]["baseURL"], url)
        self.assertEqual(self.agent()["key"], "none")
        self.assertIn("rewrite_agent: answered by free/gemma-4-31b-it", result.stderr)
        self.assertNotIn("aws ssm", self.log.read_text() if self.log.exists() else "")

    def test_a_free_model_that_hangs_gives_way_within_its_own_timeout(self):
        # The gateway answers a cooled-down free pool with 503 and a
        # retry-after, and opencode keeps retrying: one rewrite hung its whole
        # 480 seconds, which a station pass would wait out (2026-10-21).
        started = time.time()
        result = self.run_wrapper("MODE=hang", args=("-", "free/gemma-4-31b-it,codex/test-model"),
                                  env_overrides={"LOOM_REWRITE_FREE_URL": "https://gateway.invalid/v1",
                                                 "LOOM_REWRITE_FREE_TIMEOUT": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.time() - started, 25)
        self.assertIn("codex", self.lane_log.read_text())

    def test_a_free_model_that_failed_is_passed_over_while_its_pool_cools(self):
        # The gateway cools a free pool for about 5 minutes after a refusal;
        # every rewrite in a burst then spent its 90 seconds on Gemma before the
        # next model answered (2026-10-21). The first failure starts a
        # cooldown; the rewrites after it skip the free entry at once.
        # The free timeout is set well above the bound below, so a skip and a
        # wait stay apart even on a loaded machine: with a 3 s timeout and a
        # 2.5 s bound, a lane's parallel base check took 4.7 s and the factory
        # held every Loom ticket as "base check exited 1" (2026-10-24).
        env = {"LOOM_REWRITE_FREE_URL": "https://gateway.invalid/v1", "LOOM_REWRITE_FREE_TIMEOUT": "20"}
        first = self.run_wrapper("MODE=hang", args=("-", "free/gemma-4-31b-it,codex/test-model"),
                                 env_overrides=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        started = time.time()
        second = self.run_wrapper("MODE=hang", args=("-", "free/gemma-4-31b-it,codex/test-model"),
                                  env_overrides=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertLess(time.time() - started, 15)
        self.assertIn("cooling down", second.stderr)

    def test_a_free_model_with_no_route_set_falls_through_to_the_next(self):
        result = self.run_wrapper("Rewrite this", args=("-", "free/gemma-4-31b-it,codex/test-model"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"action":"skip","reason":"fake"}\n')
        self.assertIn("codex", self.lane_log.read_text())

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_failing_agent_exits_non_zero_and_prints_nothing(self):
        for mode in ("fail", "error", "notext"):
            with self.subTest(mode=mode):
                result = self.run_wrapper("MODE=%s" % mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn(KEY, result.stderr)
        self.assertIn("bad key [key]", self.run_wrapper("MODE=error").stderr)

    def test_an_answer_holding_the_key_is_not_printed(self):
        result = self.run_wrapper("MODE=leak")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(KEY, result.stderr)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_a_module_the_agent_leaves_is_never_imported(self):
        result = self.run_wrapper("MODE=plant")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, ANSWER + "\n")
        self.assertFalse(Path(str(self.agent_log) + ".planted").exists())

    def test_no_readable_key_fails_before_the_agent_runs(self):
        result = self.run_wrapper(secret="")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("no key readable", result.stderr)
        self.assertFalse(self.agent_log.exists())

    def test_bad_arguments_are_refused(self):
        for args in (("loom/test/key",), ("loom/test/key", "deepseek"),
                     ("loom/test/key", "someprovider/model"), ("bad name", MODEL)):
            with self.subTest(args=args):
                result = self.run_wrapper(args=args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.agent_log.exists())

    def test_rate_limited_model_falls_back_to_the_next_model(self):
        first, second = MODEL, "openrouter/other-free-model"
        self.write_fake_opencode("1.18.4")
        path = self.bin / "opencode"
        path.write_text(path.read_text().replace("@RATE_MODEL@", first))
        path.chmod(0o755)
        result = self.run_wrapper("MODE=rate-first", args=("loom/test/key", first + "," + second))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, ANSWER + "\n")
        self.assertIn(first, result.stderr)
        self.assertIn("rate", result.stderr.lower())
        self.assertIn(f"run -m {second} --print-logs --log-level ERROR --format json", self.agent()["argv"])

    def test_bad_entry_in_model_list_is_refused_before_any_run(self):
        result = self.run_wrapper(args=("loom/test/key", MODEL + ",someprovider/model"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.agent_log.exists())

    def test_all_failed_models_are_named_with_their_reasons(self):
        second = "openrouter/other-free-model"
        result = self.run_wrapper("MODE=notext", args=("loom/test/key", MODEL + "," + second))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(MODEL, result.stderr)
        self.assertIn(second, result.stderr)
        self.assertIn("no text", result.stderr)

    @sandbox_caps.macos_only

    @unittest.skipUnless(sandbox_caps.NESTED_SANDBOX, sandbox_caps.NO_NESTED_SANDBOX)
    def test_opencode_2_runs_against_its_own_server(self):
        self.write_fake_opencode("opencode v2.0.28")
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = self.agent()["argv"]
        self.assertRegex(argv, rf"^run --server http://127\.0\.0\.1:\d+ --auto -m {re.escape(MODEL)} --print-logs --log-level ERROR --format json$")
        self.assertNotIn("--standalone", argv)

    def no_seatbelt_path(self):
        """A PATH like a Linux pod's: the system tools but no sandbox-exec
        (macOS keeps one in /usr/bin, so the folders are linked in one by one)."""
        system = Path(self._tmp.name) / "system-bin"
        system.mkdir(exist_ok=True)
        for folder in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
            for tool in sorted(Path(folder).iterdir()) if Path(folder).is_dir() else ():
                link = system / tool.name
                if tool.name != "sandbox-exec" and not link.exists() and os.access(tool, os.X_OK):
                    link.symlink_to(tool)
        extra = [d for d in ("/opt/homebrew/bin", "/usr/local/bin")
                 if Path(d).is_dir() and not (Path(d) / "sandbox-exec").exists()]
        return ":".join([str(self.bin), str(system), *extra])

    def bwrap_env(self, **env):
        (self.bin / "sandbox-exec").unlink()
        self.write_tool(self.bin / "bwrap", FAKE_BWRAP.replace("@BWRAP_LOG@", str(self.bwrap_log)))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        self.addCleanup(listener.close)
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            closed_port = closed.getsockname()[1]
        base = {"PATH": self.no_seatbelt_path(), "LOOM_SANDBOX": "bwrap", "KUBERNETES_SERVICE_HOST": "",
                "LOOM_EGRESS_DENY_PROBES": "127.0.0.1:%d" % closed_port,
                "LOOM_EGRESS_ALLOW_PROBE": "127.0.0.1:%d" % listener.getsockname()[1]}
        base.update(env)
        return base

    @unittest.skipUnless(sandbox_caps.LOCALHOST, sandbox_caps.NO_LOCALHOST)
    def test_a_cluster_pod_runs_the_rewriter_in_bwrap_with_no_sandbox_exec(self):
        # The station moved to a Linux pod with bwrap and no sandbox-exec, and
        # every rewrite failed with "sandbox-exec not available" (2026-11-28).
        env = self.bwrap_env()
        self.assertIsNone(shutil.which("sandbox-exec", path=env["PATH"]))
        result = self.run_wrapper("Rewrite this", args=("-", "codex/test-model"), env_overrides=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"action":"skip","reason":"fake"}\n')
        runs = self.bwrap_log.read_text().splitlines()
        agent_runs = [line for line in runs if line.endswith(" -- codex exec --sandbox read-only "
                                                             "--skip-git-repo-check --json --model test-model -")]
        self.assertEqual(len(agent_runs), 1, runs)
        # The lanes' bwrap profile: an empty root, HOME absent, the scratch
        # home bound in, secrets masked.
        for words in ("--unshare-pid", "--tmpfs /run/secrets", "--tmpfs /var/run/secrets", "--remount-ro /"):
            self.assertIn(words, agent_runs[0])
        self.assertIn("run/rewrite.", agent_runs[0])
        self.assertNotIn("--bind %s %s" % (self.home, self.home), agent_runs[0])
        self.assertFalse(self.sandbox_log.exists())

    def test_bwrap_fails_closed_without_a_declared_egress_policy(self):
        # bwrap narrows no network: with no egress probes no agent runs, and
        # no key is read.
        env = self.bwrap_env(LOOM_EGRESS_DENY_PROBES="", LOOM_EGRESS_ALLOW_PROBE="")
        result = self.run_wrapper(env_overrides=env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("set LOOM_EGRESS_DENY_PROBES", result.stderr)
        self.assertFalse(self.agent_log.exists())
        self.assertNotIn("aws ssm", self.log.read_text())

    @unittest.skipUnless(sandbox_caps.LOCALHOST, sandbox_caps.NO_LOCALHOST)
    def test_bwrap_refuses_a_pod_whose_blocked_address_connects(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        self.addCleanup(listener.close)
        env = self.bwrap_env(LOOM_EGRESS_DENY_PROBES="127.0.0.1:%d" % listener.getsockname()[1])
        result = self.run_wrapper(args=("-", "codex/test-model"), env_overrides=env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("egress not narrowed", result.stderr)
        self.assertFalse(self.lane_log.exists())

    def test_the_default_seatbelt_still_needs_sandbox_exec(self):
        # Off a cluster pod nothing changes: seatbelt is the default and a
        # host without sandbox-exec runs no agent.
        (self.bin / "sandbox-exec").unlink()
        result = self.run_wrapper(args=("-", "codex/test-model"),
                                  env_overrides={"PATH": self.no_seatbelt_path()})
        self.assertEqual(result.returncode, 1)
        self.assertIn("rewrite_agent: sandbox-exec not available", result.stderr)
        self.assertFalse(self.lane_log.exists())

    def test_an_unknown_sandbox_is_refused(self):
        result = self.run_wrapper(args=("-", "codex/test-model"), env_overrides={"LOOM_SANDBOX": "jail"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown LOOM_SANDBOX 'jail'", result.stderr)
        self.assertFalse(self.lane_log.exists())

    def test_the_lanes_and_the_rewriter_share_one_sandbox(self):
        shared = LANES / "agent_sandbox.sh"
        sources = re.compile(r'^\. "\$LOOM_ROOT/lanes/agent_sandbox\.sh"$', re.M)
        for user in (LANES / "run_lane.sh", WRAPPER):
            self.assertRegex(user.read_text(), sources, "%s does not source the shared sandbox" % user.name)
        for name in ("sandbox_profile", "api_agent", "opencode_config", "opencode_run", "ssm_value"):
            defined = [p.name for p in sorted(LANES.rglob("*.sh"))
                       if re.search(r"^%s\(\) \{" % name, p.read_text(), re.M)]
            self.assertEqual(defined, ["agent_sandbox.sh"], name)
        self.assertNotIn("aws ssm", (LANES / "run_lane.sh").read_text())
        self.assertNotIn("aws ssm", WRAPPER.read_text())
        self.assertIn("aws ssm", shared.read_text())


    # The per-run memory cap (LOOM_REWRITE_MEM_GB): a runaway rewrite agent
    # fails its own run, not the station container with every job in it.
    MEM_ENV = {"LOOM_REWRITE_MEM_GB": "0.15", "LOOM_AGENT_MEM_POLL": "1"}

    def sibling_env(self):
        """Environment for a second wrapper run beside the first: its own fake
        CLI log, so the two runs do not share a prompt file."""
        other = Path(self._tmp.name) / "bin-sibling"
        other.mkdir(exist_ok=True)
        for name in ("aws", "sandbox-exec"):
            shutil.copy(self.bin / name, other / name)
        self.write_tool(other / "codex", FAKE_LANE.replace("@LANE_LOG@", str(other / "lane.log")))
        return {"PATH": f"{other}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
                "LANE_LOG": str(other / "lane.log")}

    def outside_process(self):
        """A process outside every run's tree holding more than the cap."""
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; held = b'x' * (300 * 1048576); time.sleep(120)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        return other

    def assert_stopped_by_the_cap(self, result, started):
        self.assertLess(time.time() - started, 75)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        last = result.stderr.strip().splitlines()[-1]
        self.assertRegex(last, r"^rewrite_agent: the rewrite agent's processes held \d+ MB, "
                               r"over the 153 MB cap \(LOOM_REWRITE_MEM_GB\)$")

    def test_an_agent_under_the_memory_cap_answers_as_before(self):
        result = self.run_wrapper("MODE=hog-small", args=("-", "codex/test-model"),
                                  env_overrides={**self.MEM_ENV, "LOOM_REWRITE_MEM_GB": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"action":"skip","reason":"fake"}\n')
        self.assertNotIn("cap", result.stderr)

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_an_agent_over_the_memory_cap_fails_with_the_reason_and_a_sibling_run_lives_on(self):
        other = self.outside_process()
        siblings = []
        sibling_env = {**self.sibling_env(), **self.MEM_ENV, "LOOM_REWRITE_MEM_GB": "1"}
        thread = threading.Thread(target=lambda: siblings.append(self.run_wrapper(
            "MODE=slow", args=("-", "codex/test-model"), env_overrides=sibling_env)))
        thread.start()
        started = time.time()
        result = self.run_wrapper("MODE=hog", args=("-", "codex/test-model"),
                                  env_overrides=self.MEM_ENV)
        thread.join()
        self.assert_stopped_by_the_cap(result, started)
        # No second model is tried after a runaway.
        self.assertEqual(len(self.lane_log.read_text().splitlines()), 1)
        self.assertIsNone(other.poll(), "a process outside the run was stopped")
        self.assertEqual(siblings[0].returncode, 0, siblings[0].stderr)
        self.assertEqual(siblings[0].stdout, '{"action":"skip","reason":"fake"}\n')
        # The run's scratch is gone as on any other failure.
        self.assertEqual(list((self.loom / "run").glob("rewrite.*")), [])

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE and sandbox_caps.LOCALHOST,
                         sandbox_caps.NO_PROCESS_TABLE)
    def test_the_cap_sees_the_agent_through_bwrap_too(self):
        # In a pod the agent runs under bwrap, in a PID namespace of its own;
        # the host's process table still shows it below the bwrap process.
        env = self.bwrap_env(**self.MEM_ENV)
        self.write_tool(self.bin / "bwrap", FAKE_BWRAP_TREE.replace("@BWRAP_LOG@", str(self.bwrap_log)))
        started = time.time()
        result = self.run_wrapper("MODE=hog", args=("-", "codex/test-model"), env_overrides=env)
        self.assert_stopped_by_the_cap(result, started)
        self.assertTrue(any("--unshare-pid" in line and "codex exec" in line
                            for line in self.bwrap_log.read_text().splitlines()))

    @unittest.skipUnless(sandbox_caps.PROCESS_TABLE, sandbox_caps.NO_PROCESS_TABLE)
    def test_a_zero_memory_cap_turns_it_off(self):
        result = self.run_wrapper("MODE=hog-small", args=("-", "codex/test-model"),
                                  env_overrides={**self.MEM_ENV, "LOOM_REWRITE_MEM_GB": "0"})
        self.assertEqual(result.returncode, 0, result.stderr)
        # The same hog the cap above stops, held for 3 seconds, is let be.
        self.lane_log.write_text("")
        result = self.run_wrapper("MODE=hog-small", args=("-", "codex/test-model"),
                                  env_overrides={**self.MEM_ENV, "LOOM_REWRITE_MEM_GB": "0.02"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("over the 20 MB cap (LOOM_REWRITE_MEM_GB)", result.stderr)

    def test_the_default_cap_leaves_the_station_its_room(self):
        limit = Path(self._tmp.name) / "memory.max"
        mem = LANES / "agent_mem.sh"

        def cap(**env):
            run = subprocess.run(["bash", "-c", '. "$1"; rewrite_mem_cap_kb', "_", str(mem)],
                                 capture_output=True, text=True, check=True,
                                 env={"PATH": "/usr/bin:/bin", "LOOM_CGROUP_MEMORY_MAX": str(limit), **env})
            return int(run.stdout.strip())

        gib = 1024 * 1024
        # 85 percent of the limit, less 2 GB for the station, shared by the
        # 5 jobs a pass may start (bus/station.REWRITE_PER_PASS).
        limit.write_text("%d\n" % (32 * 1024 ** 3))
        self.assertEqual(cap(), (32 * gib * 85 // 100 - 2 * gib) // 5)
        limit.write_text("%d\n" % (64 * 1024 ** 3))
        self.assertEqual(cap(LOOM_REWRITE_JOBS="2", LOOM_REWRITE_MEM_RESERVE_GB="4"),
                         (64 * gib * 85 // 100 - 4 * gib) // 2)
        # The station's own 8 GiB: the share is 983 MB, under the 1 GB floor.
        limit.write_text("%d\n" % (8 * 1024 ** 3))
        self.assertEqual(cap(), gib)
        self.assertLessEqual(5 * cap() + 2 * gib, 8 * gib)
        # A limit below the floor: 85 percent of it.
        limit.write_text("%d\n" % (1024 ** 3))
        self.assertEqual(cap(), gib * 85 // 100)
        # No limit (a Mac, "max", no file): 2 GB.
        limit.write_text("max\n")
        self.assertEqual(cap(), 2 * gib)
        limit.unlink()
        self.assertEqual(cap(), 2 * gib)
        # The setting wins; 0 turns the cap off; a word that is not a number is ignored.
        limit.write_text("%d\n" % (8 * 1024 ** 3))
        self.assertEqual(cap(LOOM_REWRITE_MEM_GB="2.5"), int(2.5 * gib))
        self.assertEqual(cap(LOOM_REWRITE_MEM_GB="0"), 0)
        self.assertEqual(cap(LOOM_REWRITE_MEM_GB="lots"), gib)

    def test_the_default_job_count_is_the_stations_jobs_a_pass(self):
        from bus import station
        default = re.search(r"LOOM_REWRITE_JOBS:-(\d+)", (LANES / "agent_mem.sh").read_text())
        self.assertEqual(int(default.group(1)), station.REWRITE_PER_PASS)

    def test_the_lanes_and_the_rewriter_share_one_watchdog(self):
        for name in ("agent_mem_watchdog", "agent_tree_rss_kb", "agent_groups"):
            defined = [p.name for p in sorted(LANES.rglob("*.sh"))
                       if re.search(r"^%s\(\) \{" % name, p.read_text(), re.M)]
            self.assertEqual(defined, ["agent_mem.sh"], name)
        sources = re.compile(r'^\. "\$LOOM_ROOT/lanes/agent_mem\.sh"$', re.M)
        for user in (LANES / "run_lane.sh", WRAPPER):
            self.assertRegex(user.read_text(), sources, user.name)


if __name__ == "__main__":
    unittest.main()
