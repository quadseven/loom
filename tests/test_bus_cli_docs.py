"""Keep bus and bus.brain CLI documentation and the Labels table in sync."""
from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path
from typing import Dict, Iterable, List, Set

from bus import __main__ as bus_main
from bus import brain as bus_brain

ROOT = Path(__file__).resolve().parent.parent
LANES_DOC = ROOT / "docs" / "LANES.md"
BRAIN_DOC = ROOT / "docs" / "BRAIN.md"
MUSE_DOC = ROOT / "docs" / "MUSE.md"


def _suppressed_choices(action: argparse._SubParsersAction) -> Set[str]:
    """Return subcommand names whose parser help is argparse.SUPPRESS."""
    return {
        choice.dest
        for choice in action._choices_actions
        if choice.help is argparse.SUPPRESS
    }


def _parser_subcommands(parser: argparse.ArgumentParser) -> List[str]:
    """Return active CLI subcommand paths, skipping argparse.SUPPRESS entries."""
    commands: List[str] = []
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        suppressed = _suppressed_choices(action)
        for name, subparser in action.choices.items():
            if name in suppressed:
                continue
            nested = _parser_subcommands(subparser)
            if nested:
                commands.extend(f"{name} {child}" for child in nested)
            else:
                commands.append(name)
    return commands


def _subparser_for(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
    """Return the subparser registered under `name`."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and name in action.choices:
            return action.choices[name]
    raise KeyError(f"subcommand not found: {name}")


def _active_option_strings(parser: argparse.ArgumentParser) -> Set[str]:
    """Return option strings on `parser` whose help is not argparse.SUPPRESS."""
    options: Set[str] = set()
    for action in parser._actions:
        if action.help is argparse.SUPPRESS:
            continue
        options.update(action.option_strings)
    return options


def _normalize_whitespace(text: str) -> str:
    """Collapse runs of whitespace so wrapped CLI invocations match cleanly."""
    return re.sub(r"\s+", " ", text)


def _missing_subcommands(commands: Iterable[str], prefix: str, doc_text: str) -> List[str]:
    """Return subcommands from `commands` absent from `doc_text` under `prefix`."""
    normalized = _normalize_whitespace(doc_text)
    missing: List[str] = []
    for cmd in commands:
        pattern = rf"\b{re.escape(prefix)} {re.escape(cmd)}\b"
        if not re.search(pattern, normalized):
            missing.append(cmd)
    return missing


def _duplicate_label_keys(doc_text: str) -> List[str]:
    """Return duplicate backticked label keys in the `## Labels` table."""
    in_labels = False
    counts: Dict[str, int] = {}
    for line in doc_text.splitlines():
        if line.startswith("## Labels"):
            in_labels = True
            continue
        if in_labels and line.startswith("#"):
            break
        if in_labels and line.startswith("| `"):
            first_cell = line.split("|", 2)[1]
            for key in re.findall(r"`([^`]+)`", first_cell):
                counts[key] = counts.get(key, 0) + 1
    return sorted(key for key, count in counts.items() if count > 1)


class BusCliDocsTest(unittest.TestCase):
    """Verify CLI subcommands, flags, and Labels table stay in sync with docs."""

    def test_bus_main_subcommands_are_documented(self) -> None:
        """Every active `bus` subcommand appears in docs/LANES.md or docs/BRAIN.md."""
        docs = LANES_DOC.read_text(encoding="utf-8") + "\n" + BRAIN_DOC.read_text(encoding="utf-8")
        commands = _parser_subcommands(bus_main._parser())
        self.assertIn("remote-check", commands)
        self.assertIn("app login", commands)
        missing = _missing_subcommands(commands, "bus", docs)
        self.assertEqual(missing, [], f"undocumented bus subcommands: {', '.join(missing)}")

    def test_bus_brain_subcommands_are_documented(self) -> None:
        """Every active `bus.brain` subcommand is documented in brain/lane docs."""
        brain_text = BRAIN_DOC.read_text(encoding="utf-8")
        docs = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (BRAIN_DOC, LANES_DOC, MUSE_DOC)
        )
        commands = _parser_subcommands(bus_brain.parser())
        self.assertIn("live", commands)
        missing = _missing_subcommands(commands, "bus.brain", docs)
        self.assertEqual(missing, [], f"undocumented bus.brain subcommands: {', '.join(missing)}")
        self.assertEqual(_missing_subcommands(["live"], "bus.brain", brain_text), [])

    def test_prioritize_difficulty_flag_is_documented(self) -> None:
        """`bus.brain prioritize --difficulty` and its choices appear in docs/BRAIN.md."""
        prioritize_parser = _subparser_for(bus_brain.parser(), "prioritize")
        options = _active_option_strings(prioritize_parser)
        self.assertIn("--difficulty", options)
        brain_norm = _normalize_whitespace(BRAIN_DOC.read_text(encoding="utf-8"))
        choices = "|".join(bus_brain.DIFFICULTIES)
        expected = f"--difficulty {choices}"
        match = re.search(r"python3 -m bus\.brain prioritize [^`]+", brain_norm)
        if match is None:
            self.fail("prioritize synopsis missing from docs/BRAIN.md")
        self.assertIn(expected, match.group(0))

    def test_suppressed_subcommands_and_options_are_ignored(self) -> None:
        """Parser helpers skip entries marked with argparse.SUPPRESS."""
        brief_parser = _subparser_for(bus_brain.parser(), "brief")
        self.assertNotIn("--goal", _active_option_strings(brief_parser))
        synthetic = argparse.ArgumentParser(prog="python3 -m demo")
        sub = synthetic.add_subparsers(dest="cmd", required=True)
        sub.add_parser("visible", help="shown")
        sub.add_parser("hidden", help=argparse.SUPPRESS)
        self.assertEqual(_parser_subcommands(synthetic), ["visible"])

    def test_brain_labels_table_has_no_duplicate_keys(self) -> None:
        """The `## Labels` table in docs/BRAIN.md has unique label keys."""
        dupes = _duplicate_label_keys(BRAIN_DOC.read_text(encoding="utf-8"))
        self.assertEqual(dupes, [], f"duplicate labels in docs/BRAIN.md: {', '.join(dupes)}")

    def test_negative_missing_subcommand_is_caught(self) -> None:
        """A doc missing an active subcommand fails the doc-sync helper."""
        sample_doc = "Run `python3 -m bus app token` to mint a token."
        missing = _missing_subcommands(["app token", "app login"], "bus", sample_doc)
        self.assertEqual(missing, ["app login"])

    def test_negative_duplicate_label_row_is_caught(self) -> None:
        """A Labels table with a repeated label key is flagged as a duplicate."""
        sample_doc = (
            "## Labels\n\n"
            "| Label | Meaning |\n"
            "|---|---|\n"
            "| `needs:human` | First row. |\n"
            "| `loom:ticket` | Ticket label. |\n"
            "| `needs:human` | Duplicate row. |\n"
            "\n## Ticket issues\n"
        )
        self.assertEqual(_duplicate_label_keys(sample_doc), ["needs:human"])


if __name__ == "__main__":
    unittest.main()
