"""Fail-closed lane allowlist for confidential repositories (#3063).

A confidential repo (listed in ``LOOM_CONFIDENTIAL_REPOS``) dispatches only to
lanes named in its ``LOOM_CONFIDENTIAL_LANES`` entry (``OWNER/REPO=lane,lane``).
A confidential repo with no allowlist entry gets no lane at all. Cluster runner
slots, free slots, public-only slots, remote lanes and providers that may train
on or retain prompts are always refused for a confidential repo even if an
allowlist names them.

Non-confidential repos keep the existing public/private rules unchanged.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import re
import sys
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import runners
from .labels import REMOTE_LANES, base_lane

CONFIDENTIAL_REFUSAL_PREFIX = "Confidential repo refusal:"

# Providers always refused for a confidential repo, even if named in
# LOOM_CONFIDENTIAL_LANES (second lock, docs/BUSINESS-MODE.md section 12).
ALWAYS_REFUSED_PROVIDERS: FrozenSet[str] = frozenset((
    "zen", "zai", "copilot", "agy", "muse",
    "openrouter", "workersai", "tinker", "opencode-go", "free",
))

# Free lanes and public-only slots mirrored from station/factory for
# non-confidential private-repo fallback without circular imports.
_NON_CONF_PUBLIC_ONLY_SLOTS: FrozenSet[str] = frozenset((
    "zen", "zai", "agy", "copilot", "opencode-go-4", "muse",
    "free-nvidia", "free-kilo", "free-groq", "free-openrouter",
))
_NON_CONF_FREE_LANES: FrozenSet[str] = frozenset((
    "openrouter", "tinker", "zen", "zai", "workersai",
))


def _env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if env is None else env


def confidential_repos(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """Lowercased ``owner/repo`` set from ``LOOM_CONFIDENTIAL_REPOS``."""
    raw = str(_env(env).get("LOOM_CONFIDENTIAL_REPOS") or "").strip()
    if not raw:
        return frozenset()
    return frozenset(tok.lower() for tok in re.split(r"[\s,]+", raw) if tok)


def is_confidential(repo: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether ``repo`` is listed in ``LOOM_CONFIDENTIAL_REPOS``."""
    norm = str(repo or "").strip().lower()
    return bool(norm) and norm in confidential_repos(env)


def confidential_lanes(env: Optional[Mapping[str, str]] = None) -> Dict[str, Tuple[str, ...]]:
    """Map lowercased ``owner/repo`` to its configured allowlist lanes from
    ``LOOM_CONFIDENTIAL_LANES`` (space-separated ``OWNER/REPO=lane,lane``)."""
    raw = str(_env(env).get("LOOM_CONFIDENTIAL_LANES") or "").strip()
    out: Dict[str, Tuple[str, ...]] = {}
    if not raw:
        return out
    for token in raw.split():
        repo_part, sep, lanes_part = token.partition("=")
        repo_key = repo_part.strip().lower()
        if not sep or not repo_key:
            continue
        lanes = tuple(x.strip() for x in lanes_part.split(",") if x.strip())
        out[repo_key] = lanes
    return out


def public_only_slots(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """Slots listed in ``LOOM_PUBLIC_ONLY_SLOTS``."""
    raw = str(_env(env).get("LOOM_PUBLIC_ONLY_SLOTS") or "").strip()
    if not raw:
        return frozenset()
    return frozenset(tok for tok in re.split(r"[\s,]+", raw) if tok)


def _runner_slots_set(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    mapping = dict(_env(env)) if env is not None else None
    return frozenset(runners.runner_slots(mapping))


def always_refused_for_confidential(lane: str, model: str = "",
                                    env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether ``lane`` is unconditionally refused for any confidential repo."""
    if not lane:
        return True
    if lane in _runner_slots_set(env) or lane in public_only_slots(env):
        return True
    if lane in REMOTE_LANES or lane.startswith("free-"):
        return True
    base = base_lane(lane)
    return (base in ALWAYS_REFUSED_PROVIDERS
            or base in REMOTE_LANES
            or base.startswith("free-"))


def _needs_public_repo_env(lane: str, model: str, env: Optional[Mapping[str, str]]) -> bool:
    """Existing public-only predicate for non-confidential private repos."""
    if lane in _NON_CONF_PUBLIC_ONLY_SLOTS or lane in public_only_slots(env):
        return True
    if lane in _runner_slots_set(env):
        return True
    base = base_lane(lane)
    return (base in _NON_CONF_FREE_LANES
            or base in REMOTE_LANES
            or base == "agy"
            or (base == "opencode-go" and fnmatch.fnmatchcase(model, "*muse-spark*contributor*")))


def lane_may_read(lane: str, repo: str, private: Optional[bool] = None,
                  model: str = "", env: Optional[Mapping[str, str]] = None) -> bool:
    """Single decision function answering whether ``lane`` may read ``repo``.

    For a confidential repo, fails closed: requires a matching entry in
    ``LOOM_CONFIDENTIAL_LANES`` and rejects every lane in the unconditional
    deny set. For a non-confidential repo, preserves the existing public/private
    dispatch rules.
    """
    if not lane:
        return False
    if is_confidential(repo, env=env):
        if always_refused_for_confidential(lane, model, env=env):
            return False
        allowed = confidential_lanes(env).get(repo.strip().lower(), ())
        if not allowed:
            return False
        return lane in allowed or base_lane(lane) in allowed
    if private is False:
        return True
    return not _needs_public_repo_env(lane, model, env=env)


def allowed_lanes_for_repo(repo: str, candidates: Sequence[str],
                           env: Optional[Mapping[str, str]] = None) -> Tuple[str, ...]:
    """Subset of ``candidates`` allowed to read ``repo``."""
    return tuple(lane for lane in candidates if lane_may_read(lane, repo, private=True, env=env))


def filter_brain_lanes(ladder: Sequence[str], repos: Sequence[str],
                       env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Lanes in ``ladder`` allowed to run brain steps (briefing, triage, digest)
    across ``repos``. Every confidential repo in ``repos`` must allow the lane."""
    conf = [r for r in repos if is_confidential(r, env=env)]
    if not conf:
        return list(ladder)
    return [lane for lane in ladder
            if all(lane_may_read(lane, r, private=True, env=env) for r in conf)]


def refusal_recorded(issue: Mapping[str, Any],
                     comments: Sequence[Mapping[str, Any]] = ()) -> bool:
    """Whether a confidential refusal status line is already recorded on ``issue``."""
    if CONFIDENTIAL_REFUSAL_PREFIX in str(issue.get("body") or ""):
        return True
    return any(CONFIDENTIAL_REFUSAL_PREFIX in str(c.get("body") or "")
               for c in comments if isinstance(c, dict))


def refusal_line(lane: str = "") -> str:
    """Status line recorded once per ticket when confidential routing refuses it."""
    if lane:
        return ("%s lane %s is not on the allowlist for this confidential repo; "
                "dispatch refused." % (CONFIDENTIAL_REFUSAL_PREFIX, lane))
    return ("%s no eligible lane is on the allowlist for this confidential repo; "
            "zero dispatches." % CONFIDENTIAL_REFUSAL_PREFIX)


def repo_alias_fallback(repo: str) -> str:
    """Deterministic 8-hex fallback alias when a repo's GitHub id is unavailable."""
    return hashlib.sha256(("loom-repo-alias:" + repo.strip().lower()).encode()).hexdigest()[:8]


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bus.confidential")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_brain = sub.add_parser("brain-lanes")
    p_brain.add_argument("--repos", default="")
    p_brain.add_argument("--ladder", default="")

    p_allow = sub.add_parser("allowed")
    p_allow.add_argument("--repo", required=True)
    p_allow.add_argument("--lane", required=True)
    p_allow.add_argument("--model", default="")

    args = parser.parse_args(argv)
    if args.cmd == "brain-lanes":
        repos = [r for r in re.split(r"[\s,]+", args.repos.strip()) if r]
        ladder = [x for x in args.ladder.split() if x]
        print(" ".join(filter_brain_lanes(ladder, repos)))
        return 0
    if args.cmd == "allowed":
        ok = lane_may_read(args.lane, args.repo, private=True, model=args.model)
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
