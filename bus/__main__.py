"""python3 -m bus <command>"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from typing import Callable, List, Optional

from . import app, brain, decision_claim, journal, labels, lock, naming, station, tick_clock
from .github import GitHub, GitHubError, Transport, auth_from_env, openssl_sign

REPO_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")


def _repo(value: str) -> str:
    if not REPO_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected OWNER/NAME, got %r" % value)
    return value


LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


def _login(value: str) -> str:
    if not LOGIN_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a GitHub login, got %r" % value)
    return value


def _number(value: str) -> str:
    if not value.isdigit():
        raise argparse.ArgumentTypeError("expected a number, got %r" % value)
    return value


def _issue(value: str) -> str:
    repo, _, num = value.partition("#")
    if not REPO_RE.fullmatch(repo) or not num.isdigit():
        raise argparse.ArgumentTypeError("expected OWNER/NAME#N, got %r" % value)
    return value


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m bus")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("labels", help="create the loom labels on repos")
    s.add_argument("repos", nargs="+", type=_repo, metavar="OWNER/NAME")
    s = sub.add_parser("lock", help="take the brain tick lock")
    s.add_argument("repo", type=_repo, metavar="OWNER/NAME")
    s.add_argument("--holder", required=True)
    s.add_argument("--minutes", type=int, default=15)
    s.add_argument("--run", default="",
                   help="this tick's run id; with it, a lock under the same holder "
                   "from another run is not yours")
    s.add_argument("--wait", type=int, default=0, metavar="MINUTES",
                   help="try again each minute for up to this long while a peer holds the lock")
    s = sub.add_parser("yielded", help="record on the brain lock that this brain stood "
                       "down for the peer holding it")
    s.add_argument("repo", type=_repo, metavar="OWNER/NAME")
    s.add_argument("--holder", required=True)
    s = sub.add_parser("unlock", help="release the brain tick lock")
    s.add_argument("repo", type=_repo, metavar="OWNER/NAME")
    s.add_argument("--holder", required=True)
    s = sub.add_parser("journal", help="post a journal, report or reply comment; a file with no marker is a journal tick")
    s.add_argument("target", type=_issue, metavar="OWNER/NAME#N")
    s.add_argument("--file", required=True)
    s.add_argument("--holder", help="the brain posting a journal; adds its Tick line when missing")
    s.add_argument("--lock-repo", type=_repo,
                   default=brain.lock_repo_default() or None,
                   metavar="OWNER/NAME",
                   help="where the tick record lives (default LOOM_STATUS_REPO, else "
                   "LOOM_SELF_REPO, else this checkout's origin); "
                   "the holder's step times go in the journal")
    sub.add_parser("station", help="one station pass: claim briefed tickets, report outcomes")
    sub.add_parser("station-wait", help="wait for the next station pass: LOOM_STATION_INTERVAL "
                   "seconds, or less when LOOM_INBOX=1 and an inbox event arrives")
    s = sub.add_parser("remote-check", help="a lane's request for a check on GitHub's runners "
                       "(bus/remote_checks.py): wait REPO SHA SPEC_FILE START WAIT POLL")
    s.add_argument("rest", nargs=argparse.REMAINDER)
    s = sub.add_parser("state-import", help="copy the file ledgers into the shared state backend, once")
    s.add_argument("--dry-run", action="store_true", help="print counts per ledger, write nothing")
    s.add_argument("--overwrite", action="store_true",
                   help="replace ledgers the shared store already holds (default: keep them)")
    s.add_argument("--skip", action="append", default=[], metavar="LEDGER",
                   help="a ledger key (path below state/) to leave out; repeatable")
    s = sub.add_parser("app", help="set up the Loom's own GitHub App")
    app_sub = s.add_subparsers(dest="app_command", required=True)
    a = app_sub.add_parser("manifest", help="print the App manifest and the page that creates it")
    a.add_argument("--owner", required=True, type=_login, help="the user or organisation login")
    a.add_argument("--org", action="store_true", help="the owner is an organisation")
    a.add_argument("--name", help="the App's name (default loom-OWNER)")
    a.add_argument("--form", action="store_true",
                   help="print an HTML page whose one button creates the App")
    a.add_argument("--role", choices=app.ROLES, default="station",
                   help="which writer's App: only the station's may dispatch workflow runs")
    a = app_sub.add_parser("token", help="print the installation token of the App the "
                           "LOOM_GITHUB_APP_* settings name, for gh and git (loom#1142)")
    a.add_argument("--cache-file", help="the private file the token is kept in between "
                   "processes; the station's own cache (loom#3083)")
    a = app_sub.add_parser("lane-identity", help="print the App identity LOOM_LANE_APPS gives a lane "
                           "(five lines), nothing for an unmapped lane")
    a.add_argument("slot")
    app_sub.add_parser("login", help="print the \"<slug>[bot]\" login of the App the "
                       "LOOM_GITHUB_APP_* settings name, for the brain's journal")
    app_sub.add_parser("git-identity", help="print the git author name and email of the App "
                       "the LOOM_GITHUB_APP_* settings name, for lane commits (loom#3616)")
    a = app_sub.add_parser("ids", help="list the App's installations and print its id settings")
    a.add_argument("--app-id", required=True, type=_number)
    a.add_argument("--role", choices=app.ROLES, default="station",
                   help="which writer's App the permissions are checked for")
    return p


def _backlog_home(gh: GitHub, repo: str, number: int) -> bool:
    """Whether issue `number` is a per-repo backlog goal home, which posts no
    report (its status is one line in the station's digest)."""
    issue = gh.rest("GET", "/repos/%s/issues/%d" % (repo, number)).data
    return isinstance(issue, dict) and naming.is_backlog_home(issue)


def _journal_steps(gh: GitHub, args: argparse.Namespace, repo: str,
                   text: str) -> Optional[str]:
    """The journal's steps footer: the tick record lives in the lock repo
    when one is configured, else in the journal's own repo."""
    return _steps_footer(gh, args.lock_repo or repo, args.holder, text)


def _steps_footer(gh: GitHub, lock_repo: str, holder: Optional[str],
                  text: str = "") -> Optional[str]:
    """The holder's tick step durations for its journal (loom#2104), or None
    outside that holder's tick. A failed read is said on stderr and the
    journal goes out without them."""
    if not holder or not lock_repo or text.startswith(journal.REPORT_MARKER) or journal.REPLY_RE.match(text):
        # A report or reply carries no Steps line, so nothing is read for it.
        return None
    try:
        record = brain.tick_step(gh, lock_repo)
    except (GitHubError, KeyError, TypeError, ValueError) as exc:
        print("tick record unread, journal posted without step times: %r" % exc,
              file=sys.stderr)
        return None
    if record.get("holder") != holder:
        return None
    return tick_clock.footer(record, datetime.now(timezone.utc))


def _run(args: argparse.Namespace, gh: GitHub) -> int:
    if args.command == "labels":
        for repo in args.repos:
            changed = labels.ensure_labels(gh, repo)
            print("%s: %s" % (repo, ", ".join(changed) if changed else "no changes"))
        return 0
    if args.command == "lock":
        # The line names the holder, says whether the lock is the caller's
        # own and how long it has been held (loom#2275); exit 0 whenever the
        # caller holds the lock, its own earlier lock included.
        # The lock names the login the caller writes as, so a fleet brain
        # (LOOM_TRUSTED_BRIEFERS) may act as the brain while it holds it
        # (docs/BRAIN.md, Shared brain duty).
        result = lock.attempt_waiting(gh, args.repo, args.holder, args.minutes,
                                      wait=args.wait, run=args.run,
                                      login=brain.writer_login(gh))
        print(result.line())
        return 0 if result.acquired else 1
    if args.command == "yielded":
        # A stand-down leaves this on the lock, not a comment (loom#2606):
        # the station counts a recent yield as a backup brain alive.
        entry = lock.record_yield(gh, args.repo, args.holder)
        if entry is None:
            print("no yield recorded: no other brain's lock to yield to")
            return 1
        print("yield recorded: %s stood down for %s at %s" % (args.holder, entry["to"], entry["at"]))
        return 0
    if args.command == "unlock":
        ok = lock.release(gh, args.repo, args.holder)
        print("lock released" if ok else "lock not released")
        return 0 if ok else 1
    repo, _, num = args.target.partition("#")
    with open(args.file, encoding="utf-8") as fh:
        text = fh.read()
    authors = brain.trusted_authors()
    try:
        journal.post(gh, repo, int(num), text, args.holder, authors,
                     quiet=lambda: brain.goal_quiet(gh, repo, int(num), authors),
                     backlog=lambda: _backlog_home(gh, repo, int(num)),
                     steps=_journal_steps(gh, args, repo, text))
    except (journal.ReportTooSoon, journal.ReportQuiet, journal.ReportBacklog) as held:
        # The goal is already reported, or quiet since its last report
        # (loom#1534): not a failed step, so exit 0.
        print("not posted: %s" % held)
        return 0
    except decision_claim.DecisionNotRecorded as bad:
        # A journal citing a decision no person recorded (loom#2089) is the
        # brain's to rewrite: nothing is posted and the exit is non-zero.
        print("not posted: %s" % bad)
        return 2
    except journal.ReportInvalid as bad:
        # A report that contradicts itself is the brain's to rewrite, so this
        # is a failed step: nothing is posted and the exit is non-zero.
        print("not posted: %s" % bad)
        return 2
    print("posted to %s" % args.target)
    return 0


def _app(args: argparse.Namespace, transport: Optional[Transport],
         sign: Optional[Callable[[bytes, str], bytes]]) -> int:
    if args.app_command == "manifest":
        return app.print_manifest(args.owner, args.org, args.name, args.form, sys.stdout,
                                  args.role)
    try:
        if args.app_command == "token":
            return app.print_token(sys.stdout, transport=transport, sign=sign or openssl_sign,
                                   cache_file=args.cache_file)
        if args.app_command == "lane-identity":
            return app.print_lane_identity(args.slot, sys.stdout, sys.stderr)
        if args.app_command == "login":
            return app.print_login(sys.stdout, transport=transport, sign=sign or openssl_sign)
        if args.app_command == "git-identity":
            return app.print_git_identity(sys.stdout, transport=transport,
                                          sign=sign or openssl_sign)
        return app.ids(args.app_id, transport=transport, sign=sign or openssl_sign, role=args.role)
    except GitHubError as err:
        print("error: %s" % err, file=sys.stderr)
        return 2


def main(argv: Optional[List[str]] = None, gh: Optional[GitHub] = None,
         app_transport: Optional[Transport] = None,
         app_sign: Optional[Callable[[bytes, str], bytes]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "app":
        # No personal token: the manifest needs none, and ids signs as the App.
        return _app(args, app_transport, app_sign)
    if args.command == "remote-check":
        from . import remote_checks
        home = os.environ.get("LOOM_HOME") or os.path.join(os.path.expanduser("~"), "loom")
        return remote_checks.main(args.rest, home)
    if args.command == "state-import":
        from . import state_import
        return state_import.main(os.environ, args.dry_run, args.overwrite, tuple(args.skip))
    if args.command == "station-wait":
        from . import event_inbox
        print("station-wait: %s" % event_inbox.wait(os.environ, station._say))
        return 0
    if args.command == "station":
        try:
            return station.run(station.Settings.from_env(), gh)
        except GitHubError as err:
            print("error: %s (status %s)" % (err, err.status), file=sys.stderr)
            return 2
        except (ValueError, OSError) as err:
            print("error: %s" % err, file=sys.stderr)
            return 2
    try:
        if gh is None:
            gh = GitHub(auth_from_env(), unsubscribe=True)
        try:
            return _run(args, gh)
        finally:
            print("requests: %d" % gh.requests, file=sys.stderr)
    except GitHubError as err:
        print("error: %s (status %s)" % (err, err.status), file=sys.stderr)
        return 2
    except (ValueError, OSError) as err:
        print("error: %s" % err, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
