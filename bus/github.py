"""A small GitHub REST and GraphQL client: standard library only.

It counts every request (304s included) by endpoint kind, supports ETags,
remembers the rate limit headers of the last response, and takes an
injectable transport so tests never touch the network. With a cache folder
set, every GET sends the ETag of the last answer to the same URL and a 304
returns that answer: GitHub does not count a 304 against the hourly budget.

With the GitHub App settings present (auth_from_env), requests carry an App
installation token instead of a personal token, so they spend the
installation's own hourly budget. The token is minted at run time from the
App's private key, read from SSM, and refreshed before it expires. The key
and the token are held in memory; a caller that runs one pass per process (the
station) may also name a state file (AppToken.state_file, mode 0600) that keeps
the token across passes, so the ETags cached on the last pass still match
(GitHub's ETags differ per token; loom#1306). Nothing else is written to disk.
"""
from __future__ import annotations

import base64
import calendar
import copy
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import unquote, urlsplit
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from . import fixrounds, notify, proof, provenance, shadow, status, text
from .github_lite import GitHubError, rest_login  # noqa: F401 - re-exported: callers import them from here

DEFAULT_API = "https://api.github.com"
TIMEOUT = 30
# A read that failed on the wire is tried again after these pauses (seconds).
RETRY_DELAYS = (2.0, 6.0)
RETRY_STATUSES = (502, 503, 504)
# An installation token is minted again this many seconds before it expires.
APP_TOKEN_MARGIN = 300
# The App's JWT: issued a minute in the past (clock drift), valid 9 minutes.
APP_JWT_BACKDATE = 60
APP_JWT_LIFETIME = 540
APP_SETTINGS = ("LOOM_GITHUB_APP_ID", "LOOM_GITHUB_APP_INSTALLATION_ID",
                "LOOM_GITHUB_APP_KEY_SSM")
# The App's private key as a mounted file (a Kubernetes secret), in place of
# the parameter-store setting; it wins when both are set.
APP_KEY_FILE = "LOOM_GITHUB_APP_KEY_FILE"

Transport = Callable[[str, str, Dict[str, str], Optional[bytes]],
                     Tuple[int, Dict[str, str], bytes]]

# Valid owner or repository name segment in a GitHub API path (no slashes,
# whitespace, percent-escapes, or dot traversal).
_REPO_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_repo(repo: str) -> str:
    """Validate a GitHub 'owner/name' repository identifier, rejecting dot
    segments, path traversal, extra slashes, or disallowed characters."""
    if not isinstance(repo, str):
        raise ValueError("invalid repo: %r" % (repo,))
    parts = repo.split("/")
    if len(parts) != 2:
        raise ValueError("invalid repo (expected owner/name): %r" % (repo,))
    for seg in parts:
        if not _REPO_SEGMENT.fullmatch(seg) or seg in (".", "..") or ".." in seg:
            raise ValueError("invalid repo: %r" % (repo,))
    return repo


# A PATCH to one of these that sets state=closed is an issue close; every
# programmatic close in the factory funnels through GitHub.rest, so this is
# the choke point the close-completeness gate watches.
_ISSUE_PATH = re.compile(r"^/repos/([^/]+/[^/]+)/issues/([0-9]+)$")
# The repo and issue number of an issue-comment list path.
_COMMENTS_OF = re.compile(r"/repos/([^/]+/[^/]+)/issues/([0-9]+)/comments(?:\?|$)")
# A POST that makes a new comment, which GitHub emails: on an issue or pull
# request, a review thread, or a reply to one.
_NEW_COMMENT = re.compile(r"^/repos/[^/]+/[^/]+/(?:issues|pulls)/[0-9]+/comments"
                          r"(?:/[0-9]+/replies)?$")

# A POST that makes a new issue, pull request, comment, review or reply: the
# posts that carry the provenance block (bus/provenance.py).
_NEW_POST = re.compile(r"^/repos/[^/]+/[^/]+/(?:issues|pulls"
                       r"|(?:issues|pulls)/[0-9]+/comments(?:/[0-9]+/replies)?"
                       r"|pulls/[0-9]+/reviews)$")

# A PATCH that rewrites a comment keeps the block too, so an edited post still
# names who wrote it. An issue or pull request body is left as the caller wrote
# it: its lines (Model:, Priority:, the status section) are read back by field.
_EDIT_POST = re.compile(r"^/repos/[^/]+/[^/]+/(?:issues|pulls)/comments/[0-9]+$")

# Labels that let an issue close as completed with unchecked boxes, mirroring
# the close-completeness guard's escape hatches.
_FORCE_CLOSE_LABELS = ("force-close", "wontfix")


class TargetReached(Exception):
    """A paginated read was deferred after this pass reached its request target."""


class ShadowHeld(GitHubError, ValueError):
    """A merge, close, merge label or branch deletion shadow mode recorded
    instead of sending (bus/shadow.py). Both a GitHubError and a ValueError,
    so every caller that handles a refused write or a refused gate handles it
    the same way: logged, and tried again (and recorded once) next pass."""

    def __init__(self, message: str, entry: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message, 0, "")
        self.entry = entry or {}


def public_deny_terms() -> List[str]:
    """The shared leak-scan deny-list every public write is checked against:
    the bus write guard (loom#3843) and the gh-path text check
    (bus/checktext.py, loom#3845) both read it here, so the two cannot
    drift. LOOM_LEAK_DENY_SSM names the parameter. An unreadable or empty
    list raises GitHubError, so a caller refuses the write rather than
    checking against nothing; the error never carries the list."""
    parameter = os.environ.get("LOOM_LEAK_DENY_SSM", "/infra/leak-scan/deny-list").strip()
    region = os.environ.get("LOOM_AWS_REGION", "us-east-1").strip() or "us-east-1"
    try:
        raw = read_ssm(parameter, region)
        terms = text.parse_deny_terms(raw)
    except AwsCliUnavailable as err:
        raise GitHubError("refusing public write: %s" % err) from err
    except Exception as err:
        raise GitHubError("refusing public write: could not read the leak-scan deny-list") from err
    if not terms:
        raise GitHubError("refusing public write: leak-scan deny-list is empty")
    return terms


class PrivateTrackerReference(GitHubError):
    """A public write whose text references a private tracker on the shared
    deny-list (loom#3843). Raised before any API write happens; the message
    names the rule only, never the matched text or the list."""


def _unchecked_acceptance(body: str) -> list:
    """Unchecked box texts under any level-2 heading starting with
    "Acceptance" (case-insensitive). Wider than proof.criteria, which reads
    only the exact heading and stays as it is."""
    found = []
    inside = False
    for line in body.replace("\r", "").split("\n"):
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith("acceptance")
            continue
        match = proof._BOX.match(line) if inside else None
        if match and match.group(1) == " ":
            found.append(match.group(2))
    return found


def refuse_incomplete_close(gh: Any, method: str, path: str, body: Any) -> None:
    """Refuse a PATCH that would close an issue as completed while its
    acceptance criteria are unchecked.

    The brain's close() already refuses this, but a close that bypasses it
    -- a close five seconds after its PR merged is the shape -- used to land anyway and get reopened by the close-completeness
    guard seconds later. Every programmatic close passes through rest(),
    so refusing here makes the bad close impossible instead of merely
    caught. bus/closing.py asks this too, before it posts the close
    comment. Closes as not_planned, force-close/wontfix labels, pull
    requests, and issues with no criteria at all are left alone, matching
    the guard's own escape hatches.
    """
    if method != "PATCH" or not _ISSUE_PATH.match(path):
        return
    if not isinstance(body, dict) or body.get("state") != "closed":
        return
    if body.get("state_reason", "completed") != "completed":
        return
    # Re-entering rest() for the verification GET is safe: the
    # method != "PATCH" check above stops any recursion. A failed read
    # raises out of rest() before the PATCH is sent, so the close is
    # refused; a 2xx read with no issue object in it refuses it too,
    # rather than reading as an issue with no criteria (loom#656).
    issue = gh.rest("GET", path).data
    if not isinstance(issue, dict):
        raise GitHubError(
            "refusing to close %s as completed: cannot read the issue to "
            "check its acceptance criteria" % path)
    if "pull_request" in issue:
        return
    labels = [str(label.get("name") or "").lower()
              for label in issue.get("labels") or []]
    if any(name in labels for name in _FORCE_CLOSE_LABELS):
        return
    unchecked = _unchecked_acceptance(str(issue.get("body") or ""))
    if unchecked:
        raise ValueError(
            "refusing to close %s as completed with unchecked acceptance "
            "criterion: %s" % (path, unchecked[0]))


class RateLimited(GitHubError):
    """GitHub refused a call for budget: a 403 or 429 with no requests left in
    the window, or its secondary rate limit. `until` is when the window
    resets (epoch seconds). A GitHubError, so every caller that handles one
    keeps working; the station ends its pass on it (loom#666)."""

    def __init__(self, message: str, status: int, body: str, until: int) -> None:
        super().__init__(message, status, body)
        self.until = until


class GitHubOutage(RateLimited):
    """GitHub is down, not refusing: a 5xx, a timeout or a dropped connection
    that outlived the read retries, or the outage flag (`GitHub.outage`).
    A RateLimited, so every step that ends the pass on a budget refusal ends
    it on an outage too, and parks, fails or comments on nothing. The station
    turns it on with `outage_aware`; other clients see the plain GitHubError
    (loom#3567)."""

    def __init__(self, message: str, status: int, body: str, until: int) -> None:
        super().__init__(message, status, body, until)


# GitHub's words for a budget refusal, primary or secondary, when the
# x-ratelimit-remaining header alone does not say so.
RATE_LIMIT_RE = re.compile(r"\b(?:secondary )?rate limit\b", re.I)


def _utc(stamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


def rate_limit_until(status: int, headers: Dict[str, str], text: str,
                     now: float) -> Optional[int]:
    """When a refused call may be tried again, if GitHub refused it for
    budget, else None. A 403 also means a missing grant, so only the rate
    limit headers or GitHub's rate limit message make it a budget refusal."""
    if status not in (403, 429):
        return None
    remaining = _int(headers.get("x-ratelimit-remaining"))
    if remaining != 0 and not RATE_LIMIT_RE.search(text or ""):
        return None
    reset = _int(headers.get("x-ratelimit-reset"))
    after = _int(headers.get("retry-after"))
    if after is not None and after >= 0:
        return int(now) + after
    if reset is not None and remaining == 0 and reset > now:
        return reset
    # GitHub asks for at least a minute's wait when it names no time.
    return int(now) + 60


class Response:
    def __init__(self, status: int, data: Any = None,
                 etag: Optional[str] = None,
                 headers: Optional[Dict[str, str]] = None) -> None:
        self.status = status
        self.data = data
        self.etag = etag
        self.headers = headers if headers is not None else {}


def unreadable(err: GitHubError) -> Optional[str]:
    """Why GitHub will not show a repo or item at all, as one line: it moved
    (301, a rename or transfer), is gone (404, 410), or is forbidden (403
    that is not a rate limit), or a GraphQL NOT_FOUND. None for any other
    failure (5xx, a rate limit, a dropped connection), which must still end
    the command: only these are safe to skip and name."""
    if isinstance(err, RateLimited):
        # A refusal the client raises itself while the window is spent
        # carries a 403 and no body: it is a budget wait, not a missing grant.
        return None
    body = err.body or ""
    parsed = _json_or_none(body)
    message = str(parsed.get("message") or "") if isinstance(parsed, dict) else ""
    if err.status in (301, 302, 307, 308):
        return "HTTP %d %s: renamed or transferred" % (err.status, message or "moved")
    if err.status in (404, 410):
        return "HTTP %d %s" % (err.status, message or "not found")
    lowered = body.lower()
    if err.status == 403 and "rate limit" not in lowered and "abuse" not in lowered:
        return "HTTP 403 %s" % (message or "forbidden")
    if str(err) == "graphql errors" and '"NOT_FOUND"' in body:
        return "GraphQL NOT_FOUND"
    return None


def request_kind(method: str, url: str) -> str:
    """The endpoint kind a request is counted under in the station's log."""
    path = url.split("://", 1)[-1].split("/", 1)[-1].split("?", 1)[0]
    path = "/" + path.rstrip("/")
    if path == "/graphql":
        return "graphql"
    if method != "GET":
        return "writes"
    if "/check-runs" in path or re.search(r"/commits/[^/]+/status$", path):
        return "check runs"
    if path.endswith("/comments"):
        return "comments"
    if path.endswith("/events"):
        return "events"
    if re.search(r"^/repos/[^/]+/[^/]+/issues$", path):
        return "issues list"
    if re.search(r"^/repos/[^/]+/[^/]+/pulls$", path):
        return "pulls list"
    return "other"


DEFERRABLE_KINDS = {"events", "comments", "other"}


def _int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would follow a redirect with the Authorization header still
    attached, to whatever host it names; hand the 3xx back instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: Dict[str, str],
                     body: Optional[bytes],
                     timeout: float = TIMEOUT) -> Tuple[int, Dict[str, str], bytes]:
    if not url.startswith("https://"):
        raise GitHubError("refusing a non-https URL: %s" % url.split("?")[0])
    # GitHub's JSON compresses about 6 to 8 times. Uncompressed, one status
    # of 19 repos moved 70 MB, and from a remote brain whose link carries
    # about 0.35 MB/s it read no repo inside its deadline (loom#2415).
    asked = dict(headers)
    asked.setdefault("Accept-Encoding", "gzip")
    req = urllib.request.Request(url, data=body, method=method, headers=asked)  # noqa: S310
    try:
        # https only (checked above), never file: or custom schemes.
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310
            return _decoded(resp.status, dict(resp.headers.items()), resp.read())
    except urllib.error.HTTPError as err:
        try:
            return _decoded(err.code, dict(err.headers.items()), err.read())
        finally:
            err.close()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
        # HTTPException covers IncompleteRead: a connection GitHub closed in
        # the middle of a body, which is not an OSError and used to escape
        # every caller's GitHubError handling.
        raise GitHubError("request failed: %r" % err, 0, "") from None


def _decoded(status_: int, headers: Dict[str, str], raw: bytes
             ) -> Tuple[int, Dict[str, str], bytes]:
    """The answer with a gzip body unpacked and its Content-Encoding and
    Content-Length dropped, as if it had come uncompressed. A body that does
    not unpack is a dropped connection (status 0), so a read is tried again."""
    named = [k for k in headers if k.lower() in ("content-encoding", "content-length")]
    encoding = next((str(headers[k]).strip().lower() for k in named
                     if k.lower() == "content-encoding"), "")
    if encoding != "gzip":
        return status_, headers, raw
    try:
        raw = gzip.decompress(raw)
    except (OSError, EOFError, zlib.error) as err:
        raise GitHubError("request failed: a gzip body did not unpack: %r" % err, 0, "") from None
    return status_, {k: v for k, v in headers.items() if k not in named}, raw


def _json_or_none(text: str) -> Any:
    """The parsed body, or None for an empty or non-JSON one."""
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _proxy_env_for_aws() -> Dict[str, str]:
    """Return an environment dict for the AWS CLI with only https_proxy set.

    The AWS CLI fails when multiple proxy variables are present. It works with
    only https_proxy (or HTTPS_PROXY). Lowercase https_proxy is preferred when
    both are set.
    """
    env = os.environ.copy()
    # Remove all proxy variables first
    for key in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
                "all_proxy", "ALL_PROXY"):
        env.pop(key, None)
    # Restore only https_proxy (lowercase preferred)
    lower = os.environ.get("https_proxy")
    upper = os.environ.get("HTTPS_PROXY")
    if lower is not None:
        env["https_proxy"] = lower
    elif upper is not None:
        env["HTTPS_PROXY"] = upper
    return env


class AwsCliUnavailable(OSError):
    """An actionable CLI setup error containing no path or parameter value."""


class SsmReadError(OSError):
    """An SSM read that failed, with a reason safe to log: built only from
    fixed text, the CLI's exit status and one AWS error name picked from a
    fixed list. It never carries the value, the parameter name or stderr.
    Logged by type alone ("OSError"), three station errors stayed
    undiagnosable for two days (loom#2693)."""


# The AWS error names a failed read reports by name. The CLI's stderr is
# matched against these only; nothing else of it is ever kept.
SSM_ERROR_NAMES = (
    "ExpiredTokenException", "ExpiredToken", "ThrottlingException",
    "AccessDeniedException", "ParameterNotFound", "UnrecognizedClientException",
    "InvalidSignatureException", "RequestExpired", "ServiceUnavailable",
    "InternalServerError", "Could not connect to the endpoint URL",
    "Unable to locate credentials", "Error when retrieving token from sso",
    "Token has expired", "Read timeout on endpoint URL",
)


def ssm_error_name(stderr: str) -> str:
    """The first of SSM_ERROR_NAMES that stderr names, or "" for none."""
    for name in SSM_ERROR_NAMES:
        if name in (stderr or ""):
            return name
    return ""


def secret_read_reason(err: BaseException) -> str:
    """What a failed secret read may log: the safe reason of an SsmReadError
    or AwsCliUnavailable, else the exception's type name alone."""
    if isinstance(err, (SsmReadError, AwsCliUnavailable)) and str(err):
        return str(err)
    return type(err).__name__


def read_ssm(name: str, region: str) -> str:
    """A SecureString parameter, read the way lanes/run_lane.sh reads keys.
    The read is bounded by TIMEOUT, so a hung call cannot stall a pass. The
    error never carries the value."""
    configured = os.environ.get("LOOM_AWS_CLI", "").strip()
    executable = shutil.which(configured or "aws")
    if not executable:
        raise AwsCliUnavailable("aws executable not found; set LOOM_AWS_CLI or fix PATH")
    argv = [executable, "ssm", "get-parameter", "--region", region, "--name", name,
            "--with-decryption", "--query", "Parameter.Value", "--output", "text"]
    for attempt in range(2):
        try:
            out = subprocess.run(
                argv, capture_output=True, text=True, timeout=TIMEOUT,
                env=_proxy_env_for_aws())
        except subprocess.TimeoutExpired:
            detail = "SSM read timed out after %ds" % TIMEOUT
            if attempt:
                detail += " (retried once)"
                raise SsmReadError(detail) from None
        except OSError:
            raise AwsCliUnavailable("cannot execute aws; check LOOM_AWS_CLI or PATH") from None
        else:
            break
    if out.returncode != 0:
        name = ssm_error_name(out.stderr or "")
        raise SsmReadError("could not read the parameter from SSM: aws exited %d%s"
                           % (out.returncode, " (%s)" % name if name else ""))
    if not out.stdout.strip():
        raise SsmReadError("could not read the parameter from SSM: empty value")
    return out.stdout.strip()


def read_key_file(path: str) -> str:
    """The App's private key from a mounted file, read at each mint."""
    with open(path, encoding="ascii") as fh:
        return fh.read()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class SigningError(GitHubError):
    """openssl_sign failed; its text never carries the key or openssl's output."""


def openssl_sign(data: bytes, key: str) -> bytes:
    """The RS256 (RSASSA-PKCS1-v1_5, SHA-256) signature of data.

    The standard library cannot sign with RSA, so the openssl CLI does: the
    private key goes in on stdin and the data on a pipe, so neither is on
    the command line or on disk. openssl's own error text is never passed on."""
    out: Optional[subprocess.CompletedProcess] = None
    failure = ""
    read_fd, write_fd = os.pipe()
    try:
        try:
            # The JWT's header and claims fit in the pipe's buffer.
            os.write(write_fd, data)
        finally:
            os.close(write_fd)
        out = subprocess.run(
            ["openssl", "dgst", "-sha256", "-binary", "-sign", "/dev/stdin",
             "/dev/fd/%d" % read_fd],
            input=key.encode("utf-8"), capture_output=True, pass_fds=(read_fd,),
            timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as err:
        failure = "openssl could not run (%s)" % type(err).__name__
    finally:
        os.close(read_fd)
    if out is None or out.returncode != 0 or not out.stdout:
        raise SigningError(failure or "openssl failed (exit %d)" % (out.returncode if out else -1))
    return out.stdout


def _expiry(value: Any) -> float:
    """expires_at ("2026-10-17T18:00:00Z") as epoch seconds."""
    try:
        return float(calendar.timegm(time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError, OverflowError):
        pass
    raise GitHubError("the installation token answer has no readable expires_at")


class AppToken:
    """A GitHub App installation token, minted from the App's private key.

    The key is read through read_key each time a token is minted and dropped
    after signing; the token is kept in memory until APP_TOKEN_MARGIN seconds
    before its expires_at. The key is never written to disk. The token is
    written only to state_file, when one is set, as a 0600 file: a process
    that lives for one pass then reuses the last pass's token and the ETags
    cached under it answer 304 (loom#1306). No error or log line carries
    either. Thread safe: parallel reads share one token."""

    def __init__(self, app_id: str, installation_id: str,
                 read_key: Callable[[], str],
                 sign: Callable[[bytes, str], bytes] = openssl_sign,
                 clock: Callable[[], float] = time.time) -> None:
        if not (str(app_id).isdigit() and str(installation_id).isdigit()):
            raise GitHubError("the GitHub App id and installation id must be numbers")
        self.app_id = str(app_id)
        self.installation_id = str(installation_id)
        self._read_key = read_key
        self._sign = sign
        self._clock = clock
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._expires = 0.0
        self.minted = 0
        # Where the token is kept between processes (0600); None keeps it in
        # memory only.
        self.state_file: Optional[str] = None
        # Where the key is read from: "ssm" (the aws CLI) or "file".
        self.key_source = "ssm"
        self.key_file = ""

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None,
                 read_key: Optional[Callable[[str, str], str]] = None
                 ) -> Optional["AppToken"]:
        """The App token the settings name, or None when any is unset. The
        key comes from LOOM_GITHUB_APP_KEY_FILE when that is set, else from
        LOOM_GITHUB_APP_KEY_SSM."""
        env = os.environ if env is None else env
        app_id, installation_id, key_ssm = (env.get(n, "").strip() for n in APP_SETTINGS)
        key_file = env.get(APP_KEY_FILE, "").strip()
        if not (app_id and installation_id and (key_ssm or key_file)):
            return None
        if key_file:
            app = cls(app_id, installation_id, lambda: read_key_file(key_file))
            app.key_source, app.key_file = "file", key_file
            return app
        region = env.get("LOOM_AWS_REGION", "").strip() or "us-east-1"
        reader = read_key or read_ssm
        return cls(app_id, installation_id, lambda: reader(key_ssm, region))

    def jwt(self) -> str:
        """The App's RS256 JWT, signed with the key read just now."""
        now = int(self._clock())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"},
                                    separators=(",", ":")).encode("utf-8"))
        claims = _b64url(json.dumps({"iat": now - APP_JWT_BACKDATE,
                                     "exp": now + APP_JWT_LIFETIME,
                                     "iss": self.app_id},
                                    separators=(",", ":")).encode("utf-8"))
        signing_input = (header + "." + claims).encode("ascii")
        # Only the failures a key read or a signing can have are caught: the
        # reader's OSError (SSM unreadable, aws missing) or SubprocessError
        # (timeout), and the signer's SigningError, OSError or SubprocessError.
        # They are reported by kind, since their text could carry the key, and
        # raised outside the except blocks so none is chained as context. Any
        # other exception is a bug and propagates as itself.
        failure = ""
        try:
            key = self._read_key()
        except (OSError, subprocess.SubprocessError) as err:
            if self.key_source == "file" and isinstance(err, OSError):
                detail = "key file read failed"
                if err.errno is not None:
                    detail += " (errno %d)" % err.errno
                detail += (". Check that %s points to an existing file readable by the Loom "
                           "process and that it can traverse the parent directories" % APP_KEY_FILE)
                failure = "could not read the GitHub App private key: %s" % detail
            else:
                failure = "could not read the GitHub App private key: %s" % secret_read_reason(err)
        if not failure and not (isinstance(key, str) and key.strip()):
            failure = "could not read the GitHub App private key: the key is empty"
        if failure:
            raise GitHubError(failure)
        try:
            signature = self._sign(signing_input, key)
        except (SigningError, OSError, subprocess.SubprocessError) as err:
            failure = "could not sign the GitHub App JWT: %s" % (
                str(err) if isinstance(err, SigningError) else type(err).__name__)
        finally:
            del key
        if failure:
            raise GitHubError(failure)
        return signing_input.decode("ascii") + "." + _b64url(signature)

    def token(self, mint: Callable[[str, str], Tuple[str, Any]]) -> str:
        """The cached installation token, minted again through mint(path,
        jwt) -> (token, expires_at) when none is held or it expires within
        APP_TOKEN_MARGIN seconds."""
        with self._lock:
            if self._token is None:
                self._load()
            if self._token is None or self._clock() >= self._expires - APP_TOKEN_MARGIN:
                path = "/app/installations/%s/access_tokens" % self.installation_id
                token, expires_at = mint(path, self.jwt())
                self._token, self._expires = token, _expiry(expires_at)
                self.minted += 1
                self._save()
            return self._token

    def invalidate(self) -> None:
        """Forget the token (GitHub refused it): the next request mints one."""
        with self._lock:
            self._token = None
            self._expires = 0.0
            self._forget()

    def _load(self) -> None:
        """Take the token the state file keeps, when it is this App's, not
        yet within APP_TOKEN_MARGIN of expiring, and private to this user. A
        missing or odd file only costs one mint."""
        if not self.state_file:
            return
        try:
            st = os.stat(self.state_file)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                return
            with open(self.state_file, encoding="utf-8") as fh:
                kept = json.load(fh)
            token, expires = kept["token"], float(kept["expires"])
            same = kept["app_id"] == self.app_id and kept["installation_id"] == self.installation_id
        except (OSError, ValueError, KeyError, TypeError):
            return
        if same and isinstance(token, str) and token.strip() \
                and self._clock() < expires - APP_TOKEN_MARGIN:
            self._token, self._expires = token.strip(), expires

    def _save(self) -> None:
        """Keep the token in the state file, created 0600 and replaced whole.
        A failure only means the next process mints its own."""
        if not self.state_file or self._token is None:
            return
        tmp = "%s.%d.tmp" % (self.state_file, os.getpid())
        try:
            os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"app_id": self.app_id, "installation_id": self.installation_id,
                           "token": self._token, "expires": self._expires}, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_file)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _forget(self) -> None:
        if self.state_file:
            try:
                os.unlink(self.state_file)
            except OSError:
                pass

    def __repr__(self) -> str:
        return "AppToken(installation)"


Auth = Union[str, AppToken]


class GitHub:
    def __init__(self, token: Auth, api: str = DEFAULT_API,
                 transport: Optional[Transport] = None,
                 cache_dir: Optional[str] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 unsubscribe: bool = False,
                 target: Optional[int] = None) -> None:
        # A personal token string, or an AppToken minted on first use.
        self._token = token
        # With a personal token, leave each issue this client opens or
        # comments on: GitHub subscribes the person, and every later bot
        # comment there emailed them. An @mention still notifies.
        self.unsubscribe = unsubscribe
        self._node_ids: Dict[Tuple[str, int], str] = {}
        self.unsubscribe_failures: List[str] = []
        self.app: Optional[AppToken] = token if isinstance(token, AppToken) else None
        # Visibility and the shared public-post deny-list are stable for the
        # lifetime of this client; cache them so a burst of comments does not
        # reread repository metadata or SSM for every write.
        self._repo_private_cache: Dict[str, Optional[bool]] = {}
        self._public_deny_terms: Optional[List[str]] = None
        self._private_tracker_terms: Optional[List[str]] = None
        # What the budget lines name: an App installation or a personal token.
        self.auth = "app" if self.app is not None else "token"
        self._app_login: Optional[str] = None
        # What this client's posts say about who wrote them (bus/provenance.py):
        # engine, model, lane, run; a field left out reads from the
        # environment, else `unknown`.
        self.provenance: Dict[str, str] = {}
        # Logins whose status comments read as events (bus/status.py): this
        # client's own App bot login is added on first use; a caller adds its
        # trusted writers (the station its LOOM_BRIEF_AUTHORS).
        self.status_authors: set = set()
        # The ledger of this Loom's own fix-rounds edits (bus/fixrounds.py);
        # without one no fix-rounds comment reads as its rounds.
        self.fix_ledger: Optional[str] = None
        # Whether this client keeps a ticket's routine events in the issue
        # body's status section and reads them back (bus/status.py, loom#1341).
        # The station, the brain and the dashboard turn it on, together: a
        # client that does not read the section must not write into it.
        self.status_in_body = False
        self._sleep = sleep
        # Told each retry wait before it starts (seconds), so a caller can
        # show that a slow run is waiting and not hung.
        self.on_wait: Optional[Callable[[float], None]] = None
        self.api = api.rstrip("/")
        self.transport = transport or urllib_transport
        # Where GET answers are kept for conditional requests; None sends none.
        self.cache_dir = cache_dir
        # Reads may run on several threads (brain.status): counts change under this lock.
        self._count_lock = threading.Lock()
        # A deferrable read's request, counted in the same lock hold as its
        # target check, so two threads cannot both pass the check one under
        # the target and land one over it (loom#3014).
        self._prepaid = threading.local()
        self._request_scope = threading.local()
        self.requests = 0
        self.not_modified = 0
        # Requests by request_kind, 304s left out: what the budget counted.
        self.kinds: Dict[str, int] = {}
        # Counted request ceiling per pass; None leaves it unconstrained.
        self.target = target
        # Deferrable reads carried over when counted reached the target.
        self.carried_over: Dict[str, int] = {}
        self.issue_writes: set[Tuple[str, int]] = set()
        self.comment_edits = False
        # resource (core, graphql, ...) -> (remaining, limit, reset epoch),
        # from the newest response that carried the headers.
        self.rate: Dict[str, Tuple[int, int, int]] = {}
        # Set by a budget refusal: until then every call fails at once with
        # RateLimited and spends nothing (loom#666).
        self.limited_until: Optional[int] = None
        # A station sets outage_aware so a 5xx or a dead connection raises
        # GitHubOutage; `outage` is the flag a detector sets while GitHub is
        # down: every call then fails at once and spends nothing (loom#3567).
        self.outage_aware = False
        self.outage = False

    @property
    def counted(self) -> int:
        return self.requests - self.not_modified

    def _url(self, path: str) -> str:
        # Absolute URLs (pagination's next links) must stay on the API host:
        # the token goes with every request.
        if "://" in path:
            if not path.startswith(self.api + "/"):
                raise GitHubError("refusing to send the token outside %s: %s"
                                  % (self.api, path.split("?")[0]))
            rel = path[len(self.api):]
            url = path
        else:
            if not path.startswith("/"):
                raise GitHubError("API paths start with /: %s" % path)
            rel = path
            url = self.api + path
        raw_path = rel.split("?", 1)[0].split("#", 1)[0]
        segments = raw_path.split("/")
        if any(unquote(seg) in (".", "..") for seg in segments):
            raise ValueError("path traversal segment in API path: %s" % raw_path)
        if raw_path.startswith("/repos/"):
            rest = segments[2:]
            if len(rest) < 2:
                raise ValueError("invalid /repos/ path (expected owner/name): %s" % raw_path)
            _validate_repo("%s/%s" % (rest[0], rest[1]))
        return url

    def rest(self, method: str, path: str, body: Any = None,
             etag: Optional[str] = None, ok: Tuple[int, ...] = (),
             issue: Optional[Callable[[str], Response]] = None) -> Response:
        """One request. `issue`, when given, answers the single-issue read a
        ticket's first comments page makes for its body's status section
        (_with_body_events), so a caller that already holds that issue
        (bus/issue_reads.py) does not read it again (loom#2078)."""
        self._check_outage(method, path)
        body = self._without_mentions(method, body)
        body = self._keep_status_section(method, path, body)
        body = self._guard_public_write(method, path, body)
        self._refuse_empty_comment(method, path, body)
        body = self._with_provenance(method, path, body)
        resp = self._rest(method, path, body, etag, ok)
        resp = self._without_provenance(method, path, resp)
        if method == "POST" and self.unsubscribe and self.app is None:
            self._leave_thread(path, resp.data)
        if method == "GET" and status.COMMENTS_RE.search(path):
            # A ticket's status comment reads as one comment per event, so
            # every reader of those events sees them as before (loom#866).
            writers = self._status_logins()
            expanded = status.expand(resp.data, writers)
            expanded = self._with_body_events(path, expanded, issue)
            # A pull request's one fix comment reads as one comment per
            # round, so round counting and the lane's brief see every round
            # (loom#1640).
            if fixrounds.has_rounds(expanded):
                expanded = fixrounds.expand(expanded, writers,
                                            fixrounds.load_ledger(self.fix_ledger))
            if expanded is not resp.data:
                resp = Response(resp.status, expanded, resp.etag, resp.headers)
        return resp

    @staticmethod
    def _without_provenance(method: str, path: str, resp: Response) -> Response:
        """An answer without the provenance blocks in its bodies
        (provenance.unstamped), a write's echo of what it posted included, so
        every comparison of posted text with new text reads as it did before
        the block existed."""
        data = provenance.unstamped(resp.data)
        return resp if data is resp.data else Response(resp.status, data, resp.etag, resp.headers)

    def _with_provenance(self, method: str, path: str, body: Any) -> Any:
        """A new post's text, or an edit's, with the provenance block last
        (loom#3525). Every issue, pull request, comment, review and review
        reply the bus writes funnels through rest(), so this is the one place
        that makes forgetting the block impossible. The status writer's own
        body edit (status.OwnBody) is left alone. The emptiness check runs
        first, on the text without the block; reads see the text without it
        (_without_provenance)."""
        if not isinstance(body, dict) or isinstance(body, status.OwnBody):
            return body
        known = dict(self.provenance)
        known.setdefault("identity", self._app_login or "")
        clean = path.split("?", 1)[0]
        method = method.upper()
        if ((method == "POST" and _NEW_POST.match(clean))
                or (method == "PATCH" and _EDIT_POST.match(clean))):
            if isinstance(body.get("body"), str) and body["body"].strip():
                return dict(body, body=provenance.stamp(body["body"], known))
            return body
        if method != "POST":
            return body
        variables = body.get("variables")
        if (clean == "/graphql" and isinstance(variables, dict)
                and isinstance(variables.get("body"), str) and variables["body"].strip()
                and re.search(r"\b(?:addComment|addPullRequestReviewThreadReply|addPullRequestReview)\b",
                              str(body.get("query") or ""))):
            return dict(body, variables=dict(variables, body=provenance.stamp(variables["body"], known)))
        return body

    @staticmethod
    def _refuse_empty_comment(method: str, path: str, body: Any) -> None:
        """Raise notify.EmptyComment before a new comment with no visible text
        is sent: GitHub renders it as nothing and still emails it (#3200).
        bus/notify.post checks first; this holds for every other path too."""
        if method.upper() != "POST" or not isinstance(body, dict):
            return
        if _NEW_COMMENT.match(path.split("?", 1)[0]):
            notify.check_visible(body.get("body"), "a comment at %s" % path)
            return
        query = body.get("query")
        variables = body.get("variables")
        if (path == "/graphql" and isinstance(query, str) and isinstance(variables, dict)
                and re.search(r"\b(?:addComment|addPullRequestReviewThreadReply)\b", query)):
            notify.check_visible(variables.get("body"), "a GraphQL comment")

    @staticmethod
    def _body_texts(value: Any, keys: Tuple[str, ...] = ("body",)) -> List[str]:
        """Body strings in issue, PR, review and nested review-comment
        payloads. With keys=("body", "title") it reads the prose a write
        carries, titles included."""
        if isinstance(value, dict):
            found = []
            for key, item in value.items():
                if key in keys and isinstance(item, str):
                    found.append(item)
                else:
                    found.extend(GitHub._body_texts(item, keys))
            return found
        if isinstance(value, list):
            return [text for item in value for text in GitHub._body_texts(item, keys)]
        return []

    def _repo_is_private_for_post(self, repo: str) -> Optional[bool]:
        if repo not in self._repo_private_cache:
            try:
                data = self.rest("GET", "/repos/%s" % repo, ok=(403, 404)).data
            except RateLimited:
                raise
            except GitHubError:
                data = None
            private = data.get("private") if isinstance(data, dict) else None
            self._repo_private_cache[repo] = private if isinstance(private, bool) else None
        return self._repo_private_cache[repo]

    def _deny_terms_for_public_post(self) -> List[str]:
        if self._public_deny_terms is None:
            self._public_deny_terms = public_deny_terms()
        return self._public_deny_terms

    def _private_tracker_terms_for_public_post(self) -> List[str]:
        """Read private tracker names from the App installation itself.

        The shared leak-scan list is not a repository catalogue: adding short
        repository names to it would make ordinary prose look like a leak.
        The installation API is the production source for repositories the
        writer can see. Keep these names in memory and fail closed if the
        installation cannot provide a non-empty private repository list.
        """
        if self._private_tracker_terms is not None:
            return self._private_tracker_terms
        if self.app is None:
            raise GitHubError(
                "refusing public write: could not read private tracker list")

        terms = set()
        path = "/installation/repositories?per_page=100"
        while path:
            response = self.rest("GET", path)
            data = response.data
            repositories = data.get("repositories") if isinstance(data, dict) else None
            if not isinstance(repositories, list):
                raise GitHubError(
                    "refusing public write: could not read private tracker list")
            for repository in repositories:
                if not isinstance(repository, dict) or repository.get("private") is not True:
                    continue
                full_name = repository.get("full_name")
                if not isinstance(full_name, str) or full_name.count("/") != 1:
                    raise GitHubError(
                        "refusing public write: could not read private tracker list")
                owner, name = full_name.lower().split("/", 1)
                if owner and name:
                    terms.add(owner + "/" + name)
                    terms.add(name)
            link = response.headers.get("Link", "")
            next_link = re.search(r'<([^>]+)>;\s*rel="next"', link)
            path = next_link.group(1) if next_link else ""

        if not terms:
            raise GitHubError(
                "refusing public write: private tracker list is empty")
        self._private_tracker_terms = sorted(terms)
        return self._private_tracker_terms

    def _scrub_public_payload(self, value: Any, target_repo: str,
                              private_repos: set, deny_terms: List[str]) -> Any:
        if isinstance(value, dict):
            cleaned = {}
            for key, item in value.items():
                if key == "body" and isinstance(item, str):
                    cleaned[key] = text.scrub_public_body(
                        item, target_repo, private_repos, deny_terms)
                else:
                    cleaned[key] = self._scrub_public_payload(
                        item, target_repo, private_repos, deny_terms)
            return cleaned
        if isinstance(value, list):
            return [self._scrub_public_payload(item, target_repo, private_repos, deny_terms)
                    for item in value]
        return value

    def guard_commit_messages(self, repo: str, commits: List[Tuple[str, str]]) -> None:
        """Refuse a push whose commit messages hold what a public body may not
        (loom#3847). A body is scrubbed; a commit message cannot be edited once
        pushed, so a hit refuses. `commits` are (sha, message). The error names
        the commit and the rule, never the text. Same reach and deny-list as
        _guard_public_write: App-authored writes to a repo not known private."""
        if self.app is None:
            return
        target_private = self._repo_is_private_for_post(repo)
        if target_private is True:
            return
        if target_private is None:
            raise GitHubError("refusing push: could not determine target repository visibility")
        terms = self._deny_terms_for_public_post()
        for sha, message in commits:
            hidden = {ref.group("repo") for ref in text._PUBLIC_ISSUE_REF.finditer(message)
                      if ref.group("repo").lower() != repo.lower()
                      and self._repo_is_private_for_post(ref.group("repo")) is not False}
            if text.scrub_public_body(message, repo, hidden, []) != message:
                rule = "private repo reference or private host"
            elif text.scrub_public_body(message, repo, [], terms) != message:
                rule = "deny-listed identifier"
            else:
                continue
            raise GitHubError("refusing push: the message of commit %s holds a %s; "
                              "reword it, nothing was pushed" % (sha[:12], rule))

    def _guard_public_write(self, method: str, path: str, body: Any) -> Any:
        """Guard every App-authored issue/PR body, comment and edit at the
        shared REST boundary. Unknown target visibility or an unreadable
        deny-list refuses the write rather than weakening the guard."""
        if self.app is None or method.upper() not in ("POST", "PATCH", "PUT"):
            return body
        if path == "/graphql" and isinstance(body, dict):
            query = body.get("query")
            variables = body.get("variables")
            if isinstance(query, str) and isinstance(variables, dict):
                guarded = self._guard_public_graphql_reply(query, variables)
                return dict(body, variables=guarded)
        match = re.match(r"^/repos/([^/]+/[^/]+)/(?:issues|pulls)(?:/|$)", path)
        if not match or not self._body_texts(body, ("body", "title")):
            return body
        target_repo = match.group(1)
        target_private = self._repo_is_private_for_post(target_repo)
        if target_private is True:
            return body
        if target_private is None:
            raise GitHubError("refusing public write: could not determine target repository visibility")

        deny_terms = self._deny_terms_for_public_post()
        tracker_terms = self._private_tracker_terms_for_public_post()
        self._refuse_tracker_references(
            self._body_texts(body, ("body", "title")), deny_terms)
        private_repos = set(tracker_terms)
        for value in self._body_texts(body):
            for ref in text._PUBLIC_ISSUE_REF.finditer(value):
                repo = ref.group("repo")
                if repo.lower() == target_repo.lower():
                    continue
                if self._repo_is_private_for_post(repo) is not False:
                    private_repos.add(repo)
        return self._scrub_public_payload(
            body, target_repo, private_repos, deny_terms)

    @staticmethod
    def _refuse_tracker_references(texts: List[str], deny_terms: List[str]) -> None:
        """Refuse a public write whose prose references a deny-listed
        private tracker (loom#3843). Scrubbing would rewrite the reference
        and post anyway, and the pre-edit text stays in the public edit
        history, so the only safe outcome is no write at all. The error
        names the rule only, never the matched text."""
        for value in texts:
            if text.has_tracker_reference(value, deny_terms):
                raise PrivateTrackerReference(
                    "refusing public write: private tracker reference in the text")

    def _guard_public_graphql_reply(self, query: str,
                                    variables: Dict[str, Any]) -> Dict[str, Any]:
        """Apply the public-body guard to the factory's review-thread reply.

        GitHub's GraphQL reply mutation identifies its destination by a thread
        node ID, not by a repository path. Resolve that ID before writing; if
        the destination cannot be established, fail closed.
        """
        if self.app is None or "addPullRequestReviewThreadReply" not in query:
            return variables
        body = variables.get("body")
        thread_id = variables.get("id")
        if not isinstance(body, str) or not isinstance(thread_id, str):
            return variables
        lookup = ('query($id:ID!) { node(id:$id) { ... on PullRequestReviewThread {'
                  ' pullRequest { repository { nameWithOwner } } } } }')
        try:
            data = self.rest("POST", "/graphql",
                             {"query": lookup, "variables": {"id": thread_id}}).data
            repo = data["data"]["node"]["pullRequest"]["repository"]["nameWithOwner"]
        except RateLimited:
            raise
        except (GitHubError, KeyError, TypeError) as err:
            raise GitHubError(
                "refusing public review reply: could not identify target repository"
            ) from err
        if not isinstance(repo, str) or not re.fullmatch(r"[^/]+/[^/]+", repo):
            raise GitHubError("refusing public review reply: could not identify target repository")
        target_private = self._repo_is_private_for_post(repo)
        if target_private is True:
            return variables
        if target_private is None:
            raise GitHubError("refusing review reply: could not determine target repository visibility")

        private_repos = set()
        for ref in text._PUBLIC_ISSUE_REF.finditer(body):
            referenced = ref.group("repo")
            if referenced.lower() == repo.lower():
                continue
            if self._repo_is_private_for_post(referenced) is not False:
                private_repos.add(referenced)
        deny_terms = self._deny_terms_for_public_post()
        self._refuse_tracker_references([body], deny_terms)
        cleaned = text.scrub_public_body(body, repo, private_repos, deny_terms)
        return dict(variables, body=cleaned)

    @staticmethod
    def _without_mentions(method: str, body: Any) -> Any:
        """A write's text with every would-be mention wrapped in backticks. A
        decorator or a CSS at-rule in plain text is a mention of whoever owns
        that login, and a mention cannot be undone (loom#1394). Every
        comment, issue and pull request body the factory writes funnels through
        rest(), so this is the one place that makes the accident impossible.
        A GraphQL mutation's text is its "body" variable."""
        if method == "GET" or not isinstance(body, dict):
            return body
        found = body
        for holder in (body, body.get("variables")):
            if isinstance(holder, dict) and isinstance(holder.get("body"), str):
                clean = text.scrub_mentions(holder["body"])
                if clean != holder["body"]:
                    if found is body:
                        found = copy.copy(body)
                    if holder is body:
                        found["body"] = clean
                    else:
                        found["variables"] = dict(holder, body=clean)
        return found

    def _with_body_events(self, path: str, items: Any,
                          read: Optional[Callable[[str], Response]] = None) -> Any:
        """The first page of a ticket's comments with the events of its issue
        body's status section added, one pseudo-comment each (loom#1341). They
        carry the issue author's login, trusted only when it is one of ours,
        and a negative id: no comment holds them, so nothing can edit one."""
        found = _COMMENTS_OF.search(path)
        if not self.status_in_body or not found:
            return items
        allowed = self._status_logins()
        if not allowed or _page_of(path) != 1 or not isinstance(items, list):
            return items
        try:
            issue_path = "/repos/%s/issues/%s" % found.groups()
            issue = (read(issue_path) if read is not None
                     else self._rest("GET", issue_path)).data
        except RateLimited:
            raise
        except GitHubError as err:
            if err.status == 404:
                return items  # the issue is gone or moved: no section to read
            raise
        if not isinstance(issue, dict) or "pull_request" in issue:
            return items
        user = issue.get("user")
        if not isinstance(user, dict) or str(user.get("login") or "").lower() not in allowed:
            return items
        events = status.body_events(issue.get("body"))
        if not events:
            return items
        ident = issue.get("id")
        ident = -ident if isinstance(ident, int) and not isinstance(ident, bool) and ident else -1
        extra = []
        for at, text in reversed(events):
            extra.append({"id": ident, "user": user, "body": text, "created_at": at,
                          "updated_at": at, status.EXPANDED: True, status.FROM_BODY: True})
        return status.resort(list(items) + extra)

    def _migrate_body_events(self, repo: str, number: int, allowed: set,
                             events: List[Tuple[str, str]]) -> None:
        """Move live body status events to a status comment when a body PATCH
        cannot fit them. Lets GitHubError and RateLimited propagate."""
        _validate_repo(repo)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise ValueError("invalid issue number: %r" % (number,))
        found = status.find(self, repo, number, allowed)
        if found is None:
            notify.post(self, repo, number, status.render(events), notify.STATUS)
            return
        ident, existing = found
        merged = sorted(status.merge_events(events, existing),
                        key=lambda e: e[0], reverse=True)
        # self.rest() enforces TIMEOUT inside urllib_transport (no timeout kwarg).
        self.rest("PATCH", "/repos/%s/issues/comments/%d" % (repo, ident),
                  {"body": status.render(merged)})

    def _keep_status_section(self, method: str, path: str, body: Any) -> Any:
        """A PATCH that sets an issue's body keeps the status section the issue
        has now: the caller read the body some time ago, and the station may
        have added events since (loom#1341). The status writer's own PATCH
        (status.OwnBody) is left as it is. When the new body has no room for
        the section, migrate the live events to a status comment instead."""
        match = _ISSUE_PATH.match(path) if method == "PATCH" else None
        if (not match or not isinstance(body, dict)
                or isinstance(body, status.OwnBody) or "body" not in body):
            return body
        allowed = self._status_logins() if self.status_in_body else set()
        if not allowed:
            return body
        issue = self._rest("GET", path, etag=status.FRESH).data
        user = issue.get("user") if isinstance(issue, dict) else None
        if not isinstance(user, dict) or str(user.get("login") or "").lower() not in allowed:
            return body
        events = status.body_events(issue.get("body"))
        if not events or status.body_events(body.get("body")) == events:
            return body
        try:
            kept = status.with_body_events(str(body.get("body") or ""), events)
        except ValueError:
            self._migrate_body_events(match.group(1), int(match.group(2)), allowed, events)
            return dict(body, body=status.strip_body(body.get("body")))
        return dict(body, body=kept)

    def _rest(self, method: str, path: str, body: Any = None,
              etag: Optional[str] = None, ok: Tuple[int, ...] = ()) -> Response:
        acted = self._hold_in_shadow(method, path, body)
        refuse_incomplete_close(self, method, path, body)
        url = self._url(path)
        scope = getattr(self._request_scope, "replay", "")
        checkpoint = url + "#resumable" if scope and method == "GET" and not etag else ""
        if checkpoint:
            saved = self.recall(checkpoint, scope)
            if saved and len(saved) == 4 and saved[0] in (200, 304) and isinstance(saved[3], dict):
                self._release_prepaid()
                return Response(*saved)
        # A caller's own ETag means the caller keeps the answer; otherwise
        # the cache does, when there is one.
        cached = self._cached(url) if method == "GET" and not etag else None
        headers, payload = self._request(body, etag or (cached or {}).get("etag"))
        status, resp_headers, text = self._send(method, url, headers, payload)
        self._check_status(method, path, status, text, ok)
        if acted is not None and 200 <= status < 300:
            shadow.record_acted(acted.action, acted.repo, acted.number, acted.kind)
        if status == 304 and cached is not None:
            response = self._from_cache(url, cached, resp_headers)
        else:
            data = _json_or_none(text)
            if method == "GET" and not etag:
                self._keep_answer(url, status, data, resp_headers)
            response = Response(status, data, resp_headers.get("etag"), resp_headers)
        if checkpoint and response.status in (200, 304):
            self.remember(checkpoint, scope, [response.status, response.data, response.etag, response.headers])
        if method != "GET":
            self._note_write(path, response.data)
        return response

    def _leave_thread(self, path: str, data: Any) -> None:
        """Unsubscribe the token's person from the issue a POST opened or
        commented on. A failure is kept in unsubscribe_failures, never raised:
        the write itself already happened."""
        opened = re.match(r"^/repos/([^/]+/[^/]+)/issues$", path)
        commented = re.match(r"^/repos/([^/]+/[^/]+)/issues/(\d+)/comments$", path)
        if not (opened or commented) or not isinstance(data, dict):
            return
        try:
            if opened:
                node = str(data.get("node_id") or "")
                key = (opened.group(1), int(data.get("number") or 0))
            else:
                key = (commented.group(1), int(commented.group(2)))
                node = self._node_ids.get(key) or str(
                    (self._rest("GET", "/repos/%s/issues/%d" % key).data or {}).get("node_id") or "")
            if not node:
                raise GitHubError("no node id for %s#%d" % key)
            self._node_ids[key] = node
            self.graphql("mutation($id: ID!) { updateSubscription(input: "
                         "{subscribableId: $id, state: UNSUBSCRIBED}) "
                         "{ subscribable { viewerSubscription } } }", {"id": node})
        except RateLimited:
            raise
        except (GitHubError, ValueError, TypeError, AttributeError) as err:
            self.unsubscribe_failures.append("%s: %s" % (path, err))

    def _check_status(self, method: str, path: str, status: int, text: str,
                      ok: Tuple[int, ...]) -> None:
        """Raise GitHubError for an answer the caller did not accept."""
        if status == 401 and self.app is not None:
            # A revoked or early-expired installation token: mint a new one next.
            self.app.invalidate()
        if not (200 <= status < 300 or status == 304 or status in ok):
            raise GitHubError("%s %s -> %d" % (method, path, status), status, text)

    def _note_write(self, path: str, data: Any) -> None:
        """Mark the issue a write changed, so its cached reads are dropped."""
        changed = re.match(r"^/repos/([^/]+/[^/]+)/issues/(\d+)(?:/|$)", path)
        if changed:
            self.issue_writes.add((changed.group(1), int(changed.group(2))))
        elif re.match(r"^/repos/[^/]+/[^/]+/issues/comments/\d+$", path):
            # An edited comment's answer names its issue: mark that one
            # changed. Only an edit that names none spoils every cached read;
            # the station edits a comment every pass (loom#722).
            owner = re.search(r"/repos/([^/]+/[^/]+)/issues/(\d+)$",
                              str((data or {}).get("issue_url") or "")
                              if isinstance(data, dict) else "")
            if owner:
                self.issue_writes.add((owner.group(1), int(owner.group(2))))
            else:
                self.comment_edits = True

    def _hold_in_shadow(self, method: str, path: str, body: Any) -> Optional["shadow.Request"]:
        """Record and refuse a merge, close, merge label, approving
        review, write onto a branch Loom does not own, or branch deletion in a
        repo in shadow mode (bus/shadow.py). Every Python write to GitHub
        passes through here, whichever caller sent it. An exemption (a signal
        issue's close, a label the item already has) needs the item read: a
        read that fails in any way, or an item whose labels cannot be read,
        holds the whole request. Returns the irreversible request it lets
        through, so _rest records it as acted once GitHub accepts it."""
        if str(method or "").upper() == "GET":
            return None
        text = str(path or "")
        if "://" in text and text.startswith(self.api + "/"):
            text = text[len(self.api):]   # an API under a path prefix routes the rest
        found = shadow.classify(method, text, body)
        if found is None or not shadow.active(found.repo or None):
            return found
        if shadow.evidence_close_passes(found):
            return found
        if shadow.merge_passes(found):
            return found
        held = shadow.held_after_read(found, self._shadow_item(found))
        if held is None:
            return found
        action, new_labels = held
        reason = "%s %s%s" % (str(method).upper(), shadow.api_path(text),
                              " (%s)" % found.detail if found.detail else "")
        entries = [shadow.record_held(action, found.repo, found.number, found.kind,
                                      reason=reason, label=label, source=shadow.caller())
                   for label in (new_labels or [""])]
        raise ShadowHeld(shadow.held_error_text(action, new_labels, found), entries[0])

    def _shadow_item(self, found: "shadow.Request") -> Any:
        """The issue or pull request a held request's exemption reads; None
        when it needs none or the read failed in any way (held)."""
        if not found.check:
            return None
        try:
            return self._rest("GET", "/repos/%s/issues/%d" % (found.repo, found.number)).data
        except RateLimited:
            raise
        except Exception:  # noqa: BLE001 - any failed read holds the action
            return None

    def _request(self, body: Any,
                 if_none_match: Optional[str]) -> Tuple[Dict[str, str], Optional[bytes]]:
        """The headers and encoded body for one request."""
        headers = {
            "Authorization": "Bearer " + self._bearer(),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "loom-bus",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        return headers, payload

    def app_token(self) -> str:
        """The App installation token this client sends, minted when none is
        held or it is about to expire; GitHubError when the client has no App."""
        if self.app is None:
            raise GitHubError("this client holds a personal token, not a GitHub App")
        self._check_outage("POST", "installation access token")
        return self.app.token(self._mint_app_token)

    def _bearer(self) -> str:
        """The token for the Authorization header."""
        if self.app is None:
            return str(self._token)
        return self.app_token()

    def _mint_app_token(self, path: str, jwt: str) -> Tuple[str, Any]:
        """POST for a new installation token, authenticated with the App's
        JWT: (token, expires_at). Counted as a request under "app token";
        its rate headers are the App's own and leave self.rate alone."""
        headers = {"Authorization": "Bearer " + jwt,
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "loom-bus"}
        status, _, text = self._send("POST", self._url(path), headers, None,
                                     app_kind="app token")
        data = _json_or_none(text)
        if status != 201 or not isinstance(data, dict):
            # GitHub's own reason ("Bad credentials", "Integration not found")
            # goes into the error the station logs; there is no fallback to
            # the personal token, which would drain the shared budget unseen.
            reason = data.get("message") if isinstance(data, dict) else None
            raise GitHubError("could not mint the GitHub App installation token: "
                              "POST %s -> %d%s" % (path, status,
                                                   " (%s)" % str(reason)[:200] if reason else ""),
                              status, text)
        token = data.get("token")
        if not isinstance(token, str) or not token.strip():
            raise GitHubError("the installation token answer has no token", status)
        return token.strip(), data.get("expires_at")

    def _status_logins(self) -> set:
        """Who may write status comments this client expands: its trusted
        writers and, on an App, its own bot login."""
        logins = {a.lower() for a in self.status_authors}
        if self.app is not None:
            try:
                login = self.app_login()
            except RateLimited:
                raise
            except GitHubError:
                login = None
            if login:
                logins.add(login.lower())
        return logins

    def app_login(self) -> Optional[str]:
        """The App's own bot login, "<slug>[bot]", read once from GET /app
        with the App's JWT; None when this client holds a personal token.
        This is the login GitHub gives the labels and comments the App
        writes (loom#660)."""
        if self.app is None:
            return None
        if self._app_login is None:
            self._check_outage("GET", "/app")
            headers = {"Authorization": "Bearer " + self.app.jwt(),
                       "Accept": "application/vnd.github+json",
                       "X-GitHub-Api-Version": "2022-11-28",
                       "User-Agent": "loom-bus"}
            status, _, text = self._send("GET", self._url("/app"), headers, None,
                                         app_kind="app login")
            data = _json_or_none(text)
            slug = data.get("slug") if isinstance(data, dict) else None
            if status != 200 or not isinstance(slug, str) or not slug.strip():
                raise GitHubError("could not read the GitHub App's slug: GET /app -> %d" % status,
                                  status)
            self._app_login = slug.strip() + "[bot]"
        return self._app_login

    def _check_outage(self, method: str, path: str) -> None:
        if self.outage_aware and self.outage:
            raise GitHubOutage("%s %s: GitHub outage flag is set" % (method, path),
                               0, "", int(time.time()))

    def download_actions_log(self, url: str) -> Tuple[int, str]:
        """Read a signed Actions log without sending the API credential."""
        if not url.startswith("https://"):
            raise GitHubError("Actions log download needs an HTTPS URL")
        try:
            status, _, text = self._send(
                "GET", url, {"User-Agent": "loom-bus"}, None, signed_log=True)
        except ValueError:
            raise GitHubError("Actions log download has an invalid URL") from None
        return status, text

    def _send(self, method: str, url: str, headers: Dict[str, str],
              payload: Optional[bytes], *,
              app_kind: Optional[str] = None,
              signed_log: bool = False) -> Tuple[int, Dict[str, str], str]:
        """One request on the wire, counted: status, lower-cased headers, text.
        REST and GraphQL budget refusals stop those requests until the
        window resets. JWTs and signed log downloads are outside that budget."""
        path = "Actions log download" if signed_log else urlsplit(url).path
        track_rate = app_kind is None and not signed_log
        self._check_outage(method, path)
        if track_rate and self.limited_until is not None and time.time() < self.limited_until:
            raise RateLimited("%s %s: GitHub budget exhausted until %s" % (
                method, path, _utc(self.limited_until)), 403, "", self.limited_until)
        try:
            status, raw_headers, raw = self._transport_with_retry(
                method, url, headers, payload, track_rate=track_rate)
        except RateLimited:
            raise
        except GitHubError as err:
            if self.outage_aware and err.status == 0 and not isinstance(err, ShadowHeld):
                detail = "" if signed_log else ": %s" % err
                raise GitHubOutage("%s %s: GitHub unreachable%s" % (method, path, detail),
                                   0, "", int(time.time())) from None
            if signed_log and not isinstance(err, ShadowHeld):
                raise GitHubError("Actions log download failed", err.status) from None
            raise
        if track_rate:
            self._count(method, url, status)
        elif app_kind is not None:
            with self._count_lock:
                self.kinds[app_kind] = self.kinds.get(app_kind, 0) + 1
        if self.outage_aware and status >= 500:
            raise GitHubOutage("%s %s -> %d: GitHub outage" % (method, path, status),
                               status, "", int(time.time()))
        resp_headers = {str(k).lower(): v for k, v in (raw_headers or {}).items()}
        text = (raw or b"").decode("utf-8", "replace")
        if not track_rate:
            return status, resp_headers, text
        # Read before any error is raised: a 403 at the limit carries them.
        self._note_rate(resp_headers)
        until = rate_limit_until(status, resp_headers, text, time.time())
        if until is not None:
            self.limited_until = until
            raise RateLimited("%s %s -> %d: GitHub budget exhausted until %s" % (
                method, path, status, _utc(until)), status, text, until)
        return status, resp_headers, text

    def _transport_with_retry(self, method: str, url: str, headers: Dict[str, str],
                              payload: Optional[bytes], *, track_rate: bool = False
                              ) -> Tuple[int, Dict[str, str], bytes]:
        """The transport's answer, a read retried after a dropped connection.

        GitHub closes connections in the middle of a burst of reads (2026-10-14:
        a status call of 60 to 136 requests from a remote brain died on one
        IncompleteRead, so the brain could not merge for four ticks). A read
        changes nothing, so a GET is tried again after RETRY_DELAYS when the
        connection failed (status 0) or GitHub answered 502, 503 or 504. A
        write is never repeated: it may have landed before the connection
        dropped. Every attempt is counted."""
        delays = RETRY_DELAYS if method in ("GET", "HEAD") else ()
        check = getattr(self._request_scope, "check", None)
        for attempt in range(len(delays) + 1):
            if check is not None:
                check()
            with self._count_lock:
                if getattr(self._prepaid, "n", 0):
                    self._prepaid.n -= 1
                else:
                    self.requests += 1
            try:
                status, raw_headers, raw = self.transport(method, url, headers, payload)
            except RateLimited:
                raise
            except GitHubError as err:
                if err.status != 0 or attempt == len(delays):
                    raise
                self._wait(delays[attempt])
                continue
            if status in RETRY_STATUSES and attempt < len(delays):
                if check is not None and track_rate:
                    self._note_rate({str(k).lower(): v for k, v in (raw_headers or {}).items()})
                    check()
                self._wait(delays[attempt])
                continue
            return status, raw_headers, raw
        raise AssertionError("unreachable")  # pragma: no cover

    def _wait(self, seconds: float) -> None:
        """Sit out one retry delay, telling `on_wait` first."""
        if self.on_wait is not None:
            self.on_wait(seconds)
        self._sleep(seconds)

    def _keep_answer(self, url: str, status: int, data: Any,
                     resp_headers: Dict[str, str]) -> None:
        """Keep a full GET answer that carries an ETag for the next read."""
        if status == 200 and resp_headers.get("etag"):
            self._keep(url, {"etag": resp_headers["etag"], "data": data,
                             "link": resp_headers.get("link", "")})

    def _count(self, method: str, url: str, status: int) -> None:
        """Tally one answer: a 304 apart, anything else by its kind."""
        if status == 304:
            with self._count_lock:
                self.not_modified += 1
            return
        kind = request_kind(method, url)
        with self._count_lock:
            self.kinds[kind] = self.kinds.get(kind, 0) + 1

    def _from_cache(self, url: str, cached: Dict[str, Any],
                    resp_headers: Dict[str, str]) -> Response:
        """A 304 answered from the kept entry, with its pagination link."""
        self._touch(url)
        resp_headers.setdefault("link", cached.get("link") or "")
        return Response(304, cached.get("data"), cached["etag"], resp_headers)

    # -- the rate limit ------------------------------------------------
    def _note_rate(self, headers: Dict[str, str]) -> None:
        remaining = _int(headers.get("x-ratelimit-remaining"))
        limit = _int(headers.get("x-ratelimit-limit"))
        reset = _int(headers.get("x-ratelimit-reset"))
        if remaining is None or limit is None or reset is None or limit <= 0:
            return
        resource = str(headers.get("x-ratelimit-resource") or "core").strip() or "core"
        self.rate[resource] = (remaining, limit, reset)

    # -- the conditional request cache ---------------------------------
    def _cache_path(self, url: str) -> str:
        assert self.cache_dir
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:40]
        return os.path.join(self.cache_dir, key + ".json")

    def _cached(self, url: str) -> Optional[Dict[str, Any]]:
        """The kept answer for this URL, or None. A lost or unreadable entry
        only costs one full read."""
        if not self.cache_dir:
            return None
        try:
            with open(self._cache_path(url), encoding="utf-8") as fh:
                entry = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict) or not isinstance(entry.get("etag"), str) \
                or not entry["etag"] or entry.get("url") != url:
            return None
        return entry

    def _keep(self, url: str, entry: Dict[str, Any]) -> None:
        if not self.cache_dir:
            return
        path = self._cache_path(url)
        tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            # A kept answer is a repo's issue or pull request text, so it is
            # the user's alone, like the token state file next to it.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(dict(entry, url=url), fh)
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            # A cache that cannot be written costs a full read next time.
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _touch(self, url: str) -> None:
        try:
            os.utime(self._cache_path(url))
        except OSError:
            pass

    def prune_cache(self, keep: float, now: Optional[float] = None) -> int:
        """Remove kept answers no request has used for `keep` seconds (a
        finished pull request's check runs, say); returns how many."""
        if not self.cache_dir:
            return 0
        now = time.time() if now is None else now
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return 0
        removed = 0
        for name in names:
            path = os.path.join(self.cache_dir, name)
            try:
                if now - os.stat(path).st_mtime > keep:
                    os.remove(path)
                    removed += 1
            except OSError:
                continue
        return removed

    # A whole list kept beside the conditional answers, for a reader that
    # knows from elsewhere whether it changed (bus.needs_you: a ticket's
    # comments and events, checked against the issue's updated_at in the
    # listing, loom#2394). GitHub's ETags differ per token on a private repo,
    # so a run with a token of its own gets no 304 from the last run's ETags;
    # updated_at is the same for every reader. The key is the list's URL with
    # a fragment no request sends, so it never answers that URL's 304.
    def _whole_key(self, path: str) -> str:
        return self._url(path) + "#whole"

    def _release_prepaid(self) -> None:
        with self._count_lock:
            self.requests -= getattr(self._prepaid, "n", 0)
            self._prepaid.n = 0

    @contextmanager
    def check_requests(self, check: Callable[[], None]) -> Iterator[None]:
        """Check each wire attempt in a synchronous operation, including retries."""
        previous = getattr(self._request_scope, "check", None)
        self._request_scope.check = check
        try:
            yield
        finally:
            self._request_scope.check = previous
            self._release_prepaid()

    @contextmanager
    def resume_reads(self, scope: str) -> Iterator[None]:
        """Reuse successful GET pages from an interrupted collection."""
        previous = getattr(self._request_scope, "replay", "")
        self._request_scope.replay = scope
        try:
            yield
        finally:
            self._request_scope.replay = previous

    def recall(self, path: str, validator: str) -> Optional[List[Any]]:
        """The list kept for `path` under this validator, or None. A hit
        counts as a use, so prune_cache keeps it."""
        if not self.cache_dir or not validator:
            return None
        key = self._whole_key(path)
        entry = self._cached(key)
        if entry is None or entry.get("etag") != validator or not isinstance(entry.get("data"), list):
            return None
        self._touch(key)
        return list(entry["data"])

    def remember(self, path: str, validator: str, items: List[Any]) -> None:
        """Keep the whole list read for `path` under `validator`."""
        if self.cache_dir and validator:
            self._keep(self._whole_key(path), {"etag": validator, "data": list(items)})

    def paginate(self, path: str) -> List[Any]:
        if "per_page=" not in path:
            path += ("&" if "?" in path else "?") + "per_page=100"
        self._stop_at_target(request_kind("GET", path))
        return self._paginate_from(path, self.rest("GET", path))

    def _has_target(self) -> bool:
        return isinstance(self.target, int) and not isinstance(self.target, bool)

    def _stop_at_target(self, kind: str) -> None:
        """Raise TargetReached, counting the read as carried over, when a
        deferrable read would go past the pass target. The check and the
        count share one hold of the lock so threads read one snapshot; a read
        that passes is counted in that same hold, so two threads one under
        the target cannot both pass it (loom#3014). The thread's next request
        uses that count. A reservation no request used (the read failed
        before it was sent) stays counted: an over-count, never an under-count."""
        with self._count_lock:
            target = self.target
            capped = isinstance(target, int) and not isinstance(target, bool)
            over = capped and kind in DEFERRABLE_KINDS and self.counted >= target
            if over:
                self.carried_over[kind] = self.carried_over.get(kind, 0) + 1
            elif capped and kind in DEFERRABLE_KINDS:
                self.requests += 1
                self._prepaid.n = 1
        if over:
            raise TargetReached("%s read carried over at request target" % kind)

    def _paginate_from(self, path: str, first: Response) -> List[Any]:
        items: List[Any] = []
        url: Optional[str] = path
        resp = first
        kind = request_kind("GET", path)
        while url:
            page = resp.data if isinstance(resp.data, list) else []
            items.extend(page)
            nxt = _next_link(resp.headers.get("link", ""))
            if not nxt and resp.status == 304 and page and len(page) >= _per_page(url):
                # A kept full page answers 304 with the link it was kept with.
                # GitHub's ETag for a page does not change when items are
                # added after it, so a list that grew past the page since
                # (an issue's 101st comment) would never be read beyond it:
                # ask for the following page, which has its own ETag.
                nxt = _with_page(url, _page_of(url) + 1)
            url = nxt
            if url:
                self._stop_at_target(kind)
                resp = self.rest("GET", url)
        return status.resort(items)

    def paginate_parallel(self, path: str, workers: int = 8) -> List[Any]:
        """Read known pages concurrently, preserving their page order."""
        if "per_page=" not in path:
            path += ("&" if "?" in path else "?") + "per_page=100"
        if self._has_target() and request_kind("GET", path) in DEFERRABLE_KINDS:
            return self.paginate(path)
        first = self.rest("GET", path)
        last = _last_link(first.headers.get("link", ""))
        if not last or _page_of(last) <= 1:
            return self._paginate_from(path, first)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pages = list(pool.map(lambda page: self.rest("GET", _with_page(path, page)),
                                  range(2, _page_of(last) + 1)))
        items = list(first.data) if isinstance(first.data, list) else []
        for response in pages:
            if isinstance(response.data, list):
                items.extend(response.data)
        final = pages[-1]
        next_url = _next_link(final.headers.get("link", ""))
        if next_url:
            items.extend(self.paginate(next_url))
        elif final.status == 304 and isinstance(final.data, list) and len(final.data) >= _per_page(path):
            items.extend(self.paginate(_with_page(path, _page_of(last) + 1)))
        return status.resort(items)

    def page_plan(self, path: str) -> Tuple[List[Any], List[str]]:
        """(the first page's items, the URLs of the pages after it), for a
        caller that reads those pages on its own threads with read_page
        (bus.needs_you, loom#2394). With no last link the whole list is read
        here and no URL is left."""
        if "per_page=" not in path:
            path += ("&" if "?" in path else "?") + "per_page=100"
        first = self.rest("GET", path)
        last = _last_link(first.headers.get("link", ""))
        if not last or _page_of(last) <= 1:
            return self._paginate_from(path, first), []
        items = list(first.data) if isinstance(first.data, list) else []
        return items, [_with_page(path, page) for page in range(2, _page_of(last) + 1)]

    def read_page(self, url: str, final: bool = False) -> List[Any]:
        """One page from page_plan. The final page also reads on past it when
        the list grew after the first page was read."""
        resp = self.rest("GET", url)
        items = list(resp.data) if isinstance(resp.data, list) else []
        nxt = _next_link(resp.headers.get("link", "")) if final else None
        if nxt:
            items.extend(self.paginate(nxt))
        return items

    def last_comments(self, repo: str, number: int, count: int, keep: int = 100) -> List[Any]:
        """The last `keep` comments on issue `number`, oldest first, exactly as
        GitHub stores them: no status, fix-round or body events (rest() adds
        those), the same comments a GraphQL `comments(last:keep)` returns.

        `count` is the issue listing's comment count. It picks a page size
        whose pages hold the last `keep` (_comment_pages): one or two pages,
        not the whole list, and none at all for an issue with no comments. A
        comment added since the listing is followed through the last page's
        next link; one deleted since is made up from the page before. REST
        answers arrive gzipped, which GraphQL's never do (loom#2464)."""
        if count <= 0 or keep <= 0:
            return []
        size, first, last = _comment_pages(count, keep)
        base = "/repos/%s/issues/%d/comments?per_page=%d" % (repo, number, size)
        items: List[Any] = []
        nxt: Optional[str] = None
        for page in range(first, last + 1):
            resp = self._rest("GET", "%s&page=%d" % (base, page))
            items.extend(resp.data if isinstance(resp.data, list) else [])
            nxt = _next_link(resp.headers.get("link", ""))
        while nxt:
            resp = self._rest("GET", nxt)
            items.extend(resp.data if isinstance(resp.data, list) else [])
            nxt = _next_link(resp.headers.get("link", ""))
        while len(items) < keep and first > 1:
            first -= 1
            resp = self._rest("GET", "%s&page=%d" % (base, first))
            items[:0] = resp.data if isinstance(resp.data, list) else []
        return items[-keep:]

    def graphql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Any:
        variables = variables or {}
        resp = self.rest("POST", "/graphql",
                         {"query": query, "variables": variables})
        data = resp.data if isinstance(resp.data, dict) else {}
        if data.get("errors"):
            raise GitHubError("graphql errors", resp.status, json.dumps(data["errors"]))
        return data.get("data")


# GitHub's largest page of comments.
COMMENT_PAGE = 100


def _comment_pages(count: int, keep: int) -> Tuple[int, int, int]:
    """(page size, first page, last page) that read the last `keep` of
    `count` comments in as few requests as GitHub's page sizes allow, then
    with the fewest comments before them: 192 comments read as two pages of
    92 (pages 2 and 3, comments 92 to 191), not two of 100 that also carry
    comments 0 to 91. Up to COMMENT_PAGE comments are one page."""
    if count <= COMMENT_PAGE:
        return COMMENT_PAGE, 1, 1
    skip = max(0, count - keep)

    def cost(size: int) -> Tuple[int, int, int]:
        pages = (count - 1) // size - skip // size + 1
        return pages, skip % size, -size

    size = min(range(COMMENT_PAGE, 0, -1), key=cost)
    return size, skip // size + 1, (count - 1) // size + 1


def _per_page(url: str) -> int:
    m = re.search(r"[?&]per_page=(\d+)", url)
    return int(m.group(1)) if m else 30


def _page_of(url: str) -> int:
    m = re.search(r"[?&]page=(\d+)", url)
    return int(m.group(1)) if m else 1


def _with_page(url: str, page: int) -> str:
    """The URL asking for that page, replacing any page= it had."""
    if re.search(r"[?&]page=\d+", url):
        return re.sub(r"([?&])page=\d+", r"\g<1>page=%d" % page, url)
    return url + ("&" if "?" in url else "?") + "page=%d" % page


def _next_link(header: str) -> Optional[str]:
    return _link(header, "next")


def _last_link(header: str) -> Optional[str]:
    return _link(header, "last")


def _link(header: str, relation: str) -> Optional[str]:
    for part in header.split(","):
        m = re.match(r'\s*<([^>]+)>\s*;(.*)', part)
        if m and re.search(r'rel\s*=\s*"?%s"?' % relation, m.group(2)):
            return m.group(1)
    return None


def auth_from_env(env: Optional[Dict[str, str]] = None) -> Auth:
    """The GitHub App installation token when LOOM_GITHUB_APP_ID,
    LOOM_GITHUB_APP_INSTALLATION_ID and LOOM_GITHUB_APP_KEY_SSM (or
    LOOM_GITHUB_APP_KEY_FILE) are all set, else the personal token
    token_from_env finds."""
    app = AppToken.from_env(env)
    return app if app is not None else token_from_env()


def app_auth_from_env(env: Optional[Dict[str, str]] = None) -> "AppToken":
    """The GitHub App token the LOOM_GITHUB_APP_* settings name, with no
    personal-token fallback (loom#3083): GitHubError when they name no App."""
    app = AppToken.from_env(env)
    if app is None:
        raise GitHubError("LOOM_GITHUB_APP_ID, LOOM_GITHUB_APP_INSTALLATION_ID and "
                          "LOOM_GITHUB_APP_KEY_SSM (or LOOM_GITHUB_APP_KEY_FILE) name no "
                          "GitHub App; Loom never falls back to a personal login")
    return app


def token_from_env() -> str:
    for name in ("LOOM_GITHUB_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True,
                             text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        out = None
    if out is not None and out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    raise GitHubError("no GitHub token: set LOOM_GITHUB_TOKEN or GITHUB_TOKEN, "
                      "or run `gh auth login`")
