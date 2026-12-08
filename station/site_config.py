"""The private site config seam for the public station code.

Deployment values (the owner, repo lists, service URLs, SSM parameter names,
station roles, paths and area facts) belong to a deployment, not to this repo.
A deployment writes them in one JSON document and points `LOOM_SITE_CONFIG` at
it. When that variable is unset, a station reads the file the fleet code sync
already delivers at `$XDG_STATE_HOME/fleet/site.json`, so the move needs no
new pod variable and no restart. Station code reads values through this module
and carries no default that names a private system.

The document is a JSON object whose top-level sections are `SCHEMA` below.
Each section has one type; `areas` is the one open map, because area facts
differ per deployment. An unknown top-level key fails the load, so a misspelt
section cannot read as an absent value.

`LOOM_SITE_<SECTION>` overrides one whole section without a document (a string
section takes the raw value, the others take JSON). An override is how a test
or a one-off run supplies a value without writing a file.

    config = load_site_config()
    repo = config.require("areas.checkout.repo")
    token_dir = config.get("paths.token_dir", "/run/loom-agent-tokens")

`load_site_config` never invents a value. With no document and no override the
config is empty, and `require` raises for anything a caller needs.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Mapping

SITE_CONFIG_ENV = "LOOM_SITE_CONFIG"
SECTION_ENV_PREFIX = "LOOM_SITE_"
STATE_HOME_ENVS = ("XDG_STATE_HOME", "LOOM_STATE_HOME")
SITE_CONFIG_NAME = ("fleet", "site.json")
MISSING = object()

# The site config schema. Each name is a top-level section and each value is
# the one type that section must hold. `areas` is open by design: its keys and
# facts are the deployment's own.
SCHEMA: dict[str, str] = {
    "owner": "string",
    "repos": "list of strings",
    "sweep_repos": "list of strings",
    "services": "map of strings",
    "ssm": "map of strings",
    "stations": "list of maps",
    "paths": "map of strings",
    "areas": "map of maps",
}

KINDS = frozenset(SCHEMA.values())


class SiteConfigError(ValueError):
    """A site config that cannot be read or does not match the schema."""


@dataclass(frozen=True)
class SiteConfig:
    """One validated site config and the source it came from."""

    data: Mapping[str, Any]
    source: str = "<environment>"

    def get(self, path: str, default: Any = MISSING) -> Any:
        """The value at a dotted `section.key` path, or `default` when absent.

        A path that is absent and has no default raises `SiteConfigError`
        rather than returning a deployment value from code.
        """
        value: Any = self.data
        for part in path.split("."):
            if isinstance(value, Mapping) and part in value:
                value = value[part]
            elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            else:
                if default is not MISSING:
                    return default
                raise SiteConfigError(f"{self.source}: the site config has no {path}")
        return value

    def require(self, path: str) -> Any:
        """The value at `path`, or `SiteConfigError` when the config lacks it."""
        return self.get(path)

    def section(self, name: str) -> Mapping[str, Any]:
        """One top-level section as a mapping; empty when it is absent."""
        value = self.get(name, {})
        if not isinstance(value, Mapping):
            raise SiteConfigError(f"{self.source}: {name} is not a map")
        return value

    def __contains__(self, path: str) -> bool:
        try:
            self.get(path)
        except SiteConfigError:
            return False
        return True

    def as_dict(self) -> dict[str, Any]:
        """A copy of the document, safe for a caller to mutate."""
        return json.loads(json.dumps(self.data))


def _matches(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "list of strings":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if kind == "map of strings":
        return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
    if kind == "list of maps":
        return isinstance(value, list) and all(isinstance(v, dict) for v in value)
    if kind == "map of maps":
        return isinstance(value, dict) and all(isinstance(v, dict) for v in value.values())
    raise AssertionError(f"unknown schema kind {kind!r}")


def _validate(data: Mapping[str, Any], source: str) -> None:
    unknown = sorted(set(data) - set(SCHEMA))
    if unknown:
        raise SiteConfigError(
            f"{source}: unknown site config section(s): {', '.join(unknown)}"
        )
    for name, value in data.items():
        kind = SCHEMA[name]
        if not _matches(kind, value):
            raise SiteConfigError(f"{source}: {name} must be {kind}")


def _read_document(source: str) -> dict[str, Any]:
    try:
        with open(source, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise SiteConfigError(f"{source}: could not read the site config: {exc}") from exc
    except ValueError as exc:
        raise SiteConfigError(f"{source}: the site config is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SiteConfigError(f"{source}: the site config must be a JSON object")
    return data


def default_site_config_path(env: Mapping[str, str]) -> str:
    """The station's usual document path, `$XDG_STATE_HOME/fleet/site.json`.

    This is a deployment convention, not a private value: the fleet code sync
    writes the file there, so a station reads it without a new pod variable
    and without a restart. An empty answer means the station names no state
    home and has no conventional path.
    """
    for name in STATE_HOME_ENVS:
        home = env.get(name, "")
        if home:
            return os.path.join(home, *SITE_CONFIG_NAME)
    return ""


def _overrides(env: Mapping[str, str], source: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for name, kind in SCHEMA.items():
        key = SECTION_ENV_PREFIX + name.upper()
        if key not in env:
            continue
        raw = env[key]
        if kind == "string":
            data[name] = raw
            continue
        try:
            data[name] = json.loads(raw)
        except ValueError as exc:
            raise SiteConfigError(f"{source}: {key} is not valid JSON: {exc}") from exc
    return data


def load_site_config(
    path: str | None = None, env: Mapping[str, str] | None = None
) -> SiteConfig:
    """Load the site config from `path`, `LOOM_SITE_CONFIG`, or the environment.

    A named document that cannot be read fails closed. A document and an
    override may be combined; the override wins for the section it names.
    """
    env = os.environ if env is None else env
    source = path or env.get(SITE_CONFIG_ENV, "")
    if not source:
        conventional = default_site_config_path(env)
        if conventional and os.path.exists(conventional):
            source = conventional
    data: dict[str, Any] = {}
    resolved = "<environment>"
    if source:
        data = _read_document(source)
        resolved = source
    for name, value in _overrides(env, resolved).items():
        data[name] = value
    _validate(data, resolved)
    return SiteConfig(data=data, source=resolved)
