"""Direct unit tests for bus/lane_decision.py scratch-file sanitization and CLI."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bus import lane_decision, text  # noqa: E402

WITHHELD_QUESTION = "What operator action is needed? The runner withheld the original question."
WAIVER_MARKER = "leak-guard-" + "allow"


def _write_json(path: Path, payload: object) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


class LineSanitizerTest(unittest.TestCase):
    def test_ordinary_plain_text_survives_unchanged(self):
        samples = (
            "Should the lane retry once or wait for the next station tick?",
            "Use `repo_of(url)` and return `None` when the host does not match.",
            "Keep **strict** mode in `bus/lane_decision.py` (see docs/LANES.md).",
            "Documentation address 192.0.2.1 on example.com and https://example.com/docs.",
            "Contact user@example.com or check 198.51.100.42 for the sample endpoint.",
            "a" * 31,  # Just under the 32-character unbroken token rule.
        )
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(lane_decision.line(sample, 200), sample)

    def test_strips_leading_and_trailing_spaces_only(self):
        self.assertEqual(lane_decision.line("  Keep default timeout.  ", 40),
                         "Keep default timeout.")

    def test_exact_limit_boundary_is_accepted(self):
        exact = "x" * 20
        self.assertEqual(lane_decision.line(exact, 20), exact)

    def test_rejects_non_string_empty_and_over_limit(self):
        for bad in (None, 42, ["a"], {"a": 1}, "", "   ", "a" * 21):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "missing or too long"):
                    lane_decision.line(bad, 20)

    def test_rejects_non_ascii_and_non_printable(self):
        for bad in ("caf\u00e9", "line1\nline2", "col1\tcol2", "cr\rhere", "null\x00byte", "\tpad"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "unsafe text"):
                    lane_decision.line(bad, 200)

    def test_rejects_synthetic_secret_shapes(self):
        synthetic_secrets = (
            "use " + "sk-" + "a" * 16 + " here",
            "token " + "ghp_" + "b" * 16,
            "key " + "AKIA" + "0" * 16,
            "auth " + "Bearer " + "syntheticToken99",
            "config " + "api_key=" + "synthetic_val",
            "config " + "my_token: " + "synthetic_val",
            "raw " + "a" * 32,
            "padded " + "A" * 32 + "==",
        )
        for sample in synthetic_secrets:
            with self.subTest(sample=sample):
                with self.assertRaisesRegex(ValueError, "unsafe text"):
                    lane_decision.line(sample, 200)

    def test_rejects_html_comments_and_waiver_markers(self):
        for bad in (
            "note <!-- hidden --> here",
            "skip with " + WAIVER_MARKER,
            "skip with " + WAIVER_MARKER.upper(),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "unsafe text"):
                    lane_decision.line(bad, 200)

    def test_rejects_bus_text_check_violations(self):
        bot_handle = "@" + text.REVIEW_BOT_SHORT_NAME
        cases = (
            ("check /etc/hosts first", "absolute path"),
            ("host service.internal failed", "private hostname"),
            ("ask " + bot_handle + " to recheck", "short name"),
            ("this change fixes #123", "closing keyword"),
            ("service down since 04:28Z", "last good observation"),
        )
        for sample, pattern in cases:
            with self.subTest(sample=sample):
                with self.assertRaisesRegex(ValueError, pattern):
                    lane_decision.line(sample, 200)

    def test_scrubs_mentions_even_when_allowlist_env_is_set(self):
        with mock.patch.dict(os.environ, {text.MENTION_ALLOW_ENV: "trusted"}):
            self.assertEqual(
                lane_decision.line("Ask @trusted and @other about ` @code ` and user@example.com", 200),
                "Ask `@trusted` and `@other` about ` @code ` and user@example.com",
            )


class RequestParserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_operator_kinds_preserve_plain_text_and_scrub_mentions(self):
        for kind in sorted(lane_decision.OPERATOR_KINDS):
            path = _write_json(self.root / f"{kind}.json", {
                "kind": kind,
                "question": "Approve sample config for 192.0.2.1 on example.com?",
            })
            with self.subTest(kind=kind):
                self.assertEqual(
                    lane_decision.request(path),
                    [kind, "Approve sample config for 192.0.2.1 on example.com?"],
                )

        mention_path = _write_json(self.root / "mention.json", {
            "kind": "policy",
            "question": "Should @owner approve the policy update?",
        })
        self.assertEqual(
            lane_decision.request(mention_path),
            ["policy", "Should `@owner` approve the policy update?"],
        )

    def test_operator_kind_withholds_unsafe_or_invalid_question(self):
        unsafe_questions = (
            "Rotate " + "sk-" + "a" * 16 + " now?",
            "Restart service.internal?",
            "Check <!-- note --> here?",
            "",
            "x" * 201,
            123,
        )
        for index, question in enumerate(unsafe_questions):
            path = _write_json(self.root / f"unsafe_{index}.json", {
                "kind": "credential",
                "question": question,
            })
            with self.subTest(question=question):
                self.assertEqual(lane_decision.request(path), ["credential", WITHHELD_QUESTION])

    def test_operator_kind_rejects_extra_or_missing_keys(self):
        extra = _write_json(self.root / "extra.json", {
            "kind": "host",
            "question": "Restart the runner?",
            "extra": True,
        })
        missing = _write_json(self.root / "missing.json", {"kind": "host"})
        for path in (extra, missing):
            with self.assertRaisesRegex(ValueError, "unknown request"):
                lane_decision.request(path)

    def test_valid_ambiguity_request_preserves_ordinary_text_and_scrubs_mentions(self):
        payload = {
            "kind": "ambiguity",
            "question": "How should the parser handle trailing slashes on example.com URLs?",
            "context": "Sample input `https://example.com/a/` and 192.0.2.1 with @reviewer.",
            "options": ["Strip one trailing slash", "Reject trailing slashes"],
            "answer": 1,
        }
        path = _write_json(self.root / "ambiguity.json", payload)
        self.assertEqual(lane_decision.request(path), [
            "ambiguity",
            "How should the parser handle trailing slashes on example.com URLs?",
            "Sample input `https://example.com/a/` and 192.0.2.1 with `@reviewer`.",
            "Strip one trailing slash",
            "Reject trailing slashes",
            "1",
        ])

    def test_ambiguity_rejects_bad_schema_options_answer_and_duplicates(self):
        base = {
            "kind": "ambiguity",
            "question": "Pick one option?",
            "context": "Both options are reversible.",
            "options": ["Option A", "Option B"],
            "answer": 2,
        }
        unknown_cases = (
            {**base, "kind": "other"},
            {**base, "extra": 1},
            {k: v for k, v in base.items() if k != "context"},
        )
        for index, payload in enumerate(unknown_cases):
            path = _write_json(self.root / f"unknown_{index}.json", payload)
            with self.assertRaisesRegex(ValueError, "unknown request"):
                lane_decision.request(path)

        choice_cases = (
            {**base, "options": ["Only one"]},
            {**base, "options": ["One", "Two", "Three"]},
            {**base, "options": "not-a-list"},
            {**base, "answer": True},
            {**base, "answer": "1"},
            {**base, "answer": 0},
            {**base, "answer": 3},
        )
        for index, payload in enumerate(choice_cases):
            path = _write_json(self.root / f"choices_{index}.json", payload)
            with self.assertRaisesRegex(ValueError, "expected two choices"):
                lane_decision.request(path)

        dup_path = _write_json(self.root / "dup.json", {
            **base,
            "options": ["Keep default", "keep default"],
        })
        with self.assertRaisesRegex(ValueError, "choices must be distinct"):
            lane_decision.request(dup_path)

    def test_ambiguity_rejects_unsafe_or_overlong_fields(self):
        base = {
            "kind": "ambiguity",
            "question": "Pick one option?",
            "context": "Both options are reversible.",
            "options": ["Option A", "Option B"],
            "answer": 1,
        }
        cases = (
            {**base, "question": "Leak " + "ghp_" + "c" * 16 + "?"},
            {**base, "context": "Talks to service.internal directly."},
            {**base, "options": ["x" * 141, "Option B"]},
            {**base, "question": "q" * 201},
            {**base, "context": "c" * 1201},
        )
        for index, payload in enumerate(cases):
            path = _write_json(self.root / f"bad_amb_{index}.json", payload)
            with self.assertRaises(ValueError):
                lane_decision.request(path)

    def test_file_and_json_safety_guards(self):
        with self.assertRaises(OSError):
            lane_decision.request(str(self.root / "missing.json"))

        target = Path(_write_json(self.root / "real.json", {
            "kind": "host",
            "question": "Restart runner?",
        }))
        link = self.root / "symlink.json"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            lane_decision.request(str(link))

        hardlink = self.root / "hardlink.json"
        os.link(target, hardlink)
        with self.assertRaisesRegex(ValueError, "not a regular scratch file"):
            lane_decision.request(str(target))
        hardlink.unlink()

        fifo = self.root / "fifo.json"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "not a regular scratch file"):
            lane_decision.request(str(fifo))

        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (lane_decision.MAX_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "too large"):
            lane_decision.request(str(oversized))

        exact = self.root / "exact.json"
        raw = json.dumps({"kind": "host", "question": "Restart runner?"}).encode("utf-8")
        exact.write_bytes(raw + b" " * (lane_decision.MAX_BYTES - len(raw)))
        self.assertEqual(lane_decision.request(str(exact)), ["host", "Restart runner?"])

        bad_json = self.root / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            lane_decision.request(str(bad_json))

        non_obj = _write_json(self.root / "list.json", ["not", "an", "object"])
        with self.assertRaisesRegex(ValueError, "expected an object"):
            lane_decision.request(non_obj)


class LaneDecisionCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cli(self, path: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-EsB", "-m", "bus.lane_decision", path],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    def test_cli_outputs_six_lines_for_valid_ambiguity_file(self):
        path = _write_json(self.root / "amb.json", {
            "kind": "ambiguity",
            "question": "Keep existing flag name?",
            "context": "Used in docs for example.com and 192.0.2.1.",
            "options": ["Keep --strict", "Rename to --check"],
            "answer": 1,
        })
        run = self._run_cli(path)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [
            "ambiguity",
            "Keep existing flag name?",
            "Used in docs for example.com and 192.0.2.1.",
            "Keep --strict",
            "Rename to --check",
            "1",
        ])

    def test_cli_outputs_two_lines_for_operator_file_and_withholds_secret(self):
        path = _write_json(self.root / "op.json", {
            "kind": "credential",
            "question": "Replace " + "sk-" + "z" * 16 + " in staging?",
        })
        run = self._run_cli(path)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["credential", WITHHELD_QUESTION])

    def test_cli_exits_nonzero_with_generic_error_on_invalid_file(self):
        bad_secret = _write_json(self.root / "secret.json", {
            "kind": "ambiguity",
            "question": "Use " + "Bearer " + "syntheticToken88" + "?",
            "context": "Safe context.",
            "options": ["Option A", "Option B"],
            "answer": 1,
        })
        for path in (bad_secret, str(self.root / "nonexistent.json")):
            with self.subTest(path=path):
                run = self._run_cli(path)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "")
                self.assertIn("invalid lane decision request", run.stderr)


if __name__ == "__main__":
    unittest.main()
