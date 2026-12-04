"""Check a title, body or comment before a gh-path lane writes it (loom#3845).

The bus write guard (loom#3843) refuses a public write whose text breaks a
rule, but a lane that posts with the gh CLI never passes through it. This is
the same check as a small command a shell writer runs before each API call:

    python3 -m bus.check_text [--title-file F] [--body-file F] [--comment-file F]

Exit 0: every given text is clean. Exit 1: a text breaks a rule, and stderr
names the rule and the field, never the matched text. Exit 2: nothing could
be checked (a file that cannot be read, or a deny-list that cannot be read),
which a caller treats as a refusal too.

The rules are bus/text.py public_write_rule and the deny-list is
bus/github.py public_deny_terms, the same list the bus guard reads, so the
two checks cannot drift. LOOM_LEAK_DENY_SSM names the parameter, read with
the AWS CLI on PATH; a lane pod puts the LOOM_SSM_DIR stand-in first
(lanes/public_text.sh).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import text
from .github import GitHubError, public_deny_terms

FIELDS = (("title", "--title-file"), ("body", "--body-file"), ("comment", "--comment-file"))


def _texts(args: argparse.Namespace) -> List[Tuple[str, str]]:
    found = []
    for field, _ in FIELDS:
        for path in getattr(args, field) or []:
            found.append((field, Path(path).read_text(encoding="utf-8", errors="replace")))
    return found


def first_hit(texts: Sequence[Tuple[str, str]], deny_terms: Sequence[str]) -> Optional[Tuple[str, str]]:
    """The (field, rule) of the first text that breaks a rule, or None."""
    for field, value in texts:
        rule = text.public_write_rule(value, deny_terms)
        if rule:
            return field, rule
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bus.check_text", description=__doc__.splitlines()[0])
    for field, flag in FIELDS:
        parser.add_argument(flag, dest=field, action="append", metavar="FILE",
                            help="a file holding the %s text (repeatable)" % field)
    args = parser.parse_args(argv)
    try:
        texts = _texts(args)
    except OSError as err:
        print("could not check the text: %s" % err.strerror, file=sys.stderr)
        return 2
    if not texts:
        print("could not check the text: no --title-file, --body-file or --comment-file", file=sys.stderr)
        return 2
    try:
        terms = public_deny_terms()
    except GitHubError as err:
        print("could not check the text: %s" % err, file=sys.stderr)
        return 2
    hit = first_hit(texts, terms)
    if hit:
        print("refused: the %s holds a %s; nothing was posted" % hit, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
